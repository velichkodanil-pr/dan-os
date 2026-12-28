"""R20 — an alert survives a Telegram outage, orders interrupt less, and the
last unread page is on the watch face.

Pins: an undelivered page is stored and retried with a growing pause until it
lands, says when it happened, and is delivered once; a failed P0 repeat or a
failed quiet-hours summary is still owed; a pager that keeps refusing falls
back to the private chat; a home message that could not be posted is carried
by the bus; an order is marked as announced only after the send; the face
shows one topic word and forgets it after ✅ or a few hours.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.config import settings
from app.core import attention as at
from app.core import bookings, watch_face
from app.models import AppState, AttentionEvent
from app.telegram import bot as botmod
from tests.test_bookings import NOW, _noop_seed, _order, _xml

KYIV = ZoneInfo("Europe/Kyiv")


def kyiv(h, m=0, day=21):
    return datetime(2026, 12, day, h, m, tzinfo=KYIV).astimezone(timezone.utc)


class Telegram:
    """A sink that can be down, wholly or for some chats."""

    def __init__(self):
        self.down, self.refuse, self.sent, self.tries = False, set(), [], 0

    async def __call__(self, chat, html, loud, event_id):
        self.tries += 1
        if self.down or chat in self.refuse:
            raise RuntimeError("telegram")
        self.sent.append((chat, html, loud, event_id))
        return len(self.sent)


@pytest.fixture
def tg(monkeypatch):
    t = Telegram()
    at.set_sink(t)
    monkeypatch.setattr(settings, "attention_quiet", "23:00-07:30")
    monkeypatch.setattr(settings, "attention_p1_cap", 15)
    monkeypatch.setattr(settings, "attention_chat_id", "")
    monkeypatch.setattr(settings, "attention_repeat_min", 5)
    monkeypatch.setattr(settings, "attention_repeat_max", 2)
    yield t
    at.set_sink(None)


async def _statuses(db):
    db.expire_all()
    return (await db.execute(select(AttentionEvent.status)
                             .order_by(AttentionEvent.id))).scalars().all()


# ---------- the bus ----------

async def test_page_is_kept_and_delivered_once_when_telegram_is_back(tg, db):
    tg.down = True
    t0 = kyiv(12)
    assert await at.emit("travelon.bookings", "Заявка 7 200 €", "Туреччина",
                         home=True, now_utc=t0) == "pending"
    await at.tick(now_utc=t0 + timedelta(seconds=10))       # inside the pause
    assert tg.tries == 1
    await at.tick(now_utc=t0 + timedelta(seconds=31))       # tried, still down
    assert tg.tries == 2 and await _statuses(db) == ["pending"]
    tg.down = False
    await at.tick(now_utc=t0 + timedelta(minutes=20))
    await at.tick(now_utc=t0 + timedelta(minutes=21))
    assert len(tg.sent) == 1 and await _statuses(db) == ["sent"]
    _, html, loud, ev = tg.sent[0]
    assert loud and ev and "Заявка 7 200 €" in html and "Туреччина" in html
    assert "подія о 12:00" in html


async def test_short_delay_is_not_called_late(tg):
    tg.down = True
    await at.emit("test", "🧪", now_utc=kyiv(12))
    tg.down = False
    await at.tick(now_utc=kyiv(12, 1))
    assert len(tg.sent) == 1 and "запізненням" not in tg.sent[0][1]


def test_retry_pause_grows_and_is_bounded():
    assert [at.retry_pause(n).total_seconds() for n in (0, 1, 2, 3, 4, 99)] == [
        30, 30, 60, 120, 300, 900]


async def test_pressed_button_means_it_arrived(tg, db):
    """Telegram took the message but its answer was lost: no more copies."""
    tg.down = True
    await at.emit("ajax.alarm", "🚨 Ajax: тривога", now_utc=kyiv(12))
    tg.down = False
    ev = (await db.execute(select(AttentionEvent.id))).scalar_one()
    assert await at.ack(ev) == "ajax.alarm"
    await at.tick(now_utc=kyiv(12, 1))
    await at.tick(now_utc=kyiv(12, 10))
    assert tg.sent == [] and await _statuses(db) == ["sent"]


async def test_silent_message_is_retried_silently_in_private(tg):
    tg.down = True
    assert await at.emit("railway.up", "✅ bot", now_utc=kyiv(12)) == "pending"
    tg.down = False
    await at.tick(now_utc=kyiv(12, 1))
    assert tg.sent == [(111, "✅ bot", False, None)]


async def test_undelivered_p1_joins_the_night_summary(tg, db):
    tg.down = True
    await at.emit("railway.down", "🛑 hrm: впав", dedupe="d", now_utc=kyiv(22, 58))
    tg.down = False
    await at.tick(now_utc=kyiv(23, 5))
    assert tg.sent == [] and await _statuses(db) == ["held"]
    await at.tick(now_utc=kyiv(7, 31, day=22))
    assert len(tg.sent) == 1 and "hrm" in tg.sent[0][1]


async def test_failed_summary_is_still_owed(tg, db):
    await at.emit("railway.down", "🛑 avia: впав", now_utc=kyiv(2))
    tg.down = True
    await at.tick(now_utc=kyiv(7, 31))
    assert await _statuses(db) == ["held"]
    tg.down = False
    await at.tick(now_utc=kyiv(7, 33))
    assert len(tg.sent) == 1 and await _statuses(db) == ["flushed"]


async def test_failed_p0_repeat_is_not_counted(tg):
    t0 = kyiv(3)
    await at.emit("ajax.alarm", "🚨 Ajax: тривога", now_utc=t0)
    tg.down = True
    await at.tick(now_utc=t0 + timedelta(minutes=6))
    tg.down = False
    await at.tick(now_utc=t0 + timedelta(minutes=8))
    await at.tick(now_utc=t0 + timedelta(minutes=14))
    await at.tick(now_utc=t0 + timedelta(minutes=30))
    assert len(tg.sent) == 3                                # the page + 2 repeats


async def test_p0_delivered_after_a_long_outage_still_repeats(tg):
    tg.down = True
    await at.emit("ajax.alarm", "🚨 Ajax: тривога", now_utc=kyiv(3))
    tg.down = False
    await at.tick(now_utc=kyiv(6, 30))
    await at.tick(now_utc=kyiv(6, 36))
    assert len(tg.sent) == 2 and tg.sent[1][1].startswith("🔁")


async def test_refusing_pager_falls_back_to_private(tg, db):
    db.add(AppState(key=at.PAGER_KEY, value="-1001"))
    await db.commit()
    tg.refuse = {-1001}
    t = kyiv(12)
    await at.emit("railway.down", "🛑 x", now_utc=t)
    for _ in range(at.PAGER_TRIES):
        assert tg.sent == []
        t += timedelta(minutes=16)
        await at.tick(now_utc=t)
    assert [s[0] for s in tg.sent] == [111]


async def test_one_refusing_chat_never_blocks_the_other(tg, db):
    db.add(AppState(key=at.PAGER_KEY, value="-1001"))
    await db.commit()
    tg.refuse = {111}                       # the private chat refuses, the pager works
    await at.emit("railway.down", "🛑 нічне", now_utc=kyiv(2))                 # held
    await at.emit("ajax.alarm", "🚨 Ajax: тривога", now_utc=kyiv(7, 28))
    assert await at.emit("railway.up", "✅ bot", now_utc=kyiv(7, 28)) == "pending"
    await at.tick(now_utc=kyiv(7, 34))      # P2 fails again, the rest goes out
    assert [s[0] for s in tg.sent] == [-1001] * 3
    assert tg.sent[1][1].startswith("🔁") and "нічне" in tg.sent[2][1]
    assert await _statuses(db) == ["flushed", "sent", "pending"]


async def test_page_goes_private_at_once_while_the_pager_is_known_broken(tg, db):
    db.add(AppState(key=at.PAGER_KEY, value="-1001"))
    await db.commit()
    tg.refuse = {-1001}
    t = kyiv(12)
    await at.emit("railway.down", "🛑 x", now_utc=t)
    for _ in range(at.PAGER_TRIES):
        t += timedelta(minutes=16)
        await at.tick(now_utc=t)
    assert await at.emit("ajax.alarm", "🚨 Ajax: тривога", now_utc=t) == "sent"
    assert tg.sent[-1][0] == 111
    tg.refuse = set()                       # the group is back → pages return to it
    await at.emit("railway.down", "🛑 y", now_utc=t)
    assert tg.sent[-1][0] == -1001


async def test_given_up_after_a_day(tg, db):
    tg.down = True
    await at.emit("railway.down", "🛑 x", now_utc=kyiv(12))
    tg.down = False
    await at.tick(now_utc=kyiv(13, day=22))
    assert tg.sent == [] and await _statuses(db) == ["failed"]


async def test_undelivered_pages_count_against_the_daily_cap(tg, monkeypatch):
    monkeypatch.setattr(settings, "attention_p1_cap", 1)
    tg.down = True
    await at.emit("travelon.bookings", "a", home=True, now_utc=kyiv(12))
    assert await at.emit("travelon.bookings", "b", home=True, now_utc=kyiv(12, 1)) == "home"


# ---------- producers ----------

class Bot:
    def __init__(self, down=False):
        self.down, self.sent = down, []

    async def send_message(self, chat, text, **kw):
        if self.down:
            raise RuntimeError("telegram")
        self.sent.append((chat, text))
        return SimpleNamespace(message_id=len(self.sent))


async def test_unposted_home_message_goes_to_the_bus(tg, monkeypatch, db):
    monkeypatch.setattr(botmod, "bot_instance", Bot(down=True))
    monkeypatch.setattr(settings, "attention_quiet", "00:00-00:00")
    assert await botmod._PowerSender(-5).send("⚡ Світло зникло\nДім", kind="power.grid") == 0
    await botmod.notify_power("🚨 Ajax: тривога", loud=True)
    # the grid message has no home copy, so the bus delivers it privately
    assert [(s[0], s[2]) for s in tg.sent] == [(111, False), (111, True)]
    await botmod.notify_power("🔒 Ajax: охорону увімкнено")      # P3 has only its home copy
    assert tg.sent[-1][0] == 111 and tg.sent[-1][2] is False
    # the status card is not an event: its caller must see the failure
    with pytest.raises(RuntimeError):
        await botmod._PowerSender(-5).send("card", silent=True)


async def test_order_is_announced_only_after_the_send(tg, monkeypatch, db):
    monkeypatch.setattr(settings, "travelon_token", "T")
    batch = _xml(_order("80001", hour="15:30:00", gross="7200"))

    async def fake_changed(start, end, *, status="all"):
        return bookings.parse_feed(batch)
    monkeypatch.setattr(bookings, "fetch_changed", fake_changed)
    monkeypatch.setattr(bookings, "seed_agencies", _noop_seed)
    got = []

    async def broken(text):
        raise RuntimeError("telegram")

    async def deliver(text):
        got.append(text)
    with pytest.raises(RuntimeError):
        await bookings.poll_alerts(db, NOW, deliver=broken)
    await db.rollback()
    await bookings.poll_alerts(db, NOW + timedelta(minutes=10), deliver=deliver)
    await bookings.poll_alerts(db, NOW + timedelta(minutes=20), deliver=deliver)
    assert len(got) == 1 and "№80001" in got[0]


def test_digest_lists_last_minute_orders():
    cur = bookings.parse_feed(_xml(
        _order("1", hour="15:30:00", check_in="25.11.2026"),
        _order("2", hour="15:31:00", check_in="24.11.2026"),
        _order("3", hour="15:32:00", check_in="25.12.2026")))
    text = bookings.build_digest(cur, None, [], title="x")
    line = next(x for x in text.splitlines() if x.startswith("⏱"))
    assert "2 — №2 (24.11), №1 (25.11)" in line and "№3" not in line


# ---------- the watch face ----------

def _ev(kind, level, minutes_ago, now, status="sent"):
    when = now - timedelta(minutes=minutes_ago)
    return SimpleNamespace(kind=kind, level=level, at=when, status=status,
                           last_sent_at=None if status == "held" else when)


def test_pick_alert():
    now = kyiv(12)
    none = {"al": None, "ak": None, "ac": 0}
    assert watch_face.pick_alert([], now) == none
    assert watch_face.pick_alert([_ev("travelon.bookings", 1, 200, now)], now) == none
    assert watch_face.pick_alert([
        _ev("travelon.bookings", 1, 10, now), _ev("money.suspicious", 0, 120, now),
        _ev("travelon.bookings", 1, 300, now)], now) == {"al": 0, "ak": "КАРТКА", "ac": 2}
    # held at night: only the face knows, whatever its age
    assert watch_face.pick_alert([_ev("health.alert", 1, 400, now, "held")],
                                 now)["ak"] == "ЛІКАР"
    assert watch_face.pick_alert([_ev("new.kind", 1, 1, now)], now)["ak"] == "УВАГА"


async def test_ack_clears_the_face_and_no_text_leaks(tg, db):
    now = kyiv(12)
    await at.emit("travelon.bookings", "№80001 · 7 200 €", "ФОП", home=True, now_utc=now)
    part = await watch_face.alert_part(db, now)
    assert part == {"al": 1, "ak": "ЗАЯВКА", "ac": 1}
    await at.ack(tg.sent[0][3])
    db.expire_all()
    assert (await watch_face.alert_part(db, now))["al"] is None


def test_every_paging_kind_has_a_topic():
    for kind, k in at.KINDS.items():
        if k.level <= at.P1:
            assert kind.split(".")[0] in watch_face.WATCH_TOPIC
