"""Async UDP listener for Valve SRCDS `logaddress_add` game log streams."""

from __future__ import annotations

import asyncio
import logging
import re
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

logger = logging.getLogger(__name__)

_HEADER_PREFIX = b"\xff\xff\xff\xff"
_SECRET_AND_LOG_RE = re.compile(
    r"^([0-9A-Za-z_-]*)(L \d{2}/\d{2}/\d{4} - \d{2}:\d{2}:\d{2}: .*)$",
    re.DOTALL,
)
_LOG_TIMESTAMP_RE = re.compile(
    r"^L \d{2}/\d{2}/\d{4} - \d{2}:\d{2}:\d{2}:\s*"
)
_WORLD_TRIGGERED_RE = re.compile(r'^World triggered "([^"]+)"')
_TEAM_EVENT_RE = re.compile(
    r'^Team "[^"]+" (?:triggered|current score|final score)\b'
)
_SENSITIVE_MARKERS: tuple[str, ...] = (
    "rcon from ",
    "apikey",
    "rcon_password",
    "sv_logsecret",
    "sv_password",
    "tv_password",
)

# TF2 events emitted immediately when a tournament match transitions from
# ready-up into live gameplay (setup phase on Stopwatch/A&D, or Round 1 on KOTH).
MATCH_START_WORLD_TRIGGERS: frozenset[str] = frozenset(
    {
        "Round_Setup_Begin",
        "Round_Start",
        "Match_Start",
    }
)

LogCallback = Callable[[str], Awaitable[None] | None]


def parse_srcds_log_packet(data: bytes) -> tuple[str | None, str] | None:
    """Decode a raw SRCDS UDP log packet into `(secret, log_line)`.

    Supports both unauthenticated (`0x52` / `'R'`) and `sv_logsecret`-tagged
    (`0x53` / `'S'`) packets. Returns `None` for malformed packets.
    """
    if len(data) < 6 or not data.startswith(_HEADER_PREFIX):
        return None

    pkt_type = data[4]
    raw_body = data[5:].rstrip(b"\x00\r\n")
    text = raw_body.decode("utf-8", errors="replace").strip()
    if not text:
        return None

    if pkt_type == 0x52:  # 'R' — standard log without sv_logsecret
        if not _LOG_TIMESTAMP_RE.match(text):
            return None
        return None, text

    if pkt_type == 0x53:  # 'S' — log prefixed with sv_logsecret
        match = _SECRET_AND_LOG_RE.match(text)
        if not match:
            return None
        secret = match.group(1) or None
        return secret, match.group(2)

    return None


def strip_srcds_timestamp(log_line: str) -> str:
    """Strip the leading `L MM/DD/YYYY - HH:MM:SS: ` prefix from a log line."""
    return _LOG_TIMESTAMP_RE.sub("", log_line, count=1).strip()


def is_sensitive_log_message(message: str) -> bool:
    """Return True if a log line may contain RCON commands, passwords, or API keys."""
    lower = message.lower()
    return any(marker in lower for marker in _SENSITIVE_MARKERS)


def classify_match_start_event(message: str) -> str | None:
    """Return the matched trigger name if `message` signals match start, else None."""
    if is_sensitive_log_message(message):
        return None
    match = _WORLD_TRIGGERED_RE.match(message)
    if not match:
        return None
    trigger = match.group(1)
    if trigger in MATCH_START_WORLD_TRIGGERS:
        return trigger
    return None


def is_diagnostic_log_event(message: str) -> bool:
    """Return True for non-sensitive match lifecycle lines useful for log-only verification."""
    if is_sensitive_log_message(message):
        return False
    if _WORLD_TRIGGERED_RE.match(message):
        return True
    if _TEAM_EVENT_RE.match(message):
        return True
    if message.startswith('Server cvar "mp_tournament'):
        return True
    if message.startswith(("Log file started", "Log file closed", "Loading map")):
        return True
    return False


@dataclass
class _ServerSubscription:
    key: int
    server_host: str
    resolved_ip: str | None
    server_port: int
    expected_secret: str | None
    callback: LogCallback


class _SrcdsUdpProtocol(asyncio.DatagramProtocol):
    """DatagramProtocol forwarding validated SRCDS log packets to the listener."""

    def __init__(self, listener: SrcdsLogListener) -> None:
        self._listener = listener

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self._listener._handle_datagram(data, addr)

    def error_received(self, exc: Exception) -> None:
        logger.debug("SRCDS UDP listener socket error: %s", exc)


class SrcdsLogListener:
    """Shared async UDP listener for SRCDS `logaddress_add` streams."""

    def __init__(self, *, bind_host: str = "0.0.0.0", port: int = 27500) -> None:
        self.bind_host = bind_host
        self.port = port
        self._transport: asyncio.DatagramTransport | None = None
        self._subscriptions: dict[int, _ServerSubscription] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def is_running(self) -> bool:
        return self._transport is not None and not self._transport.is_closing()

    @property
    def bound_port(self) -> int | None:
        if self._transport is None:
            return None
        sockname = self._transport.get_extra_info("sockname")
        if isinstance(sockname, tuple) and len(sockname) >= 2:
            return int(sockname[1])
        return self.port

    async def start(self) -> None:
        """Bind the UDP socket if not already listening."""
        if self.is_running:
            return
        loop = asyncio.get_running_loop()
        transport, _ = await loop.create_datagram_endpoint(
            lambda: _SrcdsUdpProtocol(self),
            local_addr=(self.bind_host, self.port),
        )
        self._transport = transport
        logger.info(
            "SRCDS UDP log listener bound on %s:%s",
            self.bind_host,
            self.bound_port,
        )

    def close(self) -> None:
        """Close the UDP socket and clear subscriptions."""
        self._subscriptions.clear()
        for task in list(self._tasks):
            if not task.done():
                task.cancel()
        self._tasks.clear()
        if self._transport is not None:
            try:
                self._transport.close()
            except Exception:
                pass
            self._transport = None

    async def register(
        self,
        key: int,
        server_host: str,
        server_port: int,
        *,
        secret: str | None,
        on_message: LogCallback,
    ) -> None:
        """Subscribe `key` (e.g. Discord channel ID) to logs from a specific TF2 server."""
        resolved_ip = await self._resolve_ipv4(server_host)
        self._subscriptions[key] = _ServerSubscription(
            key=key,
            server_host=server_host,
            resolved_ip=resolved_ip,
            server_port=server_port,
            expected_secret=secret,
            callback=on_message,
        )

    def unregister(self, key: int) -> None:
        """Remove the log subscription for `key`."""
        self._subscriptions.pop(key, None)

    @staticmethod
    async def _resolve_ipv4(host: str) -> str | None:
        cleaned = host.strip()
        if not cleaned:
            return None
        try:
            socket.inet_aton(cleaned)
            return cleaned
        except OSError:
            pass
        try:
            loop = asyncio.get_running_loop()
            infos = await loop.getaddrinfo(
                cleaned, None, family=socket.AF_INET, type=socket.SOCK_DGRAM
            )
            if infos:
                return str(infos[0][4][0])
        except OSError as exc:
            logger.debug("Could not resolve SRCDS host %r: %s", host, exc)
        return None

    def _matches_subscription(
        self,
        sub: _ServerSubscription,
        sender_ip: str,
        sender_port: int,
        packet_secret: str | None,
    ) -> bool:
        if sub.resolved_ip is not None and sender_ip != sub.resolved_ip:
            return False
        if sub.expected_secret is not None:
            return packet_secret == sub.expected_secret
        # Without a logsecret, require an exact IP match (and reject unresolved hosts).
        if sub.resolved_ip is None:
            return False
        return sender_port == sub.server_port

    def _handle_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        parsed = parse_srcds_log_packet(data)
        if parsed is None:
            return
        packet_secret, log_line = parsed
        message = strip_srcds_timestamp(log_line)
        if not message or is_sensitive_log_message(message):
            return

        sender_ip, sender_port = addr[0], addr[1]
        for sub in list(self._subscriptions.values()):
            if not self._matches_subscription(
                sub, sender_ip, sender_port, packet_secret
            ):
                continue
            self._dispatch(sub.callback, message)

    def _dispatch(self, callback: LogCallback, message: str) -> None:
        try:
            result = callback(message)
        except Exception:
            logger.exception("SRCDS log callback raised synchronously")
            return
        if asyncio.iscoroutine(result):
            task = asyncio.create_task(self._run_async_callback(result))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    @staticmethod
    async def _run_async_callback(coro: Awaitable[None]) -> None:
        try:
            await coro
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("SRCDS log async callback failed")
