"""Unit tests for the tf2esports.com status push cog."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
from aiohttp import web

from tf2_pug_bot.bot.pug_cog import ChannelPugState
from tf2_pug_bot.bot.status_push import StatusPushCog
from tf2_pug_bot.config import BotConfig
from tf2_pug_bot.pug.engine import PugSession
from tf2_pug_bot.pug.models import Player, PugPhase


def _make_channel(
    channel_id: int,
    *,
    name: str = "pugbot",
    guild_name: str = "FrogPUG",
    vanity_url: str | None = None,
    invite_url: str = "https://discord.gg/auto123",
    create_invite_error: Exception | None = None,
) -> MagicMock:
    guild = MagicMock(spec=discord.Guild)
    guild.name = guild_name
    guild.vanity_url = vanity_url

    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.name = name
    channel.guild = guild
    channel.jump_url = f"https://discord.com/channels/100/{channel_id}"

    if create_invite_error is not None:
        channel.create_invite = AsyncMock(side_effect=create_invite_error)
    else:
        invite = MagicMock()
        invite.url = invite_url
        channel.create_invite = AsyncMock(return_value=invite)
    return channel


def _make_pugs(config: BotConfig) -> SimpleNamespace:
    return SimpleNamespace(
        config=config,
        channels={},
        live_matches={},
    )


def _make_session(
    team_size: int = 2,
    *,
    phase: PugPhase = PugPhase.QUEUE,
    player_count: int = 0,
    selected_map: str | None = None,
) -> ChannelPugState:
    session = PugSession(team_size=team_size)
    for uid in range(1, player_count + 1):
        session.players[uid] = Player(uid, f"Player{uid}")
    session.phase = phase
    session.selected_map = selected_map
    return ChannelPugState(session=session)


def test_payload_across_phases_and_cancelled_sessions() -> None:
    cfg = BotConfig(team_size=2, tf2esports_region="AU", tf2esports_format="Highlander")
    pugs = _make_pugs(cfg)
    cog = StatusPushCog(MagicMock(), pugs)  # type: ignore[arg-type]
    ch_id = 12345

    # 1) Normal filling queue
    pugs.channels[ch_id] = _make_session(2, phase=PugPhase.QUEUE, player_count=3)
    body = cog.payload(ch_id, "FrogPUG", "https://discord.gg/frog")
    assert body == {
        "id": "12345",
        "name": "FrogPUG",
        "url": "https://discord.gg/frog",
        "region": "AU",
        "format": "Highlander",
        "queued": 3,
        "capacity": 4,
        "state": "queue",
        "games": [],
    }

    # 2) Active match in draft with a held Next Queue -> reports active draft state
    pugs.live_matches[ch_id] = _make_session(
        2, phase=PugPhase.DRAFT_PLAYER_PICK, player_count=4
    )
    pugs.channels[ch_id] = _make_session(2, phase=PugPhase.QUEUE, player_count=1)
    body = cog.payload(ch_id, "FrogPUG", "https://discord.gg/frog")
    assert body is not None
    assert body["queued"] == 4
    assert body["state"] == "draft_player_pick"
    assert body["games"] == []

    # 3) Active match in BOOKING -> still reports booking, not a live game yet
    pugs.live_matches[ch_id] = _make_session(
        2, phase=PugPhase.BOOKING, player_count=4, selected_map="pl_upward_f12"
    )
    body = cog.payload(ch_id, "FrogPUG", "https://discord.gg/frog")
    assert body is not None
    assert body["queued"] == 4
    assert body["state"] == "booking"
    assert body["games"] == []

    # 4) Active match LIVE with Next Queue -> Next Queue count + live game map
    pugs.live_matches[ch_id] = _make_session(
        2, phase=PugPhase.LIVE, player_count=4, selected_map="pl_upward_f12"
    )
    pugs.channels[ch_id] = _make_session(2, phase=PugPhase.QUEUE, player_count=2)
    body = cog.payload(ch_id, "FrogPUG", "https://discord.gg/frog")
    assert body is not None
    assert body["queued"] == 2
    assert body["state"] == "queue"
    assert body["games"] == [{"map": "pl_upward_f12"}]

    # 5) Active match LIVE with cancelled Next Queue -> ignores stale cancelled players
    pugs.channels[ch_id] = _make_session(2, phase=PugPhase.CANCELLED, player_count=3)
    body = cog.payload(ch_id, "FrogPUG", "https://discord.gg/frog")
    assert body is not None
    assert body["queued"] == 0
    assert body["state"] is None
    assert body["games"] == [{"map": "pl_upward_f12"}]

    # 6) Cancelled queue only (no active match) -> None (skipped)
    pugs.live_matches.clear()
    assert cog.payload(ch_id, "FrogPUG", "https://discord.gg/frog") is None


async def test_invite_priority_and_ttl_recovery(monkeypatch) -> None:
    now = [1000.0]
    monkeypatch.setattr("tf2_pug_bot.bot.status_push.time.monotonic", lambda: now[0])

    # Custom invite_url takes top priority and avoids Discord invite API calls
    cfg_custom = BotConfig(tf2esports_invite_url="https://discord.gg/custom")
    cog_custom = StatusPushCog(MagicMock(), _make_pugs(cfg_custom))  # type: ignore[arg-type]
    ch = _make_channel(10, vanity_url="https://discord.gg/vanity")
    assert await cog_custom.invite(ch) == "https://discord.gg/custom"
    ch.create_invite.assert_not_awaited()

    # Without custom URL: uses vanity URL dynamically, falls back to create_invite,
    # and recovers from transient HTTPException after fallback TTL expires
    cfg = BotConfig()
    cog = StatusPushCog(
        MagicMock(),
        _make_pugs(cfg),  # type: ignore[arg-type]
        invite_cache_ttl=100.0,
        invite_fallback_ttl=20.0,
    )
    resp = MagicMock()
    resp.status = 403
    resp.reason = "Forbidden"
    http_err = discord.Forbidden(resp, "Missing Permissions")
    ch2 = _make_channel(20, vanity_url=None, create_invite_error=http_err)

    # First attempt fails -> returns jump_url and caches fallback for fallback TTL
    assert await cog.invite(ch2) == ch2.jump_url
    assert ch2.create_invite.await_count == 1

    # Within fallback TTL -> does not spam Discord API
    now[0] += 10.0
    assert await cog.invite(ch2) == ch2.jump_url
    assert ch2.create_invite.await_count == 1

    # After fallback TTL expires and permission is granted -> creates invite with reason
    now[0] += 15.0
    created_invite = MagicMock(url="https://discord.gg/recovered")
    ch2.create_invite = AsyncMock(return_value=created_invite)
    assert await cog.invite(ch2) == "https://discord.gg/recovered"
    ch2.create_invite.assert_awaited_once_with(
        unique=False, reason="tf2esports.com live PUG listing"
    )

    # Cached within invite_cache_ttl
    now[0] += 50.0
    assert await cog.invite(ch2) == "https://discord.gg/recovered"
    assert ch2.create_invite.await_count == 1

    # If guild gains a vanity URL later, switches to it immediately
    ch2.guild.vanity_url = "https://discord.gg/newvanity"
    assert await cog.invite(ch2) == "https://discord.gg/newvanity"


async def test_push_scopes_to_pug_channel_id_and_skips_cancelled() -> None:
    received: list[dict] = []
    app = web.Application()

    async def handle_post(req: web.Request) -> web.Response:
        received.append(await req.json())
        return web.json_response({"ok": True})

    app.router.add_post("/api/leaderboard/pug-queues", handle_post)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

    main_ch = _make_channel(1001, name="pugbot", vanity_url="https://discord.gg/frog")
    test_ch = _make_channel(2002, name="bot-test", vanity_url=None)
    bot = MagicMock()
    bot.get_channel.side_effect = lambda cid: {1001: main_ch, 2002: test_ch}.get(cid)

    cfg = BotConfig(team_size=9, pug_channel_id=1001)
    pugs = _make_pugs(cfg)
    pugs.channels[1001] = _make_session(9, phase=PugPhase.QUEUE, player_count=6)
    pugs.channels[2002] = _make_session(9, phase=PugPhase.QUEUE, player_count=2)

    cog = StatusPushCog(
        bot,
        pugs,  # type: ignore[arg-type]
        status_url=f"http://127.0.0.1:{port}/api/leaderboard/pug-queues",
    )
    try:
        await cog.push()
        assert len(received) == 1
        assert received[0]["id"] == "1001"
        assert received[0]["queued"] == 6
        assert received[0]["capacity"] == 18
        # Private/extra channel was never touched or given an invite
        test_ch.create_invite.assert_not_awaited()

        # Reuses same ClientSession across ticks
        first_session = cog._session
        assert first_session is not None and not first_session.closed
        await cog.push()
        assert cog._session is first_session
        assert len(received) == 2

        # Cancelled main channel is skipped completely
        pugs.channels[1001] = _make_session(9, phase=PugPhase.CANCELLED, player_count=6)
        await cog.push()
        assert len(received) == 2
    finally:
        await cog.cog_unload()
        assert cog._session is None or cog._session.closed
        await runner.cleanup()


async def test_push_isolates_errors_and_deduplicates_warning_logs(caplog) -> None:
    fail_ids: set[str] = {"101"}
    received: list[dict] = []
    app = web.Application()

    async def handle_post(req: web.Request) -> web.Response:
        data = await req.json()
        if data["id"] in fail_ids:
            return web.Response(status=500, text="boom")
        received.append(data)
        return web.json_response({"ok": True})

    app.router.add_post("/api/leaderboard/pug-queues", handle_post)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

    ch1 = _make_channel(101, name="pug-1", vanity_url="https://discord.gg/one")
    ch2 = _make_channel(102, name="pug-2", vanity_url="https://discord.gg/two")
    bot = MagicMock()
    bot.get_channel.side_effect = lambda cid: {101: ch1, 102: ch2}.get(cid)

    cfg = BotConfig(team_size=9, pug_channel_id=None)
    pugs = _make_pugs(cfg)
    pugs.channels[101] = _make_session(9, phase=PugPhase.QUEUE, player_count=1)
    pugs.channels[102] = _make_session(9, phase=PugPhase.QUEUE, player_count=2)

    cog = StatusPushCog(
        bot,
        pugs,  # type: ignore[arg-type]
        status_url=f"http://127.0.0.1:{port}/api/leaderboard/pug-queues",
    )
    try:
        with caplog.at_level(logging.INFO, logger="tf2_pug_bot.bot.status_push"):
            # First failure logs one WARNING for #pug-1, while #pug-2 still succeeds
            await cog.push()
            assert [r["id"] for r in received] == ["102"]
            warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
            assert len(warnings) == 1

            # Second consecutive failure does not emit another WARNING
            await cog.push()
            warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
            assert len(warnings) == 1
            assert [r["id"] for r in received] == ["102", "102"]

            # Once #pug-1 recovers, logs INFO recovery and succeeds
            fail_ids.clear()
            await cog.push()
            infos = [r for r in caplog.records if r.levelno == logging.INFO]
            assert any("recovered" in r.message for r in infos)
            assert received[-2]["id"] == "101"
            assert received[-1]["id"] == "102"
    finally:
        await cog.cog_unload()
        await runner.cleanup()
