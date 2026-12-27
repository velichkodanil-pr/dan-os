"""R16 attention bus — one place decides what deserves the owner's wrist.

Why: the fenix 7 vibrates for EVERY notification of an app it is allowed to
mirror (Garmin Connect filters by app, not by chat or Android channel, and a
Telegram «silent» message still lands in the shade). So the watch cannot be
tuned message by message — only chat by chat. The design is a pager:

- one PAGER chat (a group with the bot, chosen with /pager_here) is the only
  DAN.OS chat left unmuted on the phone; every other DAN.OS chat is muted;
- every producer (power, Ajax, TravelON, providers, Railway fleet, Garmin)
  offers its event here with a KIND; the bus decides the LEVEL:

  P0 critical  — pager, loud, any hour; repeats every ATTENTION_REPEAT_MIN
                 until ✅ (at most ATTENTION_REPEAT_MAX times)
  P1 important — pager, loud; inside quiet hours it is held and the night's
                 events arrive as ONE summary when quiet hours end; above
                 ATTENTION_P1_CAP pages a day it is demoted to P2
  P2 info      — never on the pager. Producers that already posted their
                 own message («home») stay as they are; for others the bus
                 posts a silent message in the private chat
  P3 log       — recorded only (counted in /alerts and in the analytics)

- the owner tunes it without code: 🔕 on a page lowers that kind by one level
  for good, ⏸ silences the kind for 24 h, /alerts set|reset|quiet.

R20 — nothing is lost to a Telegram hiccup. An event is stored as `pending`
BEFORE the send and leaves that state only when Telegram accepted it; the
tick retries with a growing pause for PENDING_MAX_H hours, and a late page
says when the event really happened. A crash or a timeout can therefore repeat
a message, never swallow one.

Deterministic, no model. Every offer is a row in attention_events (short
title only), which also feeds the stress analytics (alerts per day).
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from app.config import settings

logger = logging.getLogger(__name__)

P0, P1, P2, P3 = 0, 1, 2, 3
LEVEL_ICON = {P0: "🚨", P1: "⚠️", P2: "ℹ️", P3: "📋"}
LEVEL_NAME = {P0: "критичне", P1: "важливе", P2: "інфо", P3: "журнал"}
PREFS_KEY = "attention_prefs"
PAGER_KEY = "attention_chat_id"
SNOOZE_HOURS = 24

SEND_TIMEOUT_SEC = 20
RETRY_SEC = (30, 60, 120, 300, 300, 600, 900)   # pause after the Nth failure
PENDING_MAX_H = 24               # older than this is given up («failed»)
PAGER_TRIES = 3                  # then the private chat is tried as well
LATE_MIN = 10                    # delivered later than this → says when it was


@dataclass(frozen=True)
class Kind:
    level: int
    label: str
    cooldown_min: int = 0      # same dedupe key inside this window → merged


# Default level per kind. Unknown kinds are P2: a new producer never pages
# until someone decides it should.
KINDS: dict[str, Kind] = {
    "ajax.alarm": Kind(P0, "Ajax: тривога", 2),
    "ajax.event": Kind(P1, "Ajax: збій / живлення / зв'язок", 10),
    "ajax.info": Kind(P3, "Ajax: охорона увімк./вимк.", 0),
    "power.grid": Kind(P2, "Світло: зникло / з'явилося", 0),
    "power.alert": Kind(P1, "Інвертор і батареї: низький заряд, температура, аварії", 30),
    "travelon.bookings": Kind(P1, "TravelON: великі заявки й ануляції", 0),
    "railway.down": Kind(P1, "Railway: бот упав / деплой не зібрався", 0),
    "railway.up": Kind(P2, "Railway: бот відновився", 0),
    "dan_os.provider": Kind(P1, "DAN.OS: модель / сервіс не відповідає", 60),
    "dan_os.provider_ok": Kind(P2, "DAN.OS: модель знову відповідає", 0),
    "dan_os.spend": Kind(P2, "DAN.OS: витрати на токени понад ліміт", 0),
    "health.readiness": Kind(P2, "Garmin: ранкова готовність", 0),
    "health.garmin": Kind(P2, "Garmin: немає доступу / синхронізації", 720),
    "health.flag": Kind(P2, "Здоров'я: сигнали з годинника (недосип, HRV, пульс)", 0),
    "health.alert": Kind(P1, "Здоров'я: сильні сигнали (пульс +10, низький SpO2)", 0),
    "money.suspicious": Kind(P0, "Гроші: підозріла операція по картці mono", 0),
    "money.big": Kind(P1, "Гроші: велика витрата з картки mono", 0),
    "money.income": Kind(P1, "Гроші: велике надходження на mono", 0),
    "test": Kind(P1, "Перевірка пейджера", 0),
}


def kind_of(kind: str) -> Kind:
    return KINDS.get(kind, Kind(P2, kind, 0))


# ---------- pure decisions (tested) ----------

def parse_window(raw: str) -> tuple[int, int] | None:
    """«23:00-07:30» → (1380, 450) minutes of day; None if empty / broken."""
    try:
        a, b = (x.strip() for x in (raw or "").split("-", 1))
        ah, am = (int(x) for x in a.split(":"))
        bh, bm = (int(x) for x in b.split(":"))
    except ValueError:
        return None
    start, end = ah * 60 + am, bh * 60 + bm
    if not (0 <= start < 1440 and 0 <= end < 1440) or start == end:
        return None
    return start, end


def in_window(now_local: datetime, window: tuple[int, int] | None) -> bool:
    if window is None:
        return False
    m = now_local.hour * 60 + now_local.minute
    start, end = window
    return start <= m < end if start < end else (m >= start or m < end)


def effective_level(kind: str, prefs: dict, now_utc: datetime,
                    forced: int | None = None) -> tuple[int, int, bool]:
    """(base, effective, snoozed). An explicit level from the producer is the
    base; the owner's override wins over it; a snooze makes it P3."""
    base = forced if forced is not None else kind_of(kind).level
    level = base
    ov = (prefs.get("overrides") or {}).get(kind)
    if isinstance(ov, int) and P0 <= ov <= P3:
        level = ov
    until = (prefs.get("snooze") or {}).get(kind)
    snoozed = False
    if until:
        try:
            snoozed = datetime.fromisoformat(until) > now_utc
        except ValueError:
            snoozed = False
    if snoozed and level > P0:      # a snooze never hides a P0
        level = P3
    return base, level, snoozed


def route(level: int, *, quiet: bool, p1_today: int, cap: int,
          home: bool) -> tuple[str, int]:
    """(status, final level). status: page | held | home | owner | log."""
    if level == P0:
        return "page", P0
    if level == P1:
        if quiet:
            return "held", P1
        if cap > 0 and p1_today >= cap:
            level = P2          # demoted: over the daily budget
        else:
            return "page", P1
    if level == P2:
        return ("home", P2) if home else ("owner", P2)
    return "log", P3


def page_text(level: int, title: str, body: str = "", repeat: int = 0) -> str:
    """Watch-first: the meaning must fit the first line the fenix shows.
    Input is plain text; output is Telegram HTML."""
    from app.core.briefs import h
    title = " ".join((title or "").split())[:90]
    icon = LEVEL_ICON[P0] if level == P0 and not title.startswith("🚨") else ""
    head = f"{icon} {h(title)}".strip()
    if repeat:
        head = f"🔁 {head}"
    body = (body or "").strip()
    if len(body) > 400:
        body = body[:399].rstrip() + "…"
    return head if not body else f"<b>{head}</b>\n{h(body)}"


def retry_pause(fails: int) -> timedelta:
    """How long the bus waits after `fails` failed sends in a row."""
    return timedelta(seconds=RETRY_SEC[min(max(fails, 1), len(RETRY_SEC)) - 1])


def late_note(at_local: datetime, now_local: datetime) -> str:
    """«Із запізненням» for a page that could not go out in time, else ''."""
    if now_local - at_local < timedelta(minutes=LATE_MIN):
        return ""
    fmt = "%H:%M" if at_local.date() == now_local.date() else "%d.%m %H:%M"
    return f"⏱ Із запізненням: подія о {at_local.strftime(fmt)}"


def first_line(text_html: str) -> tuple[str, str]:
    """A producer's HTML message → (plain first line, plain rest)."""
    from app.telegram.safe_send import plain_from_html
    plain = plain_from_html(text_html).strip()
    head, _, rest = plain.partition("\n")
    return head.strip(), rest.strip()


def flush_text(rows: list[tuple[str, str]]) -> str:
    """One message for everything held during quiet hours: [(time, title)]."""
    from app.core.briefs import h
    lines = [f"🌅 <b>Поки була тиха година — {len(rows)} важлив"
             f"{'е' if len(rows) == 1 else 'их'}</b>"]
    for at, title in rows[:12]:
        lines.append(f"• {at} {h(title[:90])}")
    if len(rows) > 12:
        lines.append(f"… і ще {len(rows) - 12}")
    return "\n".join(lines)


# ---------- persistence ----------

async def load_prefs(db) -> dict:
    from app.models import AppState
    row = await db.get(AppState, PREFS_KEY)
    try:
        prefs = json.loads(row.value) if row and row.value else {}
    except ValueError:
        prefs = {}
    return prefs if isinstance(prefs, dict) else {}


async def save_prefs(db, prefs: dict) -> None:
    from app.models import AppState
    row = await db.get(AppState, PREFS_KEY) or AppState(key=PREFS_KEY)
    row.value = json.dumps(prefs, ensure_ascii=False)
    db.add(row)
    await db.commit()


def quiet_window(prefs: dict) -> tuple[int, int] | None:
    return parse_window(prefs.get("quiet") or settings.attention_quiet)


async def pager_chat(db) -> int:
    """/pager_here wins, then ATTENTION_CHAT_ID, then the owner's private chat."""
    from app.models import AppState
    row = await db.get(AppState, PAGER_KEY)
    for raw in ((row.value if row else ""), settings.attention_chat_id):
        raw = (raw or "").strip()
        if raw.lstrip("-").isdigit():
            return int(raw)
    return int(settings.owner_telegram_id)


def _local(now_utc: datetime) -> datetime:
    return now_utc.astimezone(ZoneInfo(settings.tz_name))


def _day_start_utc(now_utc: datetime) -> datetime:
    loc = _local(now_utc)
    return loc.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


# ---------- the bus ----------

# deliver(chat_id, html, loud, event_id) -> message_id. Set by app.main.
Deliver = Callable[[int, str, bool, "int | None"], Awaitable["int | None"]]
_deliver: Deliver | None = None
_lock = asyncio.Lock()
# chat → (failed sends in a row, no retry before). Per chat, so one that
# refuses the bot never holds back pages meant for another.
_retry: dict[int, tuple[int, datetime]] = {}
# Bodies of undelivered events, in memory only: the table keeps titles, never
# texts. After a restart a pending event is delivered with its title alone.
_bodies: dict[int, str] = {}


def set_sink(deliver: Deliver | None) -> None:
    global _deliver
    _deliver = deliver
    _retry.clear()
    _bodies.clear()


def _paused(chat: int, now: datetime) -> bool:
    return chat in _retry and now < _retry[chat][1]


async def _send(chats: list[int], html: str, loud: bool, event_id: int | None,
                now: datetime) -> tuple[int, int | None] | None:
    """One attempt, first chat that accepts wins: (chat, message_id) or None.
    Never raises; keeps each chat's retry pause."""
    if _deliver is None:
        logger.warning("attention: no sink — message kept for later")
        return None
    for chat in chats:
        try:
            mid = await asyncio.wait_for(_deliver(chat, html, loud, event_id),
                                         SEND_TIMEOUT_SEC)
        except Exception as e:
            logger.warning("attention: send failed (%s)", type(e).__name__)
            fails = _retry.get(chat, (0, now))[0] + 1
            _retry[chat] = (fails, now + retry_pause(fails))
            continue
        _retry.pop(chat, None)
        return chat, mid
    return None


async def _chats(db, level: int, tries: int) -> list[int]:
    """Where an event goes, in order. A pager that keeps refusing (deleted
    group, bot removed) must not hide a page: the private chat is the
    fallback. The pager is still tried first, so after a plain outage pages
    land where the owner hears them."""
    owner = int(settings.owner_telegram_id)
    if level > P1:
        return [owner]
    pager = await pager_chat(db)
    tries = max(tries, _retry.get(pager, (0, None))[0])
    return [pager, owner] if tries >= PAGER_TRIES and pager != owner else [pager]


async def _deliver_event(db, ev, now: datetime, body: str,
                         chats: list[int] | None = None) -> bool:
    """Try to deliver one stored event; it stays `pending` when that fails.
    `repeats` counts failed attempts until delivery, ✅ reminders after it."""
    note = late_note(_local(ev.at), _local(now))
    text = page_text(ev.level, ev.title, "\n".join(x for x in (note, body) if x))
    loud = ev.level <= P1
    done = await _send(chats or await _chats(db, ev.level, ev.repeats), text,
                       loud, ev.id if loud else None, now)
    if done is None:
        ev.repeats += 1
        _bodies[ev.id] = body
        return False
    ev.chat_id, ev.message_id = done
    ev.last_sent_at, ev.repeats = now, 0
    ev.status = "sent" if loud else "owner"
    _bodies.pop(ev.id, None)
    return True


async def emit(kind: str, title: str, body: str = "", *, dedupe: str = "",
               level: int | None = None, home: bool = False,
               now_utc: datetime | None = None) -> str:
    """Offer one event. `title` / `body` are PLAIN text (escaped here).
    `home=True`: the producer already posted its own detailed message, so a
    P2/P3 needs nothing more from the bus. Returns the status. Never raises —
    a broken bus must not cost the producer its own message."""
    try:
        return await _emit(kind, title, body, dedupe=dedupe, level=level,
                           home=home, now_utc=now_utc)
    except Exception:
        logger.exception("attention: emit failed for %s", kind)
        return "error"


async def offer(kind: str, html: str, *, delivered: bool = True) -> str:
    """A producer's own HTML message → the bus. Plain title = its first line.
    `delivered=False`: the producer could not post it (Telegram was down), so
    the bus carries the message itself and retries it."""
    head, rest = first_line(html)
    # a P3 is «recorded only» because its home message exists; here it does not
    level = P2 if not delivered and kind_of(kind).level == P3 else None
    return await emit(kind, head, rest[:300], dedupe=head[:80], level=level,
                      home=delivered)


async def _emit(kind, title, body, *, dedupe, level, home, now_utc) -> str:
    from app import db as database
    from app.models import AttentionEvent
    now = now_utc or datetime.now(timezone.utc)
    key = f"{kind}:{dedupe}" if dedupe else ""
    async with _lock, database.session() as db:
        prefs = await load_prefs(db)
        base, eff, snoozed = effective_level(kind, prefs, now, level)
        cooldown = kind_of(kind).cooldown_min
        if key and cooldown:
            dup = (await db.execute(
                select(AttentionEvent.id).where(
                    AttentionEvent.dedupe_key == key,
                    AttentionEvent.at >= now - timedelta(minutes=cooldown),
                    AttentionEvent.status != "dup").limit(1))).scalar()
            if dup:
                db.add(AttentionEvent(at=now, kind=kind, level=eff, base_level=base,
                                      status="dup", dedupe_key=key, title=title[:200]))
                await db.commit()
                return "dup"
        p1_today = (await db.execute(
            select(func.count()).select_from(AttentionEvent).where(
                AttentionEvent.at >= _day_start_utc(now),
                AttentionEvent.level == P1,
                AttentionEvent.status.in_(("sent", "flushed", "pending"))))).scalar() or 0
        quiet = in_window(_local(now), quiet_window(prefs))
        status, final = route(eff, quiet=quiet, p1_today=p1_today,
                              cap=settings.attention_p1_cap, home=home)
        if snoozed and status == "log":
            status = "snoozed"
        send = status in ("page", "owner")
        ev = AttentionEvent(at=now, kind=kind, level=final, base_level=base,
                            status="pending" if send else status,
                            dedupe_key=key, title=title[:200])
        db.add(ev)
        await db.commit()       # stored before the send: a crash cannot lose it
        if send:
            await _deliver_event(db, ev, now, body)
            await db.commit()
        if status in ("page", "held") or final == P0:
            logger.info("attention: %s P%d → %s", kind, final, ev.status)
        return ev.status


async def tick(now_utc: datetime | None = None) -> None:
    """Scheduler hook (every 30 s): deliver what could not be sent, repeat
    unacknowledged P0, and flush what quiet hours held as one message once
    they end. After a failed send that chat waits for its pause; the others
    go on."""
    from app import db as database
    if _deliver is None:
        return
    now = now_utc or datetime.now(timezone.utc)
    async with _lock, database.session() as db:
        quiet = in_window(_local(now), quiet_window(await load_prefs(db)))
        for step in (_retry_pending, _repeat_p0, _flush_held):
            await step(db, now, quiet)
            await db.commit()


async def _retry_pending(db, now: datetime, quiet: bool) -> None:
    from app.models import AttentionEvent
    rows = (await db.execute(
        select(AttentionEvent).where(AttentionEvent.status == "pending")
        .order_by(AttentionEvent.repeats, AttentionEvent.level,
                  AttentionEvent.at))).scalars().all()
    for ev in rows:
        if ev.at < now - timedelta(hours=PENDING_MAX_H):
            ev.status = "failed"
            _bodies.pop(ev.id, None)
            logger.error("attention: %s P%d given up after %d attempts",
                         ev.kind, ev.level, ev.repeats)
            continue
        if ev.acked_at is not None:       # a button was pressed: it did arrive,
            ev.status = "sent"            # only Telegram's answer was lost
            _bodies.pop(ev.id, None)
            continue
        if ev.level == P1 and quiet:      # the night came first → the summary
            ev.status, ev.repeats = "held", 0
            _bodies.pop(ev.id, None)
            continue
        tries = ev.repeats
        chats = await _chats(db, ev.level, tries)
        if _paused(chats[0], now):
            continue
        if await _deliver_event(db, ev, now, _bodies.get(ev.id, ""), chats):
            logger.info("attention: %s P%d delivered after %d failed attempts",
                        ev.kind, ev.level, tries)
        await db.commit()


async def _repeat_p0(db, now: datetime, quiet: bool) -> None:
    from app.models import AttentionEvent
    due = (await db.execute(
        select(AttentionEvent).where(
            AttentionEvent.level == P0, AttentionEvent.status == "sent",
            AttentionEvent.acked_at.is_(None),
            AttentionEvent.repeats < settings.attention_repeat_max,
            AttentionEvent.last_sent_at <= now - timedelta(
                minutes=settings.attention_repeat_min),
            AttentionEvent.last_sent_at >= now - timedelta(hours=2)))).scalars().all()
    for ev in due:
        chat = ev.chat_id or await pager_chat(db)
        if _paused(chat, now):
            continue
        done = await _send([chat], page_text(P0, ev.title, "", repeat=ev.repeats + 1),
                           True, ev.id, now)
        if done is None:
            continue                      # not counted: the repeat is still owed
        ev.repeats += 1
        ev.last_sent_at = now
        ev.message_id = done[1] or ev.message_id
        await db.commit()


async def _flush_held(db, now: datetime, quiet: bool) -> None:
    from app.models import AttentionEvent
    if quiet:
        return
    held = (await db.execute(
        select(AttentionEvent).where(AttentionEvent.status == "held")
        .order_by(AttentionEvent.at))).scalars().all()
    if not held:
        return
    rows = [(_local(e.at).strftime("%H:%M"), e.title) for e in held]
    chats = await _chats(db, P1, max(e.repeats for e in held))
    if _paused(chats[0], now):
        return
    done = await _send(chats, flush_text(rows), True, None, now)
    for e in held:
        if done is None:
            e.repeats += 1                # still held → the next tick tries again
        else:
            e.status, e.last_sent_at, e.repeats = "flushed", now, 0


# ---------- owner actions (buttons, /alerts) ----------

async def ack(event_id: int) -> str | None:
    from app import db as database
    from app.models import AttentionEvent
    async with database.session() as db:
        ev = await db.get(AttentionEvent, event_id)
        if ev is None:
            return None
        if ev.acked_at is None:
            ev.acked_at = datetime.now(timezone.utc)
            await db.commit()
        return ev.kind


async def quieter(event_id: int) -> tuple[str, int] | None:
    """🔕 — this kind one level lower from now on (P3 is the floor)."""
    from app import db as database
    from app.models import AttentionEvent
    async with database.session() as db:
        ev = await db.get(AttentionEvent, event_id)
        if ev is None:
            return None
        ev.acked_at = ev.acked_at or datetime.now(timezone.utc)
        prefs = await load_prefs(db)
        _, cur, _ = effective_level(ev.kind, {"overrides": prefs.get("overrides")},
                                    datetime.now(timezone.utc))
        new = min(P3, cur + 1)
        prefs.setdefault("overrides", {})[ev.kind] = new
        await save_prefs(db, prefs)
        return ev.kind, new


async def snooze(event_id: int, hours: int = SNOOZE_HOURS) -> tuple[str, datetime] | None:
    from app import db as database
    from app.models import AttentionEvent
    async with database.session() as db:
        ev = await db.get(AttentionEvent, event_id)
        if ev is None:
            return None
        ev.acked_at = ev.acked_at or datetime.now(timezone.utc)
        until = datetime.now(timezone.utc) + timedelta(hours=hours)
        prefs = await load_prefs(db)
        prefs.setdefault("snooze", {})[ev.kind] = until.isoformat()
        await save_prefs(db, prefs)
        return ev.kind, until


async def set_level(kind: str, level: int | None) -> None:
    from app import db as database
    async with database.session() as db:
        prefs = await load_prefs(db)
        ov = prefs.setdefault("overrides", {})
        if level is None:
            ov.pop(kind, None)
        else:
            ov[kind] = level
        await save_prefs(db, prefs)


async def reset() -> None:
    from app import db as database
    async with database.session() as db:
        prefs = await load_prefs(db)
        prefs.pop("overrides", None)
        prefs.pop("snooze", None)
        await save_prefs(db, prefs)


async def set_quiet(raw: str) -> bool:
    from app import db as database
    if raw.strip().lower() in ("off", "ні", "0"):
        value = ""
    elif parse_window(raw) is None:
        return False
    else:
        value = raw.strip()
    async with database.session() as db:
        prefs = await load_prefs(db)
        prefs["quiet"] = value or "00:00-00:00"   # never matches = no quiet hours
        await save_prefs(db, prefs)
    return True


async def count_day(db, day_start_utc: datetime, day_end_utc: datetime) -> int:
    """Pages (P0 + P1 actually sent) in a window — for the analytics."""
    from app.models import AttentionEvent
    return (await db.execute(
        select(func.count()).select_from(AttentionEvent).where(
            AttentionEvent.at >= day_start_utc, AttentionEvent.at < day_end_utc,
            AttentionEvent.level <= P1,
            AttentionEvent.status.in_(("sent", "flushed"))))).scalar() or 0


async def status_text(now_utc: datetime | None = None) -> str:
    from app import db as database
    from app.core.briefs import h
    from app.models import AttentionEvent
    now = now_utc or datetime.now(timezone.utc)
    async with database.session() as db:
        prefs = await load_prefs(db)
        chat = await pager_chat(db)
        rows = (await db.execute(
            select(AttentionEvent.level, AttentionEvent.status, func.count())
            .where(AttentionEvent.at >= _day_start_utc(now))
            .group_by(AttentionEvent.level, AttentionEvent.status))).all()
        last = (await db.execute(
            select(AttentionEvent).where(
                AttentionEvent.level <= P1,
                AttentionEvent.status.in_(("sent", "flushed", "held", "pending")))
            .order_by(AttentionEvent.at.desc()).limit(5))).scalars().all()
    by = {P0: 0, P1: 0, P2: 0, P3: 0}
    p1_sent = held = pending = 0
    for lvl, st, n in rows:
        if st == "dup":
            continue
        by[lvl] = by.get(lvl, 0) + n
        if lvl == P1 and st in ("sent", "flushed"):
            p1_sent += n
        if st == "held":
            held += n
        if st == "pending":
            pending += n
    win = quiet_window(prefs)
    quiet = (f"{win[0] // 60:02d}:{win[0] % 60:02d}–{win[1] // 60:02d}:{win[1] % 60:02d}"
             if win else "вимкнена")
    where = ("особистий чат (створи групу-пейджер і напиши в ній /pager_here)"
             if chat == int(settings.owner_telegram_id) else f"група-пейджер <code>{chat}</code>")
    lines = [f"🔔 <b>Сповіщення сьогодні:</b> 🚨{by[P0]} ⚠️{by[P1]} ℹ️{by[P2]} 📋{by[P3]}"
             + (f" · ⏳ чекають ранку: {held}" if held else "")
             + (f" · 📡 чекають зв'язку: {pending}" if pending else ""),
             f"⌚ Годинник: {where}",
             f"🌙 Тиха година: {quiet} · ліміт ⚠️ {p1_sent}/{settings.attention_p1_cap} за день",
             "", "<b>Рівні</b> (0 🚨 будить · 1 ⚠️ на годинник · 2 ℹ️ тихо · 3 📋 лише журнал):"]
    ov = prefs.get("overrides") or {}
    sn = prefs.get("snooze") or {}
    for name, k in KINDS.items():
        if name == "test":
            continue
        _, eff, snoozed = effective_level(name, prefs, now)
        mark = " ✏️" if name in ov else ""
        if snoozed:
            until = _local(datetime.fromisoformat(sn[name])).strftime("%d.%m %H:%M")
            mark += f" ⏸ до {until}"
        lines.append(f"{LEVEL_ICON[eff]} <code>{name}</code> — {h(k.label)}{mark}")
    if last:
        lines += ["", "<b>Останні на годиннику:</b>"]
        lines += [f"• {_local(e.at).strftime('%d.%m %H:%M')} {h(e.title[:70])}"
                  + {"held": " ⏳", "pending": " 📡"}.get(e.status, "") for e in last]
    lines += ["", "Змінити: <code>/alerts set power.grid 1</code> · <code>/alerts reset</code> · "
              "<code>/alerts quiet 23:00-07:30</code> · <code>/alerts test</code>"]
    return "\n".join(lines)
