"""R13 — per-phase load of a three-phase station (neighbour on L2).

Pins: phase names from POWER_PHASES; per-phase watts only for three-phase
models; Deye device history parsed in both documented shapes (naive times
are station-local); kWh split by tariff zone, during outages and per hour,
scaled to Deye's daily consumption; the tick's samples are the fallback;
backfill gives up after 3 tries; last month's report + Excel go out once,
after the month's days are computed.
"""
import io
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from app.config import settings
from app.core import deye_api, energy_money as em, phases

KYIV = ZoneInfo("Europe/Kyiv")


def ts(y, m, d, h, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=KYIV).timestamp()


def ms(y, m, d, h, mi=0):
    return int(ts(y, m, d, h, mi) * 1000)


@pytest.fixture(autouse=True)
def _names(monkeypatch):
    monkeypatch.setattr(settings, "power_phases", "дом:L2=Сусід,L3=Будинок")


def test_labels_order_and_defaults(monkeypatch):
    assert phases.labels() == {"дом": {"L2": "Сусід", "L3": "Будинок", "L1": "L1"}}
    assert list(phases.labels()["дом"]) == ["L2", "L3", "L1"]
    monkeypatch.setattr(settings, "power_phases", "")
    assert phases.labels() == {}
    monkeypatch.setattr(settings, "power_phases", "Дом:l3=Хата,L9=x;баня:")
    assert phases.labels()["дом"] == {"L3": "Хата", "L1": "L1", "L2": "L2"}
    assert phases.labels()["баня"] == {"L1": "L1", "L2": "L2", "L3": "L3"}


def test_phase_watts_only_three_phase():
    three = {"LoadPowerL1": ("0", "W"), "LoadPowerL2": ("454", "W"), "LoadPowerL3": ("120", "W")}
    assert deye_api.phase_watts(three) == {"L1": 0.0, "L2": 454.0, "L3": 120.0}
    assert deye_api.phase_watts({"LoadVoltageL1L2": ("233", "V")}) is None


def test_device_history_both_shapes():
    pts = ["LoadPowerL1", "LoadPowerL2", "LoadPowerL3"]
    spec = {"dataList": [{"time": "1764885600", "itemList": [{"LoadPowerL2": "500"},
                                                            {"LoadPowerL3": "100"}]}]}
    f = deye_api.parse_device_history(spec, pts)
    assert f == [{"ts": 1764885600.0, "LoadPowerL2": 500.0, "LoadPowerL3": 100.0}]
    example = {"data": {"dataList": [
        {"collectionTime": "2026-12-05 10:05:00",
         "itemList": [{"key": "LoadPowerL2", "value": "300", "unit": "W", "name": "x"},
                      {"key": "SOC", "value": "50"}]},
        {"collectionTime": "2026-12-05 10:00:00",
         "itemList": [{"key": "LoadPowerL2", "value": "200", "unit": "W"}]}]}}
    f = deye_api.parse_device_history(example, pts)
    assert [x["ts"] for x in f] == [ts(2026, 12, 5, 10), ts(2026, 12, 5, 10, 5)]  # local, sorted
    assert f[0]["LoadPowerL2"] == 200.0 and "SOC" not in f[1]


def test_integrate_zones_outage_hours_peak():
    # 22:00–00:00, L2 1 kW, L3 2 kW, readings every 30 min; outage 23:00–23:30
    frames = [{"ts": ts(2026, 12, 5, 22, m), "L1": 0, "L2": 1000, "L3": 2000} for m in (0, 30)] + \
             [{"ts": ts(2026, 12, 5, 23, m), "L1": 0, "L2": 1000, "L3": 2000} for m in (0, 30)] + \
             [{"ts": ts(2026, 12, 6, 0), "L1": 0, "L2": 4000, "L3": 0}]
    out = phases.integrate(frames, [(ms(2026, 12, 5, 23), ms(2026, 12, 5, 23, 30))])
    assert out["L2"]["day"] == pytest.approx(1.0) and out["L2"]["night"] == pytest.approx(1.0)
    assert out["L3"]["day"] == pytest.approx(2.0) and out["L3"]["night"] == pytest.approx(2.0)
    assert out["L2"]["off"] == pytest.approx(0.5) and out["L3"]["off"] == pytest.approx(1.0)
    assert out["L2"]["hours"][22] == pytest.approx(1.0) and out["L2"]["hours"][23] == pytest.approx(1.0)
    assert out["L2"]["peak_w"] == 4000 and out["L2"]["peak_ts"] == int(ts(2026, 12, 6, 0))
    assert out["L1"]["day"] == 0


def test_integrate_caps_gaps():
    frames = [{"ts": ts(2026, 12, 5, 10), "L2": 1000}, {"ts": ts(2026, 12, 5, 14), "L2": 0}]
    assert phases.integrate(frames)["L2"]["day"] == pytest.approx(0.5)   # 30 min, not 4 h


def test_scale_to_deye_total():
    raw = phases.integrate([{"ts": ts(2026, 12, 5, 10), "L2": 1000, "L3": 1000},
                            {"ts": ts(2026, 12, 5, 10, 30), "L2": 0, "L3": 0}])
    rec, f = phases.scale(raw, 1.5)                         # curve 1.0 kWh → Deye 1.5
    assert f == 1.5 and rec["L2"]["day"] == pytest.approx(0.75)
    rec, f = phases.scale(raw, 10.0)                        # 10× apart → keep the curve
    assert f == 1.0 and rec["L2"]["day"] == pytest.approx(0.5)


def test_card_line_and_samples():
    by = {"дом": ["SN3"], "баня": ["SN1"]}
    readings = {"SN3": {"phases": {"L1": 5.0, "L2": 454.0, "L3": 120.0}, "state": 1,
                        "ts": ts(2026, 12, 5, 21, 30)},
                "SN1": {"phases": None, "state": 1, "ts": ts(2026, 12, 5, 21, 30)}}
    line = phases.card_line(by, readings)
    assert line == "🏘 Фази Дом: 👤 Сусід 0.45 · 🏡 Будинок 0.12 кВт"   # idle L1 hidden
    readings["SN3"]["state"] = 3
    assert phases.card_line(by, readings) is None                      # offline = no news
    readings["SN3"]["state"] = 1
    state = {}
    assert phases.sample(state, by, readings) == 1
    assert phases.sample(state, by, readings) == 0                     # same collection time
    fr = phases.samples_frames(state, "дом", date(2026, 12, 5))
    assert fr == [{"ts": int(ts(2026, 12, 5, 21, 30)), "L1": 5, "L2": 454, "L3": 120}]


def _deye(monkeypatch, frames_by_day, cons=None):
    async def inverters():
        return {"дом": ["SN3"]}

    async def device_frames(sn, day, points):
        return frames_by_day.get(day, [])

    async def daily(name, d0, d1):
        return [{"consumption": cons or 0.0, "purchase": 0.0, "generation": 0.0, "grid": 0.0}]

    async def frames(name, day):
        return []
    monkeypatch.setattr(deye_api, "station_inverters", inverters)
    monkeypatch.setattr(deye_api, "device_frames", device_frames)
    monkeypatch.setattr(deye_api, "daily", daily)
    monkeypatch.setattr(deye_api, "frames", frames)


def _day_frames(d: date, l2_w: float, l3_w: float) -> list[dict]:
    """A flat day: one reading per hour (00:00…24:00) — 24 h × W."""
    out = [{"ts": ts(d.year, d.month, d.day, h), "LoadPowerL1": 0.0,
            "LoadPowerL2": l2_w, "LoadPowerL3": l3_w} for h in range(24)]
    end = datetime(d.year, d.month, d.day, tzinfo=KYIV).timestamp() + 86400
    return out + [{"ts": end, "LoadPowerL2": 0.0, "LoadPowerL3": 0.0}]


async def test_compute_day_deye_then_samples(monkeypatch):
    monkeypatch.setattr(phases, "GAP_CAP_S", 3600)
    d = date(2026, 12, 4)
    _deye(monkeypatch, {d.isoformat(): _day_frames(d, 100, 400)})
    state = {}
    now = ms(2026, 12, 5, 12)
    rec = await phases.compute_day(state, "дом", d, now)
    assert rec["src"] == "deye" and rec["final"]
    assert rec["L2"]["day"] + rec["L2"]["night"] == pytest.approx(2.4)
    assert rec["L2"]["night"] == pytest.approx(0.8)        # 8 night hours × 100 W
    # nothing from Deye for today → the tick's samples; never final
    state["phase_samples"] = {"2026-12-05": {"дом": [[int(ts(2026, 12, 5, 10)), 0, 1000, 0],
                                                     [int(ts(2026, 12, 5, 10, 30)), 0, 0, 0]]}}
    rec = await phases.compute_day(state, "дом", date(2026, 12, 5), now)
    assert rec["src"] == "samples" and not rec["final"]
    assert rec["L2"]["day"] == pytest.approx(0.5)


async def test_backfill_gives_up_and_month_due(monkeypatch):
    _deye(monkeypatch, {})                                   # Deye has nothing at all
    state = {}
    now = ms(2026, 12, 1, 0, 10)                             # 30 Nov ended < 30 min ago
    assert all(d != date(2026, 11, 30) for _, d in phases.pending(state, ["дом"], now))
    now = ms(2026, 12, 2, 11)
    assert phases.month_due(state, now) is None              # November days still pending
    for _ in range(3 * 35):
        await phases.backfill(state, now)
    assert phases.pending(state, ["дом"], now) == []
    assert phases.month_due(state, now) == (2026, 11)        # given up → report what exists
    state["phase_month_report"] = "2026-11"
    assert phases.month_due(state, now) is None


def _fill_november(state):
    for day in range(1, 31):
        d = date(2026, 11, day)
        rec, _ = phases.scale(phases.integrate(
            [{"ts": ts(2026, 11, day, h), "L1": 0, "L2": 100, "L3": 400} for h in range(24)]
            + [{"ts": ts(2026, 11, day, 23, 59), "L1": 0, "L2": 0, "L3": 0}]), None)
        rec.update(final=True, src="deye", scale=1.0, n=25)
        state.setdefault("phases", {}).setdefault(d.isoformat(), {})["дом"] = rec
        state.setdefault("days", {}).setdefault(d.isoformat(), {})["дом"] = {
            "cons": 12.0, "buy": 6.0, "buy_day": 4.0, "buy_night": 2.0,
            "load_day": 8.0, "load_night": 4.0, "final": True}


def test_month_text_bill_and_xlsx(monkeypatch):
    monkeypatch.setattr(phases, "GAP_CAP_S", 3600)
    state = {}
    _fill_november(state)
    now = ms(2026, 12, 5, 12)
    text = phases.month_text(state, "дом", 2026, 11, now)
    n = phases.total([r for _, r in phases.month_recs(state, "дом", 2026, 11, now)])["L2"]
    assert n["kwh"] == pytest.approx(30 * 2.3 + 30 * 0.1 * (59 / 60), rel=1e-3)
    bill = n["day"] * 4.32 + n["night"] * 2.16
    assert "Сусід (L2) — рахунок" in text and f"До оплати: {phases.uah2(bill)}" in text
    assert "Будинок (L3)" in text and "L1" not in text.split("⚖️")[1].split("\n")[0]
    assert "Фактично за мережу" in text
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(phases.build_xlsx(state, "дом", 2026, 11, now)))
    assert wb.sheetnames == ["Підсумок", "По днях", "По годинах", "Місяці", "Тарифи"]
    days = wb["По днях"]
    assert days.cell(row=1, column=3).value == "Сусід день, кВт·год"
    assert days.max_row == 1 + 30 + 1                      # header, 30 days, total
    assert days.cell(row=32, column=1).value == "Разом"
    assert days.cell(row=32, column=6).value == pytest.approx(bill)
    assert wb["Підсумок"].cell(row=5, column=2).value == "Сусід"


async def test_run_sends_last_month_once(monkeypatch):
    monkeypatch.setattr(phases, "GAP_CAP_S", 3600)
    _deye(monkeypatch, {})

    async def no_live():
        return {}, {}
    monkeypatch.setattr(phases, "live_readings", no_live)
    state = {"phase_tries": {}}
    _fill_november(state)
    sent, files = [], []

    async def send(text, silent=True):
        sent.append(text)

    async def send_file(name, data, caption):
        files.append(name)
    now = ms(2026, 12, 5, 12)
    for _ in range(40):
        await phases.run(state, now, send, send_file)
    assert len(sent) == 1 and sent[0].startswith("🧾")
    assert files == []                                   # no Excel: Google Sheets (owner)
    assert state["phase_months"]["2026-11"]["дом"]["L2"]["kwh"] > 0


async def test_api_down_backs_off_without_burning_tries(monkeypatch):
    _deye(monkeypatch, {})
    calls = []

    async def down(sn, day, points):
        calls.append(day)
        return None
    monkeypatch.setattr(deye_api, "device_frames", down)
    state = {"phase_tries": {"2026-11-03|дом": 3}, "phase_month_report": "2026-11"}
    now = ms(2026, 12, 5, 12)
    assert await phases.backfill(state, now) == 0
    assert len(calls) == 1 and state["phase_tries"] == {}     # first-deploy tries cleared
    assert "phase_month_report" not in state                  # never actually sent
    assert await phases.backfill(state, now + 10 * 60_000) == 0 and len(calls) == 1  # backoff
    await phases.backfill(state, now + 31 * 60_000)
    assert len(calls) == 2 and state["phase_tries"] == {}
