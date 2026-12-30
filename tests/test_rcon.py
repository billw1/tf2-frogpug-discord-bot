"""Unit tests for the async Source RCON client using a local mock TCP server."""

from __future__ import annotations

import asyncio

import pytest

from tf2_pug_bot.pug.models import ServerInfo
from tf2_pug_bot.serveme.rcon import (
    SERVERDATA_AUTH,
    SERVERDATA_AUTH_RESPONSE,
    SERVERDATA_EXECCOMMAND,
    SERVERDATA_RESPONSE_VALUE,
    RconAuthError,
    SourceRconClient,
    encode_packet,
    parse_status_human_count,
    parse_sv_logsecret,
    read_packet,
)


def test_parse_status_human_count() -> None:
    sample = (
        "hostname: au.serveme.tf #1\n"
        "map     : pl_upward_f12 at: 0 x, 0 y, 0 z\n"
        "players : 18 humans, 1 bots (24 max)\n"
    )
    assert parse_status_human_count(sample) == 18
    assert parse_status_human_count("players : 0 humans, 0 bots (24 max)") == 0
    assert parse_status_human_count("no status here") is None


def test_parse_sv_logsecret() -> None:
    sample = (
        '"sv_logsecret" = "128183152566348709052251222775306890086" ( def. "0" )\n'
        " - If set then include this secret when doing UDP logging\n"
    )
    assert parse_sv_logsecret(sample) == "128183152566348709052251222775306890086"
    assert parse_sv_logsecret('"sv_logsecret" = "0" ( def. "0" )') is None
    assert parse_sv_logsecret('"sv_logsecret" = "" ( def. "0" )') is None
    assert parse_sv_logsecret("unrelated output") is None


async def _start_mock_rcon_server(
    expected_password: str, received_commands: list[str]
) -> tuple[asyncio.AbstractServer, int]:
    async def handle_client(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            req_id, pkt_type, body = await read_packet(reader)
            assert pkt_type == SERVERDATA_AUTH
            # Send empty RESPONSE_VALUE first (matching real Source servers)
            writer.write(encode_packet(req_id, SERVERDATA_RESPONSE_VALUE, ""))
            if body != expected_password:
                writer.write(encode_packet(-1, SERVERDATA_AUTH_RESPONSE, ""))
                await writer.drain()
                return
            writer.write(encode_packet(req_id, SERVERDATA_AUTH_RESPONSE, ""))
            await writer.drain()

            while True:
                try:
                    cmd_id, cmd_type, cmd_body = await read_packet(reader)
                except asyncio.IncompleteReadError:
                    break
                assert cmd_type == SERVERDATA_EXECCOMMAND
                received_commands.append(cmd_body)
                if cmd_body == "status":
                    reply = "players : 16 humans, 1 bots (24 max)\n"
                elif cmd_body == "sv_logsecret":
                    reply = '"sv_logsecret" = "9876543210" ( def. "0" )\n'
                else:
                    reply = f"OK: {cmd_body}"
                writer.write(encode_packet(cmd_id, SERVERDATA_RESPONSE_VALUE, reply))
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    return server, port


async def test_rcon_configure_for_map_and_status() -> None:
    received: list[str] = []
    server, port = await _start_mock_rcon_server("rconpass", received)
    try:
        info = ServerInfo(
            reservation_id=1,
            server_name="Test AU Server",
            ip_and_port=f"127.0.0.1:{port}",
            password="pw",
            rcon="rconpass",
        )
        client = SourceRconClient()
        outputs = await client.configure_for_map(
            info, "koth_product_final", "ozfortress_hl_koth"
        )
        assert received == [
            "exec ozfortress_hl_koth",
            "changelevel koth_product_final",
        ]
        assert outputs == [
            "OK: exec ozfortress_hl_koth",
            "OK: changelevel koth_product_final",
        ]

        humans = await client.get_human_player_count(info)
        assert humans == 16

        received.clear()
        await client.set_logstf_tag(
            info,
            "FrogPUG #42-1",
            config_name="ozfortress_hl_koth",
            team_size=9,
            readymode=1,
            restart_delay=0,
        )
        assert received == [
            "exec ozfortress_hl_koth",
            'logstf_title "FrogPUG #42-1"',
            "logstf_midgameupload 0",
            "mp_tournament 1",
            "mp_tournament_readymode 0",
            "mp_tournament_readymode_team_size 9",
            "mp_tournament_readymode 1",
            "mp_restartgame 1",
            "mp_tournament_restart",
        ]

        received.clear()
        await client.set_logstf_tag(
            info,
            "FrogPUG #42-2",
            readymode=0,
        )
        assert received == [
            'logstf_title "FrogPUG #42-2"',
            "logstf_midgameupload 0",
            "mp_tournament 1",
            "mp_tournament_readymode 0",
            "mp_tournament_restart",
        ]

        received.clear()
        secret = await client.get_logsecret(info)
        assert secret == "9876543210"
        await client.add_logaddress(info, "159.13.35.11", 27500)
        await client.remove_logaddress(info, "159.13.35.11", 27500)
        assert received == [
            "sv_logsecret",
            "log on",
            "logaddress_add 159.13.35.11:27500",
            "logaddress_del 159.13.35.11:27500",
        ]
    finally:
        server.close()
        await server.wait_closed()


async def test_rcon_auth_failure() -> None:
    received: list[str] = []
    server, port = await _start_mock_rcon_server("correct_pw", received)
    try:
        client = SourceRconClient()
        with pytest.raises(RconAuthError):
            await client.execute("127.0.0.1", port, "wrong_pw", ["status"])
    finally:
        server.close()
        await server.wait_closed()
