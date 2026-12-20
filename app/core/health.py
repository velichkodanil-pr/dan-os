"""R16 health × workload: the morning readiness card and the analytics.

Deterministic, no model. Health data is personal; the workload columns are
COUNTS taken from each domain separately (meetings and minutes from every
domain's calendars, TravelON orders created, messages to the bot, pages from
the attention bus) — no titles, names or content cross the boundary
(DECISIONS 2026-12-20). The analytics are plain statistics: medians against
the owner's own 28-day baseline, Spearman rank correlations with n ≥ 14, and
the top-vs-bottom third difference so every finding reads as numbers.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from statistics import median
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from app.config import settings
from app.core.briefs import h

logger = logging.getLogger(__name__)

WEEKDAYS_SHORT = ["пн", "вт", "ср", "чт", "пт", "сб", "нд"]
HRV_UA = {"BALANCED": "збалансований", "UNBALANCED": "незбалансований",
          "LOW": "низький", "POOR": "дуже низький", "NONE": ""}
LEVEL_UA = {"PRIME": "пік", "HIGH": "висока", "MODERATE": "помірна", "LOW": "низька",
            "POOR": "дуже низька"}


def tz() -> ZoneInfo:
    return ZoneInfo(settings.tz_name)


def hm(sec: int | None) -> str:
    if not sec:
        return "—"
    m = int(sec) // 60
    return f"{m // 60}:{m % 60:02d}"


def clock(minute: int | None) -> str:
    return "—" if minute is None else f"{minute // 60:02d}:{minute % 60:02d}"


# ---------- workload (counts only) ----------

def busy_by_day(slots: list[tuple[datetime, datetime]], days: list[date],
                zone: ZoneInfo) -> dict[date, tuple[int, int]]:
    """Pure: {day: (meetings, minutes)} — events counted on their local start
    day, minutes as the UNION of intervals clipped to that day (two overlapping
    meetings are not two hours), each event capped at 12 h."""
    out = {}
    for d in days:
        lo = datetime(d.year, d.month, d.day, tzinfo=zone)
        hi = lo + timedelta(days=1)
        count = 0
        spans = []
        for s, e in slots:
            s_loc, e_loc = s.astimezone(zone), e.astimezone(zone)
            if e_loc <= s_loc or (e_loc - s_loc) > timedelta(hours=12):
                continue
            if lo <= s_loc < hi:
                count += 1
            a, b = max(s_loc, lo), min(e_loc, hi)
            if a < b:
                spans.append((a, b))
        spans.sort()
        minutes, cur_a, cur_b = 0, None, None
        for a, b in spans:
            if cur_b is None or a > cur_b:
                if cur_b is not None:
                    minutes += int((cur_b - cur_a).total_seconds() // 60)
                cur_a, cur_b = a, b
            else:
                cur_b = max(cur_b, b)
        if cur_b is not None:
            minutes += int((cur_b - cur_a).total_seconds() // 60)
        out[d] = (count, minutes)
    return out


async def _calendar_slots(db, user_id: int, start: datetime, end: datetime):
    """Busy slots from every domain's accounts (each read in its own domain).
    None when no calendar could be read at all."""
    from app.core import google_client
    from app.core.domains import Domain
    if not settings.google_client_id:
        return None
    slots: set = set()
    ok = False
    for dom in Domain:
        try:
            accounts = await google_client.get_accounts(db, user_id, dom)
        except Exception:
            continue
        for cred in accounts:
            try:
                access = await google_client.access_for(db, cred)
                if not access:
                    continue
                slots |= set(await google_client.calendar_busy(access, start, end))
                ok = True
            except Exception as e:
                logger.info("health: calendar %s skipped (%s)", dom.value, type(e).__name__)
    return sorted(slots) if ok else None


async def meetings_today(db, user_id: int) -> tuple[int, int] | None:
    zone = tz()
    today = datetime.now(zone).date()
    start = datetime(today.year, today.month, today.day, tzinfo=zone)
    slots = await _calendar_slots(db, user_id, start, start + timedelta(days=1))
    if slots is None:
        return None
    return busy_by_day(slots, [today], zone)[today]


async def fill_workload(db, user_id: int, days: list[date]) -> None:
    """Store the workload counts for these days on their health rows."""
    from app.core import attention, travelon
    from app.models import ChatLog, HealthDaily, TravelonSyncDay
    if not days:
        return
    zone = tz()
    days = sorted(days)
    lo = datetime(days[0].year, days[0].month, days[0].day, tzinfo=zone)
    hi = datetime(days[-1].year, days[-1].month, days[-1].day, tzinfo=zone) + timedelta(days=1)
    slots = await _calendar_slots(db, user_id, lo, hi)
    busy = busy_by_day(slots, days, zone) if slots is not None else {}
    orders: dict[date, int] = {}
    if travelon.configured():
        recent = {d for d in days if d >= datetime.now(zone).date() - timedelta(days=1)}
        have = {r.day: r.orders for r in (await db.execute(select(TravelonSyncDay).where(
            TravelonSyncDay.user_id == user_id, TravelonSyncDay.basis == "created",
            TravelonSyncDay.day.in_(days)))).scalars()}
        need = sorted((set(days) - set(have)) | recent)
        if need:
            try:
                await travelon.sync_orders(db, user_id=user_id, date_from=need[0],
                                           date_to=need[-1], basis="created")
                have = {r.day: r.orders for r in (await db.execute(select(TravelonSyncDay).where(
                    TravelonSyncDay.user_id == user_id, TravelonSyncDay.basis == "created",
                    TravelonSyncDay.day.in_(days)))).scalars()}
            except Exception:
                logger.exception("health: travelon created-day sync failed")
        orders = have
    rows = {r.day: r for r in (await db.execute(select(HealthDaily).where(
        HealthDaily.user_id == user_id, HealthDaily.day.in_(days)))).scalars()}
    now = datetime.now(timezone.utc)
    for d in days:
        row = rows.get(d)
        if row is None:
            continue
        d0 = datetime(d.year, d.month, d.day, tzinfo=zone)
        if d in busy:
            row.load_meetings, row.load_meeting_min = busy[d]
        if d in orders:
            row.load_bookings = orders[d]
        row.load_msgs = (await db.execute(select(func.count()).select_from(ChatLog).where(
            ChatLog.user_id == user_id, ChatLog.role == "user",
            ChatLog.ts >= d0, ChatLog.ts < d0 + timedelta(days=1)))).scalar() or 0
        row.load_late_msgs = (await db.execute(select(func.count()).select_from(ChatLog).where(
            ChatLog.user_id == user_id, ChatLog.role == "user",
            ChatLog.ts >= d0 + timedelta(hours=23),
            ChatLog.ts < d0 + timedelta(hours=28)))).scalar() or 0
        row.load_alerts = await attention.count_day(
            db, d0.astimezone(timezone.utc), (d0 + timedelta(days=1)).astimezone(timezone.utc))
        row.load_at = now
    await db.commit()


# ---------- baseline + readiness card ----------

@dataclass
class Baseline:
    sleep_sec: float | None
    hrv: float | None
    rhr: float | None
    bb_wake: float | None
    stress: float | None
    bed_min: float | None
    n: int


def _med(vals):
    vals = [v for v in vals if v is not None]
    return median(vals) if vals else None


def _bed_norm(m: int | None) -> int | None:
    """Bedtime as minutes after 18:00, so 23:30 < 00:30 < 01:10."""
    return None if m is None else (m - 18 * 60) % 1440


def baseline(rows) -> Baseline:
    return Baseline(_med([r.sleep_sec for r in rows]), _med([r.hrv_night for r in rows]),
                    _med([r.rhr for r in rows]), _med([r.bb_wake for r in rows]),
                    _med([r.stress_avg for r in rows]),
                    _med([_bed_norm(r.bed_min) for r in rows]), len(rows))


def readiness_tier(row) -> int:
    """0 green / 1 yellow / 2 red — Garmin's readiness, else Body Battery."""
    score = row.readiness if row.readiness is not None else row.bb_wake
    if score is None:
        return 1
    return 0 if score >= 70 else 1 if score >= 45 else 2


def advice(row, base: Baseline, load: tuple[int, int] | None) -> list[str]:
    """Pure: at most three short, concrete lines."""
    tier = readiness_tier(row)
    meetings, minutes = load if load else (None, None)
    heavy = load is not None and (meetings >= 5 or minutes >= 240)
    light = load is not None and meetings <= 1 and minutes <= 60
    out = []
    if tier == 2 and heavy:
        out.append("Ресурсу мало, а день щільний: найважливіше рішення — до обіду, "
                   "між зустрічами 10 хв без телефону, інтенсивне тренування перенеси.")
    elif tier == 2:
        out.append("День відновлення: легка активність, прогулянка, ранній сон.")
    elif tier == 0 and light:
        out.append("Ресурс високий, календар вільний — найкращий час для стратегії: "
                   "2–3 години глибокої роботи без сповіщень.")
    elif tier == 0 and heavy:
        out.append("Ресурс є — щільний день витримаєш. Тренування можна лишити на вечір.")
    elif heavy:
        out.append("День щільний при середньому ресурсі — бережи першу половину дня "
                   "для складних розмов, рутину — на вечір.")
    if row.sleep_sec and row.sleep_sec < 6 * 3600:
        target = None
        if base.bed_min is not None:
            target = int((base.bed_min - 30 + 18 * 60) % 1440)
        out.append("Недосип: без кави після 14:00" +
                   (f", ляг сьогодні до {clock(target)}." if target is not None else "."))
    if row.rhr and base.rhr and row.rhr - base.rhr >= 5:
        out.append(f"Пульс спокою +{int(row.rhr - base.rhr)} до твоєї норми — "
                   "може бути втома або початок застуди. Зменш навантаження.")
    elif row.hrv_status in ("LOW", "POOR", "UNBALANCED") and len(out) < 3:
        out.append("HRV поза твоїм коридором — нервова система під навантаженням, "
                   "вечір без екранів допоможе.")
    return out[:3]


def card_text(row, base: Baseline, load: tuple[int, int] | None,
              yesterday=None) -> str:
    """The morning readiness card (Telegram HTML; only our own numbers)."""
    tier = readiness_tier(row)
    dot = ["🟢", "🟡", "🔴"][tier]
    head = f"{dot} <b>⌚ Готовність"
    if row.readiness is not None:
        lvl = LEVEL_UA.get(row.readiness_level, "")
        head += f" {row.readiness}/100" + (f" · {lvl}" if lvl else "")
    elif row.bb_wake is not None:
        head += f" · Body Battery {row.bb_wake}"
    head += "</b>"
    lines = [head]
    if row.sleep_sec:
        s = f"😴 Сон {hm(row.sleep_sec)}"
        if row.sleep_score is not None:
            s += f" (оцінка {row.sleep_score})"
        if row.deep_sec or row.rem_sec:
            s += f" · глибокий {hm(row.deep_sec)} · REM {hm(row.rem_sec)}"
        if row.bed_min is not None:
            s += f" · {clock(row.bed_min)}→{clock(row.wake_min)}"
        lines.append(s)
    if row.hrv_night is not None:
        s = f"💚 HRV {row.hrv_night} мс"
        if row.hrv_low and row.hrv_high:
            s += f" (норма {row.hrv_low}–{row.hrv_high}"
            st = HRV_UA.get(row.hrv_status, "")
            s += f", {st})" if st else ")"
        lines.append(s)
    parts = []
    if row.bb_wake is not None:
        parts.append(f"🔋 Body Battery {row.bb_wake} на пробудженні")
    if row.rhr is not None:
        d = f" ({row.rhr - int(base.rhr):+d})" if base.rhr and base.n >= 7 else ""
        parts.append(f"❤️ пульс спокою {row.rhr}{d}")
    if parts:
        lines.append(" · ".join(parts))
    if yesterday is not None and yesterday.stress_avg is not None:
        y = f"😮‍💨 Учора стрес {yesterday.stress_avg}"
        if yesterday.steps:
            y += f" · {yesterday.steps:,} кроків".replace(",", " ")
        lines.append(y)
    if load is not None:
        m, mins = load
        lines.append(f"📅 Сьогодні {m} зустріч{'' if m == 1 else 'і' if 2 <= m % 10 <= 4 and not 12 <= m % 100 <= 14 else 'ей'}"
                     + (f" · {hm(mins * 60)} у календарі" if mins else ""))
    tips = advice(row, base, load)
    if tips:
        lines.append("")
        lines += [f"→ {t}" for t in tips]
    return "\n".join(lines)


async def rows_between(db, user_id: int, lo: date, hi: date):
    from app.models import HealthDaily
    return list((await db.execute(select(HealthDaily).where(
        HealthDaily.user_id == user_id, HealthDaily.day >= lo, HealthDaily.day <= hi)
        .order_by(HealthDaily.day))).scalars())


async def morning_card(db, user_id: int, today: date | None = None) -> str | None:
    """The card for today, or None while last night has not synced yet."""
    from app.core import garmin
    today = today or garmin.today_local()
    rows = await rows_between(db, user_id, today - timedelta(days=28), today)
    row = next((r for r in rows if r.day == today), None)
    if not garmin.has_night(row):
        return None
    yesterday = next((r for r in rows if r.day == today - timedelta(days=1)), None)
    base = baseline([r for r in rows if r.day < today])
    try:
        load = await meetings_today(db, user_id)
    except Exception:
        load = None
    text = card_text(row, base, load, yesterday)
    from app.core import trainer               # R17b: the day's training verdict
    line = await trainer.morning_line(db, user_id, today, row, base)
    return text + ("\n\n" + line if line else "")


# ---------- analytics ----------

def _ranks(vals: list[float]) -> list[float]:
    order = sorted(range(len(vals)), key=lambda i: vals[i])
    ranks = [0.0] * len(vals)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and vals[order[j + 1]] == vals[order[i]]:
            j += 1
        r = (i + j) / 2 + 1
        for k in range(i, j + 1):
            ranks[order[k]] = r
        i = j + 1
    return ranks


def spearman(xs: list[float], ys: list[float]) -> float | None:
    if len(xs) < 3 or len(set(xs)) < 2 or len(set(ys)) < 2:
        return None
    rx, ry = _ranks(xs), _ranks(ys)
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    den = math.sqrt(sum((a - mx) ** 2 for a in rx) * sum((b - my) ** 2 for b in ry))
    return num / den if den else None


@dataclass(frozen=True)
class Pair:
    x: str
    y: str
    lag: int             # y taken from day + lag
    x_label: str
    y_label: str
    unit_x: str = ""
    higher_y_bad: bool = True


PAIRS = [
    Pair("load_meeting_min", "stress_avg", 0, "часу в зустрічах", "стрес того ж дня", "хв"),
    Pair("load_meeting_min", "sleep_score", 1, "часу в зустрічах", "оцінка сну наступної ночі",
         "хв", higher_y_bad=False),
    Pair("load_late_msgs", "sleep_score", 1, "повідомлень боту після 23:00",
         "оцінка сну тієї ночі", higher_y_bad=False),
    Pair("load_bookings", "stress_avg", 0, "заявок TravelON", "стрес того ж дня"),
    Pair("load_alerts", "stress_avg", 0, "сповіщень на годиннику", "стрес того ж дня"),
    Pair("sleep_sec", "stress_avg", 0, "сну минулої ночі", "стрес удень"),
    Pair("steps", "sleep_score", 1, "кроків", "оцінка сну наступної ночі", higher_y_bad=False),
    Pair("bed_norm", "bb_wake", 0, "пізнього відбою", "Body Battery зранку", higher_y_bad=False),
]


def _val(row, attr):
    if attr == "bed_norm":
        return _bed_norm(row.bed_min)
    return getattr(row, attr, None)


@dataclass
class Finding:
    pair: Pair
    rho: float
    n: int
    low_y: float
    high_y: float


def findings(rows, min_n: int = 14, min_rho: float = 0.3) -> list[Finding]:
    """Pure: the pairs whose relation is strong enough to mention, strongest first."""
    by_day = {r.day: r for r in rows}
    out = []
    for p in PAIRS:
        pts = []
        for r in rows:
            other = by_day.get(r.day + timedelta(days=p.lag))
            if other is None:
                continue
            x, y = _val(r, p.x), _val(other, p.y)
            if x is not None and y is not None:
                pts.append((float(x), float(y)))
        if len(pts) < min_n:
            continue
        rho = spearman([a for a, _ in pts], [b for _, b in pts])
        if rho is None or abs(rho) < min_rho:
            continue
        pts.sort()
        third = max(1, len(pts) // 3)
        low = sum(b for _, b in pts[:third]) / third
        high = sum(b for _, b in pts[-third:]) / third
        out.append(Finding(p, rho, len(pts), low, high))
    out.sort(key=lambda f: -abs(f.rho))
    return out


def finding_line(f: Finding) -> str:
    """«⚠️ Більше часу в зустрічах → стрес того ж дня 41 проти 29 (…)»."""
    p = f.pair
    bad = (f.rho > 0) == p.higher_y_bad
    icon = "⚠️" if bad else "✅"
    x = "Пізніший відбій" if p.x == "bed_norm" else f"Більше {p.x_label}"
    return (f"{icon} {x} → {p.y_label}: {f.high_y:.0f} проти {f.low_y:.0f} "
            f"(верхня / нижня третина днів, ρ {f.rho:+.2f}, {f.n} дн.)")


def trend_lines(rows, days: int, today: date) -> list[str]:
    cur = [r for r in rows if today - timedelta(days=days) < r.day <= today]
    prev = [r for r in rows if today - timedelta(days=2 * days) < r.day <= today - timedelta(days=days)]

    def avg(rs, attr):
        v = [getattr(r, attr) for r in rs if getattr(r, attr) is not None]
        return sum(v) / len(v) if v else None

    def line(icon, name, attr, fmt, better_up):
        a, b = avg(cur, attr), avg(prev, attr)
        if a is None:
            return None
        s = f"{icon} {name}: {fmt(a)}"
        if b is not None and b:
            d = (a - b) / abs(b) * 100
            if abs(d) >= 3:
                good = (d > 0) == better_up
                s += f" ({'↑' if d > 0 else '↓'}{abs(d):.0f}% {'✅' if good else '⚠️'})"
        return s
    out = [line("😴", "сон", "sleep_sec", lambda v: hm(int(v)), True),
           line("⭐", "оцінка сну", "sleep_score", lambda v: f"{v:.0f}", True),
           line("💚", "HRV", "hrv_night", lambda v: f"{v:.0f} мс", True),
           line("❤️", "пульс спокою", "rhr", lambda v: f"{v:.0f}", False),
           line("🔋", "Body Battery зранку", "bb_wake", lambda v: f"{v:.0f}", True),
           line("😮‍💨", "стрес", "stress_avg", lambda v: f"{v:.0f}", False),
           line("👟", "кроки", "steps", lambda v: f"{v:,.0f}".replace(",", " "), True),
           line("📅", "у зустрічах", "load_meeting_min", lambda v: hm(int(v * 60)) + "/день", False)]
    return [x for x in out if x]


def weekday_line(rows) -> str | None:
    by = {}
    for r in rows:
        if r.stress_avg is not None:
            by.setdefault(r.day.weekday(), []).append(r.stress_avg)
    if len(by) < 5 or sum(len(v) for v in by.values()) < 14:
        return None
    avgs = {k: sum(v) / len(v) for k, v in by.items()}
    worst = max(avgs, key=avgs.get)
    best = min(avgs, key=avgs.get)
    return (f"📆 Найнапруженіший день тижня — {WEEKDAYS_SHORT[worst]} (стрес {avgs[worst]:.0f}), "
            f"найспокійніший — {WEEKDAYS_SHORT[best]} ({avgs[best]:.0f}).")


async def report_text(db, user_id: int, days: int = 30) -> str:
    from app.core import garmin
    today = garmin.today_local()
    rows = await rows_between(db, user_id, today - timedelta(days=max(2 * days, 120)), today)
    if not rows:
        return ("⌚ Даних Garmin ще немає. /garmin — стан підключення.")
    lines = [f"⌚ <b>Здоров'я і навантаження · {days} дн.</b> (порівняння з попередніми {days})"]
    lines += trend_lines(rows, days, today)
    span = [r for r in rows if r.day > today - timedelta(days=max(days, 60))]
    fs = findings(span)
    wl = weekday_line(span)
    if fs or wl:
        lines += ["", "<b>Закономірності</b> (твої дані, не медицина):"]
        lines += [finding_line(f) for f in fs[:5]]
        if wl:
            lines.append(wl)
    else:
        n = len([r for r in span if r.stress_avg is not None])
        lines += ["", f"Закономірності з'являться, коли буде ≥14 днів з даними (зараз {n})."]
    return "\n".join(lines)


async def weekly_section(db, user_id: int) -> str | None:
    """Sunday report block (personal); None without a week of data."""
    from app.core import garmin
    today = garmin.today_local()
    rows = await rows_between(db, user_id, today - timedelta(days=120), today)
    week = [r for r in rows if r.day > today - timedelta(days=7)]
    if len([r for r in week if r.sleep_sec]) < 3:
        return None
    lines = ["\n🏠 <b>Особисте · ⌚ Тиждень здоров'я</b>"] + trend_lines(rows, 7, today)
    fs = findings([r for r in rows if r.day > today - timedelta(days=60)])
    if fs:
        lines.append(finding_line(fs[0]))
    return "\n".join(lines)


def series(rows) -> dict:
    """Mini App ⌚ tab: plain arrays for the charts (numbers only)."""
    return {
        "days": [r.day.isoformat() for r in rows],
        "sleep_h": [round(r.sleep_sec / 3600, 2) if r.sleep_sec else None for r in rows],
        "sleep_score": [r.sleep_score for r in rows],
        "hrv": [r.hrv_night for r in rows],
        "hrv_low": [r.hrv_low for r in rows],
        "hrv_high": [r.hrv_high for r in rows],
        "rhr": [r.rhr for r in rows],
        "bb_wake": [r.bb_wake for r in rows],
        "stress": [r.stress_avg for r in rows],
        "steps": [r.steps for r in rows],
        "meet_h": [round(r.load_meeting_min / 60, 2) if r.load_meeting_min is not None else None
                   for r in rows],
        "alerts": [r.load_alerts for r in rows],
        "readiness": [r.readiness for r in rows],
    }


# ---------- the scheduler job ----------

GARMIN_REASON = {
    "not_configured": None,
    "needs_mfa": ("Garmin просить код підтвердження (прийшов на пошту). "
                  "Надішли: /garmin_code 123456 — протягом 10 хв."),
    "tokens_refused": ("Garmin більше не приймає збережений вхід. Онови GARMIN_TOKENS "
                       "(scripts/garmin_tokens.py) або задай GARMIN_EMAIL і GARMIN_PASSWORD у Railway."),
}


def _due(last_iso: str | None, now: datetime, minutes: int) -> bool:
    if not last_iso:
        return True
    try:
        return (now - datetime.fromisoformat(last_iso)).total_seconds() >= minutes * 60 - 5
    except ValueError:
        return True


async def tick(user_id: int, send_card, now_utc: datetime | None = None) -> None:
    """Every scheduler loop; throttles itself. `send_card(html)` posts the
    morning card when it arrives after the brief (a silent message)."""
    from app import db as database
    from app.core import attention, garmin
    from app.core.attention import in_window, parse_window
    if not garmin.configured():
        return
    now = now_utc or datetime.now(timezone.utc)
    local = now.astimezone(tz())
    today = local.date()
    async with database.session() as db:
        st = await garmin.load_state(db)
        today_row = (await rows_between(db, user_id, today, today)) or [None]
        have_night = garmin.has_night(today_row[0])
        morning = in_window(local, parse_window(settings.garmin_morning))
        days: list[date] = []
        # A login problem is not retried every 10 minutes: Garmin locks
        # accounts that hammer its SSO, and every MFA attempt mails a new
        # code. MFA / refused tokens wait a day (or /garmin sync, /garmin_code).
        err = st.get("last_error") or ""
        interval = settings.garmin_sync_min
        if err in ("needs_mfa", "tokens_refused"):
            interval = max(interval, 24 * 60)
        if morning and not have_night and not err and _due(st.get("morning_at"), now, 10):
            days, st["morning_at"] = [today], now.isoformat()
        if _due(st.get("sync_at"), now, interval):
            days = [today - timedelta(days=1), today]
            st["sync_at"] = now.isoformat()
        back = []
        if days and not st.get("backfill_done"):
            back = garmin.backfill_batch(st, today, settings.garmin_backfill_days)
            if not back:
                st["backfill_done"] = True
        if not days:
            await _maybe_card(db, user_id, st, today, local, send_card)
            return
        await garmin.save_state(db, st)
        try:
            await garmin.sync(db, user_id, days + back)
        except garmin.GarminUnavailable as e:
            reason = str(e)
            msg = GARMIN_REASON.get(reason, "Garmin зараз не пускає (" + reason[:40] +
                                    "). Спробую пізніше; /garmin — стан.")
            if msg and reason != st.get("last_error"):
                await attention.emit("health.garmin", "⌚ Garmin: немає доступу", msg,
                                     dedupe=reason)
            st["last_error"] = reason
            await garmin.save_state(db, st)
            return
        except Exception as e:
            logger.warning("health: garmin sync failed (%s)", type(e).__name__)
            return
        st.pop("last_error", None)
        if back:
            st["backfilled_to"] = min(back).isoformat()
        st["last_ok"] = now.isoformat()
        await garmin.save_state(db, st)
        try:
            await fill_workload(db, user_id, sorted(set(days + back)))
        except Exception:
            logger.exception("health: workload fill failed")
        from app.core import fitness          # R17a: profile, activities, loads
        await fitness.maybe_sync(db, user_id, now)
        await _maybe_card(db, user_id, st, today, local, send_card)


async def _maybe_card(db, user_id, st, today, local, send_card) -> None:
    """After the brief time, once a day: the card the brief could not carry."""
    from app.core import garmin
    if st.get("card_date") == today.isoformat() or send_card is None:
        return
    try:
        hh, mm = (int(x) for x in settings.brief_time.split(":"))
    except ValueError:
        hh, mm = 7, 30
    if (local.hour, local.minute) < (hh, mm) or local.hour >= 14:
        return
    from app.models import AppState
    brief = await db.get(AppState, "last_brief")      # the brief goes first:
    if (brief is None or brief.value != today.isoformat()) and local.hour < 9:
        return                                       # it may carry the card itself
    text = await morning_card(db, user_id, today)
    if text is None:
        return
    st["card_date"] = today.isoformat()
    await garmin.save_state(db, st)
    await send_card(text)


async def card_for_brief(user_id: int) -> str | None:
    """The brief takes the card when last night is already in; marks it sent."""
    from app import db as database
    from app.core import garmin
    if not garmin.configured():
        return None
    async with database.session() as db:
        today = garmin.today_local()
        st = await garmin.load_state(db)
        if st.get("card_date") == today.isoformat():
            return None
        text = await morning_card(db, user_id, today)
        if text is None:
            return None
        st["card_date"] = today.isoformat()
        await garmin.save_state(db, st)
    return text
