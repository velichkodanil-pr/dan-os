"""R17a Fitness — what Garmin knows about the owner as an athlete.

Read-only, personal domain. On top of R16's daily wellness rows this keeps:
- the profile (sex, age, height, weight, VO2max, lactate threshold) and the
  training status (acute / chronic load, ACWR, Garmin's status phrase) as one
  JSON snapshot in app_state `fitness_profile`;
- every activity as a `fitness_activities` row (numbers + Garmin's type key;
  the activity's own name is free text and is NOT stored);
- weight, VO2max, loads and status per day on `health_daily`.

`/coach` shows it all and asks only what Garmin cannot know (goal, health,
labs, time); the answers go to `/coach_note` → app_state `coach_intake`.
Nothing here is logged except counts and Garmin's error class.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.config import settings

logger = logging.getLogger(__name__)

PROFILE_KEY = "fitness_profile"
INTAKE_KEY = "coach_intake"
SYNC_EVERY_MIN = 60     # activities feed the after-workout note
INTAKE_MAX = 40
NOTE_MAX = 1500
TOOL_ACTS = 25             # activities in the chat-tool payload
TOOL_NOTES_CHARS = 4000    # owner notes in the chat-tool payload (newest first)

SPORT_UA = {
    "running": "біг", "treadmill_running": "біг (доріжка)", "trail_running": "трейл",
    "track_running": "біг (стадіон)", "indoor_running": "біг (зал)",
    "cycling": "вело", "road_biking": "вело (шосе)", "mountain_biking": "МТБ",
    "indoor_cycling": "велотренажер", "virtual_ride": "вело (віртуальне)",
    "gravel_cycling": "вело (гравій)",
    "lap_swimming": "басейн", "open_water_swimming": "плавання (відкрита вода)",
    "swimming": "плавання",
    "walking": "ходьба", "hiking": "похід", "casual_walking": "прогулянка",
    "strength_training": "силове", "cardio": "кардіо", "hiit": "HIIT",
    "yoga": "йога", "pilates": "пілатес", "breathwork": "дихання",
    "elliptical": "еліпс", "stair_climbing": "сходи", "indoor_rowing": "гребля (зал)",
    "rowing": "гребля", "resort_skiing_snowboarding_ws": "лижі/сноуборд",
    "resort_skiing": "лижі", "resort_snowboarding": "сноуборд",
    "backcountry_skiing": "скітур", "cross_country_skiing_ws": "бігові лижі",
    "tennis": "теніс", "padel": "падел", "multi_sport": "мультиспорт",
    "fitness_equipment": "тренажери", "other": "інше",
}

STATUS_UA = {
    "PRODUCTIVE": "продуктивний", "MAINTAINING": "підтримання",
    "RECOVERY": "відновлення", "UNPRODUCTIVE": "непродуктивний",
    "DETRAINING": "втрата форми", "OVERREACHING": "перевантаження",
    "PEAKING": "пік форми", "STRAINED": "напруження", "NO_STATUS": "немає статусу",
}

# what Garmin cannot know — /coach asks only these
QUESTIONS = (
    "🎯 Головна ціль на 3–6 місяців (схуднути, витривалість — напр. 10 км чи "
    "напівмарафон, сила, енергія й сон, чи поєднання)",
    "🩺 Хронічні хвороби, ліки, травми, обмеження (спина, коліна, серце, тиск)",
    "🧪 Коли останні аналізи крові / чекап; що там було не в нормі",
    "⏱ Скільки часу реально є на тиждень і в які дні / години",
    "🗣 Який тренер потрібен: м'який чи вимогливий",
)


def tz() -> ZoneInfo:
    return ZoneInfo(settings.tz_name)


def _num(v) -> float | None:
    try:
        if v is None or isinstance(v, bool):
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _int(v) -> int | None:
    f = _num(v)
    return int(round(f)) if f is not None else None


def _pos(v) -> float | None:
    f = _num(v)
    return f if f is not None and f > 0 else None


# ---------- pure parsing ----------

def age_on(birth: str | None, today: date) -> int | None:
    try:
        b = date.fromisoformat(str(birth)[:10])
    except (TypeError, ValueError):
        return None
    years = today.year - b.year - ((today.month, today.day) < (b.month, b.day))
    return years if 10 <= years <= 110 else None


def parse_profile(user_settings: dict | None, today: date) -> dict:
    """Garmin user-settings → profile fields. Weight comes in grams."""
    u = (user_settings or {}).get("userData") or {}
    weight = _pos(u.get("weight"))
    sex = str(u.get("gender") or "").upper()
    lt_speed = _pos(u.get("lactateThresholdSpeed"))       # m/s (Garmin ×0.1 quirk)
    return {
        "sex": sex if sex in ("MALE", "FEMALE") else "",
        "age": age_on(u.get("birthDate"), today),
        "height_cm": _int(_pos(u.get("height"))),
        "weight_kg": round(weight / 1000, 1) if weight and weight > 1000 else
                     (round(weight, 1) if weight else None),
        "vo2max_run": _int(_pos(u.get("vo2MaxRunning"))),
        "vo2max_bike": _int(_pos(u.get("vo2MaxCycling"))),
        "lthr": _int(_pos(u.get("lactateThresholdHeartRate"))),
        "lt_pace_sec_km": _lt_pace(lt_speed),
    }


def _lt_pace(speed) -> int | None:
    """Garmin keeps lactate-threshold speed as m/s ÷ 10 in user settings."""
    if not speed:
        return None
    mps = speed * 10 if speed < 1.5 else speed
    return int(round(1000 / mps)) if 1.5 <= mps <= 8 else None


def _primary(dto_map: dict | None) -> dict:
    """Garmin keys training status by device id; take the primary device."""
    if not isinstance(dto_map, dict) or not dto_map:
        return {}
    vals = [v for v in dto_map.values() if isinstance(v, dict)]
    return next((v for v in vals if v.get("primaryTrainingDevice")), vals[0] if vals else {})


def parse_status(ts: dict | None) -> dict:
    """Garmin training-status answer → VO2max, fitness age, loads, status."""
    t = ts or {}
    vo2 = ((t.get("mostRecentVO2Max") or {}).get("generic") or {})
    st = _primary(((t.get("mostRecentTrainingStatus") or {})
                   .get("latestTrainingStatusData")))
    acute = st.get("acuteTrainingLoadDTO") or {}
    bal = _primary(((t.get("mostRecentTrainingLoadBalance") or {})
                    .get("metricsTrainingLoadBalanceDTOMap")))
    phrase = str(st.get("trainingStatusFeedbackPhrase") or "")
    key = phrase.split("_")[0] if phrase else ""
    acwr = _num(acute.get("dailyAcuteChronicWorkloadRatio"))
    return {
        "vo2max": _num(vo2.get("vo2MaxPreciseValue")) or _num(vo2.get("vo2MaxValue")),
        "fitness_age": _int(vo2.get("fitnessAge")),
        "status": key if key in STATUS_UA else "",
        "status_phrase": phrase[:60],
        "load_acute": _int(acute.get("dailyTrainingLoadAcute")),
        "load_chronic": _int(acute.get("dailyTrainingLoadChronic")),
        "acwr": round(acwr, 2) if acwr is not None else None,
        "acwr_status": str(acute.get("acwrStatus") or "")[:24],
        "load_aero_low": _int(bal.get("monthlyLoadAerobicLow")),
        "load_aero_high": _int(bal.get("monthlyLoadAerobicHigh")),
        "load_anaerobic": _int(bal.get("monthlyLoadAnaerobic")),
        "balance_phrase": str(bal.get("trainingBalanceFeedbackPhrase") or "")[:60],
    }


def _parse_local(s) -> datetime | None:
    try:
        return datetime.fromisoformat(str(s).replace(" ", "T")[:19])
    except (TypeError, ValueError):
        return None


def parse_activity(a: dict) -> dict | None:
    """One activity of Garmin's list → a fitness_activities row (no name)."""
    if not isinstance(a, dict) or not a.get("activityId"):
        return None
    local = _parse_local(a.get("startTimeLocal"))
    gmt = _parse_local(a.get("startTimeGMT"))
    if local is None and gmt is None:
        return None
    day = (local or gmt.replace(tzinfo=timezone.utc).astimezone(tz())).date()
    zones = [_int(a.get(f"hrTimeInZone_{i}")) or 0 for i in range(1, 6)]
    return {
        "garmin_id": int(a["activityId"]),
        "day": day,
        "start_at": gmt.replace(tzinfo=timezone.utc) if gmt else None,
        "sport": str((a.get("activityType") or {}).get("typeKey") or "other")[:48],
        "duration_sec": _int(a.get("duration")),
        "distance_m": _int(_pos(a.get("distance"))),
        "avg_hr": _int(_pos(a.get("averageHR"))),
        "max_hr": _int(_pos(a.get("maxHR"))),
        "calories": _int(_pos(a.get("calories"))),
        "aerobic_te": _num(a.get("aerobicTrainingEffect")),
        "anaerobic_te": _num(a.get("anaerobicTrainingEffect")),
        "train_load": _int(a.get("activityTrainingLoad")),
        "elev_gain_m": _int(_pos(a.get("elevationGain"))),
        "zone_sec": zones if any(z for z in zones) else None,
    }


def parse_weights(body: dict | None) -> dict[date, float]:
    """Body composition answer → {day: kg} (last weigh-in of the day wins)."""
    out: dict[date, float] = {}
    for w in (body or {}).get("dateWeightList") or []:
        if not isinstance(w, dict):
            continue
        g = _pos(w.get("weight"))
        try:
            d = date.fromisoformat(str(w.get("calendarDate"))[:10])
        except (TypeError, ValueError):
            continue
        if g:
            out[d] = round(g / 1000, 1) if g > 1000 else round(g, 1)
    return out


# ---------- summaries (pure) ----------

def sport_name(key: str) -> str:
    return SPORT_UA.get(key or "", (key or "інше").replace("_", " "))


def hm(sec: int | float | None) -> str:
    if not sec:
        return "0 хв"
    m = int(round(sec / 60))
    return f"{m // 60} год {m % 60:02d} хв" if m >= 60 else f"{m} хв"


def summarize(acts: list, today: date, days: int = 28) -> dict:
    """Training of the last `days` days: per sport, totals, zones, per week."""
    lo = today - timedelta(days=days - 1)
    rows = [a for a in acts if lo <= _get(a, "day") <= today]
    by: dict[str, dict] = {}
    zones = [0] * 5
    for a in rows:
        s = by.setdefault(_get(a, "sport") or "other",
                          {"n": 0, "sec": 0, "m": 0, "load": 0})
        s["n"] += 1
        s["sec"] += _get(a, "duration_sec") or 0
        s["m"] += _get(a, "distance_m") or 0
        s["load"] += _get(a, "train_load") or 0
        for i, z in enumerate(_get(a, "zone_sec") or []):
            if i < 5 and z:
                zones[i] += z
    total_sec = sum(s["sec"] for s in by.values())
    zsum = sum(zones)
    return {
        "days": days, "n": len(rows), "sec": total_sec,
        "per_week": round(len(rows) / (days / 7), 1),
        "hours_week": round(total_sec / 3600 / (days / 7), 1),
        "load": sum(s["load"] for s in by.values()),
        "by_sport": sorted(by.items(), key=lambda kv: -kv[1]["sec"]),
        "zones_pct": [round(100 * z / zsum) for z in zones] if zsum else None,
        "active_days": len({_get(a, "day") for a in rows}),
        "last_day": max((_get(a, "day") for a in rows), default=None),
    }


def _get(a, k):
    return a.get(k) if isinstance(a, dict) else getattr(a, k, None)


def bmi(weight_kg, height_cm) -> float | None:
    if not weight_kg or not height_cm:
        return None
    return round(weight_kg / (height_cm / 100) ** 2, 1)


def profile_lines(p: dict, s: dict) -> list[str]:
    """The «what Garmin says about you» block (our numbers only)."""
    out = []
    who = []
    if p.get("sex"):
        who.append("чоловік" if p["sex"] == "MALE" else "жінка")
    if p.get("age"):
        who.append(f"{p['age']} р.")
    if p.get("height_cm"):
        who.append(f"{p['height_cm']} см")
    w = p.get("weight_kg")
    if w:
        b = bmi(w, p.get("height_cm"))
        who.append(f"{w:g} кг" + (f" (ІМТ {b:g})" if b else ""))
    if who:
        out.append("👤 " + " · ".join(who))
    vo2 = s.get("vo2max") or p.get("vo2max_run")
    fit = []
    if vo2:
        fit.append(f"VO2max {vo2:.0f}")
    if p.get("vo2max_bike"):
        fit.append(f"вело {p['vo2max_bike']}")
    if s.get("fitness_age"):
        fit.append(f"фітнес-вік {s['fitness_age']}")
    if p.get("lthr"):
        fit.append(f"ПАНО {p['lthr']} уд/хв")
    if p.get("lt_pace_sec_km"):
        t = p["lt_pace_sec_km"]
        fit.append(f"темп ПАНО {t // 60}:{t % 60:02d}/км")
    if fit:
        out.append("🫀 " + " · ".join(fit))
    load = []
    if s.get("status"):
        load.append("статус: " + STATUS_UA[s["status"]])
    if s.get("load_acute") is not None and s.get("load_chronic"):
        load.append(f"навантаження 7 дн {s['load_acute']} / 28 дн {s['load_chronic']}")
    if s.get("acwr") is not None:
        load.append(f"ACWR {s['acwr']:.2f}")
    if load:
        out.append("📈 " + " · ".join(load))
    return out


def training_lines(sm: dict) -> list[str]:
    if not sm["n"]:
        return [f"🏃 За {sm['days']} днів тренувань у Garmin немає."]
    out = [f"🏃 За {sm['days']} днів: {sm['n']} тренувань ({sm['per_week']:g}/тижд), "
           f"{hm(sm['sec'])} разом, ≈{sm['hours_week']:g} год/тижд, "
           f"активних днів {sm['active_days']}"]
    for key, s in sm["by_sport"][:5]:
        km = f", {s['m'] / 1000:.1f} км" if s["m"] >= 500 else ""
        out.append(f"   · {sport_name(key)}: {s['n']}× · {hm(s['sec'])}{km}")
    z = sm["zones_pct"]
    if z:
        out.append(f"   Зони пульсу: легкі (1–2) {z[0] + z[1]}% · "
                   f"темпо (3) {z[2]}% · важкі (4–5) {z[3] + z[4]}%")
    return out


def coach_text(p: dict | None, s: dict | None, acts: list, intake: list,
               today: date) -> str:
    """/coach — what I already know from Garmin + only the missing questions."""
    p, s = p or {}, s or {}
    lines = ["<b>🏋️ Тренер і лікар · що я знаю про тебе</b>", ""]
    pl = profile_lines(p, s)
    lines += pl or ["Профіль Garmin ще не синхронізований (до 6 год після деплою)."]
    lines.append("")
    lines += training_lines(summarize(acts, today, 28))
    long = summarize(acts, today, 90)
    if long["n"]:
        lines.append(f"   За 90 днів: {long['n']} тренувань, ≈{long['hours_week']:g} год/тижд.")
    lines.append("")
    if intake:
        lines.append(f"📝 Твоїх відповідей у картці: {len(intake)} "
                     f"(остання {html.escape(str(intake[-1].get('at', ''))[:10])}).")
    lines.append("<b>Чого Garmin не знає — розкажи:</b>")
    lines += [f"{i}. {q}" for i, q in enumerate(QUESTIONS, 1)]
    lines.append("")
    lines.append("Відповідай одним чи кількома повідомленнями: "
                 "<code>/coach_note текст</code>. Можна все разом.")
    lines.append("⚕️ Я не заміняю лікаря: коли щось вимагає огляду — скажу прямо.")
    return "\n".join(lines)


# ---------- storage ----------

async def load_snapshot(db) -> dict:
    from app.models import AppState
    row = await db.get(AppState, PROFILE_KEY)
    try:
        v = json.loads(row.value) if row and row.value else {}
    except ValueError:
        v = {}
    return v if isinstance(v, dict) else {}


async def _save_json(db, key: str, value) -> None:
    from app.models import AppState
    row = await db.get(AppState, key) or AppState(key=key)
    row.value = json.dumps(value, ensure_ascii=False, default=str)
    db.add(row)


async def load_intake(db) -> list:
    from app.models import AppState
    row = await db.get(AppState, INTAKE_KEY)
    try:
        v = json.loads(row.value) if row and row.value else []
    except ValueError:
        v = []
    return v if isinstance(v, list) else []


async def add_intake(db, user_id: int, text: str) -> str:
    """/coach_note — the owner's own answers. Blocked text is never stored.
    Returns ok | empty | blocked."""
    from app.core import security
    text = (text or "").strip()[:NOTE_MAX]
    if not text:
        return "empty"
    res = security.scan(text)
    if res.blocked:
        await security.record_finding(db, user_id=user_id, resource_type="coach_note",
                                      resource_id="rejected", result=res)
        await db.commit()
        return "blocked"
    notes = await load_intake(db)
    notes.append({"at": datetime.now(tz()).strftime("%Y-%m-%d %H:%M"), "text": text})
    await _save_json(db, INTAKE_KEY, notes[-INTAKE_MAX:])
    await db.commit()
    return "ok"


async def upsert_activities(db, user_id: int, rows: list[dict]) -> int:
    from app.models import FitnessActivity
    if not rows:
        return 0
    ids = [r["garmin_id"] for r in rows]
    have = {a.garmin_id: a for a in (await db.execute(select(FitnessActivity).where(
        FitnessActivity.user_id == user_id,
        FitnessActivity.garmin_id.in_(ids)))).scalars()}
    now = datetime.now(timezone.utc)
    for r in rows:
        a = have.get(r["garmin_id"])
        if a is None:
            a = FitnessActivity(user_id=user_id, domain="personal",
                                garmin_id=r["garmin_id"], day=r["day"])
            db.add(a)
            have[r["garmin_id"]] = a
        for k, v in r.items():
            setattr(a, k, v)
        a.synced_at = now
    return len(rows)


async def activities_between(db, user_id: int, lo: date, hi: date) -> list:
    from app.models import FitnessActivity
    return list((await db.execute(select(FitnessActivity).where(
        FitnessActivity.user_id == user_id, FitnessActivity.domain == "personal",
        FitnessActivity.day >= lo, FitnessActivity.day <= hi)
        .order_by(FitnessActivity.day, FitnessActivity.start_at))).scalars())


async def _daily(db, user_id: int, d: date):
    from app.core import garmin
    return await garmin.upsert(db, user_id, d, {})


# ---------- sync ----------

def _fetch_blocking(g, today: date, acts_from: date, weights_from: date) -> dict:
    out = {}
    calls = (
        ("profile", lambda: g.get_user_profile()),
        ("status", lambda: g.get_training_status(today.isoformat())),
        ("activities", lambda: g.get_activities_by_date(
            acts_from.isoformat(), today.isoformat())),
        ("body", lambda: g.get_body_composition(
            weights_from.isoformat(), today.isoformat())),
    )
    for name, fn in calls:
        try:
            out[name] = fn()
        except Exception as e:      # one missing part must not lose the rest
            out[name] = None
            if "auth" in type(e).__name__.lower():
                raise
            logger.info("fitness: %s unavailable (%s)", name, type(e).__name__)
    return out


async def sync(db, user_id: int, today: date | None = None, raw: dict | None = None) -> dict:
    """Fetch profile, status, activities and weights; store them. `raw`
    (tests) skips Garmin. Returns counts."""
    from app.core import garmin
    today = today or garmin.today_local()
    snap = await load_snapshot(db)
    done = snap.get("acts_to")
    acts_from = today - timedelta(days=settings.garmin_backfill_days)
    if done:
        try:   # re-read the last 3 days: Garmin edits recent activities
            acts_from = max(acts_from, date.fromisoformat(done) - timedelta(days=3))
        except ValueError:
            pass
    weights_from = today - timedelta(days=14 if snap.get("weights_done")
                                     else settings.garmin_backfill_days)
    if raw is None:
        async with garmin._lock:
            g = await garmin.client(db)
            try:
                raw = await asyncio.to_thread(_fetch_blocking, g, today, acts_from,
                                              weights_from)
            except Exception as e:
                if "auth" in type(e).__name__.lower():
                    garmin.forget_client()
                raise
            finally:
                try:
                    await garmin._save_tokens(db, g.client.dumps())
                except Exception:
                    logger.exception("fitness: token save failed")
    fresh_profile = bool(raw.get("profile"))
    fresh_status = bool(raw.get("status"))
    profile = parse_profile(raw.get("profile"), today) if fresh_profile else \
        snap.get("profile") or {}
    # a failed status call keeps the cached one for display only: it is never
    # written as today's measurement, and keeps its own observation date
    status = parse_status(raw.get("status")) if fresh_status else \
        snap.get("status") or {}
    acts = [r for r in (parse_activity(a) for a in (raw.get("activities") or [])) if r]
    n_acts = await upsert_activities(db, user_id, acts)
    weights = parse_weights(raw.get("body"))
    for d, kg in weights.items():
        row = await _daily(db, user_id, d)
        row.weight_kg = kg
    if weights:
        last = max(weights)
        if not profile.get("weight_kg") or last >= today - timedelta(days=30):
            profile["weight_kg"] = weights[last]
    row = await _daily(db, user_id, today)
    vo2 = (status.get("vo2max") if fresh_status else None) or \
        (profile.get("vo2max_run") if fresh_profile else None)
    if vo2:
        row.vo2max = vo2
    if fresh_status:
        if status.get("load_acute") is not None:
            row.load_acute = status["load_acute"]
        if status.get("load_chronic") is not None:
            row.load_chronic = status["load_chronic"]
        if status.get("status"):
            row.train_status = status["status"]
    if weights.get(today):
        row.weight_kg = weights[today]
    now_iso = datetime.now(timezone.utc).isoformat()
    snap.update(profile=profile, status=status, at=now_iso)
    if fresh_profile:
        snap["profile_on"] = today.isoformat()
    if fresh_status:
        snap["status_on"] = today.isoformat()
    if raw.get("activities") is not None:
        snap["acts_to"] = today.isoformat()
    if raw.get("body") is not None:
        snap["weights_done"] = True
    await _save_json(db, PROFILE_KEY, snap)
    await db.commit()
    logger.info("fitness: synced (%d activities, %d weigh-ins)", n_acts, len(weights))
    return {"activities": n_acts, "weights": len(weights)}


def due(snap_at: str | None, now: datetime) -> bool:
    if not snap_at:
        return True
    try:
        return (now - datetime.fromisoformat(snap_at)).total_seconds() >= SYNC_EVERY_MIN * 60 - 5
    except ValueError:
        return True


async def maybe_sync(db, user_id: int, now: datetime) -> None:
    """From health.tick after a good wellness sync; never raises."""
    try:
        snap = await load_snapshot(db)
        if not due(snap.get("at"), now):
            return
        await sync(db, user_id)
    except Exception as e:
        await db.rollback()
        logger.warning("fitness: sync failed (%s)", type(e).__name__)


async def coach_report(db, user_id: int, today: date | None = None) -> str:
    from app.core import garmin
    today = today or garmin.today_local()
    snap = await load_snapshot(db)
    acts = await activities_between(db, user_id, today - timedelta(days=89), today)
    return coach_text(snap.get("profile"), snap.get("status"), acts,
                      await load_intake(db), today)


async def for_tool(db, user_id: int, days: int) -> dict:
    """Chat tool payload: profile, status, recent activities, intake notes."""
    from app.core import garmin
    today = garmin.today_local()
    snap = await load_snapshot(db)
    acts = await activities_between(db, user_id, today - timedelta(days=max(days, 28) - 1),
                                    today)
    cols = ("sport", "duration_sec", "distance_m", "avg_hr", "max_hr", "aerobic_te",
            "anaerobic_te", "train_load", "zone_sec")
    sm = summarize(acts, today, 28)
    return {
        "profile": snap.get("profile") or {},
        "profile_on": snap.get("profile_on"),
        "training_status": snap.get("status") or {},
        "training_status_on": snap.get("status_on"),
        "last_28_days": {k: sm[k] for k in ("n", "per_week", "hours_week", "load",
                                            "zones_pct", "active_days")},
        "activities": [{"day": a.day.isoformat(), **{c: getattr(a, c) for c in cols}}
                       for a in acts[-TOOL_ACTS:]],
        "owner_notes": notes_within(await load_intake(db), TOOL_NOTES_CHARS),
    }


def notes_within(notes: list, budget: int) -> list:
    """Newest notes first into the budget, returned oldest → newest."""
    out, used = [], 0
    for n in reversed(notes):
        t = str(n.get("text", "")) if isinstance(n, dict) else ""
        if used + len(t) > budget:
            break
        out.append(n)
        used += len(t)
    return out[::-1]
