"""Per-phase load of a three-phase station (R13). Deterministic, no model.

Дом's Deye is a three-phase 20 kW inverter and reports the load of each
phase (LoadPowerL1..3). The owner names the phases in POWER_PHASES
(«дом:L2=Сусід,L3=Будинок»): L2 feeds the neighbour, L3 the house. Per day
and phase we keep, in power_state["phases"][date][station]:

  {"L1": {"day", "night", "off", "peak_w", "peak_ts", "hours": [24]}, …,
   "final": bool, "src": "deye" | "samples", "scale": float, "n": frames}

  day / night   kWh in the two tariff zones (23–07 is night)
  off           kWh taken while the station had no grid (from the batteries)
  hours         kWh per local hour — the daily profile

Source: Deye's own device history (/device/history, granularity 1, measure
points LoadPowerL1..3). When Deye has nothing for a day, the readings the
power tick already takes every few minutes (power_state["phase_samples"],
today and yesterday only). The sum of the phases is scaled to Deye's daily
consumption of the station when the two agree within 0.5×–2× — the same
rule as R10: Deye's daily total is the amount, the curve decides the shares.

Money per phase = day kWh × day tariff + night kWh × night tariff: what that
line would cost from the grid — the neighbour's bill. The month report also
shows the share of what the station really paid the grid operator
(purchase by zone × the phase's share of consumption in that zone).
"""
import html
import io
import logging
from calendar import monthrange
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from app.config import settings

logger = logging.getLogger(__name__)

PHASES = ("L1", "L2", "L3")
DAYS_KEEP = 40          # enough for last month's report on the 1st
BACK_DAYS = 35
PER_TICK = 2
MAX_TRIES = 3
GAP_CAP_S = 1800        # a reading holds until the next one, at most 30 min
SAMPLE_DAYS = 2
IDLE_W = 30             # an unnamed phase below this is not worth a line
WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "нд"]


def _tz() -> ZoneInfo:
    return ZoneInfo(settings.tz_name)


def _local(ts_s: float) -> datetime:
    return datetime.fromtimestamp(ts_s, _tz())


def _today(now_ms: int) -> date:
    return datetime.fromtimestamp(now_ms / 1000, _tz()).date()


def day_ms(d: date) -> tuple[int, int]:
    start = datetime(d.year, d.month, d.day, tzinfo=_tz())
    end = start + timedelta(days=1)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000)


# ---------- names ----------

def labels() -> dict[str, dict[str, str]]:
    """{station casefold: {phase: name}} — named phases first, in the order
    the owner wrote them, then the unnamed ones under their own name."""
    out: dict[str, dict[str, str]] = {}
    for part in (settings.power_phases or "").split(";"):
        if ":" not in part:
            continue
        st, rest = part.split(":", 1)
        st = st.strip().casefold()
        if not st:
            continue
        named: dict[str, str] = {}
        for item in rest.split(","):
            if "=" not in item:
                continue
            k, v = item.split("=", 1)
            k, v = k.strip().upper(), v.strip()
            if k in PHASES and v:
                named[k] = v
        out[st] = {**named, **{p: p for p in PHASES if p not in named}}
    return out


def icon(name: str) -> str:
    n = name.casefold()
    if "сус" in n:
        return "👤"
    if any(w in n for w in ("буд", "дім", "дом", "house")):
        return "🏡"
    return "▫️"


def title(ph: str, name: str) -> str:
    return f"{name} ({ph})" if name != ph else ph


def tariff_uah(o: dict) -> float:
    return o["day"] * settings.power_tariff_uah + o["night"] * settings.power_tariff_night_uah


def uah(x: float) -> str:
    return f"{x:,.0f}".replace(",", " ") + " грн"


def uah2(x: float) -> str:
    return f"{x:,.2f}".replace(",", " ") + " грн"


def _months():
    from app.core.energy_money import MONTHS_UA, MONTHS_UA_GEN
    return MONTHS_UA, MONTHS_UA_GEN


# ---------- live (from the readings the power tick already takes) ----------

async def live_readings() -> tuple[dict[str, list[str]], dict[str, dict]]:
    """(inverters per station, /device/latest readings) — both cached in
    deye_api, so this costs no extra Deye call on a tick."""
    from app.core import deye_api
    if not deye_api.enabled() or not labels():
        return {}, {}
    by = await deye_api.station_inverters()
    sns = sorted({sn for st in labels() for sn in by.get(st, [])})
    return by, (await deye_api.grid_presence(sns) if sns else {})


def _station_watts(st: str, by: dict, readings: dict) -> tuple[dict | None, dict]:
    for sn in by.get(st) or []:
        r = readings.get(sn) or {}
        if r.get("phases") and r.get("state") != 3:
            return r["phases"], r
    return None, {}


def card_line(by: dict, readings: dict) -> str | None:
    """«🏘 Фази Дом: 👤 Сусід 0.45 · 🏡 Будинок 0.12 кВт» for the pinned card."""
    out = []
    for st, names in labels().items():
        w, _ = _station_watts(st, by, readings)
        if not w:
            continue
        cells = [f"{icon(names[ph])} {html.escape(names[ph])} {w[ph] / 1000:.2f}"
                 for ph in names if ph in w and not (names[ph] == ph and w[ph] < IDLE_W)]
        if cells:
            out.append(f"🏘 Фази {html.escape(st.capitalize())}: " + " · ".join(cells) + " кВт")
    return "\n".join(out) or None


async def live_line() -> str | None:
    by, readings = await live_readings()
    return card_line(by, readings) if readings else None


def sample(state: dict, by: dict, readings: dict) -> int:
    """Keep the tick's per-phase reading (deduplicated by collection time) —
    the fallback curve when Deye's device history has nothing."""
    store = state.setdefault("phase_samples", {})
    added = 0
    for st in labels():
        w, r = _station_watts(st, by, readings)
        ts = r.get("ts")
        if not w or not ts:
            continue
        d = _local(ts).date().isoformat()
        rows = store.setdefault(d, {}).setdefault(st, [])
        if rows and rows[-1][0] >= int(ts):
            continue
        rows.append([int(ts)] + [round(w.get(p, 0.0)) for p in PHASES])
        added += 1
    for k in sorted(store)[:-SAMPLE_DAYS]:
        del store[k]
    return added


def samples_frames(state: dict, st: str, d: date) -> list[dict]:
    rows = state.get("phase_samples", {}).get(d.isoformat(), {}).get(st, [])
    return [{"ts": r[0], **dict(zip(PHASES, r[1:]))} for r in rows]


# ---------- one day (pure) ----------

def _blank() -> dict:
    return {"day": 0.0, "night": 0.0, "off": 0.0, "peak_w": 0.0, "peak_ts": None,
            "hours": [0.0] * 24}


def integrate(frames: list[dict], outages: list[tuple[int, int]] = ()) -> dict:
    """Frames {ts s, L1/L2/L3 W} → per phase kWh by tariff zone, during
    outages and per hour, plus the peak. A reading holds until the next one
    (gaps capped at 30 min); the last reading only counts for the peak."""
    from app.core.energy_money import is_night
    out = {p: _blank() for p in PHASES}
    pts = sorted((f for f in frames if f.get("ts")), key=lambda f: f["ts"])
    for cur, nxt in zip(pts, pts[1:]):
        dt_s = min(nxt["ts"] - cur["ts"], GAP_CAP_S)
        if dt_s <= 0:
            continue
        loc = _local(cur["ts"])
        zone = "night" if is_night(loc.hour) else "day"
        off = any(a <= cur["ts"] * 1000 < b for a, b in outages)
        for p in PHASES:
            w = cur.get(p)
            if w is None:
                continue
            kwh = max(0.0, float(w)) / 1000 * dt_s / 3600
            o = out[p]
            o[zone] += kwh
            o["hours"][loc.hour] += kwh
            if off:
                o["off"] += kwh
    for f in pts:
        for p in PHASES:
            w = f.get(p)
            if w is not None and float(w) > out[p]["peak_w"]:
                out[p]["peak_w"], out[p]["peak_ts"] = float(w), int(f["ts"])
    return out


def scale(raw: dict, cons_kwh: float | None) -> tuple[dict, float]:
    """Make the phases add up to Deye's daily consumption of the station
    (only when the two agree within 0.5×–2× — else the curve is kept)."""
    tot = sum(raw[p]["day"] + raw[p]["night"] for p in PHASES)
    f = 1.0
    if cons_kwh and tot > 0 and 0.5 <= cons_kwh / tot <= 2.0:
        f = cons_kwh / tot
    rec = {}
    for p in PHASES:
        o = raw[p]
        rec[p] = {"day": round(o["day"] * f, 3), "night": round(o["night"] * f, 3),
                  "off": round(o["off"] * f, 3), "peak_w": round(o["peak_w"]),
                  "peak_ts": o["peak_ts"], "hours": [round(h * f, 3) for h in o["hours"]]}
    return rec, round(f, 3)


def outages(state: dict, st: str, start_ms: int, end_ms: int) -> list[tuple[int, int]]:
    """This station's off-intervals clipped to [start, end)."""
    names = {sn: (s.get("name") or "").casefold()
             for sn, s in state.get("stations", {}).items()}
    out = []
    for iv in state.get("history", []):
        if names.get(iv[0], str(iv[0]).casefold()) != st:
            continue
        a, b = max(iv[1], start_ms), min(iv[2] or end_ms, end_ms)
        if b > a:
            out.append((a, b))
    return out


# ---------- records ----------

def _days(state: dict) -> dict:
    return state.setdefault("phases", {})


def get(state: dict, day: str, st: str) -> dict | None:
    rec = _days(state).get(day, {}).get(st)
    return rec if rec and "L1" in rec else None


async def compute_day(state: dict, st: str, d: date, now_ms: int) -> dict | None:
    """Deye's per-phase curve (else the tick's samples) for one station-day,
    scaled to Deye's daily consumption, stored and returned."""
    from app.core import deye_api, energy_money as em
    frames, src = [], "deye"
    sns = (await deye_api.station_inverters()).get(st) or []
    if sns:
        raw = await deye_api.device_frames(sns[0], d.isoformat(),
                                           list(deye_api.PHASE_POINTS.values()))
        if raw is None:
            state["phase_api_down_ms"] = now_ms
            raw = []
        frames = [{"ts": f["ts"], **{p: f[k] for p, k in deye_api.PHASE_POINTS.items() if k in f}}
                  for f in raw]
    if len(frames) < 2:
        frames, src = samples_frames(state, st, d), "samples"
    if len(frames) < 2:
        return None
    s_ms, e_ms = day_ms(d)
    raw = integrate(frames, outages(state, st, s_ms, e_ms))
    erec = em.get(state, d.isoformat(), st)
    if erec is None or (not erec.get("final") and now_ms >= e_ms):
        erec = await em.compute_day(state, st, d, now_ms) or erec
    rec, f = scale(raw, (erec or {}).get("cons"))
    rec.update(final=src == "deye" and now_ms >= e_ms + 30 * 60_000,
               src=src, scale=f, n=len(frames))
    _days(state).setdefault(d.isoformat(), {})[st] = rec
    for k in sorted(_days(state))[:-DAYS_KEEP]:
        del _days(state)[k]
    return rec


def pending(state: dict, stations: list[str], now_ms: int, back: int = BACK_DAYS
            ) -> list[tuple[str, date]]:
    """Ended days (30 min ago) without a final record that are still worth
    a try, newest first."""
    today = _today(now_ms)
    tries = state.get("phase_tries", {})
    out = []
    for i in range(1, back + 1):
        d = today - timedelta(days=i)
        if now_ms < day_ms(d)[1] + 30 * 60_000:
            continue
        for st in stations:
            rec = get(state, d.isoformat(), st)
            if rec and rec.get("final"):
                continue
            if tries.get(f"{d.isoformat()}|{st}", 0) >= MAX_TRIES:
                continue
            out.append((st, d))
    return out


API_BACKOFF_MS = 30 * 60_000


async def backfill(state: dict, now_ms: int, limit: int = PER_TICK) -> int:
    """A couple of past days per tick. A try counts only when Deye answered;
    when its device history is down, wait 30 min before asking again."""
    if state.get("phase_tries_v") != 3:      # r13.2: earlier tries / backoff were
        state["phase_tries"], state["phase_tries_v"] = {}, 3   # a request-format error
        state.pop("phase_api_down_ms", None)
        if state.get("phase_month_report") not in state.get("phase_months", {}):
            state.pop("phase_month_report", None)
    if now_ms - state.get("phase_api_down_ms", 0) < API_BACKOFF_MS:
        return 0
    tries = state.setdefault("phase_tries", {})
    done = 0
    for st, d in pending(state, list(labels()), now_ms)[:limit]:
        before = state.get("phase_api_down_ms", 0)
        rec = await compute_day(state, st, d, now_ms)
        if state.get("phase_api_down_ms", 0) != before:
            break                            # API failed — not the day's fault
        if rec is None or not rec.get("final"):
            key = f"{d.isoformat()}|{st}"
            tries[key] = tries.get(key, 0) + 1
        else:
            done += 1
    oldest = (_today(now_ms) - timedelta(days=BACK_DAYS + 5)).isoformat()
    for k in [k for k in tries if k.split("|")[0] < oldest]:
        del tries[k]
    return done


# ---------- sums ----------

def total(recs: list[dict]) -> dict:
    out = {p: {**_blank(), "kwh": 0.0, "uah": 0.0} for p in PHASES}
    for r in recs:
        for p in PHASES:
            o, t = r[p], out[p]
            for k in ("day", "night", "off"):
                t[k] += o[k]
            t["hours"] = [a + b for a, b in zip(t["hours"], o["hours"])]
            if o["peak_w"] > t["peak_w"]:
                t["peak_w"], t["peak_ts"] = o["peak_w"], o["peak_ts"]
    for p in PHASES:
        t = out[p]
        t["kwh"] = t["day"] + t["night"]
        t["uah"] = tariff_uah(t)
    return out


def shown(names: dict, T: dict) -> list[str]:
    """Named phases always; an unnamed one only if it consumed anything."""
    return [p for p in names if names[p] != p or T[p]["kwh"] >= 0.05]


def month_days(year: int, month: int, now_ms: int) -> list[date]:
    first = date(year, month, 1)
    last = min(date(year, month, monthrange(year, month)[1]), _today(now_ms))
    return [first + timedelta(days=i) for i in range((last - first).days + 1)] if last >= first else []


def month_recs(state: dict, st: str, year: int, month: int, now_ms: int
               ) -> list[tuple[date, dict]]:
    return [(d, r) for d in month_days(year, month, now_ms)
            if (r := get(state, d.isoformat(), st))]


async def ensure_month(state: dict, st: str, year: int, month: int, now_ms: int) -> None:
    """Fill the month's missing / unfinished days (for on-demand views)."""
    for d in month_days(year, month, now_ms):
        rec = get(state, d.isoformat(), st)
        if rec is None or not rec.get("final"):
            try:
                await compute_day(state, st, d, now_ms)
            except Exception:
                logger.exception("phases: day %s %s failed", st, d)


def grid_share(state: dict, st: str, pairs: list[tuple[date, dict]]) -> dict[str, float]:
    """≈ what the station actually paid for the grid, split by each phase's
    share of consumption in the same tariff zone of the same day."""
    from app.core import energy_money as em
    out = {p: 0.0 for p in PHASES}
    for d, r in pairs:
        e = em.get(state, d.isoformat(), st)
        if not e:
            continue
        for zone, price in (("day", settings.power_tariff_uah),
                            ("night", settings.power_tariff_night_uah)):
            tot = sum(r[p][zone] for p in PHASES)
            if tot <= 0:
                continue
            for p in PHASES:
                out[p] += e[f"buy_{zone}"] * r[p][zone] / tot * price
    return out


def busiest_window(hours: list[float], width: int = 4) -> tuple[int, float]:
    """(start hour, share of the day) of the busiest `width`-hour window."""
    tot = sum(hours)
    if tot <= 0:
        return 0, 0.0
    best = max(range(24), key=lambda h: sum(hours[(h + i) % 24] for i in range(width)))
    return best, sum(hours[(best + i) % 24] for i in range(width)) / tot


# ---------- Telegram texts ----------

async def daily_block(state: dict, now_ms: int) -> list[str]:
    """For the 21:00 energy report: today per phase + the month so far."""
    MONTHS_UA, MONTHS_UA_GEN = _months()
    today = _today(now_ms)
    lines: list[str] = []
    for st, names in labels().items():
        rec = await compute_day(state, st, today, now_ms)
        if rec is None:
            continue
        T1 = total([rec])
        lines.append(f"\n🏘 <b>Фази · {html.escape(st.capitalize())}</b> (сьогодні)")
        for p in shown(names, T1):
            o = T1[p]
            lines.append(f"{icon(names[p])} {html.escape(title(p, names[p]))}: <b>{o['kwh']:.1f}</b> кВт·год "
                         f"(день {o['day']:.1f} / ніч {o['night']:.1f}) → <b>{uah(o['uah'])}</b>"
                         + (f" · з батарей {o['off']:.1f}" if o["off"] >= 0.05 else ""))
        pairs = month_recs(state, st, today.year, today.month, now_ms)
        T = total([r for _, r in pairs])
        mtd = [f"{icon(names[p])} {html.escape(names[p])} {T[p]['kwh']:.1f} кВт·год → <b>{uah(T[p]['uah'])}</b>"
               for p in names if names[p] != p]
        gap = today.day - len(pairs)
        if mtd:
            lines.append(f"🧾 З 1 {MONTHS_UA_GEN[today.month]}: " + " · ".join(mtd)
                         + (f" <i>({gap} дн. ще рахуються)</i>" if gap > 0 else ""))
    return lines


def _day_table(names: dict, cols: list[str], pairs: list[tuple[date, dict]]) -> str:
    head = "Дата  " + "".join(f"{names[p][:7]:>8}" for p in cols)
    rows = [head]
    for d, r in pairs:
        rows.append(f"{d.strftime('%d.%m')} " + "".join(
            f"{r[p]['day'] + r[p]['night']:>8.1f}" for p in cols))
    return "<pre>" + html.escape("\n".join(rows)) + "</pre>"


async def overview(state: dict, st: str, now_ms: int, by: dict, readings: dict) -> str:
    """/phases: now, today, the month so far with a per-day table."""
    MONTHS_UA, _ = _months()
    names = labels()[st]
    today = _today(now_ms)
    lines = [f"🏘 <b>Фази · {html.escape(st.capitalize())}</b>"]
    w, _ = _station_watts(st, by, readings)
    if w:
        lines.append("Зараз: " + " · ".join(
            f"{icon(names[p])} {html.escape(names[p])} {w[p] / 1000:.2f}"
            for p in names if p in w and not (names[p] == p and w[p] < IDLE_W)) + " кВт")
    await ensure_month(state, st, today.year, today.month, now_ms)
    pairs = month_recs(state, st, today.year, today.month, now_ms)
    if not pairs:
        return "\n".join(lines + ["Deye ще не дав даних по фазах за цей місяць."])
    rec = get(state, today.isoformat(), st)
    if rec:
        T1 = total([rec])
        lines.append("Сьогодні: " + " · ".join(
            f"{icon(names[p])} {html.escape(names[p])} {T1[p]['kwh']:.1f} кВт·год → {uah(T1[p]['uah'])}"
            for p in shown(names, T1)))
    T = total([r for _, r in pairs])
    cols = shown(names, T)
    lines.append(f"\n📆 <b>{MONTHS_UA[today.month].capitalize()} (1–{today.day})</b>")
    for p in cols:
        o = T[p]
        lines.append(f"{icon(names[p])} {html.escape(title(p, names[p]))}: <b>{o['kwh']:.1f}</b> кВт·год "
                     f"(день {o['day']:.1f} / ніч {o['night']:.1f}) → <b>{uah2(o['uah'])}</b>"
                     + (f" · з батарей {o['off']:.1f}" if o["off"] >= 0.05 else ""))
    all_kwh = sum(T[p]["kwh"] for p in PHASES)
    if all_kwh > 0:
        lines.append("⚖️ Частка: " + " · ".join(
            f"{html.escape(names[p])} {T[p]['kwh'] / all_kwh * 100:.0f}%" for p in cols))
    lines.append(_day_table(names, cols, pairs))
    lines.append(f"<i>Ціна за тарифом: день {settings.power_tariff_uah:g} · ніч "
                 f"{settings.power_tariff_night_uah:g} грн/кВт·год.</i>")
    return "\n".join(lines)


def _when_txt(ts: int | None) -> str:
    if not ts:
        return "—"
    return _local(ts).strftime("%d.%m о %H:%M")


def month_text(state: dict, st: str, year: int, month: int, now_ms: int) -> str | None:
    """The neighbour's bill and the month per phase. None without data."""
    MONTHS_UA, MONTHS_UA_GEN = _months()
    names = labels().get(st)
    if not names:
        return None
    pairs = month_recs(state, st, year, month, now_ms)
    if not pairs:
        return None
    T = total([r for _, r in pairs])
    cols = shown(names, T)
    ndays = monthrange(year, month)[1]
    partial = len(pairs) < ndays
    lines = [f"🧾 <b>Фази · {html.escape(st.capitalize())} · {MONTHS_UA[month]} {year}</b>"
             + (f" <i>({len(pairs)} з {ndays} дн.)</i>" if partial else "")]
    share = grid_share(state, st, pairs)
    td, tn = settings.power_tariff_uah, settings.power_tariff_night_uah
    for p in cols:
        o, nm = T[p], names[p]
        per_day = {d: r[p]["day"] + r[p]["night"] for d, r in pairs}
        top = max(per_day, key=per_day.get)
        h0, sh = busiest_window(o["hours"])
        lines.append("")
        if nm != p and "сус" in nm.casefold():
            lines.append(f"{icon(nm)} <b>{html.escape(title(p, nm))} — рахунок</b>")
            lines.append(f"Спожито <b>{o['kwh']:.1f} кВт·год</b>")
            lines.append(f"• день {o['day']:.1f} × {td:g} = {uah2(o['day'] * td)}")
            lines.append(f"• ніч {o['night']:.1f} × {tn:g} = {uah2(o['night'] * tn)}")
            lines.append(f"<b>До оплати: {uah2(o['uah'])}</b>")
        else:
            lines.append(f"{icon(nm)} <b>{html.escape(title(p, nm))}</b>: <b>{o['kwh']:.1f}</b> кВт·год "
                         f"(день {o['day']:.1f} / ніч {o['night']:.1f}) → {uah(o['uah'])} за тарифом")
        lines.append(f"У середньому {o['kwh'] / len(pairs):.1f} кВт·год/день · найбільше "
                     f"{top.strftime('%d.%m')} ({per_day[top]:.1f}) · пік {o['peak_w'] / 1000:.1f} кВт "
                     f"{_when_txt(o['peak_ts'])}")
        if sh > 0:
            lines.append(f"Найактивніше {h0:02d}–{(h0 + 4) % 24:02d} год ({sh * 100:.0f}% споживання)")
        if o["off"] >= 0.05:
            lines.append(f"Під час відключень — з батарей {o['off']:.1f} кВт·год")
    all_kwh = sum(T[p]["kwh"] for p in PHASES)
    if all_kwh > 0:
        lines.append("\n⚖️ Частка фаз: " + " · ".join(
            f"{html.escape(names[p])} {T[p]['kwh'] / all_kwh * 100:.0f}%" for p in cols))
    paid = sum(share.values())
    if paid > 0:
        lines.append(f"💸 Фактично за мережу ({html.escape(st.capitalize())}): {uah(paid)}; пропорційно "
                     "споживанню — " + " · ".join(f"{html.escape(names[p])} ≈ {uah(share[p])}"
                                                   for p in cols)
                     + " <i>(решту покрили сонце й батареї)</i>")
    prev = date(year, month, 1) - timedelta(days=1)
    pm = state.get("phase_months", {}).get(f"{prev.year}-{prev.month:02d}", {}).get(st)
    if pm:
        def delta(cur, old):
            return f"{(cur - old) / old * 100:+.0f}%" if old else "—"
        lines.append(f"📈 Проти {MONTHS_UA[prev.month]}: " + " · ".join(
            f"{html.escape(names[p])} {delta(T[p]['kwh'], pm.get(p, {}).get('kwh', 0))}"
            for p in cols if p in pm))
    samples = sum(1 for _, r in pairs if r.get("src") == "samples")
    lines.append(f"\n<i>Ціна за тарифом: день {td:g} · ніч ({settings.power_night_from:02d}–"
                 f"{settings.power_night_to:02d}) {tn:g} грн/кВт·год. Фази — з Deye, звірені з добовим "
                 f"споживанням станції."
                 + (f" {samples} дн. пораховано з замірів бота." if samples else "")
                 + " Деталі по днях — у файлі.</i>")
    return "\n".join(lines)


def remember_month(state: dict, st: str, year: int, month: int, now_ms: int) -> None:
    """Monthly totals kept for good (comparison + the «Місяці» sheet)."""
    pairs = month_recs(state, st, year, month, now_ms)
    if not pairs:
        return
    T = total([r for _, r in pairs])
    state.setdefault("phase_months", {}).setdefault(f"{year}-{month:02d}", {})[st] = {
        p: {k: round(T[p][k], 3) for k in ("day", "night", "off", "kwh", "uah")} | {"days": len(pairs)}
        for p in PHASES}


def month_due(state: dict, now_ms: int) -> tuple[int, int] | None:
    """Last month's phase report: once, from the 1st at the monthly-report
    hour, after its days are computed (or given up on). The first run after
    deploy sends the previous month too."""
    now = datetime.fromtimestamp(now_ms / 1000, _tz())
    prev = now.date().replace(day=1) - timedelta(days=1)
    key = f"{prev.year}-{prev.month:02d}"
    if state.get("phase_month_report") == key:
        return None
    if now.day == 1 and now.hour < settings.energy_month_report_hour:
        return None
    back = (now.date() - date(prev.year, prev.month, 1)).days
    left = [x for x in pending(state, list(labels()), now_ms, min(back, BACK_DAYS))
            if (x[1].year, x[1].month) == (prev.year, prev.month)]
    return None if left else (prev.year, prev.month)


# ---------- Excel ----------

def xlsx_name(st: str, year: int, month: int) -> str:
    return f"Фази_{st.capitalize()}_{year}-{month:02d}.xlsx"


def build_xlsx(state: dict, st: str, year: int, month: int, now_ms: int) -> bytes:
    """The tracking file: summary, per day, per hour, months, tariffs.
    Values, not formulas — phone viewers do not recalculate."""
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, Reference
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    from app.core import energy_money as em
    MONTHS_UA, _ = _months()
    names = labels()[st]
    pairs = month_recs(state, st, year, month, now_ms)
    T = total([r for _, r in pairs])
    cols = shown(names, T)
    share = grid_share(state, st, pairs)
    td, tn = settings.power_tariff_uah, settings.power_tariff_night_uah

    bold = Font(bold=True)
    head_fill = PatternFill("solid", fgColor="DDE7F0")
    bill_fill = PatternFill("solid", fgColor="FFF2CC")
    thin = Side(style="thin", color="BFBFBF")
    box = Border(top=thin, bottom=thin, left=thin, right=thin)
    KWH, MONEY = "0.00", '#,##0.00'

    def header(ws, row, values):
        for i, v in enumerate(values, 1):
            c = ws.cell(row=row, column=i, value=v)
            c.font, c.fill, c.border = bold, head_fill, box
            c.alignment = Alignment(wrap_text=True, vertical="center", horizontal="center")

    def widths(ws, w):
        for i, x in enumerate(w, 1):
            ws.column_dimensions[get_column_letter(i)].width = x

    wb = Workbook()
    # 1. Summary
    ws = wb.active
    ws.title = "Підсумок"
    ws["A1"] = f"Фази · {st.capitalize()} · {MONTHS_UA[month]} {year}"
    ws["A1"].font = Font(bold=True, size=14)
    ws["A2"] = (f"Днів із даними: {len(pairs)} з {monthrange(year, month)[1]} · сформовано "
                f"{datetime.fromtimestamp(now_ms / 1000, _tz()).strftime('%d.%m.%Y %H:%M')}")
    header(ws, 4, ["Фаза", "Назва", "День, кВт·год", "Ніч, кВт·год", "Разом, кВт·год",
                   "За тарифом, грн", "Частка, %", "З батарей, кВт·год", "Пік, кВт",
                   "Пік — коли", "Середньо, кВт·год/день", "≈ частка оплати мережі, грн"])
    all_kwh = sum(T[p]["kwh"] for p in PHASES) or 1.0
    row = 5
    for p in cols:
        o = T[p]
        vals = [p, names[p], o["day"], o["night"], o["kwh"], o["uah"], o["kwh"] / all_kwh * 100,
                o["off"], o["peak_w"] / 1000, _when_txt(o["peak_ts"]),
                o["kwh"] / max(1, len(pairs)), share[p]]
        for i, v in enumerate(vals, 1):
            c = ws.cell(row=row, column=i, value=v)
            c.border = box
            if i in (3, 4, 5, 8, 11):
                c.number_format = KWH
            elif i in (6, 12):
                c.number_format = MONEY
            elif i in (7, 9):
                c.number_format = "0.0"
        row += 1
    row += 1
    for p in cols:
        if names[p] != p and "сус" in names[p].casefold():
            o = T[p]
            for label, val, fmt in ((f"Рахунок: {names[p]} ({p})", None, None),
                                    (f"День {o['day']:.2f} кВт·год × {td:g}", o["day"] * td, MONEY),
                                    (f"Ніч {o['night']:.2f} кВт·год × {tn:g}", o["night"] * tn, MONEY),
                                    ("До оплати, грн", o["uah"], MONEY)):
                a = ws.cell(row=row, column=1, value=label)
                b = ws.cell(row=row, column=5, value=val)
                a.fill = b.fill = bill_fill
                if val is None or label.startswith("До оплати"):
                    a.font = b.font = bold
                if fmt:
                    b.number_format = fmt
                row += 1
            row += 1
    ws.cell(row=row, column=1, value=f"Тариф: день {td:g} грн/кВт·год · ніч "
                                     f"({settings.power_night_from:02d}:00–{settings.power_night_to:02d}:00) "
                                     f"{tn:g} грн/кВт·год")
    ws.cell(row=row + 1, column=1, value="«За тарифом» — скільки ця фаза коштувала б із мережі. "
                                         "«≈ частка оплати мережі» — фактична купівля станції за "
                                         "зонами, поділена пропорційно споживанню фаз.")
    widths(ws, [8, 14, 12, 12, 13, 14, 10, 13, 9, 14, 14, 16])
    ws.row_dimensions[4].height = 45
    ws.freeze_panes = "A5"

    # 2. Per day
    wd = wb.create_sheet("По днях")
    hdr = ["Дата", "День"]
    for p in cols:
        nm = names[p]
        hdr += [f"{nm} день, кВт·год", f"{nm} ніч, кВт·год", f"{nm} разом, кВт·год",
                f"{nm}, грн", f"{nm} з батарей, кВт·год"]
    hdr += ["Станція (Deye), кВт·год", "Куплено з мережі, кВт·год", "Без світла, год", "Джерело"]
    header(wd, 1, hdr)
    r_i = 2
    for d, r in pairs:
        s_ms, e_ms = day_ms(d)
        off_h = sum(b - a for a, b in outages(state, st, s_ms, e_ms)) / 3_600_000
        e = em.get(state, d.isoformat(), st) or {}
        vals: list = [d, WEEKDAYS[d.weekday()]]
        for p in cols:
            o = r[p]
            vals += [o["day"], o["night"], o["day"] + o["night"], tariff_uah(o), o["off"]]
        vals += [e.get("cons"), e.get("buy"), round(off_h, 2),
                 "Deye" if r.get("src") == "deye" else "заміри бота"]
        for i, v in enumerate(vals, 1):
            c = wd.cell(row=r_i, column=i, value=v)
            c.border = box
            if i == 1:
                c.number_format = "DD.MM.YYYY"
            elif isinstance(v, float):
                c.number_format = MONEY if (i - 3) % 5 == 3 and i < 3 + 5 * len(cols) else KWH
        r_i += 1
    tot = ["Разом", ""]
    for p in cols:
        o = T[p]
        tot += [o["day"], o["night"], o["kwh"], o["uah"], o["off"]]
    tot += [sum((em.get(state, d.isoformat(), st) or {}).get("cons") or 0 for d, _ in pairs),
            sum((em.get(state, d.isoformat(), st) or {}).get("buy") or 0 for d, _ in pairs), None, ""]
    for i, v in enumerate(tot, 1):
        c = wd.cell(row=r_i, column=i, value=v)
        c.font, c.fill, c.border = bold, head_fill, box
        if isinstance(v, float):
            c.number_format = MONEY if (i - 3) % 5 == 3 and i < 3 + 5 * len(cols) else KWH
    widths(wd, [11, 5] + [10, 10, 10, 10, 11] * len(cols) + [12, 12, 10, 11])
    wd.row_dimensions[1].height = 48
    wd.freeze_panes = "C2"
    if pairs:
        ch = BarChart()
        ch.type, ch.grouping, ch.overlap = "col", "stacked", 100
        ch.title, ch.y_axis.title = "Споживання по фазах, кВт·год/день", "кВт·год"
        for j, p in enumerate(cols):
            col = 3 + j * 5 + 2
            ch.add_data(Reference(wd, min_col=col, min_row=1, max_row=1 + len(pairs)),
                        titles_from_data=True)
        ch.set_categories(Reference(wd, min_col=1, min_row=2, max_row=1 + len(pairs)))
        ch.height, ch.width = 9, 22
        wd.add_chart(ch, f"A{r_i + 3}")

    # 3. Per hour
    wh = wb.create_sheet("По годинах")
    header(wh, 1, ["Година"] + [f"{names[p]}, кВт (середнє)" for p in cols])
    n = max(1, len(pairs))
    for h in range(24):
        wh.cell(row=h + 2, column=1, value=f"{h:02d}:00")
        for j, p in enumerate(cols):
            c = wh.cell(row=h + 2, column=j + 2, value=T[p]["hours"][h] / n)
            c.number_format = "0.000"
    widths(wh, [9] + [16] * len(cols))
    wh.row_dimensions[1].height = 32
    ch = BarChart()
    ch.type, ch.title, ch.y_axis.title = "col", "Середнє навантаження по годинах", "кВт"
    ch.add_data(Reference(wh, min_col=2, max_col=1 + len(cols), min_row=1, max_row=25),
                titles_from_data=True)
    ch.set_categories(Reference(wh, min_col=1, min_row=2, max_row=25))
    ch.height, ch.width = 9, 22
    wh.add_chart(ch, "F2")

    # 4. Months (kept for good)
    wm = wb.create_sheet("Місяці")
    mh = ["Місяць"]
    for p in cols:
        mh += [f"{names[p]}, кВт·год", f"{names[p]}, грн"]
    header(wm, 1, mh + ["Днів"])
    months = {k: v[st] for k, v in sorted(state.get("phase_months", {}).items()) if st in v}
    months[f"{year}-{month:02d}"] = {p: {"kwh": T[p]["kwh"], "uah": T[p]["uah"]} for p in PHASES} \
        | {"_days": len(pairs)}
    for i, (ym, m) in enumerate(sorted(months.items()), 2):
        y, mo = int(ym[:4]), int(ym[5:])
        wm.cell(row=i, column=1, value=f"{MONTHS_UA[mo]} {y}")
        for j, p in enumerate(cols):
            a = wm.cell(row=i, column=2 + 2 * j, value=(m.get(p) or {}).get("kwh"))
            b = wm.cell(row=i, column=3 + 2 * j, value=(m.get(p) or {}).get("uah"))
            a.number_format, b.number_format = KWH, MONEY
        wm.cell(row=i, column=2 + 2 * len(cols),
                value=m.get("_days") or next((m[p].get("days") for p in PHASES
                                              if isinstance(m.get(p), dict) and m[p].get("days")), None))
    widths(wm, [16] + [13, 12] * len(cols) + [7])

    # 5. Tariffs
    wt = wb.create_sheet("Тарифи")
    for i, (k, v) in enumerate((("День, грн/кВт·год", td), ("Ніч, грн/кВт·год", tn),
                                ("Ніч з", f"{settings.power_night_from:02d}:00"),
                                ("Ніч до", f"{settings.power_night_to:02d}:00")), 1):
        wt.cell(row=i, column=1, value=k).font = bold
        wt.cell(row=i, column=2, value=v)
    widths(wt, [20, 10])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ---------- one pass from power.tick ----------

async def run(state: dict, now_ms: int, send, send_file) -> None:
    """Sample the live phases, backfill past days, send last month's report
    + file once. Isolated: never raises."""
    if not labels():
        return
    try:
        by, readings = await live_readings()
        if readings:
            sample(state, by, readings)
    except Exception:
        logger.exception("phases: sampling failed")
    try:
        n = await backfill(state, now_ms)
        if n:
            logger.info("phases: backfilled %d station-day(s)", n)
    except Exception:
        logger.exception("phases: backfill failed")
    try:
        due = month_due(state, now_ms)
        if due:
            y, m = due
            for st in labels():
                text = month_text(state, st, y, m, now_ms)
                if text is None:
                    continue
                state["phase_month_report"] = f"{y}-{m:02d}"
                await send(text, True)
                await send_file(xlsx_name(st, y, m), build_xlsx(state, st, y, m, now_ms),
                                f"📎 Фази {st.capitalize()} · {_months()[0][m]} {y}")
                remember_month(state, st, y, m, now_ms)
                logger.info("phases: monthly report sent for %s %d-%02d", st, y, m)
    except Exception:
        logger.exception("phases: monthly report failed")
