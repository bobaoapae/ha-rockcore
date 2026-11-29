"""install.sh --uninstall with stubbed docker and hf_at.py (Linux only)."""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

INSTALL_SH = pathlib.Path(__file__).resolve().parents[2] / "install.sh"

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("git") is None or os.geteuid() != 0,
    reason="needs Linux, git and root (run in the CI container)")


def make_env(tmp_path, revert_ok=True, remote="https://github.com/bobaoapae/ha-rockcore"):
    install = tmp_path / "opt"
    (install / "rockcore-mqtt-proxy").mkdir(parents=True)
    (install / "rockcore-mqtt-proxy" / "config.yaml").write_text("name: x\n")
    (install / "docker").mkdir()
    (install / "docker" / "docker-compose.yml").write_text("services: {}\n")
    (install / "tools").mkdir()
    (install / "tools" / "hf_at.py").write_text(
        "import sys\nopen(%r, 'a').write(' '.join(sys.argv[1:]) + '\\n')\nsys.exit(%d)\n"
        % (str(tmp_path / "hf.log"), 0 if revert_ok else 1))
    subprocess.run(["git", "init", "-q", str(install)], check=True)
    subprocess.run(["git", "-C", str(install), "remote", "add", "origin", remote], check=True)
    state = tmp_path / "state"
    state.mkdir()
    (state / "rollback.json").write_text(json.dumps({"192.168.81.108": {"NETP": "MQTT,1883,x"}}))
    bindir = tmp_path / "bin"
    bindir.mkdir()
    docker = bindir / "docker"
    docker.write_text("#!/bin/sh\necho \"$*\" >> %s\nexit 0\n" % (tmp_path / "docker.log"))
    docker.chmod(0o755)
    script = tmp_path / "install.sh"
    script.write_text(INSTALL_SH.read_text().replace(
        'STATE_DIR="/var/lib/rockcore-proxy"', f'STATE_DIR="{state}"'))
    return install, script, {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}"}


def run(script, install, env, *extra):
    return subprocess.run(["bash", str(script), "--uninstall", "-d", str(install), *extra],
                          env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)


def docker_log(tmp_path):
    p = tmp_path / "docker.log"
    return p.read_text() if p.exists() else ""


def test_yes_uninstalls_without_prompt(tmp_path):
    install, script, env = make_env(tmp_path)
    res = run(script, install, env, "-y")
    assert res.returncode == 0, res.stdout + res.stderr
    assert not install.exists()
    assert "compose down" in docker_log(tmp_path)
    assert "revert 192.168.81.108" in (tmp_path / "hf.log").read_text()


def test_failed_revert_keeps_proxy(tmp_path):
    install, script, env = make_env(tmp_path, revert_ok=False)
    res = run(script, install, env, "-y")
    assert res.returncode == 1
    assert install.exists() and "down" not in docker_log(tmp_path)


def test_failed_revert_with_force(tmp_path):
    install, script, env = make_env(tmp_path, revert_ok=False)
    res = run(script, install, env, "-y", "--force")
    assert res.returncode == 0, res.stdout + res.stderr
    assert not install.exists()


def test_foreign_dir_is_not_removed(tmp_path):
    install, script, env = make_env(tmp_path, remote="https://github.com/someone/else")
    res = run(script, install, env, "-y")
    assert res.returncode == 1
    assert install.exists() and not (tmp_path / "hf.log").exists()
