"""R10 — grid money by day/night zone, and the monthly report.

Pins: the curve decides the day/night share, Deye's daily totals the amount;
two-zone prices; «saved» = what the same consumption would cost minus what
the grid purchase cost (can be negative); outage statistics; the monthly
report fires once on the 1st after 10:00 and renders from stored days.
"""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app.config import settings
from app.core import deye_api, energy_money as em

KYIV = ZoneInfo("Europe/Kyiv")


def ts(y, m, d, h, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=KYIV).timestamp()


def test_zone_split_and_scaling():
    # 22:00–00:00 buying 2 kW: 1 h day + 1 h night; load 1 kW the same
    frames = [{"ts": ts(2026, 11, 28, 22, m), "buy": 2000, "load": 1000} for m in (0, 30)] + \
             [{"ts": ts(2026, 11, 28, 23, m), "buy": 2000, "load": 1000} for m in (0, 30)] + \
             [{"ts": ts(2026, 11, 29, 0), "buy": 0, "load": 0}]
    sp = em.zone_split(frames)
    assert sp == pytest.approx({"buy_day": 2.0, "buy_night": 2.0,
                                "load_day": 1.0, "load_night": 1.0})
    rec = em.day_record({"purchase": 10.0, "consumption": 4.0, "generation": 1.0, "grid": 0},
                        sp, final=True)
    assert (rec["buy_day"], rec["buy_night"]) == (5.0, 5.0)        # Deye total, curve share
    m = em.money(rec)
    assert m["spent"] == pytest.approx(5 * 4.32 + 5 * 2.16)
    assert m["would"] == pytest.approx(2 * 4.32 + 2 * 2.16)
    assert m["saved"] < 0                                          # charged a battery from grid


def test_no_curve_falls_back():
    rec = em.day_record({"purchase": 6.0, "consumption": 9.0}, em.zone_split([]), final=False)
    assert (rec["buy_day"], rec["buy_night"]) == (6.0, 0.0) and not rec["curve"]
    assert rec["load_night"] == pytest.approx(3.0)


def test_night_window():
    assert em.is_night(23) and em.is_night(3) and not em.is_night(7) and not em.is_night(22)


def test_outage_stats():
    s, e = em._month_ms(2026, 11)
    st = {"history": [["A", int(ts(2026, 11, 3, 9) * 1000), int(ts(2026, 11, 3, 13) * 1000)],
                      ["B", int(ts(2026, 11, 3, 9, 30) * 1000), int(ts(2026, 11, 3, 12) * 1000)],
                      ["A", int(ts(2026, 11, 10, 23) * 1000), int(ts(2026, 11, 11, 1) * 1000)]]}
    o = em.outage_stats(st, s, e)
    assert o["count"] == 2 and o["minutes"] == 360
    assert o["buckets"]["ранок (07–12)"] == 180 and o["buckets"]["день (12–18)"] == 60
    assert o["buckets"]["ніч (23–07)"] == 120
    assert o["clean_days"] == 30 - 3


def test_month_due_once():
    st = {}
    assert em.month_due(st, int(ts(2026, 12, 1, 9) * 1000)) is None
    assert em.month_due(st, int(ts(2026, 12, 1, 10, 5) * 1000)) == (2026, 11)
    st["month_report"] = "2026-11"
    assert em.month_due(st, int(ts(2026, 12, 1, 15) * 1000)) is None
    assert em.month_due({}, int(ts(2026, 12, 2, 10) * 1000)) is None


async def test_build_month_renders(monkeypatch):
    calls = []

    async def daily(name, a, b):
        calls.append(a)
        return [{"generation": 2.0, "consumption": 30.0, "purchase": 28.0, "grid": 0.0}]

    async def frames(name, day):
        return [{"ts": ts(2026, 11, 1, 6, 30), "buy": 3000, "load": 1000},
                {"ts": ts(2026, 11, 1, 7), "buy": 1000, "load": 1000},
                {"ts": ts(2026, 11, 1, 7, 30), "buy": 0, "load": 0}]
    monkeypatch.setattr(deye_api, "daily", daily)
    monkeypatch.setattr(deye_api, "frames", frames)
    st = {"history": [["A", int(ts(2026, 11, 5, 18) * 1000), int(ts(2026, 11, 5, 22) * 1000)]]}
    text = await em.build_month(st, 2026, 11, int(ts(2026, 12, 1, 10, 5) * 1000), ["дом"])
    assert len(calls) == 30
    assert "Енергія за листопад 2026" in text and "За мережу заплачено" in text
    assert "уночі 75%" in text and "Найдовше — 5 листопада з 18:00, 4 год" in text
    # a second run reuses stored final days
    await em.build_month(st, 2026, 11, int(ts(2026, 12, 1, 10, 6) * 1000), ["дом"])
    assert len(calls) == 30


async def test_backfill_bounded(monkeypatch):
    async def daily(name, a, b):
        return [{"generation": 1, "consumption": 1, "purchase": 1, "grid": 0}]

    async def frames(name, day):
        return []
    monkeypatch.setattr(deye_api, "daily", daily)
    monkeypatch.setattr(deye_api, "frames", frames)
    st = {}
    now = int(ts(2026, 11, 29, 2) * 1000)
    assert await em.backfill(st, ["дом", "баня"], now) == 2
    assert await em.backfill(st, ["дом", "баня"], now) == 2
    assert len(em.missing_days(st, ["дом", "баня"], datetime.fromtimestamp(now / 1000, KYIV).date(), 35)) == 66


async def test_curve_repair_once(monkeypatch):
    calls = []

    async def daily(name, d0, d1):
        calls.append(d0)
        return [{"purchase": 1.0, "consumption": 2.0, "generation": 0.0, "grid": 0.0}]

    async def frames(name, day):
        return []
    monkeypatch.setattr(deye_api, "daily", daily)
    monkeypatch.setattr(deye_api, "frames", frames)
    now = int(ts(2026, 12, 5, 12) * 1000)
    st = {"days": {"2026-12-04": {"дом": {"curve": False, "final": True}},
                   "2026-12-03": {"дом": {"curve": True, "final": True}}}}
    await em.backfill(st, ["дом"], now, limit=1)
    assert calls == ["2026-12-04"] and st["curve_repair_v"] == 1
    calls.clear()
    st["days"]["2026-12-04"]["дом"]["curve"] = False        # still none from Deye
    await em.backfill(st, ["дом"], now, limit=50)
    assert "2026-12-04" not in calls                         # repaired once, not forever
