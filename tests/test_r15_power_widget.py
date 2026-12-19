"""R15 — GET /widget/power for the Android Home screen widget.

Pins, in the order it matters:
  1. the public JSON never carries an SN, a station id, coordinates, a token
     or the Ajax state — only the figures of the power card;
  2. WIDGET_POWER_PUBLIC=false answers 404;
  3. figures: overall + per-station grid, battery flow sign, runtime only
     while fresh, today's kWh / money totals, 7-day outage minutes;
  4. the curve is bucketed to 30 min (mean power, last SOC);
  5. the snapshot is cached: a second request makes no Deye call.
"""
import json

import httpx
import pytest

from app.config import settings
from app.core import deye_api, energy, power, power_widget
from app.core.deye_api import StationLive
from app.main import app
from app.models import AppState

MIN = 60_000
NOW = 1_797_000_000_000          # 2026-12-09 18:40 Kyiv
SN_HOME, SN_BATH = "2602222277", "2601253438"


def _state(now_ms: int = NOW) -> dict:
    st = power.empty_state()
    day0 = power._day_start_ms(now_ms)
    st["stations"] = {
        SN_HOME: {"name": "Дом", "status": "on", "since_ms": now_ms - 50 * MIN},
        SN_BATH: {"name": "Баня", "status": "off", "since_ms": now_ms - 20 * MIN},
    }
    st["history"] = [[SN_HOME, day0 + 60 * MIN, now_ms - 50 * MIN],
                     [SN_BATH, now_ms - 20 * MIN, None],
                     [SN_HOME, day0 - 2 * power.DAY_MS, day0 - 2 * power.DAY_MS + 90 * MIN]]
    st["polled_ms"] = now_ms - 2 * MIN
    return st


def _live(now_ms: int = NOW) -> dict:
    home = StationLive(name="дом", soc=64, pv_w=1250.4, load_w=2400, grid_w=1100,
                       battery_w=300, updated_ts=now_ms / 1000 - 120, online=True,
                       station_id="99001", capacity_kwp=12.3, lat=50.1, lng=30.2,
                       bat_temp=14.26)
    bath = StationLive(name="баня", soc=41, pv_w=0, load_w=800, grid_w=0,
                       battery_w=-150, updated_ts=now_ms / 1000 - 3600, online=True,
                       station_id="99002", lat=50.1, lng=30.2)
    return {"дом": home, "баня": bath}


def _rec(gen, cons, buy) -> dict:
    return {"gen": gen, "cons": cons, "buy": buy, "sell": 0.0,
            "buy_day": buy, "buy_night": 0.0, "load_day": cons, "load_night": 0.0,
            "curve": True, "final": False}


def test_payload_never_leaks_identifiers():
    data = power_widget.build(_state(), NOW, _live(), {"дом": _rec(5.2, 14.0, 3.0)}, {})
    text = json.dumps(data, ensure_ascii=False)
    for bad in (SN_HOME, SN_BATH, "99001", "99002", "50.1", "30.2", "token",
                "ajax", "lat", "lng", "station_id"):
        assert bad not in text.lower(), bad
    assert set(data) == {"v", "at", "tz", "overall", "since", "checked", "mail_ok",
                         "off_today_min", "outages_today", "off_week_min", "outages_week",
                         "tariff", "today", "curve_step", "stations"}


def test_figures_per_station():
    data = power_widget.build(_state(), NOW, _live(), {"дом": _rec(5.2, 14.0, 3.0)},
                              {"дом": [[0, 0, 300, 80]]})
    assert data["overall"] == "partial" and data["mail_ok"] is True
    bath, home = data["stations"]                      # sorted by name
    assert (home["name"], home["grid"], bath["name"], bath["grid"]) == ("Дом", "on", "Баня", "off")
    assert home["soc"] == 64 and home["pv"] == 1250 and home["load"] == 2400
    assert (home["charge"], home["discharge"]) == (0, 300)   # Deye: + is discharge
    assert (bath["charge"], bath["discharge"]) == (150, 0)
    assert home["temp"] == 14.3 and home["kwp"] == 12.3 and home["cap_kwh"] == 32.0
    # 32 kWh × (64−10)% / (2.4 − 1.25) kW ≈ 15 h
    assert 890 <= home["runtime_min"] <= 910 and home["online"] is True
    # Баня's data is an hour old (> deye_offline_minutes): no runtime, offline
    assert bath["online"] is False and bath["runtime_min"] is None
    assert bath["approx"] is True                      # SOC from voltage
    assert home["today"]["gen"] == 5.2 and home["today"]["spent"] == round(3.0 * 4.32)
    assert "today" not in bath and home["curve"] == [[0, 0, 300, 80]]
    assert data["today"]["cons"] == 14.0
    assert data["outages_week"] == 3 and data["off_week_min"] >= 90 + 20


def test_no_live_still_gives_grid_state():
    data = power_widget.build(_state(), NOW, {}, {}, {})
    assert [s["live"] for s in data["stations"]] == [False, False]
    assert "soc" not in data["stations"][0] and data["today"] is None


def test_curve_buckets_mean_power_and_last_soc():
    day0 = power._day_start_ms(NOW)
    frames = [{"ts": (day0 + m * MIN) / 1000, "pv": pv, "load": 100, "soc": soc}
              for m, pv, soc in [(0, 0, 50), (5, 0, 49), (30, 100, 48), (55, 300, 47)]]
    frames.append({"ts": (day0 - 5 * MIN) / 1000, "pv": 9, "load": 9, "soc": 9})  # yesterday
    assert power_widget.curve_points(frames, day0) == [[0, 0, 100, 49], [30, 200, 100, 47]]


async def _get() -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        return await c.get("/widget/power")


@pytest.mark.asyncio
async def test_endpoint_off_answers_404(db, monkeypatch):
    monkeypatch.setattr(settings, "widget_power_public", False)
    assert (await _get()).status_code == 404


@pytest.mark.asyncio
async def test_endpoint_serves_and_caches(db, monkeypatch):
    power_widget.reset_cache()
    db.add(AppState(key=power.STATE_KEY,
                    value=json.dumps(_state(), ensure_ascii=False)))
    await db.commit()
    calls = []

    async def fake_live():
        calls.append("live")
        return _live()

    async def fake_daily(name, d0, d1):
        calls.append("daily")
        return [{"generation": 3.0, "consumption": 9.0, "purchase": 2.0, "grid": 0.0}]

    async def fake_frames(name, day):
        calls.append("frames")
        return []

    async def no_temps(live):
        return live

    monkeypatch.setattr(deye_api, "enabled", lambda: True)
    monkeypatch.setattr(deye_api, "live", fake_live)
    monkeypatch.setattr(deye_api, "daily", fake_daily)
    monkeypatch.setattr(deye_api, "frames", fake_frames)
    monkeypatch.setattr(deye_api, "station_names", lambda: ["дом", "баня"])
    monkeypatch.setattr(energy, "with_temps", no_temps)
    r = await _get()
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    body = r.json()
    assert body["v"] == 1 and len(body["stations"]) == 2
    assert body["today"]["gen"] == 6.0                # two stations × 3 kWh
    assert SN_HOME not in r.text and "99001" not in r.text
    n = len(calls)
    r2 = await _get()
    assert r2.status_code == 200 and len(calls) == n  # cached: no new Deye call
    power_widget.reset_cache()
