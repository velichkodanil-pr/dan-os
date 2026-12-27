"""R16 — attention bus: what reaches the owner's wrist.

Pins: P0 pages any hour and repeats until ✅ (bounded); P1 pages by day, is
held in quiet hours and arrives as ONE summary after; the daily P1 budget
demotes the rest; dedupe within the kind's cooldown; P2 never pages (home
messages stay as they are, others go silently to the private chat); 🔕 and
⏸ are persisted and a snooze never hides a P0; /pager_here wins; titles are
escaped; a broken sink never raises into the producer.
"""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.config import settings
from app.core import attention as at
from app.models import AppState, AttentionEvent

KYIV = ZoneInfo("Europe/Kyiv")


def kyiv(h, m=0, day=21):
    return datetime(2026, 12, day, h, m, tzinfo=KYIV).astimezone(timezone.utc)


class Sink:
    def __init__(self):
        self.sent = []

    async def __call__(self, chat, html, loud, event_id):
        self.sent.append((chat, html, loud, event_id))
        return len(self.sent)


@pytest.fixture
def sink(monkeypatch):
    s = Sink()
    at.set_sink(s)
    monkeypatch.setattr(settings, "attention_quiet", "23:00-07:30")
    monkeypatch.setattr(settings, "attention_p1_cap", 15)
    monkeypatch.setattr(settings, "attention_chat_id", "")
    yield s
    at.set_sink(None)


# ---------- pure ----------

def test_window_parsing_and_wrap():
    w = at.parse_window("23:00-07:30")
    assert w == (1380, 450)
    assert at.in_window(datetime(2026, 1, 1, 23, 30), w)
    assert at.in_window(datetime(2026, 1, 1, 3, 0), w)
    assert not at.in_window(datetime(2026, 1, 1, 7, 30), w)
    assert not at.in_window(datetime(2026, 1, 1, 12, 0), w)
    assert at.parse_window("broken") is None and at.parse_window("10:00-10:00") is None
    assert at.in_window(datetime(2026, 1, 1, 13, 0), at.parse_window("12:00-14:00"))


def test_route_table():
    assert at.route(at.P0, quiet=True, p1_today=99, cap=15, home=True) == ("page", 0)
    assert at.route(at.P1, quiet=False, p1_today=0, cap=15, home=True) == ("page", 1)
    assert at.route(at.P1, quiet=True, p1_today=0, cap=15, home=True) == ("held", 1)
    assert at.route(at.P1, quiet=False, p1_today=15, cap=15, home=True) == ("home", 2)
    assert at.route(at.P1, quiet=False, p1_today=15, cap=15, home=False) == ("owner", 2)
    assert at.route(at.P2, quiet=False, p1_today=0, cap=15, home=False) == ("owner", 2)
    assert at.route(at.P3, quiet=False, p1_today=0, cap=15, home=False) == ("log", 3)


def test_levels_overrides_and_snooze_never_hides_p0():
    now = datetime(2026, 12, 21, tzinfo=timezone.utc)
    later = (now + timedelta(hours=3)).isoformat()
    assert at.effective_level("power.grid", {}, now) == (2, 2, False)
    assert at.effective_level("power.grid", {"overrides": {"power.grid": 1}}, now)[1] == 1
    assert at.effective_level("travelon.bookings", {"snooze": {"travelon.bookings": later}},
                              now) == (1, 3, True)
    assert at.effective_level("ajax.alarm", {"snooze": {"ajax.alarm": later}}, now)[1] == 0
    assert at.effective_level("brand.new.kind", {}, now)[1] == at.P2


def test_page_text_is_watch_first_and_escaped():
    t = at.page_text(at.P0, "Ajax: тривога <script>", "двері")
    assert t.startswith("<b>🚨 Ajax: тривога &lt;script&gt;</b>")
    assert at.page_text(at.P1, "short").startswith("short")
    assert at.page_text(at.P0, "x", repeat=2).startswith("🔁 🚨 x")
    head, rest = at.first_line("🛑 <b>bot</b>: впав\nдеталі &amp; ще")
    assert head == "🛑 bot: впав" and rest == "деталі & ще"


# ---------- the bus ----------

async def test_p1_pages_by_day_with_buttons(sink):
    st = await at.emit("travelon.bookings", "💰 Заявка 7 200 €", "Туреччина", now_utc=kyiv(12))
    assert st == "sent"
    chat, html, loud, ev = sink.sent[0]
    assert chat == 111 and loud and ev
    assert "Заявка" in html


async def test_p2_home_is_silent_and_p2_other_goes_private_quietly(sink, db):
    assert await at.emit("power.grid", "Світло зникло", home=True, now_utc=kyiv(12)) == "home"
    assert sink.sent == []
    assert await at.emit("railway.up", "✅ bot знову працює", now_utc=kyiv(12)) == "owner"
    assert sink.sent[0][2] is False and sink.sent[0][3] is None


async def test_quiet_hours_hold_then_one_summary(sink, db):
    await at.emit("railway.down", "🛑 avia-bot: впав", dedupe="d1", now_utc=kyiv(2))
    await at.emit("railway.down", "🛑 hrm: впав", dedupe="d2", now_utc=kyiv(3))
    assert sink.sent == []
    await at.tick(now_utc=kyiv(5))          # still quiet
    assert sink.sent == []
    await at.tick(now_utc=kyiv(7, 31))
    assert len(sink.sent) == 1
    assert "2 важливих" in sink.sent[0][1] and "avia-bot" in sink.sent[0][1]
    await at.tick(now_utc=kyiv(7, 32))      # flushed once
    assert len(sink.sent) == 1
    rows = (await db.execute(select(AttentionEvent.status))).scalars().all()
    assert set(rows) == {"flushed"}


async def test_p0_rings_at_night_and_repeats_until_ack(sink, monkeypatch):
    monkeypatch.setattr(settings, "attention_repeat_min", 5)
    monkeypatch.setattr(settings, "attention_repeat_max", 2)
    t0 = kyiv(3)
    assert await at.emit("ajax.alarm", "🚨 Ajax: тривога — коридор", now_utc=t0) == "sent"
    await at.tick(now_utc=t0 + timedelta(minutes=4))
    assert len(sink.sent) == 1
    await at.tick(now_utc=t0 + timedelta(minutes=6))
    assert len(sink.sent) == 2 and sink.sent[1][1].startswith("🔁")
    await at.tick(now_utc=t0 + timedelta(minutes=12))
    await at.tick(now_utc=t0 + timedelta(minutes=30))
    assert len(sink.sent) == 3              # bounded by repeat_max


async def test_ack_stops_the_repeat(sink):
    t0 = kyiv(3)
    await at.emit("ajax.alarm", "🚨 Ajax: тривога", now_utc=t0)
    assert await at.ack(sink.sent[0][3]) == "ajax.alarm"
    await at.tick(now_utc=t0 + timedelta(minutes=10))
    assert len(sink.sent) == 1


async def test_dedupe_inside_cooldown(sink):
    t0 = kyiv(12)
    assert await at.emit("power.alert", "🪫 Дом 15%", dedupe="soc", now_utc=t0) == "sent"
    assert await at.emit("power.alert", "🪫 Дом 15%", dedupe="soc",
                         now_utc=t0 + timedelta(minutes=10)) == "dup"
    assert await at.emit("power.alert", "🪫 Дом 15%", dedupe="soc",
                         now_utc=t0 + timedelta(minutes=31)) == "sent"
    assert len(sink.sent) == 2


async def test_daily_cap_demotes(sink, monkeypatch):
    monkeypatch.setattr(settings, "attention_p1_cap", 2)
    for i in range(3):
        await at.emit("travelon.bookings", f"заявка {i}", home=True, now_utc=kyiv(12, i))
    assert len(sink.sent) == 2
    assert await at.emit("ajax.alarm", "🚨 тривога", now_utc=kyiv(12, 5)) == "sent"  # P0 ignores the cap


async def test_quieter_and_snooze_buttons_persist(sink):
    await at.emit("travelon.bookings", "заявка", home=True, now_utc=kyiv(12))
    ev = sink.sent[0][3]
    assert await at.quieter(ev) == ("travelon.bookings", 2)
    assert await at.emit("travelon.bookings", "ще заявка", home=True, now_utc=kyiv(13)) == "home"
    await at.emit("railway.down", "🛑 x", dedupe="z", now_utc=kyiv(13))
    kind, until = await at.snooze(sink.sent[-1][3])
    assert kind == "railway.down" and until > datetime.now(timezone.utc)
    st = await at.emit("railway.down", "🛑 y", dedupe="y")
    assert st == "snoozed"
    await at.reset()
    assert await at.emit("railway.down", "🛑 w", dedupe="w",
                         now_utc=kyiv(14)) == "sent"


async def test_pager_here_wins(sink, db):
    db.add(AppState(key=at.PAGER_KEY, value="-1001234"))
    await db.commit()
    await at.emit("test", "🧪", now_utc=kyiv(12))
    assert sink.sent[0][0] == -1001234


async def test_broken_sink_never_raises(sink):
    async def boom(*a):
        raise RuntimeError("telegram down")
    at.set_sink(boom)
    assert await at.emit("ajax.alarm", "🚨", now_utc=kyiv(12)) == "pending"   # R20: kept


async def test_status_text_renders(sink):
    await at.emit("travelon.bookings", "заявка <b>", home=True, now_utc=datetime.now(timezone.utc))
    text = await at.status_text()
    assert "Сповіщення сьогодні" in text and "&lt;b&gt;" in text and "/pager_here" in text


async def test_count_day_counts_pages_only(sink, db):
    await at.emit("travelon.bookings", "a", home=True, now_utc=kyiv(12))
    await at.emit("power.grid", "b", home=True, now_utc=kyiv(12))
    n = await at.count_day(db, kyiv(0), kyiv(0, day=22))
    assert n == 1
