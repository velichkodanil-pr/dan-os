"""R14 — smart charging of Дом.

Pins: owner's ramp «2:30,4:30,6» (kW for 30 min, 30 min, then steady), kW →
amperes at the battery voltage, a step up waits while a phase sags under
207 V, grid lost → the first step; floor 60 % in every day slot, the night
slot at a target from tomorrow's sun and the day-zone consumption; the
inverter's own slot settings kept; nothing is written before the owner's ✅;
every write goes through an order that must report success.
"""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app.core import deye_api, energy, precharge, smartcharge as sc

KYIV = ZoneInfo("Europe/Kyiv")
MIN = 60_000


def ms(y, m, d, h, mi=0):
    return int(datetime(y, m, d, h, mi, tzinfo=KYIV).timestamp() * 1000)


BASE = [{"time": "00:00", "power": 9000, "soc": 30, "enableGridCharge": False,
         "enableGeneration": True, "voltage": 49},
        {"time": "06:00", "power": 8000, "soc": 30, "enableGridCharge": False,
         "enableGeneration": False},
        {"time": "18:00", "power": 7000, "soc": 50, "enableGridCharge": True,
         "enableGeneration": True}]


def test_ramp_amps_and_steps():
    ramp = sc.parse_ramp("2:30,4:30,6")
    assert ramp == [(2.0, 30), (4.0, 30), (6.0, None)]
    assert [sc.step_after(ramp, m) for m in (0, 29.9, 30, 59, 60, 600)] == [0, 0, 1, 1, 2, 2]
    assert sc.amps(2, 52.0) == 38 and sc.amps(6, 52.0) == 115
    assert sc.amps(4, None) == round(4000 / 51.2)                 # no reading → 51.2 V
    assert sc.volts_ok([229.6, 218.9, 218.4]) and not sc.volts_ok([229.6, 205.0, 0.0])


def test_want_step_grid_and_voltage_hold():
    ramp = sc.parse_ramp("2:30,4:30,6")
    t0 = ms(2026, 12, 5, 20)
    assert sc.want_step(False, t0, t0 + 90 * MIN, ramp, 2, True) == 0     # outage → 2 kW
    assert sc.want_step(True, t0, t0 + 10 * MIN, ramp, 0, True) == 0
    assert sc.want_step(True, t0, t0 + 35 * MIN, ramp, 0, True) == 1
    assert sc.want_step(True, t0, t0 + 35 * MIN, ramp, 0, False) == 0     # sag → hold
    assert sc.want_step(True, t0, t0 + 65 * MIN, ramp, 1, True) == 2
    assert sc.want_step(True, None, t0, ramp, None, True) == 2            # no outage known


def test_night_target_by_weather():
    # 32 kWh battery, floor 60 → at most 12.8 kWh above it
    assert sc.night_target(32, 60, 45.0, 2.0) == 100            # winter: always full
    assert sc.night_target(32, 60, 20.0, 18.0) == 70            # 2 kWh deficit → 6.25 % → 70
    assert sc.night_target(32, 60, 20.0, 30.0) == 60            # sunny: stay at the floor
    assert sc.night_target(32, 60, None, None) == 100           # no history → full
    kwh, uah = sc.savings(32, 60, 100)
    assert kwh == pytest.approx(12.8) and uah == pytest.approx(12.8 * (4.32 - 2.16 / 0.9))


def test_build_tou_floor_night_and_kept_fields():
    items = sc.build_tou(BASE, 60, 90)
    assert [i["time"] for i in items] == ["07:00", "11:00", "15:00", "19:00", "21:00", "23:00"]
    assert [i["soc"] for i in items] == [60, 60, 60, 60, 60, 90]
    assert all(i["enableGridCharge"] for i in items)
    assert items[0]["power"] == 8000 and items[0]["enableGeneration"] is False   # from 06:00
    assert items[3]["power"] == 7000                                             # from 18:00
    assert items[5]["power"] == 7000 and "voltage" not in items[5]


class FakeDeye:
    def __init__(self):
        self.amps, self.tous, self.orders = [], [], {}
        self.vbat, self.gv, self.state = 52.0, [229.0, 220.0, 218.0], 1

    async def station_inverters(self):
        return {"дом": ["SN3"], "баня": ["SN1"]}

    async def grid_presence(self, sns):
        return {"SN3": {"state": self.state, "vbat": self.vbat, "gv": self.gv}}

    async def battery_param(self, sn, kind, value):
        assert kind == "GRID_CHARGE_AMPERE"
        self.amps.append(value)
        oid = 100 + len(self.amps) + len(self.tous)
        self.orders[oid] = 666
        return oid

    async def tou_update(self, sn, items):
        self.tous.append(items)
        oid = 200 + len(self.amps) + len(self.tous)
        self.orders[oid] = 666
        return oid

    async def order_status(self, oid):
        return {"status": self.orders.get(oid, 0)}

    async def tou_read(self, sn):
        return {"action": "on", "items": BASE}

    async def battery_config(self, sn):
        return {"maxChargeCurrent": 200}


@pytest.fixture
def deye(monkeypatch):
    f = FakeDeye()

    async def no_sun(power_state, now_ms):
        return None, None
    monkeypatch.setattr(sc, "sun_tomorrow", no_sun)
    for name in ("station_inverters", "grid_presence", "battery_param", "tou_update",
                 "order_status", "tou_read", "battery_config"):
        monkeypatch.setattr(deye_api, name, getattr(f, name))
    monkeypatch.setattr(deye_api, "enabled", lambda: True)
    return f


async def test_nothing_written_before_approval_then_soft_start(db, deye, monkeypatch):
    sent = []

    async def send(text, silent=True):
        sent.append(text)
    t0 = ms(2026, 12, 5, 12)
    power = {"stations": {"2602222277": {"name": "Дом", "status": "on", "since_ms": None}}}
    await sc.tick(db, power, t0, send)
    assert deye.amps == [] and deye.tous == []                    # not enabled
    res = await sc.preview(db, t0)
    assert res["ok"] and "Мінімум 60%" in res["text"] and deye.amps == []
    assert "⏱" in await sc.apply(db, "wrong", t0)
    assert "✅" in await sc.apply(db, res["token"], t0 + MIN)
    # first ticks: steady 6 kW (no outage known) + the floor table
    await sc.tick(db, power, t0 + 2 * MIN, send)
    assert deye.amps == [115] and len(deye.tous) == 1
    assert [i["soc"] for i in deye.tous[0]][:5] == [60] * 5      # floor in the day slots
    await sc.tick(db, power, t0 + 4 * MIN, send)                  # orders confirmed
    state = await sc.load(db)
    await db.commit()
    assert state["step"] == 2 and state["amps"] == 115
    # outage → 2 kW; grid back → 2 kW 30 min, 4 kW, 6 kW
    power["stations"]["2602222277"].update(status="off", since_ms=t0 + 10 * MIN)
    await sc.tick(db, power, t0 + 11 * MIN, send)
    assert deye.amps[-1] == 38
    back = t0 + 60 * MIN
    power["stations"]["2602222277"].update(status="on", since_ms=back)
    for m in (2, 4, 20):
        await sc.tick(db, power, back + m * MIN, send)
    assert deye.amps[-1] == 38 and len(deye.amps) == 2            # still the first step
    deye.gv = [229.0, 204.0, 218.0]                               # L2 sags
    await sc.tick(db, power, back + 31 * MIN, send)
    assert len(deye.amps) == 2                                    # holds
    deye.gv = [229.0, 215.0, 218.0]
    await sc.tick(db, power, back + 33 * MIN, send)
    assert deye.amps[-1] == 77                                    # 4 kW
    await sc.tick(db, power, back + 35 * MIN, send)
    await sc.tick(db, power, back + 61 * MIN, send)
    assert deye.amps[-1] == 115                                   # 6 kW


async def test_night_plan_push_and_write(db, deye, monkeypatch):
    async def sun(power_state, now_ms):
        return 2.0, 0.4
    monkeypatch.setattr(sc, "sun_tomorrow", sun)
    monkeypatch.setattr(sc, "day_consumption", lambda ps, now: 40.0)
    monkeypatch.setattr(energy, "battery_kwh", lambda: {"дом": 32.0})
    sent = []

    async def send(text, silent=True):
        sent.append(text)
    t0 = ms(2026, 12, 5, 20)
    power = {"stations": {"1": {"name": "Дом", "status": "on", "since_ms": None}}}
    res = await sc.preview(db, t0)
    await sc.apply(db, res["token"], t0)
    for m in (1, 3):                                              # amps + floor table, confirmed
        await sc.tick(db, power, t0 + m * MIN, send)
    n_tou = len(deye.tous)
    await sc.tick(db, power, ms(2026, 12, 5, 22, 31), send)       # plan
    assert "заряджу до <b>100%</b>" in sent[-1] and len(deye.tous) == n_tou
    await sc.tick(db, power, ms(2026, 12, 5, 22, 51), send)       # write
    assert deye.tous[-1][-1]["soc"] == 100 and deye.tous[-1][0]["soc"] == 60
    await sc.tick(db, power, ms(2026, 12, 5, 22, 53), send)
    state = await sc.load(db)
    await db.commit()
    assert state["night"]["applied"] is True
    # skip → the night slot goes back to the floor
    assert "⏭" in await sc.skip_tonight(db, ms(2026, 12, 5, 22, 55))
    await sc.tick(db, power, ms(2026, 12, 5, 22, 57), send)
    assert deye.tous[-1][-1]["soc"] == 60


async def test_disable_restores_original(db, deye):
    t0 = ms(2026, 12, 5, 12)
    res = await sc.preview(db, t0)
    await sc.apply(db, res["token"], t0)
    msg = await sc.disable(db, t0 + MIN)
    assert "⏸" in msg and deye.tous[-1] == precharge.normalize(BASE) and deye.amps[-1] == 117


def test_tou_digit_style_is_read_but_written_with_colon():
    """Дом reads its slots back as «0700», but tou/update takes only «07:00»
    (2101015 «time format error» on every write from 05.12 to 10.12.2026)."""
    raw = [{"time": "0000", "power": 9000, "soc": 30, "enableGridCharge": False,
            "enableGeneration": True, "voltage": 49},
           {"time": "0600", "power": 8000, "soc": 30, "enableGridCharge": "false",
            "enableGeneration": False},
           {"time": "1800", "power": 7000, "soc": 50, "enableGridCharge": True,
            "enableGeneration": True}]
    base = precharge.normalize(raw)
    assert base is not None and [i["time"] for i in base] == ["00:00", "06:00", "18:00"]
    items = sc.build_tou(base, 60, 80)
    assert [i["time"] for i in items] == ["07:00", "11:00", "15:00", "19:00", "21:00", "23:00"]
    assert items[0]["power"] == 8000 and items[-1]["soc"] == 80
    assert [i["time"] for i in precharge.normalize([{"time": "7:00"}, {"time": "13:00:00"}])] \
        == ["07:00", "13:00"]


async def test_tou_update_sends_colon_times_and_logs_deyes_reason(monkeypatch, caplog):
    sent, answer = [], {"success": True, "code": "1000000", "orderId": 77}

    async def post(client, path, payload, params=None, auth=True):
        sent.append((path, payload))
        return answer

    async def token(client):
        return None
    monkeypatch.setattr(deye_api, "enabled", lambda: True)
    monkeypatch.setattr(deye_api, "_ensure_token", token)
    monkeypatch.setattr(deye_api, "_post", post)
    monkeypatch.setitem(deye_api._stations, "дом", "1")
    # a table saved on 05.12 still holds «0700»-style times
    stored = [{"time": "0700", "soc": 60, "power": 8000, "enableGridCharge": True,
               "enableGeneration": True},
              {"time": "2300", "soc": 100, "power": 8000, "enableGridCharge": True,
               "enableGeneration": True}]
    assert await deye_api.tou_update("SN3", stored) == 77
    path, payload = sent[-1]
    assert path == "/order/sys/tou/update" and payload["deviceSn"] == "SN3"
    assert [i["time"] for i in payload["timeUseSettingItems"]] == ["07:00", "23:00"]
    assert stored[0]["time"] == "0700"                                 # caller's list untouched
    # 1106000 «order sent successfully» + orderId: the live answer of 10.12.2026 to
    # both orders — sent to the inverter, not refused (R14.8)
    answer = {"success": False, "code": "1106000", "msg": "order sent successfully",
              "connectionStatus": 1, "orderId": 4321, "collectionTime": 1765389000}
    with caplog.at_level("INFO", logger="app.core.deye_api"):
        assert await deye_api.battery_param("SN3", "GRID_CHARGE_AMPERE", 115) == 4321
        assert await deye_api.tou_update("SN3", stored) == 4321
    assert "order 4321 sent" in caplog.text and "refused" not in caplog.text
    # without an orderId it is still a refusal
    answer = {"success": False, "code": "1106000", "msg": "order sent successfully"}
    assert await deye_api.tou_update("SN3", stored) is None
    # a real refusal: Deye's reason reaches the log, not only the bare code
    answer = {"success": False, "code": "2101015", "msg": "time format\nerror", "connectionStatus": 1}
    with caplog.at_level("WARNING", logger="app.core.deye_api"):
        assert await deye_api.battery_param("SN3", "GRID_CHARGE_AMPERE", 115) is None
    assert "code 2101015 msg 'time format error' connectionStatus 1" in caplog.text
    # a time it cannot read is never sent
    n = len(sent)
    assert await deye_api.tou_update("SN3", [{"time": "7h"}, {"time": "23:00"}]) is None
    assert len(sent) == n


async def test_floor_refused_backs_off_to_hourly(db, deye):
    """06.12.2026: Deye refused tou/update (2101015) and the floor was re-sent every 2 min."""
    sent = []

    async def send(text, silent=True):
        sent.append(text)
    calls = []

    async def refuse(sn, items):
        calls.append(1)
        return None
    deye_api.tou_update = refuse
    t0 = ms(2026, 12, 6, 12)
    power = {"stations": {"2602222277": {"name": "Дом", "status": "off", "since_ms": t0 - 60 * MIN}}}
    res = await sc.preview(db, t0)
    await sc.apply(db, res["token"], t0)
    for m in range(1, 40, 2):                                     # ~40 min of ticks
        await sc.tick(db, power, t0 + m * MIN, send)
    assert len(calls) == sc.MAX_TRIES
    assert sum("не приймає розклад" in s for s in sent) == 1
    await sc.tick(db, power, t0 + 5 * MIN + 61 * MIN, send)       # an hour after the last try
    assert len(calls) == sc.MAX_TRIES + 1
