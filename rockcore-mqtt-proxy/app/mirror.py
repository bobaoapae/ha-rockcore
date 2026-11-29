"""Minimal MQTT client that mirrors packets into the local broker.

Publishing never blocks: messages go into a bounded queue (oldest dropped)
that a background task drains while the broker connection is up.
"""

from __future__ import annotations

import asyncio
import collections
import logging
import time
from typing import Callable

from . import mqtt_codec as mc

_LOGGER = logging.getLogger(__name__)

AVAILABILITY_TOPIC = "rockcore/proxy/availability"
CMD_TOPIC = "rockcore/proxy/cmd"
# Consumers take the receive time as the reading time, so stale data is dropped.
MAX_QUEUE_AGE = 120.0


class Mirror:
    """Connection to the local broker with reconnect, LWT and a command topic."""

    def __init__(self, host: str, port: int, user: str, password: str, client_id: str,
                 on_command: Callable[[bytes], None] | None = None, keepalive: int = 60,
                 queue_size: int = 1000, max_backoff: float = 60.0) -> None:
        self.host, self.port = host, port
        self.user, self.password = user, password
        self.client_id = client_id
        self.keepalive = keepalive
        self.on_command = on_command
        self.max_backoff = max_backoff
        self.queue: collections.deque[tuple[float, str, bytes, bool]] = collections.deque(maxlen=queue_size)
        self.connected = False
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.host)

    def publish(self, topic: str, payload: bytes, retain: bool = False) -> None:
        """Queue a QoS 0 publish; returns immediately."""
        if not self.enabled:
            return
        self.queue.append((time.monotonic(), topic, payload, retain))
        self._wake.set()

    def start(self) -> None:
        if self.enabled and self._task is None:
            self._task = asyncio.create_task(self._run(), name="mirror")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _run(self) -> None:
        backoff = 1.0
        while True:
            try:
                await self._session()
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - any failure means reconnect
                _LOGGER.warning("Mirror broker %s:%s: %s (retry in %.0f s)", self.host, self.port, err, backoff)
            self.connected = False
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, self.max_backoff)

    async def _session(self) -> None:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(self.host, self.port), 10)
        tasks: list[asyncio.Task] = []
        try:
            writer.write(mc.build_connect(self.client_id, self.user, self.password, self.keepalive,
                                          AVAILABILITY_TOPIC, b"offline", True))
            await writer.drain()
            decoder = mc.StreamDecoder()
            pkts: list[mc.Packet] = []
            while not pkts:
                data = await asyncio.wait_for(reader.read(4096), 10)
                if not data:
                    raise ConnectionError("closed before CONNACK")
                pkts = decoder.feed(data)
            if pkts[0].type != mc.CONNACK or pkts[0].body[1:2] != b"\x00":
                raise ConnectionError(f"refused: {pkts[0].raw.hex()}")
            writer.write(mc.build_publish(AVAILABILITY_TOPIC, b"online", retain=True))
            writer.write(mc.build_subscribe(1, [(CMD_TOPIC, 0)]))
            await writer.drain()
            cutoff = time.monotonic() - MAX_QUEUE_AGE
            dropped = 0
            while self.queue and self.queue[0][0] < cutoff:
                self.queue.popleft()
                dropped += 1
            if dropped:
                _LOGGER.info("Dropped %d queued messages older than %.0f s", dropped, MAX_QUEUE_AGE)
            self.connected = True
            _LOGGER.info("Mirror connected to %s:%s", self.host, self.port)
            for pkt in pkts[1:]:
                self._handle(pkt)
            tasks = [asyncio.create_task(self._sender(writer)), asyncio.create_task(self._pinger(writer)),
                     asyncio.create_task(self._reader(reader, decoder))]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                t.result()
            raise ConnectionError("connection closed")
        finally:
            for t in tasks:
                t.cancel()
            writer.close()

    async def _sender(self, writer: asyncio.StreamWriter) -> None:
        while True:
            while self.queue:
                _, topic, payload, retain = self.queue.popleft()
                writer.write(mc.build_publish(topic, payload, retain=retain))
                await writer.drain()
            self._wake.clear()
            await self._wake.wait()

    async def _pinger(self, writer: asyncio.StreamWriter) -> None:
        while True:
            await asyncio.sleep(self.keepalive / 2)
            writer.write(mc.PINGREQ_BYTES)
            await writer.drain()

    async def _reader(self, reader: asyncio.StreamReader, decoder: mc.StreamDecoder) -> None:
        while True:
            data = await asyncio.wait_for(reader.read(65536), self.keepalive * 1.5)
            if not data:
                return
            for pkt in decoder.feed(data):
                self._handle(pkt)

    def _handle(self, pkt: mc.Packet) -> None:
        if pkt.type == mc.PUBLISH:
            topic, _, _, payload = mc.parse_publish(pkt.flags, pkt.body)
            if topic == CMD_TOPIC and self.on_command:
                try:
                    self.on_command(payload)
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("Bad command %r", payload)
