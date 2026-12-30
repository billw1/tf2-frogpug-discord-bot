"""Pure-stdlib async Valve Source RCON TCP client."""

from __future__ import annotations

import asyncio
import re
import struct

from tf2_pug_bot.pug.models import ServerInfo

SERVERDATA_AUTH = 3
SERVERDATA_AUTH_RESPONSE = 2
SERVERDATA_EXECCOMMAND = 2
SERVERDATA_RESPONSE_VALUE = 0

_STATUS_HUMANS_RE = re.compile(r"players\s*:\s*(\d+)\s+humans", re.IGNORECASE)
_SV_LOGSECRET_RE = re.compile(r'"sv_logsecret"\s*=\s*"([^"]*)"', re.IGNORECASE)


class RconError(RuntimeError):
    """Base error for Source RCON communication failures."""


class RconAuthError(RconError):
    """Raised when the Source RCON password is rejected."""


def parse_status_human_count(status_output: str) -> int | None:
    """Extract the connected human player count from TF2 `status` output."""
    match = _STATUS_HUMANS_RE.search(status_output)
    if not match:
        return None
    return int(match.group(1))


def parse_sv_logsecret(cvar_output: str) -> str | None:
    """Extract the active `sv_logsecret` token from RCON output, or None if unset/0."""
    match = _SV_LOGSECRET_RE.search(cvar_output)
    if not match:
        return None
    secret = match.group(1).strip()
    if not secret or secret == "0":
        return None
    return secret


def encode_packet(request_id: int, packet_type: int, body: str) -> bytes:
    """Encode a Source RCON packet."""
    body_bytes = body.encode("utf-8") + b"\x00\x00"
    size = 4 + 4 + len(body_bytes)
    return struct.pack("<iii", size, request_id, packet_type) + body_bytes


async def read_packet(reader: asyncio.StreamReader) -> tuple[int, int, str]:
    """Read and decode a single Source RCON packet."""
    header = await reader.readexactly(4)
    (size,) = struct.unpack("<i", header)
    if size < 10 or size > 65536:
        raise RconError(f"Invalid RCON packet size: {size}")
    payload = await reader.readexactly(size)
    request_id, packet_type = struct.unpack("<ii", payload[:8])
    body = payload[8:-2].decode("utf-8", errors="replace")
    return request_id, packet_type, body


class SourceRconClient:
    """Async client for executing commands on a TF2 server via Source RCON."""

    async def execute(
        self,
        host: str,
        port: int,
        password: str,
        commands: list[str],
        *,
        timeout: float = 10.0,
    ) -> list[str]:
        """Authenticate and run one or more RCON commands sequentially."""
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=timeout
            )
        except Exception as exc:
            raise RconError(f"Failed to connect to RCON {host}:{port}: {exc}") from exc

        try:
            # Authenticate
            auth_id = 1
            writer.write(encode_packet(auth_id, SERVERDATA_AUTH, password))
            await asyncio.wait_for(writer.drain(), timeout=timeout)

            # Source servers may send an empty RESPONSE_VALUE before AUTH_RESPONSE
            authed = False
            for _ in range(3):
                resp_id, resp_type, _ = await asyncio.wait_for(
                    read_packet(reader), timeout=timeout
                )
                if resp_type == SERVERDATA_AUTH_RESPONSE:
                    if resp_id == -1:
                        raise RconAuthError("Source RCON authentication failed.")
                    authed = True
                    break

            if not authed:
                raise RconAuthError("Did not receive RCON auth confirmation.")

            # Run commands
            outputs: list[str] = []
            for idx, cmd in enumerate(commands, start=2):
                writer.write(encode_packet(idx, SERVERDATA_EXECCOMMAND, cmd))
                await asyncio.wait_for(writer.drain(), timeout=timeout)
                _, _, body = await asyncio.wait_for(
                    read_packet(reader), timeout=timeout
                )
                outputs.append(body)
            return outputs
        except RconError:
            raise
        except Exception as exc:
            raise RconError(f"RCON command failed: {exc}") from exc
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    async def configure_for_map(
        self,
        server: ServerInfo,
        map_name: str,
        config_name: str,
        *,
        timeout: float = 10.0,
    ) -> list[str]:
        """Exec the Ozfortress HL config and changelevel on an existing server."""
        commands = [
            f"exec {config_name}",
            f"changelevel {map_name}",
        ]
        return await self.execute(
            server.host,
            server.port,
            server.rcon,
            commands,
            timeout=timeout,
        )

    async def set_logstf_tag(
        self,
        server: ServerInfo,
        title: str,
        *,
        config_name: str | None = None,
        team_size: int = 9,
        readymode: int = 1,
        restart_delay: float = 2.0,
        timeout: float = 10.0,
    ) -> list[str]:
        """Apply LogsTF title, end-of-match upload, and tournament ready mode via RCON.

        When `readymode == 1`, follows the Valve Source-1-Games #5964 sequence:
        set `mp_tournament_readymode 1` + `mp_restartgame 1`, wait for the round
        restart, then run `mp_tournament_restart` so the F4 HUD initializes cleanly.
        """
        safe_title = title.replace('"', "")
        commands: list[str] = []
        if config_name:
            commands.append(f"exec {config_name}")
        commands.extend(
            [
                f'logstf_title "{safe_title}"',
                "logstf_midgameupload 0",
                "mp_tournament 1",
                "mp_tournament_readymode 0",
            ]
        )
        if readymode == 1:
            commands.extend(
                [
                    f"mp_tournament_readymode_team_size {team_size}",
                    "mp_tournament_readymode 1",
                    "mp_restartgame 1",
                ]
            )
        else:
            commands.append("mp_tournament_restart")

        outputs = await self.execute(
            server.host,
            server.port,
            server.rcon,
            commands,
            timeout=timeout,
        )

        if readymode == 1:
            if restart_delay > 0:
                await asyncio.sleep(restart_delay)
            follow_up = await self.execute(
                server.host,
                server.port,
                server.rcon,
                ["mp_tournament_restart"],
                timeout=timeout,
            )
            outputs.extend(follow_up)

        return outputs

    async def get_human_player_count(
        self, server: ServerInfo, *, timeout: float = 10.0
    ) -> int | None:
        """Query `status` over RCON and return the number of connected humans."""
        outputs = await self.execute(
            server.host,
            server.port,
            server.rcon,
            ["status"],
            timeout=timeout,
        )
        if not outputs:
            return None
        return parse_status_human_count(outputs[0])

    async def get_logsecret(
        self, server: ServerInfo, *, timeout: float = 10.0
    ) -> str | None:
        """Query `sv_logsecret` over RCON and return the active secret token, if any."""
        outputs = await self.execute(
            server.host,
            server.port,
            server.rcon,
            ["sv_logsecret"],
            timeout=timeout,
        )
        if not outputs:
            return None
        return parse_sv_logsecret(outputs[0])

    async def add_logaddress(
        self,
        server: ServerInfo,
        host: str,
        port: int,
        *,
        timeout: float = 10.0,
    ) -> list[str]:
        """Enable server logging and register a UDP `logaddress_add` destination."""
        return await self.execute(
            server.host,
            server.port,
            server.rcon,
            ["log on", f"logaddress_add {host}:{port}"],
            timeout=timeout,
        )

    async def remove_logaddress(
        self,
        server: ServerInfo,
        host: str,
        port: int,
        *,
        timeout: float = 5.0,
    ) -> list[str]:
        """Unregister a UDP `logaddress_del` destination."""
        return await self.execute(
            server.host,
            server.port,
            server.rcon,
            [f"logaddress_del {host}:{port}"],
            timeout=timeout,
        )
