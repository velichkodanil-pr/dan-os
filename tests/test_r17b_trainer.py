"""R17b — day verdict, weekly plan guardrails, Garmin workout JSON, the tick.

Pins: red on RHR +7 / short sleep / ACWR > 1.5, yellow after a hard day;
the verdict line bends a planned hard session; validate keeps ≤ 2 hard
sessions never on consecutive days, one session a day, and the volume cap;
the workout JSON uses time steps and HR-zone targets with repeat groups;
apply needs a fresh token, uploads + schedules each session and audits;
the tick sends one note per new activity (no backlog on first run) and the
Sunday plan once with buttons.
"""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from app.core import fitness, garmin, health, trainer
from app.core.policy import evaluate

KYIV = ZoneInfo("Europe/Kyiv")
MON = date(2026, 12, 21)
BASE = health.Baseline(7.5 * 3600, 50, 52, 70, 30, 1410, 20)


def _row(**kw):
    d = dict(readiness=75, readiness_level="HIGH", bb_wake=80, rhr=52, hrv_night=52,
             hrv_low=44, hrv_high=58, hrv_status="BALANCED", sleep_sec=7.5 * 3600)
    d.update(kw)
    return SimpleNamespace(**d)


def test_verdict_tiers():
    assert trainer.verdict(_row(), BASE, [], None) == (0, [])
    t, why = trainer.verdict(_row(rhr=59), BASE, [], None)
    assert t == 2 and "пульс спокою +7" in why[0]
    assert trainer.verdict(_row(sleep_sec=4.5 * 3600), BASE, [], None)[0] == 2
    hard = [{"aerobic_te": 4.2}]
    t, why = trainer.verdict(_row(), BASE, hard, None)
    assert t == 1 and "учора важке тренування" in why
    assert trainer.verdict(_row(), BASE, [], {"acwr": 1.6})[0] == 2
    assert trainer.verdict(_row(), BASE, [], {"load_acute": 700, "load_chronic": 500})[0] == 1


def test_verdict_line_bends_the_plan():
    s = {"kind": "intervals", "sport": "running", "title": "Інтервали", "minutes": 45}
    assert "за планом" in trainer.verdict_line(0, [], s)
    assert "заміни на легке" in trainer.verdict_line(1, ["сон"], s)
    assert "перенеси" in trainer.verdict_line(2, ["пульс"], s)
    easy = {"kind": "easy", "sport": "running", "title": "Легкий", "minutes": 40}
    assert "за планом" in trainer.verdict_line(1, ["сон"], easy)


def _s(day, kind="easy", minutes=40, sport="running"):
    return {"date": (MON + timedelta(days=day)).isoformat(), "sport": sport, "kind": kind,
            "title": kind, "minutes": minutes,
            "steps": [{"type": "steady", "minutes": minutes, "zone": 2}]}


def test_validate_guardrails():
    raw = [_s(0, "intervals"), _s(1, "tempo"), _s(1, "easy"), _s(3, "intervals"),
           _s(5, "tempo"), _s(6, "long", 150), {"date": "2026-12-30", "kind": "easy"},
           "junk"]
    out, notes = trainer.validate(raw, MON, cap_min=300)
    days = [s["date"] for s in out]
    assert len(days) == len(set(days)) and all("2026-12-21" <= d <= "2026-12-27" for d in days)
    hard = [date.fromisoformat(s["date"]) for s in out if s["kind"] in trainer.HARD_KINDS]
    assert len(hard) <= 2 and all(abs((a - b).days) > 1 for a in hard for b in hard if a != b)
    assert sum(s["minutes"] for s in out) <= 300
    assert notes


def test_volume_cap():
    assert trainer.volume_cap(None) == 180
    assert trainer.volume_cap(4.0) == int(240 * 1.15 + 30)


def test_garmin_workout_json():
    s = trainer.clean_session({
        "date": "2026-12-24", "sport": "running", "kind": "intervals", "title": "5×3",
        "steps": [{"type": "warmup", "minutes": 12, "zone": 2},
                  {"repeat": 5, "steps": [{"type": "work", "minutes": 3, "zone": 4},
                                          {"type": "recovery", "minutes": 2, "zone": 1}]},
                  {"type": "cooldown", "minutes": 8, "zone": 1}]}, MON, MON + timedelta(6))
    w = trainer.garmin_workout(s)
    assert w["sportType"]["sportTypeKey"] == "running"
    assert w["estimatedDurationInSecs"] == (12 + 25 + 8) * 60
    steps = w["workoutSegments"][0]["workoutSteps"]
    assert steps[0]["stepType"]["stepTypeKey"] == "warmup" and steps[0]["endConditionValue"] == 720
    assert steps[0]["targetType"]["workoutTargetTypeKey"] == "heart.rate.zone"
    assert steps[0]["zoneNumber"] == 2
    rep = steps[1]
    assert rep["type"] == "RepeatGroupDTO" and rep["numberOfIterations"] == 5
    assert [x["stepOrder"] for x in rep["workoutSteps"]] == [3, 4]
    assert steps[2]["stepOrder"] == 5
    gym = trainer.garmin_workout(trainer.clean_session(_s(2, sport="strength"), MON,
                                                       MON + timedelta(6)))
    assert gym["sportType"]["sportTypeKey"] == "cardio_training"
    assert "DAN.OS" in w["workoutName"]


def test_plan_text_and_default_plan():
    sessions, _ = trainer.validate(trainer.default_plan(MON, 3.0), MON, 400)
    text = trainer.plan_text({"week_start": MON.isoformat(), "sessions": sessions,
                              "focus": "База", "notes": [], "source": "rules"})
    assert "План тренувань" in text and "Чт 24.12" in text and "5×[" in text


def test_week_start_for():
    assert trainer.week_start_for(date(2026, 12, 20)) == MON            # Sunday → next
    assert trainer.week_start_for(date(2026, 12, 23)) == MON


def test_policy_workout_schedule():
    d = evaluate("workout.schedule")
    assert d.allowed and d.confirmation_required and d.level == "L3"


class FakeGarmin:
    def __init__(self):
        self.uploaded, self.scheduled = [], []

    def upload_workout(self, w):
        self.uploaded.append(w)
        return {"workoutId": 500 + len(self.uploaded)}

    def schedule_workout(self, wid, d):
        self.scheduled.append((wid, d))
        return {}


async def test_preview_and_apply(db, monkeypatch):
    from sqlalchemy import select
    from app.models import AuditRecord
    res = await trainer.preview(db, 111, MON, date(2026, 12, 20))
    assert res["token"] and "План тренувань" in res["text"]
    assert "Модель недоступна" in res["text"]
    g = FakeGarmin()
    assert "застарів" in await trainer.apply(db, 111, "bad", client=g)
    msg = await trainer.apply(db, 111, res["token"], client=g)
    assert "поставив 4" in msg and len(g.scheduled) == 4
    assert g.scheduled[0][1] == "2026-12-22"
    plan = await trainer.current_plan(db)
    assert plan["sessions"][0]["workout_id"] == 501
    assert "застарів" in await trainer.apply(db, 111, res["token"], client=g)   # one use
    a = (await db.execute(select(AuditRecord).where(
        AuditRecord.action == "garmin.workout.schedule"))).scalars().all()
    assert len(a) == 1 and a[0].policy_level == "L3"


async def test_morning_card_has_verdict_line(db, monkeypatch):
    d = date(2026, 12, 21)
    monkeypatch.setattr(health, "meetings_today", lambda *a, **k: _none())
    await garmin.upsert(db, 111, d, {"sleep_sec": 27000, "readiness": 80, "rhr": 52,
                                     "readiness_level": "HIGH"})
    await db.commit()
    card = await health.morning_card(db, 111, d)
    assert "Тренування:" in card and "🟢" in card


async def _none():
    return None


RUN = {"activityId": 9001, "startTimeLocal": "2026-12-21 07:05:00",
       "startTimeGMT": "2026-12-21 05:05:00", "activityType": {"typeKey": "running"},
       "duration": 2700, "distance": 7000, "averageHR": 150, "aerobicTrainingEffect": 3.4,
       "activityTrainingLoad": 110, "hrTimeInZone_1": 300, "hrTimeInZone_2": 1600,
       "hrTimeInZone_3": 600, "hrTimeInZone_4": 200, "hrTimeInZone_5": 0}


async def test_tick_notes_new_workouts_once_and_sunday_plan(db, monkeypatch):
    monkeypatch.setattr(garmin, "configured", lambda: True)
    sent = []

    async def send(text, token):
        sent.append((text, token))

    def at(d, h, m=0):
        return datetime(d.year, d.month, d.day, h, m, tzinfo=KYIV).astimezone(timezone.utc)

    mon = date(2026, 12, 21)
    await fitness.sync(db, 111, mon, raw={"profile": None, "status": None,
                                          "activities": [RUN], "body": None})
    await trainer.tick(111, send, now=at(mon, 9))          # first run: no backlog
    assert sent == []
    await fitness.sync(db, 111, mon, raw={"profile": None, "status": None, "body": None,
                                          "activities": [{**RUN, "activityId": 9002}]})
    await trainer.tick(111, send, now=at(mon, 10))
    await trainer.tick(111, send, now=at(mon, 11))
    assert len(sent) == 1 and "біг" in sent[0][0] and sent[0][1] is None
    assert "покращує форму" in sent[0][0]
    sun = date(2026, 12, 27)
    sent.clear()
    await trainer.tick(111, send, now=at(sun, 18))          # before plan time
    assert sent == []
    await trainer.tick(111, send, now=at(sun, 19, 40))
    await trainer.tick(111, send, now=at(sun, 20))
    assert len(sent) == 1 and sent[0][1] and "28.12" in sent[0][0]


def test_volume_cap_counts_real_steps_and_repeats():
    out, _ = trainer.validate(trainer.default_plan(MON, None), MON, 60)
    real = sum(trainer.steps_minutes(s["steps"]) for s in out)
    assert real <= 60.5
    assert all(s["minutes"] == round(trainer.steps_minutes(s["steps"])) for s in out)
    s = trainer.clean_session({"date": "2026-12-22", "minutes": 20, "steps": [
        {"type": "steady", "minutes": 70, "zone": 2}]}, MON, MON + timedelta(6))
    assert s["minutes"] == 70                    # what the watch runs, not the claim


def test_workout_note_with_missing_zones():
    a = {"sport": "running", "duration_sec": 1800, "zone_sec": [300, 1500, None, None, None],
         "aerobic_te": 2.5}
    text = trainer.workout_note(a, {"kind": "easy", "sport": "running", "minutes": 30})
    assert "легкі 100%" in text


async def test_apply_double_click_uploads_once(db):
    import asyncio
    res = await trainer.preview(db, 111, MON, date(2026, 12, 20))
    g = FakeGarmin()
    from app import db as database
    async with database.session() as db2:
        a, b = await asyncio.gather(trainer.apply(db, 111, res["token"], client=g),
                                    trainer.apply(db2, 111, res["token"], client=g))
    assert sorted(["поставив" in a, "поставив" in b]) == [False, True]
    assert len(g.uploaded) == 4


async def test_sunday_plan_retried_after_failed_send(db, monkeypatch):
    monkeypatch.setattr(garmin, "configured", lambda: True)
    calls = []

    async def flaky(text, token):
        calls.append(token)
        if len(calls) == 1:
            raise RuntimeError("telegram down")

    def at(h, m=0):
        return datetime(2026, 12, 27, h, m, tzinfo=KYIV).astimezone(timezone.utc)
    await trainer.tick(111, flaky, now=at(19, 40))
    await trainer.tick(111, flaky, now=at(19, 50))     # inside the 30-min back-off
    await trainer.tick(111, flaky, now=at(20, 15))
    await trainer.tick(111, flaky, now=at(21, 0))
    assert len(calls) == 2
