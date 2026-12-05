"""Google Sheet that tracks the phases of Дом (R13.4 → R13.6 dashboard).

Owner: «давай не в ексель, а веди в гугл таблицях», then «упрости таблиці,
зроби наглядні дашборди та графіки». The bot creates ONE spreadsheet in the
owner's personal Google Drive — scope drive.file, so the bot can open only
files it created — after a preview and an ✅ button (policy «phases.sheet»,
L3). That approval covers keeping THIS file in sync and nothing else;
/phases_sheet stop ends it. The bot never deletes the file.

Tabs (layout 2)
  📊 Дашборд       cards for this month (neighbour, house, share, outages),
                   last month's bill (to pay / paid / left) and four charts:
                   kWh per day (31 days), average by hour, per month, share.
                   Chart data sits in a grey helper block (columns P–Z).
  Рахунок сусіда   per month: kWh, at night, to pay (formulas); «Оплачено»
                   is the owner's column, «Залишок» = to pay − paid
  По днях          one QUERY over «_дані»: date, kWh and UAH per named phase,
                   hours without power — newest first
  По місяцях       per month, SUMIFS over «_дані»
  _дані (hidden)   everything the bot writes: one row per day, values only
                   (zones, UAH, batteries, peaks, the 24 hourly kWh, …)

State: app_state["phase_sheet"] = {id, url, account, station, approved_ms,
  layout, cols, rows: {date: hash}, months: [ym], paid_restore, pending,
  stopped, error}. Locale en_GB (comma-separated formula arguments — the API
  parses formulas in the file's locale); dates and numbers carry formats.
"""
import hashlib
import html
import json
import logging
import secrets
from datetime import date, datetime

import httpx
from sqlalchemy import select

from app.config import settings
from app.models import AppState

logger = logging.getLogger(__name__)

STATE_KEY = "phase_sheet"
SCOPE = "https://www.googleapis.com/auth/drive.file"
API = "https://sheets.googleapis.com/v4/spreadsheets"
TITLE = "DAN.OS · Фази Дому"
PENDING_MS = 30 * 60_000
MAX_ROWS = 5000
LAYOUT = 2
DASH, BILL, DAYS, MONTHS, DATA, TMP = "📊 Дашборд", "Рахунок сусіда", "По днях", "По місяцях", \
    "_дані", "_tmp"
IDS = {DASH: 100, BILL: 101, DAYS: 102, MONTHS: 103, DATA: 104, TMP: 199}
TABS = (DASH, BILL, DAYS, MONTHS, DATA)
UA_MONTHS = ["січень", "лютий", "березень", "квітень", "травень", "червень", "липень",
             "серпень", "вересень", "жовтень", "листопад", "грудень"]
COLORS = {"сус": (0.96, 0.64, 0.25), "буд": (0.30, 0.69, 0.31), None: (0.40, 0.55, 0.85)}


class SheetError(Exception):
    def __init__(self, status: int, what: str, hint: str = ""):
        super().__init__(f"sheets {what} http {status}")
        self.status = status
        self.hint = hint      # e.g. Google's own «enable the Sheets API» link


# ---------- state ----------

async def load(db) -> dict:
    row = (await db.execute(select(AppState).where(AppState.key == STATE_KEY)
                            .with_for_update())).scalar_one_or_none()
    if row is None or not row.value:
        return {}
    try:
        return json.loads(row.value)
    except ValueError:
        return {}


async def save(db, sh: dict) -> None:
    row = await db.get(AppState, STATE_KEY) or AppState(key=STATE_KEY)
    row.value = json.dumps(sh, ensure_ascii=False)
    db.add(row)
    await db.commit()


def active(sh: dict) -> bool:
    return bool(sh.get("id")) and not sh.get("stopped")


# ---------- layout (pure) ----------

def named(names: dict[str, str]) -> list[str]:
    return [p for p, nm in names.items() if nm != p]


def neighbour(names: dict) -> str | None:
    return next((p for p, nm in names.items() if nm != p and "сус" in nm.casefold()), None)


def color(name: str) -> dict:
    key = next((k for k in COLORS if k and k in name.casefold()), None)
    r, g, b = COLORS[key]
    return {"rgbColor": {"red": r, "green": g, "blue": b}}


def columns(names: dict[str, str]) -> list[list[str]]:
    """[[key, header], …] of «_дані»: per named phase day / night / total /
    UAH / batteries / peak and its 24 hourly kWh; unnamed phases a total."""
    cols = [["date", "Дата"], ["wd", "День"]]
    for p in named(names):
        nm = names[p]
        cols += [[f"{p}.day", f"{nm} день"], [f"{p}.night", f"{nm} ніч"],
                 [f"{p}.kwh", f"{nm} кВт·год"], [f"{p}.uah", f"{nm} грн"],
                 [f"{p}.off", f"{nm} з батарей"], [f"{p}.peak", f"{nm} пік кВт"]]
    cols += [[f"{p}.kwh", f"{p} кВт·год"] for p, nm in names.items() if nm == p]
    cols += [["cons", "Станція кВт·год"], ["buy", "Куплено з мережі"],
             ["off_h", "Без світла год"], ["src", "Джерело"], ["status", "Статус"]]
    for p in named(names):
        cols += [[f"{p}.h{h}", f"{names[p]} {h:02d}"] for h in range(24)]
    return cols


def col_letter(i: int) -> str:
    """0 → A, 25 → Z, 26 → AA."""
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def letters(cols: list[list[str]]) -> dict[str, str]:
    return {k: col_letter(i) for i, (k, _) in enumerate(cols)}


def row_values(state: dict, st: str, d: date, rec: dict, cols: list[list[str]],
               now_ms: int) -> list:
    from app.core import energy_money as em, phases
    e = em.get(state, d.isoformat(), st) or {}
    s_ms, e_ms = phases.day_ms(d)
    off_h = sum(b - a for a, b in phases.outages(state, st, s_ms, min(e_ms, now_ms))) / 3_600_000
    out = []
    for key, _ in cols:
        if key == "date":
            out.append(d.isoformat())
        elif key == "wd":
            out.append(phases.WEEKDAYS[d.weekday()])
        elif "." in key:
            p, f = key.split(".")
            o = rec[p]
            if f.startswith("h"):
                v = o["hours"][int(f[1:])]
            else:
                v = {"day": o["day"], "night": o["night"], "kwh": o["day"] + o["night"],
                     "uah": phases.tariff_uah(o), "off": o["off"], "peak": o["peak_w"] / 1000}[f]
            out.append(round(v, 3))
        elif key in ("cons", "buy"):
            out.append(round(e[key], 3) if e.get(key) is not None else "")
        elif key == "off_h":
            out.append(round(off_h, 2))
        elif key == "src":
            out.append("Deye" if rec.get("src") == "deye" else "заміри бота")
        elif key == "status":
            out.append("остаточно" if rec.get("final") else "день ще триває")
        else:
            out.append("")
    return out


def _hash(vals: list) -> str:
    return hashlib.sha1(json.dumps(vals, ensure_ascii=False).encode()).hexdigest()[:16]


def serial(d: date) -> int:
    """Google Sheets date serial (days since 1899-12-30)."""
    return (d - date(1899, 12, 30)).days


def month_name(ym: str) -> str:
    return f"{UA_MONTHS[int(ym[5:]) - 1]} {ym[:4]}"


def _in_month(col: str, start: str) -> str:
    """SUMIFS of a «_дані» column over the month that starts at cell `start`."""
    return (f"SUMIFS('{DATA}'!{col}:{col},'{DATA}'!$A:$A,\">=\"&{start},"
            f"'{DATA}'!$A:$A,\"<\"&EDATE({start},1))")


def months_headers(names: dict) -> list[str]:
    h = ["Місяць"]
    for p in named(names):
        h += [f"{names[p]}, кВт·год", f"{names[p]}, грн"]
    return h + ["Без світла, год", "Днів", "_початок"]


def months_row(cols, names: dict, ym: str, r: int) -> list:
    L, start = letters(cols), None
    n = len(months_headers(names))
    date_col = col_letter(n - 1)
    start = f"${date_col}{r}"
    vals: list = [month_name(ym)]
    for p in named(names):
        vals += ["=" + _in_month(L[f"{p}.kwh"], start), "=" + _in_month(L[f"{p}.uah"], start)]
    vals += ["=" + _in_month(L["off_h"], start),
             f"=COUNTIFS('{DATA}'!$A:$A,\">=\"&{start},'{DATA}'!$A:$A,\"<\"&EDATE({start},1))",
             f"{ym}-01"]
    return vals


BILL_HEADERS = ["Місяць", "Спожито, кВт·год", "з них уночі, кВт·год", "До оплати, грн",
                "Оплачено, грн", "Залишок, грн", "_початок"]


def bill_cells(cols, p: str, ym: str, r: int) -> list[dict]:
    """A–D and F–G of one bill row; E («Оплачено») stays the owner's."""
    L, start = letters(cols), f"$G{r}"
    return [{"range": f"'{BILL}'!A{r}:D{r}", "values": [[
                month_name(ym), "=" + _in_month(L[f"{p}.kwh"], start),
                "=" + _in_month(L[f"{p}.night"], start), "=" + _in_month(L[f"{p}.uah"], start)]]},
            {"range": f"'{BILL}'!F{r}:G{r}", "values": [[f"=D{r}-N(E{r})", f"{ym}-01"]]}]


def days_query(cols, names: dict) -> str:
    """«По днях»: one QUERY — the simple view, newest first."""
    L = letters(cols)
    pick = ["A", "B"]
    labels = ["A 'Дата'", "B 'День'"]
    for p in named(names):
        for f, lab in (("kwh", f"{names[p]}, кВт·год"), ("uah", f"{names[p]}, грн")):
            pick.append(L[f"{p}.{f}"])
            labels.append(f"{L[f'{p}.{f}']} '{lab}'")
    pick.append(L["off_h"])
    labels.append(f"{L['off_h']} 'Без світла, год'")
    last = col_letter(len(cols) - 1)
    q = (f"select {', '.join(pick)} where A is not null order by A desc "
         f"label {', '.join(labels)}")
    return f"=QUERY('{DATA}'!A1:{last},\"{q}\",1)"


# ---------- the dashboard (pure) ----------

HELP = 15   # helper block starts at column P (index 15)


def dashboard(cols, names: dict) -> tuple[list[dict], dict]:
    """(value ranges, positions) of «📊 Дашборд»: cards + chart helper block."""
    L = letters(cols)
    ph = named(names)
    nb = neighbour(names)
    last = col_letter(len(cols) - 1)
    P = lambda i: col_letter(HELP + i)        # noqa: E731 — helper column i
    # helper block: P daily (31 days), T hourly, X share, Z month starts
    n = len(ph)
    c_day, c_hour, c_share, c_mon = 0, n + 2, 2 * n + 4, 2 * n + 7
    this, prev = f"${P(c_mon)}$2", f"${P(c_mon)}$4"
    month_lbl = lambda cell: (f"CHOOSE(MONTH({cell}),{','.join(chr(34) + m + chr(34) for m in UA_MONTHS)})"  # noqa: E731
                              f"&\" \"&YEAR({cell})")
    data: list[dict] = []
    # helper: daily
    data.append({"range": f"'{DASH}'!{P(c_day)}1", "values": [["Дата"] + [names[p] for p in ph]]})
    sel = ", ".join(["A"] + [L[f"{p}.kwh"] for p in ph])
    data.append({"range": f"'{DASH}'!{P(c_day)}2", "values": [[
        f"=IFERROR(SORT(QUERY('{DATA}'!A2:{last},\"select {sel} where A is not null "
        f"order by A desc limit 31\",0),1,TRUE),\"\")"]]})
    # helper: hourly averages this month
    data.append({"range": f"'{DASH}'!{P(c_hour)}1", "values": [["Година"] + [names[p] for p in ph]]})
    rows = []
    for h in range(24):
        row = [f"{h:02d}"]
        for p in ph:
            col = L[f"{p}.h{h}"]
            row.append(f"=IFERROR(AVERAGEIFS('{DATA}'!{col}:{col},'{DATA}'!$A:$A,\">=\"&{this},"
                       f"'{DATA}'!$A:$A,\"<\"&EDATE({this},1)),0)")
        rows.append(row)
    data.append({"range": f"'{DASH}'!{P(c_hour)}2", "values": rows})
    # helper: share this month
    data.append({"range": f"'{DASH}'!{P(c_share)}1", "values": [["Фаза", "кВт·год"]] + [
        [names[p], "=" + _in_month(L[f"{p}.kwh"], this)] for p in ph]})
    # helper: month starts
    data.append({"range": f"'{DASH}'!{P(c_mon)}1", "values": [
        ["Цей місяць"], ["=EOMONTH(TODAY(),-1)+1"], ["Минулий"], [f"=EDATE({P(c_mon)}2,-1)"]]})

    # visible part
    data.append({"range": f"'{DASH}'!A1", "values": [["⚡ Фази Дому"]]})
    data.append({"range": f"'{DASH}'!A4", "values": [[f"=\"Цей місяць · \"&{month_lbl(this)}"]]})
    cards = []
    for i, p in enumerate(ph[:2]):
        kwh, uah = _in_month(L[f"{p}.kwh"], this), _in_month(L[f"{p}.uah"], this)
        icon = "👤" if p == nb else "🏡"
        sub = "грн до оплати" if p == nb else "грн за тарифом"
        cards.append([f"{icon} {names[p]}", f"={kwh}", f"=TEXT({uah},\"#,##0\")&\" {sub}\""])
    if nb:
        share = (f"=IFERROR({_in_month(L[f'{nb}.kwh'], this)}/("
                 + "+".join(_in_month(L[f"{p}.kwh"], this) for p in ph) + "),0)")
        cards.append(["⚖️ Частка сусіда", share, "від споживання фаз"])
    cards.append(["🔌 Без світла", "=" + _in_month(L["off_h"], this),
                  f"=TEXT(COUNTIFS('{DATA}'!$A:$A,\">=\"&{this},'{DATA}'!$A:$A,\"<\"&EDATE({this},1)),"
                  f"\"0\")&\" дн. з даними\""])
    for i, (lab, val, sub) in enumerate(cards[:4]):
        c = col_letter(3 * i)
        data.append({"range": f"'{DASH}'!{c}5:{c}7", "values": [[lab], [val], [sub]]})
    if nb:
        data.append({"range": f"'{DASH}'!A9", "values": [[f"=\"Рахунок сусіда · \"&{month_lbl(prev)}"]]})
        to_pay = (f"SUMIFS('{DATA}'!{L[f'{nb}.uah']}:{L[f'{nb}.uah']},'{DATA}'!$A:$A,\">=\"&{prev},"
                  f"'{DATA}'!$A:$A,\"<\"&{this})")
        paid = f"IFERROR(INDEX('{BILL}'!E:E,MATCH({prev},'{BILL}'!G:G,0)),0)"
        data.append({"range": f"'{DASH}'!A10:A11", "values": [["До оплати"], [f"={to_pay}"]]})
        data.append({"range": f"'{DASH}'!E10:E11", "values": [["Оплачено"], [f"=N({paid})"]]})
        data.append({"range": f"'{DASH}'!I10:I11", "values": [["Залишок"], ["=A11-E11"]]})
    pos = {"day": (c_day, n), "hour": (c_hour, n), "share": (c_share, n), "mon": c_mon,
           "cards": len(cards[:4])}
    return data, pos


def _rgb(r, g, b):
    return {"red": r, "green": g, "blue": b}


def layout_requests(cols, names: dict, pos: dict) -> list[dict]:
    """Formats, merges, hidden columns, conditional colour and the charts."""
    ph = named(names)
    nb = neighbour(names)
    reqs: list[dict] = []
    head = {"textFormat": {"bold": True}, "backgroundColor": _rgb(0.90, 0.93, 0.96),
            "wrapStrategy": "WRAP", "verticalAlignment": "MIDDLE"}

    def rng(tab, r0, r1, c0, c1):
        g = {"sheetId": IDS[tab], "startRowIndex": r0, "startColumnIndex": c0}
        if r1 is not None:
            g["endRowIndex"] = r1
        if c1 is not None:
            g["endColumnIndex"] = c1
        return g

    def fmt(tab, r0, r1, c0, c1, f: dict, fields: str):
        reqs.append({"repeatCell": {"range": rng(tab, r0, r1, c0, c1), "cell": {"userEnteredFormat": f},
                                    "fields": f"userEnteredFormat({fields})"}})

    def num(tab, c0, c1, pattern, kind="NUMBER", r0=1, r1=None):
        fmt(tab, r0, r1, c0, c1, {"numberFormat": {"type": kind, "pattern": pattern}}, "numberFormat")

    def width(tab, c0, c1, px):
        reqs.append({"updateDimensionProperties": {
            "range": {"sheetId": IDS[tab], "dimension": "COLUMNS", "startIndex": c0, "endIndex": c1},
            "properties": {"pixelSize": px}, "fields": "pixelSize"}})

    def hide(tab, c0, c1):
        reqs.append({"updateDimensionProperties": {
            "range": {"sheetId": IDS[tab], "dimension": "COLUMNS", "startIndex": c0, "endIndex": c1},
            "properties": {"hiddenByUser": True}, "fields": "hiddenByUser"}})

    def merge(tab, r0, r1, c0, c1):
        reqs.append({"mergeCells": {"range": rng(tab, r0, r1, c0, c1), "mergeType": "MERGE_ALL"}})

    # По днях
    nd = 3 + 2 * len(ph)
    fmt(DAYS, 0, 1, 0, nd, head, "textFormat,backgroundColor,wrapStrategy,verticalAlignment")
    num(DAYS, 0, 1, "dd.mm.yyyy", "DATE")
    num(DAYS, 2, nd - 1, "0.00")
    num(DAYS, nd - 1, nd, "0.0")
    width(DAYS, 0, 1, 95)
    width(DAYS, 1, 2, 45)
    width(DAYS, 2, nd, 110)
    # По місяцях
    nm_ = len(months_headers(names))
    fmt(MONTHS, 0, 1, 0, nm_, head, "textFormat,backgroundColor,wrapStrategy,verticalAlignment")
    num(MONTHS, 1, nm_ - 3, "#,##0.00")
    num(MONTHS, nm_ - 3, nm_ - 2, "0.0")
    width(MONTHS, 0, 1, 130)
    width(MONTHS, 1, nm_ - 1, 115)
    hide(MONTHS, nm_ - 1, nm_)
    # Рахунок сусіда
    fmt(BILL, 0, 1, 0, 7, head, "textFormat,backgroundColor,wrapStrategy,verticalAlignment")
    num(BILL, 1, 3, "0.00")
    num(BILL, 3, 6, "#,##0.00")
    width(BILL, 0, 1, 130)
    width(BILL, 1, 6, 120)
    fmt(BILL, 1, None, 4, 5, {"backgroundColor": _rgb(1, 0.95, 0.8)}, "backgroundColor")
    hide(BILL, 6, 7)
    reqs.append({"addConditionalFormatRule": {"index": 0, "rule": {
        "ranges": [rng(BILL, 1, None, 5, 6)],
        "booleanRule": {"condition": {"type": "NUMBER_GREATER", "values": [{"userEnteredValue": "0.005"}]},
                        "format": {"textFormat": {"foregroundColor": _rgb(0.8, 0.1, 0.1), "bold": True}}}}}})
    # _дані
    num(DATA, 0, 1, "dd.mm.yyyy", "DATE")

    # Дашборд
    width(DASH, 0, 12, 100)
    width(DASH, 12, HELP, 30)
    width(DASH, HELP, HELP + pos["mon"] + 1, 70)
    merge(DASH, 0, 1, 0, 12)
    merge(DASH, 1, 2, 0, 12)
    fmt(DASH, 0, 1, 0, 12, {"textFormat": {"bold": True, "fontSize": 20}}, "textFormat")
    fmt(DASH, 1, 2, 0, 12, {"textFormat": {"foregroundColor": _rgb(0.45, 0.45, 0.45), "fontSize": 9}},
        "textFormat")
    section = {"textFormat": {"bold": True, "fontSize": 12},
               "borders": {"bottom": {"style": "SOLID", "color": _rgb(0.7, 0.7, 0.7)}}}
    for r in (3, 8):
        merge(DASH, r, r + 1, 0, 12)
        fmt(DASH, r, r + 1, 0, 12, section, "textFormat,borders")
    tints = []
    for p in ph[:2]:
        c = color(names[p])["rgbColor"]
        tints.append(_rgb(*(0.82 + 0.18 * c[k] for k in ("red", "green", "blue"))))
    tints += [_rgb(0.87, 0.92, 0.99), _rgb(0.93, 0.93, 0.93)]
    value_fmts = []
    for p in ph[:2]:
        value_fmts.append('0.0" кВт·год"')
    if nb:
        value_fmts.append("0%")
    value_fmts.append('0.0" год"')
    for i in range(pos["cards"]):
        c0 = 3 * i
        for r in (4, 5, 6):
            merge(DASH, r, r + 1, c0, c0 + 3)
        fmt(DASH, 4, 7, c0, c0 + 3, {"backgroundColor": tints[i], "horizontalAlignment": "CENTER",
                                    "verticalAlignment": "MIDDLE"},
            "backgroundColor,horizontalAlignment,verticalAlignment")
        fmt(DASH, 4, 5, c0, c0 + 3, {"textFormat": {"bold": True, "fontSize": 11}}, "textFormat")
        fmt(DASH, 5, 6, c0, c0 + 3, {"textFormat": {"bold": True, "fontSize": 22},
                                     "numberFormat": {"type": "NUMBER", "pattern": value_fmts[i]}},
            "textFormat,numberFormat")
        fmt(DASH, 6, 7, c0, c0 + 3, {"textFormat": {"fontSize": 10,
                                                    "foregroundColor": _rgb(0.3, 0.3, 0.3)}}, "textFormat")
    reqs.append({"updateDimensionProperties": {
        "range": {"sheetId": IDS[DASH], "dimension": "ROWS", "startIndex": 5, "endIndex": 6},
        "properties": {"pixelSize": 46}, "fields": "pixelSize"}})
    if nb:
        for c0 in (0, 4, 8):
            merge(DASH, 9, 10, c0, c0 + 4)
            merge(DASH, 10, 11, c0, c0 + 4)
        fmt(DASH, 9, 11, 0, 12, {"backgroundColor": _rgb(1, 0.97, 0.88), "horizontalAlignment": "CENTER"},
            "backgroundColor,horizontalAlignment")
        fmt(DASH, 9, 10, 0, 12, {"textFormat": {"bold": True}}, "textFormat")
        fmt(DASH, 10, 11, 0, 12, {"textFormat": {"bold": True, "fontSize": 18},
                                  "numberFormat": {"type": "NUMBER", "pattern": '#,##0.00" грн"'}},
            "textFormat,numberFormat")
        reqs.append({"addConditionalFormatRule": {"index": 0, "rule": {
            "ranges": [rng(DASH, 10, 11, 8, 12)],
            "booleanRule": {"condition": {"type": "NUMBER_GREATER", "values": [{"userEnteredValue": "0.005"}]},
                            "format": {"textFormat": {"foregroundColor": _rgb(0.8, 0.1, 0.1)}}}}}})
        reqs.append({"updateDimensionProperties": {
            "range": {"sheetId": IDS[DASH], "dimension": "ROWS", "startIndex": 10, "endIndex": 11},
            "properties": {"pixelSize": 40}, "fields": "pixelSize"}})
    # helper block: small grey
    fmt(DASH, 0, 40, HELP, HELP + pos["mon"] + 1,
        {"textFormat": {"fontSize": 8, "foregroundColor": _rgb(0.6, 0.6, 0.6)}}, "textFormat")
    num(DASH, HELP, HELP + 1, "dd.mm", "DATE")
    num(DASH, HELP + pos["mon"], HELP + pos["mon"] + 1, "dd.mm.yyyy", "DATE")

    # charts
    def src(tab, r0, r1, c):
        return {"sourceRange": {"sources": [rng(tab, r0, r1, c, c + 1)]}}

    def series(tab, r0, r1, c, name):
        return {"series": src(tab, r0, r1, c), "targetAxis": "LEFT_AXIS", "colorStyle": color(name)}

    def anchor(row, col):
        return {"overlayPosition": {"anchorCell": {"sheetId": IDS[DASH], "rowIndex": row,
                                                   "columnIndex": col},
                                    "widthPixels": 590, "heightPixels": 300}}

    d0, n = pos["day"]
    reqs.append({"addChart": {"chart": {"spec": {
        "title": "Споживання по днях, кВт·год (останній 31 день)",
        "basicChart": {"chartType": "COLUMN", "stackedType": "STACKED", "headerCount": 1,
                       "legendPosition": "BOTTOM_LEGEND",
                       "domains": [{"domain": src(DASH, 0, 32, HELP + d0)}],
                       "series": [series(DASH, 0, 32, HELP + d0 + 1 + i, names[p])
                                  for i, p in enumerate(ph)]}},
        "position": anchor(12, 0)}}})
    h0, _ = pos["hour"]
    reqs.append({"addChart": {"chart": {"spec": {
        "title": "Коли споживають: середнє по годинах цього місяця, кВт",
        "basicChart": {"chartType": "LINE", "headerCount": 1, "legendPosition": "BOTTOM_LEGEND",
                       "lineSmoothing": True,
                       "domains": [{"domain": src(DASH, 0, 25, HELP + h0)}],
                       "series": [series(DASH, 0, 25, HELP + h0 + 1 + i, names[p])
                                  for i, p in enumerate(ph)]}},
        "position": anchor(12, 6)}}})
    reqs.append({"addChart": {"chart": {"spec": {
        "title": "По місяцях, кВт·год",
        "basicChart": {"chartType": "COLUMN", "headerCount": 1, "legendPosition": "BOTTOM_LEGEND",
                       "domains": [{"domain": src(MONTHS, 0, 121, 0)}],
                       "series": [series(MONTHS, 0, 121, 1 + 2 * i, names[p])
                                  for i, p in enumerate(ph)]}},
        "position": anchor(29, 0)}}})
    s0, _ = pos["share"]
    reqs.append({"addChart": {"chart": {"spec": {
        "title": "Частка фаз цього місяця",
        "pieChart": {"legendPosition": "RIGHT_LEGEND", "pieHole": 0.45,
                     "domain": src(DASH, 1, 1 + n, HELP + s0),
                     "series": src(DASH, 1, 1 + n, HELP + s0 + 1)}},
        "position": anchor(29, 6)}}})
    return reqs


# ---------- Google ----------

async def account(db, owner_id: int):
    """The personal-domain Google account that granted drive.file (or None,
    plus whether a personal account exists at all)."""
    from app.core import google_client
    from app.core.domains import Domain
    accs = await google_client.get_accounts(db, owner_id, Domain.PERSONAL)
    ok = [a for a in accs if SCOPE in (a.scopes or "")]
    return (ok[0] if ok else None), bool(accs)


async def _req(client: httpx.AsyncClient, method: str, url: str, token: str, what: str,
               **kw) -> dict:
    resp = await client.request(method, url, headers={"Authorization": f"Bearer {token}"}, **kw)
    if resp.status_code >= 300:
        hint = ""
        if resp.status_code == 403:
            import re
            m = re.search(r"https://console\.(?:developers|cloud)\.google\.com/apis/api/"
                          r"sheets\.googleapis\.com/[^\s\"']+", resp.text)
            hint = m.group(0) if m else ""
        logger.warning("sheets %s: http %s%s", what, resp.status_code,
                       " (Sheets API disabled in the Google project)" if hint else "")
        raise SheetError(resp.status_code, what, hint)
    return resp.json() if resp.content else {}


async def build_layout(client, token: str, sid: str, names: dict, existing: list[int]) -> list:
    """(Re)build every tab of the file in place; returns the «_дані» columns."""
    cols = columns(names)
    first = [] if IDS[TMP] in existing else [{"addSheet": {"properties": {"title": TMP, "sheetId": IDS[TMP]}}}]
    first += [{"deleteSheet": {"sheetId": i}} for i in existing if i != IDS[TMP]]
    if first:
        await _req(client, "POST", f"{API}/{sid}:batchUpdate", token, "clear", json={"requests": first})
    add = []
    for i, t in enumerate(TABS):
        props = {"title": t, "sheetId": IDS[t], "index": i,
                 "gridProperties": {"frozenRowCount": 0 if t == DASH else 1,
                                    "hideGridlines": t == DASH,
                                    "columnCount": max(30, len(cols) + 2) if t in (DATA, DASH) else 26}}
        if t == DATA:
            props["hidden"] = True
        if t == DASH:
            props["tabColorStyle"] = {"rgbColor": _rgb(0.25, 0.47, 0.85)}
        if t == BILL:
            props["tabColorStyle"] = color("сусід")
        add.append({"addSheet": {"properties": props}})
    add.append({"deleteSheet": {"sheetId": IDS[TMP]}})
    await _req(client, "POST", f"{API}/{sid}:batchUpdate", token, "tabs", json={"requests": add})
    dash, pos = dashboard(cols, names)
    data = [{"range": f"'{DATA}'!A1", "values": [[h for _, h in cols]]},
            {"range": f"'{DAYS}'!A1", "values": [[days_query(cols, names)]]},
            {"range": f"'{MONTHS}'!A1", "values": [months_headers(names)]},
            {"range": f"'{BILL}'!A1", "values": [BILL_HEADERS]}] + dash
    await _req(client, "POST", f"{API}/{sid}/values:batchUpdate", token, "values",
               json={"valueInputOption": "USER_ENTERED", "data": data})
    await _req(client, "POST", f"{API}/{sid}:batchUpdate", token, "format",
               json={"requests": layout_requests(cols, names, pos)})
    return cols


async def create(client: httpx.AsyncClient, token: str, names: dict) -> dict:
    """Make the spreadsheet (one temporary tab) and build the layout in it."""
    body = {"properties": {"title": TITLE, "locale": "en_GB", "timeZone": settings.tz_name},
            "sheets": [{"properties": {"title": TMP, "sheetId": IDS[TMP]}}]}
    made = await _req(client, "POST", API, token, "create", json=body)
    sid = made["spreadsheetId"]
    cols = await build_layout(client, token, sid, names, [IDS[TMP]])
    return {"id": sid, "url": made.get("spreadsheetUrl") or f"https://docs.google.com/spreadsheets/d/{sid}",
            "cols": cols, "layout": LAYOUT}


async def migrate(client, token: str, sh: dict, names: dict) -> None:
    """Older layout → the dashboard layout, in the same file (same link).
    The owner's «Оплачено» values are carried over by month."""
    meta = await _req(client, "GET", f"{API}/{sh['id']}", token, "meta",
                      params={"fields": "sheets.properties(sheetId,title)"})
    existing = [s["properties"]["sheetId"] for s in meta.get("sheets", [])]
    titles = {s["properties"]["title"] for s in meta.get("sheets", [])}
    paid: dict[str, object] = {}
    if BILL in titles and not sh.get("layout"):
        old = await _req(client, "GET", f"{API}/{sh['id']}/values/'{BILL}'!B2:G200", token, "old bill")
        by_name = {month_name(f"2000-{m:02d}")[:-5]: m for m in range(1, 13)}
        for row in old.get("values", []):
            if len(row) >= 6 and str(row[5]).strip() and " " in str(row[0]):
                nm, yr = str(row[0]).rsplit(" ", 1)
                if nm in by_name and yr.isdigit():
                    paid[f"{yr}-{by_name[nm]:02d}"] = row[5]
    sh["cols"] = await build_layout(client, token, sh["id"], names, existing)
    sh.update(layout=LAYOUT, rows={}, months=[], paid_restore=paid)


async def _dates_in(client, token, sid: str, tab: str) -> dict[int, int]:
    """{date serial: row number} of column A (from row 2)."""
    got = await _req(client, "GET", f"{API}/{sid}/values/'{tab}'!A2:A{MAX_ROWS}", token, "read",
                     params={"valueRenderOption": "UNFORMATTED_VALUE",
                             "dateTimeRenderOption": "SERIAL_NUMBER"})
    out = {}
    for i, row in enumerate(got.get("values", []), start=2):
        if row and isinstance(row[0], (int, float)):
            out[int(row[0])] = i
    return out


async def push(client, token: str, sh: dict, rows: list[tuple[date, list]],
               names: dict, stamp: str = "") -> None:
    """Upsert day rows into «_дані» and add any new month rows to «По
    місяцях» / «Рахунок сусіда» (formulas — they stay live)."""
    sid, cols = sh["id"], sh["cols"]
    have = await _dates_in(client, token, sid, DATA)
    updates, appends = [], []
    for d, vals in rows:
        r = have.get(serial(d))
        if r:
            updates.append({"range": f"'{DATA}'!A{r}", "values": [vals]})
        else:
            appends.append(vals)
    if stamp:
        updates.append({"range": f"'{DASH}'!A2", "values": [[stamp]]})
    if updates:
        await _req(client, "POST", f"{API}/{sid}/values:batchUpdate", token, "rows",
                   json={"valueInputOption": "USER_ENTERED", "data": updates})
    if appends:
        await _req(client, "POST", f"{API}/{sid}/values/'{DATA}'!A1:append", token, "append",
                   params={"valueInputOption": "USER_ENTERED", "insertDataOption": "OVERWRITE"},
                   json={"values": appends})
    months = sorted({f"{d.year}-{d.month:02d}" for d, _ in rows} - set(sh.get("months", [])))
    if not months:
        return
    nb = neighbour(names)
    restore = sh.get("paid_restore") or {}
    data = []
    for i, ym in enumerate(sorted(set(sh.get("months", [])) | set(months))):
        r = i + 2
        data.append({"range": f"'{MONTHS}'!A{r}", "values": [months_row(cols, names, ym, r)]})
        if nb:
            data += bill_cells(cols, nb, ym, r)
            if ym in restore:
                data.append({"range": f"'{BILL}'!E{r}", "values": [[restore[ym]]]})
    await _req(client, "POST", f"{API}/{sid}/values:batchUpdate", token, "months",
               json={"valueInputOption": "USER_ENTERED", "data": data})
    sh["months"] = sorted(set(sh.get("months", [])) | set(months))
    sh.pop("paid_restore", None)


def changed_rows(state: dict, sh: dict, now_ms: int) -> list[tuple[date, list, str]]:
    from app.core import phases
    st, cols = sh.get("station"), sh.get("cols")
    if not st or not cols:
        return []
    out = []
    for day in sorted(state.get("phases", {})):
        rec = phases.get(state, day, st)
        if not rec:
            continue
        d = date.fromisoformat(day)
        vals = row_values(state, st, d, rec, cols, now_ms)
        h = _hash(vals)
        if sh.get("rows", {}).get(day) != h:
            out.append((d, vals, h))
    return out


def stamp(now_ms: int) -> str:
    from app.core import phases
    t = datetime.fromtimestamp(now_ms / 1000, phases._tz()).strftime("%d.%m.%Y %H:%M")
    return (f"Оновлено ботом {t} · тариф: день {settings.power_tariff_uah:g} · ніч "
            f"({settings.power_night_from:02d}–{settings.power_night_to:02d}) "
            f"{settings.power_tariff_night_uah:g} грн/кВт·год · дані Deye")


async def preview(db, owner_id: int, now_ms: int) -> dict:
    """{'state': 'exists'|'reconnect'|'no_account'|'preview', 'text', 'url'?, 'token'?}"""
    from app.core import phases
    sh = await load(db)
    if active(sh):
        await db.commit()
        return {"state": "exists", "url": sh["url"],
                "text": f"📊 Таблиця фаз уже ведеться: <a href=\"{html.escape(sh['url'])}\">"
                        f"{html.escape(TITLE)}</a>. Зупинити оновлення: /phases_sheet stop"}
    labels = phases.labels()
    if not labels:
        await db.commit()
        return {"state": "no_phases", "text": "Фази не налаштовані (POWER_PHASES)."}
    cred, any_personal = await account(db, owner_id)
    if cred is None:
        await db.commit()
        return {"state": "reconnect" if any_personal else "no_account",
                "text": ("Щоб бот міг вести Google Таблицю, дай йому дозвіл «файли, які створив "
                         "бот» (drive.file — до інших твоїх файлів запису не буде). Натисни кнопку, "
                         "обери свій особистий акаунт і постав усі галочки. Потім знову /phases_sheet.")}
    token = secrets.token_urlsafe(9)
    st = next(iter(labels))
    sh.update(pending={"token": token, "exp_ms": now_ms + PENDING_MS, "account": cred.account_email,
                       "station": st})
    await save(db, sh)
    nb = neighbour(labels[st])
    return {"state": "preview", "token": token, "text": (
        f"📊 <b>Створю Google Таблицю «{html.escape(TITLE)}»</b> у Google Диску "
        f"<b>{html.escape(cred.account_email)}</b>.\n\n"
        "Вкладки:\n• <b>📊 Дашборд</b> — картки місяця й графіки;\n"
        + (f"• <b>Рахунок сусіда</b> — до оплати за місяць; «Оплачено» заповнюєш ти, "
           "«Залишок» рахується сам;\n" if nb else "")
        + "• <b>По днях</b> і <b>По місяцях</b> — прості таблиці.\n\n"
        "Бот лише дописуватиме й оновлюватиме рядки в цьому файлі (історія з листопада — одразу). "
        "Файл можна перемістити в будь-яку папку Диска — доступ збережеться. "
        "Зупинити: /phases_sheet stop (файл лишиться).")}


async def apply(db, owner_id: int, token: str, now_ms: int) -> tuple[str, str | None]:
    """The ✅ button: create the file. Returns (text, url)."""
    from app.core import google_client, phases
    from app.core.audit import audit
    from app.core.policy import evaluate
    sh = await load(db)
    pend = sh.get("pending") or {}
    if pend.get("token") != token or now_ms > pend.get("exp_ms", 0):
        await db.commit()
        return "Цей запит застарів — повтори /phases_sheet.", None
    dec = evaluate("phases.sheet")
    if not dec.allowed:
        await db.commit()
        return "Політика не дозволяє.", None
    cred, _ = await account(db, owner_id)
    if cred is None or cred.account_email != pend.get("account"):
        await db.commit()
        return "Google-акаунт змінився — повтори /phases_sheet.", None
    access = await google_client.access_for(db, cred)
    if not access:
        await db.commit()
        return "Google не дав доступ — перепідключи акаунт: /phases_sheet.", None
    names = phases.labels()[pend["station"]]
    try:
        async with httpx.AsyncClient(timeout=40) as client:
            made = await create(client, access, names)
    except (SheetError, httpx.HTTPError) as e:
        logger.warning("phase sheet create failed: %s", type(e).__name__)
        await db.commit()
        hint = getattr(e, "hint", "")
        if hint:
            return ("У Google-проєкті бота вимкнений Google Sheets API. Відкрий "
                    f"<a href=\"{html.escape(hint)}\">цю сторінку</a>, натисни «Enable» "
                    "(«Увімкнути»), зачекай хвилину й знову /phases_sheet."), None
        return ("Не вдалося створити таблицю (Google відмовив). Перепідключи акаунт через "
                "/phases_sheet і спробуй ще раз."), None
    sh = {"id": made["id"], "url": made["url"], "cols": made["cols"], "layout": made["layout"],
          "account": cred.account_email, "station": pend["station"], "approved_ms": now_ms,
          "rows": {}, "months": []}
    await audit(db, actor="owner", action="phases.sheet.create", policy_level=dec.level,
                resource_type="google_sheet", resource_id=made["id"])
    await save(db, sh)
    return (f"✅ Таблицю створено: <a href=\"{html.escape(made['url'])}\">{html.escape(TITLE)}</a>.\n"
            "За кілька хвилин бот заповнить її днями, які вже пораховані (з листопада), "
            "далі — щодня сам."), made["url"]


async def stop(db) -> str:
    from app.core.audit import audit
    sh = await load(db)
    if not active(sh):
        await db.commit()
        return "Таблиця фаз не ведеться."
    sh["stopped"] = True
    await audit(db, actor="owner", action="phases.sheet.stop", policy_level="L2",
                resource_type="google_sheet", resource_id=sh["id"])
    await save(db, sh)
    return "⏸ Оновлення таблиці зупинено — файл лишився у твоєму Google Диску."


async def sync(db, state: dict, now_ms: int, notify) -> int:
    """From power.tick (after the power state is saved): push the days whose
    row changed. Covered by the owner's one-time approval of this file."""
    from app.core import google_client, phases
    from app.core.policy import evaluate
    sh = await load(db)
    if not active(sh) or not evaluate("phases.sheet").allowed or not sh.get("approved_ms"):
        await db.commit()
        return 0
    rows = changed_rows(state, sh, now_ms) if sh.get("layout") == LAYOUT else [None]
    if not rows:
        await db.commit()
        return 0
    owner = int(settings.owner_telegram_id)
    cred, _ = await account(db, owner)
    access = await google_client.access_for(db, cred) if cred else None
    if not access:
        if not sh.get("error"):
            sh["error"] = "auth"
            await notify("⚠️ Не можу оновити Google Таблицю фаз — немає доступу до Google. "
                         "Перепідключи: /phases_sheet")
        await save(db, sh)
        return 0
    names = phases.labels().get(sh["station"], {})
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            if sh.get("layout") != LAYOUT:
                await migrate(client, access, sh, names)
                logger.info("phase sheet: rebuilt as the dashboard layout %d", LAYOUT)
                rows = changed_rows(state, sh, now_ms)
            await push(client, access, sh, [(d, v) for d, v, _ in rows], names, stamp(now_ms))
    except (SheetError, httpx.HTTPError) as e:
        status = getattr(e, "status", 0)
        logger.warning("phase sheet sync failed: %s", status or type(e).__name__)
        if status in (403, 404) and sh.get("error") != str(status):
            sh["error"] = str(status)
            await notify("⚠️ Google Таблиця фаз недоступна (видалена або без доступу). "
                         "Створити нову: /phases_sheet stop, потім /phases_sheet")
        await save(db, sh)
        return 0
    sh.setdefault("rows", {}).update({d.isoformat(): h for d, _, h in rows})
    keep = sorted(sh["rows"])[-400:]
    sh["rows"] = {k: sh["rows"][k] for k in keep}
    sh.pop("error", None)
    await save(db, sh)
    logger.info("phase sheet: %d day row(s) synced", len(rows))
    return len(rows)


async def link(db) -> str | None:
    sh = await load(db)
    await db.commit()
    return sh["url"] if active(sh) else None
