"""hf_at.py against a fake AT module (UDP) and a fake web UI (HTTP) on loopback."""

from __future__ import annotations

import base64
import http.server
import json
import pathlib
import socket
import sys
import threading
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import hf_at  # noqa: E402


class FakeModule:
    """UDP AT responder with mutable settings; WEBU takes effect on AT+Z.

    Like the real HF-LPT270 (measured 2026-11-30): the restart happens ~0.5 s
    after AT+Z, an AT+Q in between cancels it, and the module is silent while
    it restarts.
    """

    def __init__(self) -> None:
        self.settings = {"VER": "V4.00.04", "MID": "HF-LPT270", "WEBU": "admin,admin",
                         "NETP": "MQTT,1883,www.bra-mq.rc-ess.com", "MQLOGIN": "client,client",
                         "MQID": "062025121208", "MQTOPIC": "jowoiot/toServer/v2/062025121208,jowoiot/toEdge/062025121208"}
        self.active_webu = self.settings["WEBU"]
        self.log: list[str] = []
        self.fail: set = set()      # keys answered with +ERR on query
        self.double: set = set()    # keys answered twice (second one stale)
        self.reboots = 0
        self.pending_reboot: float | None = None
        self.silent_until = 0.0
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.authed: set = set()
        self.stop = False
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self) -> None:
        self.sock.settimeout(0.2)
        while not self.stop:
            now = time.monotonic()
            if self.pending_reboot is not None and now >= self.pending_reboot:
                self.pending_reboot = None
                self.reboots += 1
                self.active_webu = self.settings["WEBU"]
                self.authed.clear()
                self.silent_until = now + 1.5
            try:
                data, addr = self.sock.recvfrom(4096)
            except socket.timeout:
                continue
            if time.monotonic() < self.silent_until:
                continue
            msg = data.decode().strip()
            self.log.append(msg)
            if msg == "HF-A11ASSISTHREAD":
                self.sock.sendto(b"127.0.0.1,ACCF23000001,HF-LPT270", addr)
            elif msg == "+ok":
                self.authed.add(addr)
            elif msg == "AT+Q":
                self.authed.discard(addr)
                self.pending_reboot = None
            elif addr not in self.authed:
                continue
            elif msg == "AT+Z":
                self.pending_reboot = time.monotonic() + 0.5
                self.sock.sendto(b"+ok\r\n\r\n", addr)
            elif msg.startswith("AT+") and "=" in msg:
                key, value = msg[3:].split("=", 1)
                if key in self.settings:
                    self.settings[key] = value
                    self.sock.sendto(b"+ok\r\n\r\n", addr)
                else:
                    self.sock.sendto(b"+ERR=-2\r\n\r\n", addr)
            elif msg.startswith("AT+") and msg[3:] in self.fail:
                self.sock.sendto(b"+ERR=-4\r\n\r\n", addr)
            elif msg.startswith("AT+") and msg[3:] in self.settings:
                self.sock.sendto(f"+ok={self.settings[msg[3:]]}\r\n\r\n".encode(), addr)
                if msg[3:] in self.double:
                    self.sock.sendto(b"+ok=STALE\r\n\r\n", addr)
            else:
                self.sock.sendto(b"+ERR=-1\r\n\r\n", addr)

    def writes(self) -> list[str]:
        return [m for m in self.log if "=" in m]

    def close(self) -> None:
        self.stop = True
        self.thread.join()
        self.sock.close()


@pytest.fixture
def module():
    m = FakeModule()
    yield m
    m.close()


@pytest.fixture
def web(module):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            want = "Basic " + base64.b64encode(module.active_webu.replace(",", ":", 1).encode()).decode()
            ok = self.path == "/status_en.html" and self.headers.get("Authorization") == want
            self.send_response(200 if ok else 401)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()


def run(module, *args):
    return hf_at.main(["--port", str(module.port), "--reboot-wait", "8", *args])


def test_query_is_read_only(module, capsys):
    assert run(module, "query", "127.0.0.1") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["NETP"] == "MQTT,1883,www.bra-mq.rc-ess.com"
    assert out["MQID"] == "062025121208" and out["info"].endswith("HF-LPT270")
    assert module.writes() == []
    deadline = time.monotonic() + 2
    while module.log[-1] != "AT+Q" and time.monotonic() < deadline:
        time.sleep(0.02)
    assert module.log[0] == "HF-A11ASSISTHREAD" and module.log[1] == "+ok" and module.log[-1] == "AT+Q"


def test_discover_filters_jowoiot(module, capsys):
    assert run(module, "discover", "--broadcast", "127.0.0.1", "--timeout", "1") == 0
    found = json.loads(capsys.readouterr().out)
    assert [f["ip"] for f in found] == ["127.0.0.1"] and found[0]["mac"] == "ACCF23000001"
    module.settings["MQTOPIC"] = "other/topic"
    assert run(module, "discover", "--broadcast", "127.0.0.1", "--timeout", "1") == 0
    assert json.loads(capsys.readouterr().out) == []
    assert run(module, "discover", "--broadcast", "127.0.0.1", "--timeout", "1", "--all") == 0
    assert len(json.loads(capsys.readouterr().out)) == 1
    assert module.writes() == []


def test_set_netp_with_rollback_and_revert(module, tmp_path):
    rb = tmp_path / "rollback.json"
    assert run(module, "set-netp", "127.0.0.1", "1884", "192.168.81.200", "--rollback", str(rb)) == 0
    assert module.settings["NETP"] == "MQTT,1884,192.168.81.200"
    assert module.reboots == 0
    saved = json.loads(rb.read_text())["127.0.0.1"]
    assert saved["NETP"] == "MQTT,1883,www.bra-mq.rc-ess.com" and saved["WEBU"] == "admin,admin"
    # A second write must not replace the original entry.
    assert run(module, "set-netp", "127.0.0.1", "1885", "10.0.0.1", "--reboot", "--rollback", str(rb)) == 0
    assert module.reboots == 1
    assert json.loads(rb.read_text())["127.0.0.1"]["NETP"] == "MQTT,1883,www.bra-mq.rc-ess.com"
    assert run(module, "revert", "127.0.0.1", "--rollback", str(rb)) == 0
    assert module.settings["NETP"] == "MQTT,1883,www.bra-mq.rc-ess.com" and module.reboots == 1
    assert run(module, "revert", "127.0.0.1", "--reboot", "--rollback", str(rb)) == 0
    assert module.reboots == 2


def test_revert_unknown_ip(module, tmp_path):
    assert run(module, "revert", "127.0.0.1", "--rollback", str(tmp_path / "none.json")) == 1
    assert module.writes() == []


def test_set_webu_verifies_over_http(module, web, tmp_path):
    rb = tmp_path / "rb.json"
    code = hf_at.main(["--port", str(module.port), "--http-port", str(web), "--reboot-wait", "8",
                       "set-webu", "127.0.0.1", "admin", "joao0123@", "--reboot", "--rollback", str(rb)])
    assert code == 0
    assert module.settings["WEBU"] == "admin,joao0123@" and module.reboots == 1
    assert json.loads(rb.read_text())["127.0.0.1"]["WEBU"] == "admin,admin"
    assert run(module, "revert", "127.0.0.1", "--webu", "--reboot", "--rollback", str(rb)) == 0
    assert module.settings["WEBU"] == "admin,admin"


def test_set_webu_function_default_is_no_reboot():
    import inspect
    assert inspect.signature(hf_at.set_webu).parameters["reboot"].default is False


def test_revert_warns_when_kept(module, tmp_path, capsys):
    rb = tmp_path / "rb.json"
    assert run(module, "set-netp", "127.0.0.1", "1884", "192.168.81.200", "--rollback", str(rb)) == 0
    env = tmp_path / ".env"
    env.write_text("LISTEN_PORT=1884\nKEEP_NETP=192.168.81.105,127.0.0.1\n")
    capsys.readouterr()
    assert run(module, "revert", "127.0.0.1", "--rollback", str(rb), "--env", str(env)) == 0
    err = capsys.readouterr().err
    assert "KEEP_NETP" in err and "point the module back" in err
    env.write_text("KEEP_NETP=192.168.81.105\n")
    assert run(module, "revert", "127.0.0.1", "--rollback", str(rb), "--env", str(env)) == 0
    assert "KEEP_NETP" not in capsys.readouterr().err


def test_revert_reads_system_env(module, tmp_path, capsys, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("KEEP_NETP=127.0.0.1\n")
    monkeypatch.setattr(hf_at, "SYSTEM_ENV", str(env))
    run(module, "revert", "127.0.0.1", "--rollback", str(tmp_path / "none.json"))
    assert "KEEP_NETP" in capsys.readouterr().err


def test_set_webu_no_reboot_then_check(module, web, tmp_path, capsys):
    rb = tmp_path / "rb.json"
    args = ["--port", str(module.port), "--http-port", str(web)]
    assert hf_at.main([*args, "set-webu", "127.0.0.1", "admin", "joao0123@",
                       "--rollback", str(rb)]) == 0
    assert module.settings["WEBU"] == "admin,joao0123@"
    time.sleep(1.0)
    assert module.reboots == 0 and "AT+Z" not in module.log
    assert "next natural restart" in capsys.readouterr().out
    # Not active yet: the module still serves the old password.
    assert hf_at.main([*args, "check-webu", "127.0.0.1", "admin", "joao0123@"]) == 1
    assert hf_at.main([*args, "check-webu", "127.0.0.1", "admin", "admin"]) == 0
    module.active_webu = module.settings["WEBU"]  # the natural restart happened
    assert hf_at.main([*args, "check-webu", "127.0.0.1", "admin", "joao0123@"]) == 0
    assert hf_at.main([*args, "check-webu", "127.0.0.1", "admin", "admin"]) == 1


def test_check_webu_unreachable(tmp_path):
    assert hf_at.main(["--http-port", "1", "check-webu", "127.0.0.1", "admin", "x"]) == 1


def test_backup_only_reads(module, tmp_path):
    rb = tmp_path / "rb.json"
    assert run(module, "backup", "127.0.0.1", "--rollback", str(rb)) == 0
    assert json.loads(rb.read_text())["127.0.0.1"]["NETP"] == "MQTT,1883,www.bra-mq.rc-ess.com"
    assert module.writes() == []
    module.settings["NETP"] = "MQTT,1884,192.168.81.200"
    rb2 = tmp_path / "rb2.json"
    assert run(module, "backup", "127.0.0.1", "--rollback", str(rb2)) == 1
    assert run(module, "backup", "127.0.0.1", "--rollback", str(rb2),
               "--original", "MQTT,1883,www.bra-mq.rc-ess.com") == 0
    assert module.writes() == []


def test_set_netp_reboot_help_warns(capsys):
    with pytest.raises(SystemExit):
        hf_at.main(["set-netp", "--help"])
    assert "registration loop" in capsys.readouterr().out


def test_set_webu_rejects_long_password(module, tmp_path):
    code = hf_at.main(["--port", str(module.port), "set-webu", "127.0.0.1", "admin", "x" * 16,
                       "--rollback", str(tmp_path / "r.json")])
    assert code == 2 and module.writes() == []


def test_set_webu_detects_unverified(module, web, tmp_path, monkeypatch):
    monkeypatch.setattr(hf_at, "http_status", lambda url, u, p: 401)
    code = hf_at.main(["--port", str(module.port), "--http-port", str(web), "--reboot-wait", "4",
                       "set-webu", "127.0.0.1", "admin", "joao0123@", "--reboot", "--rollback", str(tmp_path / "r.json")])
    assert code == 1


def test_stale_reply_is_drained(module, capsys):
    module.double.add("VER")
    with hf_at.AtClient("127.0.0.1", module.port) as at:
        assert at.query("VER") == "V4.00.04"
        time.sleep(0.2)  # let the stale reply land in the socket buffer
        assert at.query("MID") == "HF-LPT270"


def test_malformed_netp_refused(module, tmp_path):
    rb = tmp_path / "rb.json"
    module.settings["NETP"] = "TCP,Client,1883,x"
    assert run(module, "set-netp", "127.0.0.1", "1884", "192.168.81.200", "--rollback", str(rb)) == 1
    assert module.writes() == [] and not rb.exists()


def test_failed_query_blocks_rollback(module, tmp_path):
    rb = tmp_path / "rb.json"
    module.fail.add("MQLOGIN")
    assert run(module, "set-netp", "127.0.0.1", "1884", "192.168.81.200", "--rollback", str(rb)) == 1
    assert module.writes() == [] and not rb.exists()


@pytest.mark.parametrize("netp", ["MQTT,1884,192.168.81.200", "MQTT,1883,192.168.81.200"])
def test_netp_already_on_proxy_needs_original(module, tmp_path, capsys, netp):
    rb = tmp_path / "rb.json"
    module.settings["NETP"] = netp
    assert run(module, "set-netp", "127.0.0.1", "1884", "192.168.81.200", "--rollback", str(rb)) == 1
    assert "--original" in capsys.readouterr().err
    assert module.writes() == [] and not rb.exists()
    assert run(module, "set-netp", "127.0.0.1", "1884", "192.168.81.200", "--rollback", str(rb),
               "--original", "MQTT,1883,www.bra-mq.rc-ess.com") == 0
    assert json.loads(rb.read_text())["127.0.0.1"]["NETP"] == "MQTT,1883,www.bra-mq.rc-ess.com"


def test_unwritable_system_rollback_is_refused(module, tmp_path, monkeypatch, capsys):
    sysfile = tmp_path / "rollback.json"
    sysfile.write_text("{}")
    monkeypatch.setattr(hf_at, "SYSTEM_ROLLBACK", str(sysfile))
    monkeypatch.setattr(hf_at.os, "access", lambda p, m: False)
    monkeypatch.chdir(tmp_path)
    assert run(module, "set-netp", "127.0.0.1", "1884", "192.168.81.200") == 1
    assert "not writable" in capsys.readouterr().err
    assert module.writes() == []
