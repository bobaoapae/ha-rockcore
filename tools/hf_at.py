#!/usr/bin/env python3
"""Query and configure HF-LPT270 Wi-Fi modules (Rockcore micro-inverters) over the AT/UDP channel.

Protocol (UDP 48899, unicast): send "HF-A11ASSISTHREAD" -> reply "ip,mac,model";
send "+ok"; then "AT+XXX\r" commands (reply "+ok=..." or "+ERR=..."); end with "AT+Q\r".

Only set-webu, set-netp and revert write to the module (backup only records its
values). Every write first stores the
original values in a rollback file; an existing entry for an IP is never replaced.

Standard library only; Python 3.9+.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

DEFAULT_PORT = int(os.environ.get("HF_AT_PORT", "48899"))
HANDSHAKE = b"HF-A11ASSISTHREAD"
QUERY_KEYS = ["VER", "MID", "WEBU", "NETP", "MQLOGIN", "MQID", "MQTOPIC"]
ROLLBACK_KEYS = ["VER", "WEBU", "NETP", "MQLOGIN", "MQID", "MQTOPIC"]
SYSTEM_ROLLBACK = "/var/lib/rockcore-proxy/rollback.json"
SYSTEM_ENV = "/opt/rockcore-proxy/docker/.env"
PROXY_PORT = 1884
NETP_RE = re.compile(r"^MQTT,\d+,\S+$")


class AtError(RuntimeError):
    """The module did not answer or refused a command."""


class AtClient:
    """One AT session with one module."""

    def __init__(self, ip: str, port: int = DEFAULT_PORT, timeout: float = 2.0) -> None:
        self.ip, self.port, self.timeout = ip, port, timeout
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.settimeout(timeout)
        self.info = ""

    def _recv(self) -> str:
        try:
            data, _ = self.sock.recvfrom(4096)
        except socket.timeout as err:
            raise AtError(f"{self.ip}: no reply") from err
        return data.decode(errors="replace")

    def handshake(self) -> str:
        """Enter AT mode; returns "ip,mac,model"."""
        self.sock.sendto(HANDSHAKE, (self.ip, self.port))
        self.info = self._recv().strip()
        self.sock.sendto(b"+ok", (self.ip, self.port))
        return self.info

    def _drain(self) -> None:
        """Discard late replies so they cannot be taken as this command's answer."""
        self.sock.setblocking(False)
        try:
            while True:
                self.sock.recvfrom(4096)
        except (BlockingIOError, OSError):
            pass
        finally:
            self.sock.settimeout(self.timeout)

    def command(self, cmd: str) -> str:
        """Send "AT+..." and return the value after "+ok=" (or "" for a bare +ok)."""
        self._drain()
        self.sock.sendto((cmd + "\r").encode(), (self.ip, self.port))
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            reply = self._recv().strip()
            if reply.startswith("+ok"):
                return reply[4:] if reply.startswith("+ok=") else ""
            if reply.startswith("+ERR"):
                raise AtError(f"{self.ip}: {cmd} -> {reply}")
        raise AtError(f"{self.ip}: {cmd}: no +ok")

    def query(self, key: str) -> str:
        assert "=" not in key
        return self.command("AT+" + key)

    def reboot(self) -> None:
        """Send AT+Z; the module may restart before it answers.

        The session is then left without AT+Q: measured on 2026-11-30, an AT+Q
        sent right after AT+Z cancels the restart, and a new WEBU or NETP only
        applies after one. Callers confirm the restart with wait_down().
        """
        self._rebooting = True
        try:
            self.command("AT+Z")
        except AtError:
            pass

    def close(self) -> None:
        if not getattr(self, "_rebooting", False):
            try:
                self.sock.sendto(b"AT+Q\r", (self.ip, self.port))
            except OSError:
                pass
        self.sock.close()

    def __enter__(self) -> "AtClient":
        self.handshake()
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def query_all(ip: str, port: int, keys: list[str] = QUERY_KEYS) -> dict:
    with AtClient(ip, port) as at:
        out = {"ip": ip, "info": at.info}
        for key in keys:
            try:
                out[key] = at.query(key)
            except AtError as err:
                out[key] = None
                out.setdefault("errors", []).append(str(err))
        return out


def discover(broadcast: str, port: int, timeout: float, show_all: bool) -> list[dict]:
    """Broadcast the handshake and return the modules that answer."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.settimeout(0.3)
    sock.sendto(HANDSHAKE, (broadcast, port))
    found: dict[str, str] = {}
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            data, addr = sock.recvfrom(4096)
        except socket.timeout:
            continue
        text = data.decode(errors="replace").strip()
        if text.count(",") >= 2:
            found[addr[0]] = text
    sock.close()
    out = []
    for ip in sorted(found, key=lambda a: tuple(int(x) for x in a.split(".") if x.isdigit())):
        _, mac, model = (found[ip].split(",") + ["", ""])[:3]
        entry = {"ip": ip, "mac": mac, "model": model, "MQTOPIC": None}
        try:
            with AtClient(ip, port) as at:
                entry["MQTOPIC"] = at.query("MQTOPIC")
        except AtError as err:
            entry["error"] = str(err)
        if show_all or "jowoiot/" in (entry["MQTOPIC"] or ""):
            out.append(entry)
    return out


# ----------------------------------------------------------------- rollback
def default_rollback_path() -> str:
    """System file when usable; ./rollback.json only when the system one does not exist."""
    if os.path.exists(SYSTEM_ROLLBACK):
        if not os.access(SYSTEM_ROLLBACK, os.W_OK):
            raise AtError(f"{SYSTEM_ROLLBACK} exists but is not writable (run as root or pass --rollback)")
        return SYSTEM_ROLLBACK
    parent = os.path.dirname(SYSTEM_ROLLBACK)
    if os.path.isdir(parent) and os.access(parent, os.W_OK):
        return SYSTEM_ROLLBACK
    return os.path.abspath("rollback.json")


def load_rollback(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def points_at_proxy(netp: str, host: str | None) -> bool:
    _, port, target = netp.split(",", 2)
    return port == str(PROXY_PORT) or (host is not None and target == host)


def save_original(path: str, ip: str, values: dict, proxy_host: str | None = None,
                  original_netp: str | None = None) -> dict:
    """Store the module's original values unless the IP is already in the file.

    Refuses when any query failed, when NETP is malformed, or when NETP already
    points at the proxy (that would make the proxy the "original"); in the last
    case the caller passes the real original with --original.
    """
    data = load_rollback(path)
    if ip in data:
        return data[ip]
    if values.get("errors"):
        raise AtError(f"{ip}: some queries failed, refusing to write: {'; '.join(values['errors'])}")
    netp = original_netp or values.get("NETP") or ""
    if not NETP_RE.match(netp):
        raise AtError(f"{ip}: NETP {netp!r} is not MQTT,<port>,<host>; refusing to write")
    if original_netp is None and points_at_proxy(netp, proxy_host):
        raise AtError(
            f"{ip}: NETP {netp!r} already points at the proxy and there is no rollback entry for it. "
            'Pass the real original explicitly, e.g. --original "MQTT,1883,www.bra-mq.rc-ess.com"')
    entry = {"saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    entry.update({k: values.get(k) for k in ROLLBACK_KEYS})
    entry["NETP"] = netp
    data[ip] = entry
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
    os.replace(tmp, path)
    return entry


# -------------------------------------------------------------------- writes
def wait_down(ip: str, port: int, deadline_s: float = 20.0) -> bool:
    """Return True once the module stops answering the handshake (it is restarting)."""
    deadline = time.monotonic() + deadline_s
    while time.monotonic() < deadline:
        at = AtClient(ip, port, timeout=1.0)
        try:
            at.handshake()
        except (AtError, OSError):
            return True
        finally:
            at._rebooting = True  # never send AT+Q while probing
            at.close()
        time.sleep(0.5)
    return False


def confirm_restart(ip: str, port: int, reboot_wait: float) -> bool:
    """AT+Z was sent: require the module to go away and come back."""
    if not wait_down(ip, port, min(20.0, reboot_wait)):
        print(f"{ip}: module did not restart after AT+Z", file=sys.stderr)
        return False
    if not wait_back(ip, port, reboot_wait):
        print(f"{ip}: module did not come back within {reboot_wait:.0f} s", file=sys.stderr)
        return False
    return True


def wait_back(ip: str, port: int, deadline_s: float) -> bool:
    """Re-try the handshake until the module answers or the deadline passes."""
    deadline = time.monotonic() + deadline_s
    time.sleep(min(3.0, deadline_s / 4))
    while time.monotonic() < deadline:
        at = AtClient(ip, port, timeout=1.5)
        try:
            at.handshake()
            return True
        except (AtError, OSError):
            time.sleep(1)
        finally:
            at.close()
    return False


def http_status(url: str, user: str, password: str) -> int:
    req = urllib.request.Request(url)
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    req.add_header("Authorization", "Basic " + token)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status
    except urllib.error.HTTPError as err:
        return err.code
    except (urllib.error.URLError, OSError):
        return 0


def status_url(ip: str, http_port: int) -> str:
    return f"http://{ip}:{http_port}/status_en.html" if http_port != 80 else f"http://{ip}/status_en.html"


def check_webu(ip: str, user: str, password: str, http_port: int) -> int:
    """Read-only: 0 when the web UI accepts user/password (200), 1 otherwise."""
    code = http_status(status_url(ip, http_port), user, password)
    if code == 200:
        print(f"{ip}: web UI accepts these credentials (HTTP 200)")
        return 0
    if code == 401:
        print(f"{ip}: web UI refuses these credentials (HTTP 401); a WEBU written without --reboot "
              "only applies after the module restarts", file=sys.stderr)
        return 1
    print(f"{ip}: web UI unreachable or unexpected answer (HTTP {code})", file=sys.stderr)
    return 1


def set_webu(ip: str, user: str, password: str, port: int, http_port: int, rollback: str,
             reboot_wait: float, original_netp: str | None = None, reboot: bool = False) -> int:
    if not user or not password or len(user) > 15 or len(password) > 15 or "," in user + password:
        print("user and password must be 1-15 characters without commas", file=sys.stderr)
        return 2
    original = query_all(ip, port)
    entry = save_original(rollback, ip, original, None, original_netp)
    old_user, _, old_pw = (original.get("WEBU") or "admin,admin").partition(",")
    with AtClient(ip, port) as at:
        at.command(f"AT+WEBU={user},{password}")
        if not reboot:
            print(f"{ip}: WEBU written without a restart (rollback in {rollback}); it applies on the next "
                  f"natural restart (the module powers down with the panels every evening). "
                  f"Check later with: hf_at.py check-webu {ip} {user} <password>")
            return 0
        at.reboot()
    print(f"{ip}: WEBU written, module rebooting (rollback in {rollback}, saved {entry['saved_at']})")
    if not confirm_restart(ip, port, reboot_wait):
        return 1
    url = status_url(ip, http_port)
    deadline = time.monotonic() + reboot_wait
    new = old = 0
    while time.monotonic() < deadline:
        new = http_status(url, user, password)
        old = http_status(url, old_user, old_pw) if (old_user, old_pw) != (user, password) else 401
        if new == 200 and old == 401:
            print(f"{ip}: verified (new password 200, old password 401)")
            return 0
        time.sleep(2)
    print(f"{ip}: verification failed (new password HTTP {new}, old password HTTP {old})", file=sys.stderr)
    return 1


def set_netp(ip: str, mqtt_port: int, host: str, port: int, rollback: str, reboot: bool,
             original_netp: str | None = None, reboot_wait: float = 120.0) -> int:
    original = query_all(ip, port)
    save_original(rollback, ip, original, host, original_netp)
    wanted = f"MQTT,{mqtt_port},{host}"
    with AtClient(ip, port) as at:
        at.command(f"AT+NETP={wanted}")
        now = at.query("NETP")
        if now != wanted:
            print(f"{ip}: NETP is {now!r}, expected {wanted!r}", file=sys.stderr)
            return 1
        print(f"{ip}: NETP {original.get('NETP')!r} -> {now!r}")
        if reboot:
            at.reboot()
            print(f"{ip}: reboot requested")
    if reboot and not confirm_restart(ip, port, reboot_wait):
        return 1
    return 0


def backup(ip: str, port: int, rollback: str, original_netp: str | None = None) -> int:
    """Record the module's values in the rollback file without writing to the module."""
    entry = save_original(rollback, ip, query_all(ip, port), None, original_netp)
    print(f"{ip}: rollback entry in {rollback} (saved {entry['saved_at']}, NETP {entry['NETP']!r})")
    return 0


def keep_netp_ips(env_file: str | None) -> list[str]:
    """KEEP_NETP from the proxy's .env (--env, or the installer's file when it exists)."""
    path = env_file or (SYSTEM_ENV if os.path.exists(SYSTEM_ENV) else None)
    if not path:
        return []
    try:
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return []
    value = ""
    for line in lines:
        if line.startswith("KEEP_NETP="):
            value = line.split("=", 1)[1].strip().strip('"').strip("'")
    return [x.strip() for x in value.replace(";", ",").split(",") if x.strip()]


def warn_if_kept(ip: str, env_file: str | None) -> None:
    if ip in keep_netp_ips(env_file):
        print(f"WARNING: {ip} is in KEEP_NETP of the proxy's .env: while the proxy runs, its NETP keeper "
              f"will point the module back at the proxy. Remove {ip} from KEEP_NETP (and restart the proxy) "
              f"before reverting, or stop the proxy.", file=sys.stderr)


def revert(ip: str, port: int, rollback: str, webu: bool, reboot_wait: float = 120.0,
           reboot: bool = False, env_file: str | None = None) -> int:
    warn_if_kept(ip, env_file)
    entry = load_rollback(rollback).get(ip)
    if not entry:
        print(f"{ip}: not in {rollback}", file=sys.stderr)
        return 1
    with AtClient(ip, port) as at:
        at.command("AT+NETP=" + entry["NETP"])
        if webu and entry.get("WEBU"):
            at.command("AT+WEBU=" + entry["WEBU"])
        now = at.query("NETP")
        if now != entry["NETP"]:
            print(f"{ip}: NETP is {now!r} after revert, expected {entry['NETP']!r}", file=sys.stderr)
            return 1
        if reboot:
            at.reboot()
    print(f"{ip}: restored NETP {entry['NETP']!r}" + (" and WEBU" if webu else "")
          + (", rebooting" if reboot else " (live; WEBU applies on the next natural restart)" if webu
             else " (live, the module reconnects at once)"))
    return 0 if not reboot or confirm_restart(ip, port, reboot_wait) else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=DEFAULT_PORT, help=argparse.SUPPRESS)
    ap.add_argument("--http-port", type=int, default=80, help=argparse.SUPPRESS)
    ap.add_argument("--reboot-wait", type=float, default=120.0, help=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("discover", help="find modules by UDP broadcast")
    d.add_argument("--broadcast", default="192.168.81.255")
    d.add_argument("--timeout", type=float, default=3.0)
    d.add_argument("--all", action="store_true", help="also list modules without a jowoiot/ topic")
    q = sub.add_parser("query", help="read the module settings (read-only)")
    q.add_argument("ip")
    w = sub.add_parser("set-webu", help="change the web UI user/password (applies on the next restart)")
    w.add_argument("ip")
    w.add_argument("user")
    w.add_argument("password")
    w.add_argument("--reboot", action="store_true",
                   help="also restart the module (AT+Z) and verify over HTTP. Not recommended: a restart of the "
                        "Wi-Fi module alone leaves the inverter re-registering for 5-30 min and may restore NETP. "
                        "Without it WEBU applies on the next natural restart (every evening); check it with check-webu")
    w.add_argument("--no-reboot", action="store_true", help=argparse.SUPPRESS)  # kept for compatibility
    c = sub.add_parser("check-webu", help="read-only: does the web UI accept user/password (200) or not (401)")
    c.add_argument("ip")
    c.add_argument("user")
    c.add_argument("password")
    n = sub.add_parser("set-netp", help="point the module MQTT connection to host:port")
    n.add_argument("ip")
    n.add_argument("mqtt_port", type=int)
    n.add_argument("host")
    n.add_argument("--reboot", action="store_true",
                   help="also send AT+Z. Not recommended: the new NETP already applies live, and restarting "
                        "only the Wi-Fi module leaves the inverter in a registration loop (no readings for "
                        "5-30 min) and its microcontroller may rewrite NETP back to the cloud")
    r = sub.add_parser("revert", help="restore NETP (and optionally WEBU) from the rollback file")
    r.add_argument("ip")
    r.add_argument("--webu", action="store_true")
    r.add_argument("--env", default=None,
                   help=f"proxy .env to check KEEP_NETP in (default {SYSTEM_ENV} when it exists)")
    r.add_argument("--reboot", action="store_true",
                   help="also send AT+Z (not recommended, see set-netp --help)")
    b = sub.add_parser("backup", help="record the module values in the rollback file (no write to the module)")
    b.add_argument("ip")
    for p in (w, n, r, b):
        p.add_argument("--rollback", default=None)
    for p in (w, n, b):
        p.add_argument("--original", default=None,
                       help='original NETP to record when the module already points at the proxy')
    args = ap.parse_args(argv)
    try:
        rollback = ""
        if args.cmd in ("set-webu", "set-netp", "revert", "backup"):
            rollback = args.rollback or default_rollback_path()
        if args.cmd == "discover":
            print(json.dumps(discover(args.broadcast, args.port, args.timeout, args.all), indent=2))
            return 0
        if args.cmd == "query":
            print(json.dumps(query_all(args.ip, args.port), indent=2))
            return 0
        if args.cmd == "check-webu":
            return check_webu(args.ip, args.user, args.password, args.http_port)
        if args.cmd == "backup":
            return backup(args.ip, args.port, rollback, args.original)
        if args.cmd == "set-webu":
            return set_webu(args.ip, args.user, args.password, args.port, args.http_port, rollback,
                            args.reboot_wait, args.original, args.reboot and not args.no_reboot)
        if args.cmd == "set-netp":
            return set_netp(args.ip, args.mqtt_port, args.host, args.port, rollback, args.reboot,
                            args.original, args.reboot_wait)
        return revert(args.ip, args.port, rollback, args.webu, args.reboot_wait, args.reboot, args.env)
    except AtError as err:
        print(str(err), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
