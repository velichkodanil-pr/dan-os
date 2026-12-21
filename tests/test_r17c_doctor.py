"""R17c — early warnings, labs, screening, month in review.

Pins: «illness» needs RHR ≥ +5 two days AND HRV below corridor; +10 alone is
P1; low SpO2 must repeat 3 nights; lab parsing recomputes L/H from the
reference range and never trusts a future date; labs go to lab_results and
NOT to the knowledge base; a re-sent report updates in place; screening
honours age / sex and takes «done» from lab names or /checkup; the tick
emits each signal once a day and the month report once on the 1st.
"""
import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from app.core import attention, chat_tools, doctor, garmin, health, trainer

KYIV = ZoneInfo("Europe/Kyiv")
TODAY = date(2026, 12, 20)


def _rows(n=30, **today):
    out = []
    for i in range(n, 0, -1):
        out.append(SimpleNamespace(day=TODAY - timedelta(days=i), rhr=52, hrv_night=52,
                                   hrv_low=44, hrv_status="BALANCED", sleep_sec=27000,
                                   spo2_avg=95, spo2_low=90))
    t = dict(day=TODAY, rhr=52, hrv_night=52, hrv_low=44, hrv_status="BALANCED",
             sleep_sec=27000, spo2_avg=95, spo2_low=90)
    t.update(today)
    out.append(SimpleNamespace(**t))
    return out


def test_flags_quiet_when_normal():
    assert doctor.flags(_rows(), TODAY) == []


def test_flags_illness_needs_two_days_and_hrv():
    rows = _rows(rhr=58, hrv_night=40)
    assert doctor.flags(rows, TODAY) == []            # one day only
    rows[-2].rhr = 58
    f = doctor.flags(rows, TODAY)
    assert [x.key for x in f] == ["illness"] and f[0].level == 2
    rows = _rows(rhr=58)
    rows[-2].rhr = 58                                  # HRV fine → no flag
    assert doctor.flags(rows, TODAY) == []


def test_flags_rhr_jump_is_p1():
    f = doctor.flags(_rows(rhr=63), TODAY)
    assert f[0].key == "rhr_jump" and f[0].level == 1 and "лікаря" in f[0].body


def test_flags_spo2_and_sleep_debt():
    rows = _rows(spo2_avg=90, spo2_low=82)
    assert not any(x.key == "spo2" for x in doctor.flags(rows, TODAY))
    for r in rows[-3:]:
        r.spo2_avg = 90
    assert any(x.key == "spo2" and x.level == 1 for x in doctor.flags(rows, TODAY))
    rows = _rows()
    for r in rows[-5:]:
        r.sleep_sec = 5 * 3600
    assert any(x.key == "sleep_debt" for x in doctor.flags(rows, TODAY))


def test_parse_labs_flags_and_dates():
    taken, items, summary = doctor.parse_labs({
        "taken_on": "2027-05-01", "summary": "Феритин низький.",
        "items": [{"name": "Феритин", "value": "18,5", "unit": "нг/мл", "ref_low": 30,
                   "ref_high": 400, "flag": ""},
                  {"name": "Глюкоза", "value": 5.0, "ref_low": 3.9, "ref_high": 5.5,
                   "flag": "H"},
                  {"name": "Феритин", "value": 1},
                  {"name": "", "value": 1}, "junk"]}, TODAY)
    assert taken == TODAY                              # future date refused
    assert [i["name"] for i in items] == ["Феритин", "Глюкоза"]
    assert items[0]["value"] == 18.5 and items[0]["flag"] == "L"
    assert items[1]["flag"] == ""                      # model said H, range says no
    assert summary


def test_lab_blocks_prefers_text():
    b = doctor.lab_blocks("a.pdf", b"%PDF", "x" * 300)
    assert b[0]["type"] == "text"
    assert doctor.lab_blocks("a.pdf", b"%PDF", "")[0]["type"] == "document"
    assert doctor.lab_blocks("lab.jpg", b"\xff\xd8", None)[0]["type"] == "image"


def test_is_lab_caption():
    assert doctor.is_lab_caption("/lab") and doctor.is_lab_caption("Аналізи за листопад")
    assert not doctor.is_lab_caption("фото з відпустки") and not doctor.is_lab_caption(None)


def test_screening_age_sex_and_done():
    labs = [SimpleNamespace(name="Холестерин загальний", taken_on=date(2026, 3, 1)),
            SimpleNamespace(name="Гемоглобін", taken_on=date(2025, 1, 1))]
    sc = {s["key"]: s for s in doctor.screening(39, "MALE", doctor.lab_screen_dates(labs),
                                                {"dentist": "2026-11-15"}, TODAY)}
    assert "colon" not in sc and "psa" not in sc and "ecg" in sc
    assert sc["lipids"]["overdue"] is False and sc["blood"]["overdue"] is True
    assert sc["dentist"]["due"] == date(2027, 5, 15)
    assert "psa" in {s["key"] for s in doctor.screening(55, "MALE", {}, {}, TODAY)}
    assert "psa" not in {s["key"] for s in doctor.screening(55, "FEMALE", {}, {}, TODAY)}


async def test_handle_lab_stores_outside_knowledge_base(db, monkeypatch):
    from app.models import Document, LabResult
    reply = {"taken_on": "2026-11-10", "summary": "Феритин низький — до терапевта.",
             "items": [{"name": "Феритин", "value": 18, "unit": "нг/мл", "ref_low": 30,
                        "ref_high": 400}, {"name": "Гемоглобін", "value": 150,
                                           "unit": "г/л", "ref_low": 130, "ref_high": 170}]}
    calls = []

    async def fake_model(system, content, max_tokens=2500):
        calls.append(content)
        return json.dumps(reply, ensure_ascii=False)
    monkeypatch.setattr(trainer, "_call_model", fake_model)
    text = await doctor.handle_lab(db, 111, "lab.jpg", b"\xff\xd8fake", TODAY)
    assert "поза нормою 1" in text and "Феритин" in text and "Я не лікар" in text
    assert calls[0][0]["type"] == "image"
    reply["items"][0]["value"] = 25
    text = await doctor.handle_lab(db, 111, "lab.jpg", b"\xff\xd8fake", TODAY)
    n = (await db.execute(select(func.count()).select_from(LabResult))).scalar()
    assert n == 2                                         # updated in place
    assert (await db.execute(select(func.count()).select_from(Document))).scalar() == 0
    card = await doctor.doctor_text(db, 111, TODAY)
    assert "Останні аналізи" in card and "Профілактика" in card
    assert "Загальний аналіз крові · було 11.2026" in card


async def test_checkup_and_tool(db, monkeypatch):
    assert "Не знаю" in await doctor.mark_checkup(db, "brain", TODAY)
    assert "Стоматолог" in await doctor.mark_checkup(db, "dentist", TODAY)
    monkeypatch.setattr(garmin, "today_local", lambda: TODAY)
    await garmin.upsert(db, 111, TODAY, {"sleep_sec": 27000, "rhr": 52})
    await db.commit()
    out = json.loads(await chat_tools.run_tool(db, 111, "personal", "health_garmin", {}))
    assert "Стоматолог" not in out["doctor"]["screening_due"]
    assert "Загальний аналіз крові" in out["doctor"]["screening_due"]


def test_month_report():
    def r(day, **kw):
        d = dict(day=day, vo2max=None, rhr=52, weight_kg=None, sleep_sec=27000, hrv_night=50)
        d.update(kw)
        return SimpleNamespace(**d)
    cur = [r(date(2026, 11, 1), vo2max=47.0, weight_kg=84.0, rhr=51)]
    prev = [r(date(2026, 10, 1), vo2max=46.0, weight_kg=85.0, rhr=54)]
    acts = [SimpleNamespace(duration_sec=3600)] * 3
    text = doctor.month_report(cur, prev, acts, [], date(2026, 11, 1))
    assert "листопад 2026" in text and "VO2max 47 (+1)" in text
    assert "Пульс спокою 51 (-3)" in text and "Вага 84.0 кг (-1.0)" in text
    assert "Тренувань 3 · 3.0 год" in text


async def test_tick_emits_once_a_day_and_month_once(db, monkeypatch):
    sent, emitted = [], []

    async def send(text):
        sent.append(text)

    async def fake_emit(kind, title, body="", **kw):
        emitted.append((kind, title, kw.get("dedupe")))
        return "owner"
    monkeypatch.setattr(attention, "emit", fake_emit)
    for i in range(30, 0, -1):
        await garmin.upsert(db, 111, TODAY - timedelta(days=i),
                            {"sleep_sec": 27000, "rhr": 52, "hrv_night": 52, "hrv_low": 44})
    await garmin.upsert(db, 111, TODAY, {"sleep_sec": 27000, "rhr": 64, "hrv_night": 40,
                                         "hrv_low": 44})
    await db.commit()

    def at(d, h):
        return datetime(d.year, d.month, d.day, h, tzinfo=KYIV).astimezone(timezone.utc)
    await doctor.tick(111, send, now=at(TODAY, 8))
    await doctor.tick(111, send, now=at(TODAY, 9))
    assert [e[0] for e in emitted] == ["health.alert"]
    first = date(2027, 1, 1)
    await doctor.tick(111, send, now=at(first, 9))
    assert sent == []
    await doctor.tick(111, send, now=at(first, 10))
    await doctor.tick(111, send, now=at(first, 11))
    assert len(sent) == 1 and "грудень 2026" in sent[0]


def test_attention_kinds():
    assert attention.kind_of("health.alert").level == attention.P1
    assert attention.kind_of("health.flag").level == attention.P2


def test_parse_day_spo2():
    d = garmin.parse_day(None, None, None, None, {"avgSleepSpO2": 94, "lowestSpO2": 86})
    assert d["spo2_avg"] == 94 and d["spo2_low"] == 86
    assert garmin.parse_day(None, None, None, None, {"averageSpO2": 0})["spo2_avg"] is None
    _ = health


def test_flags_review_fixes():
    # SpO2: low nights must fall inside the last 7 calendar days, not the last 7 rows
    rows = [SimpleNamespace(day=TODAY - timedelta(days=d), rhr=52, hrv_night=52, hrv_low=44,
                            hrv_status="BALANCED", sleep_sec=27000, spo2_avg=90, spo2_low=82)
            for d in (30, 20, 0)]
    assert not any(x.key == "spo2" for x in doctor.flags(rows, TODAY))
    # RHR baseline needs 10 real measurements, not 10 rows
    rows = _rows(rhr=63)
    for r in rows[:-1]:
        r.rhr = None
    rows[5].rhr = 50
    assert not any(x.key == "rhr_jump" for x in doctor.flags(rows, TODAY))


def test_hba1c_is_not_a_blood_count():
    labs = [SimpleNamespace(name="Глікований гемоглобін (HbA1c)", taken_on=date(2026, 12, 1))]
    done = doctor.lab_screen_dates(labs)
    assert "glucose" in done and "blood" not in done


def test_split_message_respects_telegram_limit():
    text = "\n".join(f"⬆️ Показник {i}: " + "x" * 90 for i in range(100))
    parts = doctor.split_message(text)
    assert len(parts) > 1 and all(len(p) <= 3800 for p in parts)
    assert "\n".join(parts) == text
    assert doctor.split_message("short") == ["short"]


async def test_tool_returns_doctor_without_garmin_rows(db, monkeypatch):
    monkeypatch.setattr(garmin, "today_local", lambda: TODAY)
    await doctor.mark_checkup(db, "dentist", TODAY)
    out = json.loads(await chat_tools.run_tool(db, 111, "personal", "health_garmin", {}))
    assert "note" in out and "screening_due" in out["doctor"]


async def test_month_report_retried_after_failed_send(db, monkeypatch):
    calls = []

    async def flaky(text):
        calls.append(text)
        if len(calls) == 1:
            raise RuntimeError("telegram down")
    await garmin.upsert(db, 111, date(2026, 12, 5), {"sleep_sec": 27000, "rhr": 52})
    await db.commit()
    first = datetime(2027, 1, 1, 10, tzinfo=KYIV).astimezone(timezone.utc)
    await doctor.tick(111, flaky, now=first)
    await doctor.tick(111, flaky, now=first + timedelta(minutes=30))
    await doctor.tick(111, flaky, now=first + timedelta(hours=1))
    assert len(calls) == 2


def test_spo2_line():
    rows = _rows()
    line = doctor.spo2_line(rows, TODAY)
    assert "20.12: 95%, мінімум 90%" in line and "за 7 ночей у середньому 95%" in line
    for r in rows:
        r.spo2_avg = r.spo2_low = None
    assert "даних немає" in doctor.spo2_line(rows, TODAY)
    rows[-1].spo2_avg, rows[-1].spo2_low = 94, None
    assert doctor.spo2_line(rows, TODAY) == "🫁 SpO2 уночі 20.12: 94%"
