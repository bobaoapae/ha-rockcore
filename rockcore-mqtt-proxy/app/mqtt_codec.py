"""Minimal MQTT 3.1.1 codec: incremental stream decoder, parsers and builders."""

from __future__ import annotations

import struct
from dataclasses import dataclass

CONNECT, CONNACK, PUBLISH, PUBACK = 1, 2, 3, 4
SUBSCRIBE, SUBACK, PINGREQ, PINGRESP, DISCONNECT = 8, 9, 12, 13, 14

MAX_REMAINING = 1024 * 1024


class DesyncError(ValueError):
    """The byte stream does not look like MQTT any more."""


@dataclass
class Packet:
    """One complete MQTT control packet."""

    type: int
    flags: int
    body: bytes
    raw: bytes


class StreamDecoder:
    """Assembles packets from arbitrary TCP chunks (split or coalesced)."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, data: bytes) -> list[Packet]:
        """Add bytes and return every packet completed by them."""
        self._buf += data
        out: list[Packet] = []
        while True:
            pkt = self._next()
            if pkt is None:
                return out
            out.append(pkt)

    def push(self, data: bytes) -> None:
        """Buffer bytes without decoding them."""
        self._buf += data

    def next_packet(self) -> Packet | None:
        """Decode a single packet from the buffer, or None if incomplete."""
        return self._next()

    def pending(self) -> bytes:
        """Bytes buffered but not yet decoded."""
        return bytes(self._buf)

    def _next(self) -> Packet | None:
        buf = self._buf
        if not buf:
            return None
        ptype = buf[0] >> 4
        if ptype in (0, 15):
            raise DesyncError(f"invalid packet type {ptype}")
        length, mult, i = 0, 1, 1
        while True:
            if i >= len(buf):
                return None
            if i > 4:
                raise DesyncError("remaining length longer than 4 bytes")
            byte = buf[i]
            length += (byte & 0x7F) * mult
            mult *= 128
            i += 1
            if not byte & 0x80:
                break
        if length > MAX_REMAINING:
            raise DesyncError(f"remaining length {length} too large")
        if len(buf) < i + length:
            return None
        raw = bytes(buf[: i + length])
        del buf[: i + length]
        return Packet(ptype, raw[0] & 0x0F, raw[i:], raw)


def _s16(b: bytes, i: int) -> tuple[bytes, int]:
    if i + 2 > len(b):
        raise ValueError("truncated string")
    n = struct.unpack_from(">H", b, i)[0]
    if i + 2 + n > len(b):
        raise ValueError("truncated string")
    return b[i + 2 : i + 2 + n], i + 2 + n


def parse_connect(body: bytes) -> dict:
    """Return protocol, level, flags, keepalive, client_id, user, password."""
    proto, i = _s16(body, 0)
    level, flags = body[i], body[i + 1]
    keepalive = struct.unpack_from(">H", body, i + 2)[0]
    i += 4
    cid, i = _s16(body, i)
    out = {"protocol": proto.decode(errors="replace"), "level": level, "flags": flags,
           "keepalive": keepalive, "client_id": cid.decode(errors="replace"),
           "user": None, "password": None}
    if flags & 0x04:
        _, i = _s16(body, i)
        _, i = _s16(body, i)
    if flags & 0x80:
        user, i = _s16(body, i)
        out["user"] = user.decode(errors="replace")
    if flags & 0x40:
        pw, i = _s16(body, i)
        out["password"] = pw.decode(errors="replace")
    return out


def parse_publish(flags: int, body: bytes) -> tuple[str, int, int | None, bytes]:
    """Return (topic, qos, mid, payload)."""
    topic, i = _s16(body, 0)
    qos = (flags >> 1) & 3
    mid = None
    if qos == 3:
        raise ValueError("invalid QoS 3")
    if qos:
        if i + 2 > len(body):
            raise ValueError("truncated packet id")
        mid = struct.unpack_from(">H", body, i)[0]
        i += 2
    return topic.decode(errors="replace"), qos, mid, body[i:]


def parse_subscribe(body: bytes) -> tuple[int, list[tuple[str, int]]]:
    """Return (mid, [(topic, qos), ...])."""
    mid = struct.unpack_from(">H", body, 0)[0]
    i, topics = 2, []
    while i < len(body):
        t, i = _s16(body, i)
        topics.append((t.decode(errors="replace"), body[i] & 3))
        i += 1
    return mid, topics


def parse_mid(body: bytes) -> int:
    """Packet id of PUBACK/SUBACK-like packets."""
    return struct.unpack_from(">H", body, 0)[0]


def encode_remaining(n: int) -> bytes:
    out = bytearray()
    while True:
        byte, n = n % 128, n // 128
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _pkt(header: int, body: bytes) -> bytes:
    return bytes([header]) + encode_remaining(len(body)) + body


def _str(s: str | bytes) -> bytes:
    b = s.encode() if isinstance(s, str) else s
    return struct.pack(">H", len(b)) + b


def build_connect(client_id: str, user: str = "", password: str = "", keepalive: int = 60,
                  will_topic: str = "", will_payload: bytes = b"", will_retain: bool = False,
                  clean: bool = True) -> bytes:
    flags = 0x02 if clean else 0
    payload = _str(client_id)
    if will_topic:
        flags |= 0x04 | (0x20 if will_retain else 0)
        payload += _str(will_topic) + _str(will_payload)
    if user:
        flags |= 0x80
        payload += _str(user)
        if password:
            flags |= 0x40
            payload += _str(password)
    body = _str("MQTT") + bytes([4, flags]) + struct.pack(">H", keepalive) + payload
    return _pkt(0x10, body)


def build_connack(rc: int = 0, session_present: bool = False) -> bytes:
    return bytes([0x20, 2, 1 if session_present else 0, rc])


def build_publish(topic: str, payload: bytes, qos: int = 0, mid: int | None = None,
                  retain: bool = False) -> bytes:
    body = _str(topic)
    if qos:
        body += struct.pack(">H", mid or 1)
    return _pkt(0x30 | (qos << 1) | (1 if retain else 0), body + payload)


def build_puback(mid: int) -> bytes:
    return bytes([0x40, 2]) + struct.pack(">H", mid)


def build_subscribe(mid: int, topics: list[tuple[str, int]]) -> bytes:
    body = struct.pack(">H", mid) + b"".join(_str(t) + bytes([q]) for t, q in topics)
    return _pkt(0x82, body)


def build_suback(mid: int, granted: list[int]) -> bytes:
    return _pkt(0x90, struct.pack(">H", mid) + bytes(granted))


PINGREQ_BYTES = b"\xc0\x00"
PINGRESP_BYTES = b"\xd0\x00"
DISCONNECT_BYTES = b"\xe0\x00"
