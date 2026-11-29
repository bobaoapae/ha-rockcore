"""Entry point: python -m app (configuration from environment variables)."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket

from . import __version__
from .mirror import Mirror
from .proxy import Config, Proxy


def _list(value: str) -> list[str]:
    return [x.strip() for x in value.replace(";", ",").split(",") if x.strip()]


def config_from_env(env: dict[str, str] | None = None) -> tuple[Config, dict]:
    """Build the proxy config and the mirror settings from the environment."""
    env = dict(os.environ if env is None else env)
    cfg = Config(
        listen_port=int(env.get("LISTEN_PORT", "1884")),
        upstream_host=env.get("UPSTREAM_HOST", "www.bra-mq.rc-ess.com"),
        upstream_port=int(env.get("UPSTREAM_PORT", "1883")),
        force_local=_list(env.get("FORCE_LOCAL", "")),
        allowed_ips=_list(env.get("ALLOWED_IPS", "")),
        upstream_timeout=float(env.get("UPSTREAM_TIMEOUT", "5")),
        retry_interval=float(env.get("RETRY_INTERVAL", "600")),
    )
    mirror = {
        "host": env.get("MQTT_HOST", ""),
        "port": int(env.get("MQTT_PORT", "1883") or 1883),
        "user": env.get("MQTT_USER", ""),
        "password": env.get("MQTT_PASSWORD", ""),
    }
    return cfg, mirror


async def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "info").upper(),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg, m = config_from_env()
    log = logging.getLogger("rockcore_mqtt_proxy")
    log.info("Rockcore MQTT proxy %s", __version__)
    if not m["host"]:
        log.warning("MQTT_HOST is empty: mirroring to the local broker is disabled")
    mirror = Mirror(m["host"], m["port"], m["user"], m["password"],
                    f"rockcore-mqtt-proxy-{socket.gethostname()}")
    proxy = Proxy(cfg, mirror)
    await proxy.start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass
    await stop.wait()
    await proxy.stop()


if __name__ == "__main__":
    asyncio.run(main())
