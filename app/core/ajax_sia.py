"""Ajax alarm hub → DAN.OS over SIA DC-09 (R12). Deterministic, no model.

The hub's «monitoring station» slot points at this receiver (a TCP port
exposed through a Railway TCP proxy). Every event (arm / disarm, alarm,
tamper, power loss, link test) arrives as one SIA-DCS message; we answer ACK
(NAK on a bad CRC) and turn it into a status + a push to the power dashboard.

Security: messages are accepted only for our account id; with encryption on
(AES-CBC, zero IV, per DC-09) a message that does not decrypt, or whose
timestamp is outside the anti-replay window, is refused. The key is
generated here once and stored Fernet-encrypted (CRED_KEY) in app_state —
never logged; shown to the owner only by /ajax_setup in the private chat.
"""
import asyncio
import json
import logging
import re
import secrets
from binascii import hexlify, unhexlify
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable

from app.config import settings

logger = logging.getLogger(__name__)

STATE_KEY = "ajax_state"
CRED_KEY_ROW = "ajax_sia_cred"
EVENTS_KEEP = 40
WINDOW_BEFORE = timedelta(seconds=40)
WINDOW_AFTER = timedelta(seconds=20)
OFFLINE_AFTER_MIN = 30

# SIA code → (Ukrainian text, kind). kind: arm | disarm | night | alarm |
# restore | power_off | power_on | trouble | test | info
CODES: dict[str, tuple[str, str]] = {
    "CL": ("поставлено під охорону", "arm"), "CG": ("група під охороною", "arm"),
    "CA": ("автопостановка під охорону", "arm"), "NL": ("нічний режим", "night"),
    "OP": ("знято з охорони", "disarm"), "OG": ("групу знято з охорони", "disarm"),
    "NP": ("нічний режим вимкнено", "disarm"),
    "BA": ("ТРИВОГА — проникнення", "alarm"), "BV": ("ТРИВОГА підтверджена", "alarm"),
    "PA": ("ТРИВОГА — тривожна кнопка", "alarm"), "HA": ("ТРИВОГА — напад", "alarm"),
    "FA": ("ПОЖЕЖА", "alarm"), "GA": ("ГАЗ", "alarm"), "WA": ("ЗАТОПЛЕННЯ", "alarm"),
    "KA": ("перегрів", "alarm"), "MA": ("медична тривога", "alarm"),
    "TA": ("САБОТАЖ (відкрито корпус)", "alarm"),
    "BR": ("тривога проникнення скинута", "restore"), "FR": ("пожежна тривога скинута", "restore"),
    "WH": ("протікання усунуто", "restore"), "WR": ("протікання усунуто", "restore"),
    "TR": ("корпус закрито", "restore"), "GR": ("газ у нормі", "restore"),
    "AT": ("хаб без зовнішнього живлення (світла немає)", "power_off"),
    "AR": ("живлення хаба відновлено", "power_on"),
    "YT": ("розряджається батарея хаба", "trouble"), "YR": ("батарея хаба в нормі", "restore"),
    "XT": ("низький заряд батареї датчика", "trouble"), "XR": ("батарея датчика в нормі", "restore"),
    "BT": ("датчик несправний / втратив зв'язок", "trouble"),
    "BJ": ("зв'язок з датчиком відновлено", "restore"),
    "YC": ("хаб втратив зв'язок", "trouble"), "YK": ("зв'язок хаба відновлено", "restore"),
    "RP": ("тест зв'язку", "test"), "RX": ("ручний тест", "test"),
}
LOUD = {"alarm"}


# ---------- framing (pure) ----------

def crc16(data: bytes) -> int:
    """CRC-16/ARC (poly 0x8005 reflected), as DC-09 requires."""
    crc = 0
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def frame(body: str) -> bytes:
    raw = body.encode("ascii")
    return b"\n" + f"{crc16(raw):04X}0{len(raw):03X}".encode() + raw + b"\r"


_BODY_RE = re.compile(
    r'^"(?P<id>\*?[A-Z\-]+)"(?P<seq>\d{4})(?:R(?P<rcv>[0-9A-F]+))?(?:L(?P<pref>[0-9A-F]+))?'
    r'#(?P<acct>[0-9A-F]+)\[(?P<rest>.*)$', re.IGNORECASE | re.S)


def unframe(line: bytes) -> tuple[str | None, str]:
    """(body, error). Strips LF / CR, checks CRC and length."""
    line = line.strip(b"\n\r")
    if len(line) < 9:
        return None, "short"
    crc_hex, length_hex, body = line[:4], line[5:8], line[8:]
    try:
        if int(crc_hex, 16) != crc16(body):
            return None, "crc"
        if int(length_hex, 16) != len(body):
            return None, "length"
    except ValueError:
        return None, "header"
    return body.decode("ascii", "replace"), ""


def key_bytes(key: str) -> bytes:
    """Ajax: «up to 32 HEX or 16 ASCII characters» (AES-128). 32/48/64 hex
    digits are the bytes themselves; anything else is used as ASCII."""
    k = key.strip()
    if len(k) in (32, 48, 64) and all(c in "0123456789abcdefABCDEF" for c in k):
        return bytes.fromhex(k)
    return k.encode()


def _aes(key: str):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    return Cipher(algorithms.AES(key_bytes(key)), modes.CBC(b"\x00" * 16))


def decrypt(hex_part: str, key: str) -> str:
    dec = _aes(key).decryptor()
    plain = (dec.update(unhexlify(hex_part)) + dec.finalize()).decode("ascii", "replace")
    if not plain.startswith(("#", "]", "|")):          # random pad, then «|»
        plain = plain[plain.index("|") + 1:]
    return plain


def encrypt(plain: str, key: str) -> str:
    pad_len = 16 - (len(plain) + 1) % 16
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    pad = "".join(secrets.choice(alphabet) for _ in range(pad_len % 16))
    data = (pad + "|" + plain).encode()
    enc = _aes(key).encryptor()
    return hexlify(enc.update(data) + enc.finalize()).decode().upper()


def _ts(now: datetime) -> str:
    return now.astimezone(timezone.utc).strftime("_%H:%M:%S,%m-%d-%Y")


def parse_ts(s: str) -> datetime | None:
    m = re.search(r"_(\d{2}):(\d{2}):(\d{2}),(\d{2})-(\d{2})-(\d{4})", s)
    if not m:
        return None
    hh, mi, ss, mo, dd, yy = (int(x) for x in m.groups())
    return datetime(yy, mo, dd, hh, mi, ss, tzinfo=timezone.utc)


def parse_events(data: str) -> list[dict]:
    """SIA-DCS data block («#ACCT|Nri1/CL501» …) → [{code, zone, area}]."""
    part = data.split("]")[0]
    if "|" in part:
        part = part.split("|", 1)[1]
    part = part.lstrip("N")
    area = None
    out = []
    for chunk in part.split("/"):
        m = re.match(r"^(?:ri(\d+))?(?:id(\d+))?([A-Z]{2})(\d*)", chunk)
        if m is None:
            ma = re.match(r"^ri(\d+)$", chunk)
            if ma:
                area = int(ma.group(1))
            continue
        if m.group(1):
            area = int(m.group(1))
        out.append({"code": m.group(3), "zone": int(m.group(4)) if m.group(4) else None,
                    "area": area})
    return out


def handle(body: str, account: str, key: str | None, now: datetime) -> tuple[bytes, list[dict], str]:
    """One message → (reply frame, events, note). Pure: no I/O."""
    m = _BODY_RE.match(body)
    if not m:
        return frame('"NAK"0000R0L0A0[]' + _ts(now)), [], "unparsable"
    mid, seq = m.group("id").upper(), m.group("seq")
    rcv, pref, acct = m.group("rcv") or "0", m.group("pref") or "0", m.group("acct").upper()
    rest = m.group("rest")
    if acct != account.upper():
        return frame(f'"NAK"{seq}R0L0A0[]' + _ts(now)), [], f"foreign account {acct}"
    encrypted = mid.startswith("*")
    if encrypted:
        if not key:
            return frame(f'"NAK"{seq}R0L0A0[]' + _ts(now)), [], "encrypted but no key"
        try:
            rest = decrypt(rest.rstrip("]"), key)
        except Exception:
            return frame(f'"NAK"{seq}R0L0A0[]' + _ts(now)), [], "decrypt failed"
    elif key:
        return frame(f'"NAK"{seq}R0L0A0[]' + _ts(now)), [], "plain message while a key is set"
    sent_at = parse_ts(rest)
    if encrypted and (sent_at is None or not (now - WINDOW_BEFORE <= sent_at <= now + WINDOW_AFTER)):
        return frame(f'"NAK"{seq}R0L0A0[]' + _ts(now)), [], "timestamp outside window"
    head = f'{seq}R{rcv}L{pref}#{acct}['
    if encrypted:
        ack = frame(f'"*ACK"{head}' + encrypt("]" + _ts(now), key))
    else:
        ack = frame(f'"ACK"{head}]' + _ts(now))
    kind = mid.lstrip("*")
    if kind == "NULL":
        return ack, [], "heartbeat"
    if kind != "SIA-DCS":
        return ack, [], f"unsupported {kind}"
    return ack, parse_events(rest), ""


# ---------- state & texts (pure) ----------

def zone_names() -> dict[int, str]:
    out = {}
    for part in (settings.sia_zones or "").split(","):
        if ":" in part:
            z, name = part.split(":", 1)
            if z.strip().isdigit():
                out[int(z)] = name.strip()[:30]
    return out


def describe(ev: dict) -> tuple[str, str]:
    text, kind = CODES.get(ev["code"], (f"подія {ev['code']}", "info"))
    z = ev.get("zone")
    where = ""
    if z is not None and kind not in ("arm", "disarm", "night"):
        where = f" — {zone_names().get(z, f'датчик №{z}')}"
    elif z is not None and kind in ("arm", "disarm", "night") and z:
        where = f" (користувач №{z})"
    return text + where, kind


def apply(state: dict, events: list[dict], now_ms: int) -> list[tuple[str, bool]]:
    """Update the hub status; returns pushes [(text, loud)]."""
    state["last_seen"] = now_ms
    if state.get("offline_alerted"):
        state["offline_alerted"] = False
    pushes = []
    for ev in events:
        text, kind = describe(ev)
        state.setdefault("events", []).append([now_ms, ev["code"], ev.get("zone"), text])
        if kind in ("arm", "disarm", "night"):
            state["armed"], state["armed_since"] = kind, now_ms
        if kind == "power_off":
            state["power"] = "off"
        elif kind == "power_on":
            state["power"] = "on"
        if kind == "test":
            continue
        icon = {"alarm": "🚨", "arm": "🛡", "night": "🌙", "disarm": "🔓", "power_off": "🔌",
                "power_on": "💡", "trouble": "⚠️", "restore": "✅"}.get(kind, "ℹ️")
        pushes.append((f"{icon} <b>Ajax, дача:</b> {text}", kind in LOUD))
    state["events"] = state.get("events", [])[-EVENTS_KEEP:]
    return pushes


def card_line(state: dict, now_ms: int, fmt_at) -> str | None:
    """One line for the power card, or None before the first message."""
    if not state.get("last_seen"):
        return None
    if now_ms - state["last_seen"] > OFFLINE_AFTER_MIN * 60_000 and state.get("heartbeats"):
        return f"📡 Ajax: немає зв'язку з хабом з {fmt_at(state['last_seen'], now_ms)}"
    armed = state.get("armed")
    since = state.get("armed_since")
    label = {"arm": "🛡 Ajax: під охороною", "night": "🌙 Ajax: нічний режим",
             "disarm": "🔓 Ajax: знято з охорони"}.get(armed, "🛡 Ajax: на зв'язку")
    return label + (f" з {fmt_at(since, now_ms)}" if since and armed else "")


# ---------- persistence ----------

async def load(db) -> dict:
    from app.models import AppState
    row = await db.get(AppState, STATE_KEY)
    try:
        return json.loads(row.value) if row and row.value else {}
    except ValueError:
        return {}


async def save(db, state: dict) -> None:
    from app.models import AppState
    row = await db.get(AppState, STATE_KEY) or AppState(key=STATE_KEY)
    row.value = json.dumps(state, ensure_ascii=False)
    db.add(row)
    await db.commit()


async def credentials(db, create: bool = False) -> dict | None:
    """{'account', 'key'} — generated once, stored Fernet-encrypted."""
    from app.core.google_client import _fernet
    from app.models import AppState
    row = await db.get(AppState, CRED_KEY_ROW)
    if row is not None and row.value:
        try:
            cred = json.loads(_fernet().decrypt(row.value.encode()).decode())
        except Exception:
            logger.warning("ajax credentials unreadable (CRED_KEY changed?)")
            return None
        # R12.1: the first format (hex-letter account, 16-char key) was refused
        # by the Ajax app; replace it while no hub has used it yet.
        legacy = not cred["account"].isdigit() or len(cred["key"]) != 32
        if not (legacy and create and not (await load(db)).get("last_seen")):
            return cred
    if not create:
        return None
    cred = {"account": str(100000 + secrets.randbelow(900000)),   # 6 digits
            "key": secrets.token_hex(16).upper()}                   # 32 HEX = AES-128
    value = _fernet().encrypt(json.dumps(cred).encode()).decode()
    if row is None:
        db.add(AppState(key=CRED_KEY_ROW, value=value))
    else:
        row.value = value
    await db.commit()
    return cred


# ---------- TCP server ----------

Notify = Callable[[str, bool], Awaitable[None]]
_conn_count = {"n": 0}
_server: asyncio.base_events.Server | None = None


async def _serve_conn(reader, writer, notify: Notify) -> None:
    from app import db as database
    peer = writer.get_extra_info("peername")
    _conn_count["n"] += 1
    if _conn_count["n"] <= 3 or _conn_count["n"] % 50 == 0:
        logger.info("sia: connection #%d", _conn_count["n"])
    try:
        while True:
            line = await asyncio.wait_for(reader.readuntil(b"\r"), timeout=60)
            body, err = unframe(line)
            now = datetime.now(timezone.utc)
            if body is None:
                writer.write(frame('"NAK"0000R0L0A0[]' + _ts(now)))
                await writer.drain()
                logger.warning("sia: bad frame from %s (%s)", peer and peer[0], err)
                continue
            async with database.session() as db:
                cred = await credentials(db)
                if cred is None:
                    logger.warning("sia: message before /ajax_setup — ignored")
                    break
                reply, events, note = handle(body, cred["account"], cred["key"], now)
                writer.write(reply)
                await writer.drain()
                if note and note not in ("heartbeat",) and not note.startswith("unsupported"):
                    logger.warning("sia: refused (%s) from %s", note, peer and peer[0])
                    continue
                state = await load(db)
                now_ms = int(now.timestamp() * 1000)
                first = not state.get("announced")
                if note == "heartbeat":
                    state["heartbeats"] = state.get("heartbeats", 0) + 1
                    if state["heartbeats"] % 12 == 1:
                        logger.info("sia: heartbeat #%d from the hub", state["heartbeats"])
                pushes = apply(state, events, now_ms)
                if first:
                    state["announced"] = True
                    pushes.insert(0, ("✅ <b>Ajax, дача:</b> хаб вийшов на зв'язок — "
                                      "події охорони тепер приходять сюди.", False))
                    logger.info("sia: first message from the hub accepted")
                await save(db, state)
            for text, loud in pushes:
                try:
                    await notify(text, loud)
                except Exception:
                    logger.exception("sia: push failed")
            if events:
                logger.info("sia: %s", ", ".join(e["code"] for e in events))
    except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError):
        pass
    except Exception:
        logger.exception("sia: connection handler failed")
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def start(notify: Notify) -> None:
    global _server
    if not settings.sia_port:
        return
    _server = await asyncio.start_server(
        lambda r, w: _serve_conn(r, w, notify), host="0.0.0.0", port=settings.sia_port)
    logger.info("sia: receiver listening on :%s", settings.sia_port)


async def stop() -> None:
    if _server is not None:
        _server.close()


async def offline_check(db, now_ms: int, notify: Notify) -> None:
    """From power.tick: one push when a hub that used to ping goes quiet."""
    state = await load(db)
    if (state.get("heartbeats") and state.get("last_seen")
            and now_ms - state["last_seen"] > OFFLINE_AFTER_MIN * 60_000
            and not state.get("offline_alerted")):
        state["offline_alerted"] = True
        await save(db, state)
        await notify("📡 <b>Ajax, дача:</b> хаб не виходить на зв'язок понад "
                     f"{OFFLINE_AFTER_MIN} хв (інтернет або живлення на дачі?)", True)
