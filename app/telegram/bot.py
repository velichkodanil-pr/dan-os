"""Telegram adapter: thin handlers that call the orchestrator. No business logic.

Round 1: text/voice note -> preview card (✅/✏️/❌) -> task -> Today -> reminder.
Non-owners get silence everywhere.
"""
import asyncio
import logging
import re
import uuid

import httpx
from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, WebAppInfo,
)

from app import db as database
from app.config import APP_RELEASE, settings
from app.core import briefs, english, google_client
from app.core.domains import (
    ALLOWED_DOMAINS, DESCRIPTIONS, Domain, get_active_domain,
    label as domain_label, parse_domain, set_active_domain)
from app.core.orchestrator import Orchestrator
from app.core.policy import PolicyDenied
from app.core.transcription import TranscriptionError, get_transcriber
from app.models import EnglishProfile
from app.telegram.cards import proposal_card, task_created_card, today_card
from app.telegram.safe_send import send_html

logger = logging.getLogger(__name__)
router = Router()
orch = Orchestrator()

bot_instance = None  # set by app.main after Bot creation (used by scheduler rituals)


def _memory_kb(item_id) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Запам'ятати", callback_data=f"mo:{item_id}"),
        InlineKeyboardButton(text="❌ Відкинути", callback_data=f"mx:{item_id}"),
    ]])


async def _active_domain(user_id: int) -> Domain:
    """The server-side active domain for a Telegram request (its own session)."""
    async with database.session() as db:
        return await get_active_domain(db, user_id)


async def send_brief(user_id: int) -> None:
    """Morning brief (/brief and the 07:30 ritual). A cross-domain ritual built
    from SEPARATE per-domain sections with explicit headers (§14); empty
    domains are skipped."""
    sections = [briefs.brief_date_header()]
    try:   # R16: last night from the Garmin, if it has synced already
        from app.core import health
        card = await health.card_for_brief(user_id)
        if card:
            sections.append("\n🏠 <b>Особисте</b> · " + card)
    except Exception:
        logger.exception("brief: health card failed")
    try:   # R19: monobank — yesterday, month to date, budget, balances
        from app.core import money
        if money.configured():
            async with database.session() as db:
                block = await money.brief_block(db, user_id)
            if block:
                sections.append("\n🏠 <b>Особисте</b> · " + block)
    except Exception:
        logger.exception("brief: money block failed")
    for dom in Domain:
        async with database.session() as db:
            today_data = await orch.today(db, user_id=user_id, domain=dom)
            section = await briefs.morning_brief(db, user_id, dom, today_data)
        if section:
            sections.append(section)
    if len(sections) == 1:
        sections.append("\nСьогодні нічого термінового — усі домени спокійні ✅")
    await send_html(bot_instance, user_id, "\n".join(sections))


async def send_checkin(user_id: int) -> None:
    """Evening check-in: per-domain summary + habits + memory-candidate review."""
    from app.core import coach
    summaries, all_undone, all_candidates = [], [], []
    for dom in Domain:
        async with database.session() as db:
            summary = await briefs.evening_summary(db, user_id, dom)
            candidates = await briefs.pending_candidates(db, user_id, dom)
            habits = await coach.habits_overview(db, user_id, dom)
        if summary:
            summaries.append(summary)
        all_undone += [(dom, h) for h in habits if not h["done_today"]]
        all_candidates += [(dom, c) for c in candidates]
    head = "🌙 <b>Вечірній підсумок</b>"
    await send_html(
        bot_instance, user_id, head + ("\n" + "\n".join(summaries) if summaries
                                       else "\nСьогодні порожньо."))
    if all_undone:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text=f"☑️ {domain_label(dom)}: {h['title'][:22]}",
                callback_data=f"hb:{h['id']}")]
            for dom, h in all_undone[:8]])
        await bot_instance.send_message(
            user_id, "🏃 <b>Звички сьогодні</b> — що з цього зроблено? "
            "Тисни, щоб позначити:", reply_markup=kb)
    if all_candidates:
        await bot_instance.send_message(
            user_id, f"🧠 Розберемо пам'ять — кандидатів: {len(all_candidates)}")
        for dom, item in all_candidates:
            await send_html(
                bot_instance, user_id,
                f"🧠 [{domain_label(dom)}] {briefs.h(item.content)}",
                reply_markup=_memory_kb(item.id))


async def send_digest(user_id: int) -> None:
    """Mail digest ritual — one labeled block per domain (§14), silent when
    every inbox is quiet."""
    from app.core.digest import build_digest
    blocks = []
    for dom in Domain:
        async with database.session() as db:
            text = await build_digest(db, user_id, dom)
        if text:
            blocks.append(text)
    if blocks:
        await send_html(bot_instance, user_id, "\n\n".join(blocks))


async def send_weekly(user_id: int) -> None:
    """Sunday coverage report — one labeled section per domain (§14)."""
    from app.core.reports import weekly_coverage_report
    sections = ["📊 <b>Тижневий звіт DAN.OS</b>"]
    for dom in Domain:
        async with database.session() as db:
            section = await weekly_coverage_report(db, user_id, dom)
        if section:
            sections.append(section)
    try:   # R16: the week of health against the week of work
        from app.core import health
        async with database.session() as db:
            block = await health.weekly_section(db, user_id)
        if block:
            sections.append(block)
    except Exception:
        logger.exception("weekly: health section failed")
    if len(sections) == 1:
        sections.append("\nЦього тижня активності по доменах не було.")
    await send_html(bot_instance, user_id, "\n".join(sections))


async def _sync_travelon_cache(user_id: int, ahead: int | None = None) -> dict:
    """Refresh the local order cache (R6.1D). Business data, so it is written
    with domain='travelon' and only ever read back in that domain."""
    from datetime import date, timedelta
    from app.core import travelon
    if not travelon.configured():
        return {"status": "not_configured"}
    today = date.today()
    async with database.session() as db:
        return await travelon.sync_orders(
            db, user_id=user_id,
            date_from=today - timedelta(days=travelon.SYNC_BACK_DAYS),
            date_to=today + timedelta(days=ahead or travelon.SYNC_AHEAD_DAYS))


async def run_travelon_sync(user_id: int) -> None:
    """Nightly ritual: warm the cache. Stays silent unless it actually fails —
    a healthy background job should not send a message every night."""
    try:
        r = await _sync_travelon_cache(user_id)
        if r.get("days_failed"):
            await bot_instance.send_message(
                user_id, f"🗃 Синхронізація заявок: {r['orders']} шт, але "
                f"{r['days_failed']} днів не вдалося прочитати — цифри за ті "
                "дати можуть бути неповні.")
    except Exception:
        logger.exception("travelon cache sync failed")
        try:
            await bot_instance.send_message(
                user_id, "🗃 Нічна синхронізація заявок TravelON впала. "
                "Цифри у зведеннях застаріють — запусти /travelon_sync.")
        except Exception:
            pass


async def send_debt_alert(user_id: int) -> None:
    """Daily TravelON alert: tomorrow's check-ins with unpaid balance.
    Stays silent when there is nothing to flag."""
    from app.core import travelon
    text = await travelon.debt_alert_text()
    if text:
        await send_html(bot_instance, user_id, text)


async def send_bookings_digest(user_id: int, slot: str | None = None) -> None:
    """R8.1 ritual: TravelON orders since the previous digest slot, plus the
    day so far — instead of ~40 «бронювання готове» e-mails. Deterministic,
    no LLM. `slot` = the scheduled time («15:00»); the window ends there even
    if the tick fires a little later."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from app.core import bookings
    now = datetime.now(ZoneInfo(settings.tz_name)).replace(second=0, microsecond=0)
    end = now
    if slot:
        hh, mm = (int(x) for x in slot.split(":"))
        end = now.replace(hour=hh, minute=mm)
        if end > now:          # cannot happen from the scheduler; be safe
            end = now
    start, day_start = bookings.slot_window(end, settings.bookings_digest_times)
    async with database.session() as db:
        text = await bookings.digest_text(
            start, end, title=bookings.window_title(start, end), db=db,
            day_start=day_start)
    if text:
        await send_html(bot_instance, user_id, text)


async def send_bookings_alerts(user_id: int) -> None:
    """R8.1 interval job: only the orders worth a look (big amount, big group,
    big cancellation; the rest is in the digest — R20). Silent when there is
    nothing — and between 22:00 and 08:00. A failed send marks nothing as
    announced: the next poll offers the same orders again."""
    from app.core import attention, bookings

    async def deliver(text: str) -> None:
        await send_html(bot_instance, user_id, text)
        _, rest = attention.first_line(text)   # watch title = the first order
        item, _, more = rest.partition("\n")
        await attention.emit("travelon.bookings", "🔔 " + item.lstrip("• ").strip(),
                             more, home=True)
    async with database.session() as db:
        await bookings.poll_alerts(db, deliver=deliver)


async def send_english_nudge(user_id: int) -> None:
    """Evening English nudge. Silent when the day is already done, and silent
    when there is no profile yet — a reminder for a habit he never started is
    an advertisement, not a reminder.

    Deliberately domain-blind: the nudge only says «сьогодні ще не займався»
    and opens /english, which enforces the personal-domain boundary itself.
    Nothing about his learning data leaves this message."""
    async with database.session() as db:
        prof = await db.get(EnglishProfile, user_id)
        if prof is None or prof.last_session_on == english.today_local():
            return
        st = await english.stats(db, user_id, english.today_local())
        wk = english.week_for(prof.week)
    streak = (f"🔥 серія {prof.streak} дн. — не рви" if prof.streak
              else "Почни серію сьогодні")
    await bot_instance.send_message(
        user_id,
        f"🇬🇧 <b>{english.DEFAULT_MINUTES} хвилин англійської?</b>\n"
        f"{streak}. На сьогодні: {st['due']} повторень · тиждень {prof.week} — "
        f"{wk.title}.\n\n/english",
        )


class _PowerSender:
    """Telegram side of the R8 power card (adapter only — logic is in core)."""

    def __init__(self, chat_id: int):
        self.chat_id = chat_id
        self.owner_id = int(settings.owner_telegram_id)

    async def send(self, text: str, silent: bool = True,
                   kind: str | None = None) -> int:
        event = kind or (None if silent else "power.alert")
        if event is None:                    # the card, a report: caller's retry
            msg = await send_html(bot_instance, self.chat_id, text,
                                  disable_notification=silent)
            return msg.message_id
        # R16: offered to the attention bus — the pager decides about the wrist.
        return await _post_and_offer(self.chat_id, text, silent, event)

    async def edit(self, message_id: int, text: str) -> bool:
        try:
            await bot_instance.edit_message_text(text, chat_id=self.chat_id,
                                                 message_id=message_id)
            return True
        except Exception as e:  # aiogram TelegramBadRequest
            if "not modified" in str(e):
                return True
            logger.info("power card edit failed (%s) — will repost", type(e).__name__)
            return False

    async def pin(self, message_id: int) -> None:
        await bot_instance.pin_chat_message(self.chat_id, message_id,
                                            disable_notification=True)

    async def retire(self, chat_id: int, message_id: int) -> None:
        """The card moved: unpin the old one and say where it went."""
        try:
            await bot_instance.unpin_chat_message(chat_id, message_id=message_id)
        except Exception:
            pass
        await bot_instance.edit_message_text(
            "⚡ Дашборд інвертора переїхав у групу.", chat_id=chat_id, message_id=message_id)


POWER_CHAT_KEY = "power_chat_id"
_power_chat_cache: dict = {"id": None}


async def _power_chat(db) -> int:
    """Where the power card and its pushes go (R11): a chat chosen with
    /power_here, else POWER_CHAT_ID (a group; «1166533» is tried as -1166533
    and -1001166533 and the one the bot can see is kept), else the owner."""
    from app.models import AppState
    if _power_chat_cache["id"] is not None:
        return _power_chat_cache["id"]
    row = await db.get(AppState, POWER_CHAT_KEY)
    if row is not None and row.value.lstrip("-").isdigit():
        _power_chat_cache["id"] = int(row.value)
        return _power_chat_cache["id"]
    raw = (settings.power_chat_id or "").strip()
    import time as _time
    if _power_chat_cache.get("retry_at", 0) > _time.monotonic():
        return int(settings.owner_telegram_id)
    if raw.lstrip("-").isdigit():
        digits = raw.lstrip("-")
        candidates = [int(raw)] if raw.startswith("-") else [-int(digits), int(f"-100{digits}")]
        for cid in candidates:
            try:
                await bot_instance.get_chat(cid)
            except Exception as e:
                logger.info("power chat %s not reachable (%s)", cid, type(e).__name__)
                continue
            db.add(AppState(key=POWER_CHAT_KEY, value=str(cid)) if row is None else row)
            if row is not None:
                row.value = str(cid)
            await db.commit()
            logger.info("power: dashboard chat resolved to %s", cid)
            _power_chat_cache["id"] = cid
            return cid
        _power_chat_cache["retry_at"] = _time.monotonic() + 3600   # ask again in an hour
        logger.warning("power: POWER_CHAT_ID %s not reachable — dashboard stays in the "
                       "private chat; send /power_here in the group", raw)
    return int(settings.owner_telegram_id)


async def run_power(force: bool = False) -> None:
    """Scheduler hook (every 30 s; core throttles to POWER_POLL_SECONDS)."""
    if bot_instance is None or not settings.owner_telegram_id:
        return
    from app.core import power
    async with database.session() as db:
        chat = await _power_chat(db)
        await power.tick(db, _PowerSender(chat), force=force)


async def run_health() -> None:
    """R16 scheduler hook: Garmin sync + the morning card (core throttles)."""
    if bot_instance is None or not settings.owner_telegram_id:
        return
    from app.core import health
    owner = int(settings.owner_telegram_id)

    async def _card(text: str) -> None:
        await send_html(bot_instance, owner, text, disable_notification=True)
    await health.tick(owner, _card)

    from app.core import doctor, trainer       # R17b/c: notes, plan, warnings, month

    async def _month(text: str) -> None:
        await send_html(bot_instance, owner, text, disable_notification=True)
    await doctor.tick(owner, _month)

    async def _coach(text: str, token: str | None) -> None:
        await send_html(bot_instance, owner, text, disable_notification=token is None,
                        reply_markup=_wp_kb(token) if token else None)
    await trainer.tick(owner, _coach)


async def notify_power(text: str, loud: bool = False) -> None:
    """R12: push to the power dashboard chat (Ajax events and the like)."""
    if bot_instance is None or not settings.owner_telegram_id:
        return
    async with database.session() as db:
        chat = await _power_chat(db)
    kind = ("ajax.alarm" if text.lstrip().startswith("🚨")
            else "ajax.event" if loud else "ajax.info")
    await _post_and_offer(chat, text, not loud, kind)


async def _post_and_offer(chat_id: int, html: str, silent: bool, kind: str) -> int:
    """R16: a producer's own (home) message, then the attention bus, which
    pages only what its level says. R20: producers mark an event as told
    before this call, so a failed post must not lose it — the bus takes the
    message over and retries. Returns the message id (0 when it was not sent)."""
    from app.core import attention
    mid = 0
    try:
        mid = (await send_html(bot_instance, chat_id, html,
                               disable_notification=silent)).message_id
    except Exception as e:
        logger.warning("%s not posted (%s) — handed to the bus", kind, type(e).__name__)
    await attention.offer(kind, html, delivered=bool(mid))
    return mid


@router.message(Command("ajax_setup"))
async def cmd_ajax_setup(message: Message) -> None:
    """R12: what to type into the Ajax app (private chat only; the message
    with the key deletes itself after 10 minutes)."""
    if not _is_owner(message):
        return
    if message.chat.type != "private":
        await message.answer("Налаштування Ajax показую лише в особистому чаті з ботом.")
        return
    import asyncio
    import os
    import socket
    from app.core import ajax_sia
    host = os.environ.get("RAILWAY_TCP_PROXY_DOMAIN", "")
    port = os.environ.get("RAILWAY_TCP_PROXY_PORT", "")
    if not settings.sia_port or not host or not port:
        await message.answer("Приймач Ajax ще не відкритий назовні (немає TCP-проксі Railway).")
        return
    ip = "—"
    try:   # public DNS: Railway's internal resolver may answer with a private address
        import httpx
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get("https://dns.google/resolve", params={"name": host, "type": "A"})
        ip = next((a["data"] for a in r.json().get("Answer", []) if a.get("type") == 1), "—")
    except Exception:
        pass
    if ip == "—":
        try:
            ip = socket.gethostbyname(host)
        except OSError:
            pass
    async with database.session() as db:
        cred = await ajax_sia.credentials(db, create=True)
    if cred is None:
        await message.answer("Не вдалося прочитати ключ Ajax (змінився CRED_KEY?).")
        return
    text = ("🛡 <b>Ajax → DAN.OS</b>: застосунок Ajax → хаб → Налаштування → "
            "Пульти охорони (Monitoring station) → <b>SIA DC-09 / SIA-DCS</b>\n"
            f"• Основна IP-адреса: <code>{ip}</code> (або домен <code>{host}</code>)\n"
            f"• Порт: <code>{port}</code>\n"
            "• «Одна IP-адреса для всіх каналів»: увімкнено · «Підключатися на вимогу»: увімкнути\n"
            f"• Номер об'єкта (Account ID): <code>{cred['account']}</code>\n"
            f"• Шифрування: увімкнути · ключ (32 HEX): <code>{cred['key']}</code>\n"
            "• Періодичне тестування (ping): 5 хв\n"
            "Шлях: простір → ⚙️ → Охоронні компанії → Пульт охорони. Хаб має бути "
            "знятий з охорони, а ти — адміністратором.\n"
            "Збережи — перше повідомлення від хаба прийде в чат дашборда.\n"
            "<i>Це повідомлення зникне через 10 хв.</i>")
    sent = await send_html(bot_instance, message.chat.id, text)

    async def _forget() -> None:
        await asyncio.sleep(600)
        try:
            await bot_instance.delete_message(message.chat.id, sent.message_id)
        except Exception:
            pass
    asyncio.create_task(_forget())


@router.message(Command("pager_here"))
async def cmd_pager_here(message: Message) -> None:
    """R16: this chat becomes the pager — the ONE DAN.OS chat left unmuted on
    the phone, so only what the attention bus pages reaches the Garmin."""
    if not _is_owner(message):
        return
    from app.core import attention
    from app.models import AppState
    async with database.session() as db:
        row = await db.get(AppState, attention.PAGER_KEY)
        if row is None:
            db.add(AppState(key=attention.PAGER_KEY, value=str(message.chat.id)))
        else:
            row.value = str(message.chat.id)
        await db.commit()
    await message.answer(
        "⌚ Цей чат тепер пейджер: сюди приходять лише 🚨 критичні й ⚠️ важливі "
        "сповіщення.\n\nЩоб на годиннику було тільки це:\n"
        "1. У Telegram вимкни звук (Mute) для особистого чату з ботом і групи ⚡ Дім.\n"
        "2. Цей чат лиши зі звуком; на Android: утримуй чат → «Пріоритетна розмова», "
        "щоб 🚨 проходили крізь «Не турбувати».\n"
        "3. Garmin Connect → пристрій → Сповіщення → Telegram увімкнено.\n"
        "Перевірка: /alerts test")


@router.message(Command("alerts"))
async def cmd_alerts(message: Message) -> None:
    """R16: the attention bus — counts, levels, quiet hours; set / reset / test."""
    if not _is_owner(message):
        return
    from app.core import attention
    args = (message.text or "").split()[1:]
    sub = args[0].lower() if args else ""
    if sub == "test":
        st = await attention.emit("test", "🧪 Перевірка пейджера DAN.OS",
                                  "Якщо годинник завібрував — екосистема працює.",
                                  level=attention.P1)
        await message.answer({"sent": "Надіслав у пейджер — годинник має завібрувати.",
                              "held": "Зараз тиха година — тест прийде, коли вона скінчиться.",
                              }.get(st, f"Статус: {st}"))
        return
    if sub == "reset":
        await attention.reset()
        await message.answer("Рівні й паузи скинуто до стандартних.")
        return
    if sub == "quiet" and len(args) > 1:
        ok = await attention.set_quiet(args[1])
        await message.answer("🌙 Тиху годину оновлено." if ok else
                             "Формат: /alerts quiet 23:00-07:30 (або off)")
        return
    if sub == "set" and len(args) > 2 and args[2] in ("0", "1", "2", "3"):
        if args[1] not in attention.KINDS:
            await message.answer("Невідомий тип. Список — /alerts")
            return
        await attention.set_level(args[1], int(args[2]))
        await message.answer(f"✏️ {args[1]} → рівень {args[2]} "
                             f"({attention.LEVEL_NAME[int(args[2])]}).")
        return
    await send_html(bot_instance, message.chat.id, await attention.status_text())


async def _at_callback(cb: CallbackQuery, parts: list[str]) -> None:
    from app.core import attention
    try:
        op, ev_id = parts[1], int(parts[2])
    except (IndexError, ValueError):
        await cb.answer("Невідома дія")
        return
    if op == "ack":
        kind = await attention.ack(ev_id)
        await cb.answer("✅ Прийнято" if kind else "Подію не знайдено")
    elif op == "down":
        res = await attention.quieter(ev_id)
        if res:
            kind, lvl = res
            await cb.answer(f"🔕 {kind}: тепер {attention.LEVEL_NAME[lvl]}", show_alert=True)
        else:
            await cb.answer("Подію не знайдено")
    elif op == "snz":
        res = await attention.snooze(ev_id)
        await cb.answer(f"⏸ {res[0]}: тиша на 24 год" if res else "Подію не знайдено",
                        show_alert=bool(res))
    else:
        await cb.answer("Невідома дія")
        return
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass


@router.message(Command("money"))
async def cmd_money(message: Message) -> None:
    """R19: monobank — overview; «/money ops», «/money sync», «/money budget N»."""
    if not _is_owner(message):
        return
    from app.core import money
    args = (message.text or "").split(maxsplit=2)[1:]
    if not money.configured():
        await message.answer(
            "💳 monobank не підключено. Візьми токен на api.monobank.ua (вхід через "
            "QR у застосунку mono) і сам встав його в Railway → dan-os → Variables "
            "як MONO_TOKEN. У чат токен не надсилай. Далі все підтягнеться саме: "
            "вебхук, історія за 90 днів, бриф, сповіщення на годинник.")
        return
    owner = message.from_user.id
    sub = args[0].lower() if args else ""
    async with database.session() as db:
        if sub == "ops":
            n = int(args[1]) if len(args) > 1 and args[1].isdigit() else 20
            await send_html(bot_instance, message.chat.id,
                            await money.ops_text(db, owner, max(1, min(50, n))))
            return
        if sub == "sync":
            await money.resync(db)
            await message.answer("⏳ Перечитаю останні 3 дні й баланс — monobank дає "
                                 "один запит на хвилину, тож кілька хвилин.")
            return
        if sub == "budget":
            val = await money.set_budget(db, args[1] if len(args) > 1 else "")
            if val is None:
                await message.answer("Формат: /money budget 60000 (гривень на місяць) "
                                     "або /money budget off")
            else:
                await message.answer(f"✅ Бюджет місяця: {val} ₴" if val else
                                     "✅ Бюджет вимкнено")
            return
        await send_html(bot_instance, message.chat.id,
                        await money.overview_text(db, owner))


@router.message(Command("garmin"))
async def cmd_garmin(message: Message) -> None:
    """R16: Garmin connection status; «/garmin sync» pulls now."""
    if not _is_owner(message):
        return
    from datetime import datetime as _dt
    from app.core import garmin, health
    from app.models import HealthDaily
    from sqlalchemy import func, select
    args = (message.text or "").split()[1:]
    if not garmin.configured():
        await message.answer(
            "⌚ Garmin не підключено. У Railway (сервіс dan-os) задай змінні "
            "GARMIN_EMAIL і GARMIN_PASSWORD — або GARMIN_TOKENS з "
            "scripts/garmin_tokens.py, якщо Garmin не пускає вхід із сервера.")
        return
    if args and args[0] == "sync":
        await message.answer("⏳ Тягну останні 2 дні з Garmin…")
        try:
            async with database.session() as db:
                today = garmin.today_local()
                from datetime import timedelta
                days = [today - timedelta(days=1), today]
                n = await garmin.sync(db, message.from_user.id, days)
                await health.fill_workload(db, message.from_user.id, days)
                st = await garmin.load_state(db)
                st.pop("last_error", None)
                await garmin.save_state(db, st)
            await message.answer(f"✅ Синхронізовано днів: {n}.")
        except garmin.GarminUnavailable as e:
            await message.answer(health.GARMIN_REASON.get(str(e)) or
                                 f"Garmin не пускає ({str(e)[:40]}).")
        except Exception as e:
            await message.answer(f"Не вдалося ({type(e).__name__}). Деталі в логах.")
        return
    async with database.session() as db:
        st = await garmin.load_state(db)
        n, first, last = (await db.execute(select(
            func.count(), func.min(HealthDaily.day), func.max(HealthDaily.day)).where(
            HealthDaily.user_id == message.from_user.id,
            HealthDaily.sleep_sec.isnot(None)))).one()
    lines = ["⌚ <b>Garmin</b>"]
    if garmin.mfa_pending():
        lines.append("🔐 Чекаю код: /garmin_code 123456")
    if st.get("last_error"):
        lines.append(f"⚠️ Остання помилка: {briefs.h(st['last_error'])}")
    if st.get("last_ok"):
        when = _dt.fromisoformat(st["last_ok"]).astimezone(health.tz()).strftime("%d.%m %H:%M")
        lines.append(f"✅ Остання синхронізація: {when}")
    lines.append(f"📚 Ночей у базі: {n}" + (f" ({first:%d.%m.%Y} – {last:%d.%m.%Y})" if n else ""))
    if not st.get("backfill_done"):
        lines.append(f"⏳ Історія довантажується (до {settings.garmin_backfill_days} днів)")
    lines.append("Команди: /garmin sync · /health · /health 7 | 90 · /coach · /plan · /doctor")
    await send_html(bot_instance, message.chat.id, "\n".join(lines))


@router.message(Command("garmin_code"))
async def cmd_garmin_code(message: Message) -> None:
    """R16: Garmin's one-time login code. The message is deleted at once."""
    if not _is_owner(message):
        return
    from app.core import garmin
    code = ((message.text or "").split(maxsplit=1)[1:] or [""])[0].strip()
    try:
        await message.delete()
    except Exception:
        pass
    if not code.isdigit():
        await bot_instance.send_message(message.chat.id, "Формат: /garmin_code 123456")
        return
    async with database.session() as db:
        ok = await garmin.finish_mfa(db, code)
    await bot_instance.send_message(
        message.chat.id, "✅ Garmin підключено. Перші дані — за кілька хвилин."
        if ok else "Код не підійшов або прострочився. Наступна спроба входу — "
                   "автоматично за годину, або /garmin sync.")


@router.message(Command("watch"))
async def cmd_watch(message: Message) -> None:
    """R18: pair the fenix 7 watch face — `/watch 123456` with the code the
    face shows; `/watch off` cuts it off; `/watch plan …` shows / sets the
    day's sales plan for the plan-fact arc; `/watch` alone says the state."""
    if not _is_owner(message):
        return
    from app.core import audit as audit_mod, watch_face
    args = (message.text or "").split()[1:]
    async with database.session() as db:
        if args and args[0].lower() in ("off", "стоп"):
            had = await watch_face.revoke_key(db)
            await audit_mod.audit(db, actor="owner", action="watch.key.revoke",
                                  resource_type="watch_face")
            await db.commit()
            await message.answer("🔒 Годинник відключено — циферблат більше не "
                                 "отримує даних." if had else "Годинник і так не підключений.")
            return
        if args and args[0].lower() in ("plan", "план"):
            if len(args) > 1:
                err = await watch_face.set_plan(db, args[1])
                if err:
                    await message.answer(err)
                    return
                await audit_mod.audit(db, actor="owner", action="watch.plan.set",
                                      resource_type="watch_face")
                await db.commit()
            text = await watch_face.plan_text(db)
            await send_html(bot_instance, message.chat.id, text)
            return
        if args and args[0].isdigit():
            ok = await watch_face.confirm_pairing(db, args[0])
            if ok:
                await audit_mod.audit(db, actor="owner", action="watch.key.pair",
                                      resource_type="watch_face")
            await db.commit()
            await message.answer(
                "✅ Годинник підключено. Дані на циферблаті — за 5–15 хв."
                if ok else "Такого коду немає або він прострочився (30 хв). "
                           "Глянь новий код на циферблаті.")
            return
        when = await watch_face.paired_at(db)
    await message.answer(
        ("⌚ Циферблат підключено." if when else "⌚ Циферблат ще не підключено.")
        + "\nПідключити: на циферблаті DAN.OS внизу код з 6 цифр → /watch 123456."
        "\nПлан заявок на день: /watch plan [35 | +15% | auto]"
        "\nВідключити: /watch off")


@router.message(Command("health"))
async def cmd_health(message: Message) -> None:
    """R16: health × workload — trends and the owner's own patterns."""
    if not _is_owner(message):
        return
    from app.core import health
    args = (message.text or "").split()[1:]
    days = int(args[0]) if args and args[0].isdigit() and 3 <= int(args[0]) <= 180 else 30
    async with database.session() as db:
        if args and args[0] in ("today", "сьогодні"):
            text = await health.morning_card(db, message.from_user.id) or \
                "Сьогоднішня ніч ще не синхронізувалась з Garmin."
        else:
            text = await health.report_text(db, message.from_user.id, days)
    await send_html(bot_instance, message.chat.id, text)


@router.message(Command("coach"))
async def cmd_coach(message: Message) -> None:
    """R17a: what Garmin says about the owner as an athlete + what it can't."""
    if not _is_owner(message):
        return
    from app.core import fitness, garmin
    args = (message.text or "").split()[1:]
    async with database.session() as db:
        if args and args[0] == "sync":
            try:
                await fitness.sync(db, message.from_user.id)
            except garmin.GarminUnavailable as e:
                import html as _html
                await message.answer(f"Garmin не пускає ({_html.escape(str(e))[:40]}). /garmin")
                return
            except Exception as e:
                await message.answer(f"Синхронізація не вдалась ({type(e).__name__}).")
                return
        text = await fitness.coach_report(db, message.from_user.id)
    await send_html(bot_instance, message.chat.id, text)


def _wp_kb(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ У годинник", callback_data=f"wp:ok:{token}"),
        InlineKeyboardButton(text="❌ Ні", callback_data="wp:no"),
    ]])


@router.message(Command("plan"))
async def cmd_plan(message: Message) -> None:
    """R17b: the week's training plan. /plan — current; /plan new — draft
    (this week's remaining days; on Sunday — next week) → ✅ to the watch."""
    if not _is_owner(message):
        return
    from app.core import garmin, trainer
    args = (message.text or "").split()[1:]
    async with database.session() as db:
        if args and args[0] in ("new", "нов", "новий"):
            await message.answer("🧠 Складаю план — до хвилини…")
            today = garmin.today_local()
            res = await trainer.preview(db, message.from_user.id,
                                        trainer.week_start_for(today), today)
            await send_html(bot_instance, message.chat.id, res["text"],
                            reply_markup=_wp_kb(res["token"]) if res.get("token") else None)
            return
        plan = await trainer.current_plan(db)
    if not plan:
        await message.answer("Плану ще немає. /plan new — складу зараз; щонеділі ввечері "
                             "приходить план на наступний тиждень.")
        return
    await send_html(bot_instance, message.chat.id, trainer.plan_text(plan))


async def _wp_callback(cb: CallbackQuery, parts: list[str]) -> None:
    from app.core import garmin, trainer
    await cb.answer()
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    if len(parts) > 2 and parts[1] == "ok":
        async with database.session() as db:
            try:
                text = await trainer.apply(db, cb.from_user.id, parts[2])
            except garmin.GarminUnavailable as e:
                text = f"Garmin не пускає ({str(e)[:40]}) — план не залив. /garmin"
        await cb.message.answer(text)
        return
    await cb.message.answer("Добре, у Garmin нічого не ставив. /plan new — інший варіант.")


@router.message(Command("doctor"))
async def cmd_doctor(message: Message) -> None:
    """R17c: medical card — signals, last labs, screening calendar."""
    if not _is_owner(message):
        return
    from app.core import doctor
    async with database.session() as db:
        text = await doctor.doctor_text(db, message.from_user.id)
    await send_html(bot_instance, message.chat.id, text)


@router.message(Command("checkup"))
async def cmd_checkup(message: Message) -> None:
    """R17c: /checkup <item> [YYYY-MM-DD] — a screening done (default today)."""
    if not _is_owner(message):
        return
    from datetime import date as _date
    from app.core import doctor, garmin
    args = (message.text or "").split()[1:]
    if not args:
        await message.answer("Формат: /checkup dentist 2026-11-15 · список — /doctor")
        return
    when = garmin.today_local()
    if len(args) > 1:
        try:
            when = _date.fromisoformat(args[1][:10])
        except ValueError:
            await message.answer("Дата у форматі РРРР-ММ-ДД, напр. 2026-11-15")
            return
    async with database.session() as db:
        await message.answer(await doctor.mark_checkup(db, args[0], when))


@router.message(Command("lab"))
async def cmd_lab(message: Message) -> None:
    if not _is_owner(message):
        return
    # Command() also matches a caption: a file sent with «/lab» lands here
    if message.photo:
        await _lab_from_file(message, message.photo[-1].file_id, "lab.jpg")
        return
    if message.document:
        name = (message.document.file_name or "lab.pdf").strip()
        if name.lower().endswith((".pdf", ".jpg", ".jpeg", ".png")):
            await _lab_from_file(message, message.document.file_id, name)
            return
    await message.answer("🧪 Надішли PDF від лабораторії або фото бланку з підписом /lab — "
                         "розберу показники, покажу що поза нормою і як змінилось. "
                         "У базу знань аналізи не потрапляють, лише в медкартку (/doctor).")


@router.message(Command("coach_note"))
async def cmd_coach_note(message: Message) -> None:
    """R17a: the owner's answers to the coach (goal, health, labs, time)."""
    if not _is_owner(message):
        return
    from app.core import fitness
    text = (message.text or "").partition(" ")[2]
    async with database.session() as db:
        res = await fitness.add_intake(db, message.from_user.id, text)
    await message.answer({
        "ok": "📝 Записав у картку тренера. Ще щось — /coach_note …, усе разом — /coach",
        "empty": "Напиши відповідь після команди: /coach_note ціль — напівмарафон у травні",
        "blocked": "Не записав: схоже на секрет (ключ, токен, пароль). Перефразуй без нього.",
    }[res])


@router.message(Command("power_here"))
async def cmd_power_here(message: Message) -> None:
    """R11: move the power dashboard (card + pushes + reports) to this chat.
    Groups get ONLY the dashboard: notes, voice, files and free chat stay in
    the private chat (non-command handlers are private-only)."""
    if not _is_owner(message):
        return
    from app.models import AppState
    async with database.session() as db:
        row = await db.get(AppState, POWER_CHAT_KEY)
        if row is None:
            db.add(AppState(key=POWER_CHAT_KEY, value=str(message.chat.id)))
        else:
            row.value = str(message.chat.id)
        await db.commit()
    _power_chat_cache["id"] = message.chat.id
    await message.answer("✅ Дашборд інвертора тепер тут: картка, сповіщення й звіти.")
    await run_power(force=True)


def _conflict_kb(new_id) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🆕 Нове замінює старе", callback_data=f"cf:{new_id}:n")],
        [InlineKeyboardButton(text="📌 Лишити старе", callback_data=f"cf:{new_id}:o"),
         InlineKeyboardButton(text="🤝 Обидва правильні", callback_data=f"cf:{new_id}:b")],
    ])


def _draft_kb(draft_id) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="💾 Створити чернетку в Gmail", callback_data=f"dm:{draft_id}"),
        InlineKeyboardButton(text="❌ Відхилити", callback_data=f"dx:{draft_id}"),
    ]])


def _is_owner(entity) -> bool:
    return bool(settings.owner_telegram_id and entity.from_user
                and entity.from_user.id == settings.owner_telegram_id)


def _proposal_kb(proposal_id, version: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Підтвердити", callback_data=f"ap:{proposal_id}:{version}"),
        InlineKeyboardButton(text="✏️ Змінити", callback_data=f"ed:{proposal_id}"),
        InlineKeyboardButton(text="❌ Відхилити", callback_data=f"rj:{proposal_id}"),
    ]])


def _task_kb(task_id) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="☑️ Виконано", callback_data=f"dn:{task_id}"),
        InlineKeyboardButton(text="🚫 Скасувати", callback_data=f"cn:{task_id}"),
    ]])


# ---------- commands ----------

@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    if not settings.owner_telegram_id:
        user_id = message.from_user.id if message.from_user else 0
        await message.answer(
            f"Привіт! Я <b>DAN.OS</b>.\nТвій Telegram ID: <code>{user_id}</code>\n"
            "Додай його у змінну <code>OWNER_TELEGRAM_ID</code> на Railway."
        )
        return
    if not _is_owner(message):
        return
    await message.answer(
        f"Привіт, Данило! <b>DAN.OS</b> · {APP_RELEASE} 🟢\n\n"
        "🔒 Технічні секрети (API-ключі, токени, приватні ключі, seed-фрази) "
        "НЕ зберігаю — відсікаю до бази й до моделі. Логіни й паролі до "
        "кабінетів партнерів зберігаю і знаходжу · перевірка бази: "
        "/kb_security_scan · що ізольовано: /kb_quarantine\n"
        "🎙 Ключі й токени не диктуй голосом: аудіо йде на розпізнавання "
        "ДО того, як я можу його перевірити.\n\n"
        "🧭 <b>Домени</b> — три ізольовані простори (🏠 особисте / 🧳 TravelON / "
        "🛠 tech). Знання, задачі, пошта й пам'ять одного не видно в іншому. "
        "Перемкнути: /domain · перевірити цілісність: /domain_audit\n\n"
        "• текст/голосове «нагадай…» → задача з нагадуванням\n"
        "• «запам'ятай: …» → факт у пам'ять\n"
        "• «скасуй мою участь у зустрічі…» → відхилю подію в календарі (з підтвердженням)\n"
        "• «постав зустріч з Юрою завтра о 15» → подія в календарі (з підтвердженням)\n"
        "• 📄 документ (pdf/docx/txt/md) чи пересилка → база знань, потім просто питай\n"
        "• 🎙 транскрипт зустрічі (vtt/srt із Zoom) → підсумок, рішення і задачі\n"
        "• /app — міні-застосунок: сьогодні, підтвердження, пам'ять 📱\n"
        "• /goal і /habit — цілі та звички (тренер) · /goals · /habits\n"
        "• /english — англійська 🇬🇧: щоденна сесія ~12 хв, розмовна практика й план на 12 тижнів (домен 🏠 Особисте)\n"
        "• /money — гроші 💳 з карток monobank: баланс, витрати по категоріях, бюджет; "
        "просто питай «скільки я витратив на ресторани в грудні»\n"
        "• /travelon — пульс TravelON 🧳 · «заявка 59266» чи /order — картка заявки\n"
        "• /bookings — дайджест заявок за сьогодні (/bookings 24 — за добу); "
        "сам приходить о 12, 15, 18, 21 і 00\n"
        "• 🚨 щодня о 10:00 попереджу, якщо завтра заїзд із боргом\n"
        "• /drive_all — проіндексувати ВЕСЬ Drive (усі акаунти) · /drive — одну папку\n"
        "• /wiki — база знань сторінками (партнери, процеси, умови) · /wiki_build\n"
        "• «напиши лист на adresa@…» → чернетка нового листа · /reply — відповідь\n"
        "• /accounts — Google-акаунти (можна кілька: особистий + робочі)\n"
        "• /today · /brief · /checkin · /kb\n"
        f"• бриф {settings.brief_time} · чек-ін {settings.checkin_time} · "
        f"дайджест {settings.digest_times} · тижневий звіт нд {settings.weekly_time}"
    )


@router.message(Command("today"))
async def cmd_today(message: Message) -> None:
    if not _is_owner(message):
        return
    async with database.session() as db:
        domain = await get_active_domain(db, message.from_user.id)
        data = await orch.today(db, user_id=message.from_user.id, domain=domain)
    await message.answer(f"{domain_label(domain)}\n" + today_card(data))


def _domain_kb(active: Domain) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text=("● " if d == active else "○ ") + domain_label(d),
            callback_data=f"dom:{d.value}")]
        for d in Domain])


@router.message(Command("domain"))
async def cmd_domain(message: Message) -> None:
    """Show or switch the ACTIVE domain — the isolation boundary for everything
    that follows. `/domain` alone shows the current one with buttons; `/domain
    personal|travelon|tech` switches directly. TravelON is entered ONLY here (or
    the button) — /travelon stays the business pulse, not a switch."""
    if not _is_owner(message):
        return
    user_id = message.from_user.id
    parts = (message.text or "").split()
    if len(parts) >= 2:
        try:
            target = parse_domain(parts[1])
        except Exception:
            await message.answer(
                "Домен має бути один із: " + ", ".join(ALLOWED_DOMAINS)
                + ". Приклад: <code>/domain travelon</code>")
            return
        await _switch_domain(message, user_id, target)
        return
    async with database.session() as db:
        active = await get_active_domain(db, user_id)
    desc = "\n".join(f"{'●' if d == active else '○'} {domain_label(d)} — "
                     f"{DESCRIPTIONS[d]}" for d in Domain)
    await message.answer(
        f"Активний домен: <b>{domain_label(active)}</b>\n\n{desc}\n\n"
        "Це ізольовані простори: знання, задачі, пошта й пам'ять одного "
        "домену не видно в іншому. Перемкнути — кнопкою нижче:",
        reply_markup=_domain_kb(active))


async def _switch_domain(message_or_cb, user_id: int, target: Domain) -> None:
    """Switch active domain, audited; clears any pending edit state (§3)."""
    from app.core.audit import audit
    async with database.session() as db:
        old = await get_active_domain(db, user_id)
        await set_active_domain(db, user_id, target)
        await audit(db, actor=f"user:{user_id}", action="domain.switched",
                    resource_type="user_state", resource_id=str(user_id),
                    policy_level="L1", old_domain=old.value, new_domain=target.value)
        await db.commit()
    text = (f"✅ Активний домен: <b>{domain_label(target)}</b>\n"
            f"{DESCRIPTIONS[target]}.\nДані інших доменів зараз недоступні.")
    answer = getattr(message_or_cb, "answer", None)
    if hasattr(message_or_cb, "message"):        # CallbackQuery
        await message_or_cb.message.answer(text)
        await message_or_cb.answer("Перемкнено ✅")
    else:
        await answer(text)


@router.message(Command("personal"))
async def cmd_personal(message: Message) -> None:
    if not _is_owner(message):
        return
    await _switch_domain(message, message.from_user.id, Domain.PERSONAL)


@router.message(Command("tech"))
async def cmd_tech(message: Message) -> None:
    if not _is_owner(message):
        return
    await _switch_domain(message, message.from_user.id, Domain.TECH)


@router.message(Command("domain_audit"))
async def cmd_domain_audit(message: Message) -> None:
    """Owner-only integrity report: COUNTS ONLY per domain — never any content
    (§15). Resources per domain, unassigned Google accounts, parent/child
    domain mismatches, open security findings per domain."""
    if not _is_owner(message):
        return
    from app.core.domain_audit import domain_audit_report
    async with database.session() as db:
        text = await domain_audit_report(db, message.from_user.id)
    await message.answer(text)


@router.message(Command("brief"))
async def cmd_brief(message: Message) -> None:
    if not _is_owner(message):
        return
    await send_brief(message.from_user.id)


@router.message(Command("checkin"))
async def cmd_checkin(message: Message) -> None:
    if not _is_owner(message):
        return
    await send_checkin(message.from_user.id)


@router.message(Command("connect_google"))
async def cmd_connect_google(message: Message) -> None:
    if not _is_owner(message):
        return
    if not (settings.google_client_id and settings.google_client_secret):
        await message.answer(
            "Google ще не сконфігуровано на сервері — чекаю Client ID/Secret "
            "(файл danos-google-client.txt)")
        return
    domain = await _active_domain(message.from_user.id)
    url = google_client.auth_url(message.from_user.id, domain)
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🔐 Підключити Google", url=url)]])
    await message.answer(
        f"Новий акаунт буде прив'язаний до домену <b>{domain_label(domain)}</b> "
        "і використовуватиметься лише в ньому (змінити — у /accounts).\n\n"
        "Тисни кнопку й обери акаунт (можна додати кілька — кожен прохід "
        "додає ще один). На екрані дозволів постав УСІ галочки: перегляд "
        "календаря, події календаря (для відповідей на запрошення), "
        "Gmail (читання і чернетки), Drive (читання + файли, які створив бот). "
        "Попередження «Google hasn't verified» — нормально для власного "
        "застосунку: Продовжити.", reply_markup=kb)


@router.message(Command("ping"))
async def cmd_ping(message: Message) -> None:
    if not _is_owner(message):
        return
    await message.answer("pong ✅")


# ---------- Mini App (R4) ----------

@router.message(Command("app"))
async def cmd_app(message: Message) -> None:
    if not _is_owner(message):
        return
    if not settings.public_url:
        await message.answer("Публічний домен ще не готовий — спробуй пізніше.")
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="📱 Відкрити DAN.OS",
                             web_app=WebAppInfo(url=f"{settings.public_url}/app"))]])
    await message.answer(
        "Міні-застосунок: задачі на сьогодні, підтвердження і пам'ять — "
        "усе кнопками з телефону:", reply_markup=kb)


# ---------- coach: goals & habits (R4) ----------

@router.message(Command("goal"))
async def cmd_goal(message: Message) -> None:
    if not _is_owner(message):
        return
    from app.core import coach
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.answer(
            "Формат: <code>/goal текст цілі</code>\n"
            "Наприклад: <code>/goal Запустити продажі літа до 1 жовтня</code>\n"
            "Список: /goals")
        return
    async with database.session() as db:
        domain = await get_active_domain(db, message.from_user.id)
        goal = await coach.create_goal(db, user_id=message.from_user.id,
                                       domain=domain, title=parts[1])
    import html as _html
    await message.answer(
        f"🎯 Ціль додано ({domain_label(domain)}): <b>{_html.escape(goal.title)}</b>\n"
        "Прогрес питатиму в неділю у тижневому звіті. Список: /goals")


@router.message(Command("goals"))
async def cmd_goals(message: Message) -> None:
    if not _is_owner(message):
        return
    from app.core import coach
    async with database.session() as db:
        domain = await get_active_domain(db, message.from_user.id)
        goals = await coach.list_goals(db, message.from_user.id, domain)
    if not goals:
        await message.answer(f"Активних цілей у домені {domain_label(domain)} "
                             "немає. Додати: <code>/goal текст</code>")
        return
    import html as _html
    for g in goals:
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🏁 Досягнуто", callback_data=f"gd:{g.id}"),
            InlineKeyboardButton(text="🗑 Зняти", callback_data=f"gx:{g.id}"),
        ]])
        await message.answer(f"🎯 {_html.escape(g.title)}", reply_markup=kb)


@router.message(Command("habit"))
async def cmd_habit(message: Message) -> None:
    if not _is_owner(message):
        return
    from app.core import coach
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.answer(
            "Формат: <code>/habit назва звички</code>\n"
            "Наприклад: <code>/habit Зарядка 15 хв</code>\n"
            "Відмічати і дивитись тиждень: /habits (і ввечері нагадаю сам)")
        return
    async with database.session() as db:
        domain = await get_active_domain(db, message.from_user.id)
        habit = await coach.create_habit(db, user_id=message.from_user.id,
                                         domain=domain, title=parts[1])
    import html as _html
    await message.answer(
        f"🏃 Звичка додана ({domain_label(domain)}): <b>{_html.escape(habit.title)}</b>\n"
        "Відмічай у /habits або ввечері в чек-іні.")


@router.message(Command("habits"))
async def cmd_habits(message: Message) -> None:
    if not _is_owner(message):
        return
    from app.core import coach
    async with database.session() as db:
        domain = await get_active_domain(db, message.from_user.id)
        overview = await coach.habits_overview(db, message.from_user.id, domain)
    if not overview:
        await message.answer(f"Звичок у домені {domain_label(domain)} ще немає. "
                             "Додати: <code>/habit назва</code>")
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=f"{'✅' if h['done_today'] else '⬜️'} {h['title'][:28]} · "
                 f"{h['week_count']}/{h['week_days']}",
            callback_data=f"hb:{h['id']}")]
        for h in overview[:10]])
    await message.answer(
        "🏃 <b>Звички цього тижня</b> (тисни, щоб відмітити/зняти сьогодні):",
        reply_markup=kb)


# ---------- wiki: compiled knowledge (R6) ----------

async def _wiki_build_job(user_id: int, domain: Domain, limit: int) -> None:
    """Background: compile indexed documents into wiki pages, with progress.

    §7: the domain is an IMMUTABLE snapshot captured when the job was launched.
    A /domain switch mid-compile does NOT change what this job compiles — it
    only ever touches `domain`'s documents and pages."""
    from app.core import wiki
    try:
        async with database.session() as db:
            docs = await wiki.pending_documents(db, user_id, domain, limit=limit)
        if not docs:
            await bot_instance.send_message(
                user_id, "📚 Нових документів для вікі немає — усе скомпільовано ✅")
            return
        await bot_instance.send_message(
            user_id, f"📚 Компілюю знання з {len(docs)} документів "
            "(створюю/оновлюю сторінки про партнерів, процеси, домовленості)…")
        created = updated = failed = 0
        quarantined = deferred = 0
        for i, doc in enumerate(docs, 1):
            try:
                async with database.session() as db:
                    doc = await db.merge(doc)
                    outcome = await wiki.compile_document(
                        db, user_id=user_id, document=doc, domain=domain)
                created += sum(1 for _s, st in outcome.pages if st == "created")
                updated += sum(1 for _s, st in outcome.pages if st == "updated")
                if outcome.status == "quarantined":
                    quarantined += 1
                elif outcome.status == "deferred_large":
                    deferred += 1
                elif outcome.status == "failed":
                    failed += 1
            except Exception:
                logger.exception("wiki compile failed: %s", doc.title[:60])
                failed += 1
            if i % 10 == 0:
                await bot_instance.send_message(
                    user_id, f"📚 {i}/{len(docs)} · нових сторінок {created}, "
                    f"оновлено {updated}…")
        async with database.session() as db:
            report = await wiki.lint(db, user_id, domain)
        extra = ""
        if quarantined:
            extra += f"\n🔒 У карантині (є секрети, не компілюю): {quarantined}."
        if deferred:
            extra += (f"\n📏 Завеликі — оброблено лише початок: {deferred}. "
                      "Лишились у черзі на повну компіляцію.")
        await bot_instance.send_message(
            user_id,
            f"📚 <b>Вікі оновлено.</b> Нових сторінок: {created} · оновлено: "
            f"{updated}" + (f" · невдалих: {failed}" if failed else "") + "\n"
            f"Усього: {report['total']} (сутностей {report['entities']}, "
            f"концепцій {report['concepts']}, архів {report['archives']})."
            + extra + "\nДивитись: /wiki · сторінка: /wiki ТОКО")
    except Exception:
        logger.exception("wiki build job failed")
        try:
            await bot_instance.send_message(
                user_id, "📚 Компіляція перервалась — запусти /wiki_build ще раз "
                "(зроблене збережено).")
        except Exception:
            pass


@router.message(Command("wiki_build"))
async def cmd_wiki_build(message: Message) -> None:
    if not _is_owner(message):
        return
    import asyncio as _asyncio
    from app.core import security
    async with database.session() as db:
        if not await security.scan_complete(db):
            await message.answer(
                "🔒 Спершу локальна перевірка бази: <b>/kb_security_scan</b>.\n"
                "Компіляція відправляє збережені документи в модель, тому вона "
                "заблокована, доки не перевірено, що в базі немає паролів і "
                "токенів. Скан локальний — жодних зовнішніх викликів.")
            return
    parts = (message.text or "").split()
    try:
        limit = min(max(int(parts[1]), 1), 200) if len(parts) > 1 else 40
    except ValueError:
        limit = 40
    domain = await _active_domain(message.from_user.id)
    await message.answer(
        f"📚 Стартую компіляцію знань домену <b>{domain_label(domain)}</b> "
        f"(до {limit} документів). Це кілька хвилин — відпишу прогрес. "
        "Повторний запуск бере наступну порцію.")
    _asyncio.create_task(_wiki_build_job(message.from_user.id, domain, limit))


@router.message(Command("wiki_lint"))
async def cmd_wiki_lint(message: Message) -> None:
    if not _is_owner(message):
        return
    from app.core import wiki
    async with database.session() as db:
        domain = await get_active_domain(db, message.from_user.id)
        r = await wiki.lint(db, message.from_user.id, domain)
    lines = [f"🧹 <b>Стан вікі ({domain_label(domain)}):</b> {r['total']} сторінок "
             f"(сутності {r['entities']} · концепції {r['concepts']} · "
             f"архів {r['archives']})"]
    if r["conflicts"]:
        lines.append("\n⚖️ <b>Суперечності:</b>\n" +
                     "\n".join(f" • {t}" for t in r["conflicts"]))
    if r["dupes"]:
        lines.append("\n👯 <b>Схожі сторінки (варто злити):</b>\n" +
                     "\n".join(f" • {t}" for t in r["dupes"]))
    if r["thin"]:
        lines.append("\n🪶 <b>Замало змісту:</b>\n" +
                     "\n".join(f" • {t}" for t in r["thin"][:5]))
    if r["no_source"]:
        lines.append("\n❓ <b>Без джерела:</b>\n" +
                     "\n".join(f" • {t}" for t in r["no_source"][:5]))
    if r.get("quarantined"):
        lines.append(f"\n🔒 <b>У карантині:</b> {r['quarantined']} сторінок — "
                     "у них знайдено секрети, тому їх не видно ні в пошуку, "
                     "ні моделі. Назви не показую навмисно.")
    if len(lines) == 1:
        lines.append("Проблем не знайшов 👌")
    await message.answer("\n".join(lines))


@router.message(Command("wiki"))
async def cmd_wiki(message: Message) -> None:
    if not _is_owner(message):
        return
    import html as _html
    from app.core import wiki
    parts = (message.text or "").split(maxsplit=1)
    async with database.session() as db:
        domain = await get_active_domain(db, message.from_user.id)
        if len(parts) < 2:
            index = await wiki.render_index(db, message.from_user.id, domain, limit=40)
            await message.answer(
                f"📚 <b>Вікі знань ({domain_label(domain)})</b>\n<pre>"
                + _html.escape(index[:3500]) + "</pre>\n"
                "Сторінка: <code>/wiki ТОКО</code> · оновити: /wiki_build · "
                "перевірка: /wiki_lint")
            return
        query = parts[1].strip()
        page = await wiki.find_page(db, message.from_user.id, domain, query)
        if page is None:
            found = await wiki.search_pages(db, message.from_user.id, domain,
                                            query, limit=6)
            if not found:
                await message.answer(
                    f"Сторінки «{_html.escape(query)}» немає. Спробуй /wiki_build "
                    "або просто спитай — пошукаю в документах.")
                return
            if len(found) == 1:
                page = found[0]
            else:
                listing = "\n".join(f" • {p.title} — <code>/wiki {p.slug}</code>"
                                    for p in found)
                await message.answer(f"Знайшов кілька сторінок:\n{listing}")
                return
        text = wiki.page_text(page)
    for i in range(0, len(text), 3800):
        await message.answer("📄 <pre>" + _html.escape(text[i:i + 3800]) + "</pre>")


@router.message(Command("travelon_sync"))
async def cmd_travelon_sync(message: Message) -> None:
    """Manual warm-up of the local order cache (R6.1D)."""
    if not _is_owner(message):
        return
    from app.core import travelon
    if not travelon.configured():
        await message.answer("🧳 TravelON не підключено.")
        return
    await message.answer("🗃 Оновлюю локальний кеш заявок — це до хвилини…")
    try:
        r = await _sync_travelon_cache(message.from_user.id)
        async with database.session() as db:
            span = await travelon.cache_span(db, user_id=message.from_user.id)
    except Exception:
        logger.exception("manual travelon sync failed")
        await message.answer("🗃 Не вдалося оновити кеш — спробуй ще раз.")
        return
    cover = (f"{span['from']:%d.%m.%Y}–{span['to']:%d.%m.%Y}"
             if span["from"] and span["to"] else "—")
    await message.answer(
        f"🗃 Готово: {r['orders']} заявок за вікно (нових {r['added']}).\n"
        f"У кеші всього: {span['orders']} · заїзди {cover}"
        + (f"\n⚠️ Днів не прочитано: {r['days_failed']}" if r.get("days_failed") else "")
        + "\n\nТепер можу рахувати обсяги: «скільки туристів у Туреччину "
          "з приймаючою Kalanit».")


@router.message(Command("order"))
async def cmd_order(message: Message) -> None:
    if not _is_owner(message):
        return
    from app.core import travelon
    parts = (message.text or "").split(maxsplit=1)
    if not travelon.configured():
        await message.answer("🧳 TravelON не підключено.")
        return
    if len(parts) < 2 or not parts[1].strip().lstrip("№").strip().isdigit():
        await message.answer("Формат: <code>/order 59266</code> — покажу заявку. "
                             "Або просто напиши «заявка 59266».")
        return
    order_no = parts[1].strip().lstrip("№").strip()
    await message.answer("🔎 Шукаю заявку…")
    try:
        order = await travelon.fetch_order(order_no)
    except Exception:
        logger.exception("order cmd failed")
        order = None
    import html as _html
    await message.answer(_html.escape(travelon.order_card(order)) if order
                         else f"Заявку №{order_no} не знайшов — перевір номер.")


@router.message(Command("bookings"))
async def cmd_bookings(message: Message) -> None:
    """R8.1: the booking digest on demand. /bookings = today so far,
    /bookings 24 = the last 24 hours. The rituals send «since the previous
    slot» every few hours (BOOKINGS_DIGEST_TIMES)."""
    if not _is_owner(message):
        return
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    from app.core import bookings, travelon
    if not travelon.configured():
        await message.answer("🧳 TravelON не підключено.")
        return
    end = datetime.now(ZoneInfo(settings.tz_name)).replace(second=0, microsecond=0)
    arg = (message.text or "").split(maxsplit=1)[1:]
    start = (end - timedelta(days=1) if arg and arg[0].strip() == "24"
             else end.replace(hour=0, minute=0))
    await message.answer("📊 Збираю заявки…")
    async with database.session() as db:
        text = await bookings.digest_text(
            start, end, title=bookings.window_title(start, end), db=db)
    await message.answer(text or "Не вдалося отримати звіт, спробуй пізніше.")


@router.message(Command("travelon"))
async def cmd_travelon(message: Message) -> None:
    if not _is_owner(message):
        return
    from app.core import travelon
    if not travelon.configured():
        await message.answer(
            "🧳 TravelON ще не підключено — чекаю токен звітів "
            "(файл danos-travelon-token.txt, змінна TRAVELON_TOKEN).")
        return
    await message.answer("🧳 Збираю пульс TravelON…")
    async with database.session() as db:
        text = await travelon.pulse_text(db)
    await message.answer(text or "Не вдалося отримати звіт, спробуй пізніше.")


async def _set_drive_account(user_id: int, cred_id: str) -> None:
    from app.models import AppState
    async with database.session() as db:
        state = await db.get(AppState, f"drive_acc_{user_id}") or AppState(
            key=f"drive_acc_{user_id}")
        state.value = cred_id
        db.add(state)
        await db.commit()


async def _drive_account(db, user_id: int, domain):
    """Selected (or only) Google account for Drive operations, in this domain."""
    from app.models import AppState
    accounts = await google_client.get_accounts(db, user_id, domain)
    if not accounts:
        return None
    state = await db.get(AppState, f"drive_acc_{user_id}")
    if state:
        for c in accounts:
            if str(c.id) == state.value:
                return c
    return accounts[0]


async def _show_drive_folders(message: Message, user_id: int) -> None:
    async with database.session() as db:
        domain = await get_active_domain(db, user_id)
        cred = await _drive_account(db, user_id, domain)
        if cred is None:
            await message.answer(
                f"Для домену {domain_label(domain)} немає Google-акаунтів — "
                "признач у /accounts або підключи: /connect_google")
            return
        access = await google_client.access_for(db, cred)
    if not access:
        await message.answer("Не зміг оновити доступ — спробуй /connect_google")
        return
    try:
        folders = await google_client.drive_list_folders(access)
    except Exception:
        await message.answer(
            "Не маю доступу до Drive — онови дозволи через /connect_google "
            "(додались права читання Drive і створення чернеток).")
        return
    if not folders:
        await message.answer(f"Папок у Drive ({cred.account_email}) не знайшов.")
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"📁 {f['name'][:40]}", callback_data=f"dr:{f['id']}")]
        for f in folders[:15]])
    await message.answer(
        f"📧 Акаунт: <b>{cred.account_email}</b>\nОбери папку Drive — проіндексую "
        "pdf/docx/txt/md і Google Docs (лише читання):", reply_markup=kb)


@router.message(Command("drive"))
async def cmd_drive(message: Message) -> None:
    if not _is_owner(message):
        return
    async with database.session() as db:
        domain = await get_active_domain(db, message.from_user.id)
        accounts = await google_client.get_accounts(db, message.from_user.id, domain)
    if not accounts:
        await message.answer(
            f"Для домену {domain_label(domain)} немає Google-акаунтів — "
            "признач у /accounts або підключи: /connect_google")
        return
    if len(accounts) == 1:
        await _set_drive_account(message.from_user.id, str(accounts[0].id))
        await _show_drive_folders(message, message.from_user.id)
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"📧 {c.account_email}", callback_data=f"da:{c.id}")]
        for c in accounts])
    await message.answer("З якого акаунта індексуємо Drive?\n"
                         "<i>(або /drive_all — одразу все з усіх акаунтів)</i>",
                         reply_markup=kb)


_SCOPE_LABELS = (("calendar.readonly", "📆 календар"),
                 ("gmail.readonly", "✉️ пошта"),
                 ("gmail.compose", "📝 чернетки"),
                 ("drive.readonly", "📁 Drive"))


def _scope_status(scopes: str) -> tuple[str, bool]:
    """Human line of granted scopes + whether something is missing."""
    parts, missing = [], False
    for key, label in _SCOPE_LABELS:
        ok = key in (scopes or "")
        missing = missing or not ok
        parts.append(f"{label} {'✅' if ok else '❌'}")
    return "   " + " · ".join(parts), missing


async def _set_flag(key: str, value: str | None) -> None:
    from app.models import AppState
    async with database.session() as db:
        state = await db.get(AppState, key)
        if value is None:
            if state is not None:
                await db.delete(state)
        else:
            state = state or AppState(key=key)
            state.value = value
            db.add(state)
        await db.commit()


async def _index_all_drive(user_id: int, domain: Domain) -> None:
    """Background job: index every indexable file across this DOMAIN's Google
    accounts. Hash-dedupe makes re-runs cheap; progress lands in the owner chat.
    A running-flag survives restarts: if a deploy kills the job, the fresh
    container tells the owner to re-run instead of silent 'застиг'.

    §11/§13: `domain` is an immutable snapshot — the job only ever reaches this
    domain's accounts, and every ingested doc is stamped with it."""
    from app.core.ingest import IngestError, extract_text, ingest_document
    await _set_flag("drive_all_running", str(user_id))
    try:
        async with database.session() as db:
            accounts = await google_client.get_accounts(db, user_id, domain)
        grand = {"added": 0, "dups": 0, "failed": 0, "blocked": 0}
        for cred in accounts:
            async with database.session() as db:
                cred = await db.merge(cred)
                access = await google_client.access_for(db, cred)
            if not access:
                await bot_instance.send_message(
                    user_id, f"⚠️ {cred.account_email}: не зміг оновити доступ — "
                    "перепідключи /connect_google")
                continue
            try:
                files = await google_client.drive_list_all(
                    access, settings.drive_index_max)
            except google_client.DriveAccessError as e:
                if e.api_disabled:
                    await bot_instance.send_message(
                        user_id,
                        f"⚠️ {cred.account_email}: <b>Drive API вимкнений</b> у "
                        "Cloud-проєкті. Увімкни (один клік) і запусти /drive_all "
                        "знову:\nconsole.cloud.google.com/apis/library/"
                        "drive.googleapis.com")
                else:
                    await bot_instance.send_message(
                        user_id,
                        f"⚠️ {cred.account_email}: немає дозволу на Drive — "
                        "перепідключи /connect_google і постав галочку Drive.")
                continue
            except Exception:
                logger.exception("drive_list_all failed")
                await bot_instance.send_message(
                    user_id, f"⚠️ {cred.account_email}: не зміг прочитати Drive")
                continue
            await bot_instance.send_message(
                user_id, f"📧 {cred.account_email}: знайшов {len(files)} файлів, "
                "індексую…")
            added = dups = failed = blocked = 0
            for i, f in enumerate(files, 1):
                try:
                    # fast path: same file id + same modifiedTime -> no download
                    from sqlalchemy import select as _select
                    from app.models import Document as _Doc
                    async with database.session() as db:
                        prev = (await db.execute(_select(_Doc).where(
                            _Doc.user_id == user_id,
                            _Doc.source_type == "drive",
                            _Doc.source_ref == f["id"])
                            .limit(1))).scalar_one_or_none()
                    from app.core.ingest import INGEST_VERSION
                    if (prev is not None and f.get("modifiedTime")
                            and (prev.meta or {}).get("modifiedTime")
                            == f["modifiedTime"]
                            and (prev.meta or {}).get("v") == INGEST_VERSION):
                        dups += 1
                        continue
                    name, data = await google_client.drive_download_text_source(
                        access, f)
                    from app.core.ingest import (delete_stale_versions,
                                                 ingest_document_parts,
                                                 ingest_xlsx_by_sheets)
                    meta = {"modifiedTime": f.get("modifiedTime", ""),
                            "v": INGEST_VERSION}
                    async with database.session() as db:
                        if name.lower().endswith(".xlsx"):
                            results = await ingest_xlsx_by_sheets(
                                db, user_id=user_id, domain=domain, filename=name,
                                data=data, source_type="drive",
                                source_ref=f["id"], meta=meta)
                        else:
                            text = extract_text(name, data)
                            results = await ingest_document_parts(
                                db, user_id=user_id, domain=domain, title=name,
                                text=text, source_type="drive",
                                source_ref=f["id"], meta=meta)
                        keep = {r.document.id for r in results
                                if r.document is not None}
                        if keep:  # drop truncated/first-tab/stale leftovers
                            await delete_stale_versions(
                                db, user_id=user_id, domain=domain,
                                source_ref=f["id"], keep_doc_ids=keep)
                    statuses = [r.status for r in results]
                    if "indexed" in statuses:
                        added += 1
                    elif "quarantined" in statuses:
                        blocked += 1
                    elif "duplicate" in statuses:
                        dups += 1
                    else:
                        failed += 1
                except IngestError as e:
                    failed += 1
                    logger.warning("drive file skipped: %s — %s",
                                   f.get("name", "?"), e)
                except Exception:
                    failed += 1
                    logger.exception("drive file failed: %s", f.get("name", "?"))
                if i % 25 == 0:
                    try:
                        await bot_instance.send_message(
                            user_id, f"🗂 {cred.account_email}: {i}/{len(files)} "
                            f"(нових {added})…")
                    except Exception:
                        logger.exception("progress send failed")
            grand["added"] += added
            grand["dups"] += dups
            grand["failed"] += failed
            grand["blocked"] += blocked
            await bot_instance.send_message(
                user_id, f"📧 <b>{cred.account_email}</b>: файлів {len(files)} · "
                f"додано {added} · вже було {dups} · пропущено {failed}"
                + (f" · 🔒 в карантині {blocked}" if blocked else ""))
        await _set_flag("drive_all_running", None)
        await bot_instance.send_message(
            user_id,
            f"🗂 <b>Індексація Drive завершена.</b> Нових документів: "
            f"{grand['added']} (дублікатів {grand['dups']})."
            + (f"\n🔒 У карантині: {grand['blocked']} — там паролі/токени, "
               "їх не збережено і не проіндексовано."
               if grand["blocked"] else "")
            + "\nТепер просто питай: «де договір з …», «які умови в …», "
              "«що в файлі …» — знайду і процитую джерело. Паролів і токенів "
              "у мене немає за архітектурою — тримай їх у менеджері паролів.")
    except Exception:
        logger.exception("drive_all failed")
        try:
            await _set_flag("drive_all_running", None)
            await bot_instance.send_message(
                user_id, "🗂 Індексація перервалась помилкою — запусти "
                "/drive_all ще раз (все, що встиг, уже збережено).")
        except Exception:
            pass


@router.message(Command("drive_all"))
async def cmd_drive_all(message: Message) -> None:
    if not _is_owner(message):
        return
    import asyncio as _asyncio
    async with database.session() as db:
        domain = await get_active_domain(db, message.from_user.id)
        accounts = await google_client.get_accounts(db, message.from_user.id, domain)
    if not accounts:
        await message.answer(
            f"Для домену {domain_label(domain)} немає Google-акаунтів — "
            "признач у /accounts або підключи: /connect_google")
        return
    await message.answer(
        f"🗂 Стартую повну індексацію Drive домену <b>{domain_label(domain)}</b> "
        f"для {len(accounts)} акаунт(ів): Google Docs, Google Sheets (УСІ "
        "вкладки), pdf/docx/xlsx/txt/md/csv, "
        f"до {settings.drive_index_max} файлів на акаунт (найновіші перші). "
        "Це кілька хвилин — відпишу прогрес. Повторний запуск безпечний: "
        "дублікати пропускаються.")
    _asyncio.create_task(_index_all_drive(message.from_user.id, domain))


@router.message(Command("accounts"))
async def cmd_accounts(message: Message) -> None:
    if not _is_owner(message):
        return
    # account MANAGEMENT surface — ALL accounts, including unassigned (§11)
    async with database.session() as db:
        accounts = await google_client.get_all_accounts(db, message.from_user.id)
    if not accounts:
        await message.answer("Підключених Google-акаунтів немає. Додати: /connect_google")
        return
    any_missing = False
    rows_text, kb_rows = [], []
    for c in accounts:
        status_line, missing = _scope_status(c.scopes)
        any_missing = any_missing or missing
        dom_txt = domain_label(c.domain) if c.domain else "⚪️ не призначено"
        rows_text.append(f" • <b>{c.account_email}</b> — {dom_txt}\n{status_line}")
        kb_rows.append([InlineKeyboardButton(
            text=("● " if c.domain == d.value else "○ ") + d.value,
            callback_data=f"gm:{c.id}:{d.value}") for d in Domain])
        kb_rows.append([InlineKeyboardButton(
            text=f"❌ Відключити {c.account_email[:24]}",
            callback_data=f"ga:{c.id}")])
    listing = "\n".join(rows_text)
    hint = ("\n\n⚠️ Де ❌ — дозволу немає, ця функція для акаунта не працює. "
            "Виправити: /connect_google, обери ЦЕЙ акаунт і постав УСІ галочки."
            if any_missing else "")
    await message.answer(
        f"📧 <b>Google-акаунти ({len(accounts)}):</b>\n{listing}\n\n"
        "Кнопки: признач домен акаунту (● активний) або відключи. Акаунт без "
        "домену не використовує жоден інструмент, доки не призначиш."
        f"{hint}\n\n➕ Додати ще один: /connect_google",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows))


@router.message(Command("reply"))
async def cmd_reply(message: Message) -> None:
    if not _is_owner(message):
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        await message.answer(
            "Формат: <code>/reply що шукати</code>\n"
            "Наприклад: <code>/reply від Olena тема оплата</code> — знайду лист, "
            "підготую чернетку відповіді. Нічого не надсилаю без тебе.")
        return
    await message.answer("✍️ Шукаю лист і готую чернетку…")
    try:
        async with database.session() as db:
            status, draft = await orch.propose_draft(
                db, user_id=message.from_user.id, query=parts[1])
    except Exception:
        logger.exception("propose_draft failed")
        await message.answer("Не вийшло — можливо, бракує прав. Спробуй /connect_google.")
        return
    if status == "no_google":
        await message.answer("Спершу /connect_google")
    elif status == "not_found":
        await message.answer("Лист за цим запитом не знайшов. Уточни відправника чи тему.")
    elif status == "blocked_secret":
        await message.answer(
            "🔒 У цьому листі є технічний секрет (API-ключ / токен), тому я не "
            "відправляв його в модель і чернетку не складав. Відповідай на "
            "нього вручну.")
    elif status != "proposed" or draft is None:
        await message.answer("Не зміг скласти чернетку, спробуй ще раз.")
    else:
        await message.answer(
            f"📧 <b>Чернетка відповіді</b>\n<b>Кому:</b> {draft.to_addr}\n"
            f"<b>Тема:</b> {draft.subject}\n\n{draft.body[:2500]}",
            reply_markup=_draft_kb(draft.id))


@router.message(Command("kb"))
async def cmd_kb(message: Message) -> None:
    if not _is_owner(message):
        return
    from sqlalchemy import func, select
    from app.models import Document
    async with database.session() as db:
        docs = (await db.execute(
            select(Document).where(Document.user_id == message.from_user.id)
            .order_by(Document.created_at.desc()).limit(5))).scalars().all()
        total = (await db.execute(
            select(func.count()).select_from(Document)
            .where(Document.user_id == message.from_user.id))).scalar_one()
        quarantined = (await db.execute(
            select(func.count()).select_from(Document)
            .where(Document.user_id == message.from_user.id,
                   Document.status == "quarantined"))).scalar_one()
    if not total:
        await message.answer(
            "📚 База знань порожня. Перешли мені документ (pdf, docx, txt, md) "
            "або будь-яке повідомлення — і я запам'ятаю.")
        return
    lines = [f"📚 <b>База знань:</b> {total} документ(ів). Останні:"]
    lines += [(" • 🔒 " if d.status == "quarantined" else " • ")
              + f"{d.title} ({d.chunk_count} фр., {d.created_at.strftime('%d.%m')})"
              for d in docs]
    if quarantined:
        lines.append(f"\n🔒 У карантині: {quarantined} — там паролі/токени, "
                     "у пошук вони не потрапляють.")
    await message.answer("\n".join(lines))


# ---------- local security scan of the existing base (R6.1A) ----------

async def _security_scan_job(user_id: int) -> None:
    """Owner-run, local, bounded. Never calls OpenAI/Anthropic/web/connectors."""
    from app.core import security_scan
    try:
        async with database.session() as db:
            report = await security_scan.run_scan(db, user_id=user_id)
        await bot_instance.send_message(user_id,
                                        security_scan.report_text(report))
        if report.completed and not report.affected:
            await bot_instance.send_message(
                user_id, "Автокомпіляцію вікі тепер можна вмикати: постав "
                "<code>AUTO_WIKI_COMPILE_ENABLED=true</code> у змінних "
                "Railway. /wiki_build уже доступний.")
    except Exception:
        logger.exception("kb security scan failed")
        try:
            await bot_instance.send_message(
                user_id, "🔒 Скан перервався помилкою. Позначку «перевірено» "
                "НЕ поставлено — запусти /kb_security_scan ще раз (він "
                "ідемпотентний, повторний запуск безпечний).")
        except Exception:
            pass


@router.message(Command("kb_quarantine"))
async def cmd_kb_quarantine(message: Message) -> None:
    """Owner-only: WHICH sources are quarantined (titles/dates/categories,
    never content) — the walk-list for rotating credentials."""
    if not _is_owner(message):
        return
    from app.core import security_scan
    async with database.session() as db:
        listing = await security_scan.quarantine_listing(
            db, message.from_user.id)
    for chunk in security_scan.quarantine_text(listing):
        await message.answer(chunk)


@router.message(Command("kb_security_scan"))
async def cmd_kb_security_scan(message: Message) -> None:
    if not _is_owner(message):
        return
    import asyncio as _asyncio
    await message.answer(
        "🔒 Стартую локальну перевірку бази знань на паролі/токени/ключі.\n"
        "Це детермінований код на цій же машині — жодного виклику до "
        "OpenAI, Anthropic, вебу чи конекторів. Нічого не видаляю: знайдене "
        "переводжу в карантин (можна повернути). Відпишу лише цифрами.")
    _asyncio.create_task(_security_scan_job(message.from_user.id))


# ---------- knowledge intake: files & forwards ----------

ALLOWED_DOC_EXT = (".pdf", ".docx", ".txt", ".md", ".vtt", ".srt", ".csv", ".xlsx")

# Says what happened and what to do; never quotes what triggered it.
_QUARANTINE_MSG = (
    "🔒 <b>{name}</b> — у карантині: у файлі є технічний секрет "
    "(API-ключ / токен / приватний ключ).\n"
    "Текст НЕ збережено, НЕ проіндексовано і нікуди не відправлено.\n\n"
    "Логіни й паролі до кабінетів партнерів я зберігаю нормально — блокуються "
    "лише технічні ключі. Прибери такий ключ із файлу й надішли ще раз, або "
    "тримай його там, де він виданий.")


async def _compile_one(message: Message, document, domain) -> None:
    """Compile a freshly ingested document into wiki pages (best effort).

    Three conditions, all required (R6.1A §9): the feature flag is on, the
    local security scan of the base has completed, and this document is not
    quarantined. Autonomous compilation was how one credential spreadsheet
    became five permanent pages — it does not restart by default.
    """
    if document is None:
        return
    if not settings.auto_wiki_compile_enabled:
        return
    from app.core import security, wiki
    if getattr(document, "status", "") == "quarantined":
        return
    try:
        async with database.session() as db:
            if not await security.scan_complete(db):
                return
            document = await db.merge(document)
            if document.status == "quarantined":
                return
            outcome = await wiki.compile_document(
                db, user_id=message.from_user.id, document=document, domain=domain)
    except Exception:
        logger.exception("auto wiki compile failed")
        return
    if outcome.pages:
        created = [s for s, st in outcome.pages if st == "created"]
        updated = [s for s, st in outcome.pages if st == "updated"]
        bits = []
        if created:
            bits.append("нові сторінки: " + ", ".join(created[:4]))
        if updated:
            bits.append("оновлено: " + ", ".join(updated[:4]))
        await message.answer("📚 Вікі: " + " · ".join(bits) + " (/wiki)")


async def _handle_transcript_file(message: Message, name: str, text: str) -> None:
    import html as _html
    await message.answer("📝 Читаю транскрипт і готую підсумок…")
    async with database.session() as db:
        out = await orch.handle_transcript(
            db, user_id=message.from_user.id, title=name, text=text,
            source_ref=name)
    if out["ingest"].status == "duplicate":
        await message.answer("📚 Цей транскрипт уже розібраний раніше ✅")
        return
    if out["ingest"].status != "indexed":
        await message.answer("📄 Не вдалося обробити транскрипт, спробуй ще раз.")
        return
    digest = out["digest"]
    if not digest:
        await message.answer(
            f"📚 Додав транскрипт у базу знань ({out['ingest'].chunks} фр.), "
            "але підсумок скласти не вдалося — можеш спитати мене про зміст.")
        return
    lines = [f"📝 <b>Підсумок зустрічі</b> · {_html.escape(name)}",
             _html.escape(digest["summary"])]
    if digest["decisions"]:
        lines.append("\n✅ <b>Рішення:</b>")
        lines += [f" • {_html.escape(d)}" for d in digest["decisions"]]
    others = [a for a in digest["actions"] if a["who"] != "me"]
    if others:
        lines.append("\n👥 <b>Домовленості інших:</b>")
        lines += [f" • {_html.escape(a['who_name'] or 'Хтось')}: "
                  f"{_html.escape(a['title'])}" for a in others]
    lines.append(f"\n📚 У базі знань ({out['ingest'].chunks} фр.) — можеш питати про зміст.")
    await message.answer("\n".join(lines))
    for p in out["proposals"]:
        await message.answer(proposal_card(p), reply_markup=_proposal_kb(p.id, p.version))


async def _lab_from_file(message: Message, file_id: str, name: str) -> None:
    """R17c: a lab report → medical card (never the knowledge base)."""
    from app.core import doctor
    await message.answer("🧪 Читаю аналізи — до хвилини…")
    try:
        file = await message.bot.get_file(file_id)
        url = f"https://api.telegram.org/file/bot{settings.telegram_bot_token}/{file.file_path}"
        async with httpx.AsyncClient(timeout=120) as client:
            data = (await client.get(url)).content
        async with database.session() as db:
            text = await doctor.handle_lab(db, message.from_user.id, name, data)
    except Exception:
        logger.exception("doctor: lab report failed")
        text = "Не вдалося обробити аналізи, спробуй ще раз."
    for part in doctor.split_message(text):
        await send_html(bot_instance, message.chat.id, part)


def _lab_caption(caption) -> bool:
    from app.core import doctor
    return doctor.is_lab_caption(caption)


@router.message(F.photo, F.caption.func(_lab_caption), F.chat.type == "private")
async def on_lab_photo(message: Message) -> None:
    """R17c: a photo of lab results with «/lab» / «аналіз» in the caption.
    Any other captioned photo never matches and goes on as before."""
    if not _is_owner(message):
        return
    await _lab_from_file(message, message.photo[-1].file_id, "lab.jpg")


@router.message(F.document, F.chat.type == "private")
async def on_document(message: Message) -> None:
    if not _is_owner(message):
        return
    from app.core import doctor, meetings
    from app.core.ingest import IngestError, extract_text, ingest_document
    doc = message.document
    name = (doc.file_name or "file").strip()
    if doctor.is_lab_caption(message.caption) and name.lower().endswith(
            (".pdf", ".jpg", ".jpeg", ".png")):
        await _lab_from_file(message, doc.file_id, name)
        return
    if not name.lower().endswith(ALLOWED_DOC_EXT):
        await message.answer("Підтримую pdf, docx, xlsx, csv, txt, md і "
                             "транскрипти vtt/srt — цей формат поки ні.")
        return
    if doc.file_size and doc.file_size > 15 * 1024 * 1024:
        await message.answer("Файл завеликий (ліміт 15 МБ)")
        return
    domain = await _active_domain(message.from_user.id)   # request-start snapshot
    try:
        file = await message.bot.get_file(doc.file_id)
        url = f"https://api.telegram.org/file/bot{settings.telegram_bot_token}/{file.file_path}"
        async with httpx.AsyncClient(timeout=120) as client:
            data = (await client.get(url)).content
        if name.lower().endswith(".xlsx"):
            from app.core.ingest import ingest_xlsx_by_sheets
            async with database.session() as db:
                results = await ingest_xlsx_by_sheets(
                    db, user_id=message.from_user.id, domain=domain, filename=name,
                    data=data, source_type="telegram_file", source_ref=name)
            indexed = sum(1 for r in results if r.status == "indexed")
            dups = sum(1 for r in results if r.status == "duplicate")
            blocked = sum(1 for r in results if r.status == "quarantined")
            await message.answer(
                f"📚 Таблиця <b>{name}</b>: проіндексував {indexed} аркуш(ів)"
                + (f", вже було {dups}" if dups else "")
                + ". Тепер можеш питати про її зміст."
                + (f"\n\n🔒 Аркушів у карантині: {blocked} — там паролі/токени. "
                   "Їх не збережено і не проіндексовано. Тримай доступи в "
                   "менеджері паролів." if blocked else ""))
            return
        text = extract_text(name, data)
        if meetings.looks_like_transcript(name):
            await _handle_transcript_file(message, name, text)
            return
        async with database.session() as db:
            result = await ingest_document(
                db, user_id=message.from_user.id, domain=domain, title=name,
                text=text, source_type="telegram_file", source_ref=name)
    except IngestError as e:
        await message.answer(f"📄 {e}")
        return
    except Exception:
        logger.exception("document ingest failed")
        await message.answer("📄 Не вдалося обробити файл, спробуй ще раз.")
        return
    if result.status == "quarantined":
        await message.answer(_QUARANTINE_MSG.format(name=name))
    elif result.status == "duplicate":
        await message.answer(f"📚 «{name}» вже є в базі знань ✅")
    else:
        await message.answer(
            f"📚 Додав у базу знань ({domain_label(domain)}): <b>{name}</b> "
            f"({result.chunks} фрагментів).\n"
            "Тепер можеш просто спитати мене про його зміст.")
        await _compile_one(message, result.document, domain)


def _forward_title(message: Message) -> str:
    origin = message.forward_origin
    try:
        t = origin.type
        if t == "user":
            return f"Пересилка від {origin.sender_user.full_name}"
        if t == "channel":
            return f"Пересилка з «{origin.chat.title}»"
        if t == "hidden_user":
            return f"Пересилка від {origin.sender_user_name}"
        if t == "chat":
            return f"Пересилка з «{origin.sender_chat.title}»"
    except AttributeError:
        pass
    return "Переслане повідомлення"


@router.message(F.forward_origin, F.text | F.caption, F.chat.type == "private")
async def on_forward(message: Message) -> None:
    if not _is_owner(message):
        return
    from app.core.ingest import ingest_document
    content = message.text or message.caption or ""
    if len(content.strip()) < 25:
        await message.answer("У пересилці замало тексту, щоб її зберегти.")
        return
    title = _forward_title(message)
    domain = await _active_domain(message.from_user.id)   # request-start snapshot
    try:
        async with database.session() as db:
            result = await ingest_document(
                db, user_id=message.from_user.id, domain=domain,
                title=f"{title} ({message.date.strftime('%d.%m.%Y')})",
                text=content, source_type="telegram_forward",
                source_ref=str(message.message_id))
    except Exception:
        logger.exception("forward ingest failed")
        await message.answer("Не вдалося зберегти пересилку.")
        return
    if result.status == "quarantined":
        await message.answer(_QUARANTINE_MSG.format(name=title))
    elif result.status == "duplicate":
        await message.answer("📚 Це вже є в базі знань ✅")
    elif result.status == "indexed":
        await message.answer(f"📚 Зберіг у базу знань ({title.lower()})")
    else:
        await message.answer("Не вийшло проіндексувати цей текст.")


# ---------- notes: text & voice ----------

_CAL_ACTION_LABEL = {"decline": ("Скасувати участь", "🙅"),
                     "accept": ("Підтвердити участь", "🙋"),
                     "tentative": ("Позначити «можливо»", "🤔")}


def _cal_when(start_str: str) -> str:
    from datetime import datetime as _dt
    from zoneinfo import ZoneInfo as _zi
    try:
        return _dt.fromisoformat(start_str).astimezone(
            _zi(settings.tz_name)).strftime("%d.%m %H:%M")
    except ValueError:
        return start_str[:10]


async def _send_cal_action_cards(message: Message, actions: list) -> None:
    import html as _html
    for p in actions:
        label, emoji = _CAL_ACTION_LABEL.get(p.action, ("Змінити участь", "📅"))
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=f"✅ {label}", callback_data=f"cr:{p.id}"),
            InlineKeyboardButton(text="❌ Ні", callback_data=f"cx:{p.id}"),
        ]])
        await message.answer(
            f"{emoji} <b>{label}?</b>\n"
            f"📅 {_html.escape(p.summary)}\n🕐 {_cal_when(p.start_str)}\n\n"
            "<i>Організатора буде повідомлено — як при відповіді в Google "
            "Calendar. Нічого не зміню без підтвердження.</i>",
            reply_markup=kb)


async def _send_cal_create_card(message: Message, pending, accounts: list) -> None:
    import html as _html
    from zoneinfo import ZoneInfo as _zi
    tz = _zi(settings.tz_name)
    start = pending.start_at.astimezone(tz)
    end = pending.end_at.astimezone(tz)
    when = f"{start.strftime('%a %d.%m %H:%M')}–{end.strftime('%H:%M')}"
    if len(accounts) == 1:
        rows = [[InlineKeyboardButton(text="✅ Створити подію",
                                      callback_data=f"ce:{pending.id}:0")]]
    else:
        rows = [[InlineKeyboardButton(text=f"📅 У {email}",
                                      callback_data=f"ce:{pending.id}:{i}")]
                for i, email in accounts[:3]]
    rows.append([InlineKeyboardButton(text="❌ Не треба",
                                      callback_data=f"cq:{pending.id}")])
    await message.answer(
        f"➕ <b>Нова подія в календарі?</b>\n"
        f"📅 {_html.escape(pending.title)}\n🕐 {when}\n\n"
        "<i>Без запрошених — лише твій календар. Нічого не створю без "
        "підтвердження.</i>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


async def _voice_enabled(user_id: int) -> bool:
    from app.models import AppState
    async with database.session() as db:
        state = await db.get(AppState, f"voice_{user_id}")
    return state.value != "off" if state else True  # default on


@router.message(Command("voice"))
async def cmd_voice(message: Message) -> None:
    if not _is_owner(message):
        return
    from app.models import AppState
    user_id = message.from_user.id
    async with database.session() as db:
        state = await db.get(AppState, f"voice_{user_id}") or AppState(
            key=f"voice_{user_id}", value="on")
        state.value = "off" if state.value != "off" else "on"
        db.add(state)
        await db.commit()
        now_on = state.value == "on"
    await message.answer(
        "🔊 Голосові відповіді УВІМКНЕНО — на голосове відповім і текстом, "
        "і голосом (короткі відповіді)." if now_on else
        "🔇 Голосові відповіді вимкнено — відповідатиму лише текстом. "
        "Увімкнути знову: /voice")


async def _process_note(message: Message, text: str, prefix: str = "",
                        want_voice: bool = False) -> None:
    try:
        await message.bot.send_chat_action(message.chat.id, "typing")
    except Exception:
        pass
    dedupe = f"tg:{message.chat.id}:{message.message_id}"
    async with database.session() as db:
        outcome = await orch.handle_note(
            db, user_id=message.from_user.id, text=text, dedupe_key=dedupe)
    if outcome.kind == "duplicate":
        return  # replayed update — already processed, stay silent
    if outcome.kind == "blocked":
        # nothing was stored, nothing was sent to a model, nothing is echoed
        await message.answer(outcome.reply or "")
        return
    if outcome.kind == "proposal" and outcome.proposal:
        await message.answer(prefix + proposal_card(outcome.proposal),
                             reply_markup=_proposal_kb(outcome.proposal.id,
                                                       outcome.proposal.version))
        return
    if outcome.kind == "cal_actions" and outcome.cal_actions:
        await _send_cal_action_cards(message, outcome.cal_actions)
        return
    if outcome.kind == "cal_create" and outcome.cal_create:
        await _send_cal_create_card(message, outcome.cal_create,
                                    outcome.cal_accounts or [])
        return
    if outcome.kind == "new_draft" and outcome.draft:
        import html as _html
        d = outcome.draft
        accounts = outcome.cal_accounts or []
        if len(accounts) <= 1:
            rows = [[InlineKeyboardButton(text="💾 Створити чернетку в Gmail",
                                          callback_data=f"dm:{d.id}")]]
        else:
            rows = [[InlineKeyboardButton(text=f"💾 З {email}",
                                          callback_data=f"de:{d.id}:{i}")]
                    for i, email in accounts[:3]]
        rows.append([InlineKeyboardButton(text="❌ Відхилити",
                                          callback_data=f"dx:{d.id}")])
        await message.answer(
            f"📧 <b>Новий лист (чернетка)</b>\n<b>Кому:</b> {_html.escape(d.to_addr)}\n"
            f"<b>Тема:</b> {_html.escape(d.subject)}\n\n{_html.escape(d.body[:2500])}\n\n"
            "<i>Нічого не надсилаю — створю лише чернетку в Gmail, "
            "надішлеш сам.</i>",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
        return
    import html as _html
    if outcome.kind == "note":
        await message.answer(
            f"{prefix}🧠 Запам'ятав (кандидат): {_html.escape(outcome.reply or '')}")
        return
    safe = _html.escape(outcome.reply or "Записав ✅")
    for i in range(0, len(safe), 3900):  # Telegram message limit
        await message.answer((prefix if i == 0 else "") + safe[i:i + 3900])
    if want_voice and outcome.kind == "chat":
        from app.core import tts
        # Speak the plain text, not the markup: `speech` when the answer said
        # something different from what the card shows (the English coach),
        # otherwise the reply with its tags and entities stripped.
        spoken = tts.speakable(outcome.speech or outcome.reply or "")
        if tts.should_speak(spoken, True):
            audio = await tts.synthesize(spoken)
            if audio:
                from aiogram.types import BufferedInputFile
                try:
                    await message.answer_voice(
                        BufferedInputFile(audio, filename="dan_os.ogg"))
                except Exception:
                    logger.exception("voice reply send failed")


@router.message(F.voice, F.chat.type == "private")
async def on_voice(message: Message) -> None:
    if not _is_owner(message):
        return
    if message.voice.file_size and message.voice.file_size > 20 * 1024 * 1024:
        await message.answer("Голосове завелике (ліміт 20 МБ)")
        return
    try:
        file = await message.bot.get_file(message.voice.file_id)
        url = f"https://api.telegram.org/file/bot{settings.telegram_bot_token}/{file.file_path}"
        async with httpx.AsyncClient(timeout=60) as client:
            audio = (await client.get(url)).content
        text = await get_transcriber().transcribe(audio)
    except TranscriptionError as e:
        await message.answer(f"🎙 {e}")
        return
    except Exception:
        logger.exception("voice processing failed")
        await message.answer("🎙 Не вдалося обробити голосове, спробуй ще раз.")
        return
    import html as _html
    from app.core import security
    # HONEST LIMIT (R6.1A.1): the audio ALREADY went to the STT provider before
    # this line — DAN.OS cannot scan speech it has not transcribed yet. What the
    # gate can still do is stop the TEXT from being echoed, stored, embedded or
    # sent to the chat model. See docs/DECISIONS.md «voice STT exception».
    if security.scan(text).blocked:
        await message.answer(
            "🎙 Розшифрував, але у сказаному є технічний секрет "
            "(ключ/токен), тому я не показую текст і нічого не зберігаю.\n\n"
            "⚠️ Врахуй: аудіо вже пішло в сервіс розпізнавання — секрети "
            "краще не диктувати взагалі.")
        return
    await _process_note(message, text,
                        prefix=f"🎙 <i>Розчув:</i> {_html.escape(text)}\n\n",
                        want_voice=await _voice_enabled(message.from_user.id))


# ---------- English coach (R7) ----------
# A personal-domain capability, symmetric with TravelON being travelon-only:
# learning data never becomes context for a business answer, and a business
# question never lands in the middle of a speaking drill.

def _en_hub_kb(talking: bool) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text="▶️ Сесія", callback_data="en:go"),
             InlineKeyboardButton(
                 text=("⏹ Завершити розмову" if talking else "💬 Розмова"),
                 callback_data=("en:stop" if talking else "en:talk"))],
            [InlineKeyboardButton(text="📈 Прогрес", callback_data="en:prog"),
             InlineKeyboardButton(text="📚 План", callback_data="en:plan")]]
    return InlineKeyboardMarkup(inline_keyboard=rows)


# Every card button carries the queue position it was drawn for. A card that
# scrolled up the chat keeps its buttons forever; without the position, a tap
# on an old card would grade whatever happens to be current — mis-scoring a
# phrase he never saw and skipping one he did. Same guard covers a double-tap.
def _en_show_kb(pos: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="👀 Показати", callback_data=f"en:show:{pos}")]])


def _en_grade_kb(pos: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="❌ Не згадав",
                             callback_data=f"en:g:again:{pos}"),
        InlineKeyboardButton(text="😐 Важко", callback_data=f"en:g:hard:{pos}"),
        InlineKeyboardButton(text="✅ Знаю", callback_data=f"en:g:good:{pos}")]])


def _en_next_kb(pos: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="Далі →", callback_data=f"en:g:good:{pos}")]])
_EN_DONE_KB = InlineKeyboardMarkup(inline_keyboard=[[
    InlineKeyboardButton(text="💬 Розмова", callback_data="en:talk"),
    InlineKeyboardButton(text="🇬🇧 Меню", callback_data="en:hub")]])
_EN_SWITCH_KB = InlineKeyboardMarkup(inline_keyboard=[[
    InlineKeyboardButton(text="🏠 Перемкнути на Особисте",
                         callback_data="dom:personal")]])
_EN_WRONG_DOMAIN = (
    "🇬🇧 Англійська живе в домені <b>🏠 Особисте</b> — там її дані й "
    "прогрес, і туди не дістає ані TravelON, ані tech.")


def _en_stale(prof, parts: list[str], idx: int) -> bool:
    """True when the button belongs to a card the session has already passed."""
    if len(parts) <= idx:
        return False               # a button from before this guard existed
    try:
        return int(parts[idx]) != (prof.drill or {}).get("pos", -1)
    except ValueError:
        return True


async def _en_ready(user_id: int) -> bool:
    """True iff the active domain is personal. The coach is not offered
    elsewhere — the same boundary TravelON tools have, in the other direction."""
    return await _active_domain(user_id) == Domain.PERSONAL


async def _en_send_card(target, prof, db) -> bool:
    """Draw the card at the cursor. Returns False when the queue is empty."""
    card = await english.current_card(db, prof)
    if card is None:
        return False
    if card["kind"] == "gone":       # item deleted mid-session — skip it
        await english.advance(db, prof, "good")
        return await _en_send_card(target, prof, db)
    pos = (prof.drill or {}).get("pos", 0)
    kb = (_en_show_kb(pos) if card["kind"] == "ask"
          else _en_next_kb(pos) if card["kind"] == "new" else _en_grade_kb(pos))
    await target(card["text"], reply_markup=kb)
    return True


@router.message(Command("power"))
async def cmd_power(message: Message) -> None:
    """R8: is there grid power at home right now (Deye stations)."""
    if not _is_owner(message):
        return
    from app.core import power
    await run_power(force=True)   # refresh first: pinned card + fresh mail
    async with database.session() as db:
        text = await power.status_text(db)
    await message.answer(text)


@router.message(Command("usage"))
async def cmd_usage(message: Message) -> None:
    """R9: what the bot costs — `/usage` (7 days) or `/usage 30`."""
    if not _is_owner(message):
        return
    from app.core import usage
    args = (message.text or "").split()[1:]
    days = next((int(a) for a in args if a.isdigit()), 7)
    async with database.session() as db:
        text = await usage.report(db, days)
    await send_html(bot_instance, message.chat.id, text)


@router.message(Command("energy"))
async def cmd_energy(message: Message) -> None:
    """R8.2: today's energy (+ week; `/energy month` adds month-to-date)."""
    if not _is_owner(message):
        return
    import copy
    from datetime import datetime, timezone
    from app.core import deye_api, energy, power
    if not deye_api.enabled():
        await message.answer("Deye API не підключено (змінні DEYE_* у Railway).")
        return
    low = (message.text or "").lower()
    period = ("prev" if any(w in low for w in ("prev", "минулий", "попередній"))
              else "month" if "month" in low or "місяць" in low else "day")
    await message.answer("⏳ Збираю дані Deye…")
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    async with database.session() as db:
        state = copy.deepcopy(await power.load(db))  # read-only: the tick owns writes
    live = await deye_api.live()
    day_start = power._day_start_ms(now_ms)
    t_min, _ = power.off_minutes(state, day_start, now_ms)
    w_min, _ = power.off_minutes(state, day_start - 6 * power.DAY_MS, now_ms)
    if period == "day":
        text = await energy.build_report(state, now_ms, t_min, w_min, live)
    else:
        from datetime import date as _date, timedelta as _td
        from app.core import energy_money
        today = energy.local(now_ms).date()
        ref = today.replace(day=1) - _td(days=1) if period == "prev" else today
        text = await energy_money.build_month(state, ref.year, ref.month, now_ms,
                                              deye_api.station_names() or list(live))
    await send_html(bot_instance, message.chat.id, text)


def _ph_kb(year: int, month: int, sheet_url: str | None) -> InlineKeyboardMarkup:
    from app.core.energy_money import MONTHS_UA
    prev_y, prev_m = (year, month - 1) if month > 1 else (year - 1, 12)
    first = (InlineKeyboardButton(text="📊 Google Таблиця", url=sheet_url) if sheet_url
             else InlineKeyboardButton(text="📊 Вести в Google Таблиці", callback_data="ps:new"))
    return InlineKeyboardMarkup(inline_keyboard=[[
        first,
        InlineKeyboardButton(text=f"🧾 {MONTHS_UA[prev_m].capitalize()}",
                             callback_data=f"ph:m:{prev_y}-{prev_m:02d}"),
    ]])


async def _phases_state():
    import copy
    from app.core import power
    async with database.session() as db:
        return copy.deepcopy(await power.load(db))  # read-only: the tick owns writes


async def _sheet_url() -> str | None:
    from app.core import phase_sheet
    async with database.session() as db:
        return await phase_sheet.link(db)


async def _phases_month(chat_id: int, year: int, month: int) -> None:
    """A month's phase report on demand (+ the Google Sheet link)."""
    from datetime import datetime, timezone
    from app.core import phases
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    state = await _phases_state()
    url = await _sheet_url()
    sent = False
    for st in phases.labels():
        await phases.ensure_month(state, st, year, month, now_ms)
        text = phases.month_text(state, st, year, month, now_ms)
        if text:
            await send_html(bot_instance, chat_id, text + "\n" + phases.sheet_line(url))
            sent = True
    if not sent:
        await bot_instance.send_message(chat_id, "Даних по фазах за цей місяць немає.")


@router.message(Command("phases"))
async def cmd_phases(message: Message) -> None:
    """R13: per-phase load of a three-phase station — now, today, the month
    so far (`/phases prev` — last month's report)."""
    if not _is_owner(message):
        return
    from datetime import datetime, timedelta, timezone
    from app.core import deye_api, phases
    if not deye_api.enabled() or not phases.labels():
        await message.answer("Фази не налаштовані (POWER_PHASES / DEYE_* у Railway).")
        return
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    today = datetime.fromtimestamp(now_ms / 1000, phases._tz()).date()
    low = (message.text or "").lower()
    await message.answer("⏳ Збираю дані Deye по фазах…")
    if any(w in low for w in ("prev", "минулий", "попередній")):
        ref = today.replace(day=1) - timedelta(days=1)
        await _phases_month(message.chat.id, ref.year, ref.month)
        return
    state = await _phases_state()
    by, readings = await phases.live_readings()
    url = await _sheet_url()
    for st in phases.labels():
        text = await phases.overview(state, st, now_ms, by, readings)
        await send_html(bot_instance, message.chat.id, text,
                        reply_markup=_ph_kb(today.year, today.month, url))


async def _ph_callback(cb: CallbackQuery, parts: list[str]) -> None:
    try:
        year, month = (int(x) for x in parts[2].split("-"))
    except (IndexError, ValueError):
        await cb.answer("Невідома дія")
        return
    await cb.answer("⏳ Готую…")
    if parts[1] == "x":   # old «Excel» button — the log lives in Google Sheets now
        await cb.message.answer("Тепер по днях — у Google Таблиці: /phases_sheet")
        return
    await _phases_month(cb.message.chat.id, year, month)


def _ps_kb(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Створити таблицю", callback_data=f"ps:ok:{token}"),
        InlineKeyboardButton(text="❌ Ні", callback_data="ps:no"),
    ]])


async def _phases_sheet_flow(chat_id: int, user_id: int) -> None:
    from datetime import datetime, timezone
    from app.core import phase_sheet
    from app.core.domains import Domain
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    async with database.session() as db:
        res = await phase_sheet.preview(db, user_id, now_ms)
    kb = None
    if res["state"] == "preview":
        kb = _ps_kb(res["token"])
    elif res["state"] in ("reconnect", "no_account"):
        # the phases are personal-domain data: the account is the personal one
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="🔐 Дозволити Google Таблиці",
            url=google_client.auth_url(user_id, Domain.PERSONAL))]])
    await send_html(bot_instance, chat_id, res["text"], reply_markup=kb)


@router.message(Command("phases_sheet"))
async def cmd_phases_sheet(message: Message) -> None:
    """R13.4: keep the phases of Дом in a Google Sheet (preview → button).
    /phases_sheet stop — stop updating (the file stays)."""
    if not _is_owner(message):
        return
    from app.core import phase_sheet
    if "stop" in (message.text or "").lower():
        async with database.session() as db:
            await message.answer(await phase_sheet.stop(db))
        return
    await _phases_sheet_flow(message.chat.id, message.from_user.id)


async def _ps_callback(cb: CallbackQuery, parts: list[str]) -> None:
    from datetime import datetime, timezone
    from app.core import phase_sheet
    await cb.answer()
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    if len(parts) > 1 and parts[1] == "new":
        await _phases_sheet_flow(cb.message.chat.id, cb.from_user.id)
        return
    if len(parts) > 2 and parts[1] == "ok":
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        async with database.session() as db:
            text, _ = await phase_sheet.apply(db, cb.from_user.id, parts[2], now_ms)
        await send_html(bot_instance, cb.message.chat.id, text)
        return
    await cb.message.answer("Скасовано — таблицю не створював.")


def _sc_kb(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Увімкнути", callback_data=f"sc:ok:{token}"),
        InlineKeyboardButton(text="❌ Ні", callback_data="sc:no"),
    ]])


@router.message(Command("smartcharge"))
async def cmd_smartcharge(message: Message) -> None:
    """R14: smart charging of Дом — 60 % floor, weather-based night charge,
    soft start after outages. /smartcharge [off | skip]"""
    if not _is_owner(message):
        return
    from datetime import datetime, timezone
    from app.core import smartcharge
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    low = (message.text or "").lower()
    async with database.session() as db:
        if " off" in low or "stop" in low:
            await message.answer(await smartcharge.disable(db, now_ms))
            return
        if "skip" in low:
            await message.answer(await smartcharge.skip_tonight(db, now_ms))
            return
        if "status" in low:
            sc = await smartcharge.load(db)
            await db.commit()
            await send_html(bot_instance, message.chat.id, smartcharge.status_text(sc, now_ms))
            return
        res = await smartcharge.preview(db, now_ms)
    await send_html(bot_instance, message.chat.id, res["text"],
                    reply_markup=_sc_kb(res["token"]) if res.get("ok") else None)


async def _sc_callback(cb: CallbackQuery, parts: list[str]) -> None:
    from datetime import datetime, timezone
    from app.core import smartcharge
    await cb.answer()
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    if len(parts) > 2 and parts[1] == "ok":
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        async with database.session() as db:
            text = await smartcharge.apply(db, parts[2], now_ms)
        await cb.message.answer(text)
        return
    await cb.message.answer("Скасовано — в інверторі нічого не міняв.")


def _pc_kb(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Зарядити", callback_data=f"pc:ok:{token}"),
        InlineKeyboardButton(text="❌ Ні", callback_data="pc:no"),
    ]])


@router.message(Command("precharge"))
async def cmd_precharge(message: Message) -> None:
    """R8.2: grid pre-charge to 100 % for N hours (preview → button).
    /precharge [години] [станція] · /precharge stop"""
    if not _is_owner(message):
        return
    from datetime import datetime, timezone
    from app.core import power, precharge
    args = (message.text or "").split()[1:]
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    async with database.session() as db:
        if args and args[0].lower() in ("stop", "стоп"):
            pc = await precharge.load(db)
            text = await precharge.stop(pc)
            await precharge.save(db, pc)
            await message.answer(text)
            return
        hours = next((int(a) for a in args if a.isdigit()), 2)
        name = next((a for a in args if not a.isdigit()), None)
        stations = (await power.load(db)).get("stations", {})
        pc = await precharge.load(db)
        res = await precharge.preview(pc, stations, name, hours, now_ms)
        await precharge.save(db, pc)
    await message.answer(res["text"], reply_markup=_pc_kb(res["token"]) if res["ok"] else None)


async def _pc_callback(cb: CallbackQuery, parts: list[str]) -> None:
    from datetime import datetime, timezone
    from app.core import precharge
    from app.core.audit import audit
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    async with database.session() as db:
        pc = await precharge.load(db)
        if len(parts) > 2 and parts[1] == "ok":
            text = await precharge.apply(pc, parts[2], now_ms)
            if pc.get("precharge"):
                await audit(db, actor="owner", action="inverter.precharge", policy_level="L3",
                            resource_type="inverter", resource_id=pc["precharge"]["name"],
                            order=pc["precharge"].get("order"))
        else:
            pc.pop("precharge_pending", None)
            text = "Скасовано — розклад не змінювали."
        await precharge.save(db, pc)
    await cb.answer()
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await cb.message.answer(text)


@router.message(Command("english"))
async def cmd_english(message: Message) -> None:
    """The English hub: where he is in the plan and what he can do right now."""
    if not _is_owner(message):
        return
    user_id = message.from_user.id
    if not await _en_ready(user_id):
        await message.answer(_EN_WRONG_DOMAIN, reply_markup=_EN_SWITCH_KB)
        return
    async with database.session() as db:
        prof = await english.get_profile(db, user_id)
        st = await english.stats(db, user_id, english.today_local())
        talking = prof.talk_started_at is not None and not english.talk_expired(prof)
        text = english.hub_card(prof, st)
        await db.commit()
    await message.answer(text, reply_markup=_en_hub_kb(talking))


@router.message(Command("english_stop"))
async def cmd_english_stop(message: Message) -> None:
    if not _is_owner(message):
        return
    async with database.session() as db:
        prof = await db.get(EnglishProfile, message.from_user.id)
        if prof is None or prof.talk_started_at is None:
            await message.answer("Активної розмови немає. Почати: /english")
            return
        text = await english.end_talk(db, prof)
        await db.commit()
    await message.answer(text, reply_markup=_EN_DONE_KB)


async def _en_callback(cb: CallbackQuery, user_id: int, parts: list[str]) -> None:
    """All English buttons. Every branch re-checks the domain: a button from an
    old message must not reach personal data after a /domain switch."""
    sub = parts[1] if len(parts) > 1 else ""
    if not await _en_ready(user_id):
        await cb.answer("Спершу 🏠 Особисте")
        await cb.message.answer(_EN_WRONG_DOMAIN, reply_markup=_EN_SWITCH_KB)
        return
    async with database.session() as db:
        prof = await english.get_profile(db, user_id)

        if sub == "hub":
            st = await english.stats(db, user_id, english.today_local())
            talking = (prof.talk_started_at is not None
                       and not english.talk_expired(prof))
            text = english.hub_card(prof, st)
            await db.commit()
            await cb.answer()
            await cb.message.answer(text, reply_markup=_en_hub_kb(talking))
            return

        if sub == "plan":
            text = english.plan_card(prof)
            await db.commit()
            await cb.answer()
            await cb.message.answer(text)
            return

        if sub == "prog":
            text = await english.progress_card(db, prof)
            await db.commit()
            await cb.answer()
            await cb.message.answer(text)
            return

        if sub == "talk":
            text = await english.start_talk(db, prof)
            await db.commit()
            await cb.answer()
            await cb.message.answer(text)
            return

        if sub == "stop":
            text = await english.end_talk(db, prof)
            await db.commit()
            await cb.answer()
            await cb.message.answer(text, reply_markup=_EN_DONE_KB)
            return

        if sub == "go":
            drill = await english.start_session(db, prof)
            if not drill.get("q"):
                await db.commit()
                await cb.answer()
                await cb.message.answer(
                    "Сьогодні повторювати нічого, і нові фрази теж вичерпані. "
                    "Найкорисніше зараз — розмова.", reply_markup=_EN_DONE_KB)
                return
            ok = await _en_send_card(cb.message.answer, prof, db)
            await db.commit()
            await cb.answer()
            if not ok:
                await cb.message.answer("Черга порожня.", reply_markup=_EN_DONE_KB)
            return

        if sub == "show":
            if _en_stale(prof, parts, 2):
                await cb.answer("Ця картка вже пройдена")
                return
            await english.reveal(db, prof)
            card = await english.current_card(db, prof)
            pos = (prof.drill or {}).get("pos", 0)
            await db.commit()
            await cb.answer()
            if card is None:
                await cb.message.answer("Сесію вже завершено.",
                                        reply_markup=_EN_DONE_KB)
                return
            await cb.message.edit_text(card["text"],
                                       reply_markup=_en_grade_kb(pos))
            return

        if sub == "g":
            if _en_stale(prof, parts, 3):
                await cb.answer("Ця картка вже пройдена")
                return
            grade = parts[2] if len(parts) > 2 else "good"
            more = await english.advance(db, prof, grade)
            if more:
                ok = await _en_send_card(cb.message.answer, prof, db)
                await db.commit()
                await cb.answer()
                if not ok:
                    await cb.message.answer("Черга порожня.",
                                            reply_markup=_EN_DONE_KB)
                return
            res = await english.finish_session(db, prof)
            text = english.session_summary(res)
            await db.commit()
            await cb.answer("Готово")
            await cb.message.answer(text, reply_markup=_EN_DONE_KB)
            return

    await cb.answer("Невідома дія")


@router.message(F.text & ~F.text.startswith("/"), F.chat.type == "private")
async def on_text(message: Message) -> None:
    if not _is_owner(message):
        logger.info("Ignored message from non-owner user_id=%s",
                    message.from_user.id if message.from_user else "?")
        return
    await _process_note(message, message.text)


@router.message(F.caption, F.chat.type == "private")
async def on_media_caption(message: Message) -> None:
    """Photo/video sent directly with a caption — process the caption as a note."""
    if not _is_owner(message):
        return
    await _process_note(message, message.caption)


# Registered AFTER every Command() handler and BEFORE the media catch-all:
# aiogram matches in registration order, so a real command still wins here.
_UNKNOWN_CMD_RE = re.compile(r"^/([A-Za-z0-9_]+)")

_COMMAND_HELP = (
    "<b>Домени:</b> /domain (перемкнути особисте / travelon / tech) · "
    "/domain_audit\n"
    "<b>Задачі й день:</b> /today · /brief · /checkin · /goal · /goals · "
    "/habit · /habits\n"
    "<b>Англійська:</b> /english · /english_stop\n"
    "<b>Ajax на дачі:</b> /ajax_setup — що ввести в застосунку Ajax\n"
    "<b>Вартість:</b> /usage [днів] — токени й $ по функціях і моделях\n"
    "<b>Дім:</b> /power — чи є світло (закріп оновлюється сам) · /power_here — "
    "перенести дашборд у цей чат · /energy "
    "[month | prev] · /phases [prev] — фази: сусід / будинок, рахунок · "
    "/phases_sheet [stop] — фази в Google Таблиці · "
    "/precharge [год] | stop · /smartcharge [off | skip] — мінімум 60%, нічний заряд за "
    "погодою, плавний старт\n"
    "<b>Знання:</b> /kb · /wiki · /wiki_build · /wiki_lint · /drive · "
    "/drive_all · /kb_security_scan · /kb_quarantine\n"
    "<b>Пошта й календар:</b> /reply · /accounts · /connect_google\n"
    "<b>Бізнес:</b> /travelon · /bookings · /order · /travelon_sync\n"
    "<b>Годинник:</b> /watch [код | plan | off] — циферблат fenix\n"
    "<b>Інше:</b> /app · /voice · /start"
)
# Names people reach for that are HTTP endpoints of the service, not commands
_HTTP_ENDPOINT_NAMES = ("health", "healthz", "ready", "live", "metrics",
                        "status", "ping")


@router.message(F.text.startswith("/"), F.chat.type == "private")
async def on_unknown_command(message: Message) -> None:
    """An unknown command is not «media I cannot read».

    The media catch-all used to swallow these, so an obvious typo — or /health,
    which is a URL — produced an answer about photos. Say what happened and
    show what actually exists.
    """
    if not _is_owner(message):
        return
    import html as _html
    match = _UNKNOWN_CMD_RE.match(message.text or "")
    name = match.group(1) if match else ""
    if name.lower() in _HTTP_ENDPOINT_NAMES:
        base = settings.public_url or "https://<домен>"
        await message.answer(
            f"ℹ️ <code>/{_html.escape(name)}</code> — це HTTP-ендпоінт сервісу, "
            "а не команда бота.\n"
            f"Відкрий у браузері: <code>{base}/health/live</code> (версія "
            f"збірки) або <code>{base}/health/ready</code> (база, вебхук, стан "
            "security-скану).\n\n<b>Команди бота:</b>\n" + _COMMAND_HELP)
        return
    await message.answer(
        f"🤔 Команди <code>/{_html.escape(name)}</code> у мене немає.\n\n"
        "<b>Ось що є:</b>\n" + _COMMAND_HELP)


@router.message(F.chat.type == "private")
async def on_other(message: Message) -> None:
    """Unsupported content — say so instead of silence."""
    if not _is_owner(message):
        return
    await message.answer(
        "Це медіа я поки не вмію читати 🙈\n"
        "Розумію: текст, голосові, документи (pdf/docx/txt/md) і пересилки "
        "з текстом чи підписом.")


async def _index_drive_folder(cb: CallbackQuery, user_id: int, folder_id: str) -> None:
    from app.core.ingest import IngestError, extract_text, ingest_document
    if not folder_id:
        await cb.answer("Невідома папка")
        return
    await cb.answer("Індексую папку…")
    domain = await _active_domain(user_id)   # request-start snapshot
    try:
        async with database.session() as db:
            cred = await _drive_account(db, user_id, domain)
            access = await google_client.access_for(db, cred) if cred else None
        if not access:
            await cb.message.answer("Спершу /connect_google")
            return
        files = await google_client.drive_list_files(access, folder_id)
    except Exception:
        logger.exception("drive listing failed")
        await cb.message.answer("Не зміг прочитати папку — перевір доступ: /connect_google")
        return
    if not files:
        await cb.message.answer("У папці немає підтримуваних файлів (pdf/docx/txt/md, Google Docs).")
        return
    added = dups = failed = 0
    for f in files[:20]:
        try:
            name, data = await google_client.drive_download_text_source(access, f)
            text = extract_text(name, data)
            async with database.session() as db:
                result = await ingest_document(
                    db, user_id=user_id, domain=domain, title=name, text=text,
                    source_type="drive", source_ref=f["id"])
            if result.status == "indexed":
                added += 1
            elif result.status == "duplicate":
                dups += 1
            else:
                failed += 1
        except (IngestError, Exception):
            failed += 1
    await cb.message.answer(
        f"📁 Готово: додав <b>{added}</b>, вже було {dups}, не вдалося {failed} "
        f"(з {min(len(files), 20)} файлів). Тепер можеш питати про їх зміст.")


# ---------- callbacks ----------

@router.callback_query()
async def on_callback(cb: CallbackQuery) -> None:
    if not _is_owner(cb):
        await cb.answer()
        return
    parts = (cb.data or "").split(":")
    action = parts[0] if parts else ""
    user_id = cb.from_user.id

    if action == "dr":  # Drive folder id is not a UUID
        await _index_drive_folder(cb, user_id, parts[1] if len(parts) > 1 else "")
        return
    if action == "en":  # English coach buttons — values are not UUIDs
        await _en_callback(cb, user_id, parts)
        return
    if action == "pc":  # R8.2 inverter pre-charge — token, not a UUID
        await _pc_callback(cb, parts)
        return
    if action == "ph":  # R13 phase reports — a month, not a UUID
        await _ph_callback(cb, parts)
        return
    if action == "ps":  # R13.4 phases Google Sheet — token, not a UUID
        await _ps_callback(cb, parts)
        return
    if action == "sc":  # R14 smart charging — token, not a UUID
        await _sc_callback(cb, parts)
        return
    if action == "wp":  # R17b workout plan — token, not a UUID
        await _wp_callback(cb, parts)
        return
    if action == "at":  # R16 attention bus — event id, not a UUID
        await _at_callback(cb, parts)
        return
    if action == "dom":  # domain-switch button — value is not a UUID
        try:
            target = parse_domain(parts[1]) if len(parts) > 1 else None
        except Exception:
            target = None
        if target is None:
            await cb.answer("Невідомий домен")
            return
        await _switch_domain(cb, user_id, target)
        return
    try:
        ref = uuid.UUID(parts[1])
    except (IndexError, ValueError):
        await cb.answer("Невідома дія")
        return

    if action == "da":  # pick Drive account, then show folders
        await _set_drive_account(user_id, str(ref))
        await cb.answer()
        await _show_drive_folders(cb.message, user_id)
        return
    if action == "ga":  # disconnect a Google account
        from app.models import GoogleCredential
        async with database.session() as db:
            cred = await db.get(GoogleCredential, ref)
            if cred and cred.user_id == user_id:
                from app.core.audit import audit
                await audit(db, actor=f"user:{user_id}", action="google.disconnected",
                            resource_type="connector", resource_id=cred.id,
                            policy_level="L2", email=cred.account_email)
                await db.delete(cred)
                await db.commit()
                await cb.answer("Відключено")
                await cb.message.edit_text(f"❌ {cred.account_email} відключено")
            else:
                await cb.answer("Не знайдено")
        return
    if action == "gm":  # assign a Google account to a domain (owner-only, §11)
        try:
            target = parse_domain(parts[2]) if len(parts) > 2 else None
        except Exception:
            target = None
        if target is None:
            await cb.answer("Невідомий домен")
            return
        from app.models import GoogleCredential
        async with database.session() as db:
            cred = await db.get(GoogleCredential, ref)
            if cred and cred.user_id == user_id:
                old = cred.domain
                cred.domain = target.value
                from app.core.audit import audit
                await audit(db, actor=f"user:{user_id}",
                            action="google.domain_assigned",
                            resource_type="connector", resource_id=cred.id,
                            policy_level="L2", email=cred.account_email,
                            old_domain=old or "", new_domain=target.value)
                await db.commit()
                await cb.answer(f"{cred.account_email} → {target.value} ✅",
                                show_alert=True)
                try:
                    await cb.message.edit_text(
                        f"✅ {cred.account_email} → домен {domain_label(target)}.\n"
                        "Керувати рештою: /accounts")
                except Exception:
                    pass
            else:
                await cb.answer("Не знайдено")
        return

    try:
        async with database.session() as db:
            if action == "ap":
                version = int(parts[2]) if len(parts) > 2 else 1
                status, task, reminder = await orch.approve(
                    db, user_id=user_id, proposal_id=ref, version=version)
                if status == "created" and task:
                    await cb.message.edit_text(
                        task_created_card(task, reminder.fire_at if reminder else None),
                        reply_markup=_task_kb(task.id))
                    await cb.answer("Створено ✅")
                elif status == "already" and task:
                    await cb.answer("Уже створено раніше ✅")
                elif status == "superseded":
                    await cb.answer("Це стара версія — дивись нову картку", show_alert=True)
                else:
                    await cb.answer("Пропозиція вже неактуальна")
            elif action == "rj":
                await orch.reject(db, user_id=user_id, proposal_id=ref)
                await cb.message.edit_text("❌ Відхилено")
                await cb.answer()
            elif action == "ed":
                ok = await orch.start_edit(db, user_id=user_id, proposal_id=ref)
                await cb.answer()
                if ok:
                    await cb.message.answer(
                        "✏️ Надішли виправлений текст задачі одним повідомленням\n"
                        "<i>(наприклад: «в пʼятницю о 9 подзвонити Юрі про трансфери»)</i>")
                else:
                    await cb.answer("Цю пропозицію вже не можна змінити", show_alert=True)
            elif action == "dn":
                status = await orch.complete_task(db, user_id=user_id, task_id=ref)
                await cb.message.edit_reply_markup(reply_markup=None)
                await cb.answer("Виконано ☑️" if status == "completed" else status)
            elif action == "cn":
                status = await orch.cancel_task(db, user_id=user_id, task_id=ref)
                await cb.message.edit_reply_markup(reply_markup=None)
                await cb.answer("Скасовано 🚫" if status == "cancelled" else status)
            elif action == "mo":
                status = await orch.confirm_memory(db, user_id=user_id, item_id=ref)
                if isinstance(status, tuple) and status[0] == "conflict":
                    old = status[1]
                    await cb.message.edit_text(
                        "⚖️ <b>Конфлікт пам'яті</b>\n"
                        f"🆕 Нове: {cb.message.text[2:].strip()}\n"
                        f"📌 Старе ({old.created_at.strftime('%d.%m.%Y')}): {old.content[:300]}",
                        reply_markup=_conflict_kb(ref))
                    await cb.answer("Потрібне рішення ⚖️")
                elif status == "confirmed":
                    await cb.message.edit_text(f"🧠✅ {cb.message.text[2:].strip()}")
                    await cb.answer("У пам'яті ✅")
                else:
                    await cb.answer(str(status))
            elif action == "cf":
                choice = parts[2] if len(parts) > 2 else "b"
                status = await orch.resolve_conflict(
                    db, user_id=user_id, new_id=ref, choice=choice)
                labels = {"n": "🆕 Нове замінило старе ✅",
                          "o": "📌 Лишив старе, нове відкинув",
                          "b": "🤝 Зберіг обидва ✅"}
                await cb.message.edit_reply_markup(reply_markup=None)
                await cb.answer(labels.get(choice, status) if status == "resolved" else str(status))
            elif action == "dm":
                status = await orch.approve_draft(db, user_id=user_id, draft_id=ref)
                if status in ("created", "already"):
                    await cb.message.edit_reply_markup(reply_markup=None)
                    await cb.answer("Чернетка в Gmail ✅ (нічого не надіслано)", show_alert=True)
                elif status == "no_google":
                    await cb.answer("Онови доступ: /connect_google", show_alert=True)
                elif status == "wrong_domain":
                    await cb.answer("Ця чернетка в іншому домені. Перемкни "
                                    "/domain і підтверди там.", show_alert=True)
                else:
                    await cb.answer(str(status))
            elif action == "de":  # compose-new draft: pick account, then create
                idx = int(parts[2]) if len(parts) > 2 else 0
                status = await orch.set_draft_account(
                    db, user_id=user_id, draft_id=ref, account_index=idx)
                if status == "ok":
                    status = await orch.approve_draft(db, user_id=user_id,
                                                      draft_id=ref)
                if status in ("created", "already"):
                    await cb.message.edit_reply_markup(reply_markup=None)
                    await cb.answer("Чернетка в Gmail ✅ (нічого не надіслано)",
                                    show_alert=True)
                elif status == "no_google":
                    await cb.answer("Онови доступ: /connect_google", show_alert=True)
                elif status == "wrong_domain":
                    await cb.answer("Ця чернетка в іншому домені. Перемкни "
                                    "/domain і підтверди там.", show_alert=True)
                else:
                    await cb.answer(str(status))
            elif action == "dx":
                await orch.reject_draft(db, user_id=user_id, draft_id=ref)
                await cb.message.edit_reply_markup(reply_markup=None)
                await cb.answer("Відхилено")
            elif action == "mx":
                status = await orch.reject_memory(db, user_id=user_id, item_id=ref)
                await cb.message.edit_text("🗑 Відкинуто")
                await cb.answer()
            elif action == "gd":
                from app.core import coach
                status = await coach.set_goal_status(
                    db, user_id=user_id, goal_id=ref, status="done")
                if status == "done":
                    await cb.message.edit_text(
                        f"🏁 {cb.message.text[2:].strip()} — досягнуто! 🎉")
                await cb.answer("Вітаю! 🎉" if status == "done" else str(status))
            elif action == "gx":
                from app.core import coach
                status = await coach.set_goal_status(
                    db, user_id=user_id, goal_id=ref, status="dropped")
                if status == "dropped":
                    await cb.message.edit_text(f"🗑 {cb.message.text[2:].strip()} — знято")
                await cb.answer()
            elif action == "cr":
                status = await orch.confirm_cal_action(db, user_id=user_id,
                                                       action_id=ref)
                if status in ("done", "already"):
                    first = (cb.message.text or "").split("\n")[1] if "\n" in (
                        cb.message.text or "") else ""
                    await cb.message.edit_text(f"✅ Готово: {first}\n"
                                               "Участь оновлено, організатор отримає "
                                               "сповіщення.")
                    await cb.answer("Зроблено ✅")
                elif status == "not_attendee":
                    await cb.message.edit_reply_markup(reply_markup=None)
                    await cb.answer("Ти не в списку учасників цієї події (можливо, "
                                    "ти організатор) — змінити RSVP не можу.",
                                    show_alert=True)
                elif status in ("no_google", "no_scope"):
                    await cb.answer("Бракує прав на події календаря — перепідключи: "
                                    "/connect_google (постав усі галочки)",
                                    show_alert=True)
                elif status == "wrong_domain":
                    await cb.answer("Ця подія в іншому домені. Перемкни активний "
                                    "домен (/domain) і підтверди там.",
                                    show_alert=True)
                else:
                    await cb.answer(str(status))
            elif action == "cx":
                await orch.reject_cal_action(db, user_id=user_id, action_id=ref)
                await cb.message.edit_reply_markup(reply_markup=None)
                await cb.answer("Скасовано, нічого не міняв")
            elif action == "ce":
                idx = int(parts[2]) if len(parts) > 2 else 0
                status, email = await orch.confirm_cal_create(
                    db, user_id=user_id, create_id=ref, account_index=idx)
                if status == "done":
                    lines = (cb.message.text or "").split("\n")
                    what = lines[1] if len(lines) > 1 else "подію"
                    when = lines[2] if len(lines) > 2 else ""
                    await cb.message.edit_text(
                        f"✅ Створено: {what}\n{when}\n📧 {email}")
                    await cb.answer("Подія в календарі ✅")
                elif status == "already":
                    await cb.message.edit_reply_markup(reply_markup=None)
                    await cb.answer("Уже створено раніше ✅")
                elif status in ("no_google", "no_scope"):
                    await cb.answer("Бракує прав на події — /connect_google "
                                    "(постав усі галочки)", show_alert=True)
                elif status == "wrong_domain":
                    await cb.answer(f"Ця подія в домені «{email}». Перемкни: "
                                    f"/domain {email} — і підтверди там.",
                                    show_alert=True)
                else:
                    await cb.answer(str(status))
            elif action == "cq":
                await orch.reject_cal_create(db, user_id=user_id, create_id=ref)
                await cb.message.edit_reply_markup(reply_markup=None)
                await cb.answer("Добре, не створюю")
            elif action == "hb":
                from app.core import coach
                from app.models import Habit
                status = await coach.toggle_habit(db, user_id=user_id, habit_id=ref)
                if status in ("done", "undone"):
                    hb = await db.get(Habit, ref)
                    hdomain = parse_domain(hb.domain) if hb else Domain.PERSONAL
                    overview = await coach.habits_overview(db, user_id, hdomain)
                    kb = InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(
                            text=f"{'✅' if h['done_today'] else '⬜️'} {h['title'][:28]} · "
                                 f"{h['week_count']}/{h['week_days']}",
                            callback_data=f"hb:{h['id']}")]
                        for h in overview[:10]])
                    try:
                        await cb.message.edit_reply_markup(reply_markup=kb)
                    except Exception:
                        pass  # markup unchanged or message too old
                    await cb.answer("Відмічено ✅" if status == "done" else "Знято")
                else:
                    await cb.answer(str(status))
            else:
                await cb.answer("Невідома дія")
    except PolicyDenied as e:
        await cb.answer(f"Заборонено політикою: {e.decision.reason}", show_alert=True)
    except Exception:
        logger.exception("callback failed")
        await cb.answer("Помилка, спробуй ще раз")
