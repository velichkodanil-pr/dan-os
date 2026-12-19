"""R15 — read-only power snapshot for the Android Home screen widget.

The widget cannot sign Telegram initData and must not hold a key, so
GET /widget/power is public by the owner's decision (DECISIONS 2026-12-19).
It serves only what the power card already shows: grid on/off per station,
battery, sun, load, runtime, outage minutes, today's kWh and money, and a
coarse curve of today. Never: device SN, station id, coordinates, the Ajax
security state, mail, or history beyond today / the last 7 days. Switched
off with WIDGET_POWER_PUBLIC=false (the route then answers 404).

Deterministic, no model, no writes: Deye calls go through deye_api's own
caches, today's totals and curve are cached for DAY_SECONDS, the whole
snapshot for SNAPSHOT_SECONDS, and it is built under one lock — a crowd of
requests costs at most one Deye round every few minutes.
"""
import asyncio
import logging
import time
from datetime import datetime, timedelta

from app.config import settings
from app.core import power

logger = logging.getLogger(__name__)

SCHEMA = 1
SNAPSHOT_SECONDS = 120
DAY_SECONDS = 600
CURVE_STEP_MIN = 30          # 48 points a day at most

_snapshot: dict = {"at": 0.0, "data": None}
_day: dict = {"at": 0.0, "date": "", "recs": {}, "curves": {}}
_lock: dict = {"loop": None, "lock": None}


def enabled() -> bool:
    return settings.widget_power_public and bool(settings.power_mail_from)


def _get_lock() -> asyncio.Lock:
    """One lock per event loop (tests run each in its own loop)."""
    loop = asyncio.get_running_loop()
    if _lock["loop"] is not loop:
        _lock.update(loop=loop, lock=asyncio.Lock())
    return _lock["lock"]


def reset_cache() -> None:
    _snapshot.update(at=0.0, data=None)
    _day.update(at=0.0, date="", recs={}, curves={})


# ---------- pure ----------

def _int(x) -> int | None:
    return None if x is None else int(round(float(x)))


def _one(x) -> float | None:
    return None if x is None else round(float(x), 1)


def curve_points(frames: list[dict], day_start_ms: int,
                 step_min: int = CURVE_STEP_MIN) -> list[list]:
    """Deye 5-min frames -> [[minute of day, pv W, load W, soc %], ...]: the
    mean power of each bucket and its last SOC, buckets in time order."""
    buckets: dict[int, list[dict]] = {}
    for f in frames:
        ts = f.get("ts")
        if ts is None:
            continue
        minute = int((ts * 1000 - day_start_ms) // 60_000)
        if not 0 <= minute < 1440:
            continue
        buckets.setdefault(minute // step_min * step_min, []).append(f)
    out = []
    for m in sorted(buckets):
        rows = buckets[m]

        def mean(key):
            vals = [r[key] for r in rows if r.get(key) is not None]
            return _int(sum(vals) / len(vals)) if vals else None
        socs = [r["soc"] for r in rows if r.get("soc") is not None]
        out.append([m, mean("pv"), mean("load"), _int(socs[-1]) if socs else None])
    return out


def battery_flow(lv) -> tuple[int | None, int | None]:
    """(charge W, discharge W), each ≥ 0. Deye's batteryPower is positive
    while discharging (the same reading energy.capacity_step relies on)."""
    ch, dis = lv.charge_w, lv.discharge_w
    if ch is None and dis is None and lv.battery_w is not None:
        ch, dis = max(0.0, -lv.battery_w), max(0.0, lv.battery_w)
    return _int(ch), _int(dis)


def station_row(st: dict, lv, rec: dict | None, curve: list, now_ms: int) -> dict:
    from app.core import energy, energy_money as em
    key = st["name"].casefold()
    row = {"name": st["name"].capitalize(), "grid": st["status"], "since": st["since_ms"],
           "live": lv is not None}
    if lv is not None:
        stale = bool(lv.updated_ts and now_ms / 1000 - lv.updated_ts
                     > settings.deye_offline_minutes * 60)
        cap = energy.battery_kwh().get(key)
        hrs = (energy.runtime_hours(cap, lv.soc, lv.load_w, lv.pv_w)
               if cap and not stale else None)
        ch, dis = battery_flow(lv)
        row.update({
            "online": lv.online is not False and not stale,
            "updated": int(lv.updated_ts * 1000) if lv.updated_ts else None,
            "soc": _int(lv.soc), "approx": energy.voltage_soc(key),
            "pv": _int(lv.pv_w), "load": _int(lv.load_w), "grid_w": _int(lv.grid_w),
            "charge": ch, "discharge": dis, "temp": _one(lv.bat_temp),
            "cap_kwh": cap, "kwp": _one(lv.capacity_kwp),
            "runtime_min": int(round(hrs * 60)) if hrs else None,
        })
    if rec:
        m = em.money(rec)
        row["today"] = {"gen": _one(rec["gen"]), "cons": _one(rec["cons"]),
                        "buy": _one(rec["buy"]), "sell": _one(rec["sell"]),
                        "spent": _int(m["spent"]), "saved": _int(m["saved"])}
    row["curve"] = curve
    return row


def build(state: dict, now_ms: int, live: dict, recs: dict, curves: dict) -> dict:
    """The widget's JSON. Pure: state = power_state, live = deye_api.live(),
    recs / curves keyed by station name casefold."""
    from app.core import energy_money as em
    ov, since = power.overall(state)
    day_start = power._day_start_ms(now_ms)
    t_min, t_cnt = power.off_minutes(state, day_start, now_ms)
    w_min, w_cnt = power.off_minutes(state, day_start - 6 * power.DAY_MS, now_ms)
    polled = state.get("polled_ms") or None
    stations = [station_row(st, live.get(st["name"].casefold()),
                            recs.get(st["name"].casefold()),
                            curves.get(st["name"].casefold(), []), now_ms)
                for st in sorted(state.get("stations", {}).values(), key=lambda s: s["name"])]
    today = None
    day_recs = [r for r in recs.values() if r]
    if day_recs:
        t = em.total(day_recs)
        today = {"gen": _one(t["gen"]), "cons": _one(t["cons"]), "buy": _one(t["buy"]),
                 "sell": _one(t["sell"]), "spent": _int(t["spent"]), "saved": _int(t["saved"])}
    return {
        "v": SCHEMA, "at": now_ms, "tz": settings.tz_name,
        "overall": ov, "since": since or None,
        "checked": polled,
        "mail_ok": bool(polled) and now_ms - polled <= power.STALE_MINUTES * 60_000,
        "off_today_min": t_min, "outages_today": t_cnt,
        "off_week_min": w_min, "outages_week": w_cnt,
        "tariff": {"day": settings.power_tariff_uah, "night": settings.power_tariff_night_uah,
                   "night_from": settings.power_night_from,
                   "night_to": settings.power_night_to},
        "today": today, "curve_step": CURVE_STEP_MIN,
        "stations": stations,
    }


# ---------- I/O ----------

async def _today(names: list[str], now_ms: int) -> tuple[dict, dict]:
    """Today's Deye totals + curve per station, cached for DAY_SECONDS."""
    from app.core import deye_api, energy_money as em
    from app.core.energy import local
    d = local(now_ms).date()
    d0, d1 = d.isoformat(), (d + timedelta(days=1)).isoformat()
    if _day["date"] == d0 and time.monotonic() - _day["at"] < DAY_SECONDS:
        return _day["recs"], _day["curves"]
    day_start = power._day_start_ms(now_ms)
    recs, curves = {}, {}
    for name in names:
        try:
            frames = await deye_api.frames(name, d0)
            rows = await deye_api.daily(name, d0, d1)
        except Exception as e:  # never log bodies or tokens
            logger.warning("power widget: deye day %s unavailable: %s", name, type(e).__name__)
            continue
        curves[name] = curve_points(frames, day_start)
        if rows:
            recs[name] = em.day_record(rows[0], em.zone_split(frames), final=False)
    _day.update(at=time.monotonic(), date=d0, recs=recs, curves=curves)
    return recs, curves


async def snapshot(now_ms: int | None = None) -> dict:
    """Cached snapshot for GET /widget/power."""
    from app import db as database
    from app.core import deye_api, energy
    if _snapshot["data"] is not None and time.monotonic() - _snapshot["at"] < SNAPSHOT_SECONDS:
        return _snapshot["data"]
    async with _get_lock():
        if _snapshot["data"] is not None and time.monotonic() - _snapshot["at"] < SNAPSHOT_SECONDS:
            return _snapshot["data"]
        now_ms = now_ms or int(datetime.now().timestamp() * 1000)
        async with database.session() as db:
            state = await power.load(db)
        live, recs, curves = {}, {}, {}
        if deye_api.enabled():
            live = await deye_api.live()
            try:
                await energy.with_temps(live)
            except Exception:
                pass
            names = sorted({st["name"].casefold() for st in state.get("stations", {}).values()}
                           & set(deye_api.station_names()))
            recs, curves = await _today(names, now_ms)
        data = build(state, now_ms, live, recs, curves)
        _snapshot.update(at=time.monotonic(), data=data)
        return data
