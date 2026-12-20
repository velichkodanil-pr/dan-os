"""R18 — data for the owner's own fenix 7 watch face (Connect IQ, `watchface/`).

GET /watch/face answers one small JSON the watch fetches every 15 minutes
through the phone: today's training verdict (🟢🟡🔴), this morning's Body
Battery and Travelon sales for today so far against the same time a week ago.
The live Body Battery comes from the watch's own sensor history, not from here.

Access: the watch's own random key, paired once with a 6-digit code the face
shows and the owner sends as `/watch 123456` (a watch face cannot sign Telegram
initData, and settings of a side-loaded app cannot be edited in Garmin
Connect). Only the key's SHA-256 is kept (app_state["watch_face"]); pairing a
new watch replaces the old key, `/watch off` revokes it. Nothing paired →
every request is 401.

Two domains, by the owner's request (DECISIONS 2026-12-20): the verdict is
personal, the sales count is travelon. They are two separate deterministic
queries put side by side — no model, no text from either domain reaches the
other, nothing is written. The payload is numbers only: no order numbers,
agencies, hotels, countries, reasons or health values beyond the two above.
"""
import asyncio
import hashlib
import hmac
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.config import settings

logger = logging.getLogger(__name__)

SCHEMA = 1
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


# ---------- personal: the day's verdict ----------

async def verdict_part(db, user_id: int) -> dict:
    """{'tier': 0|1|2|None, 'plan': kind|None, 'bb': int|None}; None tier while
    last night has not synced."""
    from app.core import garmin, health, trainer
    today = garmin.today_local()
    rows = await health.rows_between(db, user_id, today - timedelta(days=28), today)
    row = next((r for r in rows if r.day == today), None)
    if not garmin.has_night(row):
        return {"tier": None, "plan": None, "bb": None}
    base = health.baseline([r for r in rows if r.day < today])
    tier, _reasons, planned = await trainer.day_verdict(db, user_id, today, row, base)
    return {"tier": tier, "plan": (planned or {}).get("kind"),
            "bb": int(row.bb_wake) if row.bb_wake is not None else None}


# ---------- travelon: sales today ----------

def sales_counts(cur: list, prev: list | None) -> dict:
    """Pure: new sales (no tests, no rebooking copies) now and a week ago."""
    from app.core import bookings
    new = bookings.sales(cur)
    eur = sum(o.approx_eur or 0 for o in new)
    return {"n": len(new),
            "prev": len(bookings.sales(prev)) if prev is not None else None,
            "eur": int(round(eur))}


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
    return sales_counts(cur, None if isinstance(prev, BaseException) else prev)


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
                _cache["verdict"] = {"tier": None, "plan": None, "bb": None}
            _cache["verdict_at"] = mono
        if _cache["sales_at"] == 0.0 or mono - _cache["sales_at"] > SALES_SECONDS:
            _cache["sales"] = await sales_part(now)
            _cache["sales_at"] = mono
        v, s = _cache["verdict"], _cache["sales"]
    local = now.astimezone(ZoneInfo(settings.tz_name))
    return {"v": SCHEMA, "at": local.strftime("%H:%M"),
            "tier": v["tier"], "plan": v["plan"], "bb": v["bb"],
            "n": s["n"] if s else None, "prev": s["prev"] if s else None,
            "eur": s["eur"] if s else None}
