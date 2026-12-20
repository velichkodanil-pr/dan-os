"""R18 — GET /watch/face for the owner's fenix 7 watch face.

Pins:
  1. pairing: an unknown well-formed key → 200 with only a stable 6-digit code;
     a malformed key → 401 without one; the confirmed code makes that key the
     only one (200), pairing another watch cuts the old one off, revoke → 401;
  2. only the SHA-256 of the key is stored, pending codes expire and are capped;
  3. the payload is numbers only: verdict tier, plan kind, Body Battery,
     sales count / week-ago count / approx EUR — no order, agency, hotel or
     country data, no reasons;
  4. sales: tests and rebooking copies are not sales;
  5. the snapshot is cached: a second request makes no report call.
"""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from app.core import bookings, garmin, travelon, watch_face
from app.main import app
from app.models import AppState


def _order(no, *, test=False, rebook="", cur="EUR", gross=1000.0):
    return SimpleNamespace(order_no=no, is_test=test, is_rebooking=bool(rebook),
                           approx_eur=gross * (1.0 if cur == "EUR" else 0.86),
                           agency="Agency X", hotel="Hotel Y", country="Turkey")


def test_sales_counts_excludes_tests_and_rebookings():
    cur = [_order("1"), _order("2", cur="USD"), _order("3", test=True),
           _order("4", rebook="1")]
    prev = [_order("9"), _order("8", test=True)]
    assert watch_face.sales_counts(cur, prev) == {"n": 2, "prev": 1, "eur": 1860}
    assert watch_face.sales_counts([], None) == {"n": 0, "prev": None, "eur": 0}


def test_key_from_header():
    assert watch_face.key_from_header("Bearer abc ") == "abc"
    assert watch_face.key_from_header("bearer abc") == "abc"
    assert watch_face.key_from_header("abc") == ""
    assert watch_face.key_from_header("") == ""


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

    monkeypatch.setattr(travelon, "configured", lambda: True)
    monkeypatch.setattr(bookings, "fetch_created", fake_fetch)
    monkeypatch.setattr(garmin, "today_local", lambda: date(2026, 12, 20))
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
    assert set(data) == {"v", "at", "tier", "plan", "bb", "n", "prev", "eur"}
    assert data["v"] == 1 and data["tier"] == 0 and data["bb"] == 77
    assert data["n"] == 2 and data["prev"] == 1 and data["eur"] == 2000
    for leak in ("Agency", "Hotel", "Turkey", "p1"):
        assert leak not in r.text

    calls = fake_sources["report"]
    assert (await _get(KEY_A)).status_code == 200
    assert fake_sources["report"] == calls                       # cached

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
    assert data == {"v": 1, "at": "15:05", "tier": None, "plan": None, "bb": None,
                    "n": None, "prev": None, "eur": None}
    watch_face.reset_cache()
