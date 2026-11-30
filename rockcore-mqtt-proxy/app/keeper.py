"""NETP keeper: keeps the listed modules pointed at the proxy.

The inverter's microcontroller rewrites the module configuration over the UART
whenever it re-initialises the module (every dawn and dusk the module powers
down with the panels), so NETP can fall back to the cloud. Writing NETP live,
without a restart, makes the module reconnect at once (measured 2026-11-30).

Per IP:
- a session of that IP or of the module's client id (NAT makes it arrive from
  the router's IP) is connected -> nothing to do, and the stability count
  starts over;
- otherwise a handshake every `interval` (60 s); once one succeeds, a probe
  every `probe` (10 s); any failed probe starts over. Only after `stable`
  (180 s) of consecutive successful probes NETP is read and, if it differs,
  AT+NETP=MQTT,<port>,<host> is written and read back;
- if no session of the module shows up within `confirm` (10 min) of a write,
  the NETP read before the write is put back and the IP is left alone for 6 h
  (this also covers a wrong host or port).
Limits per IP: one write every 10 min, 3 writes in an hour (the count resets
only after a session that lasted 5 min) and 6 writes a day (never reset); the
hourly limit suspends the IP for 6 h.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Callable

from .at import AT_PORT, AsyncAt, AtError, check_allowed

_LOGGER = logging.getLogger(__name__)

HOST_RE = re.compile(r"[A-Za-z0-9.\-]{1,63}")
WRITE_SPACING = 600.0
WRITE_WINDOW = 3600.0
MAX_WRITES = 3
DAY = 86400.0
MAX_DAY_WRITES = 6
SUSPEND_FOR = 6 * 3600.0
SESSION_MIN = 300.0


@dataclass
class ModuleState:
    client_id: str | None = None
    answering_since: float | None = None
    last_ok: float | None = None
    last_seen_at: float | None = None
    netp: str | None = None
    last_write: float | None = None
    last_error: str | None = None
    writes: list[float] = field(default_factory=list)      # hourly limit; reset by a 5 min session
    day_writes: list[float] = field(default_factory=list)  # daily cap; never reset
    suspended_until: float | None = None
    session_since: float | None = None
    pending: tuple[float, str | None] | None = None        # (written at, NETP before the write)
    next_check: float = 0.0


def validate_target(host: str, port: int) -> str:
    """Return the NETP value for host:port or raise ValueError."""
    if not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError(f"invalid keep_netp port {port!r}")
    if not HOST_RE.fullmatch(host or ""):
        raise ValueError(f"invalid keep_netp host {host!r}")
    wanted = f"MQTT,{port},{host}"
    check_allowed(f"AT+NETP={wanted}\r".encode())
    return wanted


class Keeper:
    def __init__(self, ips: list[str], host: str, port: int, sessions: Callable[[], list[tuple[str, str]]],
                 interval: float = 60.0, stable: float = 180.0, at_port: int = AT_PORT,
                 at_timeout: float = 1.5, clock: Callable[[], float] = time.time,
                 on_change: Callable[[], None] | None = None, probe: float = 10.0,
                 confirm: float = 600.0) -> None:
        self.wanted = validate_target(host, port)
        self.ips = list(ips)
        self.sessions = sessions  # -> [(ip, client_id), ...] currently connected
        self.interval, self.stable, self.probe, self.confirm = interval, stable, probe, confirm
        self.at_port, self.at_timeout = at_port, at_timeout
        self.clock = clock
        self.on_change = on_change
        self.state: dict[str, ModuleState] = {ip: ModuleState() for ip in self.ips}
        self._task: asyncio.Task | None = None

    # ----------------------------------------------------------------- control
    def start(self) -> None:
        if self.ips and self._task is None:
            _LOGGER.info("NETP keeper: %s -> %s", ", ".join(self.ips), self.wanted)
            self._task = asyncio.create_task(self._run(), name="netp-keeper")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _run(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the keeper must never stop the proxy
                _LOGGER.exception("NETP keeper tick failed")
            await asyncio.sleep(min(self.probe, self.interval))

    def status(self) -> dict:
        from .proxy import iso  # local import: proxy imports this module
        now = self.clock()
        return {
            "wanted": self.wanted,
            "modules": {ip: {"client_id": s.client_id, "last_seen_at": iso(s.last_seen_at), "netp": s.netp,
                             "last_write": iso(s.last_write), "last_error": s.last_error,
                             "awaiting_session": s.pending is not None,
                             "suspended_until": iso(s.suspended_until)
                             if s.suspended_until and s.suspended_until > now else None}
                        for ip, s in self.state.items()},
        }

    # -------------------------------------------------------------------- work
    def _connected(self, ip: str, st: ModuleState) -> bool:
        for s_ip, cid in self.sessions():
            if s_ip == ip and st.client_id is None:
                st.client_id = cid
            if s_ip == ip or (st.client_id is not None and cid == st.client_id):
                return True
        return False

    async def tick(self) -> None:
        """Check every IP whose next check is due."""
        for ip in self.ips:
            if self.clock() >= self.state[ip].next_check:
                await self.check(ip)

    def _on_session(self, st: ModuleState, now: float) -> None:
        if st.session_since is None:
            st.session_since = now
        if now - st.session_since >= SESSION_MIN:
            st.writes.clear()
        st.pending = None
        st.answering_since = st.last_ok = st.last_seen_at = None
        st.next_check = now + self.interval

    async def check(self, ip: str) -> None:
        st = self.state[ip]
        now = self.clock()
        if self._connected(ip, st):
            self._on_session(st, now)
            return
        st.session_since = None
        st.next_check = now + self.interval
        changed = False
        try:
            async with AsyncAt(ip, self.at_port, self.at_timeout) as at:
                # A gap longer than two probes (or a failure) restarts the count.
                if st.answering_since is None or st.last_ok is None or now - st.last_ok > 2 * self.probe:
                    st.answering_since = now
                st.last_ok = st.last_seen_at = now
                if st.pending is not None:
                    if now - st.pending[0] >= self.confirm:
                        await self._undo(ip, st, at, now)
                        changed = True
                    return
                if now - st.answering_since < self.stable:
                    st.next_check = now + self.probe
                    return
                if st.client_id is None:
                    st.client_id = await at.command("AT+MQID") or None
                    if self._connected(ip, st):
                        self._on_session(st, now)
                        return
                st.netp = await at.command("AT+NETP")
                if st.netp == self.wanted or not self._may_write(ip, st, now):
                    return
                old = st.netp
                st.writes.append(now)
                st.day_writes.append(now)
                st.last_write = now
                st.pending = (now, old)
                changed = True
                await at.command("AT+NETP=" + self.wanted)
                st.netp = await at.command("AT+NETP")
                if st.netp != self.wanted:
                    raise AtError(f"{ip}: NETP reads {st.netp!r} after writing {self.wanted!r}")
                st.last_error = None
                _LOGGER.info("NETP keeper: %s (%s) NETP %r -> %r", ip, st.client_id, old, st.netp)
        except AtError as err:
            if st.last_seen_at != now:  # the handshake itself failed
                st.answering_since = st.last_ok = None
            else:
                st.last_error = str(err)
                _LOGGER.warning("NETP keeper: %s", err)
        except OSError as err:
            st.answering_since = st.last_ok = None
            st.last_error = f"{type(err).__name__}: {err}"
        if changed and self.on_change:
            self.on_change()

    async def _undo(self, ip: str, st: ModuleState, at: AsyncAt, now: float) -> None:
        """No session within `confirm` of the write: put the old NETP back and back off."""
        written_at, old = st.pending
        st.pending = None
        st.suspended_until = now + SUSPEND_FOR
        try:
            if old is None:
                raise ValueError("NETP before the write is unknown")
            check_allowed(f"AT+NETP={old}\r".encode())
        except ValueError as err:
            st.last_error = f"not restored: {err}"
            _LOGGER.warning("NETP keeper: %s never connected within %.0f min of the write and its old NETP "
                            "%r cannot be restored (%s); leaving it alone for %.0f h", ip, self.confirm / 60,
                            old, err, SUSPEND_FOR / 3600)
            return
        await at.command("AT+NETP=" + old)
        st.day_writes.append(now)
        st.last_write = now
        st.netp = await at.command("AT+NETP")
        st.last_error = f"no session within {self.confirm / 60:.0f} min of the write; NETP restored"
        _LOGGER.warning("NETP keeper: %s never connected to the proxy within %.0f min of writing %r (wrong "
                        "keep_netp_host/port?); NETP put back to %r, leaving it alone for %.0f h",
                        ip, self.confirm / 60, self.wanted, st.netp, SUSPEND_FOR / 3600)

    def _may_write(self, ip: str, st: ModuleState, now: float) -> bool:
        if st.suspended_until is not None:
            if now < st.suspended_until:
                return False
            st.suspended_until = None
            st.writes.clear()
        st.day_writes = [t for t in st.day_writes if now - t < DAY]
        if len(st.day_writes) >= MAX_DAY_WRITES:
            st.last_error = f"daily limit of {MAX_DAY_WRITES} NETP writes reached"
            return False
        st.writes = [t for t in st.writes if now - t < WRITE_WINDOW]
        if st.writes and now - st.writes[-1] < WRITE_SPACING:
            return False
        if len(st.writes) >= MAX_WRITES:
            st.suspended_until = now + SUSPEND_FOR
            _LOGGER.warning("NETP keeper: %s got %d NETP writes in the last hour and never stayed on the "
                            "proxy; leaving it alone for %.0f h", ip, len(st.writes), SUSPEND_FOR / 3600)
            if self.on_change:
                self.on_change()
            return False
        return True
