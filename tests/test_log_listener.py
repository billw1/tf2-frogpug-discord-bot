"""Unit tests for the SRCDS UDP log listener and PugCog match-start VC integration."""

from __future__ import annotations

import asyncio
import logging
import socket
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import discord

from tf2_pug_bot.bot.pug_cog import ChannelPugState, PugCog
from tf2_pug_bot.config import BotConfig
from tf2_pug_bot.pug.engine import PugSession
from tf2_pug_bot.pug.history import PugHistoryStore
from tf2_pug_bot.pug.models import Player, ServerInfo, TF2Class
from tf2_pug_bot.serveme.log_listener import (
    SrcdsLogListener,
    classify_match_start_event,
    is_diagnostic_log_event,
    is_sensitive_log_message,
    parse_srcds_log_packet,
    strip_srcds_timestamp,
)


def test_parse_srcds_log_packet_and_classification() -> None:
    secret_pkt = (
        b"\xff\xff\xff\xffS128183152566348709052251222775306890086"
        b'L 12/30/2026 - 11:42:46: World triggered "Round_Setup_Begin"\n\x00'
    )
    parsed = parse_srcds_log_packet(secret_pkt)
    assert parsed == (
        "128183152566348709052251222775306890086",
        'L 12/30/2026 - 11:42:46: World triggered "Round_Setup_Begin"',
    )
    msg = strip_srcds_timestamp(parsed[1])
    assert msg == 'World triggered "Round_Setup_Begin"'
    assert classify_match_start_event(msg) == "Round_Setup_Begin"
    assert is_diagnostic_log_event(msg) is True

    plain_pkt = b'\xff\xff\xff\xffRL 12/30/2026 - 11:43:00: World triggered "Round_Start"\n\x00'
    parsed_plain = parse_srcds_log_packet(plain_pkt)
    assert parsed_plain == (
        None,
        'L 12/30/2026 - 11:43:00: World triggered "Round_Start"',
    )
    assert classify_match_start_event(strip_srcds_timestamp(parsed_plain[1])) == "Round_Start"

    assert parse_srcds_log_packet(b"garbage") is None
    assert parse_srcds_log_packet(b"\xff\xff\xff\xffXbad") is None


def test_sensitive_and_diagnostic_log_filtering() -> None:
    rcon_line = 'rcon from "51.161.162.42:43380": command "logstf_apikey "secret""'
    assert is_sensitive_log_message(rcon_line) is True
    assert is_diagnostic_log_event(rcon_line) is False
    assert classify_match_start_event(rcon_line) is None

    chat_line = '"Player<3><[U:1:1234]><Red>" say "glhf"'
    assert is_sensitive_log_message(chat_line) is False
    assert is_diagnostic_log_event(chat_line) is False
    assert classify_match_start_event(chat_line) is None

    assert is_diagnostic_log_event('World triggered "Game_Over" reason "Reached Win Limit"') is True
    assert is_diagnostic_log_event('Team "Red" current score "1" with "9" players') is True
    assert is_diagnostic_log_event('Server cvar "mp_tournament" = "1"') is True
    assert classify_match_start_event('World triggered "Round_Win" (winner "Red")') is None


async def test_srcds_log_listener_filters_secret_and_sensitive_packets() -> None:
    listener = SrcdsLogListener(bind_host="127.0.0.1", port=0)
    await listener.start()
    assert listener.bound_port is not None
    bound_port = listener.bound_port

    received: list[str] = []
    got_event = asyncio.Event()

    async def _on_msg(msg: str) -> None:
        received.append(msg)
        got_event.set()

    await listener.register(
        100,
        "127.0.0.1",
        27115,
        secret="mysecret123",
        on_message=_on_msg,
    )

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        dest = ("127.0.0.1", listener.bound_port)
        # Wrong secret -> ignored
        sock.sendto(
            b'\xff\xff\xff\xffSwrongsecretL 12/30/2026 - 11:42:46: World triggered "Round_Start"\n\x00',
            dest,
        )
        # Right secret, but sensitive RCON line -> ignored
        sock.sendto(
            b'\xff\xff\xff\xffSmysecret123L 12/30/2026 - 11:42:47: rcon from "1.2.3.4:5": command "logstf_apikey abc"\n\x00',
            dest,
        )
        # Valid packet -> delivered
        sock.sendto(
            b'\xff\xff\xff\xffSmysecret123L 12/30/2026 - 11:42:48: World triggered "Round_Start"\n\x00',
            dest,
        )
        await asyncio.wait_for(got_event.wait(), timeout=2.0)
        await asyncio.sleep(0.05)
        assert received == ['World triggered "Round_Start"']
    finally:
        sock.close()
        listener.close()


def _make_live_session_and_guild() -> tuple[PugSession, MagicMock, MagicMock, MagicMock, MagicMock]:
    session = PugSession(team_size=1)
    p1 = Player(101, "BluScout")
    p2 = Player(102, "RedScout")
    session.players = {101: p1, 102: p2}
    session.blu.roster[TF2Class.SCOUT] = p1
    session.red.roster[TF2Class.SCOUT] = p2
    session.selected_map = "koth_product_final"

    lobby_vc = MagicMock(spec=discord.VoiceChannel)
    lobby_vc.id = 10
    blu_vc = MagicMock(spec=discord.VoiceChannel)
    blu_vc.id = 20
    red_vc = MagicMock(spec=discord.VoiceChannel)
    red_vc.id = 30

    m1 = MagicMock(spec=discord.Member)
    m1.id = 101
    m1.voice = MagicMock()
    m1.voice.channel = lobby_vc
    m1.move_to = AsyncMock()

    m2 = MagicMock(spec=discord.Member)
    m2.id = 102
    m2.voice = MagicMock()
    m2.voice.channel = lobby_vc
    m2.move_to = AsyncMock()

    guild = MagicMock(spec=discord.Guild)
    guild.id = 1
    guild.get_channel.side_effect = lambda cid: {10: lobby_vc, 20: blu_vc, 30: red_vc}.get(cid)
    guild.get_member.side_effect = lambda uid: {101: m1, 102: m2}.get(uid)
    return session, guild, m1, m2, blu_vc


async def test_monitor_log_only_mode_logs_match_start_and_cleans_up(
    tmp_path: Path, caplog
) -> None:
    listener = SrcdsLogListener(bind_host="127.0.0.1", port=0)
    await listener.start()
    assert listener.bound_port is not None
    bound_port = listener.bound_port

    session, guild, m1, m2, _ = _make_live_session_and_guild()
    server = ServerInfo(
        reservation_id=55,
        server_name="AU Test #1",
        ip_and_port="127.0.0.1:27115",
        password="pw",
        rcon="rc",
        sdr_ip_and_port="162.254.199.10:42808",
    )
    session.mark_live(server)

    cfg = BotConfig(
        lobby_voice_channel_id=10,
        blu_voice_channel_id=20,
        red_voice_channel_id=30,
        rcon_log_host="127.0.0.1",
        rcon_log_port=listener.bound_port,
        vc_move_mode="log_only",
        match_poll_interval=60,
    )
    rcon = MagicMock()
    rcon.set_logstf_tag = AsyncMock(return_value=[])
    rcon.get_logsecret = AsyncMock(return_value="sec42")
    rcon.add_logaddress = AsyncMock(return_value=[])
    rcon.remove_logaddress = AsyncMock(return_value=[])

    serveme = MagicMock()
    serveme.check_reservation = AsyncMock(return_value=(True, None))
    logstf = MagicMock()
    logstf.find_match_log = AsyncMock(return_value=None)

    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=serveme,
        rcon=rcon,
        history=PugHistoryStore(tmp_path / "history.json"),
        logstf=logstf,
        log_listener=listener,
    )
    cog._live_monitor_initial_delay = 0.0

    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 777
    channel.name = "pugbot"
    channel.guild = guild
    state = ChannelPugState(session=session)

    caplog.set_level(logging.INFO, logger="tf2_pug_bot.bot.pug_cog")
    task = asyncio.create_task(
        cog._monitor_live_match(
            channel,
            state,
            server,
            log_title="FrogPUG #55-1",
            winning_map="koth_product_final",
        )
    )
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        for _ in range(50):
            if rcon.add_logaddress.await_count > 0:
                break
            await asyncio.sleep(0.02)
        assert rcon.add_logaddress.await_count == 1
        rcon.add_logaddress.assert_awaited_once_with(server, "127.0.0.1", listener.bound_port)

        sock.sendto(
            b'\xff\xff\xff\xffSsec42L 12/30/2026 - 11:45:00: World triggered "Round_Start"\n\x00',
            ("127.0.0.1", listener.bound_port),
        )
        await asyncio.sleep(0.1)

        # log_only must NOT move players on UDP event, only log the detection
        assert m1.move_to.await_count == 0
        assert m2.move_to.await_count == 0
        assert any("[log_only] Match start detected" in rec.message for rec in caplog.records)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        sock.close()
        listener.close()

    rcon.remove_logaddress.assert_awaited_once_with(server, "127.0.0.1", bound_port)


async def test_monitor_match_start_mode_moves_teams_once_on_udp_event(
    tmp_path: Path,
) -> None:
    listener = SrcdsLogListener(bind_host="127.0.0.1", port=0)
    await listener.start()
    assert listener.bound_port is not None
    bound_port = listener.bound_port

    session, guild, m1, m2, blu_vc = _make_live_session_and_guild()
    server = ServerInfo(
        reservation_id=56,
        server_name="AU Test #2",
        ip_and_port="127.0.0.1:27116",
        password="pw",
        rcon="rc",
        sdr_ip_and_port="162.254.199.10:42809",
    )
    session.mark_live(server)

    cfg = BotConfig(
        lobby_voice_channel_id=10,
        blu_voice_channel_id=20,
        red_voice_channel_id=30,
        rcon_log_host="127.0.0.1",
        rcon_log_port=listener.bound_port,
        vc_move_mode="match_start",
        match_poll_interval=60,
    )
    rcon = MagicMock()
    rcon.set_logstf_tag = AsyncMock(return_value=[])
    rcon.get_logsecret = AsyncMock(return_value="sec99")
    rcon.add_logaddress = AsyncMock(return_value=[])
    rcon.remove_logaddress = AsyncMock(return_value=[])

    serveme = MagicMock()
    serveme.check_reservation = AsyncMock(return_value=(True, None))
    logstf = MagicMock()
    logstf.find_match_log = AsyncMock(return_value=None)

    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=serveme,
        rcon=rcon,
        history=PugHistoryStore(tmp_path / "history.json"),
        logstf=logstf,
        log_listener=listener,
    )
    cog._live_monitor_initial_delay = 0.0

    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 778
    channel.name = "pugbot"
    channel.guild = guild
    state = ChannelPugState(session=session)

    task = asyncio.create_task(
        cog._monitor_live_match(
            channel,
            state,
            server,
            log_title="FrogPUG #56-1",
            winning_map="pl_upward_f12",
        )
    )
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        for _ in range(50):
            if rcon.add_logaddress.await_count > 0:
                break
            await asyncio.sleep(0.02)
        assert rcon.add_logaddress.await_count == 1

        dest = ("127.0.0.1", listener.bound_port)
        sock.sendto(
            b'\xff\xff\xff\xffSsec99L 12/30/2026 - 11:45:00: World triggered "Round_Setup_Begin"\n\x00',
            dest,
        )
        # Subsequent Round_Start should not trigger a duplicate VC move
        sock.sendto(
            b'\xff\xff\xff\xffSsec99L 12/30/2026 - 11:46:00: World triggered "Round_Start"\n\x00',
            dest,
        )
        await asyncio.sleep(0.1)

        m1.move_to.assert_awaited_once_with(blu_vc, reason="TF2 Highlander PUG started")
        assert m2.move_to.await_count == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        sock.close()
        listener.close()
