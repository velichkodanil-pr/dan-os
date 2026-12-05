"""Money and the monthly story of the home energy system (R10). Deterministic.

Per day and station we keep one record in power_state["days"]:
  gen, cons, buy, sell            kWh from Deye's daily history (authoritative)
  buy_day / buy_night             grid purchase split by the two-zone meter
  load_day / load_night           consumption split the same way
  final                           True once computed after the day ended
The split comes from the intra-day curve (purchasePower / consumptionPower
integrated over 23:00–07:00 vs the rest), scaled to Deye's daily totals.

Money (two-zone tariff: day 4.32, night 2.16 UAH/kWh):
  spent  = buy_day × day + buy_night × night
  would  = load_day × day + load_night × night   (same home, no station)
  saved  = would − spent                         (can be negative)
"""
import html
import logging
import statistics
from calendar import monthrange
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.config import settings

logger = logging.getLogger(__name__)

DAYS_KEEP = 70
BACKFILL_DAYS = 35
BACKFILL_PER_TICK = 2
MONTHS_UA = ["", "січень", "лютий", "березень", "квітень", "травень", "червень", "липень",
             "серпень", "вересень", "жовтень", "листопад", "грудень"]
MONTHS_UA_GEN = ["", "січня", "лютого", "березня", "квітня", "травня", "червня", "липня",
                 "серпня", "вересня", "жовтня", "листопада", "грудня"]


def _tz() -> ZoneInfo:
    return ZoneInfo(settings.tz_name)


def is_night(hour: int) -> bool:
    a, b = settings.power_night_from, settings.power_night_to
    return hour >= a or hour < b if a > b else a <= hour < b


# ---------- pure ----------

def zone_split(frames: list[dict]) -> dict:
    """Integrate buy / load power (W) over the curve → kWh per zone. A sample
    holds until the next one (gaps capped at 30 min)."""
    out = {"buy_day": 0.0, "buy_night": 0.0, "load_day": 0.0, "load_night": 0.0}
    pts = sorted((f for f in frames if f.get("ts")), key=lambda f: f["ts"])
    for cur, nxt in zip(pts, pts[1:]):
        dt_h = min(nxt["ts"] - cur["ts"], 1800) / 3600
        if dt_h <= 0:
            continue
        zone = "night" if is_night(datetime.fromtimestamp(cur["ts"], _tz()).hour) else "day"
        out[f"buy_{zone}"] += max(0.0, cur.get("buy") or 0.0) / 1000 * dt_h
        out[f"load_{zone}"] += max(0.0, cur.get("load") or 0.0) / 1000 * dt_h
    return out


def day_record(daily: dict, split: dict, final: bool) -> dict:
    """Deye's daily totals are the truth; the curve only decides the shares."""
    buy, cons = daily.get("purchase", 0.0), daily.get("consumption", 0.0)

    def scaled(total, d, n, default_night_share):
        s = d + n
        share = n / s if s > 0 else default_night_share
        return round(total * (1 - share), 3), round(total * share, 3)

    buy_d, buy_n = scaled(buy, split["buy_day"], split["buy_night"], 0.0)
    load_d, load_n = scaled(cons, split["load_day"], split["load_night"], 1 / 3)
    return {"gen": round(daily.get("generation", 0.0), 3), "cons": round(cons, 3),
            "buy": round(buy, 3), "sell": round(daily.get("grid", 0.0), 3),
            "buy_day": buy_d, "buy_night": buy_n, "load_day": load_d, "load_night": load_n,
            "curve": (split["buy_day"] + split["buy_night"] + split["load_day"]
                      + split["load_night"]) > 0,
            "final": final}


def money(rec: dict) -> dict:
    d, n = settings.power_tariff_uah, settings.power_tariff_night_uah
    spent_d, spent_n = rec["buy_day"] * d, rec["buy_night"] * n
    would = rec["load_day"] * d + rec["load_night"] * n
    return {"spent_day": spent_d, "spent_night": spent_n, "spent": spent_d + spent_n,
            "would": would, "saved": would - spent_d - spent_n}


def total(recs: list[dict]) -> dict:
    keys = ("gen", "cons", "buy", "sell", "buy_day", "buy_night", "load_day", "load_night")
    t = {k: sum(r.get(k, 0.0) for r in recs) for k in keys}
    t.update(money(t))
    return t


def uah(x: float) -> str:
    return f"{x:,.0f}".replace(",", " ") + " грн"


# ---------- records in state ----------

def _days(state: dict) -> dict:
    return state.setdefault("days", {})


def get(state: dict, day: str, name: str) -> dict | None:
    return _days(state).get(day, {}).get(name)


async def compute_day(state: dict, name: str, day: date, now_ms: int) -> dict | None:
    """Fetch Deye daily totals + the curve for one station-day and store it."""
    from app.core import deye_api
    d0, d1 = day.isoformat(), (day + timedelta(days=1)).isoformat()
    rows = await deye_api.daily(name, d0, d1)
    if not rows:
        return None
    frames = await deye_api.frames(name, d0)
    end_ms = int(datetime(day.year, day.month, day.day, tzinfo=_tz()).timestamp() * 1000) \
        + 86_400_000
    rec = day_record(rows[0], zone_split(frames), final=now_ms >= end_ms + 30 * 60_000)
    _days(state).setdefault(d0, {})[name] = rec
    keep = sorted(_days(state))[-DAYS_KEEP:]
    for k in list(_days(state)):
        if k not in keep:
            del _days(state)[k]
    return rec


def missing_days(state: dict, names: list[str], today: date, back: int) -> list[tuple[str, date]]:
    out = []
    for i in range(1, back + 1):
        d = today - timedelta(days=i)
        for name in names:
            rec = get(state, d.isoformat(), name)
            if rec is None or not rec.get("final"):
                out.append((name, d))
    return out


async def backfill(state: dict, names: list[str], now_ms: int,
                   limit: int = BACKFILL_PER_TICK) -> int:
    """A couple of past days per tick until the last 35 are final."""
    if state.get("curve_repair_v") != 1:
        # r13.2: since 04.12 Deye refuses granularity-1 history without endAt —
        # days stored without a curve get one more pass.
        state["curve_repair_v"] = 1
        for by_name in _days(state).values():
            for rec in by_name.values():
                if not rec.get("curve"):
                    rec["final"] = False
    today = datetime.fromtimestamp(now_ms / 1000, _tz()).date()
    done = 0
    for name, d in missing_days(state, names, today, BACKFILL_DAYS)[:limit]:
        if await compute_day(state, name, d, now_ms) is not None:
            done += 1
    return done


# ---------- daily lines ----------

def station_line(name: str, rec: dict) -> str:
    return (f"<b>{html.escape(name.capitalize())}</b>: ☀️ {rec['gen']:.1f} · 🏠 {rec['cons']:.1f} · "
            f"з мережі {rec['buy']:.1f} (день {rec['buy_day']:.1f} / ніч {rec['buy_night']:.1f}) · "
            f"у мережу {rec['sell']:.1f} кВт·год")


def money_lines(today: dict, week: dict, week_days: int) -> list[str]:
    lines = [f"💸 Куплено з мережі: день {uah(today['spent_day'])} · ніч {uah(today['spent_night'])}"
             f" · разом <b>{uah(today['spent'])}</b>"]
    sign = "зекономлено" if today["saved"] >= 0 else "переплачено"
    lines.append(f"💰 Без станції було б {uah(today['would'])} → {sign} {uah(abs(today['saved']))}"
                 f" · за {week_days} дн.: витрачено {uah(week['spent'])}, "
                 f"зекономлено {uah(week['saved'])}")
    lines.append(f"<i>Тариф: день {settings.power_tariff_uah:g} · ніч "
                 f"({settings.power_night_from:02d}–{settings.power_night_to:02d}) "
                 f"{settings.power_tariff_night_uah:g} грн/кВт·год</i>")
    return lines


# ---------- monthly report ----------

def month_due(state: dict, now_ms: int) -> tuple[int, int] | None:
    now = datetime.fromtimestamp(now_ms / 1000, _tz())
    if now.day != 1 or now.hour < settings.energy_month_report_hour:
        return None
    prev = now.date() - timedelta(days=1)
    key = f"{prev.year}-{prev.month:02d}"
    if state.get("month_report") == key:
        return None
    return prev.year, prev.month


def _month_ms(year: int, month: int) -> tuple[int, int]:
    start = datetime(year, month, 1, tzinfo=_tz())
    nxt = datetime(year + (month == 12), month % 12 + 1, 1, tzinfo=_tz())
    return int(start.timestamp() * 1000), int(nxt.timestamp() * 1000)


def outage_stats(state: dict, start_ms: int, end_ms: int) -> dict:
    """Union of off-intervals inside the month: count, total, longest, by
    time of day, days without any outage."""
    ivs = sorted((max(iv[1], start_ms), min(iv[2] or end_ms, end_ms))
                 for iv in state.get("history", []))
    ivs = [(a, b) for a, b in ivs if b > a]
    merged: list[list[int]] = []
    for a, b in ivs:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    buckets = {"ніч (23–07)": 0, "ранок (07–12)": 0, "день (12–18)": 0, "вечір (18–23)": 0}
    days_hit = set()
    for a, b in merged:
        t = a
        while t < b:
            dt = datetime.fromtimestamp(t / 1000, _tz())
            days_hit.add(dt.date())
            h = dt.hour
            key = ("ніч (23–07)" if is_night(h) else "ранок (07–12)" if h < 12
                   else "день (12–18)" if h < 18 else "вечір (18–23)")
            step = min(b - t, 60_000 * (60 - dt.minute))
            buckets[key] += step // 60_000
            t += max(step, 60_000)
    longest = max(merged, key=lambda iv: iv[1] - iv[0], default=None)
    n_days = (end_ms - start_ms) // 86_400_000
    return {"count": len(merged), "minutes": sum((b - a) // 60_000 for a, b in merged),
            "longest": longest, "buckets": buckets,
            "clean_days": max(0, n_days - len(days_hit))}


async def build_month(state: dict, year: int, month: int, now_ms: int,
                      names: list[str]) -> str:
    """The 1st-of-month story. Fills missing days first (bounded)."""
    from app.core.power import dur
    _, ndays = monthrange(year, month)
    first = date(year, month, 1)
    today = datetime.fromtimestamp(now_ms / 1000, _tz()).date()
    end = min(date(year, month, ndays), today)
    days = [first + timedelta(days=i) for i in range((end - first).days + 1)] if end >= first else []
    for name in names:
        for d in days:
            rec = get(state, d.isoformat(), name)
            if rec is None or not rec.get("final"):
                await compute_day(state, name, d, now_ms)

    title = f"{MONTHS_UA[month]} {year}"
    partial = end < date(year, month, ndays)
    lines = [f"📊 <b>Енергія за {title}</b>" + (f" (1–{end.day})" if partial else "")]
    per_station, all_recs = {}, []
    for name in names:
        recs = [get(state, d.isoformat(), name) for d in days]
        recs = [r for r in recs if r]
        per_station[name] = recs
        all_recs += recs
    if not all_recs:
        return "\n".join(lines + ["Даних Deye за цей місяць немає."])
    T = total(all_recs)

    # money
    lines.append(f"\n💸 <b>За мережу заплачено {uah(T['spent'])}</b> "
                 f"(день {uah(T['spent_day'])} · ніч {uah(T['spent_night'])})")
    lines.append(f"Без станції було б {uah(T['would'])} → "
                 f"{'зекономлено' if T['saved'] >= 0 else 'переплачено'} <b>{uah(abs(T['saved']))}</b>")
    night_share = T["buy_night"] / T["buy"] * 100 if T["buy"] else 0
    lines.append(f"Куплено {T['buy']:.0f} кВт·год, з них уночі {night_share:.0f}% "
                 f"(нічна ціна вдвічі нижча)")

    # energy
    solar_share = T["gen"] / T["cons"] * 100 if T["cons"] else 0
    lines.append(f"\n⚡ Спожито {T['cons']:.0f} кВт·год · сонце дало {T['gen']:.0f} "
                 f"({solar_share:.0f}% споживання) · у мережу {T['sell']:.0f}")
    for name, recs in per_station.items():
        if not recs:
            continue
        t = total(recs)
        lines.append(f"• {html.escape(name.capitalize())}: 🏠 {t['cons']:.0f} · ☀️ {t['gen']:.0f} · "
                     f"з мережі {t['buy']:.0f} кВт·год → {uah(t['spent'])}")

    # sun
    by_day = {}
    for name, recs in per_station.items():
        for d in days:
            r = get(state, d.isoformat(), name)
            if r:
                by_day[d] = by_day.get(d, 0.0) + r["gen"]
    if by_day:
        best = max(by_day, key=by_day.get)
        worst = min(by_day, key=by_day.get)
        lines.append(f"\n☀️ Найсонячніший день — {best.day} {MONTHS_UA_GEN[month]} "
                     f"({by_day[best]:.1f} кВт·год), найтемніший — {worst.day} "
                     f"({by_day[worst]:.1f}); у середньому {statistics.mean(by_day.values()):.1f} на день")

    # outages
    s_ms, e_ms = _month_ms(year, month)
    o = outage_stats(state, s_ms, min(e_ms, now_ms))
    if o["count"]:
        a, b = o["longest"]
        la = datetime.fromtimestamp(a / 1000, _tz())
        lines.append(f"\n🔌 Без світла: <b>{dur(o['minutes'])}</b> за {o['count']} відключень · "
                     f"днів без відключень: {o['clean_days']}")
        lines.append(f"Найдовше — {la.day} {MONTHS_UA_GEN[month]} з {la.strftime('%H:%M')}, "
                     f"{dur((b - a) // 60_000)}")
        parts = [f"{k} {dur(v)}" for k, v in o["buckets"].items() if v]
        if parts:
            lines.append("Коли вимикали: " + " · ".join(parts))
    else:
        lines.append("\n🔌 Жодного відключення за місяць.")

    # batteries
    from app.core import energy
    caps = [c for c in (energy.capacity_line(state, n) for n in names) if c]
    if caps:
        lines.append("")
        lines += caps

    # previous month comparison
    prev = first - timedelta(days=1)
    prev_recs = [r for n in names for i in range(monthrange(prev.year, prev.month)[1])
                 if (r := get(state, date(prev.year, prev.month, i + 1).isoformat(), n))]
    if len(prev_recs) >= 20 * max(1, len(names)):
        P = total(prev_recs)
        def delta(cur, old):
            return f"{(cur - old) / old * 100:+.0f}%" if old else "—"
        lines.append(f"\n📈 Проти {MONTHS_UA[prev.month]}: витрати на мережу {delta(T['spent'], P['spent'])}"
                     f" · сонце {delta(T['gen'], P['gen'])} · споживання {delta(T['cons'], P['cons'])}")

    # bot cost
    try:
        from sqlalchemy import func, select
        from app import db as database
        from app.models import TokenUsage
        async with database.session() as s:
            cost = (await s.execute(select(func.coalesce(func.sum(TokenUsage.cost_usd), 0.0))
                                    .where(TokenUsage.at >= datetime.fromtimestamp(s_ms / 1000, timezone.utc),
                                           TokenUsage.at < datetime.fromtimestamp(e_ms / 1000, timezone.utc)))
                    ).scalar_one()
        if cost:
            lines.append(f"\n🤖 Робота бота за місяць: ${float(cost):.2f} (деталі /usage 30)")
    except Exception:
        logger.exception("month report: bot cost unavailable")

    no_curve = sum(1 for r in all_recs if not r.get("curve"))
    lines.append(f"\n<i>Тариф двозонний: день {settings.power_tariff_uah:g}, ніч "
                 f"{settings.power_tariff_night_uah:g} грн/кВт·год."
                 + (f" Для {no_curve} станціє-днів Deye не дав погодинних даних — "
                    "розбивку день/ніч оцінено." if no_curve else "") + "</i>")
    return "\n".join(lines)
