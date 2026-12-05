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
    assert dict(cols)["L2.uah"] == "Сусід, грн"
    assert ps.col_letter(0) == "A" and ps.col_letter(25) == "Z" and ps.col_letter(26) == "AA"
    assert ps.serial(date(2026, 12, 4)) == 46360


def test_row_and_month_formulas():
    st = _state()
    cols = ps.columns(NAMES)
    rec = phases.get(st, "2026-12-04", "дом")
    vals = ps.row_values(st, "дом", date(2026, 12, 4), rec, cols, int(ts(2026, 12, 5, 12) * 1000))
    row = dict(zip([k for k, _ in cols], vals))
    assert row["date"] == "2026-12-04" and row["wd"] == "пт"
    # hourly readings, gaps capped at 30 min → 0.05 kWh night (06–07) + 0.05 day
    assert row["L2.night"] == pytest.approx(0.05) and row["L2.day"] == pytest.approx(0.05)
    assert row["L2.uah"] == pytest.approx(0.05 * 4.32 + 0.05 * 2.16)
    assert row["cons"] == 1.0 and row["status"] == "остаточно"
    m = ps.month_row(cols, NAMES, "2026-12", 3)
    assert m[0] == "2026-12-01" and m[1] == "грудень 2026"
    assert m[2].startswith("=SUMIFS('Дні'!E:E,'Дні'!$A:$A,\">=\"&$A3")   # Сусід разом = col E
    assert m[-1].startswith("=COUNTIFS(")
    b = ps.bill_row(cols, "L2", "2026-12", 2)
    assert len(b) == 6 and b[4] == "=C2+D2"                                # G/H left alone


class FakeSheets:
    """Minimal Google Sheets v4 behind httpx.MockTransport."""

    def __init__(self, existing: dict[int, int] | None = None):
        self.calls: list[tuple[str, str, dict]] = []
        self.existing = existing or {}

    def __call__(self, req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content) if req.content else {}
        self.calls.append((req.method, req.url.path, body))
        p = req.url.path
        if req.method == "POST" and p.endswith("/spreadsheets"):
            return httpx.Response(200, json={
                "spreadsheetId": "SID", "spreadsheetUrl": "https://docs.google.com/spreadsheets/d/SID",
                "sheets": [{"properties": {"title": t, "sheetId": i}} for i, t in enumerate(ps.TABS)]})
        if req.method == "GET":
            return httpx.Response(200, json={"values": [[s] for s in sorted(self.existing)]})
        return httpx.Response(200, json={})


async def test_create_makes_tabs_headers_chart():
    fake = FakeSheets()
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as c:
        made = await ps.create(c, "TOKEN", NAMES)
    assert made["id"] == "SID" and made["sheet_ids"]["Дні"] == 0
    create_body = fake.calls[0][2]
    assert create_body["properties"]["locale"] == "en_GB"
    assert [s["properties"]["title"] for s in create_body["sheets"]] == list(ps.TABS)
    reqs = fake.calls[2][2]["requests"]
    assert any("addChart" in r for r in reqs)
    headers = {d["range"]: d["values"][0] for d in fake.calls[1][2]["data"]}
    assert headers["'Рахунок сусіда'!A1"][6] == "Оплачено, грн"


async def test_push_updates_appends_sorts_and_months():
    st = _state((3, 4))
    cols = ps.columns(NAMES)
    sh = {"id": "SID", "cols": cols, "sheet_ids": {t: i for i, t in enumerate(ps.TABS)},
          "station": "дом", "approved_ms": 1, "rows": {}, "months": []}
    now = int(ts(2026, 12, 5, 12) * 1000)
    rows = ps.changed_rows(st, sh, now)
    assert [d for d, _, _ in rows] == [date(2026, 12, 3), date(2026, 12, 4)]
    fake = FakeSheets(existing={ps.serial(date(2026, 12, 4)): 0})     # 04.12 already in row 2
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake)) as c:
        await ps.push(c, "T", sh, [(d, v) for d, v, _ in rows], NAMES)
    paths = [p for _, p, _ in fake.calls]
    assert any(p.endswith("values:batchUpdate") for p in paths)          # 04.12 in place
    append = next(b for _, p, b in fake.calls if p.endswith(":append"))
    assert [r[0] for r in append["values"]] == ["2026-12-03"]
    assert any("sortRange" in json.dumps(b) for _, _, b in fake.calls)
    months = [b for _, p, b in fake.calls if p.endswith("values:batchUpdate")][-1]["data"]
    ranges = [d["range"] for d in months]
    assert "'Місяці'!A2" in ranges and "'Рахунок сусіда'!A2" in ranges
    assert not any(r.startswith("'Рахунок сусіда'!G") or r.startswith("'Рахунок сусіда'!H")
                   for r in ranges)
    assert sh["months"] == ["2026-12"]
    # unchanged rows are not pushed again
    sh["rows"] = {d.isoformat(): h for d, _, h in rows}
    assert ps.changed_rows(st, sh, now) == []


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
