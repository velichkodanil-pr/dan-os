"""R13.4 — the phases Google Sheet (owner-approved, bot-created file only).

Pins: column layout from the phase names; day rows as values, month rows as
live SUMIFS formulas; «Оплачено» / «Дата оплати» never written by the bot;
existing dates updated in place, new ones appended and the tab sorted;
only changed rows are pushed; policy «phases.sheet» is L3 with confirmation;
drive.file is requested; nothing is synced without the approval.
"""
import json
from datetime import date, datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.config import settings
from app.core import google_client, phase_sheet as ps, phases
from app.core.policy import evaluate

KYIV = ZoneInfo("Europe/Kyiv")
NAMES = {"L2": "Сусід", "L3": "Будинок", "L1": "L1"}


def ts(y, m, d, h, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=KYIV).timestamp()


@pytest.fixture(autouse=True)
def _names(monkeypatch):
    monkeypatch.setattr(settings, "power_phases", "дом:L2=Сусід,L3=Будинок")


def _state(days=(3, 4)):
    st = {"phases": {}, "days": {}, "history": [], "stations": {}}
    for day in days:
        d = date(2026, 12, day)
        rec, _ = phases.scale(phases.integrate(
            [{"ts": ts(2026, 12, day, h), "L1": 0, "L2": 100, "L3": 400} for h in (6, 7, 8)]), None)
        rec.update(final=True, src="deye", scale=1.0, n=3)
        st["phases"][d.isoformat()] = {"дом": rec}
        st["days"][d.isoformat()] = {"дом": {"cons": 1.0, "buy": 0.5}}
    return st


def test_scope_policy_and_layout():
    assert ps.SCOPE in google_client.SCOPES
    dec = evaluate("phases.sheet")
    assert dec.allowed and dec.level == "L3" and dec.confirmation_required
    cols = ps.columns(NAMES)
    keys = [k for k, _ in cols]
    assert keys[:3] == ["date", "wd", "L2.day"] and "L1.kwh" in keys and "L1.day" not in keys
    assert "L2.h0" in keys and "L3.h23" in keys and "L1.h0" not in keys
    assert dict(cols)["L2.uah"] == "Сусід грн"
    assert ps.col_letter(0) == "A" and ps.col_letter(25) == "Z" and ps.col_letter(26) == "AA"
    assert ps.serial(date(2026, 12, 4)) == 46360
    assert ps.month_name("2026-11") == "листопад 2026"


def test_rows_formulas_and_simple_views():
    st = _state()
    cols = ps.columns(NAMES)
    L = ps.letters(cols)
    rec = phases.get(st, "2026-12-04", "дом")
    vals = ps.row_values(st, "дом", date(2026, 12, 4), rec, cols, int(ts(2026, 12, 5, 12) * 1000))
    row = dict(zip([k for k, _ in cols], vals))
    assert row["date"] == "2026-12-04" and row["wd"] == "пт"
    # hourly readings, gaps capped at 30 min → 0.05 kWh night (06–07) + 0.05 day
    assert row["L2.night"] == pytest.approx(0.05) and row["L2.day"] == pytest.approx(0.05)
    assert row["L2.uah"] == pytest.approx(0.05 * 4.32 + 0.05 * 2.16)
    assert row["L2.h6"] == pytest.approx(0.05) and row["L2.h12"] == 0
    assert row["cons"] == 1.0 and row["status"] == "остаточно"
    m = ps.months_row(cols, NAMES, "2026-12", 3)
    assert m[0] == "грудень 2026" and m[-1] == "2026-12-01"
    assert m[1] == ("=SUMIFS('_дані'!E:E,'_дані'!$A:$A,\">=\"&$H3,"
                    "'_дані'!$A:$A,\"<\"&EDATE($H3,1))")
    b = ps.bill_cells(cols, "L2", "2026-12", 2)
    assert [c["range"] for c in b] == ["'Рахунок сусіда'!A2:D2", "'Рахунок сусіда'!F2:G2"]
    assert b[1]["values"][0][0] == "=D2-N(E2)"                  # «Оплачено» (E) is the owner's
    q = ps.days_query(cols, NAMES)
    assert q.startswith("=QUERY('_дані'!A1:") and "order by A desc" in q
    assert f"{L['L2.kwh']} 'Сусід, кВт·год'" in q and f"{L['L3.uah']} 'Будинок, грн'" in q


def test_dashboard_cards_and_helpers():
    cols = ps.columns(NAMES)
    data, pos = ps.dashboard(cols, NAMES)
    by = {d["range"]: d["values"] for d in data}
    assert by["'📊 Дашборд'!A5:A7"][0] == ["👤 Сусід"]
    assert by["'📊 Дашборд'!D5:D7"][0] == ["🏡 Будинок"]
    assert by["'📊 Дашборд'!G5:G7"][0] == ["⚖️ Частка сусіда"]
    assert by["'📊 Дашборд'!J5:J7"][0] == ["🔌 Без світла"]
    assert by["'📊 Дашборд'!I10:I11"] == [["Залишок"], ["=A11-E11"]]
    assert by["'📊 Дашборд'!P1"] == [["Дата", "Сусід", "Будинок"]]
    assert "limit 31" in by["'📊 Дашборд'!P2"][0][0]
    assert len(by["'📊 Дашборд'!T2"]) == 24 and "AVERAGEIFS" in by["'📊 Дашборд'!T2"][0][1]
    assert pos["cards"] == 4
    reqs = ps.layout_requests(cols, NAMES, pos)
    charts = [r["addChart"]["chart"]["spec"] for r in reqs if "addChart" in r]
    assert len(charts) == 4 and "pieChart" in charts[3]
    assert charts[0]["basicChart"]["stackedType"] == "STACKED"


class FakeSheets:
    """Minimal Google Sheets v4 behind httpx.MockTransport."""

    def __init__(self, existing: dict[int, int] | None = None, old_bill=None, sheets=None):
        self.calls: list[tuple[str, str, dict]] = []
        self.existing = existing or {}
        self.old_bill = old_bill or []
        self.sheets = sheets or []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else {}
        self.calls.append((req.method, req.url.path, body))
        p = req.url.path
        if req.method == "POST" and p.endswith("/spreadsheets"):
            return httpx.Response(200, json={
                "spreadsheetId": "SID", "spreadsheetUrl": "https://docs.google.com/spreadsheets/d/SID",
                "sheets": [{"properties": {"title": "_tmp", "sheetId": 199}}]})
        if req.method == "GET" and p.endswith("/spreadsheets/SID"):
            return httpx.Response(200, json={"sheets": [{"properties": {"title": t, "sheetId": i}}
                                                        for i, t in self.sheets]})
        if req.method == "GET" and "Рахунок" in p:
            return httpx.Response(200, json={"values": self.old_bill})
        if req.method == "GET":
            return httpx.Response(200, json={"values": [[s] for s in sorted(self.existing)]})
        return httpx.Response(200, json={})

    def batches(self, what):
        return [b for m, p, b in self.calls if p.endswith(what)]


async def test_create_builds_dashboard_layout():
    fake = FakeSheets()
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as c:
        made = await ps.create(c, "TOKEN", NAMES)
    assert made["id"] == "SID" and made["layout"] == ps.LAYOUT
    assert fake.calls[0][2]["properties"]["locale"] == "en_GB"
    tabs = fake.batches("SID:batchUpdate")[0]["requests"]
    added = [r["addSheet"]["properties"] for r in tabs if "addSheet" in r]
    assert [a["title"] for a in added] == list(ps.TABS)
    assert next(a for a in added if a["title"] == "_дані")["hidden"] is True
    assert tabs[-1] == {"deleteSheet": {"sheetId": 199}}
    values = {d["range"]: d["values"] for d in fake.batches("values:batchUpdate")[0]["data"]}
    assert values["'Рахунок сусіда'!A1"][0][4] == "Оплачено, грн"
    assert values["'По днях'!A1"][0][0].startswith("=QUERY(")
    fmt = fake.batches("SID:batchUpdate")[1]["requests"]
    assert sum(1 for r in fmt if "addChart" in r) == 4


async def test_push_upserts_and_months():
    st = _state((3, 4))
    cols = ps.columns(NAMES)
    sh = {"id": "SID", "cols": cols, "station": "дом", "approved_ms": 1, "layout": ps.LAYOUT,
          "rows": {}, "months": [], "paid_restore": {"2026-12": "100"}}
    now = int(ts(2026, 12, 5, 12) * 1000)
    rows = ps.changed_rows(st, sh, now)
    assert [d for d, _, _ in rows] == [date(2026, 12, 3), date(2026, 12, 4)]
    fake = FakeSheets(existing={ps.serial(date(2026, 12, 4)): 0})     # 04.12 already in row 2
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as c:
        await ps.push(c, "T", sh, [(d, v) for d, v, _ in rows], NAMES, "stamp")
    upd = {d["range"] for d in fake.batches("values:batchUpdate")[0]["data"]}
    assert upd == {"'_дані'!A2", "'📊 Дашборд'!A2"}
    append = next((m, p, b) for m, p, b in fake.calls if p.endswith(":append"))
    assert [r[0] for r in append[2]["values"]] == ["2026-12-03"]
    months = {d["range"]: d["values"] for d in fake.batches("values:batchUpdate")[-1]["data"]}
    assert "'По місяцях'!A2" in months and "'Рахунок сусіда'!A2:D2" in months
    assert months["'Рахунок сусіда'!E2"] == [["100"]]                 # carried-over «Оплачено»
    assert sh["months"] == ["2026-12"] and "paid_restore" not in sh
    sh["rows"] = {d.isoformat(): h for d, _, h in rows}
    assert ps.changed_rows(st, sh, now) == []


async def test_migrate_old_layout_keeps_paid():
    sh = {"id": "SID", "station": "дом", "rows": {"2026-12-04": "x"}, "months": ["2026-11"]}
    old = [["листопад 2026", 1, 2, 3, 4, "500", ""], ["грудень 2026", 1, 2, 3, 4, "", ""]]
    fake = FakeSheets(old_bill=old, sheets=[(0, "Дні"), (1, "Місяці"), (2, "Рахунок сусіда"),
                                            (3, "Тарифи"), (77, "Chart1")])
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as c:
        await ps.migrate(c, "T", sh, NAMES)
    first = fake.batches("SID:batchUpdate")[0]["requests"]
    assert first[0]["addSheet"]["properties"]["sheetId"] == 199
    assert {r["deleteSheet"]["sheetId"] for r in first[1:]} == {0, 1, 2, 3, 77}
    assert sh["layout"] == ps.LAYOUT and sh["rows"] == {} and sh["months"] == []
    assert sh["paid_restore"] == {"2026-11": "500"}


async def test_sync_needs_approval(monkeypatch):
    saved = {}

    async def load(db):
        return {"id": "SID", "station": "дом", "cols": ps.columns(NAMES)}   # no approved_ms

    async def save(db, sh):
        saved.update(sh)

    class DB:
        async def commit(self):
            pass
    monkeypatch.setattr(ps, "load", load)
    monkeypatch.setattr(ps, "save", save)

    async def notify(t):
        raise AssertionError("no push expected")
    assert await ps.sync(DB(), _state(), int(ts(2026, 12, 5, 12) * 1000), notify) == 0


async def test_disabled_api_gives_enable_link():
    def handler(req):
        return httpx.Response(403, json={"error": {"message": (
            "Google Sheets API has not been used in project 123 before or it is disabled. "
            "Enable it by visiting https://console.developers.google.com/apis/api/"
            "sheets.googleapis.com/overview?project=123 then retry.")}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        with pytest.raises(ps.SheetError) as e:
            await ps.create(c, "T", NAMES)
    assert e.value.hint.endswith("sheets.googleapis.com/overview?project=123")
