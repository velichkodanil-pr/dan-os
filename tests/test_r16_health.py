"""R16 — Garmin parsing, workload counts, readiness card, analytics, fleet.

Pins: parse_day on Garmin's recorded shapes (missing metrics → None, «-1»
stress → None, local bed/wake minutes, morning readiness preferred); meeting
minutes are a UNION per local day; Spearman + findings need n ≥ 14 and speak
in numbers; advice is short and concrete; the card escapes nothing external
(only our numbers); backfill walks back in batches; the fleet pages once per
broken deployment and says «recovered» once, never on the first look.
"""
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.config import settings
from app.core import fleet, garmin, health

KYIV = ZoneInfo("Europe/Kyiv")

SUMMARY = {"totalSteps": 9120, "restingHeartRate": 52, "averageStressLevel": 31,
           "maxStressLevel": 88, "highStressDuration": 2700,
           "bodyBatteryAtWakeTime": 78, "bodyBatteryHighestValue": 81,
           "bodyBatteryLowestValue": 22, "bodyBatteryChargedValue": 60,
           "bodyBatteryDrainedValue": 58, "moderateIntensityMinutes": 20,
           "vigorousIntensityMinutes": 10}
SLEEP = {"dailySleepDTO": {"sleepTimeSeconds": 26100, "deepSleepSeconds": 4800,
                           "remSleepSeconds": 6000, "awakeSleepSeconds": 900,
                           "sleepStartTimestampLocal": 1766273400000,   # 23:30 «local»
                           "sleepEndTimestampLocal": 1766300400000,     # 07:00
                           "sleepScores": {"overall": {"value": 82}}},
         "avgOvernightHrv": 50}
HRV = {"hrvSummary": {"lastNightAvg": 51, "weeklyAvg": 49, "status": "BALANCED",
                      "baseline": {"balancedLow": 44, "balancedUpper": 58}}}
READY = [{"score": 55, "level": "MODERATE", "inputContext": "UPDATE"},
         {"score": 74, "level": "HIGH", "inputContext": "AFTER_WAKEUP_RESET"}]


def test_parse_day_full():
    d = garmin.parse_day(SUMMARY, SLEEP, HRV, READY)
    assert d["sleep_sec"] == 26100 and d["sleep_score"] == 82
    assert d["bed_min"] == 23 * 60 + 30 and d["wake_min"] == 7 * 60
    assert (d["hrv_night"], d["hrv_low"], d["hrv_high"], d["hrv_status"]) == (51, 44, 58, "BALANCED")
    assert (d["readiness"], d["readiness_level"]) == (74, "HIGH")
    assert d["stress_high_min"] == 45 and d["intensity_min"] == 40
    assert d["bb_wake"] == 78 and d["rhr"] == 52 and d["steps"] == 9120


def test_parse_day_sparse():
    d = garmin.parse_day({"averageStressLevel": -1, "maxStressLevel": -2}, {}, None, [])
    assert d["stress_avg"] is None and d["stress_max"] is None
    assert d["sleep_sec"] is None and d["bed_min"] is None and d["readiness"] is None
    assert garmin.parse_day(None, None, None, None)["intensity_min"] is None
    assert not garmin.has_night(SimpleNamespace(sleep_sec=None))


def test_backfill_batches_walk_back():
    today = date(2026, 12, 20)
    b1 = garmin.backfill_batch({}, today, 90)
    assert b1[0] == date(2026, 12, 18) and len(b1) == 7
    b2 = garmin.backfill_batch({"backfilled_to": min(b1).isoformat()}, today, 90)
    assert max(b2) == min(b1) - timedelta(days=1)
    assert garmin.backfill_batch({"backfilled_to": (today - timedelta(days=90)).isoformat()},
                                 today, 90) == []


def test_busy_union_per_local_day():
    def t(h, m=0, d=21):
        return datetime(2026, 12, d, h, m, tzinfo=KYIV).astimezone(timezone.utc)
    slots = [(t(10), t(11)), (t(10, 30), t(11, 30)),       # overlap → 90 min, 2 meetings
             (t(15), t(15, 30)),
             (t(23, 30), t(0, 30, d=22)),                  # crosses midnight
             (t(9), t(9, 0, d=22) + timedelta(hours=13))]  # > 12 h: ignored
    out = health.busy_by_day(slots, [date(2026, 12, 21), date(2026, 12, 22)], KYIV)
    assert out[date(2026, 12, 21)] == (4, 90 + 30 + 30)
    assert out[date(2026, 12, 22)] == (0, 30)


def test_spearman():
    assert health.spearman([1, 2, 3, 4], [10, 20, 30, 40]) == pytest.approx(1.0)
    assert health.spearman([1, 2, 3, 4], [4, 3, 2, 1]) == pytest.approx(-1.0)
    assert health.spearman([1, 1, 1], [1, 2, 3]) is None


@dataclass
class Row:
    day: date
    sleep_sec: int | None = 7 * 3600
    sleep_score: int | None = 75
    deep_sec: int | None = None
    rem_sec: int | None = None
    bed_min: int | None = 23 * 60
    wake_min: int | None = 7 * 60
    hrv_night: int | None = 50
    hrv_low: int | None = 44
    hrv_high: int | None = 58
    hrv_status: str = "BALANCED"
    readiness: int | None = 72
    readiness_level: str = "HIGH"
    rhr: int | None = 52
    bb_wake: int | None = 75
    stress_avg: int | None = 30
    steps: int | None = 8000
    load_meeting_min: int | None = 120
    load_meetings: int | None = 3
    load_late_msgs: int | None = 0
    load_bookings: int | None = 20
    load_alerts: int | None = 2


def test_findings_need_n_and_speak_numbers():
    start = date(2026, 10, 1)
    rows = [Row(start + timedelta(days=i), load_meeting_min=30 * (i % 6),
                stress_avg=20 + 4 * (i % 6) + (i % 2)) for i in range(30)]
    fs = health.findings(rows)
    top = fs[0]
    assert top.pair.x == "load_meeting_min" and top.pair.y == "stress_avg" and top.rho > 0.8
    line = health.finding_line(top)
    assert line.startswith("⚠️ Більше часу в зустрічах") and "проти" in line and "30 дн." in line
    assert health.findings(rows[:10]) == []


def test_advice_and_card():
    base = health.baseline([Row(date(2026, 12, d)) for d in range(1, 20)])
    tired = Row(date(2026, 12, 20), readiness=38, readiness_level="LOW",
                sleep_sec=5 * 3600, rhr=59)
    tips = health.advice(tired, base, (6, 300))
    assert len(tips) <= 3 and "до обіду" in tips[0]
    assert any("Недосип" in t for t in tips) and any("Пульс спокою +7" in t for t in tips)
    fresh = Row(date(2026, 12, 20), readiness=85)
    assert "стратегії" in health.advice(fresh, base, (0, 0))[0]
    card = health.card_text(tired, base, (6, 300), Row(date(2026, 12, 19)))
    assert card.startswith("🔴 <b>⌚ Готовність 38/100 · низька</b>")
    assert "😴 Сон 5:00" in card and "6 зустрічей" in card and "5:00 у календарі" in card
    assert "(+7)" in card and "Учора стрес 30" in card


def test_trends_and_weekday():
    today = date(2026, 12, 20)
    rows = [Row(today - timedelta(days=i), sleep_sec=(6 if i < 7 else 8) * 3600,
                stress_avg=20 + (10 if (today - timedelta(days=i)).weekday() == 0 else 0))
            for i in range(28)]
    lines = health.trend_lines(rows, 7, today)
    assert lines[0].startswith("😴 сон: 6:00 (↓25% ⚠️)")
    assert "пн" in health.weekday_line(rows)


# ---------- fleet ----------

def _gql(*svcs):
    return {"me": {"workspaces": [{"projects": {"edges": [{"node": {
        "name": "Chatty", "services": {"edges": [
            {"node": {"id": sid, "name": name, "serviceInstances": {"edges": [
                {"node": {"environmentId": "env", "latestDeployment":
                          {"id": dep, "status": st}}}]}}}
            for sid, name, dep, st in svcs]}}}]}}]}}


def test_fleet_pages_once_and_recovers(monkeypatch):
    monkeypatch.setattr(settings, "fleet_ignore", "function-bun")
    s1 = fleet.parse(_gql(("a", "avia-bot", "d1", "SUCCESS"), ("b", "function-bun", "x", "CRASHED")))
    assert [s["service"] for s in s1] == ["avia-bot"]
    down, up, st = fleet.diff({}, s1)
    assert down == [] and up == []
    s2 = fleet.parse(_gql(("a", "avia-bot", "d2", "CRASHED")))
    down, up, st = fleet.diff(st, s2)
    assert [d["deployment"] for d in down] == ["d2"]
    down, up, st = fleet.diff(st, s2)                  # same deployment: silent
    assert down == []
    down, up, st = fleet.diff(st, fleet.parse(_gql(("a", "avia-bot", "d3", "SUCCESS"))))
    assert [u["service"] for u in up] == ["avia-bot"]


def test_fleet_broken_before_first_look_pages_once():
    s = fleet.parse(_gql(("a", "hrm", "d9", "FAILED")))
    down, up, st = fleet.diff({}, s)
    assert len(down) == 1
    down, up, _ = fleet.diff(st, s)
    assert down == []


# ---------- storage ----------

async def test_upsert_keeps_known_values(db):
    d = date(2026, 12, 20)
    await garmin.upsert(db, 111, d, garmin.parse_day(SUMMARY, SLEEP, HRV, READY))
    await db.commit()
    await garmin.upsert(db, 111, d, garmin.parse_day(None, None, None, None))
    await db.commit()
    rows = await health.rows_between(db, 111, d, d)
    assert len(rows) == 1 and rows[0].sleep_sec == 26100 and rows[0].domain == "personal"
    card = await health.morning_card(db, 111, d)
    assert card and "Готовність 74/100" in card


# ---------- the scheduler job ----------

async def test_tick_syncs_morning_sends_card_once_and_backs_off(db, monkeypatch):
    from app.core import attention
    from app.models import AppState
    calls = []
    monkeypatch.setattr(garmin, "configured", lambda: True)
    monkeypatch.setattr(settings, "garmin_backfill_days", 0)

    async def fake_sync(db_, uid, days):
        calls.append(list(days))
        for d in days:
            await garmin.upsert(db_, uid, d, garmin.parse_day(SUMMARY, SLEEP, HRV, READY))
        await db_.commit()
        return len(days)

    async def no_load(*a, **k):
        return None
    monkeypatch.setattr(garmin, "sync", fake_sync)
    monkeypatch.setattr(health, "fill_workload", no_load)
    monkeypatch.setattr(health, "meetings_today", no_load)
    monkeypatch.setattr(garmin, "today_local", lambda: date(2026, 12, 21))
    cards = []

    async def send(text):
        cards.append(text)

    def at(h, m=0):
        return datetime(2026, 12, 21, h, m, tzinfo=KYIV).astimezone(timezone.utc)

    await health.tick(111, send, now_utc=at(6, 0))
    assert calls and date(2026, 12, 21) in calls[0]
    assert cards == []                                  # before the brief time
    await health.tick(111, send, now_utc=at(7, 40))     # brief has not run yet
    assert cards == []
    db.add(AppState(key="last_brief", value="2026-12-21"))
    await db.commit()
    await health.tick(111, send, now_utc=at(7, 41))
    await health.tick(111, send, now_utc=at(7, 42))
    assert len(cards) == 1 and "Готовність 74/100" in cards[0]
    assert await health.card_for_brief(111) is None     # already delivered

    # a login problem: one quiet note, then no retries for a day
    async def refused(*a, **k):
        raise garmin.GarminUnavailable("needs_mfa")
    monkeypatch.setattr(garmin, "sync", refused)
    sent = []

    async def sink(chat, html, loud, ev):
        sent.append((chat, html, loud))
    attention.set_sink(sink)
    try:
        st = await garmin.load_state(db)
        st.pop("sync_at", None)
        await garmin.save_state(db, st)
        await health.tick(111, send, now_utc=at(9, 0))
        await health.tick(111, send, now_utc=at(10, 30))
        assert len(sent) == 1 and "/garmin_code" in sent[0][1] and sent[0][2] is False
        assert (await garmin.load_state(db))["last_error"] == "needs_mfa"
    finally:
        attention.set_sink(None)


def test_mini_app_script_parses(tmp_path):
    """The page is a Python string: «\\'» in it collapses to «'» and one bad
    quote kills the whole Mini App script (found in R16: the ⚡ tab's
    «зв'язку» had broken every tab). Checked with node when available."""
    import re
    import shutil
    import subprocess
    from app.webapp.page import PAGE_HTML
    js = re.findall(r"<script>(.*?)</script>", PAGE_HTML, re.S)[-1]
    assert "renderHlt" in js and "/webapp/api/health" in js
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    f = tmp_path / "page.js"
    f.write_text(js, encoding="utf-8")
    r = subprocess.run([node, "--check", str(f)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[:300]
