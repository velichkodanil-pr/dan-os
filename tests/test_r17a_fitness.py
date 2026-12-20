"""R17a — the coach's data from Garmin: profile, training status, activities.

Pins: user-settings weight in grams → kg, age from the birth date, lactate
threshold pace from Garmin's ÷10 speed; training status read from the
primary device; activities keep numbers + type key and NEVER the activity
name; sync is idempotent (garmin_id) and fills weight / VO2max / loads on
health_daily; /coach speaks in our numbers and asks only what Garmin cannot
know; /coach_note refuses secrets; the chat tool is personal-only and carries
the fitness block.
"""
import json
from datetime import date

from app.core import chat_tools, fitness, garmin, health
from app.models import AppState, FitnessActivity

TODAY = date(2026, 12, 20)

PROFILE = {"userData": {"gender": "MALE", "weight": 84500.0, "height": 182.0,
                        "birthDate": "1987-05-14", "vo2MaxRunning": 47,
                        "vo2MaxCycling": None, "lactateThresholdHeartRate": 166,
                        "lactateThresholdSpeed": 0.33}}
STATUS = {
    "mostRecentVO2Max": {"generic": {"vo2MaxPreciseValue": 47.3, "vo2MaxValue": 47,
                                     "fitnessAge": 33}},
    "mostRecentTrainingStatus": {"latestTrainingStatusData": {
        "111": {"primaryTrainingDevice": False, "trainingStatus": 1,
                "trainingStatusFeedbackPhrase": "DETRAINING_1"},
        "222": {"primaryTrainingDevice": True, "trainingStatus": 7,
                "trainingStatusFeedbackPhrase": "PRODUCTIVE_2",
                "acuteTrainingLoadDTO": {"dailyTrainingLoadAcute": 412,
                                         "dailyTrainingLoadChronic": 350,
                                         "dailyAcuteChronicWorkloadRatio": 1.18,
                                         "acwrStatus": "OPTIMAL"}}}},
    "mostRecentTrainingLoadBalance": {"metricsTrainingLoadBalanceDTOMap": {
        "222": {"primaryTrainingDevice": True, "monthlyLoadAerobicLow": 500,
                "monthlyLoadAerobicHigh": 300, "monthlyLoadAnaerobic": 40,
                "trainingBalanceFeedbackPhrase": "AEROBIC_HIGH_SHORTAGE"}}},
}
RUN = {"activityId": 9001, "activityName": "Пробіжка з Олею до лікарні",
       "startTimeLocal": "2026-12-18 07:05:00", "startTimeGMT": "2026-12-18 05:05:00",
       "activityType": {"typeKey": "running"}, "duration": 2712.4, "distance": 7020.5,
       "averageHR": 148.0, "maxHR": 171.0, "calories": 560.0,
       "aerobicTrainingEffect": 3.2, "anaerobicTrainingEffect": 0.8,
       "activityTrainingLoad": 112.6, "elevationGain": 41.0,
       "hrTimeInZone_1": 300.0, "hrTimeInZone_2": 1500.0, "hrTimeInZone_3": 700.0,
       "hrTimeInZone_4": 200.0, "hrTimeInZone_5": 0.0}
GYM = {"activityId": 9002, "activityName": "Зал",
       "startTimeLocal": "2026-12-19 19:30:00", "startTimeGMT": "2026-12-19 17:30:00",
       "activityType": {"typeKey": "strength_training"}, "duration": 3300.0,
       "averageHR": 112.0, "activityTrainingLoad": 40.0}
BODY = {"dateWeightList": [{"calendarDate": "2026-12-10", "weight": 85200.0},
                           {"calendarDate": "2026-12-19", "weight": 84300.0}]}


def test_parse_profile_units_and_age():
    p = fitness.parse_profile(PROFILE, TODAY)
    assert p["sex"] == "MALE" and p["age"] == 39 and p["height_cm"] == 182
    assert p["weight_kg"] == 84.5 and p["vo2max_run"] == 47 and p["vo2max_bike"] is None
    assert p["lthr"] == 166 and p["lt_pace_sec_km"] == 303          # 3.3 m/s → 5:03/km
    assert fitness.parse_profile({}, TODAY)["age"] is None


def test_parse_status_uses_primary_device():
    s = fitness.parse_status(STATUS)
    assert s["vo2max"] == 47.3 and s["fitness_age"] == 33
    assert s["status"] == "PRODUCTIVE" and s["load_acute"] == 412
    assert s["load_chronic"] == 350 and s["acwr"] == 1.18
    assert s["load_aero_high"] == 300
    assert fitness.parse_status({})["status"] == ""


def test_parse_activity_drops_the_name():
    a = fitness.parse_activity(RUN)
    assert a["garmin_id"] == 9001 and a["day"] == date(2026, 12, 18)
    assert a["sport"] == "running" and a["duration_sec"] == 2712 and a["distance_m"] == 7020
    assert a["avg_hr"] == 148 and a["train_load"] == 113 and a["zone_sec"][1] == 1500
    assert "Олею" not in json.dumps(a, default=str)
    assert fitness.parse_activity({"activityName": "x"}) is None
    assert fitness.parse_weights(BODY)[date(2026, 12, 19)] == 84.3


def test_coach_text_numbers_and_only_missing_questions():
    acts = [fitness.parse_activity(RUN), fitness.parse_activity(GYM)]
    text = fitness.coach_text(fitness.parse_profile(PROFILE, TODAY),
                              fitness.parse_status(STATUS), acts, [], TODAY)
    assert "39 р." in text and "182 см" in text and "ІМТ 25.5" in text
    assert "VO2max 47" in text and "фітнес-вік 33" in text and "продуктивний" in text
    assert "2 тренувань" in text and "біг: 1×" in text and "7.0 км" in text
    assert "Головна ціль" in text and "/coach_note" in text
    assert "Вік" not in text                 # Garmin already told us
    assert "Олею" not in text


async def test_sync_is_idempotent_and_fills_daily(db):
    raw = {"profile": PROFILE, "status": STATUS, "activities": [RUN, GYM], "body": BODY}
    r = await fitness.sync(db, 111, TODAY, raw=raw)
    assert r == {"activities": 2, "weights": 2}
    await fitness.sync(db, 111, TODAY, raw=raw)
    acts = await fitness.activities_between(db, 111, date(2026, 12, 1), TODAY)
    assert [a.garmin_id for a in acts] == [9001, 9002]
    assert all(a.domain == "personal" for a in acts)
    rows = {r.day: r for r in await health.rows_between(db, 111, date(2026, 12, 10), TODAY)}
    assert rows[date(2026, 12, 19)].weight_kg == 84.3
    assert rows[TODAY].vo2max == 47.3 and rows[TODAY].load_acute == 412
    assert rows[TODAY].train_status == "PRODUCTIVE"
    snap = await fitness.load_snapshot(db)
    assert snap["profile"]["weight_kg"] == 84.3 and snap["acts_to"] == TODAY.isoformat()
    report = await fitness.coach_report(db, 111, TODAY)
    assert "84.3 кг" in report


async def test_sync_survives_missing_parts(db):
    await fitness.sync(db, 111, TODAY, raw={"profile": PROFILE, "status": None,
                                            "activities": None, "body": None})
    snap = await fitness.load_snapshot(db)
    assert snap["profile"]["age"] == 39 and "acts_to" not in snap


async def test_coach_note_stores_answers_and_refuses_secrets(db):
    assert await fitness.add_intake(db, 111, "  ") == "empty"
    assert await fitness.add_intake(db, 111, "Ціль: напівмарафон у травні, коліно ліве") == "ok"
    bad = "мій ключ sk-ant-api03-" + "A" * 90
    assert await fitness.add_intake(db, 111, bad) == "blocked"
    notes = await fitness.load_intake(db)
    assert len(notes) == 1 and "напівмарафон" in notes[0]["text"]
    row = await db.get(AppState, fitness.INTAKE_KEY)
    assert "sk-ant" not in row.value


async def test_chat_tool_carries_fitness_and_stays_personal(db, monkeypatch):
    monkeypatch.setattr(garmin, "today_local", lambda: TODAY)
    await fitness.sync(db, 111, TODAY, raw={"profile": PROFILE, "status": STATUS,
                                            "activities": [RUN], "body": BODY})
    await fitness.add_intake(db, 111, "Ціль: 10 км до весни")
    out = json.loads(await chat_tools.run_tool(db, 111, "personal", "health_garmin",
                                               {"days": 7}))
    f = out["fitness"]
    assert f["profile"]["age"] == 39 and f["training_status"]["acwr"] == 1.18
    assert f["activities"][0]["sport"] == "running"
    assert f["owner_notes"][0]["text"].startswith("Ціль")
    other = json.loads(await chat_tools.run_tool(db, 111, "travelon", "health_garmin", {}))
    assert other.get("error") == "wrong_domain" and "fitness" not in other


async def test_tick_runs_fitness_after_wellness_sync(db, monkeypatch):
    from datetime import datetime, timezone
    from app.config import settings
    called = []
    monkeypatch.setattr(garmin, "configured", lambda: True)
    monkeypatch.setattr(settings, "garmin_backfill_days", 0)

    async def fake_sync(db_, uid, days):
        return len(days)

    async def fake_fit(db_, uid, today=None, raw=None):
        called.append(uid)
        return {}

    async def nothing(*a, **k):
        return None
    monkeypatch.setattr(garmin, "sync", fake_sync)
    monkeypatch.setattr(fitness, "sync", fake_fit)
    monkeypatch.setattr(health, "fill_workload", nothing)
    now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    await health.tick(111, None, now_utc=now)
    assert called == [111]
    assert (await db.get(FitnessActivity, 1)) is None


async def test_failed_status_call_is_not_todays_measurement(db):
    day1, day2 = date(2026, 12, 19), TODAY
    await fitness.sync(db, 111, day1, raw={"profile": PROFILE, "status": STATUS,
                                           "activities": [], "body": None})
    await fitness.sync(db, 111, day2, raw={"profile": PROFILE, "status": None,
                                           "activities": [], "body": None})
    rows = {r.day: r for r in await health.rows_between(db, 111, day1, day2)}
    assert rows[day1].load_acute == 412 and rows[day1].train_status == "PRODUCTIVE"
    assert rows[day2].load_acute is None and rows[day2].train_status == ""
    assert rows[day2].vo2max == 47                  # fresh profile value, not cached status
    snap = await fitness.load_snapshot(db)
    assert snap["status"]["load_acute"] == 412 and snap["status_on"] == day1.isoformat()


async def test_chat_tool_stays_under_budget_with_many_notes_and_days(db, monkeypatch):
    from app.core import garmin as g
    monkeypatch.setattr(g, "today_local", lambda: TODAY)
    for i in range(90):
        d = date.fromordinal(TODAY.toordinal() - i)
        await g.upsert(db, 111, d, {"sleep_sec": 25000 + i, "rhr": 52, "steps": 9000,
                                    "hrv_status": "BALANCED", "readiness": 70})
    acts = [{**RUN, "activityId": 10000 + i,
             "startTimeLocal": f"2026-12-{1 + i % 19:02d} 07:00:00",
             "startTimeGMT": f"2026-12-{1 + i % 19:02d} 05:00:00"} for i in range(60)]
    await fitness.sync(db, 111, TODAY, raw={"profile": PROFILE, "status": STATUS,
                                            "activities": acts, "body": BODY})
    for i in range(12):
        assert await fitness.add_intake(db, 111, f"нотатка {i} " + "х" * 1400) == "ok"
    out = await chat_tools.run_tool(db, 111, "personal", "health_garmin", {"days": 90})
    data = json.loads(out)
    assert "error" not in data and data["fitness"]["profile"]["age"] == 39
    assert len(out) <= 24000 and data["fitness"]["owner_notes"]
    assert data["fitness"]["owner_notes"][-1]["text"].startswith("нотатка 11")
