"""Per-connection relay: passthrough to the cloud, or local emulation when it is down."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from . import __version__
from . import mqtt_codec as mc
from .keeper import Keeper
from .acks import build_acks, extract_json_objects
from .mirror import Mirror

_LOGGER = logging.getLogger(__name__)

STATUS_TOPIC = "rockcore/proxy/status"


def iso(ts: float | None) -> str | None:
    """Epoch seconds to ISO 8601 UTC."""
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass
class Config:
    listen_host: str = "0.0.0.0"
    listen_port: int = 1884
    upstream_host: str = "www.bra-mq.rc-ess.com"
    upstream_port: int = 1883
    force_local: list[str] = field(default_factory=list)
    allowed_ips: list[str] = field(default_factory=list)
    connect_timeout: float = 30.0
    upstream_timeout: float = 5.0
    retry_interval: float = 600.0
    status_interval: float = 60.0
    keep_netp: list[str] = field(default_factory=list)
    keep_netp_host: str = ""
    keep_netp_port: int = 0  # 0 = listen_port
    keep_netp_interval: float = 60.0
    keep_netp_stable: float = 180.0
    keep_netp_probe: float = 10.0
    keep_netp_confirm: float = 600.0
    at_port: int = 48899


def module_topics(client_id: str) -> tuple[str, str]:
    """The only topics mirrored for a session: the module's own data and ack topics."""
    return f"jowoiot/toServer/v2/{client_id}", f"jowoiot/toEdge/{client_id}"


def mirror_allowed(topic: str, client_id: str) -> bool:
    return bool(client_id) and not any(c in client_id for c in "+#/") and topic in module_topics(client_id)


class MirrorTap:
    """Decodes one direction of a stream and mirrors the session's own PUBLISH packets.

    Any error only stops mirroring; the caller relays the bytes regardless.
    """

    def __init__(self, mirror: Mirror, label: str, client_id: str) -> None:
        self.mirror, self.label, self.client_id = mirror, label, client_id
        self.decoder: mc.StreamDecoder | None = mc.StreamDecoder()

    def feed(self, data: bytes) -> list[mc.Packet]:
        if self.decoder is None:
            return []
        try:
            pkts = self.decoder.feed(data)
            for pkt in pkts:
                _LOGGER.debug("%s %s %s", self.label, pkt.type, pkt.raw[:64].hex())
                if pkt.type == mc.PUBLISH:
                    topic, _, _, payload = mc.parse_publish(pkt.flags, pkt.body)
                    if mirror_allowed(topic, self.client_id):
                        self.mirror.publish(topic, payload)
            return pkts
        except Exception as err:  # noqa: BLE001 - never let parsing affect the relay
            _LOGGER.warning("%s: stream desynchronised (%s); mirroring stopped for this connection", self.label, err)
            self.decoder = None
            return []


@dataclass
class Session:
    ip: str
    client_id: str
    mode: str
    forced: bool
    writer: asyncio.StreamWriter
    connect_raw: bytes = b""
    connected_since: float = field(default_factory=time.time)
    last_message: float | None = None
    messages: int = 0
    close_reason: str | None = None

    def close(self, reason: str) -> None:
        if self.close_reason is None:
            self.close_reason = reason
        self.writer.close()


class Proxy:
    """TCP server that relays module connections and keeps the status topic."""

    def __init__(self, cfg: Config, mirror: Mirror) -> None:
        self.cfg = cfg
        self.mirror = mirror
        mirror.on_command = self.handle_command
        self.force_local: list[str] = list(cfg.force_local)
        self.sessions: dict[str, Session] = {}
        self.upstream_last_ok: float | None = None
        self.upstream_last_error: str | None = None
        self.server: asyncio.base_events.Server | None = None
        self._status_task: asyncio.Task | None = None
        self._mid = 0
        self.keeper: Keeper | None = None

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._handle, self.cfg.listen_host, self.cfg.listen_port)
        self.mirror.start()
        self._status_task = asyncio.create_task(self._status_loop())
        self._start_keeper()
        _LOGGER.info("Listening on %s:%s, upstream %s:%s", self.cfg.listen_host, self.port,
                     self.cfg.upstream_host, self.cfg.upstream_port)

    @property
    def port(self) -> int:
        return self.server.sockets[0].getsockname()[1] if self.server else self.cfg.listen_port

    def _start_keeper(self) -> None:
        cfg = self.cfg
        if not cfg.keep_netp:
            return
        ips = []
        for ip in cfg.keep_netp:
            if cfg.allowed_ips and ip not in cfg.allowed_ips:
                _LOGGER.error("keep_netp: %s is not in allowed_ips (its connections would be refused); ignored", ip)
            else:
                ips.append(ip)
        if not ips:
            return
        if not cfg.keep_netp_host:
            _LOGGER.error("keep_netp is set but keep_netp_host is empty: NETP keeper disabled")
            return
        try:
            self.keeper = Keeper(ips, cfg.keep_netp_host, cfg.keep_netp_port or self.port,
                                 lambda: [(s.ip, s.client_id) for s in self.sessions.values()],
                                 cfg.keep_netp_interval, cfg.keep_netp_stable, cfg.at_port,
                                 on_change=self.publish_status, probe=cfg.keep_netp_probe,
                                 confirm=cfg.keep_netp_confirm)
        except ValueError as err:
            _LOGGER.error("%s: NETP keeper disabled", err)
            return
        self.keeper.start()

    async def stop(self) -> None:
        if self.keeper:
            await self.keeper.stop()
        if self._status_task:
            self._status_task.cancel()
        for s in list(self.sessions.values()):
            s.close("shutdown")
        if self.server:
            self.server.close()
            await self.server.wait_closed()
        await self.mirror.stop()

    # ----------------------------------------------------------- status/commands
    def status(self) -> dict:
        return {
            "version": __version__,
            "upstream": {"host": self.cfg.upstream_host, "port": self.cfg.upstream_port,
                         "last_ok": iso(self.upstream_last_ok), "last_error": self.upstream_last_error},
            "force_local": list(self.force_local),
            "clients": {s.client_id: {"ip": s.ip, "mode": s.mode, "connected_since": iso(s.connected_since),
                                      "last_message": iso(s.last_message), "messages": s.messages}
                        for s in self.sessions.values()},
            **({"keeper": self.keeper.status()} if self.keeper else {}),
        }

    def publish_status(self) -> None:
        self.mirror.publish(STATUS_TOPIC, json.dumps(self.status()).encode(), retain=True)

    async def _status_loop(self) -> None:
        while True:
            self.publish_status()
            await asyncio.sleep(self.cfg.status_interval)

    def is_forced(self, ip: str, client_id: str) -> bool:
        return ip in self.force_local or client_id in self.force_local

    def handle_command(self, payload: bytes) -> None:
        """Apply a JSON command from rockcore/proxy/cmd."""
        cmd = json.loads(payload)
        if not isinstance(cmd, dict):
            raise ValueError("command must be an object")
        if "force_local" in cmd:
            new = [str(x) for x in (cmd["force_local"] or [])]
            _LOGGER.info("force_local set to %s", new)
            self.force_local = new
            for s in list(self.sessions.values()):
                forced = self.is_forced(s.ip, s.client_id)
                if (forced and s.mode == "passthrough") or (not forced and s.forced):
                    s.close("force_local changed")
            self.publish_status()
        if "close" in cmd:
            target = str(cmd["close"])
            for s in list(self.sessions.values()):
                if target in (s.ip, s.client_id):
                    s.close("close command")

    # ----------------------------------------------------------------- upstream
    async def cloud_connect(self, connect_raw: bytes
                            ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, bytes] | None:
        """Open the cloud, send the module's CONNECT and wait for CONNACK rc 0.

        Returns (reader, writer, bytes received so far, starting with the CONNACK)
        or None, with the upstream closed, on any failure within upstream_timeout.
        """
        writer = None
        try:
            async with asyncio.timeout(self.cfg.upstream_timeout):
                reader, writer = await asyncio.open_connection(self.cfg.upstream_host, self.cfg.upstream_port)
                writer.write(connect_raw)
                await writer.drain()
                decoder, received, first = mc.StreamDecoder(), b"", None
                while first is None:
                    data = await reader.read(4096)
                    if not data:
                        raise ConnectionError("closed before CONNACK")
                    received += data
                    decoder.push(data)
                    first = decoder.next_packet()
            if first.type != mc.CONNACK or len(first.body) < 2 or first.body[1] != 0:
                raise ConnectionError(f"no CONNACK rc 0 (got {first.raw.hex()})")
        except (Exception, asyncio.TimeoutError) as err:  # noqa: BLE001
            self.upstream_last_error = f"{iso(time.time())} {type(err).__name__}: {err}".strip()
            if writer:
                writer.close()
            return None
        self.upstream_last_ok = time.time()
        return reader, writer, received

    # --------------------------------------------------------------- connection
    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        ip = (writer.get_extra_info("peername") or ("?",))[0]
        decoder = mc.StreamDecoder()
        try:
            first: mc.Packet | None = None
            async with asyncio.timeout(self.cfg.connect_timeout):
                while first is None:
                    data = await reader.read(4096)
                    if not data:
                        raise ConnectionError("closed before CONNECT")
                    decoder.push(data)
                    first = decoder.next_packet()
            if first.type != mc.CONNECT:
                raise ValueError(f"first packet is type {first.type}, not CONNECT")
            info = mc.parse_connect(first.body)
        except (Exception, asyncio.TimeoutError) as err:  # noqa: BLE001
            _LOGGER.info("Rejecting %s: %s", ip, err or type(err).__name__)
            writer.close()
            return
        client_id, keepalive = info["client_id"], info["keepalive"]
        if self.cfg.allowed_ips and ip not in self.cfg.allowed_ips:
            _LOGGER.warning("Refusing %s client_id=%s: IP not in allowed_ips", ip, client_id)
            writer.close()
            return
        old = self.sessions.get(client_id)
        if old and old.ip != ip and ip not in self.cfg.allowed_ips:
            _LOGGER.warning("Refusing %s client_id=%s: already connected from %s", ip, client_id, old.ip)
            writer.close()
            return
        # Data that arrived together with the CONNECT goes along undecoded.
        rest = decoder.pending()
        forced = self.is_forced(ip, client_id)
        upstream = None if forced else await self.cloud_connect(first.raw)
        mode = "passthrough" if upstream else "local"
        session = Session(ip, client_id, mode, forced, writer, first.raw)
        if old:
            old.close("replaced by a new connection")
        self.sessions[client_id] = session
        _LOGGER.info("New connection %s client_id=%s mode=%s%s", ip, client_id, mode, " (forced)" if forced else "")
        self.publish_status()
        idle = keepalive * 1.5 if keepalive else None
        try:
            if upstream:
                await self._passthrough(session, reader, upstream, first.raw, rest, idle)
            else:
                await self._local(session, reader, rest, idle)
        except Exception as err:  # noqa: BLE001
            session.close(session.close_reason or f"{type(err).__name__}: {err}")
        finally:
            session.close(session.close_reason or "closed")
            if self.sessions.get(client_id) is session:
                del self.sessions[client_id]
            _LOGGER.info("Closed %s client_id=%s mode=%s: %s", ip, client_id, mode, session.close_reason)
            self.publish_status()

    def _count(self, session: Session, pkts: list[mc.Packet]) -> None:
        n = sum(1 for p in pkts if p.type == mc.PUBLISH)
        if n:
            session.messages += n
            session.last_message = time.time()

    async def _passthrough(self, session: Session, reader: asyncio.StreamReader,
                           upstream: tuple[asyncio.StreamReader, asyncio.StreamWriter, bytes],
                           connect_raw: bytes, rest: bytes, idle: float | None) -> None:
        up_reader, up_writer, received = upstream
        up_tap = MirrorTap(self.mirror, f"{session.client_id} up", session.client_id)
        down_tap = MirrorTap(self.mirror, f"{session.client_id} down", session.client_id)
        up_tap.feed(connect_raw)
        # The CONNACK (and anything after it) goes to the module unchanged.
        session.writer.write(received)
        down_tap.feed(received)
        await session.writer.drain()
        if rest:
            up_writer.write(rest)
            self._count(session, up_tap.feed(rest))
            await up_writer.drain()

        async def module_to_cloud() -> str:
            while True:
                try:
                    data = await asyncio.wait_for(reader.read(65536), idle)
                except asyncio.TimeoutError:
                    return "module keepalive timeout"
                if not data:
                    return "module closed"
                up_writer.write(data)
                self._count(session, up_tap.feed(data))
                await up_writer.drain()

        async def cloud_to_module() -> str:
            while True:
                data = await up_reader.read(65536)
                if not data:
                    return "cloud closed"
                session.writer.write(data)
                down_tap.feed(data)
                await session.writer.drain()

        tasks = [asyncio.create_task(module_to_cloud()), asyncio.create_task(cloud_to_module())]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in done:
                try:
                    session.close(t.result())
                except Exception as err:  # noqa: BLE001
                    session.close(session.close_reason or f"{type(err).__name__}: {err}")
        finally:
            for t in tasks:
                t.cancel()
            up_writer.close()

    def _next_mid(self) -> int:
        self._mid = self._mid % 65535 + 1
        return self._mid

    async def _local(self, session: Session, reader: asyncio.StreamReader, rest: bytes,
                     idle: float | None) -> None:
        writer = session.writer
        decoder = mc.StreamDecoder()
        edge_topic = f"jowoiot/toEdge/{session.client_id}"
        writer.write(mc.build_connack(0))
        await writer.drain()
        retry = asyncio.create_task(self._retry_upstream(session))
        try:
            data = rest
            while True:
                for pkt in decoder.feed(data):
                    _LOGGER.debug("%s local %s %s", session.client_id, pkt.type, pkt.raw[:64].hex())
                    if pkt.type == mc.PUBLISH:
                        topic, qos, mid, payload = mc.parse_publish(pkt.flags, pkt.body)
                        if mirror_allowed(topic, session.client_id):
                            self.mirror.publish(topic, payload)
                        self._count(session, [pkt])
                        if qos == 1 and mid is not None:
                            writer.write(mc.build_puback(mid))
                        now_ms = int(time.time() * 1000)
                        for ack in build_acks(extract_json_objects(payload), now_ms):
                            body = json.dumps(ack, separators=(",", ":")).encode()
                            writer.write(mc.build_publish(edge_topic, body, qos=1, mid=self._next_mid()))
                            self.mirror.publish(edge_topic, body)
                    elif pkt.type == mc.SUBSCRIBE:
                        mid, topics = mc.parse_subscribe(pkt.body)
                        writer.write(mc.build_suback(mid, [min(q, 1) for _, q in topics]))
                    elif pkt.type == mc.PINGREQ:
                        writer.write(mc.PINGRESP_BYTES)
                    elif pkt.type == mc.DISCONNECT:
                        session.close("module disconnected")
                        return
                await writer.drain()
                try:
                    data = await asyncio.wait_for(reader.read(65536), idle)
                except asyncio.TimeoutError:
                    session.close("module keepalive timeout")
                    return
                if not data:
                    session.close(session.close_reason or "module closed")
                    return
        except mc.DesyncError as err:
            session.close(f"stream desynchronised: {err}")
        finally:
            retry.cancel()

    async def _retry_upstream(self, session: Session) -> None:
        while True:
            await asyncio.sleep(self.cfg.retry_interval)
            if self.is_forced(session.ip, session.client_id):
                continue
            conn = await self.cloud_connect(session.connect_raw)
            if conn:
                conn[1].write(mc.DISCONNECT_BYTES)
                try:
                    await asyncio.wait_for(conn[1].drain(), self.cfg.upstream_timeout)
                except (OSError, asyncio.TimeoutError):
                    pass
                conn[1].close()
                _LOGGER.info("Upstream reachable again; closing %s to switch to passthrough", session.client_id)
                session.close("upstream back, switching to passthrough")
                return
