"""docker/listen-ip.sh and install.sh --uninstall of the listen unit, with stubbed ip/iptables/systemctl."""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
LISTEN = ROOT / "docker" / "listen-ip.sh"

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("git") is None or os.geteuid() != 0,
    reason="needs Linux, git and root (run in the CI container)")

# iptables stub: keeps the nat PREROUTING chain in a file, one rule per line.
IPTABLES = r"""#!/bin/bash
chain="$STUB/prerouting"; touch "$chain"
echo "iptables $*" >> "$STUB/calls"
shift 2  # -t nat
op="$1"; shift 2  # op PREROUTING
if [ "$op" = "-I" ]; then shift; fi  # position
rule="$*"
case "$op" in
  -C) grep -qxF -- "$rule" "$chain" ;;
  -I) { echo "$rule"; cat "$chain"; } > "$chain.new"; mv "$chain.new" "$chain" ;;
  -D) n=$(grep -nxF -- "$rule" "$chain" | head -1 | cut -d: -f1); [ -n "$n" ] && sed -i "${n}d" "$chain" ;;
esac
"""
# ip stub: "ip route show default", "ip -o -4 addr show [dev X]", "ip addr add|del A dev X".
IP = r"""#!/bin/bash
addrs="$STUB/addrs"; touch "$addrs"
echo "ip $*" >> "$STUB/calls"
case "$*" in
  "route show default") echo "default via 192.168.81.1 dev eth0 proto dhcp" ;;
  "-o -4 addr show"*) while read -r a d; do echo "2: $d    inet $a brd x scope global $d"; done < "$addrs" ;;
  "addr add "*) echo "$3 $5" >> "$addrs" ;;
  "addr del "*) grep -vxF "$3 $5" "$addrs" > "$addrs.new"; mv "$addrs.new" "$addrs" ;;
esac
"""


@pytest.fixture
def stub(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (("iptables", IPTABLES), ("ip", IP),
                       ("systemctl", '#!/bin/sh\necho "systemctl $*" >> "$STUB/calls"\n')):
        p = bindir / name
        p.write_text(body)
        p.chmod(0o755)
    (tmp_path / "addrs").write_text("192.168.81.200/24 eth0\n")
    (tmp_path / "prerouting").write_text("-m addrtype --dst-type LOCAL -j DOCKER\n")
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "STUB": str(tmp_path)}
    return tmp_path, env


def listen(env, state, *args):
    return subprocess.run(["bash", str(LISTEN), *args, str(state)], env=env, capture_output=True, text=True,
                          timeout=30)


RULE = "-d 192.168.81.210 -p tcp --dport 1883 -j REDIRECT --to-ports 1884"


def test_up_is_idempotent_and_first(stub):
    tmp, env = stub
    for _ in range(2):
        res = listen(env, tmp / "state", "up", "192.168.81.210", "1884")
        assert res.returncode == 0, res.stderr
    rules = (tmp / "prerouting").read_text().splitlines()
    assert rules[0] == RULE and rules.count(RULE) == 1 and len(rules) == 2
    assert (tmp / "addrs").read_text().splitlines().count("192.168.81.210/32 eth0") == 1
    # Docker re-inserted its jump on top: up puts ours first again.
    (tmp / "prerouting").write_text("-m addrtype --dst-type LOCAL -j DOCKER\n" + RULE + "\n")
    assert listen(env, tmp / "state", "up", "192.168.81.210", "1884").returncode == 0
    assert (tmp / "prerouting").read_text().splitlines()[0] == RULE


def test_down_removes_rule_and_only_our_ip(stub):
    tmp, env = stub
    assert listen(env, tmp / "state", "up", "192.168.81.210", "1884").returncode == 0
    assert listen(env, tmp / "state", "down", "192.168.81.210", "1884").returncode == 0
    assert RULE not in (tmp / "prerouting").read_text()
    assert "192.168.81.210" not in (tmp / "addrs").read_text()
    # An IP the host already had is not removed.
    assert listen(env, tmp / "state", "up", "192.168.81.200", "1884").returncode == 0
    assert listen(env, tmp / "state", "down", "192.168.81.200", "1884").returncode == 0
    assert "192.168.81.200/24 eth0" in (tmp / "addrs").read_text()
    assert "-d 192.168.81.200" not in (tmp / "prerouting").read_text()


def test_down_uses_the_marker_not_the_arguments(stub):
    tmp, env = stub
    assert listen(env, tmp / "state", "up", "192.168.81.210", "1884").returncode == 0
    # --listen-ip changed to .211: "down" with the new value still removes the old IP and rule.
    assert listen(env, tmp / "state", "down", "192.168.81.211", "1885").returncode == 0
    assert RULE not in (tmp / "prerouting").read_text()
    assert "192.168.81.210" not in (tmp / "addrs").read_text()
    assert not (tmp / "state" / "listen-ip-added").exists()


def test_arping_duplicate_refused(stub):
    tmp, env = stub
    arping = tmp / "bin" / "arping"
    arping.write_text('#!/bin/sh\necho "arping $*" >> "$STUB/calls"\nexit 1\n')
    arping.chmod(0o755)
    res = listen(env, tmp / "state", "up", "192.168.81.210", "1884")
    assert res.returncode == 1 and "already used" in res.stderr
    assert "192.168.81.210" not in (tmp / "addrs").read_text() and RULE not in (tmp / "prerouting").read_text()
    arping.write_text('#!/bin/sh\necho "arping $*" >> "$STUB/calls"\nexit 0\n')
    assert listen(env, tmp / "state", "up", "192.168.81.210", "1884").returncode == 0
    assert "arping -D" in (tmp / "calls").read_text()
    # Once the host has the IP, arping is not asked again.
    (tmp / "calls").write_text("")
    assert listen(env, tmp / "state", "up", "192.168.81.210", "1884").returncode == 0
    assert "arping" not in (tmp / "calls").read_text()


def test_bad_arguments(stub):
    tmp, env = stub
    assert listen(env, tmp / "state", "up", "1.2.3.4; reboot", "1884").returncode == 2
    assert listen(env, tmp / "state", "sideways", "1.2.3.4", "1884").returncode == 2


def make_install(tmp, env_text):
    install = tmp / "opt"
    (install / "rockcore-mqtt-proxy").mkdir(parents=True)
    (install / "rockcore-mqtt-proxy" / "config.yaml").write_text("name: x\n")
    (install / "docker").mkdir()
    (install / "docker" / "docker-compose.yml").write_text("services: {}\n")
    shutil.copy(LISTEN, install / "docker" / "listen-ip.sh")
    (install / "docker" / ".env").write_text(env_text)
    (install / "tools").mkdir()
    return install


def source(tmp, env, code, stdin=None):
    """Run bash code after sourcing install.sh with the test's state and unit dirs."""
    prelude = (f'source {ROOT / "install.sh"}\nSTATE_DIR={tmp / "state"}\nROLLBACK_FILE={tmp / "state"}/rollback.json\n'
               f'SYSTEMD_DIR={tmp / "units"}\nINSTALL_DIR={tmp / "opt"}\n')
    (tmp / "units").mkdir(exist_ok=True)
    return subprocess.run(["bash", "-c", prelude + code], env=env, input=stdin, capture_output=True, text=True,
                          timeout=60)


def test_install_listen_ip_units_and_restart_of_old(stub):
    tmp, env = stub
    make_install(tmp, "LISTEN_PORT=1884\n")
    res = source(tmp, env, "LISTEN_IP=192.168.81.210; install_listen_ip")
    assert res.returncode == 0, res.stdout + res.stderr
    unit = (tmp / "units" / "rockcore-proxy-listen.service").read_text()
    assert "Restart=on-failure" in unit and "RestartSec=30" in unit and "PartOf=docker.service" in unit
    timer = (tmp / "units" / "rockcore-proxy-listen.timer").read_text()
    assert "OnUnitActiveSec=5min" in timer and "rockcore-proxy-listen-refresh.service" in timer
    refresh = (tmp / "units" / "rockcore-proxy-listen-refresh.service").read_text()
    assert "listen-ip.sh up 192.168.81.210 1884" in refresh
    assert "LISTEN_IP=192.168.81.210" in (tmp / "opt" / "docker" / ".env").read_text()
    (tmp / "calls").write_text("")
    res = source(tmp, env, "LISTEN_IP=192.168.81.211; install_listen_ip")
    assert res.returncode == 0, res.stdout + res.stderr
    calls = (tmp / "calls").read_text()
    assert calls.index("systemctl stop rockcore-proxy-listen.service") < calls.index("systemctl daemon-reload")
    assert "192.168.81.211" in (tmp / "units" / "rockcore-proxy-listen.service").read_text()


def test_write_env_keeps_previous_keeper_values(stub):
    tmp, env = stub
    make_install(tmp, "KEEP_NETP=192.168.81.105\nKEEP_NETP_HOST=192.168.81.200\nLISTEN_IP=192.168.81.210\n"
                      "ALLOWED_IPS=192.168.81.105\n")
    res = source(tmp, env, "NON_INTERACTIVE=true; ACTION=install; write_env")
    assert res.returncode == 0, res.stdout + res.stderr
    text = (tmp / "opt" / "docker" / ".env").read_text()
    for line in ("KEEP_NETP=192.168.81.105", "KEEP_NETP_HOST=192.168.81.200", "LISTEN_IP=192.168.81.210",
                 "ALLOWED_IPS=192.168.81.105"):
        assert line in text.splitlines()
    # Interactive: answering "n" to KEEP_NETP drops only that one.
    (tmp / "opt" / "docker" / ".env").write_text("KEEP_NETP=192.168.81.105\nALLOWED_IPS=192.168.81.105\n")
    res = source(tmp, env, "NON_INTERACTIVE=false; ACTION=install; write_env",
                 stdin="\n\n\n\nn\ny\n")
    assert res.returncode == 0, res.stdout + res.stderr
    lines = (tmp / "opt" / "docker" / ".env").read_text().splitlines()
    assert "KEEP_NETP=" in lines and "ALLOWED_IPS=192.168.81.105" in lines


def test_setup_keeper_extends_allowed_ips(stub):
    tmp, env = stub
    install = make_install(tmp, "ALLOWED_IPS=192.168.81.1,192.168.81.105\n")
    (install / "tools" / "hf_at.py").write_text("import sys\nsys.exit(0)\n")
    docker = tmp / "bin" / "docker"
    docker.write_text('#!/bin/sh\necho "docker $*" >> "$STUB/calls"\n')
    docker.chmod(0o755)
    res = source(tmp, env, "DOCKER_COMPOSE='docker compose'; KEEP_NETP_FLAG=true; "
                           "DISCOVERED_IPS='192.168.81.105 192.168.81.106'; setup_keeper")
    assert res.returncode == 0, res.stdout + res.stderr
    lines = (install / "docker" / ".env").read_text().splitlines()
    assert "ALLOWED_IPS=192.168.81.1,192.168.81.105,192.168.81.106" in lines
    assert "KEEP_NETP=192.168.81.105,192.168.81.106" in lines


def test_keeper_is_enabled_after_point_modules(stub):
    tmp, env = stub
    code = ("for f in print_header check_root check_prerequisites fetch_repo write_env start_proxy "
            "install_integration discover_modules point_modules setup_keeper install_listen_ip; do "
            "eval \"$f() { echo $f >> $STUB/order; }\"; done; main -y --keep-netp")
    res = source(tmp, env, code)
    assert res.returncode == 0, res.stdout + res.stderr
    order = (tmp / "order").read_text().split()
    assert order.index("point_modules") < order.index("setup_keeper") < order.index("install_listen_ip")


def uninstall_env(tmp, env, revert_ok=True, stop_ok=True):
    install = make_install(tmp, "LISTEN_PORT=1884\nLISTEN_IP=192.168.81.210\nKEEP_NETP=192.168.81.108\n")
    (install / "tools" / "hf_at.py").write_text(
        "import sys\nopen(%r, 'a').write('hf ' + ' '.join(sys.argv[1:]) + '\\n')\nsys.exit(%d)\n"
        % (str(tmp / "calls"), 0 if revert_ok else 1))
    subprocess.run(["git", "init", "-q", str(install)], check=True)
    subprocess.run(["git", "-C", str(install), "remote", "add", "origin", "https://github.com/bobaoapae/ha-rockcore"],
                   check=True)
    state, units = tmp / "state", tmp / "units"
    units.mkdir(exist_ok=True)
    (units / "rockcore-proxy-listen.service").write_text("[Unit]\n")
    (units / "rockcore-proxy-listen.timer").write_text("[Unit]\n")
    state.mkdir(exist_ok=True)
    (state / "rollback.json").write_text('{"192.168.81.108": {"NETP": "MQTT,1883,x"}}')
    assert listen(env, state, "up", "192.168.81.210", "1884").returncode == 0
    docker = tmp / "bin" / "docker"
    docker.write_text('#!/bin/sh\necho "docker $*" >> "$STUB/calls"\n'
                      + ('' if stop_ok else 'case "$*" in *" stop"*) exit 1;; esac\n') + 'exit 0\n')
    docker.chmod(0o755)
    script = tmp / "install.sh"
    script.write_text((ROOT / "install.sh").read_text()
                      .replace('STATE_DIR="/var/lib/rockcore-proxy"', f'STATE_DIR="{state}"')
                      .replace('SYSTEMD_DIR="/etc/systemd/system"', f'SYSTEMD_DIR="{units}"'))
    return install, subprocess.run(["bash", str(script), "--uninstall", "-y", "-d", str(install)], env=env,
                                   stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)


def test_uninstall_failed_revert_keeps_listen_ip(stub):
    tmp, env = stub
    install, res = uninstall_env(tmp, env, revert_ok=False)
    assert res.returncode == 1
    assert (tmp / "units" / "rockcore-proxy-listen.service").exists()
    assert RULE in (tmp / "prerouting").read_text() and install.exists()
    calls = (tmp / "calls").read_text()
    assert "compose start" in calls and "compose down" not in calls


def test_uninstall_stop_failure_changes_nothing(stub):
    tmp, env = stub
    install, res = uninstall_env(tmp, env, stop_ok=False)
    assert res.returncode == 1 and "Could not stop the proxy" in res.stdout
    calls = (tmp / "calls").read_text()
    assert "hf revert" not in calls and "compose down" not in calls
    assert (tmp / "units" / "rockcore-proxy-listen.service").exists() and install.exists()


def test_uninstall_removes_unit_rule_and_ip(stub):
    tmp, env = stub
    install, res = uninstall_env(tmp, env)
    assert res.returncode == 0, res.stdout + res.stderr
    calls = (tmp / "calls").read_text()
    assert "systemctl disable --now rockcore-proxy-listen.service" in calls
    assert "systemctl disable --now rockcore-proxy-listen.timer" in calls
    assert not (tmp / "units" / "rockcore-proxy-listen.service").exists()
    assert RULE not in (tmp / "prerouting").read_text()
    assert "192.168.81.210" not in (tmp / "addrs").read_text()
    # Keeper stopped, then revert, then the listen IP, then compose down.
    assert (calls.index("compose stop") < calls.index("hf revert") < calls.index("systemctl disable")
            < calls.index("compose down"))
    assert not install.exists()
    assert "DNS" in res.stdout and "NAT" in res.stdout and "192.168.81.210" in res.stdout
