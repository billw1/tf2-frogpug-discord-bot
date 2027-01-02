"""Unit tests for PugCog task cancellation safety."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import MagicMock

from tf2_pug_bot.bot.pug_cog import ChannelPugState, PugCog, is_stale_pug_message
from tf2_pug_bot.config import BotConfig
from tf2_pug_bot.pug.engine import PugSession
from tf2_pug_bot.pug.history import PugHistoryStore
from tf2_pug_bot.serveme.client import ServemeClient
from tf2_pug_bot.serveme.rcon import SourceRconClient


async def test_cancel_timer_and_monitor_do_not_self_cancel(tmp_path: Path) -> None:
    cog = PugCog(
        bot=MagicMock(),
        config=BotConfig(),
        serveme=ServemeClient(api_key=""),
        rcon=SourceRconClient(),
        history=PugHistoryStore(tmp_path / "history.json"),
    )
    state = ChannelPugState(session=PugSession(team_size=2))
    completed = False

    async def timer_coro() -> None:
        nonlocal completed
        cog._cancel_timer(state)
        # If the task cancelled itself, this await would raise CancelledError!
        await asyncio.sleep(0)
        completed = True

    state.timer_task = asyncio.create_task(timer_coro())
    await state.timer_task
    assert completed is True

    monitor_completed = False

    async def monitor_coro() -> None:
        nonlocal monitor_completed
        cog._cancel_monitor(state)
        await asyncio.sleep(0)
        monitor_completed = True

    state.monitor_task = asyncio.create_task(monitor_coro())
    await state.monitor_task
    assert monitor_completed is True


def test_is_stale_pug_message_preserves_finished_archives() -> None:
    bot_id = 999

    def _fake_msg(
        author_id: int,
        title: str | None,
        has_components: bool = False,
        content: str = "",
    ):
        msg = MagicMock()
        msg.author.id = author_id
        msg.content = content
        msg.components = [MagicMock()] if has_components else []
        if title is not None:
            embed = MagicMock()
            embed.title = title
            msg.embeds = [embed]
        else:
            msg.embeds = []
        return msg

    # Finished archive messages MUST be preserved
    assert (
        is_stale_pug_message(
            _fake_msg(bot_id, "🏁 Finished — pl_upward_f12 (🔓 Unrestricted)"),
            bot_id,
        )
        is False
    )
    # Other users' messages or ordinary plain text messages MUST be preserved
    assert is_stale_pug_message(_fake_msg(123, "Highlander PUG (0/18)"), bot_id) is False
    assert is_stale_pug_message(_fake_msg(bot_id, None, content="Hello"), bot_id) is False

    # Stale active / cancelled / temporary ping messages MUST be cleaned up
    assert is_stale_pug_message(_fake_msg(bot_id, "Highlander PUG (3/18)", True), bot_id) is True
    assert is_stale_pug_message(_fake_msg(bot_id, "Next Highlander PUG (3/18)", True), bot_id) is True
    assert is_stale_pug_message(_fake_msg(bot_id, "Draft — 🔒 Restricted", True), bot_id) is True
    assert is_stale_pug_message(_fake_msg(bot_id, "Live — koth_product_final (🔓 Unrestricted)", True), bot_id) is True
    assert is_stale_pug_message(_fake_msg(bot_id, "PUG Cancelled", False), bot_id) is True
    assert is_stale_pug_message(_fake_msg(bot_id, None, content="<@1> — **your turn**"), bot_id) is True


def test_cli_timer_bar_and_draft_class_hints() -> None:
    from tf2_pug_bot.bot.embeds import format_draft_class_hints, format_timer_bar
    from tf2_pug_bot.pug.models import Player, PugMode, TF2Class

    assert format_timer_bar(1060, 60, now=1000) == "`[████████████]` <t:1060:R>"
    assert format_timer_bar(1060, 60, now=1030) == "`[██████░░░░░░]` <t:1060:R>"
    assert format_timer_bar(1060, 60, now=1060) == "`[░░░░░░░░░░░░]` <t:1060:R>"

    # Restricted PUG: Tadpole picked Pyro; BLU already took Soldier; Player has ⛔scout, ⛔pyro, ⛔soldier
    session = PugSession(team_size=3)
    session.mode = PugMode.RESTRICTED
    tad = Player(10, "Tad", is_tadpole=True)
    cap = Player(1, "Cap", is_experienced=True)
    candidate = Player(
        2,
        "Main",
        is_experienced=True,
        banned_classes=frozenset({TF2Class.SCOUT, TF2Class.PYRO, TF2Class.SOLDIER}),
    )
    session.blu.roster[TF2Class.SOLDIER] = cap
    session.red.roster[TF2Class.PYRO] = tad
    session.active_team_name = "BLU"

    # Scout is open & unbanned -> ⭐ Scout; Pyro is Tadpole-banned -> ⛔ Pyro; Soldier already taken on BLU -> hidden!
    assert format_draft_class_hints(candidate, session) == "⭐ Scout · ⛔ Pyro"

    # Unrestricted PUG: Pyro is NOT banned, so both open strong classes (Pyro, Scout) show as ⭐
    session.mode = PugMode.UNRESTRICTED
    assert format_draft_class_hints(candidate, session) == "⭐ Pyro, Scout"


def test_pug_host_permissions_and_public_stv_vs_private_sdr(tmp_path: Path) -> None:
    from tf2_pug_bot.bot.embeds import build_pug_embed
    from tf2_pug_bot.pug.models import ServerInfo

    cog = PugCog(
        bot=MagicMock(),
        config=BotConfig(pug_host_role_name="Pug Hosts"),
        serveme=ServemeClient(api_key=""),
        rcon=SourceRconClient(),
        history=PugHistoryStore(tmp_path / "history.json"),
    )

    def _member(is_admin: bool, role_names: list[str]):
        m = MagicMock()
        m.guild_permissions.administrator = is_admin
        roles = []
        for name in role_names:
            r = MagicMock()
            r.name = name
            roles.append(r)
        m.roles = roles
        return m

    assert cog._is_pug_host_or_admin(_member(True, [])) is True
    assert cog._is_pug_host_or_admin(_member(False, ["Pug Hosts"])) is True
    assert cog._is_pug_host_or_admin(_member(False, ["pug hosts"])) is True
    assert cog._is_pug_host_or_admin(_member(False, ["Experienced"])) is False

    srv = ServerInfo(
        reservation_id=10,
        server_name="ozfortress #01",
        ip_and_port="ozfortress.serveme.tf:27015",
        password="abc",
        rcon="xyz",
        stv_connect="connect ozfortress.serveme.tf:27020; password tv",
        sdr_ip_and_port="162.254.199.22:42808",
        sdr_stv_connect="connect 162.254.199.22:42809; password tv",
    )
    # Player connect block has Direct + SDR, NO STV
    block = cog._format_connect_block(srv)
    assert "connect ozfortress.serveme.tf:27015; password abc" in block
    assert "connect 162.254.199.22:42808; password abc" in block
    assert "STV" not in block

    # Public Live embed has STV (and SDR STV), NO player password
    session = PugSession(team_size=2)
    session.selected_map = "pl_upward_f12"
    session.mark_live(srv)
    embed = build_pug_embed(session)
    assert embed.description is not None
    assert "connect ozfortress.serveme.tf:27020; password tv" in embed.description
    assert "connect 162.254.199.22:42809; password tv" in embed.description
    assert "password abc" not in embed.description


def test_class_emoji_mode_resolution_and_rendering() -> None:
    from tf2_pug_bot.bot.embeds import (
        build_pug_embed,
        format_draft_class_hints,
        resolve_class_emojis,
    )
    from tf2_pug_bot.pug.models import Player, PugMode, PugPhase, TF2Class

    guild = MagicMock()
    emoji_names = [
        "scout",
        "soldier",
        "pyro",
        "demo",
        "heavy",
        "engi",
        "medic",
        "sniper",
        "spy",
    ]
    fake_emojis = []
    for idx, name in enumerate(emoji_names, start=100):
        e = MagicMock()
        e.name = name
        e.__str__.return_value = f"<:{name}:{idx}>"
        fake_emojis.append(e)
    guild.emojis = fake_emojis

    # Off by default
    assert resolve_class_emojis(guild, BotConfig(class_emoji_mode=False)) == {}

    # Enabled -> resolves all 9 classes
    resolved = resolve_class_emojis(guild, BotConfig(class_emoji_mode=True))
    assert len(resolved) == 9
    assert resolved[TF2Class.DEMOMAN] == "<:demo:103>"
    assert resolved[TF2Class.ENGINEER] == "<:engi:105>"

    # Renders emojis in roster + draft hints + Tadpole classes
    session = PugSession(team_size=3)
    session.mode = PugMode.RESTRICTED
    session.phase = PugPhase.DRAFT_PLAYER_PICK
    cap = Player(1, "Cap", is_experienced=True)
    tad = Player(2, "Tad", is_tadpole=True)
    candidate = Player(
        3,
        "Main",
        is_experienced=True,
        banned_classes=frozenset({TF2Class.SCOUT, TF2Class.ENGINEER}),
    )
    session.players = {1: cap, 2: tad, 3: candidate}
    session.blu.captain_id = 1
    session.blu.roster[TF2Class.DEMOMAN] = cap
    session.red.roster[TF2Class.ENGINEER] = tad
    session.unpicked_ids = [3]

    hints = format_draft_class_hints(candidate, session, class_emojis=resolved)
    assert hints == "⭐ <:scout:100> · ⛔ <:engi:105>"

    embed = build_pug_embed(session, class_emojis=resolved)
    blu_field = next(f for f in embed.fields if f.name == "🔵 BLU")
    assert "<:demo:103> <@1>" in (blu_field.value or "")
    assert "**Demoman:**" not in (blu_field.value or "")
    tad_field = next(f for f in embed.fields if f.name == "🐸 Tadpole Classes")
    assert tad_field.value == "<:engi:105>"


def test_draft_order_bar_visualization() -> None:
    from tf2_pug_bot.bot.embeds import build_pug_embed, format_draft_order_bar
    from tf2_pug_bot.pug.models import DraftOrder, Player, PugMode, PugPhase

    # Standard 9v9 snake draft at pick 4/16 (grouped into 4-pick chunks)
    session = PugSession(team_size=9, draft_order=DraftOrder.SNAKE)
    session.mode = PugMode.UNRESTRICTED
    session.phase = PugPhase.DRAFT_PLAYER_PICK
    session.draft_picks_made = 3
    session.blu.captain_id = 1
    session.players = {i: Player(i, f"P{i}") for i in range(1, 19)}
    session.unpicked_ids = list(range(6, 19))
    counter, strip = format_draft_order_bar(session)
    assert counter == "Pick 4/16"
    assert strip == "✓✓✓**[🔵]** 🔵🔴🔴🔵 🔵🔴🔴🔵 🔵🔴🔴🔵"

    # Embed description shows clean counter + strip (prompts & timers live in ping message)
    embed = build_pug_embed(session)
    assert f"**{counter}**\n{strip}" in (embed.description or "")

    # Pending in-flight class pick renders ⏳ at its pick slot
    session.pending_class_picks = {"RED": 5}
    session.pending_pick_indices = {"RED": 2}
    assert format_draft_order_bar(session) == (
        "Pick 4/16",
        "✓✓⏳**[🔵]** 🔵🔴🔴🔵 🔵🔴🔴🔵 🔵🔴🔴🔵",
    )
    session.pending_class_picks.clear()
    session.pending_pick_indices.clear()

    # Restricted snake with 3 (odd) Tadpoles shows │ reset marker + 4-pick chunks after
    session.mode = PugMode.RESTRICTED
    session.draft_tadpole_count = 3
    session.draft_picks_made = 0
    assert format_draft_order_bar(session) == (
        "Pick 1/16",
        "**[🔵]**🔴🔴 │ 🔴🔵🔵🔴 🔴🔵🔵🔴 🔴🔵🔵🔴 🔵",
    )
    session.draft_picks_made = 3
    assert format_draft_order_bar(session) == (
        "Pick 4/16",
        "✓✓✓ │ **[🔴]**🔵🔵🔴 🔴🔵🔵🔴 🔴🔵🔵🔴 🔵",
    )


async def test_sim_driver_does_not_rebuild_view_on_human_turn(monkeypatch) -> None:
    from tf2_pug_bot.bot.views import DraftClassView, DraftPlayerView
    from tf2_pug_bot.pug.models import Player, PugMode, PugPhase, TF2Class

    cog = PugCog(
        bot=MagicMock(),
        config=BotConfig(dev_mode=True),
        serveme=MagicMock(),
        rcon=MagicMock(),
        history=MagicMock(),
    )

    session = PugSession(team_size=2)
    session.mode = PugMode.RESTRICTED
    session.phase = PugPhase.DRAFT_PLAYER_PICK
    session.players = {
        1: Player(1, "HumanCap"),
        -1: Player(-1, "SimCap"),
        -2: Player(-2, "SimTadpole", is_tadpole=True),
        -3: Player(-3, "SimOther"),
    }
    session.blu.captain_id = 1
    session.red.captain_id = -1
    session.blu.roster[TF2Class.SCOUT] = session.players[1]
    session.red.roster[TF2Class.SCOUT] = session.players[-1]
    session.unpicked_ids = [-2, -3]
    session.active_team_name = "BLU"

    state = ChannelPugState(session=session)
    channel = MagicMock()
    channel.id = 42

    refresh_called = False

    async def _fake_refresh(*args, **kwargs) -> None:
        nonlocal refresh_called
        refresh_called = True

    async def _fast_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(cog, "_refresh_message", _fake_refresh)
    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    # Human's turn -> _drive_sim_players must NOT call _refresh_message (which would
    # replace the open dropdown while the human is choosing a Tadpole)
    await cog._drive_sim_players(channel, state)
    assert refresh_called is False

    # Draft select menus use deterministic custom_ids & lead with the person's name
    dpv1 = DraftPlayerView(cog, 42, session)
    dpv2 = DraftPlayerView(cog, 42, session)
    assert dpv1.children[0].custom_id == dpv2.children[0].custom_id == "pug_draft_player:42"
    assert dpv1.children[0].placeholder == "HumanCap — pick player (BLU · Tadpoles)"

    session.pending_class_picks = {"BLU": -2}
    dcv1 = DraftClassView(cog, 42, session)
    dcv2 = DraftClassView(cog, 42, session)
    assert dcv1.children[0].custom_id == dcv2.children[0].custom_id == "pug_draft_class:42:BLU"
    assert dcv1.children[0].placeholder == "SimTadpole — pick class (BLU)"


async def test_lobby_vc_status_formatting_and_dedup() -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.bot.voice import format_vc_status
    from tf2_pug_bot.pug.models import Player, PugPhase

    session = PugSession(team_size=9)
    assert format_vc_status(session) == "Queue: 0/18"

    session.add_player(Player(1, "P1"))
    assert format_vc_status(session) == "Queue: 1/18"

    session.phase = PugPhase.READY_UP
    session.ready_ids = {1}
    assert format_vc_status(session) == "Ready Up: 1/18"

    session.phase = PugPhase.DRAFT_PLAYER_PICK
    session.draft_picks_made = 3
    assert format_vc_status(session) == "Drafting (4/16)"

    session.phase = PugPhase.LIVE
    session.selected_map = "pl_upward_f12"
    assert format_vc_status(session) == "Live: pl_upward_f12"

    session.phase = PugPhase.CANCELLED
    assert format_vc_status(session) is None

    # Deduplication: calling _sync_vc_status twice with unchanged status edits VC once
    lobby_vc = MagicMock(spec=discord.VoiceChannel)
    lobby_vc.edit = AsyncMock()
    guild = MagicMock()
    guild.get_channel.return_value = lobby_vc

    cog = PugCog(
        bot=MagicMock(),
        config=BotConfig(pug_channel_id=55, lobby_voice_channel_id=999),
        serveme=MagicMock(),
        rcon=MagicMock(),
        history=MagicMock(),
    )
    session.phase = PugPhase.QUEUE
    await cog._sync_vc_status(guild, session)
    await cog._sync_vc_status(guild, session)
    lobby_vc.edit.assert_awaited_once_with(status="Queue: 1/18")

    # When the last member leaves the Lobby VC, Discord wipes its status -> re-apply it
    cog.channels[55] = ChannelPugState(session=session)
    lobby_vc.id = 999
    lobby_vc.members = []
    lobby_vc.guild = guild
    before = MagicMock(channel=lobby_vc)
    after = MagicMock(channel=None)

    orig_sleep = asyncio.sleep

    async def _no_sleep(_: float) -> None:
        return None

    asyncio.sleep = _no_sleep  # type: ignore[assignment]
    try:
        await cog.on_voice_state_update(MagicMock(), before, after)
    finally:
        asyncio.sleep = orig_sleep  # type: ignore[assignment]

    assert lobby_vc.edit.await_count == 2


async def test_queue_expiry_immunity_and_selective_nudge_pings() -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.bot.pug_cog import is_player_queue_immune
    from tf2_pug_bot.pug.models import Player

    cfg = BotConfig(
        lobby_voice_channel_id=999,
        queue_expire_timeout=5400,
        queue_nudge_grace=600,
    )

    def _member(
        status: discord.Status,
        *,
        vc_id: int | None = None,
        activity_name: str | None = None,
    ):
        m = MagicMock(spec=discord.Member)
        m.status = status
        if vc_id is not None:
            m.voice = MagicMock(channel=MagicMock(id=vc_id))
        else:
            m.voice = None
        if activity_name is not None:
            act = MagicMock()
            act.name = activity_name
            m.activities = [act]
        else:
            m.activities = []
        return m

    # Immune: Online, Lobby VC, or playing Team Fortress 2
    assert is_player_queue_immune(_member(discord.Status.online), cfg) is True
    assert is_player_queue_immune(_member(discord.Status.idle, vc_id=999), cfg) is True
    assert (
        is_player_queue_immune(
            _member(discord.Status.offline, activity_name="Team Fortress 2"), cfg
        )
        is True
    )
    # Not immune: Idle, DND, or Offline (when not in Lobby VC / not playing TF2)
    assert is_player_queue_immune(_member(discord.Status.idle), cfg) is False
    assert is_player_queue_immune(_member(discord.Status.dnd), cfg) is False
    assert is_player_queue_immune(_member(discord.Status.offline), cfg) is False

    # End-to-end sweep: Alice & Bob idle; Charlie online
    members = {
        1: _member(discord.Status.idle),
        2: _member(discord.Status.dnd),
        3: _member(discord.Status.online),
    }
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 77
    channel.guild = MagicMock()
    channel.guild.get_member.side_effect = lambda uid: members.get(uid)
    channel.guild.get_channel.return_value = None

    sent_pings: list[tuple[str, discord.AllowedMentions]] = []

    async def _fake_send(content: str = "", **kwargs):
        msg = MagicMock()
        msg.delete = AsyncMock()
        msg.edit = AsyncMock()
        if "allowed_mentions" in kwargs:
            sent_pings.append((content, kwargs["allowed_mentions"]))
        return msg

    channel.send = AsyncMock(side_effect=_fake_send)

    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=MagicMock(),
        rcon=MagicMock(),
        history=MagicMock(),
    )
    session = PugSession(team_size=9)
    session.add_player(Player(1, "Alice"))
    session.add_player(Player(2, "Bob"))
    session.add_player(Player(3, "Charlie"))
    state = ChannelPugState(
        session=session,
        message=MagicMock(edit=AsyncMock()),
        queue_last_active={1: 1000.0, 2: 1200.0, 3: 1000.0},
    )

    # At t=6400 (5400s after Alice joined): Alice is nudged, Bob & Charlie are not
    await cog._sweep_queue_expiry(channel, state, now=6400.0)
    assert set(state.queue_nudge_deadlines.keys()) == {1}
    assert len(sent_pings) == 1
    assert [u.id for u in sent_pings[0][1].users] == [1]

    # At t=6600 (5400s after Bob joined): Bob enters nudge too.
    # Message includes BOTH <@1> and <@2>, but allowed_mentions ONLY pings Bob (2)!
    await cog._sweep_queue_expiry(channel, state, now=6600.0)
    assert set(state.queue_nudge_deadlines.keys()) == {1, 2}
    assert len(sent_pings) == 2
    assert "<@1>" in sent_pings[1][0] and "<@2>" in sent_pings[1][0]
    assert [u.id for u in sent_pings[1][1].users] == [2]

    # Alice launches TF2 -> auto-confirmed on next sweep without dropping her
    members[1] = _member(discord.Status.idle, activity_name="Team Fortress 2")
    await cog._sweep_queue_expiry(channel, state, now=6700.0)
    assert 1 not in state.queue_nudge_deadlines
    assert 1 in session.players

    # Bob ignores nudge past grace deadline (6600 + 600 = 7200) -> removed from queue!
    await cog._sweep_queue_expiry(channel, state, now=7205.0)
    assert 2 not in session.players
    assert 1 in session.players
    assert 3 in session.players
    assert state.queue_nudge_deadlines == {}
    assert state.ping_message is None


async def test_live_discord_event_threshold_lifecycle_and_cleanup() -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.bot.events import LiveEventManager, format_live_event_title
    from tf2_pug_bot.pug.models import Player, PugPhase

    session = PugSession(team_size=9)
    for uid in range(1, 6):
        session.add_player(Player(uid, f"P{uid}"))

    # Below threshold (5 < 6) -> no event
    assert format_live_event_title(session, min_players=6) is None

    # Hits threshold (6 >= 6) -> active event title
    session.add_player(Player(6, "P6"))
    assert format_live_event_title(session, min_players=6) == "Highlander PUG (6/18)"

    # Active event lifecycle via LiveEventManager
    mgr = LiveEventManager(BotConfig(live_event_min_players=6))
    guild = MagicMock(spec=discord.Guild)
    guild.id = 100
    guild.name = "FrogPUGs"

    created_event = MagicMock(spec=discord.ScheduledEvent)
    created_event.status = discord.EventStatus.scheduled
    started_event = MagicMock(spec=discord.ScheduledEvent)
    started_event.status = discord.EventStatus.active
    started_event.edit = AsyncMock(return_value=started_event)
    started_event.end = AsyncMock()
    created_event.start = AsyncMock(return_value=started_event)
    guild.create_scheduled_event = AsyncMock(return_value=created_event)

    # 6 players -> creates & starts event
    await mgr.sync(guild, "pugbot", session)
    guild.create_scheduled_event.assert_awaited_once()
    created_event.start.assert_awaited_once()

    # Unchanged title -> deduped (no edit)
    await mgr.sync(guild, "pugbot", session)
    started_event.edit.assert_not_awaited()

    # 7th player joins -> updates event title
    session.add_player(Player(7, "P7"))
    await mgr.sync(guild, "pugbot", session)
    started_event.edit.assert_awaited_once_with(name="Highlander PUG (7/18)")

    # Drops back below threshold (5 players) -> ends event
    session.remove_player(7)
    session.remove_player(6)
    await mgr.sync(guild, "pugbot", session)
    started_event.end.assert_awaited_once()

    # Cleanup stale events on restart ignores human events, ends bot events
    bot_ev = MagicMock(spec=discord.ScheduledEvent)
    bot_ev.creator_id = 777
    bot_ev.name = "Highlander PUG (10/18)"
    bot_ev.status = discord.EventStatus.active
    bot_ev.end = AsyncMock()

    human_ev = MagicMock(spec=discord.ScheduledEvent)
    human_ev.creator_id = 123
    human_ev.name = "Tournament Finals"
    human_ev.status = discord.EventStatus.active
    human_ev.end = AsyncMock()

    guild.fetch_scheduled_events = AsyncMock(return_value=[bot_ev, human_ev])
    cleaned = await mgr.cleanup_stale(guild, bot_user_id=777)
    assert cleaned == 1
    bot_ev.end.assert_awaited_once()
    human_ev.end.assert_not_awaited()


async def test_live_role_sync_on_member_update_updates_queued_player() -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.pug.models import Player, TF2Class

    def _role(name: str):
        r = MagicMock()
        r.name = name
        return r

    def _member(uid: int, display_name: str, role_names: list[str], guild):
        m = MagicMock(spec=discord.Member)
        m.id = uid
        m.display_name = display_name
        m.roles = [_role(n) for n in role_names]
        m.guild = guild
        return m

    guild = MagicMock(spec=discord.Guild)
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 88
    channel.name = "pugbot"
    channel.guild = guild
    guild.get_channel.return_value = channel
    guild.emojis = []

    cog = PugCog(
        bot=MagicMock(),
        config=BotConfig(),
        serveme=MagicMock(),
        rcon=MagicMock(),
        history=MagicMock(),
    )
    session = PugSession(team_size=9)
    session.add_player(
        Player(10, "FrogPlayer", is_tadpole=True, is_experienced=True)
    )
    msg = MagicMock()
    msg.edit = AsyncMock()
    msg.delete = AsyncMock()
    state = ChannelPugState(session=session, message=msg)
    cog.channels[88] = state

    # Admin removes Tadpole role and adds ⛔scout while player is in queue
    before = _member(10, "FrogPlayer", ["Tadpole", "Experienced"], guild)
    after = _member(10, "FrogPlayer", ["Experienced", "⛔scout"], guild)

    await cog.on_member_update(before, after)

    synced = session.players[10]
    assert synced.is_tadpole is False
    assert synced.is_experienced is True
    assert synced.banned_classes == frozenset({TF2Class.SCOUT})
    msg.edit.assert_awaited_once()

    # Non-role/non-name updates (e.g. status only) are ignored without editing message
    await cog.on_member_update(after, after)
    assert msg.edit.await_count == 1


async def test_draft_overlap_selective_pings_and_view_layout() -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.bot.views import DraftView
    from tf2_pug_bot.pug.models import Player, PugMode, PugPhase, TF2Class

    cog = PugCog(
        bot=MagicMock(),
        config=BotConfig(draft_pick_timeout=120, class_pick_timeout=45),
        serveme=MagicMock(),
        rcon=MagicMock(),
        history=MagicMock(),
    )
    session = PugSession(team_size=3)
    session.mode = PugMode.UNRESTRICTED
    session.phase = PugPhase.DRAFT_PLAYER_PICK
    session.players = {
        1: Player(1, "CapBLU"),
        2: Player(2, "CapRED"),
        3: Player(3, "Alice"),
        4: Player(4, "Bob"),
        5: Player(5, "Charlie"),
        6: Player(6, "Dave"),
    }
    session.blu.captain_id = 1
    session.red.captain_id = 2
    session.blu.roster[TF2Class.SCOUT] = session.players[1]
    session.red.roster[TF2Class.SCOUT] = session.players[2]
    session.unpicked_ids = [3, 4, 5, 6]
    session.active_team_name = "BLU"

    sent: list[tuple[str, discord.AllowedMentions]] = []

    async def _fake_send(content: str = "", **kwargs):
        m = MagicMock()
        m.delete = AsyncMock()
        m.edit = AsyncMock()
        if "allowed_mentions" in kwargs:
            sent.append((content, kwargs["allowed_mentions"]))
        return m

    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 99
    channel.send = AsyncMock(side_effect=_fake_send)
    state = ChannelPugState(session=session)

    # Pick #1 starts: pings CapBLU (1)
    prompts1 = cog._sync_draft_deadlines(state, now=1000.0)
    await cog._sync_draft_ping_message(channel, state, prompts1)
    assert len(sent) == 1
    assert [u.id for u in sent[0][1].users] == [1]

    # CapBLU drafts Alice (3) -> overlap opens for CapRED (2) + Alice (3)!
    session.draft_player(1, 3)
    view = DraftView(cog, 99, session)
    assert len(view.children) == 2
    assert view.children[0].placeholder == "CapRED — pick player (RED)"
    assert view.children[1].placeholder == "Alice — pick class (BLU)"

    prompts2 = cog._sync_draft_deadlines(state, now=1005.0)
    await cog._sync_draft_ping_message(channel, state, prompts2)
    assert len(sent) == 2
    assert set(u.id for u in sent[1][1].users) == {2, 3}

    # CapRED drafts Bob (4) while Alice is still picking -> ONLY Bob (4) is pinged, NOT Alice (3)!
    session.draft_player(2, 4)
    prompts3 = cog._sync_draft_deadlines(state, now=1010.0)
    await cog._sync_draft_ping_message(channel, state, prompts3)
    assert len(sent) == 3
    assert "<@3>" in sent[2][0] and "<@4>" in sent[2][0]
    assert [u.id for u in sent[2][1].users] == [4]


async def test_queue_nudge_cleanup_retries_failed_delete_and_prunes_stale_entries() -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.pug.models import Player

    cfg = BotConfig(queue_expire_timeout=5400, queue_nudge_grace=600)
    idle_member = MagicMock(spec=discord.Member)
    idle_member.status = discord.Status.idle
    idle_member.voice = None
    idle_member.activities = []

    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 78
    channel.guild = MagicMock()
    channel.guild.get_member.return_value = idle_member
    channel.guild.get_channel.return_value = None

    ping_msg = MagicMock(spec=discord.Message)
    ping_msg.id = 555
    delete_attempts = 0

    async def _flaky_delete() -> None:
        nonlocal delete_attempts
        delete_attempts += 1
        if delete_attempts == 1:
            raise RuntimeError("transient Discord 503")

    ping_msg.delete = AsyncMock(side_effect=_flaky_delete)
    channel.send = AsyncMock(return_value=ping_msg)

    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=MagicMock(),
        rcon=MagicMock(),
        history=MagicMock(),
    )
    session = PugSession(team_size=9)
    session.add_player(Player(1, "Alice"))
    embed_msg = MagicMock(edit=AsyncMock())
    state = ChannelPugState(
        session=session,
        message=embed_msg,
        queue_last_active={1: 1000.0},
    )

    # 1. Alice gets nudged
    await cog._sweep_queue_expiry(channel, state, now=6400.0)
    assert state.ping_message is ping_msg
    assert 1 in state.queue_nudge_deadlines

    # 2. Alice expires, but ping_msg.delete() transiently fails on attempt 1
    await cog._sweep_queue_expiry(channel, state, now=7005.0)
    assert 1 not in session.players
    assert state.queue_nudge_deadlines == {}
    assert state.ping_message is None
    assert state.stale_ping_messages == [ping_msg]
    assert delete_attempts == 1

    # 3. Next sweep retries deleting the stale ping message and clears it
    await cog._sweep_queue_expiry(channel, state, now=7035.0)
    assert delete_attempts == 2
    assert state.stale_ping_messages == []

    # 4. Stale queue_nudge_deadlines entry for a player no longer in session is pruned & ping deleted
    stale_msg = MagicMock(spec=discord.Message)
    stale_msg.id = 777
    stale_msg.delete = AsyncMock()
    state.ping_message = stale_msg
    state.queue_nudge_deadlines[99] = 7000
    await cog._sweep_queue_expiry(channel, state, now=7065.0)
    assert state.queue_nudge_deadlines == {}
    assert state.ping_message is None
    stale_msg.delete.assert_awaited_once()


async def test_queue_expiry_sweeper_survives_transient_error_and_retries_embed_refresh(
    monkeypatch,
) -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.pug.models import Player

    cfg = BotConfig(queue_expire_timeout=5400, queue_nudge_grace=600)
    idle_member = MagicMock(spec=discord.Member)
    idle_member.status = discord.Status.idle
    idle_member.voice = None
    idle_member.activities = []

    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 79
    channel.guild = MagicMock()
    channel.guild.get_member.return_value = idle_member
    channel.guild.get_channel.return_value = None

    ping_msg = MagicMock(spec=discord.Message)
    ping_msg.id = 888
    ping_msg.delete = AsyncMock()

    embed_msg = MagicMock()
    edit_attempts = 0

    async def _flaky_edit(**kwargs) -> None:
        nonlocal edit_attempts
        edit_attempts += 1
        if edit_attempts == 1:
            raise RuntimeError("transient connection reset")

    embed_msg.edit = AsyncMock(side_effect=_flaky_edit)

    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=MagicMock(),
        rcon=MagicMock(),
        history=MagicMock(),
    )
    session = PugSession(team_size=9)
    session.add_player(Player(1, "Alice"))
    state = ChannelPugState(
        session=session,
        message=embed_msg,
        ping_message=ping_msg,
        queue_last_active={1: 1000.0},
        queue_nudge_deadlines={1: 7000},
    )

    ticks = 0

    async def _two_ticks(_: float) -> None:
        nonlocal ticks
        ticks += 1
        if ticks > 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", _two_ticks)
    monkeypatch.setattr("tf2_pug_bot.bot.pug_cog.time.time", lambda: 7005.0)

    cog._schedule_queue_expiry(channel, state)
    assert state.timer_task is not None
    await state.timer_task

    # Tick 1: Alice removed, ping deleted despite embed edit error, sweeper stayed alive!
    # Tick 2: Embed refresh retried and succeeded with Expired note!
    assert 1 not in session.players
    assert state.ping_message is None
    assert state.stale_ping_messages == []
    ping_msg.delete.assert_awaited_once()
    assert edit_attempts == 2
    assert state.pending_expired_names == []
    second_embed = embed_msg.edit.await_args_list[1].kwargs["embed"]
    assert "Expired: Alice" in (second_embed.footer.text or "")


async def test_map_vote_pings_all_real_players() -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.pug.models import Player, PugPhase

    cfg = BotConfig(map_vote_timeout=60)
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 80
    ping_msg = MagicMock(spec=discord.Message)
    ping_msg.delete = AsyncMock()
    channel.send = AsyncMock(return_value=ping_msg)

    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=MagicMock(),
        rcon=MagicMock(),
        history=MagicMock(),
    )
    session = PugSession(team_size=2)
    session.add_player(Player(101, "Alice"))
    session.add_player(Player(202, "Bob"))
    session.add_player(Player(-1, "Sim#1"))
    session.phase = PugPhase.MAP_VOTE
    session.map_pool = ["pl_upward", "koth_product_final"]

    embed_msg = MagicMock(edit=AsyncMock(), delete=AsyncMock())
    state = ChannelPugState(session=session, message=embed_msg)

    await cog._enter_phase(channel, state)
    cog._cancel_timer(state)

    embed_msg.delete.assert_awaited_once()
    ping_calls = [call for call in channel.send.await_args_list if call.args]
    assert len(ping_calls) == 1
    sent_text = ping_calls[0].args[0]
    assert "Map vote" in sent_text
    assert "<@101>" in sent_text
    assert "<@202>" in sent_text
    assert "<@-1>" not in sent_text
    assert state.ping_message is ping_msg


async def test_server_live_pings_all_real_players_when_dms_disabled() -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.pug.models import Player, PugPhase, ServerInfo

    cfg = BotConfig(dm_connect=False, mock_serveme=True)
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 81
    channel.name = "pugbot"
    channel.guild = MagicMock()
    channel.guild.id = 999
    channel.guild.voice_channels = []
    channel.guild.emojis = []
    ping_msg = MagicMock(spec=discord.Message)
    ping_msg.delete = AsyncMock()
    next_queue_msg = MagicMock(spec=discord.Message)
    next_queue_msg.edit = AsyncMock()
    next_queue_msg.delete = AsyncMock()
    channel.send = AsyncMock(side_effect=[ping_msg, next_queue_msg])

    fake_server = ServerInfo(
        reservation_id=1234,
        server_name="Mock AU Server",
        ip_and_port="127.0.0.1:27015",
        password="pw",
        rcon="rcon",
    )
    serveme = MagicMock()
    serveme.book_server = AsyncMock(return_value=fake_server)

    history = MagicMock()
    history.get_prev_med_ids.return_value = set()
    history.get_recent_maps.return_value = []
    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=serveme,
        rcon=MagicMock(),
        history=history,
    )
    session = PugSession(team_size=2)
    session.add_player(Player(101, "Alice"))
    session.add_player(Player(202, "Bob"))
    session.add_player(Player(-1, "Sim#1"))
    session.phase = PugPhase.BOOKING
    session.selected_map = "pl_upward"

    embed_msg = MagicMock(edit=AsyncMock())
    state = ChannelPugState(session=session, message=embed_msg)
    cog.channels[channel.id] = state

    await cog._book_and_go_live(channel, state)

    assert session.phase == PugPhase.LIVE
    assert cog.live_matches[channel.id] is state
    assert channel.id in cog.channels
    next_state = cog.channels[channel.id]
    assert next_state is not state
    assert next_state.session.phase == PugPhase.QUEUE
    assert next_state.session.defer_ready_up is True
    assert channel.send.await_count == 2
    sent_text = channel.send.await_args_list[0].args[0]
    assert "Server is live" in sent_text
    assert "pl_upward" in sent_text
    assert "<@101>" in sent_text
    assert "<@202>" in sent_text
    assert "<@-1>" not in sent_text
    assert state.ping_message is ping_msg
    cog._cancel_tasks(next_state)


async def test_finish_live_pug_skips_history_for_sim_players(tmp_path) -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.pug.models import Player, PugPhase, TF2Class

    cfg = BotConfig(dev_mode=True, mock_serveme=True)
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 82
    channel.guild = MagicMock()
    channel.guild.id = 999
    channel.guild.voice_channels = []
    channel.guild.emojis = []
    channel.send = AsyncMock(return_value=MagicMock(spec=discord.Message))

    history = PugHistoryStore(tmp_path / "history.json")
    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=MagicMock(),
        rcon=MagicMock(),
        history=history,
    )
    cog.open_new_queue = AsyncMock()

    session = PugSession(team_size=2)
    alice = Player(101, "Alice")
    sim = Player(-1, "Sim#1")
    session.add_player(alice)
    session.add_player(sim)
    session.blu.roster[TF2Class.MEDIC] = alice
    session.red.roster[TF2Class.MEDIC] = sim
    session.phase = PugPhase.LIVE
    session.selected_map = "pl_upward_f12"

    embed_msg = MagicMock(edit=AsyncMock())
    state = ChannelPugState(session=session, message=embed_msg)
    cog.live_matches[channel.id] = state

    await cog.finish_live_pug(channel, reason="Match ended.")

    assert history.get_recent_maps(999) == []
    assert history.get_prev_med_ids(999) == set()
    assert channel.id not in cog.live_matches


async def test_finish_live_pug_records_history_for_real_players(tmp_path) -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.pug.models import Player, PugPhase, TF2Class

    cfg = BotConfig(dev_mode=False, mock_serveme=True)
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 83
    channel.guild = MagicMock()
    channel.guild.id = 999
    channel.guild.voice_channels = []
    channel.guild.emojis = []
    channel.send = AsyncMock(return_value=MagicMock(spec=discord.Message))

    history = PugHistoryStore(tmp_path / "history.json")
    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=MagicMock(),
        rcon=MagicMock(),
        history=history,
    )
    cog.open_new_queue = AsyncMock()

    session = PugSession(team_size=2)
    alice = Player(101, "Alice")
    bob = Player(202, "Bob")
    session.add_player(alice)
    session.add_player(bob)
    session.blu.roster[TF2Class.MEDIC] = alice
    session.red.roster[TF2Class.MEDIC] = bob
    session.phase = PugPhase.LIVE
    session.selected_map = "pl_upward_f12"

    embed_msg = MagicMock(edit=AsyncMock())
    state = ChannelPugState(session=session, message=embed_msg)
    cog.live_matches[channel.id] = state

    await cog.finish_live_pug(channel, reason="Match ended.")

    assert history.get_recent_maps(999) == ["pl_upward_f12"]
    assert history.get_prev_med_ids(999) == {101, 202}
    assert channel.id not in cog.live_matches




def test_draft_embed_warns_captain_when_next_non_tadpole_forced_onto_demo_sniper() -> None:
    from tf2_pug_bot.bot.embeds import build_pug_embed
    from tf2_pug_bot.pug.models import Player, PugPhase, Team, TF2Class

    session = PugSession(team_size=9)
    for uid in range(1, 19):
        session.players[uid] = Player(
            uid, f"Player{uid}", is_tadpole=(uid in (17, 18))
        )
    session.blu = Team("BLU", captain_id=1)
    session.red = Team("RED", captain_id=2)
    session.blu.roster = {
        TF2Class.SCOUT: session.players[1],
        TF2Class.SOLDIER: session.players[3],
        TF2Class.PYRO: session.players[4],
        TF2Class.HEAVY: session.players[5],
        TF2Class.ENGINEER: session.players[6],
        TF2Class.SPY: session.players[7],
    }
    session.red.roster = {
        TF2Class.SCOUT: session.players[2],
        TF2Class.SOLDIER: session.players[8],
        TF2Class.PYRO: session.players[9],
        TF2Class.DEMOMAN: session.players[10],
        TF2Class.HEAVY: session.players[11],
        TF2Class.ENGINEER: session.players[12],
        TF2Class.SNIPER: session.players[13],
        TF2Class.SPY: session.players[14],
    }
    # BLU has Demo, Sniper, Medic open (slots_after=2) with 2 non-Tadpoles (15, 16) + 2 Tadpoles (17, 18)
    session.unpicked_ids = [15, 16, 17, 18]
    session.active_team_name = "BLU"
    session.draft_picks_made = 12  # BLU's turn in snake
    session.phase = PugPhase.DRAFT_PLAYER_PICK

    embed = build_pug_embed(session)
    assert embed.description is not None
    assert (
        "⚠️ **BLU**'s next non-Tadpole pick must play **Demoman / Sniper** "
        "(Tadpoles can't play Demo/Sniper)"
    ) in embed.description

    # After BLU fills Demoman with 15, only 16 (non-Tadpole) + 17, 18 (Tadpoles) remain -> Sniper only
    session.blu.roster[TF2Class.DEMOMAN] = session.players[15]
    session.unpicked_ids.remove(15)
    embed_sniper = build_pug_embed(session)
    assert embed_sniper.description is not None
    assert (
        "⚠️ **BLU**'s next non-Tadpole pick must play **Sniper** "
        "(Tadpoles can't play Demo/Sniper)"
    ) in embed_sniper.description

    # When allow_tadpole_demo_sniper is True, no warning is shown
    session.allow_tadpole_demo_sniper = True
    embed_no_warn = build_pug_embed(session)
    assert embed_no_warn.description is not None
    assert "must play" not in embed_no_warn.description


def _make_fake_member(uid: int, name: str, *, is_admin: bool = False):
    import discord

    m = MagicMock(spec=discord.Member)
    m.id = uid
    m.display_name = name
    m.mention = f"<@{uid}>"
    m.roles = []
    m.guild_permissions = MagicMock(administrator=is_admin)
    m.send = MagicMock()
    return m


def _make_fake_interaction(channel, user):
    from unittest.mock import AsyncMock

    import discord

    inter = MagicMock(spec=discord.Interaction)
    inter.channel = channel
    inter.user = user
    inter.response = MagicMock()
    inter.response.defer = AsyncMock()
    inter.response.send_message = AsyncMock()
    inter.followup = MagicMock()
    inter.followup.send = AsyncMock()
    return inter


async def test_live_match_next_queue_blocks_live_players_and_auto_starts_ready_up(
    tmp_path: Path,
) -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.bot.embeds import build_pug_embed
    from tf2_pug_bot.pug.models import Player, PugPhase, ServerInfo, TF2Class

    cfg = BotConfig(team_size=2, mock_serveme=True, queue_expire_timeout=0)
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 90
    channel.name = "pugbot"
    channel.guild = MagicMock()
    channel.guild.id = 500
    channel.guild.emojis = []
    channel.guild.get_channel.return_value = None
    channel.guild.get_member.return_value = None
    channel.send = AsyncMock(
        side_effect=lambda *a, **kw: MagicMock(
            spec=discord.Message, edit=AsyncMock(), delete=AsyncMock()
        )
    )

    history = PugHistoryStore(tmp_path / "history.json")
    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=MagicMock(),
        rcon=MagicMock(),
        history=history,
    )

    live_session = PugSession(team_size=2)
    for uid in (1, 2, 3, 4):
        live_session.players[uid] = Player(uid, f"Live{uid}")
    live_session.blu.roster[TF2Class.MEDIC] = live_session.players[1]
    live_session.red.roster[TF2Class.MEDIC] = live_session.players[2]
    live_session.selected_map = "pl_upward_f12"
    live_session.mark_live(
        ServerInfo(1, "AU #1", "127.0.0.1:27015", "pw", "rcon")
    )
    live_state = ChannelPugState(
        session=live_session, message=MagicMock(edit=AsyncMock())
    )
    cog.live_matches[channel.id] = live_state

    queue_session = PugSession(team_size=2, defer_ready_up=True)
    queue_state = ChannelPugState(
        session=queue_session, message=MagicMock(edit=AsyncMock())
    )
    cog.channels[channel.id] = queue_state

    # Player in live match is rejected from joining the Next Queue (directly via response callback)
    live_member = _make_fake_member(1, "Live1")
    inter_live = _make_fake_interaction(channel, live_member)
    await cog.handle_join(inter_live, channel.id)
    assert 1 not in queue_session.players
    inter_live.response.send_message.assert_awaited_once()
    assert "live match" in inter_live.response.send_message.await_args.args[0].lower()
    inter_live.followup.send.assert_not_awaited()

    # 4 non-live players fill the Next Queue -> stays in QUEUE and shows Full embed
    for uid in (10, 11, 12, 13):
        inter = _make_fake_interaction(channel, _make_fake_member(uid, f"Next{uid}"))
        await cog.handle_join(inter, channel.id)

    assert len(queue_session.players) == 4
    assert queue_session.phase == PugPhase.QUEUE
    assert queue_session.is_queue_waiting is True
    full_embed = build_pug_embed(queue_session)
    assert full_embed.title == "Next Highlander PUG (4/4) — Full"

    # Finishing the live match updates history, immediately starts READY_UP,
    # and opens a fresh held Next Queue above it
    await cog.finish_live_pug(channel, reason="Match ended.")
    assert cog.live_matches[channel.id] is queue_state
    assert queue_session.phase == PugPhase.READY_UP
    assert queue_session.defer_ready_up is False
    assert queue_session.prev_med_ids == frozenset({1, 2})
    assert queue_session.recent_maps == ("pl_upward_f12",)
    next_after = cog.channels[channel.id]
    assert next_after is not queue_state
    assert next_after.session.phase == PugPhase.QUEUE
    assert next_after.session.defer_ready_up is True
    cog._cancel_tasks(queue_state)
    cog._cancel_tasks(next_after)


async def test_finish_live_pug_preserves_partial_next_queue(tmp_path: Path) -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.bot.embeds import build_pug_embed
    from tf2_pug_bot.pug.models import Player, PugPhase, ServerInfo, TF2Class

    cfg = BotConfig(team_size=2, mock_serveme=True, queue_expire_timeout=0)
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 91
    channel.name = "pugbot"
    channel.guild = MagicMock()
    channel.guild.id = 501
    channel.guild.emojis = []
    channel.guild.get_channel.return_value = None
    channel.send = AsyncMock(
        return_value=MagicMock(spec=discord.Message, edit=AsyncMock(), delete=AsyncMock())
    )

    history = PugHistoryStore(tmp_path / "history.json")
    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=MagicMock(),
        rcon=MagicMock(),
        history=history,
    )

    live_session = PugSession(team_size=2)
    live_session.players = {1: Player(1, "Live1"), 2: Player(2, "Live2")}
    live_session.blu.roster[TF2Class.MEDIC] = live_session.players[1]
    live_session.selected_map = "koth_product_final"
    live_session.mark_live(ServerInfo(2, "AU #2", "127.0.0.1:27015", "pw", "rcon"))
    cog.live_matches[channel.id] = ChannelPugState(
        session=live_session, message=MagicMock(edit=AsyncMock())
    )

    queue_session = PugSession(team_size=2, defer_ready_up=True)
    queue_session.add_player(Player(10, "EarlyBird"))
    queue_state = ChannelPugState(
        session=queue_session, message=MagicMock(edit=AsyncMock())
    )
    cog.channels[channel.id] = queue_state

    await cog.finish_live_pug(channel, reason="Match ended.")

    assert cog.channels[channel.id] is queue_state
    assert queue_session.phase == PugPhase.QUEUE
    assert queue_session.defer_ready_up is False
    assert set(queue_session.players.keys()) == {10}
    assert queue_session.prev_med_ids == frozenset({1})
    assert queue_session.recent_maps == ("koth_product_final",)
    assert build_pug_embed(queue_session).title == "Highlander PUG (1/4)"


async def test_cmd_start_does_not_overwrite_live_and_toggles_override(
    tmp_path: Path,
) -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.pug.models import Player, PugPhase, ServerInfo

    cfg = BotConfig(team_size=2, mock_serveme=True, queue_expire_timeout=0)
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 92
    channel.name = "pugbot"
    channel.guild = MagicMock()
    channel.guild.id = 502
    channel.guild.emojis = []
    channel.guild.get_channel.return_value = None
    channel.send = AsyncMock(
        return_value=MagicMock(spec=discord.Message, edit=AsyncMock(), delete=AsyncMock())
    )

    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=MagicMock(),
        rcon=MagicMock(),
        history=PugHistoryStore(tmp_path / "history.json"),
    )
    admin = _make_fake_member(999, "Host", is_admin=True)

    live_session = PugSession(team_size=2)
    live_session.players[1] = Player(1, "Live1")
    live_session.mark_live(ServerInfo(3, "AU #3", "127.0.0.1:27015", "pw", "rcon"))
    live_state = ChannelPugState(
        session=live_session, message=MagicMock(id=7001, edit=AsyncMock())
    )
    cog.live_matches[channel.id] = live_state

    # 1. Live match active, no queue yet -> /pug start opens a held Next Queue without touching live match
    inter1 = _make_fake_interaction(channel, admin)
    await cog.cmd_start.callback(cog, inter1, allow_tadpole_demo_sniper=False)
    assert cog.live_matches[channel.id] is live_state
    assert channel.id in cog.channels
    queue_state = cog.channels[channel.id]
    assert queue_state.session.defer_ready_up is True
    assert queue_state.session.allow_tadpole_demo_sniper is False

    # 2. Queue already open with same flag -> /pug start refuses
    inter2 = _make_fake_interaction(channel, admin)
    await cog.cmd_start.callback(cog, inter2, allow_tadpole_demo_sniper=False)
    assert "already active" in inter2.response.send_message.await_args.args[0].lower()
    assert cog.channels[channel.id] is queue_state
    assert cog.live_matches[channel.id] is live_state

    # 3. Queue already open with toggled allow_tadpole_demo_sniper=True -> updates in place
    inter3 = _make_fake_interaction(channel, admin)
    await cog.cmd_start.callback(cog, inter3, allow_tadpole_demo_sniper=True)
    assert queue_state.session.allow_tadpole_demo_sniper is True
    assert cog.channels[channel.id] is queue_state
    assert cog.live_matches[channel.id] is live_state
    cog._cancel_tasks(queue_state)


async def test_cmd_cancel_and_sub_require_target_when_both_live_and_queue_exist(
    tmp_path: Path,
) -> None:
    from unittest.mock import AsyncMock

    import discord
    from discord import app_commands

    from tf2_pug_bot.pug.models import Player, PugPhase, ServerInfo, TF2Class

    cfg = BotConfig(
        team_size=2,
        mock_serveme=True,
        queue_expire_timeout=0,
        auto_ready_timeout=0,
    )
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 93
    channel.name = "pugbot"
    channel.guild = MagicMock()
    channel.guild.id = 503
    channel.guild.emojis = []
    channel.guild.get_channel.return_value = None
    channel.send = AsyncMock(
        side_effect=lambda *a, **kw: MagicMock(
            spec=discord.Message, edit=AsyncMock(), delete=AsyncMock()
        )
    )

    history = PugHistoryStore(tmp_path / "history.json")
    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=MagicMock(),
        rcon=MagicMock(),
        history=history,
    )
    cog.auto_reopen_channels.add(channel.id)
    admin = _make_fake_member(999, "Host", is_admin=True)

    live_session = PugSession(team_size=2)
    live_session.players = {1: Player(1, "Live1"), 2: Player(2, "Live2")}
    live_session.blu.roster[TF2Class.MEDIC] = live_session.players[1]
    live_session.red.roster[TF2Class.SCOUT] = live_session.players[2]
    live_session.selected_map = "pl_upward_f12"
    live_session.mark_live(ServerInfo(4, "AU #4", "127.0.0.1:27015", "pw", "rcon"))
    live_state = ChannelPugState(
        session=live_session,
        message=MagicMock(edit=AsyncMock(), delete=AsyncMock()),
    )
    cog.live_matches[channel.id] = live_state

    queue_session = PugSession(team_size=2, defer_ready_up=True)
    queue_session.add_player(Player(10, "Queued10"))
    queue_session.add_player(Player(11, "Queued11"))
    queue_state = ChannelPugState(
        session=queue_session,
        message=MagicMock(edit=AsyncMock(), delete=AsyncMock()),
    )
    cog.channels[channel.id] = queue_state

    # 1. /pug cancel without target -> asks to specify target
    inter_c_ambig = _make_fake_interaction(channel, admin)
    await cog.cmd_cancel.callback(cog, inter_c_ambig, target=None)
    assert "specify `target`" in inter_c_ambig.response.send_message.await_args.args[0]
    assert cog.live_matches[channel.id] is live_state
    assert cog.channels[channel.id] is queue_state

    # 2. /pug sub without target -> asks to specify target
    inter_s_ambig = _make_fake_interaction(channel, admin)
    await cog.cmd_sub.callback(
        cog,
        inter_s_ambig,
        _make_fake_member(1, "Live1"),
        _make_fake_member(10, "Queued10"),
        target=None,
    )
    assert "specify `target`" in inter_s_ambig.response.send_message.await_args.args[0]

    # 3. /pug sub target=queue with a live player as in_player -> rejected
    inter_s_bad = _make_fake_interaction(channel, admin)
    await cog.cmd_sub.callback(
        cog,
        inter_s_bad,
        _make_fake_member(10, "Queued10"),
        _make_fake_member(1, "Live1"),
        target=app_commands.Choice(name="Next Queue", value="queue"),
    )
    assert "live match" in inter_s_bad.response.send_message.await_args.args[0].lower()
    assert 1 not in queue_session.players

    # 4. /pug sub target=live with a queued player -> subs into live AND removes from next queue
    inter_s_live = _make_fake_interaction(channel, admin)
    await cog.cmd_sub.callback(
        cog,
        inter_s_live,
        _make_fake_member(2, "Live2"),
        _make_fake_member(10, "Queued10"),
        target=app_commands.Choice(name="Live Match", value="live"),
    )
    assert 10 in live_session.players
    assert 2 not in live_session.players
    assert 10 not in queue_session.players
    assert 11 in queue_session.players
    assert "removed from next queue" in inter_s_live.response.send_message.await_args.args[0]

    # 5. /pug cancel target=queue -> resets next queue (still held!) and keeps live match
    inter_c_q = _make_fake_interaction(channel, admin)
    await cog.cmd_cancel.callback(
        cog,
        inter_c_q,
        target=app_commands.Choice(name="Next Queue", value="queue"),
    )
    assert cog.live_matches[channel.id] is live_state
    new_queue_state = cog.channels[channel.id]
    assert new_queue_state is not queue_state
    assert new_queue_state.session.defer_ready_up is True
    assert len(new_queue_state.session.players) == 0

    # Fill the new held queue to 4/4, then /pug cancel target=live -> no history recorded & auto-starts Ready-Up!
    for uid in (20, 21, 22, 23):
        new_queue_state.session.add_player(Player(uid, f"New{uid}"))
    assert new_queue_state.session.is_queue_waiting is True

    inter_c_live = _make_fake_interaction(channel, admin)
    await cog.cmd_cancel.callback(
        cog,
        inter_c_live,
        target=app_commands.Choice(name="Live Match", value="live"),
    )
    assert cog.live_matches[channel.id] is new_queue_state
    assert history.get_prev_med_ids(503) == set()
    assert history.get_recent_maps(503) == []
    assert new_queue_state.session.phase == PugPhase.READY_UP
    next_after = cog.channels[channel.id]
    assert next_after is not new_queue_state
    assert next_after.session.phase == PugPhase.QUEUE
    assert next_after.session.defer_ready_up is True
    cog._cancel_tasks(new_queue_state)
    cog._cancel_tasks(next_after)


async def test_vc_status_and_live_event_show_next_queue_count() -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.bot.events import format_live_event_title
    from tf2_pug_bot.bot.voice import format_vc_status
    from tf2_pug_bot.pug.models import Player, PugPhase

    live_session = PugSession(team_size=9)
    for uid in range(1, 19):
        live_session.players[uid] = Player(uid, f"L{uid}")
    live_session.phase = PugPhase.LIVE
    live_session.selected_map = "pl_upward_f12"

    next_q = PugSession(team_size=9, defer_ready_up=True)
    # 0 queued -> plain live status
    assert format_vc_status(live_session, next_queue=next_q) == "Live: pl_upward_f12"
    assert (
        format_live_event_title(live_session, 6, next_queue=next_q)
        == "Highlander PUG — Live: pl_upward_f12"
    )

    # 3 queued -> appends Next: 3/18 without dropping the live status
    for uid in (101, 102, 103):
        next_q.add_player(Player(uid, f"N{uid}"))
    assert (
        format_vc_status(live_session, next_queue=next_q)
        == "Live: pl_upward_f12 • Next: 3/18"
    )
    assert (
        format_live_event_title(live_session, 6, next_queue=next_q)
        == "Highlander PUG — Live: pl_upward_f12 (Next: 3/18)"
    )

    # Cog presence sync keeps Live as primary when both live_matches and channels exist
    lobby_vc = MagicMock(spec=discord.VoiceChannel)
    lobby_vc.edit = AsyncMock()
    guild = MagicMock()
    guild.get_channel.return_value = lobby_vc
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 94
    channel.name = "pugbot"
    channel.guild = guild

    cog = PugCog(
        bot=MagicMock(),
        config=BotConfig(
            pug_channel_id=94,
            lobby_voice_channel_id=999,
            live_event_min_players=0,
        ),
        serveme=MagicMock(),
        rcon=MagicMock(),
        history=MagicMock(),
    )
    cog.live_matches[94] = ChannelPugState(session=live_session)
    cog.channels[94] = ChannelPugState(session=next_q)

    await cog._sync_channel_presence(channel)
    lobby_vc.edit.assert_awaited_once_with(status="Live: pl_upward_f12 • Next: 3/18")


async def test_ready_up_18_player_spam_storm_coalesces_edits_and_never_uses_webhook(
    tmp_path: Path,
) -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.pug.models import Player, PugPhase

    cfg = BotConfig(team_size=9, queue_expire_timeout=0, live_event_min_players=0)
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 101
    channel.name = "pugbot"
    channel.guild = MagicMock()
    channel.guild.id = 601
    channel.guild.emojis = []
    channel.guild.get_channel.return_value = None
    channel.guild.get_member.return_value = None
    channel.send = AsyncMock(
        side_effect=lambda *a, **kw: MagicMock(
            spec=discord.Message, edit=AsyncMock(), delete=AsyncMock()
        )
    )

    async def _slow_edit(*args, **kwargs):
        await asyncio.sleep(0.03)

    pug_msg = MagicMock(spec=discord.Message)
    pug_msg.edit = AsyncMock(side_effect=_slow_edit)
    pug_msg.delete = AsyncMock()

    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=MagicMock(close=AsyncMock()),
        rcon=MagicMock(),
        history=PugHistoryStore(tmp_path / "history.json"),
    )
    # Shorten coalesce interval for fast deterministic test execution
    cog._refresh_min_interval = 0.08

    session = PugSession(team_size=9)
    for uid in range(1, 19):
        session.players[uid] = Player(uid, f"Player{uid}")
    session.phase = PugPhase.READY_UP
    state = ChannelPugState(session=session, message=pug_msg)
    cog.channels[channel.id] = state

    # 17 players each click Ready 10 times concurrently (170 clicks!)
    # PLUS a non-participant spamming Ready 20 times concurrently (190 total clicks!)
    interactions = []
    tasks = []
    for _ in range(10):
        for uid in range(1, 18):
            inter = _make_fake_interaction(channel, _make_fake_member(uid, f"Player{uid}"))
            interactions.append(inter)
            tasks.append(cog.handle_ready(inter, channel.id))
    outsider_interactions = []
    for _ in range(20):
        inter = _make_fake_interaction(channel, _make_fake_member(999, "Outsider"))
        outsider_interactions.append(inter)
        tasks.append(cog.handle_ready(inter, channel.id))

    await asyncio.gather(*tasks)
    # Wait for the single coalesced trailing edit to flush
    if state.refresh_task is not None:
        await state.refresh_task

    assert len(session.ready_ids) == 17
    assert session.phase == PugPhase.READY_UP
    # 170 participant clicks must collapse into at most 2 message edits (leading + 1 trailing)
    assert 1 <= pug_msg.edit.await_count <= 2
    # ZERO calls to interaction.followup.send (never hits shared 5/2s application webhook)
    assert all(i.followup.send.await_count == 0 for i in interactions)
    assert all(i.followup.send.await_count == 0 for i in outsider_interactions)
    # Outsider spamming 20 times only gets 1 ephemeral error (rest silently deferred)
    outsider_errors = sum(
        i.response.send_message.await_count for i in outsider_interactions
    )
    outsider_defers = sum(i.response.defer.await_count for i in outsider_interactions)
    assert outsider_errors == 1
    assert outsider_defers == 19

    # 18th player clicks Ready -> transitions immediately to MAP_VOTE (mode_vote default off)
    inter_18 = _make_fake_interaction(channel, _make_fake_member(18, "Player18"))
    await cog.handle_ready(inter_18, channel.id)
    assert session.phase == PugPhase.MAP_VOTE
    assert state.message_is_v2 is True

    # Late Ready clicks after phase moved to MAP_VOTE never trigger edits or followup webhook calls
    edits_after_mode = state.message.edit.await_count
    late_interactions = [
        _make_fake_interaction(channel, _make_fake_member(uid, f"Player{uid}"))
        for uid in range(1, 11)
        for _ in range(3)
    ]
    await asyncio.gather(*(cog.handle_ready(i, channel.id) for i in late_interactions))
    assert state.message.edit.await_count == edits_after_mode
    assert all(i.followup.send.await_count == 0 for i in late_interactions)
    # Each of the 10 users gets at most 1 error notice despite 3 spam clicks each
    assert sum(i.response.send_message.await_count for i in late_interactions) == 10
    cog._cancel_tasks(state)
    await cog.cog_unload()


async def test_mode_vote_and_map_vote_ignore_duplicate_clicks_and_coalesce_bursts(
    tmp_path: Path,
) -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.pug.models import Player, PugMode, PugPhase

    cfg = BotConfig(team_size=9, queue_expire_timeout=0, live_event_min_players=0)
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 102
    channel.name = "pugbot"
    channel.guild = MagicMock()
    channel.guild.id = 602
    channel.guild.emojis = []
    channel.guild.get_channel.return_value = None
    channel.guild.get_member.return_value = None

    pug_msg = MagicMock(spec=discord.Message)
    pug_msg.edit = AsyncMock()
    pug_msg.delete = AsyncMock()
    channel.send = AsyncMock(return_value=pug_msg)

    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=MagicMock(close=AsyncMock()),
        rcon=MagicMock(),
        history=PugHistoryStore(tmp_path / "history.json"),
    )
    cog._refresh_min_interval = 0.08
    cog._map_vote_refresh_interval = 0.08

    # 1. MODE_VOTE: clicking the same mode 10 times triggers only 1 edit
    session = PugSession(team_size=9)
    for uid in range(1, 19):
        session.players[uid] = Player(uid, f"P{uid}")
    session.phase = PugPhase.MODE_VOTE
    state = ChannelPugState(session=session, message=pug_msg)
    cog.channels[channel.id] = state

    for _ in range(10):
        inter = _make_fake_interaction(channel, _make_fake_member(1, "P1"))
        await cog.handle_mode_vote(inter, channel.id, PugMode.RESTRICTED)
    if state.refresh_task is not None:
        await state.refresh_task
    assert pug_msg.edit.await_count == 1

    # 2. MAP_VOTE: duplicate map clicks do zero Pillow renders; 10 concurrent votes coalesce
    session.phase = PugPhase.MAP_VOTE
    state.message_is_v2 = True
    state.v2_grid_filenames = ["map_vote_0.png", "map_vote_1.png"]
    state.last_edit_monotonic = 0.0
    pug_msg.edit.reset_mock()

    render_calls = 0

    async def _counting_grid_files(sess):
        nonlocal render_calls
        render_calls += 1
        await asyncio.sleep(0.03)
        return ["map_vote_0.png", "map_vote_1.png"], []

    cog._build_map_grid_files = AsyncMock(side_effect=_counting_grid_files)

    # Same player clicks pl_upward_f12 8 times -> only 1 Pillow render
    for _ in range(8):
        inter = _make_fake_interaction(channel, _make_fake_member(1, "P1"))
        await cog.handle_map_vote(inter, channel.id, "pl_upward_f12")
    if state.refresh_task is not None:
        await state.refresh_task
    assert render_calls == 1
    assert pug_msg.edit.await_count == 1

    # 10 different players vote simultaneously -> coalesced into <= 2 additional renders/edits
    render_calls = 0
    pug_msg.edit.reset_mock()
    state.last_edit_monotonic = 0.0
    await asyncio.gather(
        *(
            cog.handle_map_vote(
                _make_fake_interaction(channel, _make_fake_member(uid, f"P{uid}")),
                channel.id,
                "koth_product_final" if uid % 2 == 0 else "pl_upward_f12",
            )
            for uid in range(2, 12)
        )
    )
    if state.refresh_task is not None:
        await state.refresh_task
    assert len(session.map_votes) == 11
    assert 1 <= render_calls <= 2
    assert 1 <= pug_msg.edit.await_count <= 2
    cog._cancel_tasks(state)
    await cog.cog_unload()


async def test_cmd_cancel_reopens_queue_even_if_interaction_reply_fails(
    tmp_path: Path,
) -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.pug.models import Player, PugPhase

    cfg = BotConfig(team_size=9, queue_expire_timeout=0, live_event_min_players=0)
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 103
    channel.name = "pugbot"
    channel.guild = MagicMock()
    channel.guild.id = 603
    channel.guild.emojis = []
    channel.guild.get_channel.return_value = None
    channel.send = AsyncMock(
        side_effect=lambda *a, **kw: MagicMock(
            spec=discord.Message, edit=AsyncMock(), delete=AsyncMock()
        )
    )

    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=MagicMock(close=AsyncMock()),
        rcon=MagicMock(),
        history=PugHistoryStore(tmp_path / "history.json"),
    )
    cog.auto_reopen_channels.add(channel.id)

    old_session = PugSession(team_size=9)
    old_session.add_player(Player(1, "P1"))
    old_msg = MagicMock(spec=discord.Message, edit=AsyncMock(), delete=AsyncMock())
    old_state = ChannelPugState(session=old_session, message=old_msg)
    cog.channels[channel.id] = old_state

    admin = _make_fake_member(999, "Host", is_admin=True)
    inter = _make_fake_interaction(channel, admin)
    inter.response.is_done = MagicMock(side_effect=[False, True])
    resp = MagicMock(status=404, reason="Not Found")
    inter.followup.send = AsyncMock(
        side_effect=discord.NotFound(resp, {"code": 10062, "message": "Unknown interaction"})
    )

    await cog.cmd_cancel.callback(cog, inter, target=None)

    inter.response.defer.assert_awaited_once_with(ephemeral=True)
    old_msg.delete.assert_awaited_once()
    assert old_session.phase == PugPhase.CANCELLED
    # Fresh queue MUST still be opened even though followup.send raised 10062
    assert channel.id in cog.channels
    assert cog.channels[channel.id] is not old_state
    assert cog.channels[channel.id].session.phase == PugPhase.QUEUE
    cog._cancel_tasks(cog.channels[channel.id])
    await cog.cog_unload()


async def test_live_discord_event_recovers_from_finished_event_403() -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.bot.events import LiveEventManager
    from tf2_pug_bot.pug.models import Player

    mgr = LiveEventManager(BotConfig(live_event_min_players=2))
    guild = MagicMock(spec=discord.Guild)
    guild.id = 200
    guild.name = "FrogPUGs"

    resp_403 = MagicMock(status=403, reason="Forbidden")
    finished_err = discord.Forbidden(
        resp_403, {"code": 180000, "message": "Cannot update a finished event"}
    )

    old_ev = MagicMock(spec=discord.ScheduledEvent)
    old_ev.status = discord.EventStatus.active
    old_ev.edit = AsyncMock(side_effect=finished_err)
    old_ev.end = AsyncMock(side_effect=finished_err)

    new_ev = MagicMock(spec=discord.ScheduledEvent)
    new_ev.status = discord.EventStatus.scheduled
    started_ev = MagicMock(spec=discord.ScheduledEvent)
    started_ev.status = discord.EventStatus.active
    started_ev.edit = AsyncMock(return_value=started_ev)
    started_ev.end = AsyncMock(side_effect=finished_err)
    new_ev.start = AsyncMock(return_value=started_ev)
    guild.create_scheduled_event = AsyncMock(return_value=new_ev)

    mgr._events[guild.id] = old_ev
    mgr._titles[guild.id] = "Highlander PUG (2/18)"

    session = PugSession(team_size=9)
    for uid in (1, 2, 3):
        session.add_player(Player(uid, f"P{uid}"))

    created = await mgr.sync(guild, "pugbot", session)
    assert created is True
    guild.create_scheduled_event.assert_awaited_once()
    assert mgr._events[guild.id] is started_ev
    assert mgr._titles[guild.id] == "Highlander PUG (3/18)"

    # Ending an already-finished event clears state cleanly without raising
    session.remove_player(3)
    session.remove_player(2)
    await mgr.sync(guild, "pugbot", session)
    assert guild.id not in mgr._events


async def test_ready_up_opens_next_queue_above_current_pug_and_blocks_participants(
    tmp_path: Path,
) -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.pug.models import Player, PugPhase

    cfg = BotConfig(
        team_size=2,
        mock_serveme=True,
        queue_expire_timeout=0,
        auto_ready_timeout=0,
    )
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 210
    channel.name = "pugbot"
    channel.guild = MagicMock()
    channel.guild.id = 710
    channel.guild.emojis = []
    channel.guild.get_channel.return_value = None
    channel.guild.get_member.return_value = None

    sent_messages: list[MagicMock] = []

    async def _fake_send(*args, **kwargs):
        m = MagicMock(spec=discord.Message)
        m.id = 5000 + len(sent_messages)
        m.edit = AsyncMock()
        m.delete = AsyncMock()
        m._send_args = args
        m._send_kwargs = kwargs
        sent_messages.append(m)
        return m

    channel.send = AsyncMock(side_effect=_fake_send)

    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=MagicMock(close=AsyncMock()),
        rcon=MagicMock(),
        history=PugHistoryStore(tmp_path / "history.json"),
    )

    # Open initial queue (message #0)
    initial_state = await cog.open_new_queue(channel)
    original_queue_msg = initial_state.message
    assert original_queue_msg is sent_messages[0]

    # 3 players join -> stays in QUEUE
    for uid in (1, 2, 3):
        await cog.handle_join(
            _make_fake_interaction(channel, _make_fake_member(uid, f"P{uid}")),
            channel.id,
        )
    assert initial_state.session.phase == PugPhase.QUEUE
    assert len(sent_messages) == 1

    # 4th player joins -> transitions to READY_UP, edits original message in-place
    # as Next Queue (ABOVE), and sends a new Ready-Up message (BELOW) + ping!
    await cog.handle_join(
        _make_fake_interaction(channel, _make_fake_member(4, "P4")),
        channel.id,
    )

    assert cog.live_matches[channel.id] is initial_state
    assert initial_state.session.phase == PugPhase.READY_UP
    next_q = cog.channels[channel.id]
    assert next_q is not initial_state
    assert next_q.session.phase == PugPhase.QUEUE
    assert next_q.session.defer_ready_up is True

    # Next Queue reused the older message (ABOVE); Ready-Up got a brand-new message (BELOW)
    assert next_q.message is original_queue_msg
    last_edit_embed = original_queue_msg.edit.await_args.kwargs["embed"]
    assert last_edit_embed.title == "Next Highlander PUG (0/4)"
    assert "PUG in progress" in (last_edit_embed.description or "")

    assert initial_state.message is not original_queue_msg
    assert initial_state.message is sent_messages[1]
    assert sent_messages[1]._send_kwargs["embed"].title == "Ready Up (0/4)"
    assert initial_state.ping_message is sent_messages[2]
    assert "Ready up" in sent_messages[2]._send_args[0]

    # Participant in READY_UP cannot join the Next Queue
    inter_dup = _make_fake_interaction(channel, _make_fake_member(1, "P1"))
    await cog.handle_join(inter_dup, channel.id)
    assert 1 not in next_q.session.players
    assert "current pug" in inter_dup.response.send_message.await_args.args[0].lower()

    # Non-participant CAN join the Next Queue
    inter_new = _make_fake_interaction(channel, _make_fake_member(10, "Waiting10"))
    await cog.handle_join(inter_new, channel.id)
    assert 10 in next_q.session.players

    cog._cancel_tasks(initial_state)
    cog._cancel_tasks(next_q)
    await cog.cog_unload()


async def test_ready_up_failure_backfills_from_next_queue_and_collapses_or_restarts(
    tmp_path: Path,
) -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.pug.models import Player, PugPhase

    cfg = BotConfig(
        team_size=2,
        mock_serveme=True,
        queue_expire_timeout=0,
        auto_ready_timeout=0,
    )
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 211
    channel.name = "pugbot"
    channel.guild = MagicMock()
    channel.guild.id = 711
    channel.guild.emojis = []
    channel.guild.get_channel.return_value = None
    channel.guild.get_member.return_value = None
    channel.send = AsyncMock(
        side_effect=lambda *a, **kw: MagicMock(
            spec=discord.Message, edit=AsyncMock(), delete=AsyncMock()
        )
    )

    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=MagicMock(close=AsyncMock()),
        rcon=MagicMock(),
        history=PugHistoryStore(tmp_path / "history.json"),
    )

    # Case 1: Decline with 2 players waiting in Next Queue -> 1 backfills to 4/4,
    # immediately restarts READY_UP below Next Queue, 2nd stays in Next Queue above!
    pug_state = await cog.open_new_queue(channel)
    for uid in (1, 2, 3, 4):
        await cog.handle_join(
            _make_fake_interaction(channel, _make_fake_member(uid, f"P{uid}")),
            channel.id,
        )
    next_q = cog.channels[channel.id]
    for uid in (10, 11):
        await cog.handle_join(
            _make_fake_interaction(channel, _make_fake_member(uid, f"Next{uid}")),
            channel.id,
        )
    assert list(next_q.session.players.keys()) == [10, 11]

    await cog.handle_not_ready(
        _make_fake_interaction(channel, _make_fake_member(4, "P4")), channel.id
    )
    assert cog.live_matches[channel.id] is pug_state
    assert pug_state.session.phase == PugPhase.READY_UP
    assert set(pug_state.session.players.keys()) == {1, 2, 3, 10}
    assert cog.channels[channel.id] is next_q
    assert list(next_q.session.players.keys()) == [11]
    next_q.message.delete.assert_not_awaited()

    # Case 2: Ready-Up times out with 2 unready (2 & 3) and 1 player (11) in Next Queue ->
    # 11 backfills into main queue (3/4 total), Next Queue is deleted, back to single QUEUE!
    pug_state.session.mark_ready(1)
    pug_state.session.mark_ready(10)
    next_q_msg = next_q.message
    await cog._on_ready_timeout(channel, pug_state)

    assert channel.id not in cog.live_matches
    assert cog.channels[channel.id] is pug_state
    assert pug_state.session.phase == PugPhase.QUEUE
    assert set(pug_state.session.players.keys()) == {1, 10, 11}
    next_q_msg.delete.assert_awaited_once()

    cog._cancel_tasks(pug_state)
    await cog.cog_unload()


async def test_booking_to_live_repositions_next_queue_to_bottom(
    tmp_path: Path,
) -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.pug.models import Player, PugPhase, ServerInfo

    cfg = BotConfig(
        team_size=2, dm_connect=False, mock_serveme=True, queue_expire_timeout=0
    )
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 212
    channel.name = "pugbot"
    channel.guild = MagicMock()
    channel.guild.id = 712
    channel.guild.voice_channels = []
    channel.guild.emojis = []
    channel.guild.get_channel.return_value = None
    channel.guild.get_member.return_value = None

    sent_events: list[tuple[str, MagicMock]] = []

    async def _fake_send(*args, **kwargs):
        m = MagicMock(spec=discord.Message)
        m.id = 6000 + len(sent_events)
        m.edit = AsyncMock()
        m.delete = AsyncMock()
        label = args[0] if args else kwargs.get("embed").title
        sent_events.append((label, m))
        return m

    channel.send = AsyncMock(side_effect=_fake_send)

    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=MagicMock(close=AsyncMock()),
        rcon=MagicMock(),
        history=PugHistoryStore(tmp_path / "history.json"),
    )

    # Active PUG in BOOKING (in live_matches) with Next Queue already open ABOVE it
    booking_session = PugSession(team_size=2)
    for uid in (1, 2, 3, 4):
        booking_session.players[uid] = Player(uid, f"P{uid}")
    booking_session.phase = PugPhase.BOOKING
    booking_session.selected_map = "pl_upward_f12"
    booking_msg = MagicMock(spec=discord.Message, edit=AsyncMock(), delete=AsyncMock())
    booking_state = ChannelPugState(session=booking_session, message=booking_msg)
    cog.live_matches[channel.id] = booking_state

    next_q_session = PugSession(team_size=2, defer_ready_up=True)
    next_q_session.add_player(Player(10, "EarlyBird"))
    old_next_q_msg = MagicMock(
        spec=discord.Message, edit=AsyncMock(), delete=AsyncMock()
    )
    next_q_state = ChannelPugState(session=next_q_session, message=old_next_q_msg)
    cog.channels[channel.id] = next_q_state

    await cog._book_and_go_live(channel, booking_state)

    assert booking_session.phase == PugPhase.LIVE
    assert cog.live_matches[channel.id] is booking_state
    assert cog.channels[channel.id] is next_q_state
    # Existing Next Queue player is preserved
    assert set(next_q_session.players.keys()) == {10}
    # Old Next Queue message above PUG was deleted and reposted AFTER the live ping (lowest!)
    old_next_q_msg.delete.assert_awaited_once()
    assert len(sent_events) == 2
    assert "Server is live" in sent_events[0][0]
    assert sent_events[1][0] == "Next Highlander PUG (1/4)"
    assert next_q_state.message is sent_events[1][1]

    cog._cancel_tasks(booking_state)
    cog._cancel_tasks(next_q_state)
    await cog.cog_unload()


async def test_cancel_during_ready_up_keeps_next_queue_above_or_promotes_it(
    tmp_path: Path,
) -> None:
    from unittest.mock import AsyncMock

    import discord
    from discord import app_commands

    from tf2_pug_bot.pug.models import Player, PugPhase

    cfg = BotConfig(team_size=2, mock_serveme=True, queue_expire_timeout=0)
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 213
    channel.name = "pugbot"
    channel.guild = MagicMock()
    channel.guild.id = 713
    channel.guild.emojis = []
    channel.guild.get_channel.return_value = None
    channel.guild.get_member.return_value = None
    channel.send = AsyncMock(
        side_effect=lambda *a, **kw: MagicMock(
            spec=discord.Message, edit=AsyncMock(), delete=AsyncMock()
        )
    )

    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=MagicMock(close=AsyncMock()),
        rcon=MagicMock(),
        history=PugHistoryStore(tmp_path / "history.json"),
    )
    cog.auto_reopen_channels.add(channel.id)
    admin = _make_fake_member(999, "Host", is_admin=True)

    pug_state = await cog.open_new_queue(channel)
    for uid in (1, 2, 3, 4):
        await cog.handle_join(
            _make_fake_interaction(channel, _make_fake_member(uid, f"P{uid}")),
            channel.id,
        )
    next_q = cog.channels[channel.id]
    next_q_msg = next_q.message
    await cog.handle_join(
        _make_fake_interaction(channel, _make_fake_member(10, "Next10")),
        channel.id,
    )

    # 1. Cancel Next Queue during READY_UP -> resets in-place on the SAME message (stays ABOVE!)
    await cog.cmd_cancel.callback(
        cog,
        _make_fake_interaction(channel, admin),
        target=app_commands.Choice(name="Next Queue", value="queue"),
    )
    reset_q = cog.channels[channel.id]
    assert reset_q is not next_q
    assert reset_q.message is next_q_msg
    assert reset_q.session.defer_ready_up is True
    assert len(reset_q.session.players) == 0
    next_q_msg.delete.assert_not_awaited()

    # 2. Someone joins reset Next Queue, then cancel Current PUG -> promotes Next Queue!
    await cog.handle_join(
        _make_fake_interaction(channel, _make_fake_member(20, "Next20")),
        channel.id,
    )
    await cog.cmd_cancel.callback(
        cog,
        _make_fake_interaction(channel, admin),
        target=app_commands.Choice(name="Current PUG", value="live"),
    )
    assert channel.id not in cog.live_matches
    assert cog.channels[channel.id] is reset_q
    assert reset_q.session.phase == PugPhase.QUEUE
    assert reset_q.session.defer_ready_up is False
    assert set(reset_q.session.players.keys()) == {20}

    cog._cancel_tasks(reset_q)
    await cog.cog_unload()


async def test_ready_up_auto_mode_and_draft_ui_mode_notes(tmp_path: Path) -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.bot.embeds import build_pug_embed
    from tf2_pug_bot.pug.models import Player, PugMode, PugPhase

    cfg = BotConfig(
        team_size=3,
        queue_expire_timeout=0,
        live_event_min_players=0,
        auto_ready_timeout=0,
    )
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 910
    channel.name = "pugbot"
    channel.guild = MagicMock()
    channel.guild.id = 911
    channel.guild.emojis = []
    channel.guild.get_channel.return_value = None
    channel.guild.get_member.return_value = None
    channel.send = AsyncMock(
        side_effect=lambda *a, **kw: MagicMock(
            spec=discord.Message, edit=AsyncMock(), delete=AsyncMock()
        )
    )

    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=MagicMock(close=AsyncMock()),
        rcon=MagicMock(),
        history=PugHistoryStore(tmp_path / "history.json"),
    )

    # 3 Tadpoles -> auto-selects Restricted and skips MODE_VOTE straight to MAP_VOTE
    state = await cog.open_new_queue(channel)
    session = state.session
    assert session.mode_vote_enabled is False
    for uid in range(1, 7):
        session.add_player(Player(uid, f"P{uid}", is_tadpole=(uid <= 3)))
    assert session.phase == PugPhase.READY_UP
    for uid in range(1, 6):
        session.mark_ready(uid)
    await cog.handle_ready(
        _make_fake_interaction(channel, _make_fake_member(6, "P6")), channel.id
    )
    assert session.phase == PugPhase.MAP_VOTE
    assert session.mode == PugMode.RESTRICTED
    assert state.message_is_v2 is True

    # Finalize map vote -> CAPTAIN_VOLUNTEER shows winning map & mode-effect notes
    await cog._on_map_vote_timeout(channel, state)
    assert session.phase == PugPhase.CAPTAIN_VOLUNTEER
    cap_vol_embed = build_pug_embed(session)
    assert "Tadpoles drafted first" in (cap_vol_embed.description or "")
    assert "bans active on Tadpoles' classes" in (cap_vol_embed.description or "")
    assert (session.selected_map or "") in (cap_vol_embed.description or "")

    # Draft embed shows winning map & mode-effect notes for both Restricted & Unrestricted
    session.finalize_captains()
    cap_embed = build_pug_embed(session)
    assert "Tadpoles drafted first" in (cap_embed.description or "")
    assert "Tadpoles can't play Demo/Sniper" in (cap_embed.description or "")
    assert (session.selected_map or "") in (cap_embed.description or "")

    session.phase = PugPhase.DRAFT_PLAYER_PICK
    draft_res_embed = build_pug_embed(session)
    assert "Tadpoles drafted first" in (draft_res_embed.description or "")
    assert "bans active on Tadpoles' classes" in (draft_res_embed.description or "")
    assert (session.selected_map or "") in (draft_res_embed.description or "")

    session.mode = PugMode.UNRESTRICTED
    draft_unres_embed = build_pug_embed(session)
    assert "Open draft" in (draft_unres_embed.description or "")
    assert "No ⛔ class bans" in (draft_unres_embed.description or "")

    session.allow_tadpole_demo_sniper = True
    draft_override_embed = build_pug_embed(session)
    assert "Demo/Sniper override on" in (draft_override_embed.description or "")

    # Per-PUG override: mode_vote_enabled=True enters MODE_VOTE after ready-up
    cog._cancel_tasks(state)
    state_vote = await cog.open_new_queue(channel, mode_vote_enabled=True)
    for uid in range(1, 7):
        state_vote.session.add_player(Player(uid, f"P{uid}", is_tadpole=(uid == 1)))
    for uid in range(1, 6):
        state_vote.session.mark_ready(uid)
    await cog.handle_ready(
        _make_fake_interaction(channel, _make_fake_member(6, "P6")), channel.id
    )
    assert state_vote.session.phase == PugPhase.MODE_VOTE

    cog._cancel_tasks(state_vote)
    await cog.cog_unload()


async def test_captain_banned_role_parsing_live_sync_and_volunteer_rejection(
    tmp_path: Path,
) -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.bot.pug_cog import member_to_player
    from tf2_pug_bot.pug.models import Player, PugPhase

    def _role(name: str):
        r = MagicMock()
        r.name = name
        return r

    def _member(uid: int, display_name: str, role_names: list[str], guild):
        m = MagicMock(spec=discord.Member)
        m.id = uid
        m.display_name = display_name
        m.roles = [_role(n) for n in role_names]
        m.guild = guild
        return m

    guild = MagicMock(spec=discord.Guild)
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 77
    channel.name = "pugbot"
    channel.guild = guild
    guild.get_channel.return_value = channel
    guild.emojis = []

    cfg = BotConfig()
    banned_member = _member(1, "BannedCap", ["Experienced", "captain banned"], guild)
    parsed = member_to_player(banned_member, cfg)
    assert parsed.is_experienced is True
    assert parsed.is_captain_banned is True

    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=MagicMock(close=AsyncMock()),
        rcon=MagicMock(),
        history=PugHistoryStore(tmp_path / "history.json"),
    )
    session = PugSession(team_size=2)
    session.add_player(parsed)
    for uid in (2, 3, 4):
        session.add_player(Player(uid, f"P{uid}"))
    for uid in (1, 2, 3, 4):
        session.mark_ready(uid)
    assert session.phase == PugPhase.MAP_VOTE
    session.finalize_map_vote()
    assert session.phase == PugPhase.CAPTAIN_VOLUNTEER

    msg = MagicMock()
    msg.edit = AsyncMock()
    msg.delete = AsyncMock()
    state = ChannelPugState(session=session, message=msg)
    cog.channels[77] = state

    # Clicking Volunteer as a Captain Banned player returns an ephemeral error
    interaction = _make_fake_interaction(channel, banned_member)
    await cog.handle_captain_volunteer(interaction, channel.id)
    interaction.response.send_message.assert_awaited_once()
    sent_msg = interaction.response.send_message.await_args.args[0]
    assert "banned from captaining" in sent_msg
    assert session.captain_volunteers == []

    # Live role update: player 2 volunteers, then gets Captain Banned role -> removed from volunteers
    session.volunteer_captain(2)
    assert session.captain_volunteers == [2]
    before = _member(2, "P2", [], guild)
    after = _member(2, "P2", ["Captain Banned"], guild)
    await cog.on_member_update(before, after)
    assert session.players[2].is_captain_banned is True
    assert session.captain_volunteers == []

    await cog.cog_unload()


async def test_reuse_server_auto_extends_low_time_reservation(tmp_path: Path) -> None:
    from datetime import datetime, timedelta, timezone
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.pug.models import Player, PugPhase, ServerInfo

    now = datetime.now(timezone.utc)
    low_end = now + timedelta(minutes=30)
    extended_end = low_end + timedelta(hours=1)

    existing_srv = ServerInfo(
        reservation_id=401,
        server_name="AU Sydney #1",
        ip_and_port="103.1.2.3:27015",
        password="pw",
        rcon="rconpw",
        ends_at=low_end,
    )

    cfg = BotConfig(
        team_size=2,
        reuse_server=True,
        auto_extend_server=True,
        mock_serveme=False,
        dm_connect=False,
        queue_expire_timeout=0,
    )
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 88
    channel.name = "pugbot"
    channel.guild = MagicMock()
    channel.guild.id = 999
    channel.guild.voice_channels = []
    channel.guild.emojis = []
    sent_msg = MagicMock(spec=discord.Message, edit=AsyncMock(), delete=AsyncMock())
    channel.send = AsyncMock(return_value=sent_msg)

    serveme = MagicMock()
    serveme.check_reservation = AsyncMock(return_value=(True, low_end))
    serveme.extend_reservation = AsyncMock(return_value=extended_end)
    serveme.book_server = AsyncMock()
    serveme.end_reservation = AsyncMock()
    serveme.close = AsyncMock()

    rcon = MagicMock()
    rcon.configure_for_map = AsyncMock(return_value=["ok"])

    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=serveme,
        rcon=rcon,
        history=PugHistoryStore(tmp_path / "history.json"),
    )
    cog.active_servers[channel.id] = existing_srv

    session = PugSession(team_size=2)
    session.add_player(Player(1, "Alice"))
    session.add_player(Player(2, "Bob"))
    session.phase = PugPhase.BOOKING
    session.selected_map = "koth_product_final"

    state = ChannelPugState(
        session=session,
        message=MagicMock(spec=discord.Message, edit=AsyncMock(), delete=AsyncMock()),
    )
    cog.channels[channel.id] = state

    await cog._book_and_go_live(channel, state)

    serveme.extend_reservation.assert_awaited_once_with(401)
    serveme.book_server.assert_not_awaited()
    serveme.end_reservation.assert_not_awaited()
    rcon.configure_for_map.assert_awaited_once()
    assert state.reused_server is True
    assert existing_srv.ends_at == extended_end
    assert session.server is existing_srv

    await cog.cog_unload()


async def test_reuse_server_rebooks_fresh_when_low_time_cannot_extend(
    tmp_path: Path,
) -> None:
    from datetime import datetime, timedelta, timezone
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.pug.models import Player, PugPhase, ServerInfo
    from tf2_pug_bot.serveme.client import ServemeAPIError

    now = datetime.now(timezone.utc)
    low_end = now + timedelta(minutes=25)
    fresh_end = now + timedelta(hours=2)

    existing_srv = ServerInfo(
        reservation_id=402,
        server_name="AU Sydney #1",
        ip_and_port="103.1.2.3:27015",
        password="pw",
        rcon="rconpw",
        ends_at=low_end,
    )
    fresh_srv = ServerInfo(
        reservation_id=403,
        server_name="AU Melbourne #2",
        ip_and_port="103.1.2.4:27015",
        password="pw2",
        rcon="rconpw2",
        ends_at=fresh_end,
    )

    cfg = BotConfig(
        team_size=2,
        reuse_server=True,
        auto_extend_server=True,
        mock_serveme=False,
        dm_connect=False,
        queue_expire_timeout=0,
    )
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 89
    channel.name = "pugbot"
    channel.guild = MagicMock()
    channel.guild.id = 999
    channel.guild.voice_channels = []
    channel.guild.emojis = []
    sent_msg = MagicMock(spec=discord.Message, edit=AsyncMock(), delete=AsyncMock())
    channel.send = AsyncMock(return_value=sent_msg)

    serveme = MagicMock()
    serveme.check_reservation = AsyncMock(return_value=(True, low_end))
    serveme.extend_reservation = AsyncMock(
        side_effect=ServemeAPIError("Server already booked after this slot")
    )
    serveme.end_reservation = AsyncMock()
    serveme.book_server = AsyncMock(return_value=fresh_srv)
    serveme.close = AsyncMock()

    rcon = MagicMock()
    rcon.configure_for_map = AsyncMock()

    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=serveme,
        rcon=rcon,
        history=PugHistoryStore(tmp_path / "history.json"),
    )
    cog.active_servers[channel.id] = existing_srv

    session = PugSession(team_size=2)
    session.add_player(Player(1, "Alice"))
    session.add_player(Player(2, "Bob"))
    session.phase = PugPhase.BOOKING
    session.selected_map = "pl_upward_f12"

    state = ChannelPugState(
        session=session,
        message=MagicMock(spec=discord.Message, edit=AsyncMock(), delete=AsyncMock()),
    )
    cog.channels[channel.id] = state

    await cog._book_and_go_live(channel, state)

    serveme.extend_reservation.assert_awaited_once_with(402)
    serveme.end_reservation.assert_awaited_once_with(402)
    rcon.configure_for_map.assert_not_awaited()
    serveme.book_server.assert_awaited_once()
    assert state.reused_server is False
    assert session.server is fresh_srv
    assert cog.active_servers[channel.id] is fresh_srv

    await cog.cog_unload()


async def test_monitor_live_match_auto_extends_and_warns_once_on_failure(
    tmp_path: Path, monkeypatch
) -> None:
    from datetime import datetime, timedelta, timezone
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.pug.models import PugPhase, ServerInfo
    from tf2_pug_bot.serveme.client import ServemeAPIError

    # Speed up asyncio.sleep inside _monitor_live_match
    real_sleep = asyncio.sleep

    async def _fast_sleep(_seconds: float) -> None:
        await real_sleep(0)

    monkeypatch.setattr("tf2_pug_bot.bot.pug_cog.asyncio.sleep", _fast_sleep)

    now = datetime.now(timezone.utc)
    low_end = now + timedelta(minutes=15)
    extended_end = low_end + timedelta(hours=1)

    srv = ServerInfo(
        reservation_id=555,
        server_name="AU Sydney #3",
        ip_and_port="103.1.2.5:27015",
        password="pw",
        rcon="rconpw",
        ends_at=low_end,
        sdr_ip_and_port="162.254.199.10:42808",
    )

    cfg = BotConfig(
        team_size=2,
        auto_extend_server=True,
        match_poll_interval=1,
        match_start_grace_seconds=9999,
    )
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 90
    channel.name = "pugbot"
    channel.send = AsyncMock()

    # Poll 1: 15 min left -> auto-extend succeeds -> ends_at updated to extended_end
    # Poll 2: simulate later drop to 15 min left again -> auto-extend fails -> warns once
    # Poll 3: still 15 min left within cooldown -> does NOT retry or warn again, then exit
    poll_count = 0
    later_low_end = now + timedelta(minutes=14)

    async def _check_res(_rid: int):
        nonlocal poll_count
        poll_count += 1
        if poll_count == 1:
            return True, low_end
        if poll_count == 2:
            return True, later_low_end
        state.session.phase = PugPhase.CANCELLED
        return True, later_low_end

    extend_calls = 0

    async def _extend_res(_rid: int):
        nonlocal extend_calls
        extend_calls += 1
        if extend_calls == 1:
            return extended_end
        raise ServemeAPIError("conflict with next booking")

    serveme = MagicMock()
    serveme.check_reservation = AsyncMock(side_effect=_check_res)
    serveme.extend_reservation = AsyncMock(side_effect=_extend_res)
    serveme.close = AsyncMock()

    rcon = MagicMock()
    rcon.set_logstf_tag = AsyncMock(return_value=["ok"])

    logstf = MagicMock()
    logstf.find_match_log = AsyncMock(return_value=None)
    logstf.close = AsyncMock()

    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=serveme,
        rcon=rcon,
        history=PugHistoryStore(tmp_path / "history.json"),
        logstf=logstf,
    )
    cog._extend_retry_cooldown = 300.0

    session = PugSession(team_size=2)
    session.selected_map = "koth_product_final"
    session.mark_live(srv)
    state = ChannelPugState(session=session)

    await cog._monitor_live_match(
        channel,
        state,
        srv,
        log_title="FrogPUG #555-1",
        winning_map="koth_product_final",
    )

    assert extend_calls == 2
    assert srv.ends_at == later_low_end
    # Only warned once for `later_low_end` even though poll 3 saw the same `later_low_end`
    channel.send.assert_awaited_once()
    warn_text = channel.send.await_args.args[0]
    assert "Could not auto-extend" in warn_text
    assert "AU Sydney #3" in warn_text

    await cog.cog_unload()


def _make_realistic_class_emojis(prefix: str = "") -> dict:
    from tf2_pug_bot.pug.models import TF2Class

    names = {
        TF2Class.SCOUT: f"{prefix}scout",
        TF2Class.SOLDIER: f"{prefix}soldier",
        TF2Class.PYRO: f"{prefix}pyro",
        TF2Class.DEMOMAN: f"{prefix}demo",
        TF2Class.HEAVY: f"{prefix}heavy",
        TF2Class.ENGINEER: f"{prefix}engi",
        TF2Class.MEDIC: f"{prefix}medic",
        TF2Class.SNIPER: f"{prefix}sniper",
        TF2Class.SPY: f"{prefix}spy",
    }
    return {
        cls: f"<:{ename}:{1234567890123456780 + idx}>"
        for idx, (cls, ename) in enumerate(names.items())
    }


def _assert_valid_discord_embed(embed) -> None:
    assert len(embed.fields) <= 25
    assert len(embed) <= 6000
    if embed.title is not None:
        assert len(embed.title) <= 256
    if embed.description is not None:
        assert len(embed.description) <= 4096
    if embed.footer and embed.footer.text is not None:
        assert len(embed.footer.text) <= 2048
    for field in embed.fields:
        assert 1 <= len(field.name) <= 256
        assert 1 <= len(field.value) <= 1024


def test_draft_pool_uses_second_embed_description_and_draft_order_sorting() -> None:
    from tf2_pug_bot.bot.embeds import build_pug_embeds
    from tf2_pug_bot.bot.views import DraftPlayerView
    from tf2_pug_bot.pug.models import Player, PugMode, PugPhase, TF2Class

    emojis = _make_realistic_class_emojis()
    med_uid = 200000000000000004
    session = PugSession(team_size=9, prev_med_ids=frozenset({med_uid}))
    session.mode = PugMode.RESTRICTED
    session.phase = PugPhase.DRAFT_PLAYER_PICK

    cap_blu = Player(100000000000000001, "Bill", is_experienced=True)
    cap_red = Player(100000000000000002, "RedCap", is_experienced=True)
    session.players[cap_blu.user_id] = cap_blu
    session.players[cap_red.user_id] = cap_red
    session.blu.captain_id = cap_blu.user_id
    session.red.captain_id = cap_red.user_id
    session.blu.roster[TF2Class.SOLDIER] = cap_blu
    session.red.roster[TF2Class.DEMOMAN] = cap_red

    # Deliberately mix join order: Regular, Experienced, Prev Med, Tadpoles
    bans = frozenset(
        {TF2Class.SCOUT, TF2Class.PYRO, TF2Class.HEAVY, TF2Class.SNIPER}
    )
    reg_uid = 200000000000000000
    exp_uid = 200000000000000001
    tad1_uid = 200000000000000014
    tad2_uid = 200000000000000015
    for i in range(16):
        uid = 200000000000000000 + i
        is_tad = uid in (tad1_uid, tad2_uid)
        is_reg = uid == reg_uid
        player = Player(
            uid,
            f"Player{i}",
            is_tadpole=is_tad,
            is_experienced=(not is_tad and not is_reg),
            banned_classes=frozenset() if is_tad else bans,
        )
        session.players[uid] = player
        session.unpicked_ids.append(uid)

    embeds = build_pug_embeds(session, class_emojis=emojis)
    assert len(embeds) == 2
    for em in embeds:
        _assert_valid_discord_embed(em)
    assert sum(len(em) for em in embeds) <= 6000

    draft_embed, pool_embed = embeds
    assert draft_embed.title == "Draft — 🔒 Restricted"
    assert all(not f.name.startswith("Pool") for f in draft_embed.fields)
    assert pool_embed.title == "Pool (16)"
    assert pool_embed.fields == []
    pool_desc = pool_embed.description or ""
    assert len(pool_desc) > 1024  # Would have crashed old single-field layout!
    assert len(pool_desc) <= 4096
    for uid in session.unpicked_ids:
        assert f"<@{uid}>" in pool_desc
    assert emojis[TF2Class.SNIPER] in pool_desc

    # Restricted order: Tadpoles -> Prev Med -> Experienced -> Regular
    lines = pool_desc.splitlines()
    idx_of = lambda u: next(i for i, ln in enumerate(lines) if f"<@{u}>" in ln)
    assert idx_of(tad1_uid) < idx_of(med_uid) < idx_of(exp_uid) < idx_of(reg_uid)

    # Unrestricted order: Prev Med -> Experienced -> Regular -> Tadpoles (Tadpoles LAST!)
    session.mode = PugMode.UNRESTRICTED
    unres_embeds = build_pug_embeds(session, class_emojis=emojis)
    unres_lines = (unres_embeds[1].description or "").splitlines()
    u_idx = lambda u: next(i for i, ln in enumerate(unres_lines) if f"<@{u}>" in ln)
    assert u_idx(med_uid) < u_idx(exp_uid) < u_idx(reg_uid) < u_idx(tad1_uid)
    assert u_idx(reg_uid) < u_idx(tad2_uid)

    # Dropdown matches the same draft order when selecting from remaining players
    session.prev_med_ids = frozenset()
    dpv = DraftPlayerView(MagicMock(), 42, session)
    opt_ids = [int(opt.value) for opt in dpv.children[0].options]
    assert opt_ids.index(exp_uid) < opt_ids.index(reg_uid) < opt_ids.index(tad1_uid)

    # Empty pool -> single embed only
    session.unpicked_ids = []
    assert len(build_pug_embeds(session, class_emojis=emojis)) == 1


def test_draft_pool_falls_back_to_text_hints_when_emojis_exceed_6000_embed_limit() -> None:
    from tf2_pug_bot.bot.embeds import build_pug_embeds
    from tf2_pug_bot.pug.models import Player, PugMode, PugPhase, TF2Class

    # Long emoji names + all 9 banned classes on all 16 unpicked players ->
    # raw emoji pool alone would exceed Discord's 4,096 desc / 6,000 combined embed limit.
    emojis = _make_realistic_class_emojis(prefix="tf2_highlander_class_")
    session = PugSession(team_size=9)
    session.mode = PugMode.UNRESTRICTED
    session.phase = PugPhase.DRAFT_PLAYER_PICK

    cap_blu = Player(100000000000000001, "Bill", is_experienced=True)
    cap_red = Player(100000000000000002, "RedCap", is_experienced=True)
    session.players[cap_blu.user_id] = cap_blu
    session.players[cap_red.user_id] = cap_red
    session.blu.captain_id = cap_blu.user_id
    session.red.captain_id = cap_red.user_id
    session.blu.roster[TF2Class.MEDIC] = cap_blu
    session.red.roster[TF2Class.MEDIC] = cap_red

    all_classes = frozenset(TF2Class)
    for i in range(16):
        uid = 300000000000000000 + i
        session.players[uid] = Player(
            uid,
            f"AllClass{i}",
            is_experienced=True,
            banned_classes=all_classes,
        )
        session.unpicked_ids.append(uid)

    embeds = build_pug_embeds(session, class_emojis=emojis)
    assert len(embeds) == 2
    for em in embeds:
        _assert_valid_discord_embed(em)
    assert sum(len(em) for em in embeds) <= 6000

    pool_desc = embeds[1].description or ""
    for uid in session.unpicked_ids:
        assert f"<@{uid}>" in pool_desc
    # Degraded cleanly from custom emojis to text class names so all hints still fit
    assert "⭐" in pool_desc
    assert "Scout" in pool_desc


def test_truncate_text_never_splits_custom_emoji_or_mention() -> None:
    from tf2_pug_bot.bot.embeds import _truncate_text

    text = "<@123456789012345678> ⭐ <:scout:1234567890123456789> <:sniper:1234567890123456789>"
    truncated = _truncate_text(text, 40)
    assert len(truncated) <= 40
    assert truncated.endswith("…")
    assert truncated.count("<") == truncated.count(">")


async def test_captain_class_pick_transition_to_draft_respects_discord_embed_limits(
    tmp_path: Path,
) -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.pug.models import Player, PugMode, PugPhase, TF2Class

    guild = MagicMock(spec=discord.Guild)
    guild.id = 42
    guild.get_member.return_value = None
    emoji_map = {
        "scout": 1234567890123456781,
        "soldier": 1234567890123456782,
        "pyro": 1234567890123456783,
        "demo": 1234567890123456784,
        "heavy": 1234567890123456785,
        "engi": 1234567890123456786,
        "medic": 1234567890123456787,
        "sniper": 1234567890123456788,
        "spy": 1234567890123456789,
    }
    guild_emojis = []
    for ename, eid in emoji_map.items():
        em = MagicMock()
        em.name = ename
        em.__str__.return_value = f"<:{ename}:{eid}>"
        guild_emojis.append(em)
    guild.emojis = guild_emojis

    edited_embed_lists: list[list[discord.Embed]] = []

    async def _checked_edit(**kwargs):
        embeds = list(kwargs.get("embeds") or [])
        if kwargs.get("embed") is not None:
            embeds = [kwargs["embed"]]
        if embeds:
            for em in embeds:
                _assert_valid_discord_embed(em)
            assert sum(len(em) for em in embeds) <= 6000
            edited_embed_lists.append(embeds)

    msg = MagicMock(spec=discord.Message)
    msg.id = 9001
    msg.edit = AsyncMock(side_effect=_checked_edit)
    msg.delete = AsyncMock()

    sent_pings: list[str] = []

    async def _checked_send(content: str = "", **kwargs):
        embeds = list(kwargs.get("embeds") or [])
        if kwargs.get("embed") is not None:
            embeds = [kwargs["embed"]]
        for em in embeds:
            _assert_valid_discord_embed(em)
        assert sum(len(em) for em in embeds) <= 6000
        if content:
            sent_pings.append(content)
        m = MagicMock(spec=discord.Message)
        m.edit = AsyncMock()
        m.delete = AsyncMock()
        return m

    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 777
    channel.name = "pugbot"
    channel.guild = guild
    channel.send = AsyncMock(side_effect=_checked_send)

    cog = PugCog(
        bot=MagicMock(),
        config=BotConfig(class_emoji_mode=True),
        serveme=ServemeClient(api_key=""),
        rcon=SourceRconClient(),
        history=PugHistoryStore(tmp_path / "history.json"),
    )

    session = PugSession(team_size=9)
    session.mode = PugMode.RESTRICTED
    session.phase = PugPhase.CAPTAIN_CLASS_PICK
    blu_id = 100000000000000001
    red_id = 100000000000000002
    session.players[blu_id] = Player(blu_id, "Bill", is_experienced=True)
    session.players[red_id] = Player(red_id, "RedCap", is_experienced=True)
    session.blu.captain_id = blu_id
    session.red.captain_id = red_id

    bans = frozenset(
        {TF2Class.SCOUT, TF2Class.SOLDIER, TF2Class.PYRO, TF2Class.SNIPER}
    )
    for i in range(16):
        uid = 400000000000000000 + i
        session.players[uid] = Player(
            uid,
            f"P{i}",
            is_tadpole=(i < 2),
            is_experienced=(i >= 2),
            banned_classes=frozenset() if i < 2 else bans,
        )
        session.unpicked_ids.append(uid)

    state = ChannelPugState(session=session, message=msg)
    cog.live_matches[channel.id] = state

    def _interaction(uid: int):
        inter = MagicMock(spec=discord.Interaction)
        inter.user = MagicMock(id=uid)
        inter.channel = channel
        inter.guild = guild
        inter.response = MagicMock()
        inter.response.is_done.return_value = False
        inter.response.defer = AsyncMock()
        inter.response.send_message = AsyncMock()
        inter.followup = MagicMock()
        inter.followup.send = AsyncMock()
        return inter

    # Captain 1 (RED) picks Demoman -> stays in CAPTAIN_CLASS_PICK
    await cog.handle_captain_class_pick(_interaction(red_id), channel.id, TF2Class.DEMOMAN)
    assert session.phase == PugPhase.CAPTAIN_CLASS_PICK
    assert session.red.class_of(red_id) == TF2Class.DEMOMAN

    # Captain 2 (BLU) picks Soldier -> transitions to DRAFT_PLAYER_PICK and renders 2 embeds cleanly
    await cog.handle_captain_class_pick(_interaction(blu_id), channel.id, TF2Class.SOLDIER)
    assert session.phase == PugPhase.DRAFT_PLAYER_PICK
    assert session.blu.class_of(blu_id) == TF2Class.SOLDIER
    assert len(edited_embed_lists[-1]) == 2
    assert edited_embed_lists[-1][0].title == "Draft — 🔒 Restricted"
    assert edited_embed_lists[-1][1].title == "Pool (16)"
    assert any(f"<@{blu_id}>" in p for p in sent_pings)

    await cog.cog_unload()


async def test_auto_ready_pings_only_unready_renders_badge_and_handles_manual_click(
    tmp_path: Path,
) -> None:
    import time
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.pug.models import Player, PugPhase

    cfg = BotConfig(
        team_size=2,
        mock_serveme=True,
        queue_expire_timeout=0,
        ready_up_timeout=120,
        auto_ready_timeout=300,
        live_event_min_players=0,
    )
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 810
    channel.name = "pugbot"
    channel.guild = MagicMock()
    channel.guild.id = 8100
    channel.guild.emojis = []
    channel.guild.get_channel.return_value = None
    channel.guild.get_member.return_value = None

    sent_messages: list[MagicMock] = []

    async def _fake_send(*args, **kwargs):
        m = MagicMock(spec=discord.Message)
        m.id = 7000 + len(sent_messages)
        m.edit = AsyncMock()
        m.delete = AsyncMock()
        m._send_args = args
        m._send_kwargs = kwargs
        sent_messages.append(m)
        return m

    channel.send = AsyncMock(side_effect=_fake_send)

    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=MagicMock(close=AsyncMock()),
        rcon=MagicMock(),
        history=PugHistoryStore(tmp_path / "history.json"),
    )

    state = await cog.open_new_queue(channel)
    # Players 1 & 2 joined >5m ago (expired), Player 3 joined 1m ago, Player 4 joins now
    old_ts = time.time() - 400
    state.session.add_player(Player(1, "Old1"), now=old_ts)
    state.session.add_player(Player(2, "Old2"), now=old_ts)
    state.session.add_player(Player(3, "Recent3"), now=time.time() - 60)

    await cog.handle_join(
        _make_fake_interaction(channel, _make_fake_member(4, "Fresh4")),
        channel.id,
    )

    assert cog.live_matches[channel.id] is state
    assert state.session.phase == PugPhase.READY_UP
    assert state.session.ready_ids == {3, 4}
    assert state.session.auto_ready_ids == {3, 4}

    # Ready-Up embed renders 2/4 and marks auto-readied players with *(auto)*
    ready_embed = state.message._send_kwargs["embed"]
    assert ready_embed.title == "Ready Up (2/4)"
    players_val = ready_embed.fields[0].value or ""
    assert "⏳ <@1>" in players_val
    assert "⏳ <@2>" in players_val
    assert "✅ <@3> *(auto)*" in players_val
    assert "✅ <@4> *(auto)*" in players_val

    # Ready-Up ping ONLY mentions unready players (1 & 2), NOT auto-readied (3 & 4)
    assert state.ping_message is not None
    ping_text = state.ping_message._send_args[0]
    assert "<@1>" in ping_text and "<@2>" in ping_text
    assert "<@3>" not in ping_text and "<@4>" not in ping_text

    # Auto-readied player 3 clicks Ready manually -> refreshes deadline & clears *(auto)*
    prev_deadline = state.session.auto_ready_until[3]
    await cog.handle_ready(
        _make_fake_interaction(channel, _make_fake_member(3, "Recent3")),
        channel.id,
    )
    assert state.session.phase == PugPhase.READY_UP
    assert 3 not in state.session.auto_ready_ids
    assert state.session.auto_ready_until[3] > prev_deadline

    # Unready players 1 & 2 click Ready -> advances to MAP_VOTE (sending Map Vote V2 message + ping)
    await cog.handle_ready(
        _make_fake_interaction(channel, _make_fake_member(1, "Old1")),
        channel.id,
    )
    await cog.handle_ready(
        _make_fake_interaction(channel, _make_fake_member(2, "Old2")),
        channel.id,
    )
    assert state.session.phase == PugPhase.MAP_VOTE
    assert state.ping_message is not None
    assert "Map vote!" in state.ping_message._send_args[0]

    await cog.cog_unload()


async def test_auto_ready_all_recent_joins_skip_ready_up_and_open_next_queue(
    tmp_path: Path,
) -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.pug.models import PugPhase

    cfg = BotConfig(
        team_size=2,
        mock_serveme=True,
        queue_expire_timeout=0,
        auto_ready_timeout=300,
        live_event_min_players=0,
    )
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 811
    channel.name = "pugbot"
    channel.guild = MagicMock()
    channel.guild.id = 8110
    channel.guild.emojis = []
    channel.guild.get_channel.return_value = None
    channel.guild.get_member.return_value = None

    sent_messages: list[MagicMock] = []

    async def _fake_send(*args, **kwargs):
        m = MagicMock(spec=discord.Message)
        m.id = 7100 + len(sent_messages)
        m.edit = AsyncMock()
        m.delete = AsyncMock()
        m._send_args = args
        m._send_kwargs = kwargs
        sent_messages.append(m)
        return m

    channel.send = AsyncMock(side_effect=_fake_send)

    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=MagicMock(close=AsyncMock()),
        rcon=MagicMock(),
        history=PugHistoryStore(tmp_path / "history.json"),
    )
    cog.planner.on_pug_started = AsyncMock()

    state = await cog.open_new_queue(channel)
    for uid in (1, 2, 3, 4):
        await cog.handle_join(
            _make_fake_interaction(channel, _make_fake_member(uid, f"P{uid}")),
            channel.id,
        )

    # All 4 joined within 5m -> skips READY_UP straight to MAP_VOTE!
    assert cog.live_matches[channel.id] is state
    assert state.session.phase == PugPhase.MAP_VOTE
    assert state.message_is_v2 is True
    assert state.ping_message is not None
    assert "Map vote!" in state.ping_message._send_args[0]
    next_q = cog.channels[channel.id]
    assert next_q is not state
    assert next_q.session.phase == PugPhase.QUEUE
    assert next_q.session.defer_ready_up is True
    cog.planner.on_pug_started.assert_awaited_once_with(channel.guild)

    await cog.cog_unload()


async def test_auto_ready_next_queue_backfill_preserves_original_join_time(
    tmp_path: Path,
) -> None:
    import time
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.pug.models import Player, PugPhase

    cfg = BotConfig(
        team_size=2,
        mock_serveme=True,
        queue_expire_timeout=0,
        auto_ready_timeout=300,
        live_event_min_players=0,
    )
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 812
    channel.name = "pugbot"
    channel.guild = MagicMock()
    channel.guild.id = 8120
    channel.guild.emojis = []
    channel.guild.get_channel.return_value = None
    channel.guild.get_member.return_value = None
    channel.send = AsyncMock(
        side_effect=lambda *a, **kw: MagicMock(
            spec=discord.Message,
            edit=AsyncMock(),
            delete=AsyncMock(),
            _send_args=a,
            _send_kwargs=kw,
        )
    )

    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=MagicMock(close=AsyncMock()),
        rcon=MagicMock(),
        history=PugHistoryStore(tmp_path / "history.json"),
    )

    # P1..P3 joined >5m ago, P4 joins now -> READY_UP with only P4 auto-readied
    pug_state = await cog.open_new_queue(channel)
    old_ts = time.time() - 600
    for uid in (1, 2, 3):
        pug_state.session.add_player(Player(uid, f"P{uid}"), now=old_ts)
    await cog.handle_join(
        _make_fake_interaction(channel, _make_fake_member(4, "P4")),
        channel.id,
    )
    assert pug_state.session.phase == PugPhase.READY_UP

    # P1 & P2 manually click Ready (P3 remains unready so READY_UP stays open)
    for uid in (1, 2):
        pug_state.session.mark_ready(uid)

    # Next Queue has P10 (joined 10m ago -> expired!) and P11 (joined 20s ago -> fresh!)
    next_q = cog.channels[channel.id]
    next_q.session.add_player(Player(10, "StaleNext10"), now=time.time() - 600)
    next_q.session.add_player(Player(11, "FreshNext11"), now=time.time() - 20)

    # Auto-readied P4 declines -> P10 backfills, P1 & P2 auto-ready, stale P10 & P3 do NOT!
    await cog.handle_not_ready(
        _make_fake_interaction(channel, _make_fake_member(4, "P4")),
        channel.id,
    )
    assert pug_state.session.phase == PugPhase.READY_UP
    assert set(pug_state.session.players.keys()) == {1, 2, 3, 10}
    assert pug_state.session.ready_ids == {1, 2}
    assert pug_state.session.auto_ready_ids == {1, 2}
    assert 10 not in pug_state.session.ready_ids
    assert "<@10>" in pug_state.ping_message._send_args[0]
    assert "<@3>" in pug_state.ping_message._send_args[0]
    assert "<@1>" not in pug_state.ping_message._send_args[0]

    # P3 clicks Ready, then P10 declines -> fresh P11 backfills -> all 4 (1, 2, 3, 11) auto-ready -> MAP_VOTE!
    await cog.handle_ready(
        _make_fake_interaction(channel, _make_fake_member(3, "P3")),
        channel.id,
    )
    await cog.handle_not_ready(
        _make_fake_interaction(channel, _make_fake_member(10, "StaleNext10")),
        channel.id,
    )
    assert pug_state.session.phase == PugPhase.MAP_VOTE
    assert set(pug_state.session.players.keys()) == {1, 2, 3, 11}
    assert pug_state.ping_message is not None
    assert "Map vote!" in pug_state.ping_message._send_args[0]

    await cog.cog_unload()


async def test_sim_fill_does_not_auto_ready_simulated_players(tmp_path: Path) -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.pug.models import PugPhase

    cfg = BotConfig(
        team_size=2,
        dev_mode=True,
        mock_serveme=True,
        queue_expire_timeout=0,
        auto_ready_timeout=300,
        live_event_min_players=0,
    )
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 813
    channel.name = "pugbot"
    channel.guild = MagicMock()
    channel.guild.id = 8130
    channel.guild.emojis = []
    channel.guild.get_channel.return_value = None
    channel.guild.get_member.return_value = None
    channel.send = AsyncMock(
        side_effect=lambda *a, **kw: MagicMock(
            spec=discord.Message, edit=AsyncMock(), delete=AsyncMock()
        )
    )

    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=MagicMock(close=AsyncMock()),
        rcon=MagicMock(),
        history=PugHistoryStore(tmp_path / "history.json"),
    )

    state = await cog.open_new_queue(channel)
    host = _make_fake_member(1, "Host", is_admin=True)
    await cog.handle_join(_make_fake_interaction(channel, host), channel.id)
    await cog.cmd_sim_fill.callback(cog, _make_fake_interaction(channel, host))

    # Human host is auto-readied from Join, simulated players are NOT -> enters READY_UP at 1/4
    assert state.session.phase == PugPhase.READY_UP
    assert state.session.ready_ids == {1}
    assert state.session.auto_ready_ids == {1}

    await cog.cog_unload()


async def test_next_queue_join_during_slow_reuse_edit_never_spawns_duplicate_message(
    tmp_path: Path,
) -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.pug.models import PugPhase

    cfg = BotConfig(
        team_size=2,
        mock_serveme=True,
        queue_expire_timeout=0,
        auto_ready_timeout=0,
        live_event_min_players=0,
    )
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 820
    channel.name = "pugbot"
    channel.guild = MagicMock()
    channel.guild.id = 8200
    channel.guild.emojis = []
    channel.guild.get_channel.return_value = None
    channel.guild.get_member.return_value = None

    sent_messages: list[MagicMock] = []
    edit_started = asyncio.Event()
    allow_edit_finish = asyncio.Event()
    block_next_queue_edit = False

    async def _fake_send(*args, **kwargs):
        m = MagicMock(spec=discord.Message)
        m.id = 9000 + len(sent_messages)
        m.delete = AsyncMock()
        m._send_args = args
        m._send_kwargs = kwargs
        m._edits: list[dict] = []

        async def _fake_edit(**edit_kwargs):
            embed = edit_kwargs.get("embed")
            if (
                block_next_queue_edit
                and embed is not None
                and (embed.title or "").startswith("Next Highlander PUG (0/")
            ):
                edit_started.set()
                await allow_edit_finish.wait()
            m._edits.append(edit_kwargs)

        m.edit = AsyncMock(side_effect=_fake_edit)
        sent_messages.append(m)
        return m

    channel.send = AsyncMock(side_effect=_fake_send)

    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=MagicMock(close=AsyncMock()),
        rcon=MagicMock(),
        history=PugHistoryStore(tmp_path / "history.json"),
    )
    cog._refresh_min_interval = 0.0

    pug_state = await cog.open_new_queue(channel)
    original_msg = pug_state.message
    assert original_msg is sent_messages[0]

    for uid in (1, 2, 3):
        await cog.handle_join(
            _make_fake_interaction(channel, _make_fake_member(uid, f"P{uid}")),
            channel.id,
        )

    # 4th player fills queue -> open_new_queue edits original_msg into "Next Highlander PUG (0/4)"
    # Simulate a slow Discord 429 retry on that edit while a 5th player clicks Join!
    block_next_queue_edit = True
    fill_task = asyncio.create_task(
        cog.handle_join(
            _make_fake_interaction(channel, _make_fake_member(4, "P4")),
            channel.id,
        )
    )
    await asyncio.wait_for(edit_started.wait(), timeout=2.0)

    # Player 5 clicks Join while open_new_queue is still awaiting original_msg.edit(...)
    p5_task = asyncio.create_task(
        cog.handle_join(
            _make_fake_interaction(channel, _make_fake_member(5, "P5")),
            channel.id,
        )
    )
    await asyncio.sleep(0.05)

    # Release the slow edit and wait for both handlers to finish
    block_next_queue_edit = False
    allow_edit_finish.set()
    await asyncio.gather(fill_task, p5_task)

    next_q = cog.channels[channel.id]
    if next_q.refresh_task is not None:
        await next_q.refresh_task

    assert next_q is not pug_state
    assert next_q.message is original_msg
    assert list(next_q.session.players.keys()) == [5]

    # No duplicate "Next Highlander PUG" message was ever sent!
    next_pug_sends = [
        m
        for m in sent_messages
        if m._send_kwargs.get("embed") is not None
        and (m._send_kwargs["embed"].title or "").startswith("Next Highlander PUG")
    ]
    assert next_pug_sends == []

    # Final edit on original_msg shows 1/4 (not clobbered back to 0/4)
    assert original_msg._edits[-1]["embed"].title == "Next Highlander PUG (1/4)"

    # When Ready-Up reverts to single queue (2 drop, 1 backfills -> 3/4), original_msg is deleted cleanly
    pug_state.session.mark_ready(1)
    pug_state.session.mark_ready(2)
    await cog._on_ready_timeout(channel, pug_state)
    assert channel.id not in cog.live_matches
    assert cog.channels[channel.id] is pug_state
    assert pug_state.session.phase == PugPhase.QUEUE
    assert set(pug_state.session.players.keys()) == {1, 2, 5}
    original_msg.delete.assert_awaited_once()

    await cog.cog_unload()


async def test_ready_up_revert_during_slow_next_queue_edit_deletes_reused_message(
    tmp_path: Path,
) -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.pug.models import PugPhase

    cfg = BotConfig(
        team_size=2,
        mock_serveme=True,
        queue_expire_timeout=60,
        auto_ready_timeout=0,
        live_event_min_players=0,
    )
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 821
    channel.name = "pugbot"
    channel.guild = MagicMock()
    channel.guild.id = 8210
    channel.guild.emojis = []
    channel.guild.get_channel.return_value = None
    channel.guild.get_member.return_value = None

    edit_started = asyncio.Event()
    allow_edit_finish = asyncio.Event()
    block_next_queue_edit = False

    async def _fake_send(*args, **kwargs):
        m = MagicMock(spec=discord.Message)
        m.delete = AsyncMock()

        async def _fake_edit(**edit_kwargs):
            embed = edit_kwargs.get("embed")
            if (
                block_next_queue_edit
                and embed is not None
                and (embed.title or "").startswith("Next Highlander PUG")
            ):
                edit_started.set()
                await allow_edit_finish.wait()

        m.edit = AsyncMock(side_effect=_fake_edit)
        return m

    channel.send = AsyncMock(side_effect=_fake_send)

    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=MagicMock(close=AsyncMock()),
        rcon=MagicMock(),
        history=PugHistoryStore(tmp_path / "history.json"),
    )

    pug_state = await cog.open_new_queue(channel)
    original_msg = pug_state.message

    for uid in (1, 2, 3):
        await cog.handle_join(
            _make_fake_interaction(channel, _make_fake_member(uid, f"P{uid}")),
            channel.id,
        )

    block_next_queue_edit = True
    fill_task = asyncio.create_task(
        cog.handle_join(
            _make_fake_interaction(channel, _make_fake_member(4, "P4")),
            channel.id,
        )
    )
    await asyncio.wait_for(edit_started.wait(), timeout=2.0)

    # While Next Queue edit is still in flight, Ready-Up reverts to single queue!
    next_q = cog.channels[channel.id]
    revert_task = asyncio.create_task(
        cog.handle_not_ready(
            _make_fake_interaction(channel, _make_fake_member(4, "P4")),
            channel.id,
        )
    )
    await asyncio.sleep(0.05)

    block_next_queue_edit = False
    allow_edit_finish.set()
    await asyncio.gather(fill_task, revert_task)

    assert channel.id not in cog.live_matches
    assert cog.channels[channel.id] is pug_state
    assert pug_state.session.phase == PugPhase.QUEUE
    assert pug_state.session.defer_ready_up is False
    assert set(pug_state.session.players.keys()) == {1, 2, 3}
    # Reused message that was edited into "Next Highlander PUG" was immediately deleted!
    original_msg.delete.assert_awaited_once()
    assert next_q.message is None
    assert next_q.timer_task is None

    await cog.cog_unload()


async def test_ready_up_revert_before_open_new_queue_does_not_overwrite_single_queue(
    tmp_path: Path,
) -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.pug.models import PugPhase

    cfg = BotConfig(
        team_size=2,
        mock_serveme=True,
        queue_expire_timeout=0,
        auto_ready_timeout=0,
        live_event_min_players=0,
    )
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 822
    channel.name = "pugbot"
    channel.guild = MagicMock()
    channel.guild.id = 8220
    channel.guild.emojis = []
    channel.guild.get_channel.return_value = None
    channel.guild.get_member.return_value = None
    channel.send = AsyncMock(
        side_effect=lambda *a, **kw: MagicMock(
            spec=discord.Message, edit=AsyncMock(), delete=AsyncMock()
        )
    )

    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=MagicMock(close=AsyncMock()),
        rcon=MagicMock(),
        history=PugHistoryStore(tmp_path / "history.json"),
    )

    clear_started = asyncio.Event()
    allow_clear_finish = asyncio.Event()

    async def _slow_clear_lobby_reminder(_channel_id: int) -> None:
        clear_started.set()
        await allow_clear_finish.wait()

    cog._clear_lobby_reminder = _slow_clear_lobby_reminder  # type: ignore[method-assign]

    pug_state = await cog.open_new_queue(channel)
    original_msg = pug_state.message

    for uid in (1, 2, 3):
        await cog.handle_join(
            _make_fake_interaction(channel, _make_fake_member(uid, f"P{uid}")),
            channel.id,
        )

    fill_task = asyncio.create_task(
        cog.handle_join(
            _make_fake_interaction(channel, _make_fake_member(4, "P4")),
            channel.id,
        )
    )
    await asyncio.wait_for(clear_started.wait(), timeout=2.0)

    # Ready-Up reverts BEFORE open_new_queue even runs!
    await cog._on_ready_timeout(channel, pug_state)
    allow_clear_finish.set()
    await fill_task

    assert channel.id not in cog.live_matches
    assert cog.channels[channel.id] is pug_state
    assert pug_state.session.phase == PugPhase.QUEUE
    assert pug_state.session.defer_ready_up is False
    # Old reusable message was deleted rather than turned into a stale Next Queue!
    original_msg.delete.assert_awaited_once()

    await cog.cog_unload()


async def test_failed_next_queue_delete_on_revert_is_retried_and_cleaned_up(
    tmp_path: Path,
) -> None:
    from unittest.mock import AsyncMock

    import discord

    from tf2_pug_bot.pug.models import PugPhase

    cfg = BotConfig(
        team_size=2,
        mock_serveme=True,
        queue_expire_timeout=0,
        auto_ready_timeout=0,
        live_event_min_players=0,
    )
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 823
    channel.name = "pugbot"
    channel.guild = MagicMock()
    channel.guild.id = 8230
    channel.guild.emojis = []
    channel.guild.get_channel.return_value = None
    channel.guild.get_member.return_value = None
    channel.send = AsyncMock(
        side_effect=lambda *a, **kw: MagicMock(
            spec=discord.Message, edit=AsyncMock(), delete=AsyncMock()
        )
    )

    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=MagicMock(close=AsyncMock()),
        rcon=MagicMock(),
        history=PugHistoryStore(tmp_path / "history.json"),
    )

    pug_state = await cog.open_new_queue(channel)
    for uid in (1, 2, 3, 4):
        await cog.handle_join(
            _make_fake_interaction(channel, _make_fake_member(uid, f"P{uid}")),
            channel.id,
        )

    next_q = cog.channels[channel.id]
    next_q_msg = next_q.message
    assert next_q_msg is not None

    # Simulate a transient Discord error on the first delete attempt
    delete_attempts = 0

    async def _flaky_delete() -> None:
        nonlocal delete_attempts
        delete_attempts += 1
        if delete_attempts == 1:
            raise RuntimeError("transient Discord 503")

    next_q_msg.delete = AsyncMock(side_effect=_flaky_delete)

    await cog.handle_not_ready(
        _make_fake_interaction(channel, _make_fake_member(4, "P4")),
        channel.id,
    )

    assert channel.id not in cog.live_matches
    assert cog.channels[channel.id] is pug_state
    assert pug_state.session.phase == PugPhase.QUEUE
    # 1st attempt failed during collapse; 2nd attempt succeeded immediately during _apply_phase_io refresh!
    assert delete_attempts == 2
    assert channel.id not in cog._stale_messages

    await cog.cog_unload()


