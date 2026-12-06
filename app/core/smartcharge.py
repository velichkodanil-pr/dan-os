"""Smart charging of Дом (R14). Inverter writes — policy inverter.control (L3)
under ONE standing approval: /smartcharge → preview → ✅.

Owner, 05.12.2026: «незнижувальний мінімум батареї — 60%; перші 30 хв — 2 кВт
на зарядку, наступні 30 хв — 4 кВт, потім — 6 кВт», and «графіки заряджень в
залежності від погоди».

1. Floor + weather-based night charge — the time-of-use table, six slots:
   07, 11, 15, 19, 21 (day: grid charge on, SOC = floor 60 %) and 23:00–07:00
   (night: grid charge on, SOC = tonight's target). The target is the share
   of the battery above the floor that tomorrow's day zone would use:
   day-zone consumption (last 7 days) minus tomorrow's sun (Open-Meteo ×
   the station's own kWh per kWh/m², else kWp × 0.75), rounded up to 5 %.
   In winter that is 100 %. Planned 30 min before the night zone (push;
   «/smartcharge skip» keeps tonight at the floor), written 10 min before,
   verified through the order status. Power / voltage / generation / sell
   of each slot are kept from the inverter's own table.
2. Soft start — the grid charge current (Deye GRID_CHARGE_AMPERE, amperes;
   kW are converted at the battery's measured voltage). Grid lost → the first
   step (2 kW), so the inverter comes back gently; grid back → 2 kW for 30
   min, 4 kW for 30 min, then 6 kW. A step up waits while any phase is under
   207 V. Writes only on a step change; a write that fails 3 times → loud push.

/smartcharge off writes back the inverter's original table and the steady
current. While a /precharge is running the table is left to it.
State: app_state["power_smartcharge"] (own row, row lock).
"""
import html
import json
import logging
import math
import secrets
import statistics
from datetime import datetime, timedelta

from sqlalchemy import select

from app.config import settings
from app.models import AppState

logger = logging.getLogger(__name__)

STATE_KEY = "power_smartcharge"
PENDING_TTL_MS = 15 * 60_000
MAX_TRIES = 3
DAY_SLOTS = ("07:00", "11:00", "15:00", "19:00", "21:00")
NIGHT_EFF = 0.9            # charge–discharge round trip, for the savings line
LV_DEFAULT_V = 51.2
_shape_logged = {"done": False}


# ---------- pure ----------

def parse_ramp(s: str | None = None) -> list[tuple[float, int | None]]:
    """«2:30,4:30,6» → [(2, 30), (4, 30), (6, None)] — the last step stays."""
    out: list[tuple[float, int | None]] = []
    for part in (s if s is not None else settings.smartcharge_ramp).split(","):
        part = part.strip()
        if not part:
            continue
        kw, _, mins = part.partition(":")
        out.append((float(kw), int(mins) if mins.strip() else None))
    if not out:
        return [(6.0, None)]
    out[-1] = (out[-1][0], None)
    return out


def step_after(ramp: list, minutes: float) -> int:
    """Which step applies `minutes` after the grid came back."""
    t = 0.0
    for i, (_, dur) in enumerate(ramp):
        if dur is None or minutes < t + dur:
            return i
        t += dur
    return len(ramp) - 1


def amps(kw: float, vbat: float | None) -> int:
    """kW of charge → Deye's grid-charge amperes at the battery voltage."""
    v = vbat if vbat and vbat > 20 else LV_DEFAULT_V
    return max(1, int(round(kw * 1000 / v)))


def volts_ok(gv: list[float] | None, minimum: float | None = None) -> bool:
    lo = settings.smartcharge_min_volt if minimum is None else minimum
    live = [v for v in (gv or []) if v and v > 50]       # 0 V = phase not reported
    return all(v >= lo for v in live)


def want_step(grid_on: bool, since_ms: int | None, now_ms: int, ramp: list,
              applied: int | None, ok_volts: bool) -> int:
    """The step the current should be at now."""
    if not grid_on:
        return 0
    if since_ms is None:
        return len(ramp) - 1
    step = step_after(ramp, (now_ms - since_ms) / 60_000)
    if applied is not None and step > applied and not ok_volts:
        return applied                      # hold: a phase is sagging
    return step


def night_target(cap_kwh: float, floor: int, day_cons_kwh: float | None,
                 sun_kwh: float | None) -> int:
    """SOC to charge to at night: enough above the floor to cover what the
    day zone would otherwise buy, never more than 100 %."""
    if not cap_kwh or day_cons_kwh is None:
        return 100
    deficit = max(0.0, day_cons_kwh - (sun_kwh or 0.0))
    extra = min(100 - floor, deficit / cap_kwh * 100)
    return int(min(100, max(floor, floor + math.ceil(extra / 5) * 5)))


def _hm(t) -> int:
    from app.core.precharge import _hm as parse
    m = parse(t)
    return 0 if m is None else m


def build_tou(base: list[dict], floor: int, target: int) -> list[dict]:
    """Six slots — day ones at the floor, the night one at `target`, grid
    charge on everywhere; the rest of each slot copied from the inverter's
    own table (the slot that covers that time)."""
    from app.core.precharge import fmt_time, time_style
    style = time_style(base)
    night = fmt_time(settings.power_night_from * 60, style)
    times = [fmt_time(_hm(t), style) for t in DAY_SLOTS] + [night]
    starts = sorted(base, key=lambda i: _hm(i["time"])) if base else []

    def covering(t: str) -> dict:
        m = _hm(t)
        cur = starts[-1] if starts else {}
        for it in starts:
            if _hm(it["time"]) <= m:
                cur = it
        return cur

    max_power = max([int(i.get("power") or 0) for i in base] + [0]) or 20000
    out = []
    for t in times:
        src = covering(t)
        item = {"time": t, "power": int(src.get("power") or max_power),
                "soc": target if t == night else floor, "enableGridCharge": True,
                "enableGeneration": bool(src.get("enableGeneration", True))}
        for k in ("voltage", "enableSell"):
            if k in src:
                item[k] = src[k]
        out.append(item)
    return out


def savings(cap_kwh: float, floor: int, target: int) -> tuple[float, float]:
    """(kWh shifted from the day zone to the night, UAH saved ≈)."""
    kwh = max(0, target - floor) / 100 * cap_kwh
    return kwh, kwh * (settings.power_tariff_uah - settings.power_tariff_night_uah / NIGHT_EFF)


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


async def save(db, sc: dict) -> None:
    row = await db.get(AppState, STATE_KEY) or AppState(key=STATE_KEY)
    row.value = json.dumps(sc, ensure_ascii=False)
    db.add(row)
    await db.commit()


# ---------- inputs ----------

def _local(ms: int) -> datetime:
    from app.core import energy
    return energy.local(ms)


async def _station_sn() -> str | None:
    from app.core import deye_api, energy
    st = settings.smartcharge_station.casefold()
    if energy.voltage_soc(st):
        return None                        # SOC from voltage: never controlled
    sns = (await deye_api.station_inverters()).get(st) or []
    return sns[0] if sns else None


def _grid(power_state: dict) -> tuple[bool, int | None]:
    st = settings.smartcharge_station.casefold()
    for s in power_state.get("stations", {}).values():
        if (s.get("name") or "").casefold() == st:
            return s.get("status") != "off", s.get("since_ms")
    return True, None


def day_consumption(power_state: dict, now_ms: int) -> float | None:
    """Average day-zone consumption of the last 7 finished days."""
    from app.core import energy_money as em
    today = _local(now_ms).date()
    vals = []
    for i in range(1, 8):
        r = em.get(power_state, (today - timedelta(days=i)).isoformat(),
                   settings.smartcharge_station.casefold())
        if r and r.get("final"):
            vals.append(r.get("load_day") if r.get("curve") else r.get("cons", 0) * 2 / 3)
    return statistics.mean(vals) if vals else None


async def sun_tomorrow(power_state: dict, now_ms: int) -> tuple[float | None, float | None]:
    """(kWh the panels should give tomorrow, kWh/m² of sun)."""
    from app.core import deye_api, energy
    st = settings.smartcharge_station.casefold()
    lv = (await deye_api.live()).get(st) if deye_api.enabled() else None
    if lv is None:
        return None, None
    day = (_local(now_ms).date() + timedelta(days=1)).isoformat()
    sun = await energy.sun_today(lv.lat, lv.lng, day)
    if sun is None:
        return None, None
    ratios = [r for _, r in power_state.get("pv_ratio", {}).get(st, [])]
    ratio = statistics.median(ratios) if len(ratios) >= 3 else (lv.capacity_kwp or 0) * 0.75
    return round(ratio * sun, 1), round(sun, 2)


# ---------- flows ----------

def _describe(floor: int, ramp: list) -> str:
    steps = " → ".join(f"{kw:g} кВт" + (f" ({m} хв)" if m else "") for kw, m in ramp)
    return (f"• <b>Мінімум {floor}%</b>: поки є мережа, батарея не розряджається нижче {floor}% "
            f"(розклад TOU: денні слоти 07–23 — SOC {floor}%, заряд від мережі увімкнено).\n"
            f"• <b>Нічний заряд за погодою</b>: о 22:30 рахую завтрашнє сонце й споживання, о 22:50 "
            f"ставлю нічному слоту 23–07 ціль від {floor}% до 100% (дешевий тариф).\n"
            f"• <b>Плавний старт</b>: зникла мережа → сила заряду {ramp[0][0]:g} кВт; повернулась → "
            f"{steps}. Наступна сходинка чекає, поки напруга на якійсь фазі нижче "
            f"{settings.smartcharge_min_volt:g} В.")


async def preview(db, now_ms: int) -> dict:
    """{'ok', 'text', 'token'?}. Reads the inverter's table; writes nothing."""
    from app.core import deye_api, precharge
    sc = await load(db)
    ramp, floor = parse_ramp(), settings.smartcharge_floor_soc
    if sc.get("enabled"):
        await db.commit()
        return {"ok": False, "text": status_text(sc, now_ms)}
    if not deye_api.enabled():
        await db.commit()
        return {"ok": False, "text": "Deye API не підключено (змінні DEYE_* у Railway)."}
    sn = await _station_sn()
    if not sn:
        await db.commit()
        return {"ok": False, "text": f"Не знайшов інвертор станції «{html.escape(settings.smartcharge_station)}» "
                                     "(або її заряд рахується з напруги — такою не керую)."}
    tou = await deye_api.tou_read(sn)
    if tou is None:
        await db.commit()
        return {"ok": False, "text": "Не вдалося прочитати розклад (TOU) з інвертора — спробуй пізніше."}
    if tou["action"].strip().casefold() in precharge._OFF_WORDS:
        await db.commit()
        return {"ok": False, "text": "Розклад TOU на інверторі вимкнений — без нього мінімум і нічний "
                                     "заряд не працюватимуть. Увімкни Time of Use у застосунку Deye "
                                     "і повтори /smartcharge."}
    base = precharge.normalize(tou["items"])
    if base is None:
        await db.commit()
        return {"ok": False, "text": "Розклад TOU має незнайомий формат — нічого не міняю."}
    warn = ""
    cfg = await deye_api.battery_config(sn)
    top = amps(ramp[-1][0], None)
    try:
        mx = int((cfg or {}).get("maxChargeCurrent") or 0)
    except (TypeError, ValueError):
        mx = 0
    if mx and top > mx:
        warn = (f"\n⚠️ {ramp[-1][0]:g} кВт ≈ {top} А, а максимальний струм заряду в інверторі — {mx} А: "
                "інвертор не дасть більше свого максимуму.")
    token = secrets.token_hex(4)
    sc["pending"] = {"token": token, "sn": sn, "base": base, "created": now_ms}
    await save(db, sc)
    rows = "\n".join(f"  {i['time']} — SOC {i.get('soc', '—')}%, від мережі "
                     f"{'так' if i.get('enableGridCharge') else 'ні'}" for i in base)
    text = (f"🔋 <b>Розумний заряд «{html.escape(settings.smartcharge_station.capitalize())}»</b>\n"
            f"{_describe(floor, ramp)}\n\n"
            f"Зараз у розкладі інвертора:\n<code>{html.escape(rows)}</code>\n"
            "Цей розклад запам'ятаю: /smartcharge off поверне його й силу заряду "
            f"{ramp[-1][0]:g} кВт. Кожну команду в інвертор пишу в журнал і перевіряю, що вона пройшла."
            + warn)
    return {"ok": True, "text": text, "token": token}


async def apply(db, token: str, now_ms: int) -> str:
    """The ✅ button: standing approval for the scheme above."""
    from app.core.audit import audit
    from app.core.policy import evaluate
    sc = await load(db)
    pend = sc.get("pending") or {}
    if pend.get("token") != token or now_ms - pend.get("created", 0) > PENDING_TTL_MS:
        await db.commit()
        return "⏱ Пропозиція застаріла — повтори /smartcharge."
    dec = evaluate("inverter.control")
    if not dec.allowed:
        await db.commit()
        return "Політика не дозволяє керувати інвертором."
    sc.pop("pending", None)
    sc.update(enabled=True, approved_ms=now_ms, sn=pend["sn"], base=pend["base"],
              step=None, amp_order=None, night={}, tou_order=None, tries={})
    await audit(db, actor="owner", action="inverter.smartcharge.enable", policy_level=dec.level,
                resource_type="inverter", resource_id=pend["sn"])
    await save(db, sc)
    return ("✅ Розумний заряд увімкнено. За кілька хвилин бот поставить силу заряду й мінімум "
            f"{settings.smartcharge_floor_soc}% та напише, коли інвертор підтвердить. Статус: /smartcharge")


async def disable(db, now_ms: int) -> str:
    from app.core import deye_api
    from app.core.audit import audit
    sc = await load(db)
    if not sc.get("enabled"):
        sc.pop("pending", None)
        await save(db, sc)
        return "Розумний заряд і так вимкнений."
    ramp = parse_ramp()
    o1 = await deye_api.tou_update(sc["sn"], sc["base"]) if sc.get("base") else None
    o2 = await deye_api.battery_param(sc["sn"], "GRID_CHARGE_AMPERE", amps(ramp[-1][0], None))
    sc.update(enabled=False)
    await audit(db, actor="owner", action="inverter.smartcharge.disable", policy_level="L3",
                resource_type="inverter", resource_id=sc["sn"], tou_order=o1, amp_order=o2)
    await save(db, sc)
    if o1 is None or o2 is None:
        return ("⚠️ Вимкнув, але Deye не прийняв повернення " + ("розкладу" if o1 is None else "сили заряду")
                + " — перевір у застосунку Deye.")
    return f"⏸ Розумний заряд вимкнено: розклад інвертора повернуто, сила заряду {ramp[-1][0]:g} кВт."


async def skip_tonight(db, now_ms: int) -> str:
    sc = await load(db)
    if not sc.get("enabled"):
        await db.commit()
        return "Розумний заряд вимкнений."
    today = _local(now_ms).date().isoformat()
    night = sc.setdefault("night", {})
    if night.get("date") != today:
        night.clear()
        night["date"] = today
    night["skip"] = True
    night["applied"] = False
    await save(db, sc)
    return f"⏭ Цієї ночі не заряджаю вище {settings.smartcharge_floor_soc}%."


def status_text(sc: dict, now_ms: int) -> str:
    ramp = parse_ramp()
    if not sc.get("enabled"):
        return "🔋 Розумний заряд вимкнений. Увімкнути: /smartcharge"
    st = sc.get("step")
    cur = f"{ramp[st][0]:g} кВт ({sc.get('amps')} А)" if st is not None else "ще не встановлено"
    n = sc.get("night") or {}
    night = ""
    if n.get("target") is not None:
        night = (f"\n🌙 Ніч {n.get('date')}: ціль {n['target']}%"
                 + (" — пропущено" if n.get("skip") else "")
                 + (" · записано ✅" if n.get("applied") else ""))
    return (f"🔋 <b>Розумний заряд увімкнено</b>\n{_describe(settings.smartcharge_floor_soc, ramp)}\n\n"
            f"⚡ Сила заряду зараз: {cur}{night}\n"
            "Пропустити ніч: /smartcharge skip · вимкнути: /smartcharge off")


# ---------- one pass from power.tick ----------

async def _order_done(sc: dict, key: str) -> str | None:
    """Check a pending order: 'ok' | 'failed' | None (still pending / none)."""
    from app.core import deye_api
    o = sc.get(key)
    if not o:
        return None
    raw = await deye_api.order_status(o["id"])
    if raw and not _shape_logged["done"]:
        _shape_logged["done"] = True
        body = raw.get("data") if isinstance(raw.get("data"), dict) else raw
        logger.info("smartcharge: order status shape %s status=%r", sorted(body)[:12],
                    body.get("status"))
    res = deye_api.order_state(raw)
    if res == "pending" and o.get("at", 0) and o.get("checks", 0) < 6:
        o["checks"] = o.get("checks", 0) + 1
        return None
    return "ok" if res == "ok" else "failed"


async def _audit(db, what: str, sn: str, **details) -> None:
    from app.core.audit import audit
    await audit(db, actor="dan-os", action=f"inverter.smartcharge.{what}", policy_level="L3",
                resource_type="inverter", resource_id=sn, **details)


async def _soft_start(db, sc: dict, power_state: dict, now_ms: int, send) -> None:
    from app.core import deye_api
    ramp = parse_ramp()
    res = await _order_done(sc, "amp_order")
    if res is not None:
        o = sc.pop("amp_order")
        if res == "ok":
            sc["step"], sc["amps"] = o["step"], o["amps"]
            sc.setdefault("tries", {}).pop("amps", None)
            logger.info("smartcharge: grid charge %s A (step %d) confirmed", o["amps"], o["step"])
        else:
            n = sc.setdefault("tries", {})["amps"] = sc.get("tries", {}).get("amps", 0) + 1
            logger.warning("smartcharge: grid charge order failed (%d)", n)
            if n == MAX_TRIES:
                await send("⚠️ <b>Інвертор не прийняв зміну сили заряду</b> 3 рази поспіль. "
                           "Перевір зв'язок інвертора; бот пробуватиме далі раз на годину.", False)
        return
    if sc.get("amp_order"):
        return
    by = await deye_api.station_inverters()
    readings = await deye_api.grid_presence(sorted({sn for v in by.values() for sn in v}))
    r = readings.get(sc["sn"]) or {}
    if r.get("state") == 3:
        return                                   # inverter offline — later
    grid_on, since = _grid(power_state)
    step = want_step(grid_on, since, now_ms, ramp, sc.get("step"), volts_ok(r.get("gv")))
    tries = sc.get("tries", {}).get("amps", 0)
    if step == sc.get("step"):
        return
    if tries >= MAX_TRIES and now_ms - sc.get("amp_last_ms", 0) < 3_600_000:
        return
    a = amps(ramp[step][0], r.get("vbat"))
    oid = await deye_api.battery_param(sc["sn"], "GRID_CHARGE_AMPERE", a)
    sc["amp_last_ms"] = now_ms
    if oid is None:
        sc.setdefault("tries", {})["amps"] = tries + 1
        return
    sc["amp_order"] = {"id": oid, "step": step, "amps": a, "at": now_ms}
    await _audit(db, "grid_charge_amps", sc["sn"], amps=a, step=step, order=oid,
                 grid="on" if grid_on else "off")
    logger.info("smartcharge: grid charge → %s A (step %d, grid %s) order %s",
                a, step, "on" if grid_on else "off", oid)


async def _night(db, sc: dict, power_state: dict, now_ms: int, send, precharge_busy: bool) -> None:
    from app.core import deye_api, energy
    floor = settings.smartcharge_floor_soc
    now = _local(now_ms)
    today = now.date().isoformat()
    night_min = settings.power_night_from * 60
    m = now.hour * 60 + now.minute
    n = sc.setdefault("night", {})
    res = await _order_done(sc, "tou_order")
    if res is not None:
        o = sc.pop("tou_order")
        if res == "ok":
            if o.get("date") == n.get("date"):
                n["applied"] = True
            sc.setdefault("tries", {}).pop("tou", None)
            logger.info("smartcharge: TOU confirmed (night target %s%%)", o.get("target"))
        else:
            k = sc.setdefault("tries", {})["tou"] = sc.get("tries", {}).get("tou", 0) + 1
            if k == MAX_TRIES:
                await send("⚠️ <b>Інвертор не прийняв розклад заряду</b> 3 рази. Мінімум і нічний "
                           "заряд можуть не діяти — перевір застосунок Deye.", False)
        return
    if sc.get("tou_order"):
        return
    # right after enabling: the floor + a night target computed now, so the
    # first night is covered even when enabled after 22:30
    if not sc.get("floor_set") and not precharge_busy:
        # 06.12.2026: Deye refused /order/sys/tou/update (code 2101015) during an
        # outage and this branch re-sent it on every tick (every 2 min). Same rule
        # as the grid-charge amps: after MAX_TRIES refusals — once an hour, one push.
        tries = sc.get("tries", {}).get("floor", 0)
        if tries >= MAX_TRIES and now_ms - sc.get("floor_last_ms", 0) < 3_600_000:
            return
        cap = energy.battery_kwh().get(settings.smartcharge_station.casefold(), 0.0)
        sun_kwh, _ = await sun_tomorrow(power_state, now_ms)
        first = night_target(cap, floor, day_consumption(power_state, now_ms), sun_kwh)
        oid = await deye_api.tou_update(sc["sn"], build_tou(sc.get("base") or [], floor, first))
        sc["floor_last_ms"] = now_ms
        if oid is not None:
            sc["floor_set"] = True
            sc.setdefault("tries", {}).pop("floor", None)
            sc["tou_order"] = {"id": oid, "date": None, "target": first, "at": now_ms}
            await _audit(db, "tou", sc["sn"], night_target=first, floor=floor, order=oid)
        else:
            k = sc.setdefault("tries", {})["floor"] = tries + 1
            logger.warning("smartcharge: TOU floor refused (%d)", k)
            if k == MAX_TRIES:
                await send("⚠️ <b>Інвертор не приймає розклад заряду</b> (мінімум) 3 рази поспіль. "
                           "Бот пробуватиме далі раз на годину — перевір застосунок Deye.", False)
        return
    # plan 30 min before the night zone
    if night_min - 30 <= m < night_min and n.get("date") != today:
        cap = energy.battery_kwh().get(settings.smartcharge_station.casefold(), 0.0)
        cons = day_consumption(power_state, now_ms)
        sun_kwh, sun_m2 = await sun_tomorrow(power_state, now_ms)
        target = night_target(cap, floor, cons, sun_kwh)
        n.clear()
        n.update(date=today, target=target, cons=cons, sun=sun_kwh, applied=False)
        kwh, uah = savings(cap, floor, target)
        await send(f"🌙 <b>Нічний заряд {html.escape(settings.smartcharge_station.capitalize())}</b>: завтра "
                   f"сонце ≈ {sun_kwh if sun_kwh is not None else '—'} кВт·год, денне споживання ≈ "
                   f"{f'{cons:.0f}' if cons is not None else '—'} кВт·год → о "
                   f"{settings.power_night_from:02d}:00 заряджу до <b>{target}%</b> (з {floor}%)"
                   + (f" — ≈{kwh:.1f} кВт·год по нічному тарифу, економія ≈ {uah:.0f} грн."
                      if kwh else ".")
                   + "\nПропустити цю ніч: /smartcharge skip", True)
        return
    # write 10 min before the night zone (or as soon as a pre-charge is over)
    if (n.get("date") == today and not n.get("applied") and night_min - 10 <= m < night_min + 60
            and not precharge_busy):
        target = floor if n.get("skip") else int(n.get("target") or 100)
        oid = await deye_api.tou_update(sc["sn"], build_tou(sc.get("base") or [], floor, target))
        if oid is None:
            sc.setdefault("tries", {})["tou"] = sc.get("tries", {}).get("tou", 0) + 1
            return
        sc["tou_order"] = {"id": oid, "date": today, "target": target, "at": now_ms}
        await _audit(db, "tou", sc["sn"], night_target=target, floor=floor, order=oid)
        logger.info("smartcharge: night target %s%% written (order %s)", target, oid)


async def tick(db, power_state: dict, now_ms: int, send) -> None:
    """From power.tick after the power state is saved. Never raises."""
    from app.core.policy import evaluate
    try:
        sc = await load(db)
        if not sc.get("enabled") or not sc.get("sn") or not evaluate("inverter.control").allowed:
            await db.commit()
            return
        pc = await db.get(AppState, "power_precharge")
        busy = bool(pc and pc.value and json.loads(pc.value).get("precharge"))
        try:
            await _soft_start(db, sc, power_state, now_ms, send)
        except Exception:
            logger.exception("smartcharge: soft start failed")
        try:
            await _night(db, sc, power_state, now_ms, send, busy)
        except Exception:
            logger.exception("smartcharge: night plan failed")
        await save(db, sc)
    except Exception:
        logger.exception("smartcharge: tick failed")
