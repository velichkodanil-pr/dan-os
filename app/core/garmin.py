"""R16 Garmin Connect — the owner's fenix 7 numbers, read-only.

Garmin has no personal API, so this uses the community library
`garminconnect` (≥ 0.3: its own SSO + DI tokens, no garth). It is blocking
(requests / curl_cffi), so every call runs in a worker thread.

Secrets (CLAUDE.md): the password lives only in Railway variables; the
session tokens (DI access + refresh) are kept Fernet-encrypted in app_state
and rewritten after every sync, because Garmin rotates the refresh token.
Nothing from here is logged except counts and Garmin's error class.

Bootstrapping, in order of preference:
1. tokens already in app_state (normal operation);
2. GARMIN_TOKENS — the JSON printed by scripts/garmin_tokens.py on the
   owner's own computer (works even when Garmin's SSO refuses cloud IPs);
3. GARMIN_EMAIL + GARMIN_PASSWORD — a login from Railway. If the account has
   MFA, Garmin mails a one-time code and /garmin_code finishes the login
   (the code is useless after a minute; the message with it is deleted).

`parse_day` turns Garmin's four answers for one date into a HealthDaily row
(pure, tested on recorded shapes). Day semantics: sleep / HRV / readiness of
date D describe the night that ended on the morning of D; steps / stress /
Body Battery highs and lows describe D itself.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.config import settings

logger = logging.getLogger(__name__)

TOKENS_KEY = "garmin_tokens"
STATE_KEY = "garmin_state"
MFA_TTL_SEC = 600
_mfa: dict = {}          # in memory only: {"client": Garmin, "state": ..., "at": ts}
_client = None           # a logged-in Garmin instance, reused between syncs
_lock = asyncio.Lock()


class GarminUnavailable(Exception):
    """No credentials, login refused, MFA pending — the caller says so."""


def configured() -> bool:
    return bool(settings.garmin_sync_min > 0 and (
        settings.garmin_tokens or (settings.garmin_email and settings.garmin_password)))


# ---------- pure parsing ----------

def _int(v) -> int | None:
    try:
        if v is None or isinstance(v, bool):
            return None
        return int(round(float(v)))
    except (TypeError, ValueError):
        return None


def _nonneg(v) -> int | None:
    """Garmin marks «no data» with -1 / -2."""
    v = _int(v)
    return v if v is not None and v >= 0 else None


def _local_minute(ts_ms) -> int | None:
    """Garmin's *TimestampLocal is local wall time encoded as epoch ms."""
    v = _int(ts_ms)
    if v is None:
        return None
    return int((v // 1000) % 86400) // 60


def parse_day(summary: dict | None, sleep: dict | None, hrv: dict | None,
              readiness, spo2: dict | None = None) -> dict:
    """Garmin answers for one date → HealthDaily fields (missing → None)."""
    s = summary or {}
    dto = (sleep or {}).get("dailySleepDTO") or {}
    scores = (dto.get("sleepScores") or {}).get("overall") or {}
    hs = (hrv or {}).get("hrvSummary") or {}
    base = hs.get("baseline") or {}
    rd = readiness
    if isinstance(rd, list):
        rd = next((x for x in rd if isinstance(x, dict)
                   and x.get("inputContext") == "AFTER_WAKEUP_RESET"),
                  rd[0] if rd and isinstance(rd[0], dict) else None)
    rd = rd if isinstance(rd, dict) else {}
    stress_high = _int(s.get("highStressDuration"))
    intensity = (_int(s.get("moderateIntensityMinutes")) or 0) + \
        2 * (_int(s.get("vigorousIntensityMinutes")) or 0)
    sleep_sec = _int(dto.get("sleepTimeSeconds"))
    return {
        "sleep_sec": sleep_sec if sleep_sec else None,
        "deep_sec": _int(dto.get("deepSleepSeconds")),
        "rem_sec": _int(dto.get("remSleepSeconds")),
        "awake_sec": _int(dto.get("awakeSleepSeconds")),
        "sleep_score": _int(scores.get("value")),
        "bed_min": _local_minute(dto.get("sleepStartTimestampLocal")) if sleep_sec else None,
        "wake_min": _local_minute(dto.get("sleepEndTimestampLocal")) if sleep_sec else None,
        "hrv_night": _int(hs.get("lastNightAvg") or (sleep or {}).get("avgOvernightHrv")),
        "hrv_week": _int(hs.get("weeklyAvg")),
        "hrv_low": _int(base.get("balancedLow")),
        "hrv_high": _int(base.get("balancedUpper")),
        "hrv_status": str(hs.get("status") or (sleep or {}).get("hrvStatus") or "")[:24],
        "readiness": _int(rd.get("score")),
        "readiness_level": str(rd.get("level") or "")[:24],
        "rhr": _int(s.get("restingHeartRate") or (sleep or {}).get("restingHeartRate")),
        "bb_wake": _int(s.get("bodyBatteryAtWakeTime")),
        "bb_high": _int(s.get("bodyBatteryHighestValue")),
        "bb_low": _int(s.get("bodyBatteryLowestValue")),
        "bb_charged": _int(s.get("bodyBatteryChargedValue")),
        "bb_drained": _int(s.get("bodyBatteryDrainedValue")),
        "stress_avg": _nonneg(s.get("averageStressLevel")),
        "stress_max": _nonneg(s.get("maxStressLevel")),
        "stress_high_min": stress_high // 60 if stress_high is not None else None,
        "steps": _int(s.get("totalSteps")),
        "intensity_min": intensity if s else None,
        # R17c: night SpO2 (fenix Pulse Ox during sleep must be on)
        "spo2_avg": _pos_pct((spo2 or {}).get("avgSleepSpO2") or (spo2 or {}).get("averageSpO2")),
        "spo2_low": _pos_pct((spo2 or {}).get("lowestSpO2")),
    }


def _pos_pct(v) -> int | None:
    n = _int(v)
    return n if n is not None and 50 <= n <= 100 else None


def has_night(row) -> bool:
    return bool(row is not None and getattr(row, "sleep_sec", None))


# ---------- tokens ----------

async def _load_tokens(db) -> str | None:
    from app.core.google_client import _fernet
    from app.models import AppState
    row = await db.get(AppState, TOKENS_KEY)
    if row is not None and row.value:
        try:
            return _fernet().decrypt(row.value.encode()).decode()
        except Exception:
            logger.warning("garmin: stored tokens unreadable (CRED_KEY changed?)")
    return None


async def _save_tokens(db, payload: str) -> None:
    from app.core.google_client import _fernet
    from app.models import AppState
    if not payload or not payload.startswith("{"):
        return
    value = _fernet().encrypt(payload.encode()).decode()
    row = await db.get(AppState, TOKENS_KEY)
    if row is None:
        db.add(AppState(key=TOKENS_KEY, value=value))
    elif row.value != value:
        row.value = value
    await db.commit()


async def load_state(db) -> dict:
    from app.models import AppState
    row = await db.get(AppState, STATE_KEY)
    try:
        st = json.loads(row.value) if row and row.value else {}
    except ValueError:
        st = {}
    return st if isinstance(st, dict) else {}


async def save_state(db, st: dict) -> None:
    from app.models import AppState
    row = await db.get(AppState, STATE_KEY) or AppState(key=STATE_KEY)
    row.value = json.dumps(st, ensure_ascii=False)
    db.add(row)
    await db.commit()


def _new_client():
    from garminconnect import Garmin
    return Garmin(settings.garmin_email or None, settings.garmin_password or None,
                  return_on_mfa=True)


def _err_name(exc: Exception) -> str:
    return type(exc).__name__


async def client(db):
    """A logged-in client, or GarminUnavailable with a reason the owner can act on."""
    global _client
    if _client is not None:
        return _client
    if not configured():
        raise GarminUnavailable("not_configured")
    stored = await _load_tokens(db)
    env = (settings.garmin_tokens or "").strip()
    g = _new_client()
    # stored (refreshed) tokens first; a NEW GARMIN_TOKENS value is the owner's
    # way to recover, so it is tried when the stored ones are refused
    for tokens in [t for t in dict.fromkeys([stored, env]) if t and t.startswith("{")]:
        try:
            await asyncio.to_thread(g.login, tokens)
            _client = g
            await _save_tokens(db, g.client.dumps())
            return g
        except Exception as e:
            logger.warning("garmin: tokens refused (%s)", _err_name(e))
            g = _new_client()
    if not (settings.garmin_email and settings.garmin_password):
        raise GarminUnavailable("tokens_refused")
    try:
        status, state = await asyncio.to_thread(g.login)
    except Exception as e:
        logger.warning("garmin: login failed (%s)", _err_name(e))
        raise GarminUnavailable(f"login:{_err_name(e)}") from None
    if status == "needs_mfa":
        _mfa.update(client=g, state=state, at=time.monotonic())
        raise GarminUnavailable("needs_mfa")
    _client = g
    await _save_tokens(db, g.client.dumps())
    logger.info("garmin: logged in with credentials")
    return g


async def finish_mfa(db, code: str) -> bool:
    """/garmin_code — complete a login that waits for Garmin's one-time code."""
    global _client
    g, state, at = _mfa.get("client"), _mfa.get("state"), _mfa.get("at", 0)
    if g is None or time.monotonic() - at > MFA_TTL_SEC:
        _mfa.clear()
        return False
    try:
        await asyncio.to_thread(g.resume_login, state, code.strip())
    except Exception as e:
        logger.warning("garmin: MFA code refused (%s)", _err_name(e))
        return False
    finally:
        _mfa.clear()
    _client = g
    await _save_tokens(db, g.client.dumps())
    st = await load_state(db)
    st.pop("last_error", None)
    st.pop("sync_at", None)       # the next scheduler tick syncs at once
    await save_state(db, st)
    logger.info("garmin: logged in after MFA")
    return True


def mfa_pending() -> bool:
    return bool(_mfa.get("client")) and time.monotonic() - _mfa.get("at", 0) <= MFA_TTL_SEC


def forget_client() -> None:
    global _client
    _client = None


# ---------- fetch + store ----------

def _fetch_day_blocking(g, d: str) -> dict:
    out = {}
    for name, fn in (("summary", g.get_user_summary), ("sleep", g.get_sleep_data),
                     ("hrv", g.get_hrv_data), ("readiness", g.get_training_readiness),
                     ("spo2", g.get_spo2_data)):
        try:
            out[name] = fn(d)
        except Exception as e:     # one missing metric must not lose the day
            out[name] = None
            if "auth" in _err_name(e).lower():
                raise
            logger.info("garmin: %s for %s unavailable (%s)", name, d, _err_name(e))
    return out


async def fetch_day(g, d: date) -> dict:
    raw = await asyncio.to_thread(_fetch_day_blocking, g, d.isoformat())
    return parse_day(raw.get("summary"), raw.get("sleep"), raw.get("hrv"),
                     raw.get("readiness"), raw.get("spo2"))


async def upsert(db, user_id: int, d: date, fields: dict):
    from app.models import HealthDaily
    row = (await db.execute(select(HealthDaily).where(
        HealthDaily.user_id == user_id, HealthDaily.day == d))).scalar_one_or_none()
    if row is None:
        row = HealthDaily(user_id=user_id, domain="personal", day=d)
        db.add(row)
    for k, v in fields.items():
        if v is not None or getattr(row, k, None) is None:
            setattr(row, k, v)
    row.synced_at = datetime.now(timezone.utc)
    return row


def today_local() -> date:
    return datetime.now(ZoneInfo(settings.tz_name)).date()


async def sync(db, user_id: int, days: list[date]) -> int:
    """Fetch and store these days. Returns how many were stored."""
    async with _lock:
        g = await client(db)
        n = 0
        try:
            for d in days:
                fields = await fetch_day(g, d)
                await upsert(db, user_id, d, fields)
                n += 1
        except Exception as e:
            if "auth" in _err_name(e).lower():
                forget_client()
            raise
        finally:
            await db.commit()
            try:
                await _save_tokens(db, g.client.dumps())
            except Exception:
                logger.exception("garmin: token save failed")
        return n


def backfill_batch(st: dict, today: date, total: int, batch: int = 7) -> list[date]:
    """Pure: the next older days to fetch (state keeps the oldest done)."""
    oldest = st.get("backfilled_to")
    start = date.fromisoformat(oldest) if oldest else today - timedelta(days=1)
    floor = today - timedelta(days=total)
    out = []
    d = start - timedelta(days=1)
    while d >= floor and len(out) < batch:
        out.append(d)
        d -= timedelta(days=1)
    return out
