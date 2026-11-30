"""NETP keeper against a fake HF-LPT270 AT responder (UDP on loopback)."""

from __future__ import annotations

import asyncio
import json

import pytest

from app import mqtt_codec as mc
from app.at import AsyncAt, ForbiddenCommand, check_allowed
from app.keeper import Keeper
from app.mirror import Mirror
from app.proxy import Config, Proxy

CLOUD = "MQTT,1883,www.bra-mq.rc-ess.com"
WANTED = "MQTT,1884,192.168.81.200"
CID = "062025121208"


class FakeModule(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.netp = CLOUD
        self.mqid = CID
        self.log: list[str] = []
        self.silent = False
        self.authed: set = set()
        self.transport = None

    def connection_made(self, transport) -> None:
        self.transport = transport

    def datagram_received(self, data, addr) -> None:
        if self.silent:
            return
        msg = data.decode().strip()
        self.log.append(msg)
        reply = None
        if msg == "HF-A11ASSISTHREAD":
            reply = "127.0.0.1,ACCF23000001,HF-LPT270"
        elif msg == "+ok":
            self.authed.add(addr)
        elif msg == "AT+Q":
            self.authed.discard(addr)
        elif addr not in self.authed:
            return
        elif msg == "AT+MQID":
            reply = f"+ok={self.mqid}"
        elif msg == "AT+NETP":
            reply = f"+ok={self.netp}"
        elif msg.startswith("AT+NETP="):
            self.netp = msg[8:]
            reply = "+ok"
        else:
            reply = "+ERR=-1"
        if reply:
            self.transport.sendto((reply + "\r\n\r\n").encode(), addr)

    def writes(self) -> list[str]:
        return [m for m in self.log if "=" in m]


class Clock:
    def __init__(self) -> None:
        self.t = 1_800_000_000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
async def module():
    loop = asyncio.get_running_loop()
    transport, proto = await loop.create_datagram_endpoint(FakeModule, local_addr=("127.0.0.1", 0))
    proto.port = transport.get_extra_info("sockname")[1]
    yield proto
    transport.close()


def make_keeper(module, sessions=None, clock=None, stable=180.0, **kw):
    sess = sessions if sessions is not None else []
    return Keeper(["127.0.0.1"], "192.168.81.200", 1884, lambda: sess, stable=stable,
                  at_port=module.port, at_timeout=0.3, clock=clock or Clock(), **kw)


async def probe_for(k, clock, seconds, step=10.0):
    """Run check() every `step` seconds of fake time for `seconds`."""
    end = clock.t + seconds
    while clock.t < end:
        clock.t += step
        await k.check("127.0.0.1")


async def test_waits_for_consecutive_probes_then_writes(module):
    clock = Clock()
    k = make_keeper(module, clock=clock)
    await k.check("127.0.0.1")
    assert k.state["127.0.0.1"].next_check == clock.t + 10  # fast probing once it answers
    await probe_for(k, clock, 170)
    assert module.writes() == [] and "AT+NETP" not in module.log and "AT+MQID" not in module.log
    await probe_for(k, clock, 10)
    assert module.netp == WANTED
    assert module.writes() == ["AT+NETP=" + WANTED]
    st = k.status()["modules"]["127.0.0.1"]
    assert st["netp"] == WANTED and st["client_id"] == CID and st["last_write"] and st["awaiting_session"]
    await asyncio.sleep(0.05)
    assert module.log[-1] == "AT+Q"
    assert "AT+Z" not in module.log


async def test_one_failed_probe_starts_over(module):
    clock = Clock()
    k = make_keeper(module, clock=clock)
    await k.check("127.0.0.1")
    await probe_for(k, clock, 170)
    module.silent = True
    await probe_for(k, clock, 10)
    assert k.state["127.0.0.1"].next_check == clock.t + 60  # back to the slow loop
    module.silent = False
    clock.t += 60
    await k.check("127.0.0.1")
    await probe_for(k, clock, 170)
    assert module.writes() == []
    await probe_for(k, clock, 10)
    assert module.writes() == ["AT+NETP=" + WANTED]


async def test_slow_gaps_do_not_count_as_stable(module):
    clock = Clock()
    k = make_keeper(module, clock=clock)
    for _ in range(5):  # answers every 60 s for 5 min, but never on consecutive 10 s probes
        await k.check("127.0.0.1")
        clock.t += 60
    assert module.writes() == []


async def test_session_resets_stability(module):
    clock = Clock()
    sessions: list = []
    k = make_keeper(module, sessions=sessions, clock=clock)
    await k.check("127.0.0.1")
    await probe_for(k, clock, 150)
    sessions.append(("127.0.0.1", CID))
    await probe_for(k, clock, 10)
    st = k.state["127.0.0.1"]
    assert st.answering_since is None and st.last_seen_at is None
    sessions.clear()
    await probe_for(k, clock, 180)  # first probe after the session starts the count
    assert module.writes() == []
    await probe_for(k, clock, 10)
    assert len(module.writes()) == 1


async def test_tick_honours_next_check(module):
    clock = Clock()
    k = make_keeper(module, clock=clock, interval=60)
    module.silent = True
    await k.tick()
    n = len(module.log)
    clock.t += 30
    await k.tick()  # not due yet
    assert k.state["127.0.0.1"].next_check == clock.t + 30


async def test_no_write_when_netp_is_right(module):
    module.netp = WANTED
    k = make_keeper(module, stable=0)
    await k.check("127.0.0.1")
    assert module.writes() == [] and "AT+NETP" in module.log


async def test_session_from_same_ip_skips_everything(module):
    k = make_keeper(module, sessions=[("127.0.0.1", CID)], stable=0)
    await k.check("127.0.0.1")
    assert module.log == []
    assert k.status()["modules"]["127.0.0.1"]["client_id"] == CID


async def test_session_by_client_id_via_nat(module):
    sessions: list = []
    k = make_keeper(module, sessions=sessions, stable=0)
    module.netp = WANTED
    await k.check("127.0.0.1")  # learns the client id with AT+MQID
    assert k.state["127.0.0.1"].client_id == CID
    module.netp = CLOUD
    module.log.clear()
    sessions.append(("192.168.81.1", CID))  # arrives through the router's NAT
    await k.check("127.0.0.1")
    assert module.log == [] and module.netp == CLOUD


async def test_mqid_is_asked_once(module):
    k = make_keeper(module, stable=0)
    module.netp = WANTED
    await k.check("127.0.0.1")
    await k.check("127.0.0.1")
    assert module.log.count("AT+MQID") == 1


async def short_session(k, sessions, clock, length):
    sessions.append(("127.0.0.1", CID))
    await k.check("127.0.0.1")
    clock.t += length
    await k.check("127.0.0.1")
    sessions.clear()


async def test_no_session_after_write_restores_and_suspends(module, caplog):
    clock = Clock()
    k = make_keeper(module, clock=clock, stable=0)
    await k.check("127.0.0.1")
    assert module.netp == WANTED
    clock.t += 599
    await k.check("127.0.0.1")
    assert module.netp == WANTED
    clock.t += 1
    await k.check("127.0.0.1")
    assert module.netp == CLOUD and module.writes() == ["AT+NETP=" + WANTED, "AT+NETP=" + CLOUD]
    assert "put back" in caplog.text
    assert k.status()["modules"]["127.0.0.1"]["suspended_until"]
    clock.t += 6 * 3600 - 1
    await k.check("127.0.0.1")
    assert len(module.writes()) == 2
    clock.t += 1
    await k.check("127.0.0.1")
    assert len(module.writes()) == 3


async def test_session_after_write_confirms(module):
    clock = Clock()
    sessions: list = []
    k = make_keeper(module, sessions=sessions, clock=clock, stable=0)
    await k.check("127.0.0.1")
    await short_session(k, sessions, clock, 10)
    clock.t += 600
    await k.check("127.0.0.1")
    assert module.netp == WANTED and len(module.writes()) == 1  # nothing undone


async def test_hourly_limit_resets_only_after_a_long_session(module):
    clock = Clock()
    sessions: list = []
    k = make_keeper(module, sessions=sessions, clock=clock, stable=0)
    for _ in range(3):  # each write confirmed by a short (1 min) session, then NETP falls back again
        module.netp = CLOUD
        clock.t += 600
        await k.check("127.0.0.1")
        await short_session(k, sessions, clock, 60)
    assert len(module.writes()) == 3
    module.netp = CLOUD
    clock.t += 600
    await k.check("127.0.0.1")
    assert len(module.writes()) == 3 and k.state["127.0.0.1"].suspended_until  # 3/hour reached


async def test_long_session_resets_hourly_count(module):
    clock = Clock()
    sessions: list = []
    k = make_keeper(module, sessions=sessions, clock=clock, stable=0)
    for _ in range(2):
        module.netp = CLOUD
        clock.t += 600
        await k.check("127.0.0.1")
        await short_session(k, sessions, clock, 60)
    await short_session(k, sessions, clock, 300)
    for _ in range(2):
        module.netp = CLOUD
        clock.t += 600
        await k.check("127.0.0.1")
        await short_session(k, sessions, clock, 60)
    assert len(module.writes()) == 4 and k.state["127.0.0.1"].suspended_until is None


async def test_daily_cap_of_six(module):
    clock = Clock()
    sessions: list = []
    k = make_keeper(module, sessions=sessions, clock=clock, stable=0)
    for _ in range(8):
        module.netp = CLOUD
        clock.t += 600
        await k.check("127.0.0.1")
        await short_session(k, sessions, clock, 400)  # long sessions: the hourly count never blocks
    assert len(module.writes()) == 6
    assert "daily limit" in k.state["127.0.0.1"].last_error
    clock.t += 86400
    module.netp = CLOUD
    await k.check("127.0.0.1")
    assert len(module.writes()) == 7


@pytest.mark.parametrize("host,port", [("192.168.81.200 x", 1884), ("a,b", 1884), ("", 1884),
                                       ("192.168.81.200", 0), ("192.168.81.200", 70000), ("x" * 64, 1884)])
def test_invalid_target_refused(host, port):
    with pytest.raises(ValueError):
        Keeper(["127.0.0.1"], host, port, lambda: [])


@pytest.mark.parametrize("payload", [b"AT+Z\r", b"AT+SMTLK\r", b"AT+WEBU=a,b\r", b"AT+NETP=TCP,Client,1,x\r",
                                     b"AT+NETP=MQTT,1884,a b\r", b"AT+NETP=MQTT,1884,x\rAT+Z\r", b"AT+MQID",
                                     b"AT+NETP=MQTT,1884,x\r\n", b"AT+NETP=MQTT,1884,x\rjunk",
                                     b"AT+ENTM\r", b"AT+RELD\r", b"AT+WSSSID=x\r"])
def test_allowlist_refuses(payload):
    with pytest.raises(ForbiddenCommand):
        check_allowed(payload)


@pytest.mark.parametrize("payload", [b"HF-A11ASSISTHREAD", b"+ok", b"AT+MQID\r", b"AT+NETP\r", b"AT+Q\r",
                                     b"AT+NETP=MQTT,1884,192.168.81.200\r",
                                     b"AT+NETP=MQTT,1883,www.bra-mq.rc-ess.com\r"])
def test_allowlist_accepts(payload):
    check_allowed(payload)


async def test_client_refuses_before_sending(module):
    async with AsyncAt("127.0.0.1", module.port, 0.3) as at:
        with pytest.raises(ForbiddenCommand):
            await at.command("AT+Z")
        with pytest.raises(ForbiddenCommand):
            await at.command("AT+SMTLK")
    await asyncio.sleep(0.05)
    assert "AT+Z" not in module.log and "AT+SMTLK" not in module.log


async def test_proxy_runs_keeper_and_reports_status(module, broker):
    cfg = Config(listen_host="127.0.0.1", listen_port=0, upstream_host="127.0.0.1", upstream_port=1,
                 upstream_timeout=1, keep_netp=["127.0.0.1"], keep_netp_host="192.168.81.200",
                 keep_netp_interval=0.1, keep_netp_stable=0.2, keep_netp_probe=0.1,
                 at_port=module.port)
    proxy = Proxy(cfg, Mirror("127.0.0.1", broker.port, "u", "p", "t"))
    await proxy.start()
    try:
        wanted = f"MQTT,{proxy.port},192.168.81.200"  # keep_netp_port 0 = the listen port
        async with asyncio.timeout(5):
            while module.netp != wanted:
                await asyncio.sleep(0.05)
        hits = await broker.wait_for(lambda m: m[0] == "rockcore/proxy/status"
                                     and json.loads(m[1]).get("keeper", {}).get("modules", {})
                                     .get("127.0.0.1", {}).get("netp") == wanted)
        assert hits
        # A connected session (the module now on the proxy) stops the AT traffic.
        r, w = await asyncio.open_connection("127.0.0.1", proxy.port)
        w.write(mc.build_connect(CID, "client", "client", 60))
        await r.read(4)
        await asyncio.sleep(0.3)
        n = len(module.log)
        await asyncio.sleep(0.4)
        assert len(module.log) == n
        w.close()
    finally:
        await proxy.stop()


async def test_missing_host_disables_keeper(caplog):
    cfg = Config(listen_host="127.0.0.1", listen_port=0, keep_netp=["127.0.0.1"])
    proxy = Proxy(cfg, Mirror("", 0, "", "", "x"))
    await proxy.start()
    try:
        assert proxy.keeper is None and "keeper disabled" in caplog.text
    finally:
        await proxy.stop()


@pytest.mark.parametrize("kw,msg", [({"keep_netp_host": "bad host"}, "invalid keep_netp host"),
                                    ({"keep_netp_host": "10.0.0.1", "keep_netp_port": -1}, "invalid keep_netp port")])
async def test_invalid_target_disables_keeper_only(caplog, kw, msg):
    cfg = Config(listen_host="127.0.0.1", listen_port=0, keep_netp=["127.0.0.1"], **kw)
    proxy = Proxy(cfg, Mirror("", 0, "", "", "x"))
    await proxy.start()
    try:
        assert proxy.keeper is None and msg in caplog.text and proxy.server is not None
    finally:
        await proxy.stop()


async def test_keep_netp_outside_allowed_ips_is_ignored(caplog):
    cfg = Config(listen_host="127.0.0.1", listen_port=0, keep_netp=["10.0.0.5", "10.0.0.6"],
                 keep_netp_host="10.0.0.1", allowed_ips=["10.0.0.6"])
    proxy = Proxy(cfg, Mirror("", 0, "", "", "x"))
    await proxy.start()
    try:
        assert proxy.keeper.ips == ["10.0.0.6"] and "10.0.0.5 is not in allowed_ips" in caplog.text
    finally:
        await proxy.stop()


def test_config_from_env():
    from app.__main__ import config_from_env
    cfg, _ = config_from_env({"KEEP_NETP": "192.168.81.105, 192.168.81.106", "KEEP_NETP_HOST": "192.168.81.200"})
    assert cfg.keep_netp == ["192.168.81.105", "192.168.81.106"] and cfg.keep_netp_host == "192.168.81.200"
    assert cfg.keep_netp_port == 0 and cfg.keep_netp_interval == 60 and cfg.keep_netp_stable == 180
    assert cfg.keep_netp_probe == 10 and cfg.keep_netp_confirm == 600
    cfg, _ = config_from_env({"KEEP_NETP_PORT": "abc"})
    assert cfg.keep_netp_port == -1
