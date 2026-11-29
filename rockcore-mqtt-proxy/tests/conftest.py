"""Test helpers: fake MQTT broker and fake cloud upstream."""

from __future__ import annotations

import asyncio
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import mqtt_codec as mc  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures"


def fixture_bytes(name: str) -> bytes:
    return bytes.fromhex((FIXTURES / name).read_text().strip())


class FakeBroker:
    """Accepts MQTT clients, acks CONNECT and records every PUBLISH."""

    def __init__(self) -> None:
        self.published: list[tuple[str, bytes, bool]] = []
        self.connects: list[dict] = []
        self.writers: list[asyncio.StreamWriter] = []
        self.server = None
        self.event = asyncio.Event()

    async def start(self) -> int:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        return self.server.sockets[0].getsockname()[1]

    async def _handle(self, reader, writer) -> None:
        self.writers.append(writer)
        dec = mc.StreamDecoder()
        while data := await reader.read(65536):
            for p in dec.feed(data):
                if p.type == mc.CONNECT:
                    self.connects.append(mc.parse_connect(p.body))
                    writer.write(mc.build_connack(0))
                elif p.type == mc.PUBLISH:
                    t, _, _, pl = mc.parse_publish(p.flags, p.body)
                    self.published.append((t, pl, bool(p.flags & 1)))
                    self.event.set()
                elif p.type == mc.SUBSCRIBE:
                    mid, tops = mc.parse_subscribe(p.body)
                    writer.write(mc.build_suback(mid, [q for _, q in tops]))
                elif p.type == mc.PINGREQ:
                    writer.write(mc.PINGRESP_BYTES)
            await writer.drain()

    def send_command(self, payload: bytes) -> None:
        for w in self.writers:
            w.write(mc.build_publish("rockcore/proxy/cmd", payload))

    async def wait_for(self, pred, timeout: float = 5.0):
        async with asyncio.timeout(timeout):
            while True:
                hit = [m for m in self.published if pred(m)]
                if hit:
                    return hit
                self.event.clear()
                await self.event.wait()

    async def close(self) -> None:
        for w in self.writers:
            w.close()
        self.server.close()


class FakeUpstream:
    """Fake cloud: answers the CONNECT with `connack` (None = stay silent) and
    records the raw bytes the proxy forwards; can push bytes back."""

    def __init__(self, connack: bytes | None = b"\x20\x02\x00\x00") -> None:
        self.connack = connack
        self.received = bytearray()
        self.per_connection: list[bytearray] = []
        self.writers: list[asyncio.StreamWriter] = []
        self.server = None
        self.connections = 0

    async def start(self, port: int = 0) -> int:
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", port)
        return self.server.sockets[0].getsockname()[1]

    async def _handle(self, reader, writer) -> None:
        self.connections += 1
        self.writers.append(writer)
        mine = bytearray()
        self.per_connection.append(mine)
        answered = False
        while data := await reader.read(65536):
            self.received += data
            mine += data
            if not answered and self.connack is not None and mine[:1] == b"\x10":
                answered = True
                writer.write(self.connack)

    async def close(self) -> None:
        for w in self.writers:
            w.close()
        self.server.close()


@pytest.fixture
async def broker():
    b = FakeBroker()
    b.port = await b.start()
    yield b
    await b.close()


@pytest.fixture
async def upstream():
    u = FakeUpstream()
    u.port = await u.start()
    yield u
    await u.close()
