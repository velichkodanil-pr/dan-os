"""R17b Trainer — the day's verdict, the weekly plan, workouts on the watch.

Personal domain. Three parts:

1. **Day verdict** (rules, no model): 🟢 quality session / 🟡 easy / 🔴 rest,
   from Garmin readiness, HRV against its own corridor, resting HR against the
   28-day median, last night's sleep, yesterday's hard session and the acute /
   chronic load ratio. One line in the morning card, against today's plan.
2. **Weekly plan**: Sunday evening the model drafts next week from the
   owner's profile, training, recovery, meetings per day and his own notes
   (goal, health). `validate` then enforces the guardrails in code (≤ 6
   sessions, ≤ 2 hard, never hard on consecutive days, volume growth capped);
   without a model a rule-based plan is used. Preview + ✅ (policy
   `workout.schedule`, L3) → each session is uploaded to Garmin Connect as a
   structured workout (heart-rate zones) and put on its date in the calendar,
   so it is on the fenix the next sync.
3. **After a workout**: one silent line — what it was and how it matched plan.

Not a doctor: red flags say so plainly (R17c adds the doctor's side).
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import secrets
from datetime import date, datetime, timedelta, timezone

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

PLAN_KEY = "coach_plan"
STATE_KEY = "coach_state"
PENDING_TTL_SEC = 3 * 24 * 3600
_apply_lock = asyncio.Lock()      # token check + consume is one step
MAX_SESSIONS = 6
MAX_HARD = 2
HARD_KINDS = {"tempo", "intervals"}
KINDS = ("recovery", "easy", "long", "tempo", "intervals", "strength", "mobility")
SPORTS = ("running", "cycling", "strength", "mobility", "walking")
KIND_UA = {"recovery": "відновлювальне", "easy": "легке", "long": "довге",
           "tempo": "темпове", "intervals": "інтервали", "strength": "силове",
           "mobility": "мобільність"}
SPORT_UA = {"running": "біг", "cycling": "вело", "strength": "силове",
            "mobility": "мобільність", "walking": "ходьба"}
DOW_UA = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Нд")
# Garmin workout sport types (garminconnect.workout.SportType)
GARMIN_SPORT = {"running": (1, "running", 1), "cycling": (2, "cycling", 2),
                "cardio": (6, "cardio_training", 6)}
STEP = {"warmup": (1, "warmup", 1), "cooldown": (2, "cooldown", 2),
        "work": (3, "interval", 3), "steady": (3, "interval", 3),
        "recovery": (4, "recovery", 4)}


# ---------- 1. day verdict (pure) ----------

def _hard_activity(a) -> bool:
    g = (lambda k: a.get(k) if isinstance(a, dict) else getattr(a, k, None))
    return bool((g("aerobic_te") or 0) >= 4.0 or (g("anaerobic_te") or 0) >= 2.5
                or (g("train_load") or 0) >= 150)


def verdict(row, base, yesterday_acts: list, status: dict | None) -> tuple[int, list[str]]:
    """0 green / 1 yellow / 2 red, with the reasons (short Ukrainian phrases)."""
    from app.core.health import readiness_tier
    red, yellow = [], []
    tier = readiness_tier(row)
    if tier == 2:
        red.append("низька готовність")
    elif tier == 1:
        yellow.append("середня готовність")
    d_rhr = (row.rhr - base.rhr) if (row.rhr and base.rhr and base.n >= 7) else None
    hrv_low = bool(row.hrv_night and row.hrv_low and row.hrv_night < row.hrv_low) or \
        row.hrv_status in ("LOW", "POOR")
    if d_rhr is not None and d_rhr >= 7:
        red.append(f"пульс спокою +{int(d_rhr)}")
    elif d_rhr is not None and d_rhr >= 5 and hrv_low:
        red.append(f"пульс спокою +{int(d_rhr)} і HRV нижче норми")
    elif d_rhr is not None and d_rhr >= 3:
        yellow.append(f"пульс спокою +{int(d_rhr)}")
    if hrv_low and not any("HRV" in r for r in red):
        yellow.append("HRV нижче твого коридору")
    if row.sleep_sec:
        if row.sleep_sec < 5 * 3600:
            red.append("сон менше 5 год")
        elif row.sleep_sec < 6.5 * 3600:
            yellow.append("сон менше 6.5 год")
    if any(_hard_activity(a) for a in yesterday_acts):
        yellow.append("учора важке тренування")
    s = status or {}
    acwr = s.get("acwr")
    if acwr is None and s.get("load_acute") and s.get("load_chronic"):
        acwr = s["load_acute"] / s["load_chronic"]
    if acwr is not None and acwr > 1.5:
        red.append(f"навантаження різко зросло (ACWR {acwr:.2f})")
    elif acwr is not None and acwr > 1.3:
        yellow.append(f"навантаження росте швидко (ACWR {acwr:.2f})")
    if red:
        return 2, red
    if yellow:
        return 1, yellow
    return 0, []


def verdict_line(tier: int, reasons: list[str], planned: dict | None) -> str:
    dot = ["🟢", "🟡", "🔴"][tier]
    why = f" ({', '.join(reasons[:2])})" if reasons else ""
    if planned:
        what = session_label(planned)
        hard = planned.get("kind") in HARD_KINDS or planned.get("kind") == "long"
        if tier == 0 or (tier == 1 and not hard):
            return f"{dot} <b>Тренування:</b> за планом — {what}."
        if tier == 1:
            return (f"{dot} <b>Тренування:</b> {what} заміни на легке — зона 2, "
                    f"30–40 хв{why}.")
        return (f"{dot} <b>Тренування:</b> {what} перенеси, сьогодні відпочинок або "
                f"прогулянка 30 хв у зоні 1{why}.")
    if tier == 0:
        return f"{dot} <b>Тренування:</b> можна якісно — інтервали, темпо або силове."
    if tier == 1:
        return f"{dot} <b>Тренування:</b> легко — зона 2, 30–45 хв або мобільність{why}."
    return f"{dot} <b>Тренування:</b> відпочинок, прогулянка в зоні 1{why}."


# ---------- 2. weekly plan (pure parts) ----------

def week_start_for(d: date) -> date:
    """Monday of the NEXT week when d is Sunday, else this week's Monday."""
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d - timedelta(days=d.weekday())


def _clamp(v, lo, hi, default):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def _clean_steps(steps, depth=0) -> list[dict]:
    out = []
    for s in steps if isinstance(steps, list) else []:
        if not isinstance(s, dict):
            continue
        if "repeat" in s and depth == 0:
            inner = _clean_steps(s.get("steps"), 1)
            if inner:
                out.append({"repeat": int(_clamp(s.get("repeat"), 1, 20, 1)),
                            "steps": inner})
            continue
        t = s.get("type") if s.get("type") in STEP else "steady"
        z = s.get("zone")
        out.append({"type": t, "minutes": round(_clamp(s.get("minutes"), 0.25, 180, 10), 2),
                     "zone": int(_clamp(z, 1, 5, 2)) if z is not None else None})
    return out[:12]


def steps_minutes(steps: list[dict]) -> float:
    tot = 0.0
    for s in steps:
        if "repeat" in s:
            tot += s["repeat"] * steps_minutes(s["steps"])
        else:
            tot += s.get("minutes") or 0
    return tot


def clean_session(s: dict, lo: date, hi: date) -> dict | None:
    if not isinstance(s, dict):
        return None
    try:
        d = date.fromisoformat(str(s.get("date"))[:10])
    except ValueError:
        return None
    if not lo <= d <= hi:
        return None
    sport = s.get("sport") if s.get("sport") in SPORTS else "running"
    kind = s.get("kind") if s.get("kind") in KINDS else "easy"
    if sport == "strength":
        kind = "strength"
    if sport == "mobility":
        kind = "mobility"
    steps = _clean_steps(s.get("steps"))
    if not steps:
        minutes = _clamp(s.get("minutes"), 10, 180, 40)
        steps = [{"type": "steady", "minutes": float(minutes),
                  "zone": 1 if kind == "recovery" else 2
                  if kind in ("easy", "long") else None}]
    while steps_minutes(steps) > 180 and _shrink(steps, steps_minutes(steps) - 180):
        pass
    # the session's minutes are ALWAYS what the watch will run
    return {"date": d.isoformat(), "sport": sport, "kind": kind,
            "title": str(s.get("title") or "").strip()[:60],
            "minutes": int(round(steps_minutes(steps))), "steps": steps,
            "why": str(s.get("why") or "").strip()[:160]}


def validate(raw_sessions: list, week_start: date, cap_min: int) -> tuple[list[dict], list[str]]:
    """Guardrails in code, whatever the model wrote. Returns (sessions, notes)."""
    lo, hi = week_start, week_start + timedelta(days=6)
    notes: list[str] = []
    by_day: dict[str, dict] = {}
    for s in raw_sessions if isinstance(raw_sessions, list) else []:
        c = clean_session(s, lo, hi)
        if c and c["date"] not in by_day:          # one session a day
            by_day[c["date"]] = c
    out = sorted(by_day.values(), key=lambda s: s["date"])
    if len(out) > MAX_SESSIONS:
        out, notes = out[:MAX_SESSIONS], notes + [f"обрізав до {MAX_SESSIONS} сесій"]
    hard_days: list[date] = []
    for s in out:
        if s["kind"] not in HARD_KINDS:
            continue
        d = date.fromisoformat(s["date"])
        if len(hard_days) >= MAX_HARD or any(abs((d - h).days) <= 1 for h in hard_days):
            s["kind"], s["steps"] = "easy", [{"type": "steady", "minutes": float(
                min(s["minutes"], 50)), "zone": 2}]
            s["minutes"] = int(round(steps_minutes(s["steps"])))
            notes.append(f"{DOW_UA[d.weekday()]}: важке → легке (не більше {MAX_HARD} "
                         "важких і не підряд)")
        else:
            hard_days.append(d)
    def total():
        return sum(steps_minutes(s["steps"]) for s in out)
    while out and total() > cap_min + 0.5:
        longest = max(out, key=lambda s: steps_minutes(s["steps"]))
        if not _shrink(longest["steps"], total() - cap_min):
            out.remove(longest)
        notes.append(f"обсяг обмежено до {cap_min // 60} год {cap_min % 60:02d} хв")
    for s in out:
        s["minutes"] = int(round(steps_minutes(s["steps"])))
    return out, list(dict.fromkeys(notes))


def _shrink(steps: list[dict], need: float) -> bool:
    """Cut up to `need` minutes from one session's REAL steps: steady / warmup /
    cooldown first (down to 2 min each, the session to ≥ 20 min), then one
    repeat of an interval set. False when nothing more can go."""
    before = steps_minutes(steps)
    room = max(0.0, before - 20)
    flex = [s for s in steps if "repeat" not in s and s.get("type") in
            ("steady", "warmup", "cooldown")]
    spare = sum(max(0.0, s["minutes"] - 2) for s in flex)
    cut = min(need, room, spare)
    if cut >= 0.5:
        k = cut / spare
        for s in flex:
            s["minutes"] = round(s["minutes"] - max(0.0, s["minutes"] - 2) * k, 2)
        return steps_minutes(steps) < before
    for s in steps:
        if "repeat" in s and s["repeat"] > 1 and before - steps_minutes(s["steps"]) >= 20:
            s["repeat"] -= 1
            return True
    return False


def volume_cap(hours_week_28: float | None) -> int:
    """Next week ≤ +15 % (min +30 min) over the recent weekly average;
    a beginner without history gets 3 hours."""
    if not hours_week_28:
        return 180
    base = hours_week_28 * 60
    return int(min(base * 1.15 + 30, 14 * 60))


def default_plan(week_start: date, hours_week: float | None) -> list[dict]:
    """No model: a balanced 4-session week around the recent volume."""
    minutes = max(150, min(volume_cap(hours_week), 300))
    d = week_start
    return [
        {"date": (d + timedelta(days=1)).isoformat(), "sport": "running", "kind": "easy",
         "title": "Легкий біг", "minutes": int(minutes * 0.22),
         "steps": [{"type": "steady", "minutes": int(minutes * 0.22), "zone": 2}],
         "why": "аеробна база"},
        {"date": (d + timedelta(days=2)).isoformat(), "sport": "strength",
         "kind": "strength", "title": "Силове на все тіло", "minutes": 40,
         "steps": [{"type": "warmup", "minutes": 8, "zone": None},
                   {"type": "steady", "minutes": 27, "zone": None},
                   {"type": "cooldown", "minutes": 5, "zone": None}],
         "why": "сила й профілактика травм"},
        {"date": (d + timedelta(days=3)).isoformat(), "sport": "running",
         "kind": "intervals", "title": "Інтервали 5×3 хв", "minutes": 45,
         "steps": [{"type": "warmup", "minutes": 12, "zone": 2},
                   {"repeat": 5, "steps": [{"type": "work", "minutes": 3, "zone": 4},
                                           {"type": "recovery", "minutes": 2, "zone": 1}]},
                   {"type": "cooldown", "minutes": 8, "zone": 1}],
         "why": "VO2max"},
        {"date": (d + timedelta(days=5)).isoformat(), "sport": "running", "kind": "long",
         "title": "Довгий легкий", "minutes": int(minutes * 0.35),
         "steps": [{"type": "steady", "minutes": int(minutes * 0.35), "zone": 2}],
         "why": "витривалість"},
    ]


def session_label(s: dict) -> str:
    sport = SPORT_UA.get(s.get("sport"), s.get("sport", ""))
    title = s.get("title") or KIND_UA.get(s.get("kind"), "")
    return f"{html.escape(title)} ({sport}, {s.get('minutes')} хв)"


def steps_text(steps: list[dict]) -> str:
    parts = []
    for s in steps:
        if "repeat" in s:
            parts.append(f"{s['repeat']}×[" + " + ".join(
                _one(x) for x in s["steps"]) + "]")
        else:
            parts.append(_one(s))
    return " → ".join(parts)


def _one(s: dict) -> str:
    m = s["minutes"]
    mm = f"{m:g} хв" if m >= 1 else f"{int(m * 60)} с"
    return mm + (f" З{s['zone']}" if s.get("zone") else "")


def plan_text(plan: dict) -> str:
    ws = date.fromisoformat(plan["week_start"])
    lines = [f"<b>🗓 План тренувань · {ws:%d.%m}–{ws + timedelta(days=6):%d.%m}</b>"]
    if plan.get("focus"):
        lines.append(html.escape(plan["focus"]))
    lines.append("")
    total = 0
    for s in plan["sessions"]:
        d = date.fromisoformat(s["date"])
        total += s["minutes"]
        hard = " 🔥" if s["kind"] in HARD_KINDS else ""
        lines.append(f"<b>{DOW_UA[d.weekday()]} {d:%d.%m}</b> · {session_label(s)}{hard}")
        lines.append(f"   {steps_text(s['steps'])}")
        if s.get("why"):
            lines.append(f"   <i>{html.escape(s['why'])}</i>")
    lines.append("")
    lines.append(f"Разом {total // 60} год {total % 60:02d} хв · зони — твої пульсові "
                 "зони з Garmin (З1 найлегша … З5 максимум).")
    if plan.get("notes"):
        lines.append("⚙️ " + "; ".join(html.escape(n) for n in plan["notes"]))
    if plan.get("source") == "rules":
        lines.append("Модель недоступна — план із правил.")
    lines.append("Щоранку вердикт дня підлаштовує план під відновлення.")
    return "\n".join(lines)


# ---------- Garmin workout JSON (pure) ----------

def _garmin_sport(sport: str) -> tuple[int, str, int]:
    return GARMIN_SPORT.get(sport, GARMIN_SPORT["cardio"])


def _target(zone):
    if not zone:
        return {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target",
                "displayOrder": 1}, None
    return {"workoutTargetTypeId": 4, "workoutTargetTypeKey": "heart.rate.zone",
            "displayOrder": 1}, int(zone)


def _exec_step(order: int, s: dict) -> dict:
    sid, skey, sdo = STEP[s["type"]]
    tgt, zone = _target(s.get("zone"))
    step = {"type": "ExecutableStepDTO", "stepOrder": order,
            "stepType": {"stepTypeId": sid, "stepTypeKey": skey, "displayOrder": sdo},
            "endCondition": {"conditionTypeId": 2, "conditionTypeKey": "time",
                             "displayOrder": 2, "displayable": True},
            "endConditionValue": int(round(s["minutes"] * 60)),
            "targetType": tgt}
    if zone:
        step["zoneNumber"] = zone
    return step


def garmin_workout(s: dict) -> dict:
    """One plan session → Garmin Connect workout JSON (time steps, HR zones)."""
    sport = s["sport"] if s["sport"] in ("running", "cycling") else "cardio"
    sid, skey, sdo = _garmin_sport(sport)
    sport_type = {"sportTypeId": sid, "sportTypeKey": skey, "displayOrder": sdo}
    order, steps = 0, []
    for st in s["steps"]:
        order += 1
        if "repeat" in st:
            group = {"type": "RepeatGroupDTO", "stepOrder": order,
                     "stepType": {"stepTypeId": 6, "stepTypeKey": "repeat", "displayOrder": 6},
                     "numberOfIterations": st["repeat"], "smartRepeat": False,
                     "endCondition": {"conditionTypeId": 7, "conditionTypeKey": "iterations",
                                      "displayOrder": 7, "displayable": False},
                     "endConditionValue": st["repeat"], "workoutSteps": []}
            for inner in st["steps"]:
                order += 1
                group["workoutSteps"].append(_exec_step(order, inner))
            steps.append(group)
        else:
            steps.append(_exec_step(order, st))
    d = date.fromisoformat(s["date"])
    name = f"DAN.OS {d:%d.%m} {s.get('title') or KIND_UA.get(s['kind'], '')}"[:60]
    return {"workoutName": name, "sportType": sport_type,
            "estimatedDurationInSecs": int(steps_minutes(s["steps"]) * 60),
            "description": (s.get("why") or "")[:200] or None,
            "workoutSegments": [{"segmentOrder": 1, "sportType": sport_type,
                                 "workoutSteps": steps}]}


# ---------- 2. weekly plan (model + storage) ----------

PLAN_SYSTEM = """Ти — персональний тренер Данила з витривалості й сили. Склади план тренувань
на один тиждень (понеділок–неділя) з його даних нижче. Відповідай ЛИШЕ JSON-об'єктом:
{"focus": "одне речення: на чому тиждень", "sessions": [{"date": "YYYY-MM-DD",
"sport": "running|cycling|strength|mobility|walking", "kind": "recovery|easy|long|tempo|intervals|strength|mobility",
"title": "коротка назва", "minutes": 45, "steps": [{"type": "warmup|steady|work|recovery|cooldown",
"minutes": 10, "zone": 2}, {"repeat": 5, "steps": [{"type": "work", "minutes": 3, "zone": 4},
{"type": "recovery", "minutes": 2, "zone": 1}]}], "why": "навіщо, коротко"}]}
Правила: 3–5 сесій; не більше 2 важких (tempo/intervals) і ніколи два важкі підряд; ~80 % часу
в зонах 1–2; обсяг тижня не більше вказаного ліміту; важкі дні — на дні з малою кількістю
зустрічей; врахуй ціль, травми й хвороби з нотаток Данила (при болю або хворобі — легше й
порада до лікаря у why); якщо даних мало — консервативно. Зони — пульсові зони Garmin 1–5.
Без тексту поза JSON."""


def _parse_json(text: str | None) -> dict | None:
    if not text:
        return None
    t = text.strip().strip("`")
    if t.startswith("json"):
        t = t[4:]
    i, j = t.find("{"), t.rfind("}")
    if i < 0 or j <= i:
        return None
    try:
        v = json.loads(t[i:j + 1])
    except ValueError:
        return None
    return v if isinstance(v, dict) else None


async def _call_model(system: str, user, max_tokens: int = 2500) -> str | None:
    """`user` is a string or a list of content blocks (text / image / document)."""
    if settings.chat_model in ("", "mock") or not settings.anthropic_api_key:
        return None
    from app.core import provider_health
    from app.core.chat import THINKING_HEADROOM, thinking_params
    payload = {"model": settings.chat_model, "max_tokens": max_tokens + THINKING_HEADROOM,
               "system": system, "messages": [{"role": "user", "content": user}],
               **thinking_params(settings.chat_model)}
    try:
        async with httpx.AsyncClient(timeout=180) as client:
            resp = await provider_health.post(
                client, "anthropic", "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": settings.anthropic_api_key,
                         "anthropic-version": "2023-06-01",
                         "content-type": "application/json"},
                json=payload)
        if resp.status_code != 200:
            logger.error("trainer: model %s", resp.status_code)
            return None
        blocks = resp.json().get("content", [])
    except Exception as e:
        logger.warning("trainer: model call failed (%s)", type(e).__name__)
        return None
    return "".join(b.get("text", "") for b in blocks if b.get("type") == "text") or None


async def _context(db, user_id: int, week_start: date, today: date) -> dict:
    from app.core import fitness, health
    snap = await fitness.load_snapshot(db)
    acts = await fitness.activities_between(db, user_id, today - timedelta(days=89), today)
    rows = await health.rows_between(db, user_id, today - timedelta(days=13), today)

    def avg(attr):
        v = [getattr(r, attr) for r in rows if getattr(r, attr) is not None]
        return round(sum(v) / len(v), 1) if v else None
    sm28 = fitness.summarize(acts, today, 28)
    meetings = {}
    try:
        days = [week_start + timedelta(days=i) for i in range(7)]
        lo = datetime.combine(days[0], datetime.min.time(), health.tz())
        slots = await health._calendar_slots(db, user_id, lo.astimezone(timezone.utc),
                                             (lo + timedelta(days=7)).astimezone(timezone.utc))
        if slots is not None:
            for d, (n, mins) in health.busy_by_day(slots, days, health.tz()).items():
                meetings[d.isoformat()] = {"meetings": n, "minutes": mins}
    except Exception:
        logger.info("trainer: calendar unavailable for the plan")
    return {
        "week": [(week_start + timedelta(days=i)).isoformat() for i in range(7)],
        "profile": snap.get("profile") or {},
        "training_status": snap.get("status") or {},
        "last_28_days": {k: sm28[k] for k in ("n", "per_week", "hours_week", "zones_pct",
                                              "active_days")}
        | {"by_sport": [[k, v["n"], round(v["sec"] / 60)] for k, v in sm28["by_sport"]]},
        "last_90_days_hours_week": fitness.summarize(acts, today, 90)["hours_week"],
        "recovery_14_days": {"sleep_h": round((avg("sleep_sec") or 0) / 3600, 1) or None,
                             "hrv": avg("hrv_night"), "rhr": avg("rhr"),
                             "readiness": avg("readiness"), "stress": avg("stress_avg")},
        "meetings_next_week": meetings,
        "owner_notes": [n.get("text") for n in fitness.notes_within(
            await fitness.load_intake(db), 3000)],
        "weekly_minutes_limit": volume_cap(sm28["hours_week"]),
    }


async def build_plan(db, user_id: int, week_start: date, today: date | None = None) -> dict:
    from app.core import garmin
    today = today or garmin.today_local()
    ctx = await _context(db, user_id, week_start, today)
    cap = ctx["weekly_minutes_limit"]
    data = _parse_json(await _call_model(PLAN_SYSTEM, json.dumps(ctx, ensure_ascii=False,
                                                                 default=str)))
    source, focus = "model", ""
    raw = (data or {}).get("sessions")
    if not raw:
        source, raw = "rules", default_plan(week_start, ctx["last_28_days"]["hours_week"])
        focus = "Аеробна база, одне якісне тренування і силове."
    else:
        focus = str(data.get("focus") or "")[:200]
    lo = max(week_start, today)
    sessions, notes = validate(raw, week_start, cap)
    sessions = [s for s in sessions if date.fromisoformat(s["date"]) >= lo]
    return {"week_start": week_start.isoformat(), "focus": focus, "sessions": sessions,
            "notes": notes, "source": source}


async def load_json(db, key: str) -> dict:
    from app.models import AppState
    row = await db.get(AppState, key)
    try:
        v = json.loads(row.value) if row and row.value else {}
    except ValueError:
        v = {}
    return v if isinstance(v, dict) else {}


async def save_json(db, key: str, value: dict) -> None:
    from app.models import AppState
    row = await db.get(AppState, key) or AppState(key=key)
    row.value = json.dumps(value, ensure_ascii=False, default=str)
    db.add(row)
    await db.commit()


async def preview(db, user_id: int, week_start: date, today: date | None = None) -> dict:
    """Draft the week and keep it pending. {'text', 'token'|None}."""
    plan = await build_plan(db, user_id, week_start, today)
    if not plan["sessions"]:
        return {"text": "На цей тиждень сесій не лишилось — план на наступний буде в "
                        "неділю ввечері.", "token": None}
    token = secrets.token_hex(4)
    st = await load_json(db, PLAN_KEY)
    st["pending"] = {**plan, "token": token,
                     "created": datetime.now(timezone.utc).isoformat()}
    await save_json(db, PLAN_KEY, st)
    text = plan_text(plan) + ("\n\n✅ — поставлю тренування в календар Garmin, вони "
                              "з'являться на годиннику після синхронізації.")
    return {"text": text, "token": token}


async def apply(db, user_id: int, token: str, now: datetime | None = None,
                client=None) -> str:
    """The ✅ button: upload each session as a Garmin workout and schedule it."""
    from app.core import garmin
    from app.core.audit import audit
    from app.core.policy import evaluate
    now = now or datetime.now(timezone.utc)
    dec = evaluate("workout.schedule")
    if not dec.allowed:
        return "Політика не дозволяє ставити тренування в Garmin."
    async with _apply_lock:          # a double click must not upload twice
        st = await load_json(db, PLAN_KEY)
        pend = st.get("pending") or {}
        try:
            age = (now - datetime.fromisoformat(pend.get("created", ""))).total_seconds()
        except ValueError:
            age = 1e9
        if pend.get("token") != token or age > PENDING_TTL_SEC:
            return "⏱ План застарів — /plan new складе новий."
        st.pop("pending", None)      # consumed BEFORE any external write
        await save_json(db, PLAN_KEY, st)
    pushed, failed = [], 0
    async with garmin._lock:
        g = client or await garmin.client(db)
        for s in pend["sessions"]:
            try:
                res = await asyncio.to_thread(g.upload_workout, garmin_workout(s))
                wid = (res or {}).get("workoutId")
                if not wid:
                    raise ValueError("no workoutId")
                await asyncio.to_thread(g.schedule_workout, wid, s["date"])
                s["workout_id"] = wid
                pushed.append(s)
            except Exception as e:
                failed += 1
                logger.warning("trainer: workout upload failed (%s)", type(e).__name__)
        if client is None:
            try:
                await garmin._save_tokens(db, g.client.dumps())
            except Exception:
                logger.exception("trainer: token save failed")
    plan = {k: v for k, v in pend.items() if k not in ("token", "created")}
    plan["approved_at"] = now.isoformat()
    st = await load_json(db, PLAN_KEY)
    st["current"] = plan
    await save_json(db, PLAN_KEY, st)
    await audit(db, actor="owner", action="garmin.workout.schedule", policy_level=dec.level,
                resource_type="garmin_workout", resource_id=plan["week_start"],
                count=len(pushed))
    await db.commit()
    msg = f"✅ План прийнято. У календар Garmin поставив {len(pushed)} тренувань"
    if failed:
        msg += f", {failed} не вдалось (вони лишились у плані: /plan)"
    return msg + ". Синхронізуй годинник — і вони там."


def planned_on(plan: dict | None, d: date) -> dict | None:
    for s in (plan or {}).get("sessions") or []:
        if s.get("date") == d.isoformat():
            return s
    return None


async def current_plan(db) -> dict | None:
    st = await load_json(db, PLAN_KEY)
    return st.get("current")


# ---------- 1b. morning line (db) ----------

async def day_verdict(db, user_id: int, today: date, row,
                      base) -> tuple[int, list[str], dict | None]:
    """The verdict with its inputs from the db; also used by the watch face (R18)."""
    from app.core import fitness
    snap = await fitness.load_snapshot(db)
    status = snap.get("status") if snap.get("status_on") in (
        today.isoformat(), (today - timedelta(days=1)).isoformat()) else None
    y = await fitness.activities_between(db, user_id, today - timedelta(days=1),
                                         today - timedelta(days=1))
    tier, reasons = verdict(row, base, y, status)
    return tier, reasons, planned_on(await current_plan(db), today)


async def morning_line(db, user_id: int, today: date, row, base) -> str | None:
    try:
        tier, reasons, planned = await day_verdict(db, user_id, today, row, base)
        return verdict_line(tier, reasons, planned)
    except Exception:
        logger.exception("trainer: morning line failed")
        return None


# ---------- 3. after a workout (pure + tick) ----------

def te_word(te) -> str:
    if te is None:
        return ""
    return ("відновлення" if te < 1 else "легкий ефект" if te < 2 else
            "підтримує форму" if te < 3 else "покращує форму" if te < 4 else
            "сильно покращує" if te < 5 else "перевантаження")


def workout_note(a, planned: dict | None) -> str:
    from app.core import fitness
    g = (lambda k: a.get(k) if isinstance(a, dict) else getattr(a, k, None))
    parts = [f"✅ <b>{html.escape(fitness.sport_name(g('sport')))}</b> "
             f"{fitness.hm(g('duration_sec'))}"]
    if (g("distance_m") or 0) >= 500:
        parts.append(f"{g('distance_m') / 1000:.1f} км")
    if g("avg_hr"):
        parts.append(f"пульс {g('avg_hr')}")
    if g("aerobic_te") is not None:
        parts.append(f"аеробний ефект {g('aerobic_te'):.1f} ({te_word(g('aerobic_te'))})")
    if g("train_load"):
        parts.append(f"навантаження {g('train_load')}")
    line = " · ".join(parts)
    z = [int(x or 0) for x in (g("zone_sec") or [])][:5]
    z += [0] * (5 - len(z))
    if sum(z):
        tot = sum(z)
        line += (f"\n   зони: легкі {round(100 * (z[0] + z[1]) / tot)}% · "
                 f"важкі {round(100 * (z[3] + z[4]) / tot)}%")
    if planned:
        line += f"\n   План на сьогодні: {session_label(planned)}"
        if planned.get("kind") in ("easy", "recovery", "long") and sum(z) and \
                (z[3] + z[4]) / sum(z) > 0.2:
            line += " — вийшло важче, ніж треба: легкі дні тримай у зонах 1–2."
    return line


async def tick(user_id: int, send, now: datetime | None = None) -> None:
    """From the health scheduler hook. `send(html, token|None)` posts a
    message (with the plan buttons when a token is given). Never raises."""
    from app import db as database
    from app.core import fitness, garmin
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(fitness.tz())
    today = local.date()
    try:
        async with database.session() as db:
            st = await load_json(db, STATE_KEY)
            # after-workout notes (silent), once per activity, last 2 days only
            noted = set(st.get("noted") or [])
            acts = await fitness.activities_between(db, user_id, today - timedelta(days=1),
                                                    today)
            new = [a for a in acts if a.garmin_id not in noted]
            if st.get("noted") is None:              # first run: no backlog spam
                noted.update(a.garmin_id for a in acts)
                new = []
            plan = await current_plan(db)
            for a in new:
                noted.add(a.garmin_id)
                await send(workout_note(a, planned_on(plan, a.day)), None)
            st["noted"] = sorted(noted)[-60:]
            # Sunday evening: next week's plan
            try:
                hh, mm = (int(x) for x in settings.coach_plan_time.split(":"))
            except ValueError:
                hh, mm = 19, 30
            ws = week_start_for(today)
            await save_json(db, STATE_KEY, st)
            try_at = st.get("plan_try_at")
            retry_ok = not try_at or (now - datetime.fromisoformat(try_at)) >= timedelta(minutes=30)
            if (local.weekday() == 6 and (local.hour, local.minute) >= (hh, mm)
                    and st.get("planned_for") != ws.isoformat() and garmin.configured()
                    and retry_ok):
                st["plan_try_at"] = now.isoformat()
                await save_json(db, STATE_KEY, st)
                res = await preview(db, user_id, ws, today)
                await send(res["text"], res["token"])
                st["planned_for"] = ws.isoformat()     # only once it is delivered
                await save_json(db, STATE_KEY, st)
    except Exception:
        logger.exception("trainer: tick failed")
