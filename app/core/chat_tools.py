"""Tools the chat engine can call on its own (agentic bot, R5).

The model DECIDES what it needs and reaches for it — no more hardcoded
regex triggers deciding for it. READ-ONLY tools only: every executor passes
the deterministic policy (L0) before touching data; anything that WRITES
stays behind the existing preview-card flows. Tool output is DATA.

R6.1A tightened two things here:

- `wiki_save_answer` is GONE. It was the one tool that let the model write to
  long-term memory on its own initiative, and «save the answer you just
  assembled» is how partner credentials became a permanent, retrievable wiki
  page. A user-confirmed save flow comes back as R6.3.
- Every tool result is scanned before it is handed to the model. Tools read
  from places DAN.OS does not control — mailboxes, spreadsheets, chunks
  indexed before this round — so the last checkpoint before the model's
  context is here, not in the callers.
"""
import json
import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.policy import evaluate

logger = logging.getLogger(__name__)

TOOL_DEFS = [
    {"name": "wiki_index",
     "description": "Карта бази знань Данила: перелік сторінок (сутності — "
                    "партнери/люди/інструменти, концепції — процеси/правила, "
                    "архів відповідей). ПОЧИНАЙ з цього інструменту, коли "
                    "питання про його справи, партнерів, доступи чи домовленості "
                    "— щоб побачити, що взагалі відомо.",
     "input_schema": {"type": "object", "properties": {}, "required": []}},
    {"name": "wiki_page",
     "description": "Повна сторінка знань за назвою, слагом або будь-яким "
                    "аліасом (ТОКО / Toco UA / toco-tour.com.ua). Тут зібрані "
                    "факти: сервіс, посилання, логін, умови, реквізити, "
                    "контакти — з джерелами. Паролів і токенів тут немає.",
     "input_schema": {"type": "object", "properties": {
         "name": {"type": "string", "description": "назва/аліас/слаг"}},
         "required": ["name"]}},
    {"name": "search_knowledge",
     "description": "Пошук по СИРИХ документах (таблиці, файли Drive, транскрипти, "
                    "пересилки; семантика + точні збіги). Використовуй, коли у "
                    "вікі немає сторінки або треба знайти конкретний рядок/цитату "
                    "у документі.",
     "input_schema": {"type": "object", "properties": {
         "query": {"type": "string", "description": "запит у вільній формі"}},
         "required": ["query"]}},
    {"name": "get_calendar",
     "description": "Події з УСІХ підключених Google-календарів на N днів уперед.",
     "input_schema": {"type": "object", "properties": {
         "days": {"type": "integer", "minimum": 1, "maximum": 30, "default": 7}},
         "required": []}},
    {"name": "get_recent_mail",
     "description": "Останні листи з усіх Gmail-акаунтів (відправник, тема, "
                    "фрагмент). Використовуй на «що нового в пошті?».",
     "input_schema": {"type": "object", "properties": {
         "limit": {"type": "integer", "minimum": 1, "maximum": 15, "default": 8}},
         "required": []}},
    {"name": "search_mail",
     "description": "Знайти конкретний лист у Gmail за запитом (відправник, тема, "
                    "слова). Повертає повний текст найрелевантнішого листа.",
     "input_schema": {"type": "object", "properties": {
         "query": {"type": "string"}}, "required": ["query"]}},
    {"name": "get_tasks",
     "description": "Відкриті задачі Данила (з дедлайнами) і цілі/звички.",
     "input_schema": {"type": "object", "properties": {}, "required": []}},
    {"name": "travelon_pulse",
     "description": "Бізнес-пульс TravelON: нові заявки, заїзди на 7 днів, борги.",
     "input_schema": {"type": "object", "properties": {}, "required": []}},
    {"name": "travelon_order",
     "description": "Заявка TravelON за номером: статус, готель, дати, сума, "
                    "борг, СТРАХУВАННЯ (страховик, номер поліса, програма, "
                    "страхова сума, територія), поіменний склад туристів і "
                    "перелік документів заявки, які можна прочитати через "
                    "travelon_document.",
     "input_schema": {"type": "object", "properties": {
         "order_no": {"type": "string"}}, "required": ["order_no"]}},
    {"name": "travelon_stats",
     "description": "ЗВЕДЕНІ ЦИФРИ по НАШИХ заявках TravelON: скільки заявок, "
                    "ТУРИСТІВ і на яку суму за період, з фільтром по приймаючій "
                    "стороні (provider, напр. 'Gepard', 'Kalanit'), країні або "
                    "готелю, з групуванням. Використовуй на будь-яке «скільки», "
                    "«який обсяг», «топ приймаючих», «на яку суму», «частка». "
                    "Дані ДОБИРАЮТЬСЯ АВТОМАТИЧНО, якщо періоду ще немає в "
                    "кеші — можна питати про минулі місяці, не готуючи нічого "
                    "заздалегідь. Період за замовчуванням — від сьогодні "
                    "вперед. basis='check_in' рахує за датою заїзду (хто їде), "
                    "basis='created' — за датою створення заявки (коли "
                    "продали). Це наша система; кабінети постачальників не "
                    "опитуються.",
     "input_schema": {"type": "object", "properties": {
         "provider": {"type": "string", "description": "приймаюча сторона, частина назви"},
         "country": {"type": "string"},
         "hotel": {"type": "string"},
         "group_by": {"type": "string",
                      "enum": ["provider", "country", "hotel", "month", "status"]},
         "basis": {"type": "string", "enum": ["check_in", "created"]},
         "date_from": {"type": "string", "description": "ДД.ММ.РРРР"},
         "date_to": {"type": "string", "description": "ДД.ММ.РРРР"},
         "include_cancelled": {"type": "boolean",
                               "description": "true — усі статуси: анульовані, "
                                              "в роботі, непідтверджені; "
                                              "за замовчуванням лише підтверджені"}},
         "required": []}},
    {"name": "travelon_document",
     "description": "Текст документа заявки TravelON: 'insurance' — страховий "
                    "поліс з умовами покриття й порядком дій, 'voucher', "
                    "'confirmation', 'passenger', 'invoice', або назва "
                    "прикріпленого файлу. Використовуй, коли питання про УМОВИ "
                    "(що покриває страховка, як діяти при страховому випадку, "
                    "які документи зберегти) — не вигадуй умови з голови.",
     "input_schema": {"type": "object", "properties": {
         "order_no": {"type": "string"},
         "kind": {"type": "string"}}, "required": ["order_no", "kind"]}},
    {"name": "home_power",
     "description": "Світло й енергія вдома (станції Deye «Дом», «Баня»): чи є "
                    "мережа і з якого часу, заряд батарей, температура батарей "
                    "Дому, на скільки вистачить, сонце й споживання зараз, скільки "
                    "годин без світла сьогодні і за 7 днів. Використовуй на «чи є "
                    "світло», «скільки батареї», «яка температура батареї», «на "
                    "скільки вистачить», «скільки сьогодні не було світла».",
     "input_schema": {"type": "object", "properties": {}, "required": []}},
    {"name": "health_garmin",
     "description": "Здоров'я Данила з годинника Garmin fenix 7: сон (тривалість, "
                    "оцінка, фази, відбій/підйом), HRV і його коридор, пульс спокою, "
                    "Body Battery, стрес, кроки, Training Readiness по днях, плюс "
                    "навантаження дня (зустрічі, хвилини в календарі, заявки, "
                    "сповіщення); профіль атлета (вік, зріст, вага, VO2max, ПАНО), "
                    "статус тренованості й навантаження (ACWR), тренування з "
                    "пульсом і зонами, відповіді Данила тренеру (ціль, здоров'я), "
                    "медкартка (сигнали, останні аналізи, яка профілактика пора). "
                    "Використовуй на «як я спав», «який у мене стрес», «чи "
                    "відновився я», «як я тренувався», «що робити сьогодні», "
                    "«як сон залежить від зустрічей». days — скільки останніх днів "
                    "(1–90, за замовчуванням 7).",
     "input_schema": {"type": "object", "properties": {
         "days": {"type": "integer"}}, "required": []}},
    {"name": "money_mono",
     "description": "Гроші Данила з карток і банок monobank: витрати й "
                    "надходження за період у гривнях, по категоріях (продукти, "
                    "кафе й ресторани, таксі, подорожі, аптеки, підписки…), по "
                    "місцях, днях чи місяцях; окремі операції; баланси карток. "
                    "Використовуй на «скільки я витратив на ресторани в грудні», "
                    "«де найбільше витрат цього місяця», «скільки пішло на "
                    "Сільпо», «які були надходження», «який баланс». Перекази між "
                    "своїми рахунками не рахуються. Період за замовчуванням — "
                    "поточний місяць.",
     "input_schema": {"type": "object", "properties": {
         "date_from": {"type": "string", "description": "ДД.ММ.РРРР"},
         "date_to": {"type": "string", "description": "ДД.ММ.РРРР"},
         "category": {"type": "string",
                      "description": "категорія словами: ресторани, продукти, таксі, "
                                     "пальне, подорожі, аптеки, одяг, техніка, "
                                     "підписки, розваги, перекази, готівка…"},
         "merchant": {"type": "string", "description": "частина назви місця / отримувача"},
         "kind": {"type": "string", "enum": ["spend", "income", "all"]},
         "group_by": {"type": "string", "enum": ["category", "merchant", "day", "month"]},
         "limit": {"type": "integer", "description": "скільки операцій показати (0–100)"}},
         "required": []}},
]

_POLICY = {"wiki_index": "wiki.read", "wiki_page": "wiki.read",
           "search_knowledge": "note.read", "get_calendar": "calendar.read",
           "get_recent_mail": "gmail.read", "search_mail": "gmail.read",
           "get_tasks": "today.read", "travelon_pulse": "travelon.read",
           "travelon_order": "travelon.read",
           "travelon_document": "travelon.read",
           "travelon_stats": "travelon.read",
           "home_power": "power.read",
           "health_garmin": "health.read",
           "money_mono": "money.read"}

# §10: TravelON tools are a domain-scoped capability, not a general one. They
# are hidden from the model outside the travelon domain (tools_for_domain) AND
# refused at dispatch (run_tool) — two independent layers, so a stale or
# hallucinated tool_use cannot reach the TravelON network from personal/tech.
_TRAVELON_TOOLS = {"travelon_pulse", "travelon_order", "travelon_document",
                   "travelon_stats"}

_TRAVELON_WRONG_DOMAIN = {
    "error": "wrong_domain",
    "note": "Інструменти TravelON доступні лише в домені TravelON. Зараз "
            "активний інший домен — бізнес-дані звідси недоступні. Якщо треба "
            "пульс/заявки, хай Данило перемкне домен: /domain travelon."}


# R8.2: home power is PERSONAL — the mirror image of the TravelON gate.
_PERSONAL_TOOLS = {"home_power", "health_garmin", "money_mono"}
_PERSONAL_WRONG_DOMAIN = {
    "error": "wrong_domain",
    "note": "Дані про світло й енергію вдома доступні лише в особистому "
            "домені. Хай Данило перемкне: /domain personal (або просто /power)."}


def tools_for_domain(domain) -> list[dict]:
    """Tool definitions offered to the model for THIS domain.

    The model can only ask for a tool it was shown, so the TravelON business
    API is invisible in personal/tech — the definitions are simply absent from
    the list. Fail-closed: an unparseable domain gets the non-TravelON set.
    run_tool re-checks at dispatch regardless (defence in depth)."""
    from app.core.domains import Domain, DomainError, parse_domain
    try:
        active = parse_domain(domain)
    except DomainError:
        active = None
    if active is Domain.TRAVELON:
        return [t for t in TOOL_DEFS if t["name"] not in _PERSONAL_TOOLS]
    if active is Domain.PERSONAL:
        return [t for t in TOOL_DEFS if t["name"] not in _TRAVELON_TOOLS]
    return [t for t in TOOL_DEFS
            if t["name"] not in _TRAVELON_TOOLS | _PERSONAL_TOOLS]


async def _t_wiki_index(db, user_id, domain, args):
    from app.core import wiki
    return {"index": await wiki.render_index(db, user_id, domain)}


async def _t_wiki_page(db, user_id, domain, args):
    from app.core import wiki
    name = str(args.get("name", ""))[:120]
    page = await wiki.find_page(db, user_id, domain, name)
    if page is None:
        found = await wiki.search_pages(db, user_id, domain, name, limit=5)
        if not found:
            return {"found": False,
                    "note": "сторінки немає — спробуй search_knowledge по сирих документах"}
        if len(found) == 1:
            page = found[0]
        else:
            return {"found": False, "candidates": [
                {"title": p.title, "slug": p.slug, "summary": p.summary[:150]}
                for p in found]}
    return {"found": True, "page": wiki.page_text(page)[:6000]}


async def _t_search_knowledge(db, user_id, domain, args):
    from app.core import rag
    chunks = await rag.retrieve(db, user_id=user_id, domain=domain,
                                query=str(args.get("query", ""))[:300], k=8)
    if not chunks:
        return {"found": 0, "note": "нічого не знайдено в базі знань"}
    return {"found": len(chunks),
            "chunks": [{"source": c.title,
                        "date": c.created_at.strftime("%d.%m.%Y"),
                        "text": c.text[:700]} for c in chunks]}


async def _t_get_calendar(db, user_id, domain, args):
    from app.core.briefs import agenda_block
    days = min(max(int(args.get("days") or 7), 1), 30)
    block = await agenda_block(db, user_id, domain, days=days)
    return {"agenda": block or "Для цього домену не призначено Google-акаунтів "
                               "(/accounts)"}


async def _t_get_recent_mail(db, user_id, domain, args):
    from app.core import google_client
    limit = min(max(int(args.get("limit") or 8), 1), 15)
    accounts = await google_client.get_accounts(db, user_id, domain)
    if not accounts:
        return {"error": "Для цього домену не призначено жодного Google-акаунта "
                         "(/accounts)"}
    out, problems = [], []
    for cred in accounts:
        try:
            access = await google_client.access_for(db, cred)
            if not access:
                problems.append(f"{cred.account_email}: токен потребує "
                                "перепідключення (/connect_google)")
                continue
            for m in await google_client.gmail_recent(access, hours=48, limit=limit):
                out.append({**m, "account": cred.account_email})
        except google_client.GmailAccessError as e:
            problems.append(
                f"{cred.account_email}: Gmail API ВИМКНЕНИЙ у Cloud-проєкті — "
                "власнику треба увімкнути console.cloud.google.com/apis/library/"
                "gmail.googleapis.com" if e.api_disabled else
                f"{cred.account_email}: немає дозволу на Gmail — /connect_google "
                "з галочками пошти")
        except Exception:
            logger.exception("mail tool: %s failed", cred.account_email)
            problems.append(f"{cred.account_email}: тимчасова помилка")
    result = {"messages": out[:limit * 2]}
    if problems:
        result["problems"] = problems
    return result


async def _t_search_mail(db, user_id, domain, args):
    from app.core import google_client
    query = str(args.get("query", ""))[:200]
    accounts = await google_client.get_accounts(db, user_id, domain)
    if not accounts:
        return {"error": "Для цього домену не призначено жодного Google-акаунта "
                         "(/accounts)"}
    for cred in accounts:
        try:
            access = await google_client.access_for(db, cred)
            if not access:
                continue
            email = await google_client.gmail_find_message(access, query)
            if email:
                return {"account": cred.account_email, "from": email["from"],
                        "subject": email["subject"], "body": email["body"][:2000]}
        except Exception:
            logger.exception("search_mail: %s failed", cred.account_email)
    return {"found": False, "note": "лист не знайдено"}


async def _t_get_tasks(db, user_id, domain, args):
    from app.core import coach
    from app.models import Task
    tasks = (await db.execute(
        select(Task).where(Task.user_id == user_id, Task.domain == domain,
                           Task.status == "open")
        .order_by(Task.due_at.asc().nulls_last()).limit(20))).scalars().all()
    goals = await coach.list_goals(db, user_id, domain)
    habits = await coach.habits_overview(db, user_id, domain)
    return {"open_tasks": [{"title": t.title,
                            "due": t.due_at.isoformat() if t.due_at else None}
                           for t in tasks],
            "goals": [g.title for g in goals],
            "habits": [{"title": h["title"], "week": f"{h['week_count']}/{h['week_days']}"}
                       for h in habits]}


async def _t_travelon_pulse(db, user_id, domain, args):
    # Defence in depth: run_tool already refused this outside travelon, but the
    # network call itself lives behind the domain check too — zero TravelON
    # traffic in personal/tech even if this is reached directly.
    from app.core.domains import Domain
    if domain != Domain.TRAVELON:
        return dict(_TRAVELON_WRONG_DOMAIN)
    from app.core import travelon
    if not travelon.configured():
        return {"error": "TravelON не підключено"}
    data = await travelon.pulse_data(db)
    return data or {"error": "звіт тимчасово недоступний"}


async def _t_travelon_order(db, user_id, domain, args):
    from app.core.domains import Domain
    if domain != Domain.TRAVELON:
        return dict(_TRAVELON_WRONG_DOMAIN)
    from app.core import travelon
    if not travelon.configured():
        return {"error": "TravelON не підключено"}
    detail = await travelon.fetch_order_detail(str(args.get("order_no", "")).strip())
    if detail is None:
        return {"found": False}
    out = {"found": True, "card": travelon.order_card(detail.order)}
    if detail.insurance is not None:
        out["insurance"] = travelon.insurance_card(detail)
    if detail.tourists:
        out["tourists"] = [t.name for t in detail.tourists]
    # names of readable documents only — the URLs carry the full-access token
    # and must never reach the model (R6.1C).
    if detail.documents:
        out["documents"] = sorted({d.kind for d in detail.documents})
        out["attached"] = [d.title for d in detail.documents if d.kind == "attached"]
    return out


def _parse_day(raw: str):
    from datetime import datetime as _dt
    raw = (raw or "").strip()
    for fmt in ("%d.%m.%Y", "%Y-%m-%d", "%d.%m.%y"):
        try:
            return _dt.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


async def _t_travelon_stats(db, user_id, domain, args):
    from datetime import date as _date, timedelta as _td
    from app.core.domains import Domain
    if domain != Domain.TRAVELON:
        return dict(_TRAVELON_WRONG_DOMAIN)
    # NOTE: no configured() gate here — stats reads the LOCAL cache and needs
    # no token. Only topping the window up needs the network, and that failing
    # degrades the answer honestly instead of refusing it.
    from app.core import travelon
    today = _date.today()
    basis = str(args.get("basis", "") or "check_in")
    # Default window: from TODAY forward — «скільки заброньовано» is about who
    # is still coming. An explicit period overrides it, past or future.
    d_from = _parse_day(str(args.get("date_from", ""))) or today
    d_to = _parse_day(str(args.get("date_to", ""))) or (
        today + _td(days=travelon.SYNC_AHEAD_DAYS))
    if d_to < d_from:
        d_from, d_to = d_to, d_from
    # Fill whatever the window is missing, so an arbitrary question about an
    # arbitrary month just works instead of returning a caveat.
    filled = await travelon.ensure_window(db, user_id=user_id, date_from=d_from,
                                          date_to=d_to, basis=basis)
    if filled.get("truncated"):
        return {"found": False, "reason": "window_too_large",
                "note": filled.get("hint", "")}
    out = await travelon.stats(
        db, user_id=user_id, date_from=d_from, date_to=d_to, basis=basis,
        provider=str(args.get("provider", "")), country=str(args.get("country", "")),
        hotel=str(args.get("hotel", "")),
        group_by=str(args.get("group_by", "") or "provider"),
        include_cancelled=bool(args.get("include_cancelled")))
    # Say plainly whether the window is fully covered. An aggregate that does
    # not state its coverage invites a confident number over partial data.
    out["coverage"] = ("повне" if not filled.get("cannot_fetch")
                       else f"неповне: {filled['gaps']} днів не завантажено")
    if filled.get("fetched"):
        out["just_fetched_days"] = filled["fetched"]
    if filled.get("days_failed"):
        out["warning"] = (f"{filled['days_failed']} днів не вдалося прочитати — "
                          "цифри за ті дати можуть бути неповні.")
    if filled.get("cannot_fetch"):
        out["warning"] = (f"{filled['gaps']} днів періоду ще не завантажені, а "
                          "TravelON зараз недоступний — цифри неповні.")
    return out


async def _t_travelon_document(db, user_id, domain, args):
    from app.core.domains import Domain
    if domain != Domain.TRAVELON:
        return dict(_TRAVELON_WRONG_DOMAIN)
    from app.core import travelon
    if not travelon.configured():
        return {"error": "TravelON не підключено"}
    status, text = await travelon.fetch_document_text(
        str(args.get("order_no", "")).strip(), str(args.get("kind", "")).strip())
    if status != "ok":
        return {"found": False, "reason": status}
    # The text itself goes through run_tool's output scan like every other tool
    # result, so a document carrying a technical secret is withheld wholesale.
    return {"found": True, "chars": len(text), "text": text}


async def _t_home_power(db, user_id, domain, args):
    """Deterministic snapshot; the card text is what the owner sees pinned."""
    import re
    from datetime import datetime, timezone
    from app.core import deye_api, energy, power
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    state = await power.load(db)
    live = await deye_api.live() if deye_api.enabled() else {}
    try:   # R14.6: battery temperature (cached readings)
        await energy.with_temps(live)
    except Exception:
        pass
    stations = []
    for st in state.get("stations", {}).values():
        key = st["name"].casefold()
        lv = live.get(key)
        row = {"station": st["name"], "grid": "є" if st["status"] == "on" else "немає",
               "since": power._at(st["since_ms"], now_ms)}
        if lv is not None:
            cap = energy.battery_kwh().get(key)
            hrs = energy.runtime_hours(cap, lv.soc, lv.load_w, lv.pv_w) if cap else None
            row.update({"battery_soc": lv.soc,
                        "soc_estimated_from_voltage": energy.voltage_soc(key),
                        "runtime_hours": round(hrs, 1) if hrs else None,
                        "pv_kw": None if lv.pv_w is None else round(lv.pv_w / 1000, 2),
                        "load_kw": None if lv.load_w is None else round(lv.load_w / 1000, 2),
                        "inverter_online": lv.online,
                        "battery_temp_c": lv.bat_temp})
        stations.append(row)
    day_start = power._day_start_ms(now_ms)
    t_min, t_cnt = power.off_minutes(state, day_start, now_ms)
    w_min, w_cnt = power.off_minutes(state, day_start - 6 * power.DAY_MS, now_ms)
    card = re.sub(r"<[^>]+>", "", power.render_card(state, now_ms, live))
    return {"stations": stations, "card": card,
            "off_today_min": t_min, "outages_today": t_cnt,
            "off_7d_min": w_min, "outages_7d": w_cnt}


async def _t_health_garmin(db, user_id, domain, args):
    """R16: numbers only, newest last; plus the owner's own patterns."""
    from datetime import timedelta
    from app.core import garmin, health
    try:
        days = max(1, min(90, int(args.get("days") or 7)))
    except (TypeError, ValueError):
        days = 7
    today = garmin.today_local()
    rows = await health.rows_between(db, user_id, today - timedelta(days=days - 1), today)
    if not rows:
        from app.core import doctor
        return {"note": "Даних Garmin немає (не підключено або ще не синхронізовано). /garmin",
                "doctor": await doctor.for_tool(db, user_id)}
    cols = ("sleep_sec", "sleep_score", "deep_sec", "rem_sec", "bed_min", "wake_min",
            "hrv_night", "hrv_low", "hrv_high", "hrv_status", "readiness",
            "readiness_level", "rhr", "bb_wake", "bb_high", "bb_low", "stress_avg",
            "stress_high_min", "steps", "load_meetings", "load_meeting_min",
            "load_bookings", "load_alerts", "weight_kg", "vo2max", "load_acute",
            "load_chronic", "train_status", "spo2_avg", "spo2_low")
    span = await health.rows_between(db, user_id, today - timedelta(days=60), today)
    from app.core import fitness
    out = {"note": "sleep/HRV/readiness of a day = the night that ended that morning; "
                   "bed_min/wake_min = local minutes of day. Not a doctor: say "
                   "plainly when something needs one.",
           "days": [{"day": r.day.isoformat(),
                     **{c: v for c in cols if (v := getattr(r, c)) not in (None, "")}}
                    for r in rows],
           "patterns": [health.finding_line(f) for f in health.findings(span)[:5]],
           "fitness": await fitness.for_tool(db, user_id, days)}
    from app.core import doctor
    out["doctor"] = await doctor.for_tool(db, user_id)
    return _fit_health(out, _PAYLOAD_LIMITS["health_garmin"] - 300)


def _fit_health(out: dict, budget: int) -> dict:
    """Keep the nested health payload under budget instead of losing it all:
    oldest days go first, then older activities, then older owner notes."""
    def size():
        return len(json.dumps(out, ensure_ascii=False, default=str))
    f = out.get("fitness") or {}
    while size() > budget and len(out["days"]) > 7:
        out["days"] = out["days"][1:]
        out["days_trimmed"] = True
    while size() > budget and len(f.get("activities") or []) > 5:
        f["activities"] = f["activities"][1:]
    d = out.get("doctor") or {}
    while size() > budget and len(d.get("labs") or []) > 10:
        d["labs"] = d["labs"][:-5]
    while size() > budget and f.get("owner_notes"):
        f["owner_notes"] = f["owner_notes"][1:]
    return out


async def _t_money_mono(db, user_id, domain, args):
    """R19: monobank operations, personal only (gated in run_tool too)."""
    from app.core import money
    from app.core.domains import Domain
    if domain != Domain.PERSONAL:
        return dict(_PERSONAL_WRONG_DOMAIN)
    if not money.configured():
        return {"note": "monobank не підключено: потрібна змінна MONO_TOKEN у Railway. /money"}
    return fit_items(await money.query(db, user_id, args),
                     _PAYLOAD_LIMITS["money_mono"] - 300)


def fit_items(out: dict, budget: int) -> dict:
    """Keep a money result under budget by dropping the OLDEST operations
    (then the smallest groups) instead of losing the whole answer."""
    def size():
        return len(json.dumps(out, ensure_ascii=False, default=str))
    items = out.get("items") or []
    while items and size() > budget:
        items.pop()
        out["items_trimmed"] = True
    groups = out.get("groups") or []
    while len(groups) > 5 and size() > budget:
        groups.pop()
        out["groups_trimmed"] = True
    return out


_EXECUTORS = {"home_power": _t_home_power,
              "money_mono": _t_money_mono,
              "health_garmin": _t_health_garmin,
              "wiki_index": _t_wiki_index, "wiki_page": _t_wiki_page,
              "search_knowledge": _t_search_knowledge,
              "get_calendar": _t_get_calendar,
              "get_recent_mail": _t_get_recent_mail,
              "search_mail": _t_search_mail,
              "get_tasks": _t_get_tasks,
              "travelon_pulse": _t_travelon_pulse,
              "travelon_order": _t_travelon_order,
              "travelon_document": _t_travelon_document,
              "travelon_stats": _t_travelon_stats}


_REFUSED_ARGS = {"refused": True, "reason": "secret_in_arguments",
                 "note": "У запиті до інструмента був ключ/токен. Я його "
                         "нікуди не відправив. Скажи Данилу, що шукати за "
                         "секретом я не буду; значення не повторюй."}

_WITHHELD = {"withheld": True, "reason": "secret_detected",
             "note": "У знайденому фрагменті є пароль/токен/ключ. DAN.OS не "
                     "передає такі значення. Скажи Данилу, ЩО саме знайшлось "
                     "(сервіс, документ) і що доступ треба взяти в менеджері "
                     "паролів; значення не називай — ти його не бачив."}


# Tool output budget. Slicing the SERIALISED json (the old `[:8000]`) produced
# INVALID json for any oversized result — the model then got an unterminated
# string instead of data. Truncate the longest string FIELD instead, and keep
# the envelope a valid object no matter what. A policy document legitimately
# needs a bigger budget than a task list, hence the per-tool override.
_PAYLOAD_DEFAULT = 8000
_PAYLOAD_LIMITS = {"travelon_document": 24000, "health_garmin": 24000,
                   "money_mono": 16000}


def _payload(result, limit: int) -> str:
    dumped = json.dumps(result, ensure_ascii=False, default=str)
    if len(dumped) <= limit:
        return dumped
    if isinstance(result, dict):
        keys = [k for k, v in result.items() if isinstance(v, str)]
        if keys:
            big = max(keys, key=lambda k: len(result[k]))
            room = len(result[big]) - (len(dumped) - limit) - 64
            trimmed = {**result, big: result[big][:max(0, room)] + " […]",
                       "truncated": True}
            dumped = json.dumps(trimmed, ensure_ascii=False, default=str)
            if len(dumped) <= limit:
                return dumped
    return json.dumps({"error": "result_too_large", "truncated": True},
                      ensure_ascii=False)


async def run_tool(db: AsyncSession, user_id: int, domain, name: str,
                   args: dict) -> str:
    """Execute one read-tool under policy, in a fixed domain; ALWAYS returns a
    JSON string.

    `domain` is the server-side active-domain snapshot for this request — never
    a value the model chose (it is not in any tool's input schema). It scopes
    every data lookup the tool makes, so the model cannot read another domain
    by naming a tool.

    The last checkpoint before the model's context: whatever a tool dug up —
    a mailbox thread, a spreadsheet row, a chunk indexed before R6.1A — is
    scanned here. A blocked result is replaced wholesale, not redacted in
    place, because a partial redaction still leaks structure.
    """
    from app.core import security
    from app.core.domains import Domain, DomainError, parse_domain
    action = _POLICY.get(name)
    if action is None or not evaluate(action).allowed:
        return json.dumps({"error": f"інструмент {name} не дозволено"},
                          ensure_ascii=False)
    # Fail-closed on the domain itself: the snapshot must be valid before any
    # data tool runs. An unparseable domain is a server bug, never the model's
    # doing — refuse rather than let a lookup default to the wrong scope.
    try:
        active = parse_domain(domain)
    except DomainError:
        logger.error("run_tool: invalid domain %r for tool %s", domain, name)
        return json.dumps({"error": "внутрішня помилка домену"},
                          ensure_ascii=False)
    # §10: TravelON tools are domain-gated. Refuse BEFORE the executor so there
    # is zero TravelON network activity outside the travelon domain, even if a
    # stale/replayed tool_use for one arrives here.
    if name in _TRAVELON_TOOLS and active is not Domain.TRAVELON:
        logger.info("tool %s: refused, active domain is not travelon", name)
        return json.dumps(_TRAVELON_WRONG_DOMAIN, ensure_ascii=False)
    if name in _PERSONAL_TOOLS and active is not Domain.PERSONAL:
        logger.info("tool %s: refused, active domain is not personal", name)
        return json.dumps(_PERSONAL_WRONG_DOMAIN, ensure_ascii=False)
    # R6.1A.1: ARGUMENTS are provider input. A search query, a mail query or a
    # page name goes straight out to Gmail / Calendar / the embedder, so it is
    # scanned before the executor runs — not only on the way back.
    arg_scan = security.scan_envelope(args or {})
    if arg_scan.blocked:
        logger.info("tool %s: refused, arguments carry a blocked secret", name)
        await security.record_finding(db, user_id=user_id,
                                      resource_type="tool_args",
                                      resource_id=name, result=arg_scan)
        await security.audit_blocked(db, user_id=user_id,
                                     action="tool.args_refused",
                                     resource_type="tool", resource_id=name,
                                     result=arg_scan)
        await db.commit()
        return json.dumps(_REFUSED_ARGS, ensure_ascii=False)
    try:
        result = await _EXECUTORS[name](db, user_id, active, args or {})
    except Exception:
        logger.exception("tool %s failed", name)
        result = {"error": "інструмент тимчасово не спрацював"}
    payload = _payload(result, _PAYLOAD_LIMITS.get(name, _PAYLOAD_DEFAULT))
    scan = security.scan(payload)
    if scan.blocked:
        logger.info("tool %s: output withheld by secret scan (categories=%s)",
                    name, ",".join(str(c) for c in scan.categories))
        await security.record_finding(db, user_id=user_id,
                                      resource_type="tool_output",
                                      resource_id=name, result=scan)
        await security.audit_blocked(db, user_id=user_id,
                                     action="tool.output_withheld",
                                     resource_type="tool", resource_id=name,
                                     result=scan)
        await db.commit()
        return json.dumps(_WITHHELD, ensure_ascii=False)
    return payload
