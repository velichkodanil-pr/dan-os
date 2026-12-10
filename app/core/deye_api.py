"""Deye Cloud OpenAPI — read-only live numbers for the power card (R8 stage 2).

Optional: active only when DEYE_APP_ID / DEYE_APP_SECRET / DEYE_EMAIL /
DEYE_PASSWORD_SHA256 are all set (Railway variables). The access token is held
in process memory only — never written to the database, logs or audit.

Grid presence still comes from Deye's own mails (power.py); this module adds
battery SOC, PV, load and «the inverter stopped reporting» (lastUpdateTime).
"""
import logging
import time
from dataclasses import dataclass

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

_token: str = ""
_token_exp: float = 0.0
_stations: dict[str, str] = {}      # station name (casefold) -> station id
_listing: dict[str, dict] = {}      # station name (casefold) -> station/list row
_cache: dict[str, "StationLive"] = {}
_cache_at: float = 0.0
CACHE_SECONDS = 240
_shapes_logged: set[str] = set()


def _log_shape(path: str, data: dict) -> None:
    """Once per process: which fields Deye actually returned (names only, no
    values) — lets a deploy be checked against the swagger from the logs."""
    if path in _shapes_logged or not isinstance(data, dict):
        return
    _shapes_logged.add(path)
    body = data.get("data") if isinstance(data.get("data"), dict) else data
    keys = sorted(k for k in body.keys() if k not in ("requestId",))
    for list_key in ("stationDataItems", "stationAlertItems", "alertList",
                     "timeUseSettingItems", "stationList", "dataList"):
        rows = body.get(list_key)
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            keys.append(f"{list_key}[0]:" + ",".join(sorted(rows[0].keys())))
    logger.info("deye shape %s: %s", path, "; ".join(keys)[:900])


@dataclass
class StationLive:
    name: str
    soc: float | None = None          # battery %
    pv_w: float | None = None         # generation
    load_w: float | None = None       # consumption
    grid_w: float | None = None       # wire power
    battery_w: float | None = None    # + charge / - discharge (sign as Deye gives)
    updated_ts: float | None = None   # epoch seconds of the inverter's last data
    online: bool | None = None        # station/list connectionStatus (NORMAL)
    charge_w: float | None = None
    discharge_w: float | None = None
    station_id: str = ""
    capacity_kwp: float | None = None  # installed PV, station/list
    lat: float | None = None
    lng: float | None = None
    bat_temp: float | None = None     # °C from the inverter's battery sensor (R14.4)


def enabled() -> bool:
    return all([settings.deye_app_id, settings.deye_app_secret,
                settings.deye_email, settings.deye_password_sha256])


def _num(d: dict, *keys) -> float | None:
    for k in keys:
        v = d.get(k)
        if v is None or v == "":
            continue
        try:
            return float(v)
        except (TypeError, ValueError):
            continue
    return None


def _epoch(v) -> float | None:
    """Deye returns epoch seconds, milliseconds or an ISO date-time (the spec
    says date-time, the examples show epoch seconds); normalise to seconds."""
    if v is None or v == "":
        return None
    try:
        f = float(v)
        return f / 1000 if f > 1e11 else f
    except (TypeError, ValueError):
        pass
    from datetime import datetime, timezone
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def parse_latest(name: str, data: dict) -> StationLive:
    """Tolerant mapping of /station/latest. Pure — covered by tests."""
    body = data.get("data") if isinstance(data.get("data"), dict) else data
    return StationLive(
        name=name,
        soc=_num(body, "batterySOC", "batterySoc", "soc"),
        pv_w=_num(body, "generationPower", "pvPower"),
        load_w=_num(body, "consumptionPower", "loadPower"),
        grid_w=_num(body, "wirePower", "gridPower"),
        battery_w=_num(body, "batteryPower"),
        updated_ts=_epoch(body.get("lastUpdateTime") or body.get("updateTime")),
        charge_w=_num(body, "chargePower"),
        discharge_w=_num(body, "dischargePower"),
    )


def merge_listing(lv: StationLive, row: dict) -> StationLive:
    """Fill gaps from the station/list row and take its connection status."""
    status = str(row.get("connectionStatus") or "").upper()
    if status:
        # PARTIAL_OFFLINE = one device of the station (e.g. a spare logger or
        # a second inverter) is offline while the station still reports —
        # the station is alive (23.11: Дом showed «не на зв'язку» wrongly).
        lv.online = status not in ("ALL_OFFLINE", "NO_DEVICE")
    if lv.soc is None:
        lv.soc = _num(row, "batterySOC")
    if lv.pv_w is None:
        lv.pv_w = _num(row, "generationPower")
    if lv.updated_ts is None:
        lv.updated_ts = _epoch(row.get("lastUpdateTime"))
    if row.get("id") is not None:
        lv.station_id = str(row["id"])
    lv.capacity_kwp = _num(row, "installedCapacity")
    lv.lat = _num(row, "locationLat")
    lv.lng = _num(row, "locationLng")
    return lv


def _ok(data: dict) -> bool:
    return bool(data.get("success", True)) and str(data.get("code", "1000000")) in (
        "1000000", "0", "200")


# Control orders (/order/...) answer 1106000 «order sent successfully» with an
# orderId: the command went to the inverter and its result comes from
# GET /order/{id}. Not a refusal — read as one from 05.12 to 10.12.2026 (R14.8).
ORDER_SENT = "1106000"


def _order_sent(data: dict) -> bool:
    return str(data.get("code")) == ORDER_SENT and data.get("orderId") is not None


async def _post(client: httpx.AsyncClient, path: str, payload: dict,
                params: dict | None = None, auth: bool = True) -> dict:
    headers = {"Content-Type": "application/json"}
    if auth:
        headers["Authorization"] = f"Bearer {_token}"
    resp = await client.post(settings.deye_base_url.rstrip("/") + path,
                             json=payload, params=params, headers=headers)
    if resp.status_code != 200:
        # status (+ Deye's own code/msg on authenticated calls) — never the
        # body itself, which may echo request fields
        extra = ""
        if auth:
            try:
                j = resp.json()
                extra = f" code {j.get('code')} msg {str(j.get('msg') or j.get('message') or '')[:120]}"
            except Exception:
                pass
        raise RuntimeError(f"deye {path} http {resp.status_code}{extra}")
    return resp.json()


async def _ensure_token(client: httpx.AsyncClient) -> None:
    global _token, _token_exp
    if _token and time.time() < _token_exp:
        return
    data = await _post(client, "/account/token",
                       {"appSecret": settings.deye_app_secret,
                        "email": settings.deye_email,
                        "password": settings.deye_password_sha256.lower()},
                       params={"appId": settings.deye_app_id}, auth=False)
    tok = data.get("accessToken") or (data.get("data") or {}).get("accessToken")
    if not tok:
        raise RuntimeError(f"deye token refused (code {data.get('code')})")
    _token = tok
    ttl = _num(data, "expiresIn") or 5 * 86400
    _token_exp = time.time() + min(ttl, 30 * 86400) - 3600


async def _list_stations(client: httpx.AsyncClient) -> None:
    """station/list each refresh: it carries connectionStatus (NORMAL /
    ALL_OFFLINE / PARTIAL_OFFLINE / NO_DEVICE) and lastUpdateTime."""
    data = await _post(client, "/station/list", {"page": 1, "size": 50})
    if not _ok(data):
        raise RuntimeError(f"deye station/list code {data.get('code')}"
                           + (" token" if str(data.get("code")) != "1000000" else ""))
    rows = data.get("stationList") or (data.get("data") or {}).get("stationList") or []
    _listing.clear()
    for row in rows:
        if row.get("id") is not None and row.get("name"):
            key = str(row["name"]).strip().casefold()
            _stations[key] = str(row["id"])
            _listing[key] = row


async def live() -> dict[str, StationLive]:
    """{station name casefold: StationLive}; {} when disabled or on any error.
    Cached for a few minutes — Deye itself refreshes every 3–5 min."""
    global _cache_at, _token
    if not enabled():
        return {}
    if _cache and time.monotonic() - _cache_at < CACHE_SECONDS:
        return _cache
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            await _ensure_token(client)
            await _list_stations(client)
            fresh: dict[str, StationLive] = {}
            for key, sid in _stations.items():
                data = await _post(client, "/station/latest", {"stationId": int(sid)
                                                               if sid.isdigit() else sid})
                _log_shape("/station/latest", data)
                live_row = parse_latest(key, data) if _ok(data) else StationLive(name=key)
                fresh[key] = merge_listing(live_row, _listing.get(key, {}))
        _cache.clear()
        _cache.update(fresh)
        _cache_at = time.monotonic()
    except Exception as e:  # never log tokens/bodies
        logger.warning("deye api unavailable: %s", type(e).__name__)
        _token = "" if "token" in str(e) else _token
    return _cache


# ---------- R8.2: history, alerts, time-of-use ----------

async def call(path: str, payload: dict) -> dict | None:
    """One authenticated POST; None when disabled or on any failure (logged
    by type only). A refused token is dropped so the next call re-logs in."""
    global _token
    if not enabled():
        return None
    try:
        async with httpx.AsyncClient(timeout=25) as client:
            await _ensure_token(client)
            if not _stations:
                await _list_stations(client)
            data = await _post(client, path, payload)
    except Exception as e:
        logger.warning("deye %s unavailable: %s", path,
                       str(e)[:200] if isinstance(e, RuntimeError) and "token" not in str(e)
                       else type(e).__name__)
        _token = "" if "token" in str(e) else _token
        return None
    _log_shape(path, data)
    conn = data.get("connectionStatus")
    if _order_sent(data):
        logger.info("deye %s order %s sent (connectionStatus %s)", path,
                    data.get("orderId"), conn)
        return data
    if not _ok(data):
        # Deye's own reason (short error text, no request fields) — the bare code
        # hid «time format error» behind 2101015 for five days (R14.7)
        msg = " ".join(str(data.get("msg") or data.get("message") or "").split())[:160]
        logger.warning("deye %s refused: code %s msg %r%s", path, data.get("code"), msg,
                       f" connectionStatus {conn}" if conn is not None else "")
        if str(data.get("code")) not in ("1000000",):
            _token = ""
        return None
    return data


def station_id(name: str) -> int | None:
    sid = _stations.get(name.casefold())
    return int(sid) if sid and sid.isdigit() else None


def station_names() -> list[str]:
    return list(_stations.keys())


def _items(data: dict | None, key: str) -> list[dict]:
    if not data:
        return []
    rows = data.get(key)
    if rows is None and isinstance(data.get("data"), dict):
        rows = data["data"].get(key)
    return [r for r in (rows or []) if isinstance(r, dict)]


def parse_daily(row: dict) -> dict:
    """One StationDataItem at day granularity -> kWh figures."""
    return {"day": row.get("day"), "month": row.get("month"), "year": row.get("year"),
            "generation": _num(row, "generationValue") or 0.0,
            "consumption": _num(row, "consumptionValue") or 0.0,
            "purchase": _num(row, "purchaseValue") or 0.0,
            "grid": _num(row, "gridValue") or 0.0,
            "charge": _num(row, "chargeValue") or 0.0,
            "discharge": _num(row, "dischargeValue") or 0.0}


async def daily(name: str, start: str, end: str) -> list[dict]:
    """Daily energy (kWh) for [start, end) — dates yyyy-MM-dd, max 31 days."""
    sid = station_id(name)
    if sid is None:
        return []
    data = await call("/station/history", {"stationId": sid, "granularity": 2,
                                           "startAt": start, "endAt": end})
    return [parse_daily(r) for r in _items(data, "stationDataItems")]


async def frames(name: str, day: str) -> list[dict]:
    """Intra-day power curve (granularity 1) for one date yyyy-MM-dd."""
    sid = station_id(name)
    if sid is None:
        return []
    data = await call("/station/history", {"stationId": sid, "granularity": 1,
                                           "startAt": day, "endAt": day})
    out = []
    for r in _items(data, "stationDataItems"):
        ts = _epoch(r.get("timeStamp"))
        if ts is None:
            continue
        out.append({"ts": ts, "pv": _num(r, "generationPower"),
                    "load": _num(r, "consumptionPower"),
                    "soc": _num(r, "batterySOC"), "grid": _num(r, "wirePower"),
                    "buy": _num(r, "purchasePower")})
    return out


PHASE_POINTS = {"L1": "LoadPowerL1", "L2": "LoadPowerL2", "L3": "LoadPowerL3"}


def _val(values: dict[str, tuple], key: str) -> float | None:
    try:
        return float(values[key][0]) if key in values else None
    except (TypeError, ValueError):
        return None


async def battery_param(sn: str, kind: str, value: int) -> int | None:
    """/order/battery/parameter/update — kind: GRID_CHARGE_AMPERE,
    MAX_CHARGE_CURRENT, … Returns the async order id. Callers MUST hold the
    owner's approval (policy inverter.control, L3)."""
    data = await call("/order/battery/parameter/update",
                      {"deviceSn": sn, "paramterType": kind, "value": int(value)})
    if data is None:
        return None
    oid = data.get("orderId") or (data.get("data") or {}).get("orderId")
    return int(oid) if oid is not None else None


async def battery_config(sn: str) -> dict | None:
    """/config/battery — maxChargeCurrent, maxDischargeCurrent, … (read)."""
    data = await call("/config/battery", {"deviceSn": sn})
    if data is None:
        return None
    return data.get("data") if isinstance(data.get("data"), dict) else data


def order_state(resp: dict | None) -> str:
    """'ok' | 'failed' | 'pending' from GET /order/{id}."""
    if not resp:
        return "pending"
    st = resp.get("status")
    if st is None and isinstance(resp.get("data"), dict):
        st = resp["data"].get("status")
    try:
        st = int(st)
    except (TypeError, ValueError):
        return "pending"
    return "ok" if st == 666 else "failed" if st in (400, 500) else "pending"


def phase_watts(values: dict[str, tuple]) -> dict[str, float] | None:
    """Per-phase load (W) of a three-phase inverter from /device/latest
    fields; None for single-phase models (no LoadPowerL1..3)."""
    out = {}
    for ph, key in PHASE_POINTS.items():
        if key in values:
            try:
                out[ph] = float(values[key][0])
            except (TypeError, ValueError):
                continue
    return out or None


def _when(v) -> float | None:
    """Device-history frame time: epoch (s / ms) or a station-local
    «yyyy-MM-dd HH:mm[:ss]» (no zone given → Europe/Kyiv, the station's own)."""
    if v is None or v == "":
        return None
    try:
        f = float(v)
        return f / 1000 if f > 1e11 else f
    except (TypeError, ValueError):
        pass
    from datetime import datetime
    from zoneinfo import ZoneInfo
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(settings.tz_name))
    return dt.timestamp()


def parse_device_history(data: dict | None, points: list[str]) -> list[dict]:
    """/device/history (granularity 1) → [{"ts": s, point: value}], sorted.
    Tolerant: the spec says dataList[].time + itemList of maps, the example
    shows collectionTime + itemList of {key, value, unit}. Pure — tested."""
    out = []
    for r in _items(data, "dataList"):
        ts = _when(r.get("time") or r.get("collectionTime") or r.get("timeStamp"))
        if ts is None:
            continue
        f: dict = {"ts": ts}
        items = r.get("itemList") or []
        if isinstance(items, dict):
            items = [items]
        for it in items:
            if not isinstance(it, dict):
                continue
            pairs = [(it.get("key"), it.get("value"))] if "key" in it else list(it.items())
            for k, v in pairs:
                if k in points:
                    try:
                        f[k] = float(v)
                    except (TypeError, ValueError):
                        pass
        if len(f) > 1:
            out.append(f)
    return sorted(out, key=lambda f: f["ts"])


_dev_hist_logged = {"done": False}


_points_logged = {"done": False}


async def device_frames(sn: str, day: str, points: list[str]) -> list[dict] | None:
    """Deye's own per-device curve for one date (yyyy-MM-dd); None when the
    API did not answer (an empty list = answered, nothing that day)."""
    data = await call("/device/history", {"deviceSn": sn, "deviceType": "INVERTER",
                                          "granularity": 1, "startAt": day, "endAt": day,
                                          "measurePoints": list(points)})
    if data is None:   # same curve by timestamps (≤ 5 days per request)
        from datetime import date as _date, datetime, timedelta
        from zoneinfo import ZoneInfo
        d = _date.fromisoformat(day)
        start = datetime(d.year, d.month, d.day, tzinfo=ZoneInfo(settings.tz_name))
        data = await call("/device/historyRaw", {
            "deviceSn": sn, "deviceType": "INVERTER", "measurePoints": list(points),
            "startTimestamp": int(start.timestamp()),
            "endTimestamp": int((start + timedelta(days=1)).timestamp()) - 1})
    if data is None:
        if not _points_logged["done"]:
            _points_logged["done"] = True
            mp = await call("/device/measurePoints", {"deviceSn": sn, "deviceType": "INVERTER"})
            body = (mp or {}).get("data") if isinstance((mp or {}).get("data"), (dict, list)) else mp
            names = body.get("measurePoints") if isinstance(body, dict) else body
            logger.info("deye measurePoints %s: %s", sn,
                        str([n for n in (names or []) if "load" in str(n).lower()]
                            or list((mp or {}).keys()))[:700])
        return None
    rows = _items(data, "dataList")
    if rows and not _dev_hist_logged["done"]:
        _dev_hist_logged["done"] = True
        first, last = rows[0], rows[-1]
        logger.info("deye device/history %s %s: %d rows, first time=%r last time=%r item0=%r",
                    sn, day, len(rows), first.get("time") or first.get("collectionTime"),
                    last.get("time") or last.get("collectionTime"),
                    (first.get("itemList") or [None])[0])
    frames = parse_device_history(data, points)
    if data is not None and not frames:
        logger.info("deye device/history %s %s: no usable frames", sn, day)
    return frames


async def station_alerts(name: str, start_s: int, end_s: int) -> list[dict]:
    sid = station_id(name)
    if sid is None:
        return []
    data = await call("/station/alertList", {"stationId": sid, "startTimestamp": start_s,
                                             "endTimestamp": end_s, "page": 1, "size": 50})
    return _items(data, "stationAlertItems")


async def device_alerts(sn: str, start_s: int, end_s: int) -> list[dict]:
    data = await call("/device/alertList", {"deviceSn": sn, "deviceType": "INVERTER",
                                            "startTimestamp": start_s,
                                            "endTimestamp": end_s, "page": 1, "size": 50})
    return _items(data, "alertList")


async def tou_read(sn: str) -> dict | None:
    """{'action': str, 'items': [...]} or None."""
    data = await call("/config/tou", {"deviceSn": sn})
    if data is None:
        return None
    return {"action": str(data.get("touAction") or ""),
            "items": _items(data, "timeUseSettingItems")}


async def tou_update(sn: str, items: list[dict]) -> int | None:
    """Writes the inverter's time-of-use table. Returns the async order id.
    Callers MUST have the owner's explicit confirmation (policy L3).
    Slot times always go out as «HH:MM» — the only format Deye accepts here
    (2101015 «time format error» otherwise); tables saved before R14.7 hold
    «0700»."""
    from app.core.precharge import _hm, fmt_time
    out = []
    for it in items:
        m = _hm(it.get("time"))
        if m is None:
            logger.warning("deye tou/update not sent: slot time %r not understood",
                           str(it.get("time"))[:12])
            return None
        out.append({**it, "time": fmt_time(m)})
    data = await call("/order/sys/tou/update", {"deviceSn": sn,
                                               "timeUseSettingItems": out})
    if data is None:
        return None
    oid = data.get("orderId")
    return int(oid) if oid is not None else None


async def order_status(order_id: int) -> dict | None:
    """GET /order/{id} — status of an async control order."""
    global _token
    if not enabled():
        return None
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            await _ensure_token(client)
            resp = await client.get(
                settings.deye_base_url.rstrip("/") + f"/order/{int(order_id)}",
                headers={"Authorization": f"Bearer {_token}"})
        if resp.status_code != 200:
            return None
        return resp.json()
    except Exception as e:
        logger.warning("deye order status unavailable: %s", type(e).__name__)
        return None


# ---------- grid presence from the inverter itself (R8.2.1) ----------

_grid_cache: dict = {"at": 0.0, "data": {}}
_grid_keys_logged = {"done": False}


def grid_from_values(values: dict[str, tuple[str, str]]) -> bool | None:
    """Grid voltage measure points → True (grid present) / False (absent) /
    None (no grid voltage reported). Keys differ by model («Grid Voltage L1»,
    «Grid Voltage L1-L2», …), so match on the words, not the exact key."""
    volts = []
    for key, (val, unit) in values.items():
        k = key.casefold()
        if "grid" in k and "volt" in k and "load" not in k and "gen" not in k:
            try:
                volts.append(abs(float(val)))
            except (TypeError, ValueError):
                continue
    if not volts:
        return None
    if max(volts) >= 150:
        return True
    if max(volts) <= 30:
        return False
    return None


_devices: dict = {"at": 0.0, "by_station": {}}


async def station_inverters() -> dict[str, list[str]]:
    """{station name casefold: [inverter SN, …]} from /station/device,
    refreshed hourly. A station can have several inverters / loggers."""
    if _devices["by_station"] and time.monotonic() - _devices["at"] < 3600:
        return _devices["by_station"]
    if not _stations:
        await call("/station/list", {"page": 1, "size": 50})
    ids = {int(sid): name for name, sid in _stations.items() if sid.isdigit()}
    if not ids:
        return {}
    data = await call("/station/device", {"stationIds": list(ids), "page": 1, "size": 100})
    out: dict[str, list[str]] = {}
    for row in _items(data, "deviceListItems"):
        if str(row.get("deviceType") or "").upper() != "INVERTER":
            continue
        name = ids.get(int(row.get("stationId") or 0))
        if name and row.get("deviceSn"):
            out.setdefault(name, []).append(str(row["deviceSn"]))
    if out:
        _devices.update(at=time.monotonic(), by_station=out)
        logger.info("deye inverters per station: %s",
                    "; ".join(f"{k}={','.join(v)}" for k, v in sorted(out.items())))
    return out


def station_grid(sns: list[str], readings: dict[str, dict]) -> bool | None:
    """One station's grid from its inverters: offline ones are no news; any
    online inverter seeing grid → True; all online ones without it → False."""
    seen = [readings[sn]["grid"] for sn in sns
            if sn in readings and readings[sn].get("state") != 3
            and readings[sn].get("grid") is not None]
    if not seen:
        return None
    return any(seen)


async def grid_presence(sns: list[str]) -> dict[str, dict]:
    """{sn: {"grid": bool|None, "state": 1 online|2 alert|3 offline,
    "ts": collection time s}} from /device/latest; cached like live()."""
    if not sns or not enabled():
        return {}
    if _grid_cache["data"] and time.monotonic() - _grid_cache["at"] < CACHE_SECONDS:
        return _grid_cache["data"]
    data = await call("/device/latest", {"deviceList": list(sns), "deviceType": "INVERTER"})
    out: dict[str, dict] = {}
    for row in _items(data, "deviceDataList"):
        sn = str(row.get("deviceSn") or "")
        values = {}
        for d in row.get("dataList") or []:
            if isinstance(d, dict) and d.get("key"):
                values[str(d["key"])] = (d.get("value"), d.get("unit"))
        if sn and sn not in _grid_keys_logged.setdefault("sns", set()):
            # Once per inverter per process: every field this model reports
            # (key=value unit) — tells single- from three-phase models and
            # which per-phase load keys exist. Telemetry only, no secrets.
            _grid_keys_logged["sns"].add(sn)
            full = ", ".join(f"{k}={v}{u or ''}" for k, (v, u) in sorted(values.items()))
            for i in range(0, len(full), 900):
                logger.info("deye fields %s [%d]: %s", sn, i // 900, full[i:i + 900])
        out[sn] = {"grid": grid_from_values(values),
                   "phases": phase_watts(values),
                   "vbat": _val(values, "BatteryVoltage"),
                   "tbat": _val(values, "Temperature- Battery"),
                   "gv": [v for v in (_val(values, k) for k in
                                      ("GridVoltageL1", "GridVoltageL2", "GridVoltageL3",
                                       "GridVoltageL1L2")) if v is not None],
                   "state": row.get("deviceState"),
                   "ts": _epoch(row.get("collectionTime")),
                   "diag": {k: values[k][0] for k in ("GridVoltageL1L2", "GridRelayStatus",
                                                      "GridFrequency", "TotalGridPower")
                            if k in values}}
    if out:
        _grid_cache.update(at=time.monotonic(), data=out)
        sig = "; ".join(f"{sn} grid={r['grid']} state={r['state']} {r['diag']}"
                        for sn, r in sorted(out.items()))
        if sig != _grid_keys_logged.get("last"):
            _grid_keys_logged["last"] = sig
            logger.info("deye grid readings: %s", sig[:700])
    return out


def reset() -> None:
    """Tests only."""
    global _token, _token_exp, _cache_at
    _token, _token_exp, _cache_at = "", 0.0, 0.0
    _stations.clear()
    _listing.clear()
    _cache.clear()
    _grid_cache.update(at=0.0, data={})
    _devices.update(at=0.0, by_station={})
