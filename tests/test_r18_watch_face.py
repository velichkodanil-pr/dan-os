"""R18 — GET /watch/face for the owner's fenix 7 watch face.

Pins:
  1. pairing: an unknown well-formed key → 200 with only a stable 6-digit code;
     a malformed key → 401 without one; the confirmed code makes that key the
     only one (200), pairing another watch cuts the old one off, revoke → 401;
  2. only the SHA-256 of the key is stored, pending codes expire and are capped;
  3. the payload is numbers only: verdict tier, plan kind, Body Battery,
     sales count / week-ago count / approx EUR — no order, agency, hotel or
     country data, no reasons;
  4. «ЗАЯВКИ» = the Travelon dashboard's «Заявки» (R18.2): booked orders
     with a hotel country — cancelled, «Not confirmed», ticket-only /
     insurance-only and test orders are out, rebooking copies are in; a week
     ago is counted as it looked then (cancelled later still counts);
  5. the snapshot is cached: a second request makes no report call;
  6. v2: the health tier is the verdict made worse by the doctor's signals;
     the day's plan is the typical same weekday (hour curve of the last
     weeks) × growth, or the fixed number; "expected by now" follows the curve;
     the curve refresh runs in the background, at most once per retry window.
"""
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.core import bookings, garmin, travelon, watch_face
from app.main import app
from app.models import AppState


KYIV = ZoneInfo("Europe/Kyiv")


def _order(no, *, test=False, rebook="", cur="EUR", gross=1000.0, hour=None,
           status="Confirmed", country="Turkey", cancelled_on=None, day=13):
    return bookings.FeedOrder(
        order_no=no, status=status,
        created_at=(datetime(2026, 12, day, hour, 30, tzinfo=KYIV)
                    if hour is not None else None),
        agency_id="7", agency="Agency X", country=country, city="Side",
        hotel="Hotel Y", check_in=date(2027, 5, 1), tourists=2, gross=gross,
        currency=cur, is_test=test, rebooked_from=rebook, rebooked_to="",
        cancelled_on=cancelled_on, cancel_reason="")


def test_counts_like_the_dashboard():
    cur = [_order("1"), _order("2", cur="USD"), _order("3", test=True),
           _order("4", rebook="1"),                                   # the live half: counts
           _order("5", status="Canceled", cancelled_on=date(2026, 12, 21)),
           _order("6", status="Not confirmed"),
           _order("7", country=""),                                  # insurance only
           _order("8", country="✈️ Kyiv - Antalya"),                 # ticket only
           _order("9", status="In work")]
    assert watch_face.sales_counts(cur, None) == {"n": 4, "prev": None, "eur": 3860}
    assert watch_face.breakdown(cur) == (
        "all=9 orders=4 cancelled=1 not_confirmed=1 no_country=2 test=1")
    week_ago = date(2026, 12, 14)
    prev = [_order("p1"), _order("p2", test=True),
            _order("p3", status="Canceled", cancelled_on=date(2026, 12, 18)),  # later: counts
            _order("p4", status="Canceled", cancelled_on=week_ago)]          # that day: not
    assert watch_face.sales_counts([], prev, week_ago)["prev"] == 2
    assert watch_face.sales_counts([], prev)["prev"] == 1


async def _get(key: str | None) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    headers = {"Authorization": f"Bearer {key}"} if key is not None else {}
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        return await c.get("/watch/face", headers=headers)


@pytest.fixture
def fake_sources(monkeypatch):
    calls = {"report": 0}

    async def fake_fetch(start, end):
        calls["report"] += 1
        if start < datetime.now(timezone.utc) - timedelta(days=3):   # week ago
            return [_order("p1")]
        return [_order("1"), _order("2"), _order("t", test=True)]

    def no_spawn(coro):
        calls["spawned"] = calls.get("spawned", 0) + 1
        coro.close()

    monkeypatch.setattr(travelon, "configured", lambda: True)
    monkeypatch.setattr(bookings, "fetch_created", fake_fetch)
    monkeypatch.setattr(garmin, "today_local", lambda: date(2026, 12, 20))
    monkeypatch.setattr(watch_face, "_spawn", no_spawn)
    watch_face.reset_cache()
    yield calls
    watch_face.reset_cache()


KEY_A = "a1" * 12
KEY_B = "b2" * 12


@pytest.mark.asyncio
async def test_pairing_codes(db):
    assert await watch_face.pairing_code(db, "short") is None
    assert await watch_face.pairing_code(db, "Z" * 24) is None
    c1 = await watch_face.pairing_code(db, KEY_A, now=1000)
    assert len(c1) == 6 and c1.isdigit()
    assert await watch_face.pairing_code(db, KEY_A, now=1100) == c1     # stable
    assert not await watch_face.confirm_pairing(db, c1, now=1100 + 31 * 60)  # expired
    for i in range(8):
        await watch_face.pairing_code(db, f"{i:02d}" * 12, now=2000 + i)
    st = (await watch_face._state(db))["pending"]
    assert len(st) == watch_face.PENDING_MAX
    assert KEY_A not in str(st) and "07" * 12 not in str(st)             # hashes only


@pytest.mark.asyncio
async def test_pair_and_payload(db, fake_sources):
    r = await _get(KEY_A)
    assert r.status_code == 200 and set(r.json()) == {"v", "pair"}
    code = r.json()["pair"]
    assert (await _get(None)).status_code == 401
    assert not await watch_face.confirm_pairing(db, "000000" if code != "000000" else "111111")
    assert await watch_face.confirm_pairing(db, code)
    await db.commit()
    stored = (await db.get(AppState, watch_face.KEY_STATE)).value
    assert KEY_A not in stored and watch_face._sha(KEY_A) in stored

    await garmin.upsert(db, 111, date(2026, 12, 20),
                        {"sleep_sec": 27000, "readiness": 80, "rhr": 52,
                         "readiness_level": "HIGH", "bb_wake": 77})
    await db.commit()
    r = await _get(KEY_A)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    data = r.json()
    assert set(data) == {"v", "at", "koff", "tier", "plan", "bb", "hl", "fl",
                         "n", "prev", "eur", "sp", "se", "al", "ak", "ac"}
    assert data["v"] == 3 and data["al"] is None and data["ac"] == 0
    assert data["tier"] == 0 and data["bb"] == 77
    assert data["hl"] == 0 and data["fl"] == 0
    assert data["n"] == 2 and data["prev"] == 1 and data["eur"] == 2000
    assert data["sp"] is None and data["se"] is None             # curve not ready
    assert fake_sources["spawned"] == 1                          # asked for once
    for leak in ("Agency", "Hotel", "Turkey", "p1"):
        assert leak not in r.text

    calls = fake_sources["report"]
    assert (await _get(KEY_A)).status_code == 200
    assert fake_sources["report"] == calls                       # cached
    assert fake_sources["spawned"] == 1                          # no refresh storm

    code_b = (await _get(KEY_B)).json()["pair"]                  # a new watch
    assert await watch_face.confirm_pairing(db, code_b)
    await db.commit()
    assert "pair" in (await _get(KEY_A)).json()                  # cut off
    assert "tier" in (await _get(KEY_B)).json()
    assert await watch_face.revoke_key(db) is True
    await db.commit()
    assert "pair" in (await _get(KEY_B)).json()
    assert (await _get("bad")).status_code == 401


@pytest.mark.asyncio
async def test_no_night_yet_and_no_travelon(db, monkeypatch):
    monkeypatch.setattr(travelon, "configured", lambda: False)
    monkeypatch.setattr(garmin, "today_local", lambda: date(2026, 12, 20))
    watch_face.reset_cache()
    data = await watch_face.snapshot(db, 111,
                                     datetime(2026, 12, 20, 13, 5, tzinfo=timezone.utc))
    assert data == {"v": 3, "at": "15:05", "koff": 7200, "tier": None, "plan": None,
                    "bb": None, "hl": None, "fl": 0, "n": None, "prev": None,
                    "eur": None, "sp": None, "se": None, "al": None, "ak": None, "ac": 0}
    watch_face.reset_cache()


def test_hour_curve_and_plan_numbers():
    day1 = [_order("1", hour=9), _order("2", hour=9), _order("3", hour=14),
            _order("t", hour=10, test=True), _order("n", hour=11, country=""),
            _order("c", hour=12, status="Canceled", cancelled_on=date(2026, 12, 13)),
            _order("l", hour=13, status="Canceled", cancelled_on=date(2026, 12, 16))]
    day2 = [_order("4", hour=9), _order("5", hour=20)]
    curve = watch_face.hour_curve([day1, day2])
    assert len(curve) == 24 and curve[8] == 0 and curve[9] == 1.5
    assert curve[14] == 2.5 and curve[23] == 3.0    # «l» was alive that day
    assert watch_face.hour_curve([]) == []

    at = lambda h, m=0: datetime(2026, 12, 20, h, m, tzinfo=KYIV)   # noqa: E731
    flat = [0.0] * 8 + [10.0 * (i + 1) for i in range(10)] + [100.0] * 6   # 08–18
    assert watch_face.plan_numbers(flat, None, 1.0, at(7)) == (100, 0)
    assert watch_face.plan_numbers(flat, None, 1.0, at(13)) == (100, 50)
    assert watch_face.plan_numbers(flat, None, 1.0, at(13, 30)) == (100, 55)
    assert watch_face.plan_numbers(flat, None, 1.2, at(23, 59)) == (120, 120)
    assert watch_face.plan_numbers(flat, 40, 1.0, at(13)) == (40, 20)    # fixed, same pace
    assert watch_face.plan_numbers(None, 40, 1.0, at(13)) == (40, None)
    assert watch_face.plan_numbers(None, None, 1.0, at(13)) == (None, None)
    assert watch_face.plan_numbers([0.0] * 24, None, 1.0, at(13)) == (None, None)


@pytest.mark.asyncio
async def test_plan_refresh_and_settings(db, monkeypatch):
    asked = []

    async def fake_fetch(start, end):
        asked.append((start, end))
        if len(asked) == 2:
            raise RuntimeError("report down")            # one day may fail
        return [_order("a", hour=10), _order("b", hour=12), _order("c", hour=16)]

    spawned = []
    monkeypatch.setattr(travelon, "configured", lambda: True)
    monkeypatch.setattr(bookings, "fetch_created", fake_fetch)
    monkeypatch.setattr(watch_face, "_spawn", spawned.append)
    watch_face.reset_cache()
    now = datetime(2026, 12, 21, 11, 0, tzinfo=timezone.utc)      # Mon 13:00 Kyiv

    assert await watch_face.plan_part(db, now) == {"sp": None, "se": None}
    assert len(spawned) == 1
    assert await watch_face.plan_part(db, now) == {"sp": None, "se": None}
    assert len(spawned) == 1                                      # one at a time
    await spawned[0]                                              # the refresh itself
    assert len(asked) == 4
    assert [s.astimezone(KYIV).date() for s, _ in asked] == [
        date(2026, 12, 14), date(2026, 12, 7), date(2026, 11, 30), date(2026, 11, 23)]
    assert all(e - s == timedelta(days=1) for s, e in asked)
    assert await watch_face.plan_part(db, now) == {"sp": 3, "se": 2}
    assert len(spawned) == 1                                      # fresh: no refetch

    assert await watch_face.set_plan(db, "+100%") is None
    assert await watch_face.plan_part(db, now) == {"sp": 6, "se": 4}
    assert await watch_face.set_plan(db, "30") is None
    assert await watch_face.plan_part(db, now) == {"sp": 30, "se": 20}
    text = await watch_face.plan_text(db, now)
    assert "30" in text and "вручну" in text and "13:00" in text
    assert await watch_face.set_plan(db, "auto") is None
    assert await watch_face.plan_part(db, now) == {"sp": 3, "se": 2}
    assert "типовий понеділок за 3 тижні: 3" in await watch_face.plan_text(db, now)
    for bad in ("", "0", "abc", "+900%", "99999"):
        assert await watch_face.set_plan(db, bad)
    stored = (await db.get(AppState, watch_face.PLAN_STATE)).value
    assert "Agency" not in stored and "Hotel" not in stored

    # tomorrow the curve is stale: plan unknown again until the refresh lands
    watch_face.reset_cache()
    tomorrow = now + timedelta(days=1)
    assert await watch_face.plan_part(db, tomorrow) == {"sp": None, "se": None}
    assert len(spawned) == 2
    spawned[1].close()
    watch_face.reset_cache()


@pytest.mark.asyncio
async def test_health_tier_takes_doctor_signals(db, monkeypatch):
    from app.core import doctor
    monkeypatch.setattr(garmin, "today_local", lambda: date(2026, 12, 20))
    await garmin.upsert(db, 111, date(2026, 12, 20),
                        {"sleep_sec": 27000, "readiness": 80, "rhr": 52,
                         "readiness_level": "HIGH", "bb_wake": 77})
    await db.commit()
    assert (await watch_face.verdict_part(db, 111))["hl"] == 0
    monkeypatch.setattr(doctor, "flags", lambda rows, today: [
        doctor.Flag("sleep_debt", 2, "t", "b")])
    part = await watch_face.verdict_part(db, 111)
    assert (part["tier"], part["hl"], part["fl"]) == (0, 1, 1)
    monkeypatch.setattr(doctor, "flags", lambda rows, today: [
        doctor.Flag("sleep_debt", 2, "t", "b"), doctor.Flag("rhr_jump", 1, "t", "b")])
    part = await watch_face.verdict_part(db, 111)
    assert (part["tier"], part["hl"], part["fl"]) == (0, 2, 2)
