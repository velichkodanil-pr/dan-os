"""R18 — data for the owner's own fenix 7 watch face (Connect IQ, `watchface/`).

GET /watch/face answers one small JSON the watch fetches every 15 minutes
through the phone: today's training verdict (🟢🟡🔴), the health tier (the
verdict made worse by the doctor's signals), this morning's Body Battery,
Travelon sales for today so far against the same time a week ago and against
the day's plan (v2), the last unread page of the attention bus (v3: one
topic word, its level and how many), and Kyiv's UTC offset for the second
clock. Live Body
Battery, heart rate, steps and the weather come from the watch itself.

Access: the watch's own random key, paired once with a 6-digit code the face
shows and the owner sends as `/watch 123456` (a watch face cannot sign Telegram
initData, and settings of a side-loaded app cannot be edited in Garmin
Connect). Only the key's SHA-256 is kept (app_state["watch_face"]); pairing a
new watch replaces the old key, `/watch off` revokes it. Nothing paired →
every request is 401.

Two domains, by the owner's request (DECISIONS 2026-12-20): the verdict is
personal, the sales count is travelon. They are two separate deterministic
queries put side by side — no model, no text from either domain reaches the
other, nothing is written. The payload is numbers and one topic word from a
fixed list (WATCH_TOPIC): no order numbers, agencies, hotels, countries,
reasons, alert texts or health values beyond the two above.
"""
import asyncio
import hashlib
import hmac
import logging
import secrets
import time
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.config import settings

logger = logging.getLogger(__name__)

SCHEMA = 3
KEY_STATE = "watch_face"
SALES_SECONDS = 600            # the report is ~1 MB on a busy day
VERDICT_SECONDS = 300

_cache: dict = {"sales_at": 0.0, "sales": None, "verdict_at": 0.0, "verdict": None}
_lock: dict = {"loop": None, "lock": None}


def _get_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    if _lock["loop"] is not loop:
        _lock.update(loop=loop, lock=asyncio.Lock())
    return _lock["lock"]


def reset_cache() -> None:
    _cache.update(sales_at=0.0, sales=None, verdict_at=0.0, verdict=None)
    _plan_try.update(at=0.0, running=False)


# ---------- key (paired from the watch) ----------
#
# The watch makes its own random key on first start and keeps it. An unknown
# key gets a 6-digit pairing code (and no data) that the face shows; the owner
# sends `/watch 123456` in the private chat and that key becomes the one
# allowed. Nothing secret ever passes through Telegram, and a stranger's
# request can at most add a pending code nobody will confirm.

KEY_MIN, KEY_MAX = 24, 64
PENDING_MAX = 5
PENDING_TTL_SEC = 30 * 60


def _sha(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def valid_key_shape(key: str) -> bool:
    return KEY_MIN <= len(key) <= KEY_MAX and all(c in "0123456789abcdef" for c in key)


async def _state(db) -> dict:
    from app.core import trainer
    return await trainer.load_json(db, KEY_STATE)


async def _save(db, st: dict) -> None:
    from app.core import trainer
    await trainer.save_json(db, KEY_STATE, st)


async def check_key(db, presented: str) -> bool:
    presented = (presented or "").strip().lower()
    sha = (await _state(db)).get("sha")
    if not sha or not presented:
        return False
    return hmac.compare_digest(sha, _sha(presented))


async def pairing_code(db, presented: str, now: float | None = None) -> str | None:
    """The code to show on the watch for this unknown key (same code while it
    is pending); None for a malformed key."""
    presented = (presented or "").strip().lower()
    if not valid_key_shape(presented):
        return None
    now = now or time.time()
    st = await _state(db)
    pending = {k: v for k, v in (st.get("pending") or {}).items()
               if v.get("exp", 0) > now}
    sha = _sha(presented)
    if sha in pending:
        pending[sha]["exp"] = now + PENDING_TTL_SEC
        code = pending[sha]["code"]
    else:
        used = {v["code"] for v in pending.values()}
        code = f"{secrets.randbelow(1_000_000):06d}"
        while code in used:
            code = f"{secrets.randbelow(1_000_000):06d}"
        pending[sha] = {"code": code, "exp": now + PENDING_TTL_SEC}
        if len(pending) > PENDING_MAX:      # keep the newest few
            for k in sorted(pending, key=lambda k: pending[k]["exp"])[:-PENDING_MAX]:
                pending.pop(k)
    st["pending"] = pending
    await _save(db, st)
    return code


async def confirm_pairing(db, code: str, now: float | None = None) -> bool:
    """Owner typed the code from the watch: that key becomes the only one."""
    now = now or time.time()
    code = (code or "").strip()
    st = await _state(db)
    for sha, v in (st.get("pending") or {}).items():
        if v.get("code") == code and v.get("exp", 0) > now:
            await _save(db, {"sha": sha,
                             "paired": datetime.now(timezone.utc).isoformat()})
            return True
    return False


async def revoke_key(db) -> bool:
    had = bool((await _state(db)).get("sha"))
    await _save(db, {})
    return had


async def paired_at(db) -> str | None:
    st = await _state(db)
    return st.get("paired") if st.get("sha") else None


def key_from_header(authorization: str) -> str:
    v = (authorization or "").strip()
    return v[7:].strip() if v.lower().startswith("bearer ") else ""


# ---------- personal: the day's verdict and the health tier ----------

_NO_NIGHT = {"tier": None, "plan": None, "bb": None, "hl": None, "fl": 0}


async def verdict_part(db, user_id: int) -> dict:
    """tier: the training verdict 0|1|2 (None while last night has not
    synced); hl: the health tier for the left half-ring — the verdict made
    worse by the doctor's early-warning signals (P1 → red, P2 → yellow);
    fl: how many signals are active (the texts stay in /doctor)."""
    from app.core import doctor, garmin, health, trainer
    today = garmin.today_local()
    rows = await health.rows_between(db, user_id, today - timedelta(days=60), today)
    row = next((r for r in rows if r.day == today), None)
    if not garmin.has_night(row):
        return dict(_NO_NIGHT)
    base = health.baseline([r for r in rows
                            if today - timedelta(days=28) <= r.day < today])
    tier, _reasons, planned = await trainer.day_verdict(db, user_id, today, row, base)
    hl, fl = tier, 0
    try:
        flags = doctor.flags(rows, today)
        fl = len(flags)
        if any(f.level == 1 for f in flags):
            hl = 2
        elif flags:
            hl = max(hl, 1)
    except Exception:
        logger.exception("watch_face: doctor flags failed")
    return {"tier": tier, "plan": (planned or {}).get("kind"),
            "bb": int(row.bb_wake) if row.bb_wake is not None else None,
            "hl": hl, "fl": fl}


# ---------- travelon: sales today ----------

def counts_as_order(o, as_of: date | None = None) -> bool:
    """Mirrors «Заявки» of the Travelon dashboard (dashboard-travelon
    analytics.agg): a booked order — not cancelled, not «Not confirmed» — with
    a hotel country (ticket-only / insurance-only orders are out); test orders
    out. Rebooking copies count: the new order is the live sale.
    `as_of` (a past day): an order cancelled after that day still counts — the
    period «as it looked then», as the dashboard compares."""
    if o.is_test or not o.has_country or o.not_confirmed:
        return False
    if not o.cancelled:
        return True
    return as_of is not None and o.cancelled_on is not None and o.cancelled_on > as_of


def sales_counts(cur: list, prev: list | None, prev_day: date | None = None) -> dict:
    """Pure: today's orders (dashboard definition) and the same time a week
    ago as it looked then."""
    new = [o for o in cur if counts_as_order(o)]
    eur = sum(o.approx_eur or 0 for o in new)
    return {"n": len(new),
            "prev": (len([o for o in prev if counts_as_order(o, prev_day)])
                     if prev is not None else None),
            "eur": int(round(eur))}


def breakdown(cur: list) -> str:
    """Counts only, for the log: why the raw report differs from «Заявки»."""
    c = {"all": len(cur), "orders": 0, "cancelled": 0, "not_confirmed": 0,
         "no_country": 0, "test": 0}
    for o in cur:
        if counts_as_order(o):
            c["orders"] += 1
        elif o.is_test:
            c["test"] += 1
        elif o.cancelled:
            c["cancelled"] += 1
        elif o.not_confirmed:
            c["not_confirmed"] += 1
        else:
            c["no_country"] += 1
    return " ".join(f"{k}={v}" for k, v in c.items())


async def sales_part(now: datetime) -> dict | None:
    from app.core import bookings, travelon
    if not travelon.configured():
        return None
    local = now.astimezone(ZoneInfo(settings.tz_name))
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    week = timedelta(days=7)
    cur, prev = await asyncio.gather(bookings.fetch_created(start, local),
                                     bookings.fetch_created(start - week, local - week),
                                     return_exceptions=True)
    if isinstance(cur, BaseException):
        logger.warning("watch_face: sales unavailable (%s)", type(cur).__name__)
        return None
    logger.info("watch_face: orders today %s", breakdown(cur))
    return sales_counts(cur, None if isinstance(prev, BaseException) else prev,
                        (local - week).date())


# ---------- travelon: the day's plan (plan / fact) ----------
#
# There is no sales plan in the system, so the plan for today is the typical
# same weekday: the average of the last PLAN_WEEKS same weekdays, times the
# owner's growth factor — or the fixed number he set (`/watch plan 35`).
# "Expected by now" follows the same days' hour-by-hour curve, so the watch can
# say whether the day is on pace. Kept in app_state: 24 averaged counts per
# weekday — no orders, no agencies, no money.

PLAN_STATE = "watch_face_plan"   # {"fixed", "growth", "day", "curve", "days", "cv"}
CURVE_VERSION = 2                # 2: orders counted as the dashboard does (R18.2)
PLAN_WEEKS = 4
PLAN_MIN_DAYS = 2
PLAN_RETRY_SEC = 30 * 60
GROWTH_MIN, GROWTH_MAX = 0.5, 3.0
FIXED_MAX = 5000

_plan_try: dict = {"at": 0.0, "running": False}
_tasks: set = set()


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def hour_curve(days: list[list]) -> list[float]:
    """Pure: the average CUMULATIVE number of orders (dashboard definition, as
    each day looked at its end) by the end of each hour (24 values)."""
    if not days:
        return []
    total = [0.0] * 24
    for orders in days:
        per_hour = [0] * 24
        for o in orders:
            if o.created_at is not None and counts_as_order(o, o.created_at.date()):
                per_hour[o.created_at.hour] += 1
        run = 0
        for h in range(24):
            run += per_hour[h]
            total[h] += run
    return [round(v / len(days), 2) for v in total]


def plan_numbers(curve: list[float] | None, fixed: int | None, growth: float,
                 local: datetime) -> tuple[int | None, int | None]:
    """Pure: (plan for the whole day, expected by `local`); None when unknown."""
    full = curve[23] if curve and len(curve) == 24 else None
    if fixed:
        plan = int(fixed)
    elif full:
        plan = max(1, int(round(full * growth)))
    else:
        return None, None
    if not full:
        return plan, None
    h = local.hour
    before = curve[h - 1] if h else 0.0
    by_now = before + (curve[h] - before) * (local.minute / 60)
    return plan, int(round(plan * by_now / full))


async def refresh_curve(now: datetime) -> bool:
    """Fetch the last PLAN_WEEKS same weekdays and store today's curve."""
    from app import db as database
    from app.core import bookings, trainer
    local = now.astimezone(ZoneInfo(settings.tz_name))
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    got = await asyncio.gather(*[
        bookings.fetch_created(start - timedelta(days=7 * k),
                               start - timedelta(days=7 * k) + timedelta(days=1))
        for k in range(1, PLAN_WEEKS + 1)], return_exceptions=True)
    days = [d for d in got if not isinstance(d, BaseException)]
    if len(days) < PLAN_MIN_DAYS:
        logger.warning("watch_face: plan curve unavailable (%d of %d days)",
                       len(days), PLAN_WEEKS)
        return False
    async with database.session() as db:
        st = await trainer.load_json(db, PLAN_STATE)
        st.update(day=local.date().isoformat(), curve=hour_curve(days), days=len(days),
                  cv=CURVE_VERSION)
        await trainer.save_json(db, PLAN_STATE, st)
    logger.info("watch_face: plan curve refreshed (%d days)", len(days))
    return True


async def _refresh_guarded(now: datetime) -> None:
    try:
        await refresh_curve(now)
    except Exception:
        logger.exception("watch_face: plan curve failed")
    finally:
        _plan_try["running"] = False


def _fresh(st: dict, local: datetime) -> bool:
    return st.get("day") == local.date().isoformat() and st.get("cv") == CURVE_VERSION


async def plan_part(db, now: datetime) -> dict:
    """{'sp': plan today, 'se': expected by now}; starts the daily curve
    refresh in the background when today's curve is not there yet."""
    from app.core import trainer, travelon
    local = now.astimezone(ZoneInfo(settings.tz_name))
    st = await trainer.load_json(db, PLAN_STATE)
    fresh = _fresh(st, local)
    mono = time.monotonic()
    if (not fresh and travelon.configured() and not _plan_try["running"]
            and (_plan_try["at"] == 0.0 or mono - _plan_try["at"] > PLAN_RETRY_SEC)):
        _plan_try.update(at=mono, running=True)
        _spawn(_refresh_guarded(now))
    plan, exp = plan_numbers(st.get("curve") if fresh else None, st.get("fixed"),
                             float(st.get("growth") or 1.0), local)
    return {"sp": plan, "se": exp}


async def set_plan(db, arg: str) -> str | None:
    """`35` → fixed per day, `+15%` / `-10%` → growth over the typical day,
    `auto` → the typical day. Returns an error text or None."""
    from app.core import trainer
    arg = (arg or "").strip().lower().replace(",", ".")
    st = await trainer.load_json(db, PLAN_STATE)
    if arg in ("auto", "авто"):
        st.update(fixed=None, growth=1.0)
    elif arg.endswith("%"):
        try:
            growth = 1.0 + float(arg[:-1]) / 100
        except ValueError:
            return "Не зрозумів відсоток. Приклад: /watch plan +15%"
        if not GROWTH_MIN <= growth <= GROWTH_MAX:
            return "Відсоток має бути від -50% до +200%."
        st.update(fixed=None, growth=round(growth, 3))
    elif arg.isdigit() and 0 < int(arg) <= FIXED_MAX:
        st.update(fixed=int(arg))
    else:
        return ("Формат: /watch plan 35 (заявок на день) · /watch plan +15% "
                "(до типового дня) · /watch plan auto")
    await trainer.save_json(db, PLAN_STATE, st)
    return None


DOW_UA = ("понеділок", "вівторок", "середа", "четвер", "пʼятниця", "субота", "неділя")


async def plan_text(db, now: datetime | None = None) -> str:
    from app.core import trainer
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(ZoneInfo(settings.tz_name))
    part = await plan_part(db, now)
    st = await trainer.load_json(db, PLAN_STATE)
    fresh = _fresh(st, local)
    full = (st.get("curve") or [None] * 24)[23] if fresh else None
    growth = float(st.get("growth") or 1.0)
    if part["sp"] is None:
        return ("📊 План заявок на сьогодні ще рахується (типовий день за "
                f"{PLAN_WEEKS} тижні) — спитай за кілька хвилин.")
    if st.get("fixed"):
        how = "задано вручну"
    else:
        how = f"типовий {DOW_UA[local.weekday()]} за {st.get('days') or PLAN_WEEKS} тижні: {full:g}"
        if abs(growth - 1.0) > 1e-9:
            how += f" × {growth:g}"
    lines = [f"📊 <b>План заявок на сьогодні: {part['sp']}</b> ({how})"]
    if part["se"] is not None:
        lines.append(f"На {local.strftime('%H:%M')} за графіком мало б бути {part['se']}.")
    lines.append("Змінити: /watch plan 35 · /watch plan +15% · /watch plan auto")
    return "\n".join(lines)


# ---------- the last alert (R20) ----------
#
# The pager needs the phone to ring; the face is the surface he looks at all
# day. So an unread P0 / P1 is also a word at the top of the face. It goes away
# on ✅ / 🔕 / ⏸ in Telegram, or by itself: a page nobody pressed must not
# stay for days. Held (quiet hours) and undelivered pages show as well — then
# the face is the only place that knows.

WATCH_TOPIC = {"ajax": "AJAX", "power": "БАТАРЕЯ", "travelon": "ЗАЯВКА",
               "railway": "БОТ", "dan_os": "DAN.OS", "health": "ЛІКАР",
               "money": "КАРТКА", "test": "ТЕСТ"}
ALERT_HOURS = {0: 12, 1: 3}      # by level; counted from the delivery


def pick_alert(events: list, now: datetime) -> dict:
    """Pure: {'al': level, 'ak': topic, 'ac': how many}; Nones when quiet.
    The most critical first, then the newest."""
    live = []
    for e in events:
        since = e.last_sent_at or e.at
        waiting = e.status in ("held", "pending")
        if waiting or now - since < timedelta(hours=ALERT_HOURS[e.level]):
            live.append(e)
    if not live:
        return {"al": None, "ak": None, "ac": 0}
    top = min(live, key=lambda e: (e.level, -e.at.timestamp()))
    return {"al": top.level, "ak": WATCH_TOPIC.get(top.kind.split(".")[0], "УВАГА"),
            "ac": len(live)}


async def alert_part(db, now: datetime) -> dict:
    from sqlalchemy import select
    from app.models import AttentionEvent
    rows = (await db.execute(
        select(AttentionEvent).where(
            AttentionEvent.at >= now - timedelta(hours=36),
            AttentionEvent.level <= 1, AttentionEvent.acked_at.is_(None),
            AttentionEvent.status.in_(("sent", "flushed", "held", "pending")))
    )).scalars().all()
    return pick_alert(rows, now)


# ---------- snapshot ----------

async def snapshot(db, user_id: int, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    mono = time.monotonic()
    async with _get_lock():
        if _cache["verdict"] is None or mono - _cache["verdict_at"] > VERDICT_SECONDS:
            try:
                _cache["verdict"] = await verdict_part(db, user_id)
            except Exception:
                logger.exception("watch_face: verdict failed")
                _cache["verdict"] = dict(_NO_NIGHT)
            _cache["verdict_at"] = mono
        if _cache["sales_at"] == 0.0 or mono - _cache["sales_at"] > SALES_SECONDS:
            _cache["sales"] = await sales_part(now)
            _cache["sales_at"] = mono
        v, s = _cache["verdict"], _cache["sales"]
    try:
        p = await plan_part(db, now)
    except Exception:
        logger.exception("watch_face: plan failed")
        p = {"sp": None, "se": None}
    try:                                     # never cached: it is the news
        a = await alert_part(db, now)
    except Exception:
        logger.exception("watch_face: alert failed")
        a = {"al": None, "ak": None, "ac": 0}
    local = now.astimezone(ZoneInfo(settings.tz_name))
    return {"v": SCHEMA, "at": local.strftime("%H:%M"),
            "koff": int(local.utcoffset().total_seconds()),
            "tier": v["tier"], "plan": v["plan"], "bb": v["bb"],
            "hl": v["hl"], "fl": v["fl"],
            "n": s["n"] if s else None, "prev": s["prev"] if s else None,
            "eur": s["eur"] if s else None,
            "sp": p["sp"] if s else None, "se": p["se"] if s else None, **a}
