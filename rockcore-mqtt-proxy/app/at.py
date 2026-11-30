"""Minimal async AT client for the HF-LPT270 modules (UDP 48899).

Only the commands in ALLOWED can be sent; anything else raises ForbiddenCommand
before a byte leaves the host. Measured on the real modules (2026-11-30):
AT+Z leaves the inverter in a registration loop and AT+SMTLK drops the module
off Wi-Fi for up to 2 h, so neither is ever sent from here.
"""

from __future__ import annotations

import asyncio
import re

AT_PORT = 48899
HANDSHAKE = b"HF-A11ASSISTHREAD"
# Host names and IPs only: no commas, spaces or control characters.
NETP_WRITE_RE = re.compile(rb"^AT\+NETP=MQTT,\d{1,5},[A-Za-z0-9.\-]{1,63}\r")
ALLOWED_EXACT = {HANDSHAKE, b"+ok", b"AT+MQID\r", b"AT+NETP\r", b"AT+Q\r"}


class AtError(RuntimeError):
    """The module did not answer or refused a command."""


class ForbiddenCommand(ValueError):
    """A payload outside the allowlist."""


def check_allowed(payload: bytes) -> None:
    if payload in ALLOWED_EXACT or NETP_WRITE_RE.fullmatch(payload):
        return
    raise ForbiddenCommand(f"AT payload not allowed: {payload!r}")


class _Proto(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.queue: asyncio.Queue[bytes] = asyncio.Queue()

    def datagram_received(self, data: bytes, addr) -> None:
        self.queue.put_nowait(data)

    def error_received(self, exc: Exception) -> None:  # e.g. ICMP port unreachable
        self.queue.put_nowait(b"")


class AsyncAt:
    """One AT session with one module; use `async with`."""

    def __init__(self, ip: str, port: int = AT_PORT, timeout: float = 1.5) -> None:
        self.ip, self.port, self.timeout = ip, port, timeout
        self.transport: asyncio.DatagramTransport | None = None
        self.proto: _Proto | None = None
        self.info = ""
        self.sent: list[bytes] = []

    def _send(self, payload: bytes) -> None:
        check_allowed(payload)
        self.sent.append(payload)
        self.transport.sendto(payload)

    async def _recv(self) -> str:
        try:
            data = await asyncio.wait_for(self.proto.queue.get(), self.timeout)
        except asyncio.TimeoutError as err:
            raise AtError(f"{self.ip}: no reply") from err
        if not data:
            raise AtError(f"{self.ip}: unreachable")
        return data.decode(errors="replace").strip()

    async def open(self) -> str:
        loop = asyncio.get_running_loop()
        self.transport, self.proto = await loop.create_datagram_endpoint(
            _Proto, remote_addr=(self.ip, self.port))
        self._send(HANDSHAKE)
        self.info = await self._recv()
        if self.info.count(",") < 2:
            raise AtError(f"{self.ip}: unexpected handshake reply {self.info!r}")
        self._send(b"+ok")
        return self.info

    async def command(self, cmd: str) -> str:
        """Send "AT+..." and return the value after "+ok=" ("" for a bare +ok)."""
        payload = (cmd + "\r").encode()
        check_allowed(payload)
        while not self.proto.queue.empty():  # late replies are not this command's answer
            self.proto.queue.get_nowait()
        self._send(payload)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout
        while loop.time() < deadline:
            reply = await self._recv()
            if reply.startswith("+ok"):
                return reply[4:] if reply.startswith("+ok=") else ""
            if reply.startswith("+ERR"):
                raise AtError(f"{self.ip}: {cmd} -> {reply}")
        raise AtError(f"{self.ip}: {cmd}: no +ok")

    def close(self) -> None:
        if self.transport is None:
            return
        try:
            self._send(b"AT+Q\r")
        except OSError:
            pass
        self.transport.close()
        self.transport = None

    async def __aenter__(self) -> "AsyncAt":
        try:
            await self.open()
        except BaseException:
            if self.transport is not None:
                self.transport.close()
                self.transport = None
            raise
        return self

    async def __aexit__(self, *exc) -> None:
        self.close()
