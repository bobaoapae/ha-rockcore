"""End-to-end proxy tests with a fake module, cloud and broker."""

import asyncio
import json

from conftest import FakeUpstream, fixture_bytes

from app import mqtt_codec as mc
from app.mirror import Mirror
from app.proxy import Config, Proxy

CID = "062025121208"
CONNECT_RAW = mc.build_connect(CID, "client", "client", 60)
G_MSG = b'{"meta":{"expire":30,"t":18000},"data":[{"k":"g2","v":"869"},{"k":"g7","v":"2500"}]}'
P6_MSG = b'{"meta":{"expire":900,"t":1795989673468},"data":[{"k":"p5","v":0},{"k":"p6","v":809443}]}'


async def make_proxy(broker, upstream_port, **kw):
    cfg = Config(listen_host="127.0.0.1", listen_port=0, upstream_host="127.0.0.1",
                 upstream_port=upstream_port, upstream_timeout=1, **kw)
    mirror = Mirror("127.0.0.1", broker.port, "user1", "joao", "rockcore-mqtt-proxy-test") if broker else Mirror("", 0, "", "", "x")
    proxy = Proxy(cfg, mirror)
    await proxy.start()
    if broker:
        async with asyncio.timeout(5):
            while not mirror.connected:
                await asyncio.sleep(0.01)
    return proxy


async def read_packets(reader, dec, n, timeout=5):
    out = []
    async with asyncio.timeout(timeout):
        while len(out) < n:
            data = await reader.read(65536)
            assert data, "connection closed"
            out += dec.feed(data)
    return out


def closed_port():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def test_local_mode_end_to_end(broker):
    proxy = await make_proxy(broker, closed_port())
    try:
        r, w = await asyncio.open_connection("127.0.0.1", proxy.port)
        dec = mc.StreamDecoder()
        w.write(CONNECT_RAW)
        [connack] = await read_packets(r, dec, 1)
        assert connack.raw == bytes.fromhex("20020000")
        w.write(mc.build_subscribe(1, [(f"jowoiot/toEdge/{CID}", 1)]))
        [suback] = await read_packets(r, dec, 1)
        assert suback.raw == bytes.fromhex("9003000101")
        w.write(mc.build_publish(f"jowoiot/toServer/v2/{CID}", G_MSG, 1, 2))
        pkts = await read_packets(r, dec, 2)
        assert pkts[0].raw == mc.build_puback(2)
        topic, qos, _, payload = mc.parse_publish(pkts[1].flags, pkts[1].body)
        ack = json.loads(payload)
        assert topic == f"jowoiot/toEdge/{CID}" and qos == 1
        assert ack["type"] == "register" and ack["value"] == "2500" and ack["trecv"] == 18000
        assert ack["tsend"] > 1_700_000_000_000 and ack["interval"] == 30
        w.write(mc.build_puback(mc.parse_publish(pkts[1].flags, pkts[1].body)[2]))
        w.write(mc.build_publish(f"jowoiot/toServer/v2/{CID}", P6_MSG, 1, 3) + mc.PINGREQ_BYTES)
        pkts = await read_packets(r, dec, 3)
        assert pkts[0].raw == mc.build_puback(3)
        assert json.loads(mc.parse_publish(pkts[1].flags, pkts[1].body)[3])["value"] == "809443"
        assert pkts[2].raw == mc.PINGRESP_BYTES
        hits = await broker.wait_for(lambda m: m[0] == f"jowoiot/toEdge/{CID}" and b"save" in m[1])
        assert hits[0][2] is False
        assert (f"jowoiot/toServer/v2/{CID}", G_MSG, False) in broker.published
        assert proxy.status()["clients"][CID]["mode"] == "local"
        assert proxy.status()["clients"][CID]["messages"] == 2
        w.write(mc.DISCONNECT_BYTES)
        async with asyncio.timeout(5):
            assert await r.read() == b""
        await broker.wait_for(lambda m: m[0] == "rockcore/proxy/status" and m[2] and b'"clients": {}' in m[1])
        assert any(t == "rockcore/proxy/availability" and p == b"online" and ret for t, p, ret in broker.published)
        assert broker.connects[0]["user"] == "user1"
    finally:
        await proxy.stop()


async def test_passthrough_bytes_identical_and_mirrored(broker, upstream):
    proxy = await make_proxy(broker, upstream.port)
    try:
        up_stream = fixture_bytes("upstream_session.hex")
        down_stream = fixture_bytes("downstream_session.hex")
        r, w = await asyncio.open_connection("127.0.0.1", proxy.port)
        # Odd chunking on purpose.
        for i in range(0, len(up_stream), 37):
            w.write(up_stream[i:i + 37])
            await w.drain()
        async with asyncio.timeout(5):
            while len(upstream.received) < len(up_stream):
                await asyncio.sleep(0.01)
        assert bytes(upstream.received) == up_stream
        assert down_stream[:4] == b"\x20\x02\x00\x00"  # the fake cloud already sent the CONNACK
        down_stream_rest = down_stream[4:]
        for i in range(0, len(down_stream_rest), 5):
            upstream.writers[0].write(down_stream_rest[i:i + 5])
        got = b""
        async with asyncio.timeout(5):
            while len(got) < len(down_stream):
                got += await r.read(65536)
        assert got == down_stream
        ups = [mc.parse_publish(p.flags, p.body) for p in mc.StreamDecoder().feed(up_stream) if p.type == mc.PUBLISH]
        downs = [mc.parse_publish(p.flags, p.body) for p in mc.StreamDecoder().feed(down_stream) if p.type == mc.PUBLISH]
        want = [(t, pl) for t, _, _, pl in ups + downs]
        await broker.wait_for(lambda m: (m[0], m[1]) == want[-1])
        mirrored = [(t, pl) for t, pl, _ in broker.published if t.startswith("jowoiot/")]
        assert sorted(mirrored) == sorted(want)
        assert proxy.status()["clients"]["062025120781"]["mode"] == "passthrough"
        # Cloud closes -> module connection closes too.
        upstream.writers[0].close()
        async with asyncio.timeout(5):
            while await r.read(65536):
                pass
    finally:
        await proxy.stop()


async def test_desync_keeps_relaying(upstream):
    proxy = await make_proxy(None, upstream.port)
    try:
        r, w = await asyncio.open_connection("127.0.0.1", proxy.port)
        junk = CONNECT_RAW + b"\x32\x03\x00\x01a" + b"\x00\x00garbage-not-mqtt" + mc.PINGREQ_BYTES
        w.write(junk)
        async with asyncio.timeout(5):
            while len(upstream.received) < len(junk):
                await asyncio.sleep(0.01)
        assert bytes(upstream.received) == junk
        w.close()
    finally:
        await proxy.stop()


async def test_force_local_command_and_retry(broker, upstream):
    proxy = await make_proxy(broker, upstream.port, retry_interval=0.3)
    try:
        r, w = await asyncio.open_connection("127.0.0.1", proxy.port)
        w.write(CONNECT_RAW)
        async with asyncio.timeout(5):
            while CID not in proxy.sessions:
                await asyncio.sleep(0.01)
        assert proxy.sessions[CID].mode == "passthrough"
        broker.send_command(json.dumps({"force_local": ["127.0.0.1"]}).encode())
        async with asyncio.timeout(5):
            assert await r.read() == b"\x20\x02\x00\x00"  # cloud CONNACK relayed, then closed
            assert await r.read() == b""
        r, w = await asyncio.open_connection("127.0.0.1", proxy.port)
        w.write(CONNECT_RAW)
        assert (await read_packets(r, mc.StreamDecoder(), 1))[0].raw == bytes.fromhex("20020000")
        assert proxy.sessions[CID].mode == "local" and proxy.sessions[CID].forced
        await asyncio.sleep(0.8)  # retry must not kick a forced session
        assert CID in proxy.sessions
        broker.send_command(b'{"force_local": []}')
        async with asyncio.timeout(5):
            assert await r.read() == b""
        assert upstream.connections == 1
    finally:
        await proxy.stop()


async def test_upstream_down_then_back_switches(broker):
    port = closed_port()
    proxy = await make_proxy(broker, port, retry_interval=0.3)
    up = None
    try:
        r, w = await asyncio.open_connection("127.0.0.1", proxy.port)
        w.write(CONNECT_RAW)
        assert (await read_packets(r, mc.StreamDecoder(), 1))[0].raw == bytes.fromhex("20020000")
        assert proxy.status()["upstream"]["last_error"]
        up = FakeUpstream()
        await up.start(port)
        async with asyncio.timeout(5):
            assert await r.read() == b""
        r, w = await asyncio.open_connection("127.0.0.1", proxy.port)
        w.write(CONNECT_RAW)
        async with asyncio.timeout(5):
            while CID not in proxy.sessions or proxy.sessions[CID].mode != "passthrough":
                await asyncio.sleep(0.01)
        broker.send_command(json.dumps({"close": CID}).encode())
        async with asyncio.timeout(5):
            assert await r.read() == b"\x20\x02\x00\x00"
            assert await r.read() == b""
    finally:
        if up:
            await up.close()
        await proxy.stop()


async def test_non_connect_first_packet_closed(broker):
    proxy = await make_proxy(broker, closed_port())
    try:
        r, w = await asyncio.open_connection("127.0.0.1", proxy.port)
        w.write(mc.PINGREQ_BYTES)
        async with asyncio.timeout(5):
            assert await r.read() == b""
    finally:
        await proxy.stop()


def test_config_from_env():
    from app.__main__ import config_from_env
    cfg, m = config_from_env({"FORCE_LOCAL": "192.168.81.108, 062025121208", "MQTT_HOST": "h", "MQTT_PORT": ""})
    assert cfg.force_local == ["192.168.81.108", "062025121208"] and cfg.listen_port == 1884
    assert m == {"host": "h", "port": 1883, "user": "", "password": ""}


async def connect_from(proxy, src="127.0.0.1"):
    r, w = await asyncio.open_connection("127.0.0.1", proxy.port, local_addr=(src, 0))
    w.write(CONNECT_RAW)
    return r, w


async def test_only_own_topics_are_mirrored_local(broker):
    proxy = await make_proxy(broker, closed_port())
    try:
        r, w = await connect_from(proxy)
        dec = mc.StreamDecoder()
        await read_packets(r, dec, 1)
        for i, topic in enumerate(["jowoiot/toServer/v2/062025120781", "x/#", "rockcore/proxy/status"], 10):
            w.write(mc.build_publish(topic, b"{}", 1, i))
        w.write(mc.build_publish(f"jowoiot/toServer/v2/{CID}", b"{}", 1, 20))
        pkts = await read_packets(r, dec, 4)
        assert [p.raw for p in pkts] == [mc.build_puback(m) for m in (10, 11, 12, 20)]
        await broker.wait_for(lambda m: m[0] == f"jowoiot/toServer/v2/{CID}")
        assert not [m for m in broker.published if m[0] in ("jowoiot/toServer/v2/062025120781", "x/#")]
        assert not [m for m in broker.published if m[0] == "rockcore/proxy/status" and m[1] == b"{}"]
    finally:
        await proxy.stop()


async def test_only_own_topics_are_mirrored_passthrough(broker, upstream):
    proxy = await make_proxy(broker, upstream.port)
    try:
        r, w = await connect_from(proxy)
        await read_packets(r, mc.StreamDecoder(), 1)
        foreign = mc.build_publish("jowoiot/toServer/v2/OTHER", b"a", 1, 5)
        own = mc.build_publish(f"jowoiot/toServer/v2/{CID}", b"b", 1, 6)
        down_foreign = mc.build_publish("jowoiot/toEdge/OTHER", b"c", 1, 7)
        down_own = mc.build_publish(f"jowoiot/toEdge/{CID}", b"d", 1, 8)
        w.write(foreign + own)
        upstream.writers[0].write(down_foreign + down_own)
        await broker.wait_for(lambda m: m[1] == b"d")
        await broker.wait_for(lambda m: m[1] == b"b")
        async with asyncio.timeout(5):
            while not bytes(upstream.received).endswith(own):
                await asyncio.sleep(0.01)
        assert bytes(upstream.received) == CONNECT_RAW + foreign + own
        got = await read_packets(r, mc.StreamDecoder(), 2)
        assert [p.raw for p in got] == [down_foreign, down_own]
        assert not [m for m in broker.published if "OTHER" in m[0]]
    finally:
        await proxy.stop()


async def test_allowed_ips_refuses_others(broker):
    proxy = await make_proxy(broker, closed_port(), allowed_ips=["10.9.9.9"])
    try:
        r, w = await connect_from(proxy)
        async with asyncio.timeout(5):
            assert await r.read() == b""
        assert CID not in proxy.sessions
    finally:
        await proxy.stop()


async def test_same_client_id_other_ip_is_refused(broker):
    proxy = await make_proxy(broker, closed_port())
    try:
        r1, w1 = await connect_from(proxy, "127.0.0.1")
        await read_packets(r1, mc.StreamDecoder(), 1)
        r2, w2 = await connect_from(proxy, "127.0.0.2")
        async with asyncio.timeout(5):
            assert await r2.read() == b""
        assert proxy.sessions[CID].ip == "127.0.0.1"
        r3, w3 = await connect_from(proxy, "127.0.0.1")  # same IP replaces
        await read_packets(r3, mc.StreamDecoder(), 1)
        async with asyncio.timeout(5):
            assert await r1.read() == b""
    finally:
        await proxy.stop()


async def test_same_client_id_allowed_ip_replaces(broker):
    proxy = await make_proxy(broker, closed_port(), allowed_ips=["127.0.0.1", "127.0.0.2"])
    try:
        r1, w1 = await connect_from(proxy, "127.0.0.1")
        await read_packets(r1, mc.StreamDecoder(), 1)
        r2, w2 = await connect_from(proxy, "127.0.0.2")
        await read_packets(r2, mc.StreamDecoder(), 1)
        async with asyncio.timeout(5):
            assert await r1.read() == b""
        assert proxy.sessions[CID].ip == "127.0.0.2"
    finally:
        await proxy.stop()


async def test_cloud_without_connack_falls_back_to_local(broker):
    for connack in (None, b"\x20\x02\x00\x05"):
        up = FakeUpstream(connack=connack)
        port = await up.start()
        proxy = await make_proxy(broker, port)
        try:
            r, w = await connect_from(proxy)
            [pkt] = await read_packets(r, mc.StreamDecoder(), 1, timeout=5)
            assert pkt.raw == bytes.fromhex("20020000")
            assert proxy.sessions[CID].mode == "local"
            assert proxy.status()["upstream"]["last_error"]
            # The cloud got the module's CONNECT and nothing else.
            assert bytes(up.per_connection[0]) == CONNECT_RAW
        finally:
            await proxy.stop()
            await up.close()


async def test_retry_does_real_connect_then_disconnect(broker):
    up = FakeUpstream(connack=None)
    port = await up.start()
    proxy = await make_proxy(broker, port, retry_interval=0.3)
    try:
        r, w = await connect_from(proxy)
        await read_packets(r, mc.StreamDecoder(), 1)
        await asyncio.sleep(0.8)  # retries fail: no CONNACK, session stays local
        assert proxy.sessions[CID].mode == "local"
        up.connack = b"\x20\x02\x00\x00"
        async with asyncio.timeout(5):
            assert await r.read() == b""
        async with asyncio.timeout(5):
            while not any(bytes(c) == CONNECT_RAW + mc.DISCONNECT_BYTES for c in up.per_connection):
                await asyncio.sleep(0.02)
    finally:
        await proxy.stop()
        await up.close()


def test_tap_survives_short_publish():
    from app.proxy import MirrorTap

    class M:
        published = []

        def publish(self, *a, **k):
            self.published.append(a)

    tap = MirrorTap(M(), "t", CID)
    assert tap.feed(b"\x32\x03\x00\x01a") == []
    assert tap.decoder is None
    assert tap.feed(mc.build_publish(f"jowoiot/toServer/v2/{CID}", b"x")) == []
    assert M.published == []


async def test_mirror_drops_stale_and_pops_before_write(broker, monkeypatch):
    import app.mirror as mm
    mirror = Mirror("127.0.0.1", broker.port, "", "", "t")
    clock = [1000.0]
    monkeypatch.setattr(mm.time, "monotonic", lambda: clock[0])
    mirror.publish("jowoiot/old", b"old")
    clock[0] += 121
    mirror.publish("jowoiot/new", b"new")
    mirror.start()
    try:
        await broker.wait_for(lambda m: m[0] == "jowoiot/new")
        assert not [m for m in broker.published if m[0] == "jowoiot/old"]
    finally:
        await mirror.stop()

    class BadWriter:
        def write(self, data):
            raise ConnectionError("boom")

    m2 = Mirror("h", 1, "", "", "t")
    m2.publish("a", b"1")
    try:
        await m2._sender(BadWriter())
    except ConnectionError:
        pass
    assert len(m2.queue) == 0  # at most once: never resent after a failed write


def test_allowed_ips_env():
    from app.__main__ import config_from_env
    cfg, _ = config_from_env({"ALLOWED_IPS": "192.168.81.105,192.168.81.108"})
    assert cfg.allowed_ips == ["192.168.81.105", "192.168.81.108"]
