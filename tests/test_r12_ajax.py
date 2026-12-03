"""R12 — Ajax hub over SIA DC-09.

Pins: CRC-16/ARC and framing; encrypted SIA-DCS from the hub decrypts, is
ACKed with an encrypted ACK the hub can read; plain messages are refused when
a key is set; a foreign account, a bad CRC and a replayed (old) message are
refused; data blocks parse into events; arm / disarm / alarm / power update
the status and push (alarms loud); a live TCP round trip stores the state.
"""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from app.config import settings
from app.core import ajax_sia as sia

KEY = "0123456789ABCDEF"
ACCT = "A1B2C3"
NOW = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc)


def hub_message(data: str, seq="0007", encrypted=True, when=NOW, acct=ACCT):
    body_tail = data + "]" + sia._ts(when)
    if encrypted:
        body = f'"*SIA-DCS"{seq}R1L0#{acct}[' + sia.encrypt(body_tail, KEY)
    else:
        body = f'"SIA-DCS"{seq}R1L0#{acct}[' + body_tail
    return sia.frame(body)


def test_crc_and_frame():
    assert sia.crc16(b"123456789") == 0xBB3D
    body, err = sia.unframe(sia.frame('"NULL"0001R0L0#A1B2C3[]'))
    assert err == "" and body.startswith('"NULL"')
    bad = bytearray(sia.frame('"NULL"0001R0L0#A1B2C3[]'))
    bad[1] = ord("0") if bad[1] != ord("0") else ord("1")
    assert sia.unframe(bytes(bad))[1] == "crc"


def test_encrypted_event_round_trip():
    body, _ = sia.unframe(hub_message("#A1B2C3|Nri1/CL501"))
    reply, events, note = sia.handle(body, ACCT, KEY, NOW)
    assert note == "" and events == [{"code": "CL", "zone": 501, "area": 1}]
    ack, err = sia.unframe(reply)
    assert err == "" and ack.startswith('"*ACK"0007R1L0#A1B2C3[')
    assert sia.decrypt(ack.split("[", 1)[1], KEY).startswith("]_12:00:00,12-03-2026")


@pytest.mark.parametrize("raw,why", [
    (hub_message("#A1B2C3|NBA3", encrypted=False), "plain message while a key is set"),
    (hub_message("#FFFFFF|NBA3", acct="FFFFFF"), "foreign account FFFFFF"),
    (hub_message("#A1B2C3|NBA3", when=NOW - timedelta(minutes=5)), "timestamp outside window"),
])
def test_refusals(raw, why):
    body, _ = sia.unframe(raw)
    reply, events, note = sia.handle(body, ACCT, KEY, NOW)
    assert note == why and events == [] and b'"NAK"' in reply


def test_hex_key_is_bytes():
    hexkey = "00112233445566778899AABBCCDDEEFF"
    assert sia.key_bytes(hexkey) == bytes.fromhex(hexkey)
    assert sia.key_bytes(KEY) == KEY.encode()
    plain = "#123456|NCL1]" + sia._ts(NOW)
    assert sia.decrypt(sia.encrypt(plain, hexkey), hexkey) == plain


async def test_credentials_format_and_legacy_upgrade(db, monkeypatch):
    import json
    from cryptography.fernet import Fernet
    from app.models import AppState
    monkeypatch.setattr(settings, "cred_key", Fernet.generate_key().decode())
    legacy = {"account": "A1B2C3", "key": "0123456789ABCDEF"}
    db.add(AppState(key=sia.CRED_KEY_ROW,
                    value=Fernet(settings.cred_key.encode()).encrypt(json.dumps(legacy).encode()).decode()))
    await db.commit()
    assert await sia.credentials(db) == legacy             # read-only path keeps it
    new = await sia.credentials(db, create=True)            # /ajax_setup upgrades it
    assert new["account"].isdigit() and len(new["account"]) == 6 and len(new["key"]) == 32
    assert await sia.credentials(db, create=True) == new    # stable afterwards


def test_heartbeat_is_acked():
    body, _ = sia.unframe(sia.frame(f'"*NULL"0003R1L0#{ACCT}[' + sia.encrypt("]" + sia._ts(NOW), KEY)))
    reply, events, note = sia.handle(body, ACCT, KEY, NOW)
    assert note == "heartbeat" and b'"*ACK"' in reply


@pytest.mark.parametrize("data,codes", [
    ("#A1B2C3|Nri1/BA03", [("BA", 3)]),
    ("#A1B2C3|NBA3", [("BA", 3)]),
    ("#A1B2C3|Nri2/OP7/CL7", [("OP", 7), ("CL", 7)]),
    ("#A1B2C3|NAT0", [("AT", 0)]),
])
def test_parse_events(data, codes):
    assert [(e["code"], e["zone"]) for e in sia.parse_events(data)] == codes


def test_apply_states_and_loud_alarms(monkeypatch):
    monkeypatch.setattr(settings, "sia_zones", "3:Вхідні двері")
    st = {}
    pushes = sia.apply(st, [{"code": "CL", "zone": 1, "area": 1}], 1000)
    assert st["armed"] == "arm" and not pushes[0][1]
    pushes = sia.apply(st, [{"code": "BA", "zone": 3, "area": 1}], 2000)
    assert pushes == [("🚨 <b>Ajax, дача:</b> ТРИВОГА — проникнення — Вхідні двері", True)]
    sia.apply(st, [{"code": "AT", "zone": 0, "area": 1}], 3000)
    assert st["power"] == "off"
    assert sia.apply(st, [{"code": "RP", "zone": None, "area": None}], 4000) == []
    line = sia.card_line(st, 5000, lambda ms, now: "12:00")
    assert line == "🛡 Ajax: під охороною з 12:00"


async def test_tcp_round_trip(db, monkeypatch):
    from cryptography.fernet import Fernet
    monkeypatch.setattr(settings, "cred_key", Fernet.generate_key().decode())
    cred = await sia.credentials(db, create=True)
    assert await sia.credentials(db) == cred           # stored, decryptable
    pushed = []

    async def notify(text, loud):
        pushed.append((text, loud))
    server = await asyncio.start_server(lambda r, w: sia._serve_conn(r, w, notify), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    now = datetime.now(timezone.utc)
    body_tail = f"#{cred['account']}|Nri1/BA05]" + sia._ts(now)
    msg = sia.frame(f'"*SIA-DCS"0011R1L0#{cred["account"]}[' + sia.encrypt(body_tail, cred["key"]))
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(msg)
    await writer.drain()
    reply = await asyncio.wait_for(reader.readuntil(b"\r"), 5)
    writer.close()
    server.close()
    assert b'"*ACK"0011' in reply
    await asyncio.sleep(0.1)
    st = await sia.load(db)
    assert st["events"][-1][1] == "BA" and st["announced"]
    assert "вийшов на зв'язок" in pushed[0][0] and pushed[1][1] is True   # then the alarm, loud
