"""Google Sheet that tracks the phases of Дом (R13.4). Approved once by the owner.

Owner: «давай не в ексель, а веди в гугл таблицях». The bot creates ONE
spreadsheet in the owner's personal Google Drive — scope drive.file, so the
bot can open only files it created itself — after a preview and an ✅ button
(policy «phases.sheet», L3). That approval covers keeping THIS file in sync
(rows per day, a row per month) and nothing else; /phases_sheet stop ends it.
The file is never deleted by the bot.

Tabs
  Дні              one row per day — values written by the bot, date-sorted
  Місяці           one row per month — SUMIFS formulas over «Дні» (live)
  Рахунок сусіда   per month: kWh and «До оплати» (formulas); «Оплачено» and
                   «Дата оплати» are the owner's; «Залишок» = to pay − paid
  Тарифи           the tariff the bot used
  Графік           chart sheet: kWh per day per named phase

State: app_state["phase_sheet"] = {id, url, account, station, approved_ms,
  cols, rows: {date: hash}, months: [ym], pending: {token, exp_ms}, stopped,
  error}. The locale is en_GB (comma-separated formula arguments, the API
parses formulas in the file's locale); dates carry explicit formats.
"""
import hashlib
import html
import json
import logging
import secrets
from datetime import date, datetime, timedelta

import httpx
from sqlalchemy import select

from app.config import settings
from app.models import AppState

logger = logging.getLogger(__name__)

STATE_KEY = "phase_sheet"
SCOPE = "https://www.googleapis.com/auth/drive.file"
API = "https://sheets.googleapis.com/v4/spreadsheets"
TITLE = "DAN.OS · Фази Дому"
TABS = ("Дні", "Місяці", "Рахунок сусіда", "Тарифи")
PENDING_MS = 30 * 60_000
MAX_ROWS = 5000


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

def columns(names: dict[str, str]) -> list[list[str]]:
    """[[key, header], …] for «Дні»: named phases get day / night / total /
    UAH / from batteries / peak, unnamed ones only a total."""
    cols = [["date", "Дата"], ["wd", "День"]]
    for p, nm in names.items():
        if nm == p:
            continue
        cols += [[f"{p}.day", f"{nm} день, кВт·год"], [f"{p}.night", f"{nm} ніч, кВт·год"],
                 [f"{p}.kwh", f"{nm} разом, кВт·год"], [f"{p}.uah", f"{nm}, грн"],
                 [f"{p}.off", f"{nm} з батарей, кВт·год"], [f"{p}.peak", f"{nm} пік, кВт"]]
    cols += [[f"{p}.kwh", f"{p} разом, кВт·год"] for p, nm in names.items() if nm == p]
    cols += [["cons", "Станція (Deye), кВт·год"], ["buy", "Куплено з мережі, кВт·год"],
             ["off_h", "Без світла, год"], ["src", "Джерело"], ["status", "Статус"]]
    return cols


def col_letter(i: int) -> str:
    """0 → A, 25 → Z, 26 → AA."""
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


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
            v = {"day": o["day"], "night": o["night"], "kwh": o["day"] + o["night"],
                 "uah": phases.tariff_uah(o), "off": o["off"], "peak": o["peak_w"] / 1000}[f]
            out.append(round(v, 3))
        elif key == "cons":
            out.append(round(e["cons"], 3) if e.get("cons") is not None else "")
        elif key == "buy":
            out.append(round(e["buy"], 3) if e.get("buy") is not None else "")
        elif key == "off_h":
            out.append(round(off_h, 2))
        elif key == "src":
            out.append("Deye" if rec.get("src") == "deye" else "заміри бота")
        elif key == "status":
            out.append("остаточно" if rec.get("final") else "день ще триває / уточнюється")
        else:
            out.append("")
    return out


def _hash(vals: list) -> str:
    return hashlib.sha1(json.dumps(vals, ensure_ascii=False).encode()).hexdigest()[:16]


def serial(d: date) -> int:
    """Google Sheets date serial (days since 1899-12-30)."""
    return (d - date(1899, 12, 30)).days


def _sumifs(col: str, row: int) -> str:
    return (f"=SUMIFS('Дні'!{col}:{col},'Дні'!$A:$A,\">=\"&$A{row},"
            f"'Дні'!$A:$A,\"<\"&EDATE($A{row},1))")


def month_row(cols: list[list[str]], names: dict, ym: str, row: int) -> list:
    from app.core.energy_money import MONTHS_UA
    y, m = int(ym[:4]), int(ym[5:])
    idx = {k: col_letter(i) for i, (k, _) in enumerate(cols)}
    vals: list = [f"{y}-{m:02d}-01", f"{MONTHS_UA[m]} {y}"]
    for p, nm in names.items():
        if nm != p:
            vals += [_sumifs(idx[f"{p}.kwh"], row), _sumifs(idx[f"{p}.uah"], row),
                     _sumifs(idx[f"{p}.off"], row)]
        else:
            vals.append(_sumifs(idx[f"{p}.kwh"], row))
    vals += [_sumifs(idx["cons"], row), _sumifs(idx["buy"], row), _sumifs(idx["off_h"], row),
             f"=COUNTIFS('Дні'!$A:$A,\">=\"&$A{row},'Дні'!$A:$A,\"<\"&EDATE($A{row},1))"]
    return vals


def month_headers(names: dict) -> list[str]:
    h = ["Місяць", "Назва"]
    for p, nm in names.items():
        h += ([f"{nm}, кВт·год", f"{nm}, грн", f"{nm} з батарей, кВт·год"] if nm != p
              else [f"{p}, кВт·год"])
    return h + ["Станція (Deye), кВт·год", "Куплено з мережі, кВт·год", "Без світла, год", "Днів"]


def neighbour(names: dict) -> str | None:
    return next((p for p, nm in names.items() if nm != p and "сус" in nm.casefold()), None)


BILL_HEADERS = ["Місяць", "Назва", "День, кВт·год", "Ніч, кВт·год", "Разом, кВт·год",
                "До оплати, грн", "Оплачено, грн", "Дата оплати", "Залишок, грн"]


def bill_row(cols: list[list[str]], p: str, ym: str, row: int) -> list:
    """A–F and I; G (Оплачено) and H (Дата оплати) stay the owner's."""
    from app.core.energy_money import MONTHS_UA
    y, m = int(ym[:4]), int(ym[5:])
    idx = {k: col_letter(i) for i, (k, _) in enumerate(cols)}
    return [f"{y}-{m:02d}-01", f"{MONTHS_UA[m]} {y}", _sumifs(idx[f"{p}.day"], row),
            _sumifs(idx[f"{p}.night"], row), f"=C{row}+D{row}", _sumifs(idx[f"{p}.uah"], row)]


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


def _fmt_requests(sheet_ids: dict[str, int], cols: list[list[str]], names: dict) -> list[dict]:
    head_fmt = {"userEnteredFormat": {"textFormat": {"bold": True},
                                      "backgroundColor": {"red": 0.87, "green": 0.91, "blue": 0.94},
                                      "wrapStrategy": "WRAP", "verticalAlignment": "MIDDLE"}}
    reqs = []

    def rng(tab, c0, c1, r0=0, r1=None):
        g = {"sheetId": sheet_ids[tab], "startColumnIndex": c0, "endColumnIndex": c1,
             "startRowIndex": r0}
        if r1 is not None:
            g["endRowIndex"] = r1
        return g

    def num(tab, c0, c1, pattern, kind="NUMBER"):
        reqs.append({"repeatCell": {"range": rng(tab, c0, c1, 1),
                                    "cell": {"userEnteredFormat": {"numberFormat": {
                                        "type": kind, "pattern": pattern}}},
                                    "fields": "userEnteredFormat.numberFormat"}})

    def width(tab, c0, c1, px):
        reqs.append({"updateDimensionProperties": {
            "range": {"sheetId": sheet_ids[tab], "dimension": "COLUMNS",
                      "startIndex": c0, "endIndex": c1},
            "properties": {"pixelSize": px}, "fields": "pixelSize"}})

    ncols = {"Дні": len(cols), "Місяці": len(month_headers(names)),
             "Рахунок сусіда": len(BILL_HEADERS), "Тарифи": 2}
    for tab, n in ncols.items():
        reqs.append({"repeatCell": {"range": rng(tab, 0, n, 0, 1), "cell": head_fmt,
                                    "fields": "userEnteredFormat(textFormat,backgroundColor,"
                                              "wrapStrategy,verticalAlignment)"}})
        reqs.append({"updateDimensionProperties": {
            "range": {"sheetId": sheet_ids[tab], "dimension": "ROWS", "startIndex": 0, "endIndex": 1},
            "properties": {"pixelSize": 48}, "fields": "pixelSize"}})
    num("Дні", 0, 1, "dd.mm.yyyy", "DATE")
    num("Дні", 2, len(cols) - 2, "0.00")
    width("Дні", 0, 1, 90)
    width("Дні", 1, 2, 45)
    width("Дні", 2, len(cols), 105)
    num("Місяці", 0, 1, "mm.yyyy", "DATE")
    num("Місяці", 2, ncols["Місяці"] - 1, "#,##0.00")
    num("Місяці", ncols["Місяці"] - 1, ncols["Місяці"], "0")
    width("Місяці", 0, 2, 100)
    width("Місяці", 2, ncols["Місяці"], 115)
    num("Рахунок сусіда", 0, 1, "mm.yyyy", "DATE")
    num("Рахунок сусіда", 2, 7, "#,##0.00")
    num("Рахунок сусіда", 7, 8, "dd.mm.yyyy", "DATE")
    num("Рахунок сусіда", 8, 9, "#,##0.00")
    width("Рахунок сусіда", 0, 9, 110)
    reqs.append({"repeatCell": {"range": rng("Рахунок сусіда", 6, 8, 1),
                                "cell": {"userEnteredFormat": {"backgroundColor": {
                                    "red": 1, "green": 0.95, "blue": 0.8}}},
                                "fields": "userEnteredFormat.backgroundColor"}})
    width("Тарифи", 0, 1, 260)
    # chart sheet: kWh per day per named phase
    series = []
    for i, (k, _) in enumerate(cols):
        if k.endswith(".kwh") and names.get(k.split(".")[0]) != k.split(".")[0]:
            series.append({"series": {"sourceRange": {"sources": [rng("Дні", i, i + 1, 0, MAX_ROWS)]}},
                           "targetAxis": "LEFT_AXIS"})
    if series:
        reqs.append({"addChart": {"chart": {
            "spec": {"title": "Споживання по фазах, кВт·год/день",
                     "basicChart": {"chartType": "COLUMN", "stackedType": "STACKED",
                                    "legendPosition": "BOTTOM_LEGEND", "headerCount": 1,
                                    "axis": [{"position": "LEFT_AXIS", "title": "кВт·год"}],
                                    "domains": [{"domain": {"sourceRange": {
                                        "sources": [rng("Дні", 0, 1, 0, MAX_ROWS)]}}}],
                                    "series": series}},
            "position": {"newSheet": True}}}})
    return reqs


async def create(client: httpx.AsyncClient, token: str, names: dict) -> dict:
    """Make the spreadsheet with its tabs, headers, formats and the chart."""
    cols = columns(names)
    body = {"properties": {"title": TITLE, "locale": "en_GB", "timeZone": settings.tz_name},
            "sheets": [{"properties": {"title": t, "gridProperties": {
                "frozenRowCount": 1, "frozenColumnCount": 2 if t == "Дні" else 0}}}
                for t in TABS]}
    made = await _req(client, "POST", API, token, "create", json=body)
    sid = made["spreadsheetId"]
    sheet_ids = {s["properties"]["title"]: s["properties"]["sheetId"] for s in made["sheets"]}
    td, tn = settings.power_tariff_uah, settings.power_tariff_night_uah
    data = [
        {"range": "'Дні'!A1", "values": [[h for _, h in cols]]},
        {"range": "'Місяці'!A1", "values": [month_headers(names)]},
        {"range": "'Рахунок сусіда'!A1", "values": [BILL_HEADERS]},
        {"range": "'Тарифи'!A1", "values": [
            ["Параметр", "Значення"], ["День, грн/кВт·год", td], ["Ніч, грн/кВт·год", tn],
            ["Ніч з", f"{settings.power_night_from:02d}:00"],
            ["Ніч до", f"{settings.power_night_to:02d}:00"],
            ["Як рахується", "«грн» у «Дні» = день × ціна дня + ніч × ціна ночі на момент розрахунку"],
            ["Джерело", "Deye: навантаження кожної фази, звірене з добовим споживанням станції"],
            ["«Оплачено» і «Дата оплати»", "заповнюєш ти — бот ці колонки не чіпає"]]},
    ]
    await _req(client, "POST", f"{API}/{sid}/values:batchUpdate", token, "headers",
               json={"valueInputOption": "USER_ENTERED", "data": data})
    await _req(client, "POST", f"{API}/{sid}:batchUpdate", token, "format",
               json={"requests": _fmt_requests(sheet_ids, cols, names)})
    return {"id": sid, "url": made.get("spreadsheetUrl") or f"https://docs.google.com/spreadsheets/d/{sid}",
            "cols": cols, "sheet_ids": sheet_ids}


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
               names: dict) -> None:
    """Upsert day rows into «Дні» (sorted after appends) and add any new month
    rows to «Місяці» / «Рахунок сусіда» (formulas — they stay live)."""
    sid, cols, ids = sh["id"], sh["cols"], sh["sheet_ids"]
    have = await _dates_in(client, token, sid, "Дні")
    updates, appends = [], []
    for d, vals in rows:
        r = have.get(serial(d))
        if r:
            updates.append({"range": f"'Дні'!A{r}", "values": [vals]})
        else:
            appends.append(vals)
    if updates:
        await _req(client, "POST", f"{API}/{sid}/values:batchUpdate", token, "rows",
                   json={"valueInputOption": "USER_ENTERED", "data": updates})
    if appends:
        await _req(client, "POST", f"{API}/{sid}/values/'Дні'!A1:append", token, "append",
                   params={"valueInputOption": "USER_ENTERED", "insertDataOption": "INSERT_ROWS"},
                   json={"values": appends})
        await _req(client, "POST", f"{API}/{sid}:batchUpdate", token, "sort", json={"requests": [
            {"sortRange": {"range": {"sheetId": ids["Дні"], "startRowIndex": 1,
                                     "startColumnIndex": 0, "endColumnIndex": len(cols)},
                           "sortSpecs": [{"dimensionIndex": 0, "sortOrder": "ASCENDING"}]}}]})
    months = sorted({f"{d.year}-{d.month:02d}" for d, _ in rows} - set(sh.get("months", [])))
    if not months:
        return
    nb = neighbour(names)
    data = []
    for i, ym in enumerate(sorted(set(sh.get("months", [])) | set(months))):
        r = i + 2
        data.append({"range": f"'Місяці'!A{r}", "values": [month_row(cols, names, ym, r)]})
        if nb:
            data.append({"range": f"'Рахунок сусіда'!A{r}", "values": [bill_row(cols, nb, ym, r)]})
            data.append({"range": f"'Рахунок сусіда'!I{r}", "values": [[f"=F{r}-N(G{r})"]]})
    # rewrite all month rows in order (only formulas + labels; G/H untouched)
    await _req(client, "POST", f"{API}/{sid}/values:batchUpdate", token, "months",
               json={"valueInputOption": "USER_ENTERED", "data": data})
    sh["months"] = sorted(set(sh.get("months", [])) | set(months))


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


# ---------- flows ----------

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
        "Вкладки:\n• <b>Дні</b> — рядок за кожен день: кожна фаза день / ніч / разом / грн / з батарей / "
        "пік, станція, куплено з мережі, години без світла;\n"
        "• <b>Місяці</b> — підсумки формулами (оновлюються самі);\n"
        + (f"• <b>Рахунок сусіда</b> — до оплати за місяць; колонки «Оплачено» і «Дата оплати» "
           "заповнюєш ти, «Залишок» рахується сам;\n" if nb else "")
        + "• <b>Тарифи</b> і <b>графік</b> споживання по фазах.\n\n"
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
    sh = {"id": made["id"], "url": made["url"], "cols": made["cols"], "sheet_ids": made["sheet_ids"],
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
    rows = changed_rows(state, sh, now_ms)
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
    try:
        async with httpx.AsyncClient(timeout=40) as client:
            await push(client, access, sh, [(d, v) for d, v, _ in rows],
                       phases.labels().get(sh["station"], {}))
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
