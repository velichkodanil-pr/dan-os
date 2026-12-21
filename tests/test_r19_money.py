"""R19 — monobank in DAN.OS.

Pins:
  1. MCC → category; income; own-account transfers are «internal» (by text
     and by a matching debit/credit pair) and never count as spend or income;
  2. parse: kopecks in UAH for UAH, USD (via the operation in UAH or the rate);
     nothing but the last 4 card digits is kept from client-info;
  3. store is idempotent on monobank's id, a hold settles in place;
  4. alerts: big debit, big income, «перевір» (risky MCC, burst, new merchant
     above the threshold); stale and internal operations never page; the
     back-fill never pages;
  5. tick: one monobank call per minute, in order accounts → webhook → rates
     → statement; a 429 backs off;
  6. webhook: a wrong secret is 404, GET checks 200, POST stores once;
  7. MCP: off without a key (404), initialize / tools/list / tools/call
     answer, the result is the owner's own numbers;
  8. chat tool: personal domain only; brief block; secret paths never reach
     the access log.
"""
import asyncio
import json
import logging
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select

from app.config import settings
from app.core import attention, chat_tools, money
from app.main import app
from app.models import MonoTransaction

UID = 111
NOW = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)


def _item(i, amount, *, mcc=5411, desc="Сільпо", t=None, cur=980, op=None, op_cur=None,
          bal=100000, hold=False, counter="", comment=""):
    return {"id": f"tx{i}", "time": int((t or NOW).timestamp()), "description": desc,
            "mcc": mcc, "originalMcc": mcc, "hold": hold, "amount": amount,
            "operationAmount": op if op is not None else amount,
            "currencyCode": op_cur or cur, "commissionRate": 0, "cashbackAmount": 0,
            "balance": bal, "comment": comment, "counterName": counter,
            "counterIban": "UA213223130000026007233566001", "counterEdrpou": "1234567890"}


@pytest.fixture
def mono_on(monkeypatch):
    monkeypatch.setattr(settings, "mono_token", "T")
    monkeypatch.setattr(settings, "webhook_secret", "s3cret")
    monkeypatch.setattr(settings, "railway_public_domain", "x.example")
    sent = []

    async def fake_emit(kind, title, body="", **kw):
        sent.append((kind, title, body))
        return "sent"
    monkeypatch.setattr(attention, "emit", fake_emit)
    return sent


# 1–2 pure

def test_categories():
    assert money.category_of(5812, -100) == "restaurants"
    assert money.category_of(5411, -100) == "groceries"
    assert money.category_of(4121, -100) == "transport"
    assert money.category_of(3020, -100) == "travel"
    assert money.category_of(9999, -100) == "other"
    assert money.category_of(5411, 100) == "income"
    assert money.category_of(4829, -100, "З доларового рахунку") == "internal"
    assert money.category_of(4829, -100, "На банку") == "internal"
    assert money.find_category("ресторани") == "restaurants"
    assert money.find_category("кафе") == "restaurants"
    assert money.find_category("аптека") == "health"
    assert money.find_category("таксі") == "transport"
    assert money.find_category("щось невідоме") is None


def test_parse_item_currencies():
    rates = {"840": 41.5}
    r = money.parse_item("a1", 980, _item(1, -12345), rates)
    assert (r["amount_uah"], r["category"], r["day"]) == (-12345, "groceries", date(2026, 12, 21))
    assert "counterIban" not in r and "counter_iban" not in r
    usd_with_uah_op = money.parse_item("u", 840, _item(2, -1000, cur=840, op=-41500,
                                                       op_cur=980), rates)
    assert usd_with_uah_op["amount_uah"] == -41500
    usd = money.parse_item("u", 840, _item(3, -1000, cur=840, op=-1000, op_cur=840), rates)
    assert usd["amount_uah"] == -41500
    assert money.parse_item("u", 978, _item(4, -1000, cur=978), {}) ["amount_uah"] is None
    assert money.parse_item("u", 980, {"id": "x"}, {}) is None


def test_accounts_snapshot_and_rates():
    snap = money.account_snapshot({"accounts": [
        {"id": "a1", "type": "black", "currencyCode": 980, "balance": 500000,
         "creditLimit": 100000, "maskedPan": ["537541******1234"],
         "iban": "UA213223130000026007233566001"}],
        "jars": [{"id": "j1", "title": "Відпустка", "currencyCode": 980,
                  "balance": 250000, "goal": 1000000}]})
    assert snap[0]["last4"] == "1234" and "iban" not in snap[0]
    assert "537541" not in json.dumps(snap)
    assert money.account_name(snap[0]) == "чорна ₴ *1234"
    assert money.account_name(snap[1]) == "банка «Відпустка»"
    lines = money.balance_lines({"accounts": snap})
    assert lines[1] == "• Чорна ₴ *1234: 4\u202f000\u00a0₴"
    assert money.rates_from([{"currencyCodeA": 840, "currencyCodeB": 980, "rateBuy": 41.0,
                              "rateSell": 42.0}, {"currencyCodeA": 978, "currencyCodeB": 980,
                                                  "rateCross": 48.5},
                             {"currencyCodeA": 978, "currencyCodeB": 840, "rateCross": 1.1}]) \
        == {"840": 41.5, "978": 48.5}


def test_windows_and_fmt():
    w = money.windows(0, 90 * 86400)
    assert all(hi - lo <= money.STATEMENT_MAX_SEC for _, (lo, hi) in enumerate(w))
    assert w[0][1] == 90 * 86400 and w[-1][0] == 0
    assert money.fmt_uah(-1234567, sign=True) == "−12\u202f346\u00a0₴"
    assert money.fmt_uah(500, sign=True, cur=840) == "+5\u00a0$"


# 3 store

async def test_store_idempotent_hold_and_internal_pair(db, mono_on):
    a = money.parse_item("a1", 980, _item(1, -5000, hold=True), {})
    new = await money.store(db, UID, [a], "webhook")
    assert len(new) == 1
    again = money.parse_item("a1", 980, _item(1, -5000, hold=False, bal=95000), {})
    assert await money.store(db, UID, [again], "statement") == []
    row = (await db.execute(select(MonoTransaction))).scalars().one()
    assert row.hold is False and row.balance == 95000
    out = money.parse_item("a1", 980, _item(2, -20000, mcc=4829, desc="Переказ"), {})
    inn = money.parse_item("a2", 980, _item(3, 20000, mcc=4829, desc="Переказ",
                                            t=NOW + timedelta(seconds=20)), {})
    await money.store(db, UID, [out], "statement")
    await money.store(db, UID, [inn], "statement")
    cats = {r.tx_id: r.category for r in (await db.execute(select(MonoTransaction))).scalars()}
    assert cats["tx2"] == cats["tx3"] == "internal"
    t = await money.totals(db, UID, date(2026, 12, 21), date(2026, 12, 21))
    assert t["spend"] == 5000 and t["income"] == 0


# 4 alerts

def _row(i, amount, **kw):
    return money.parse_item("a1", 980, _item(i, amount, **kw), {})


def test_alert_rules(monkeypatch):
    monkeypatch.setattr(settings, "mono_big_uah", 5000)
    monkeypatch.setattr(settings, "mono_income_uah", 10000)
    monkeypatch.setattr(settings, "mono_new_merchant_uah", 2000)
    monkeypatch.setattr(settings, "mono_burst_n", 4)
    acc = {"id": "a1", "type": "black", "cur": 980, "last4": "1234"}

    def kinds(row, seen=True, burst=1, now=NOW):
        return [a.kind for a in money.alerts_for(row, seen_merchant=seen,
                                                 recent_debits=burst, acc=acc, now=now)]
    assert kinds(_row(1, -100000)) == []                         # 1 000 ₴ known place
    big = money.alerts_for(_row(2, -700000, desc="Rozetka", mcc=5732),
                           seen_merchant=True, recent_debits=1, acc=acc, now=NOW)
    assert [a.kind for a in big] == ["money.big"]
    assert "−7\u202f000" in big[0].title and "Rozetka" in big[0].title
    assert "*1234" in big[0].body
    assert kinds(_row(3, 2500000, counter="ТОВ Ромашка")) == ["money.income"]
    assert kinds(_row(4, -300000), seen=False) == ["money.suspicious"]
    assert kinds(_row(5, -10000, mcc=7995)) == ["money.suspicious"]
    assert kinds(_row(6, -10000), burst=4) == ["money.suspicious"]
    assert kinds(_row(7, -900000), now=NOW + timedelta(hours=3)) == []    # stale
    assert kinds(_row(8, -900000, desc="На гривневий рахунок")) == []     # internal


# 5 tick

async def test_tick_order_throttle_and_backfill_quiet(db, mono_on, monkeypatch):
    calls = []

    async def fake_call(method, path, body=None, auth=True):
        calls.append((method, path.split("/")[2] if path.count("/") > 1 else path))
        if path == "/personal/client-info":
            return {"accounts": [{"id": "a1", "type": "black", "currencyCode": 980,
                                  "balance": 100000, "creditLimit": 0,
                                  "maskedPan": ["5375****1234"]}], "jars": []}
        if path == "/personal/webhook":
            assert body == {"webHookUrl": money.hook_url()}
            return {}
        if path == "/bank/currency":
            return [{"currencyCodeA": 840, "currencyCodeB": 980, "rateCross": 41.5}]
        if path.startswith("/personal/statement/"):
            return [_item(10, -900000, t=NOW - timedelta(minutes=5)),
                    _item(11, -5000, t=NOW - timedelta(days=3))]
        raise AssertionError(path)
    monkeypatch.setattr(money, "_call", fake_call)
    t = NOW
    assert await money.tick(t) == "accounts"
    assert await money.tick(t + timedelta(seconds=30)) is None        # 1 call / minute
    assert await money.tick(t + timedelta(seconds=62)) == "hook"
    assert await money.tick(t + timedelta(seconds=124)) == "rates"
    assert await money.tick(t + timedelta(seconds=186)) == "catchup"   # first window
    st = await money.load_state(db)
    assert len(st["queue"]) == 2 and "a1" in st["synced"]
    assert mono_on == []                                               # back-fill: silent
    n = (await db.execute(select(MonoTransaction))).scalars().all()
    assert len(n) == 2
    # a new fresh debit found by the next catch-up DOES page
    later = t + timedelta(hours=2)

    async def fake_call2(method, path, body=None, auth=True):
        if path.startswith("/personal/statement/"):
            return [_item(12, -800000, desc="Епіцентр", mcc=5200,
                          t=later - timedelta(minutes=3))]
        return await fake_call(method, path, body, auth)
    monkeypatch.setattr(money, "_call", fake_call2)
    st = await money.load_state(db)
    st["queue"] = []
    await money.save_state(db, st)
    assert await money.tick(later) == "catchup"
    assert [k for k, *_ in mono_on] == ["money.suspicious"]    # new place, 8 000 ₴


async def test_tick_429_backs_off(db, mono_on, monkeypatch):
    async def limited(*a, **k):
        raise money.MonoRateLimited("429")
    monkeypatch.setattr(money, "_call", limited)
    assert await money.tick(NOW) == "accounts"
    assert await money.tick(NOW + timedelta(seconds=90)) is None
    assert await money.tick(NOW + timedelta(seconds=200)) == "accounts"


# 6 webhook

async def _req(method, url, **kw):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        return await c.request(method, url, **kw)


async def test_webhook_route(db, mono_on):
    secret = money.hook_secret()
    assert secret and money.hook_url().endswith(secret)
    assert (await _req("GET", "/mono/hook/wrong")).status_code == 404
    assert (await _req("GET", f"/mono/hook/{secret}")).status_code == 200
    body = {"type": "StatementItem",
            "data": {"account": "a1", "statementItem": _item(
                20, -650000, desc="Rozetka", mcc=5732,
                t=datetime.now(timezone.utc))}}
    for _ in range(2):
        r = await _req("POST", f"/mono/hook/{secret}", json=body)
        assert r.status_code == 200
        await asyncio.gather(*list(money._tasks))
    rows = (await db.execute(select(MonoTransaction))).scalars().all()
    assert len(rows) == 1 and rows[0].source == "webhook"
    assert [k for k, *_ in mono_on] == ["money.suspicious"]   # 6 500 ₴, first time there


# 7 MCP

async def test_mcp(db, mono_on, monkeypatch):
    rpc = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
           "params": {"protocolVersion": "2025-06-18"}}
    assert (await _req("POST", "/mcp/money/x" * 1, json=rpc)).status_code == 404
    key = "k" * 32
    monkeypatch.setattr(settings, "money_mcp_key", key)
    assert (await _req("POST", "/mcp/money/" + "z" * 32, json=rpc)).status_code == 404
    r = (await _req("POST", f"/mcp/money/{key}", json=rpc)).json()
    assert r["result"]["protocolVersion"] == "2025-06-18"
    assert (await _req("POST", f"/mcp/money/{key}",
                       json={"jsonrpc": "2.0", "method": "notifications/initialized"})
            ).status_code == 202
    tools = (await _req("POST", f"/mcp/money/{key}",
                        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})).json()
    assert {t["name"] for t in tools["result"]["tools"]} == {"money_overview", "money_query"}
    await money.store(db, UID, [_row(30, -45000, mcc=5812, desc="Пузата хата"),
                                _row(31, -10000, mcc=5411)], "statement")
    call = {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "money_query",
                       "arguments": {"category": "ресторани", "date_from": "01.12.2026",
                                     "date_to": "31.12.2026"}}}
    res = (await _req("POST", f"/mcp/money/{key}", json=call)).json()["result"]
    data = json.loads(res["content"][0]["text"])
    assert res["isError"] is False
    assert data["total_uah"] == -450 and data["operations"] == 1
    assert data["items"][0]["description"] == "Пузата хата"


# 8 chat tool, brief, logs

async def test_chat_tool_personal_only(db, mono_on):
    await money.store(db, UID, [_row(40, -30000, mcc=5812, desc="Кафе")], "statement")
    out = json.loads(await chat_tools.run_tool(
        db, UID, "personal", "money_mono",
        {"date_from": "01.12.2026", "date_to": "31.12.2026", "group_by": "category"}))
    assert out["total_uah"] == -300
    assert out["groups"][0]["key"] == "Кафе й ресторани"
    other = json.loads(await chat_tools.run_tool(db, UID, "travelon", "money_mono", {}))
    assert other["error"] == "wrong_domain"
    names = {t["name"] for t in chat_tools.tools_for_domain("travelon")}
    assert "money_mono" not in names
    assert "money_mono" in {t["name"] for t in chat_tools.tools_for_domain("personal")}


async def test_brief_block(db, mono_on):
    today = date(2026, 12, 21)
    y = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
    rows = [_row(50, -120000, mcc=5812, desc="Ресторан", t=y),
            _row(51, -30000, mcc=5411, t=y),
            _row(52, -200000, mcc=5411, t=datetime(2026, 11, 10, 12, tzinfo=timezone.utc)),
            _row(53, -100000, mcc=5411, t=datetime(2026, 12, 5, 12, tzinfo=timezone.utc))]
    await money.store(db, UID, rows, "statement")
    await money.set_budget(db, "20 000")
    text = await money.brief_block(db, UID, today)
    assert "Учора витрачено 1\u202f500\u00a0₴" in text
    assert "кафе й ресторани 1\u202f200" in text
    assert "Місяць: 2\u202f500\u00a0₴, +25% до тих самих днів" in text
    assert "Бюджет: 12% з 20\u202f000" in text
    await money.set_budget(db, "off")
    assert "Бюджет" not in await money.brief_block(db, UID, today)


def test_access_log_redacts_secret_paths():
    from app.main import _RedactSecretPaths
    rec = logging.LogRecord("uvicorn.access", logging.INFO, "", 0,
                            '%s - "%s %s HTTP/%s" %d',
                            ("1.2.3.4", "POST", "/mono/hook/abcdef", "1.1", 200), None)
    _RedactSecretPaths().filter(rec)
    assert "abcdef" not in rec.getMessage()
    rec2 = logging.LogRecord("uvicorn.access", logging.INFO, "", 0,
                             '%s - "%s %s HTTP/%s" %d',
                             ("1.2.3.4", "GET", "/health/live", "1.1", 200), None)
    _RedactSecretPaths().filter(rec2)
    assert "/health/live" in rec2.getMessage()


# review fixes (Codex on #7)

async def test_failed_window_stays_in_queue(db, mono_on, monkeypatch):
    st = {"accounts": [{"id": "a1", "type": "black", "cur": 980}],
          "accounts_at": NOW.isoformat(), "rates_at": NOW.isoformat(),
          "hook_url": __import__("hashlib").sha256(money.hook_url().encode()).hexdigest(),
          "catchup_at": NOW.isoformat(), "synced": {"a1": 1},
          "queue": [["a1", 100, 200], ["a1", 0, 100]]}
    await money.save_state(db, st)

    async def boom(*a, **k):
        raise httpx.ReadTimeout("t")
    monkeypatch.setattr(money, "_call", boom)
    assert await money.tick(NOW) == "statement"
    assert (await money.load_state(db))["queue"] == [["a1", 100, 200], ["a1", 0, 100]]

    async def ok(*a, **k):
        return []
    monkeypatch.setattr(money, "_call", ok)
    assert await money.tick(NOW + timedelta(seconds=62)) == "statement"
    assert (await money.load_state(db))["queue"] == [["a1", 0, 100]]


async def test_settled_hold_takes_final_amount(db, mono_on):
    await money.store(db, UID, [_row(60, -10000, hold=True, desc="АЗС")], "webhook")
    await money.store(db, UID, [_row(60, -12550, hold=False, desc="АЗС")], "statement")
    row = (await db.execute(select(MonoTransaction))).scalars().one()
    assert (row.hold, row.amount, row.amount_uah) == (False, -12550, -12550)


async def test_budget_survives_a_tick_in_flight(db, mono_on, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(method, path, body=None, auth=True):
        started.set()
        await release.wait()
        return {"accounts": [], "jars": []}
    monkeypatch.setattr(money, "_call", slow)
    t = asyncio.create_task(money.tick(NOW))
    await started.wait()
    b = asyncio.create_task(money.set_budget(db, "30000"))
    await asyncio.sleep(0.05)
    release.set()
    await t
    assert await b == 30000
    from app import db as database
    async with database.session() as s2:
        assert (await money.load_state(s2))["budget"] == 30000


def test_prev_period():
    assert money.prev_period(date(2026, 12, 21)) == (date(2026, 11, 1), date(2026, 11, 20))
    assert money.prev_period(date(2027, 3, 29)) == (date(2027, 2, 1), date(2027, 2, 28))
    assert money.prev_period(date(2027, 3, 31)) == (date(2027, 2, 1), date(2027, 2, 28))
    assert money.prev_period(date(2027, 1, 2)) == (date(2026, 12, 1), date(2026, 12, 1))


async def test_chat_tool_trims_items_not_answer(db, mono_on):
    rows = [_row(100 + i, -1000 - i, desc=f"Магазин з дуже довгою назвою номер {i:03d} " * 2,
                 t=NOW - timedelta(minutes=i)) for i in range(100)]
    await money.store(db, UID, rows, "statement")
    out = json.loads(await chat_tools.run_tool(
        db, UID, "personal", "money_mono",
        {"date_from": "01.12.2026", "date_to": "31.12.2026", "limit": 100,
         "group_by": "merchant"}))
    assert "error" not in out and out["operations"] == 100
    assert out.get("items_trimmed") and 0 < len(out["items"]) < 100
    assert out["items"][0]["description"].endswith("000")   # newest kept


def test_balance_lines_readable_with_uah_total():
    st = {"rates": {"840": 41.5, "978": 48.5}, "accounts": [
        {"id": "u", "type": "black", "cur": 840, "last4": "0912", "balance": 24600, "credit": 0},
        {"id": "e", "type": "black", "cur": 978, "last4": "4123", "balance": 396400, "credit": 0},
        {"id": "p", "type": "platinum", "cur": 980, "last4": "3781",
         "balance": 7174900, "credit": 15000000},
        {"id": "w", "type": "white", "cur": 980, "last4": "8704", "balance": 123800, "credit": 0},
        {"id": "z", "type": "iron", "cur": 980, "last4": "0000", "balance": 0, "credit": 0},
        {"id": "j", "type": "jar", "title": "Відпустка", "cur": 980, "balance": 250000}]}
    lines = money.balance_lines(st)
    total = 24600 * 41.5 + 396400 * 48.5 - 7825100 + 123800 + 250000
    assert lines[0] == (f"💰 <b>Разом: ≈ {money.fmt_uah(round(total))}</b> "
                        "(з мінусом боргу по кредитці)")
    assert lines[1] == ("• Платинова ₴ *3781: борг 78\u202f251\u00a0₴ · вільно "
                        "71\u202f749\u00a0₴ з 150\u202f000\u00a0₴")
    assert lines[2] == "• Біла ₴ *8704: 1\u202f238\u00a0₴"
    assert lines[3].startswith("• Чорна € *4123: 3\u202f964\u00a0€ ≈ 192\u202f")
    assert lines[4] == "• Чорна $ *0912: 246\u00a0$ ≈ 10\u202f209\u00a0₴"
    assert lines[5] == "• Банка «Відпустка»: 2\u202f500\u00a0₴"
    assert len(lines) == 6                                     # empty card hidden
