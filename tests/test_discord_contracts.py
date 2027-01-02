"""Prod-scale 9v9 end-to-end, concurrency burst, and Discord contract fuzz tests.

Every Discord API call in this file goes through `tests/discord_fakes.py`,
which enforces Discord's real embed, component/V2, interaction-ack, and
scheduled-event limits with optional simulated HTTP latency.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import discord
import pytest

from discord_fakes import (
    DiscordContractError,
    StrictFakeGuild,
    StrictFakeInteraction,
    StrictFakeTextChannel,
    StrictFakeVoiceChannel,
    make_class_emoji_mocks,
    make_prod_like_roster_members,
    make_realistic_member,
    validate_discord_embed,
    validate_discord_view,
)
from tf2_pug_bot.bot.embeds import (
    build_finished_embed,
    build_pug_embed,
    build_pug_embeds,
    resolve_class_emojis,
)
from tf2_pug_bot.bot.planner_manager import PlanManager
from tf2_pug_bot.bot.planner_ui import (
    PlanDraft,
    PlanPollView,
    build_plan_embed,
    build_plan_setup_embed,
)
from tf2_pug_bot.bot.pug_cog import PugCog
from tf2_pug_bot.bot.views import MapVoteGridLayoutView, build_view_for_phase
from tf2_pug_bot.config import DEFAULT_MAP_POOL, BotConfig
from tf2_pug_bot.pug.engine import PugSession
from tf2_pug_bot.pug.history import PugHistoryStore
from tf2_pug_bot.pug.models import (
    MapVoteEntry,
    MapVoteResult,
    Player,
    PugMode,
    PugPhase,
    ServerInfo,
    TF2Class,
)
from tf2_pug_bot.pug.planner import PugPlan, PugPlanStore
from tf2_pug_bot.serveme.client import ServemeClient
from tf2_pug_bot.serveme.rcon import SourceRconClient


def _make_bot_mock(guild: StrictFakeGuild) -> MagicMock:
    bot = MagicMock()
    bot.user = MagicMock(id=999000000000000001)
    bot.get_guild.return_value = guild
    bot.get_channel.side_effect = guild.get_channel
    bot.add_view = MagicMock()
    return bot


async def _wait_for_cog_background(
    cog: PugCog, channel_id: int, *, timeout: float = 3.0
) -> None:
    """Drain coalesced refresh and presence tasks cleanly."""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        pending = []
        for state in (cog.channels.get(channel_id), cog.live_matches.get(channel_id)):
            if state is not None and state.refresh_task and not state.refresh_task.done():
                pending.append(state.refresh_task)
        ptask = cog._presence_tasks.get(channel_id)
        if ptask and not ptask.done():
            pending.append(ptask)
        if not pending:
            return
        await asyncio.sleep(0.01)


# ---------------------------------------------------------------------------
# 1. Meta-tests: ensure our Discord contract validator actually catches bugs
# ---------------------------------------------------------------------------


def test_discord_contract_validator_catches_real_violations() -> None:
    # Field value > 1024 chars (exact prod crash)
    bad_field = discord.Embed(title="Draft")
    bad_field.add_field(name="Pool (16)", value="x" * 1025)
    with pytest.raises(DiscordContractError, match="1024"):
        validate_discord_embed(bad_field)

    # Total embed > 6000 chars across valid <=1024 fields
    too_big = discord.Embed(title="Huge")
    for i in range(6):
        too_big.add_field(name=f"F{i}", value="x" * 1005)
    with pytest.raises(DiscordContractError, match="6000"):
        validate_discord_embed(too_big)

    # Duplicate custom_id in same view
    dup_view = discord.ui.View(timeout=None)
    dup_view.add_item(discord.ui.Button(label="A", custom_id="same_id"))
    dup_view.add_item(discord.ui.Button(label="B", custom_id="same_id"))
    with pytest.raises(DiscordContractError, match="duplicate"):
        validate_discord_view(dup_view)

    # Duplicate option values in a Select menu
    dup_select_view = discord.ui.View(timeout=None)
    dup_select_view.add_item(
        discord.ui.Select(
            options=[
                discord.SelectOption(label="Scout", value="same"),
                discord.SelectOption(label="Soldier", value="same"),
            ]
        )
    )
    with pytest.raises(DiscordContractError, match="duplicate value"):
        validate_discord_view(dup_select_view)

    # Components V2 cannot mix with embed or content
    v2_view = discord.ui.LayoutView(timeout=None)
    v2_view.add_item(discord.ui.TextDisplay("hello"))
    with pytest.raises(DiscordContractError, match="Components V2"):
        validate_discord_view(v2_view, has_embed=True)


async def test_strict_fake_message_and_interaction_enforce_lifecycle() -> None:
    guild = StrictFakeGuild()
    channel = guild.add_channel(StrictFakeTextChannel(100, "pugbot", guild))
    member = make_realistic_member(200000000000000001, "Tester", guild=guild)

    # Cannot edit a Components V2 message to attach an embed
    v2_view = discord.ui.LayoutView(timeout=None)
    v2_view.add_item(discord.ui.TextDisplay("Map Vote"))
    v2_msg = await channel.send(view=v2_view)
    with pytest.raises(DiscordContractError, match="Components V2"):
        await v2_msg.edit(embed=discord.Embed(title="Oops"))

    # Cannot followup before ack, and cannot double-ack
    inter = StrictFakeInteraction(member, channel, guild)
    with pytest.raises(DiscordContractError, match="before acknowledging"):
        await inter.followup.send("too early", ephemeral=True)
    await inter.response.defer()
    with pytest.raises(discord.InteractionResponded):
        await inter.response.defer()


# ---------------------------------------------------------------------------
# 2. Full 9v9 prod-realistic end-to-end PUG lifecycle through PugCog
# ---------------------------------------------------------------------------


async def test_full_9v9_prod_lifecycle_end_to_end_under_strict_discord_contracts(
    tmp_path: Path,
) -> None:
    """Exercise every phase of a 9v9 Highlander PUG with prod settings & strict validation."""
    guild = StrictFakeGuild(with_class_emojis=True, http_latency=0.005)
    channel = guild.add_channel(
        StrictFakeTextChannel(1583861873433120900, "pugbot", guild, http_latency=0.005)
    )
    lobby_vc = guild.add_channel(
        StrictFakeVoiceChannel(1583861337937940530, "PUG Lobby", guild)
    )
    blu_vc = guild.add_channel(
        StrictFakeVoiceChannel(1583861415221923931, "BLU", guild)
    )
    red_vc = guild.add_channel(
        StrictFakeVoiceChannel(1583861373622820997, "RED", guild)
    )

    members = make_prod_like_roster_members(
        guild,
        count=20,
        tadpole_count=2,
        captain_banned_count=1,
        voice_channel=lobby_vc,
    )
    pug_members = members[:18]
    next_q_members = members[18:20]
    host_member = next(
        m for m in pug_members if any(r.name == "Pug Hosts" for r in m.roles)
    )

    cfg = BotConfig(
        pug_channel_id=channel.id,
        lobby_voice_channel_id=lobby_vc.id,
        blu_voice_channel_id=blu_vc.id,
        red_voice_channel_id=red_vc.id,
        live_event_min_players=6,
        team_size=9,
        draft_order="snake",
        mode_vote=False,
        auto_ready_timeout=0,
        class_emoji_mode=True,
        mock_serveme=True,
        reuse_server=True,
        map_pool=DEFAULT_MAP_POOL,
        history_file=tmp_path / "history.json",
        plans_file=tmp_path / "plans.json",
    )
    cog = PugCog(
        bot=_make_bot_mock(guild),
        config=cfg,
        serveme=ServemeClient(api_key=""),
        rcon=SourceRconClient(),
        history=PugHistoryStore(cfg.history_file),
    )
    cog._refresh_min_interval = 0.03
    cog._map_vote_refresh_interval = 0.04
    cog._presence_min_interval = 0.05

    all_interactions: list[StrictFakeInteraction] = []

    def _inter(member) -> StrictFakeInteraction:
        i = StrictFakeInteraction(member, channel, guild, http_latency=0.002)
        all_interactions.append(i)
        return i

    try:
        # 1. Open queue
        await cog.open_new_queue(channel)
        assert cog.channels[channel.id].session.phase == PugPhase.QUEUE

        # 2. 17 players join concurrently, then 18th fills queue -> READY_UP + Next Queue
        await asyncio.gather(
            *(cog.handle_join(_inter(m), channel.id) for m in pug_members[:17])
        )
        await cog.handle_join(_inter(pug_members[17]), channel.id)

        live_state = cog.live_matches[channel.id]
        assert live_state.session.phase == PugPhase.READY_UP
        assert channel.id in cog.channels
        assert cog.channels[channel.id].session.defer_ready_up is True

        # 3. Extra players join held Next Queue while PUG is setting up
        await asyncio.gather(
            *(cog.handle_join(_inter(m), channel.id) for m in next_q_members)
        )
        assert len(cog.channels[channel.id].session.players) == 2

        # 4. All 18 players ready up concurrently (plus duplicate clicks) -> MAP_VOTE
        ready_calls = [
            cog.handle_ready(_inter(m), channel.id) for m in pug_members
        ] + [
            cog.handle_ready(_inter(m), channel.id) for m in pug_members[:6]
        ]
        await asyncio.gather(*ready_calls)
        assert live_state.session.phase == PugPhase.MAP_VOTE
        assert live_state.session.mode == PugMode.RESTRICTED
        assert live_state.message is not None
        assert live_state.message.is_v2 is True

        # 5. All 18 players vote on maps concurrently -> CAPTAIN_VOLUNTEER (with result banner!)
        await asyncio.gather(
            *(
                cog.handle_map_vote(
                    _inter(m), channel.id, DEFAULT_MAP_POOL[idx % len(DEFAULT_MAP_POOL)]
                )
                for idx, m in enumerate(pug_members)
            )
        )
        assert live_state.session.phase == PugPhase.CAPTAIN_VOLUNTEER
        assert live_state.session.selected_map in DEFAULT_MAP_POOL
        assert live_state.message is not None
        assert live_state.message.is_v2 is False
        assert live_state.result_banner_attached is True

        # 6. Tadpole & Captain Banned are rejected; 2 eligible captains volunteer
        tadpole = pug_members[0]
        cap_banned = pug_members[2]
        cap_1 = pug_members[4]
        cap_2 = pug_members[5]
        await cog.handle_captain_volunteer(_inter(tadpole), channel.id)
        await cog.handle_captain_volunteer(_inter(cap_banned), channel.id)
        assert live_state.session.phase == PugPhase.CAPTAIN_VOLUNTEER

        await asyncio.gather(
            cog.handle_captain_volunteer(_inter(cap_1), channel.id),
            cog.handle_captain_volunteer(_inter(cap_2), channel.id),
        )
        assert live_state.session.phase == PugPhase.CAPTAIN_CLASS_PICK

        # 7. Both captains pick classes CONCURRENTLY -> transitions to DRAFT_PLAYER_PICK
        #    (Exact scenario that crashed prod on Pool (16) > 1024 chars!)
        blu_cap = guild.get_member(live_state.session.blu.captain_id)
        red_cap = guild.get_member(live_state.session.red.captain_id)
        assert blu_cap is not None and red_cap is not None
        await asyncio.gather(
            cog.handle_captain_class_pick(_inter(blu_cap), channel.id, TF2Class.SOLDIER),
            cog.handle_captain_class_pick(_inter(red_cap), channel.id, TF2Class.DEMOMAN),
        )
        assert live_state.session.phase == PugPhase.DRAFT_PLAYER_PICK
        assert live_state.message is not None
        assert len(live_state.message.embeds) == 2
        assert live_state.message.embeds[0].title == "Draft — 🔒 Restricted"
        assert live_state.message.embeds[1].title == "Pool (16)"
        assert live_state.message.embeds[1].fields == []
        pool_desc = live_state.message.embeds[1].description or ""
        assert 1024 < len(pool_desc) <= 4096

        # 8. Drive all 16 draft picks + class picks through PugCog handlers -> BOOKING -> LIVE
        steps = 0
        while live_state.session.phase in (
            PugPhase.DRAFT_PLAYER_PICK,
            PugPhase.DRAFT_CLASS_PICK,
        ):
            steps += 1
            assert steps <= 40, "Draft did not terminate within expected steps"
            sess = live_state.session

            # Exercise cross-team overlap: draft next player if open, else pick pending class
            if sess.can_draft_next_player():
                active_cap = guild.get_member(sess.active_team.captain_id)
                _, eligible = sess.eligible_draft_players()
                assert active_cap is not None and eligible
                await cog.handle_draft_player(
                    _inter(active_cap), channel.id, eligible[0].user_id
                )
            elif sess.pending_class_picks:
                tname, puid = next(iter(sess.pending_class_picks.items()))
                picker = guild.get_member(puid)
                team = sess.team_by_name(tname)
                allowed, _ = sess.eligible_classes_for(
                    sess.players[puid], team, is_captain_pick=False
                )
                assert picker is not None and allowed
                await cog.handle_draft_class_pick(
                    _inter(picker), channel.id, allowed[0], team_name=tname
                )

        assert len(live_state.session.blu.roster) == 9
        assert len(live_state.session.red.roster) == 9

        # Wait for async _book_and_go_live task to finish
        deadline = asyncio.get_running_loop().time() + 5.0
        while (
            live_state.session.phase != PugPhase.LIVE
            and asyncio.get_running_loop().time() < deadline
        ):
            await asyncio.sleep(0.01)

        assert live_state.session.phase == PugPhase.LIVE
        assert live_state.message is not None
        assert live_state.message.is_v2 is False
        # Wait briefly for post-LIVE VC move & Next Queue reposition
        await asyncio.sleep(0.05)
        assert len(blu_vc.members) == 9
        assert len(red_vc.members) == 9

        # 9. Participant clicks Connect button
        conn_inter = _inter(pug_members[0])
        await cog.handle_get_connect(conn_inter, channel.id)
        assert any("connect " in (r["content"] or "") for r in conn_inter.replies)

        # 10. Host clicks End PUG -> archives finished embed, returns VCs, records history
        await cog.handle_end_pug_button(_inter(host_member), channel.id)
        await _wait_for_cog_background(cog, channel.id)

        assert channel.id not in cog.live_matches
        assert len(blu_vc.members) == 0
        assert len(red_vc.members) == 0
        assert len(lobby_vc.members) == 20
        assert cog.history.get_recent_maps(guild.id) == [live_state.session.selected_map]
        assert len(cog.history.get_prev_med_ids(guild.id)) == 2
        # Held Next Queue is now the main open queue with its 2 players preserved
        assert cog.channels[channel.id].session.defer_ready_up is False
        assert len(cog.channels[channel.id].session.players) == 2

        # Verify every single interaction across the entire match was acked cleanly & fast
        for inter in all_interactions:
            assert inter.acked_at is not None, "An interaction was never acknowledged"
            assert inter.ack_latency is not None and inter.ack_latency < 1.0
            assert inter.followup_count == 0
    finally:
        await cog.cog_unload()


# ---------------------------------------------------------------------------
# 3. High-concurrency button-spam storms under simulated HTTP latency
# ---------------------------------------------------------------------------


async def test_concurrent_spam_storms_under_latency_coalesce_and_avoid_webhooks(
    tmp_path: Path,
) -> None:
    """Hammer Join, Ready-Up, Mode Vote, Captain Volunteer, and Map Vote with 18+ concurrent clickers."""
    guild = StrictFakeGuild(with_class_emojis=True, http_latency=0.02)
    channel = guild.add_channel(
        StrictFakeTextChannel(1583861873433120901, "pugbot", guild, http_latency=0.02)
    )
    members = make_prod_like_roster_members(guild, count=20, tadpole_count=2)
    pug_members = members[:18]

    cfg = BotConfig(
        pug_channel_id=channel.id,
        team_size=9,
        mode_vote=True,
        auto_ready_timeout=0,
        class_emoji_mode=True,
        mock_serveme=True,
        live_event_min_players=6,
        history_file=tmp_path / "history.json",
        plans_file=tmp_path / "plans.json",
    )
    cog = PugCog(
        bot=_make_bot_mock(guild),
        config=cfg,
        serveme=ServemeClient(api_key=""),
        rcon=SourceRconClient(),
        history=PugHistoryStore(cfg.history_file),
    )
    cog._refresh_min_interval = 0.08
    cog._map_vote_refresh_interval = 0.10
    cog._presence_min_interval = 0.15

    all_interactions: list[StrictFakeInteraction] = []

    def _inter(member) -> StrictFakeInteraction:
        i = StrictFakeInteraction(member, channel, guild, http_latency=0.005)
        all_interactions.append(i)
        return i

    try:
        await cog.open_new_queue(channel)

        # Storm 1: 18 players x 2 simultaneous Join clicks = 36 clicks
        edits_before = channel.total_edits
        await asyncio.gather(
            *(cog.handle_join(_inter(m), channel.id) for m in pug_members * 2)
        )
        await _wait_for_cog_background(cog, channel.id)
        queue_storm_edits = channel.total_edits - edits_before
        assert cog.live_matches[channel.id].session.phase == PugPhase.READY_UP
        assert queue_storm_edits <= 8

        # Storm 2: 18 players x 4 simultaneous Ready clicks = 72 clicks
        live_state = cog.live_matches[channel.id]
        edits_before = channel.total_edits
        await asyncio.gather(
            *(cog.handle_ready(_inter(m), channel.id) for m in pug_members * 4)
        )
        await _wait_for_cog_background(cog, channel.id)
        ready_storm_edits = channel.total_edits - edits_before
        assert live_state.session.phase == PugPhase.MODE_VOTE
        assert ready_storm_edits <= 8

        # Storm 3: 18 players x 3 simultaneous Mode Vote clicks (alternating) = 54 clicks
        edits_before = channel.total_edits
        mode_tasks = [
            cog.handle_mode_vote(
                _inter(m),
                channel.id,
                PugMode.RESTRICTED if (idx % 3 != 0) else PugMode.UNRESTRICTED,
            )
            for rep in range(3)
            for idx, m in enumerate(pug_members)
        ]
        await asyncio.gather(*mode_tasks)
        await _wait_for_cog_background(cog, channel.id)
        mode_storm_edits = channel.total_edits - edits_before
        assert live_state.session.phase == PugPhase.MAP_VOTE
        assert mode_storm_edits <= 8

        # Storm 4: 54 concurrent map votes -> CAPTAIN_VOLUNTEER
        edits_before = channel.total_edits
        map_tasks = [
            cog.handle_map_vote(
                _inter(m),
                channel.id,
                DEFAULT_MAP_POOL[(idx + rep) % len(DEFAULT_MAP_POOL)],
            )
            for rep in range(3)
            for idx, m in enumerate(pug_members)
        ]
        await asyncio.gather(*map_tasks)
        await _wait_for_cog_background(cog, channel.id)
        map_storm_edits = channel.total_edits - edits_before
        assert live_state.session.phase == PugPhase.CAPTAIN_VOLUNTEER
        assert map_storm_edits <= 8

        # Storm 5: All 18 players mash Captain Volunteer simultaneously
        await asyncio.gather(
            *(cog.handle_captain_volunteer(_inter(m), channel.id) for m in pug_members)
        )
        assert live_state.session.phase == PugPhase.CAPTAIN_CLASS_PICK

        # Storm 6: Both captains mash class picks simultaneously (including duplicate picks)
        blu_cap = guild.get_member(live_state.session.blu.captain_id)
        red_cap = guild.get_member(live_state.session.red.captain_id)
        await asyncio.gather(
            cog.handle_captain_class_pick(_inter(blu_cap), channel.id, TF2Class.SCOUT),
            cog.handle_captain_class_pick(_inter(red_cap), channel.id, TF2Class.PYRO),
            cog.handle_captain_class_pick(_inter(blu_cap), channel.id, TF2Class.SOLDIER),
            cog.handle_captain_class_pick(_inter(red_cap), channel.id, TF2Class.HEAVY),
        )
        assert live_state.session.phase == PugPhase.DRAFT_PLAYER_PICK

        # Fast-forward draft to BOOKING -> LIVE
        while live_state.session.phase in (
            PugPhase.DRAFT_PLAYER_PICK,
            PugPhase.DRAFT_CLASS_PICK,
        ):
            sess = live_state.session
            if sess.can_draft_next_player():
                cap = guild.get_member(sess.active_team.captain_id)
                _, eligible = sess.eligible_draft_players()
                await cog.handle_draft_player(
                    _inter(cap), channel.id, eligible[0].user_id
                )
            elif sess.pending_class_picks:
                tname, puid = next(iter(sess.pending_class_picks.items()))
                picker = guild.get_member(puid)
                team = sess.team_by_name(tname)
                allowed, _ = sess.eligible_classes_for(
                    sess.players[puid], team, is_captain_pick=False
                )
                await cog.handle_draft_class_pick(
                    _inter(picker), channel.id, allowed[0], team_name=tname
                )
        await _wait_for_cog_background(cog, channel.id)
        assert live_state.session.phase in (PugPhase.BOOKING, PugPhase.LIVE)

        # Every single interaction across ~200+ concurrent spam clicks:
        # acknowledged cleanly, zero webhook followups, well under Discord's 3s limit
        for inter in all_interactions:
            assert inter.acked_at is not None
            assert inter.ack_latency is not None and inter.ack_latency < 1.0
            assert inter.followup_count == 0
    finally:
        await cog.cog_unload()


# ---------------------------------------------------------------------------
# 4. Planner RSVP spam burst under strict Discord contracts
# ---------------------------------------------------------------------------


async def test_planner_rsvp_spam_burst_under_strict_discord_contracts(
    tmp_path: Path,
) -> None:
    """25 players simultaneously toggling 5 poll slots under latency stay valid & coalesced."""
    guild = StrictFakeGuild(http_latency=0.015)
    guild.add_role("Pugger")
    ann_channel = guild.add_channel(
        StrictFakeTextChannel(1588026032072556624, "pug-announcements", guild, http_latency=0.015)
    )
    pug_channel = guild.add_channel(
        StrictFakeTextChannel(1583861873433120900, "pugbot", guild, http_latency=0.015)
    )

    host = make_realistic_member(
        210000000000000999, "HostUser", role_names=["Pug Hosts"], guild=guild
    )
    guild.add_member(host)
    voters = [
        make_realistic_member(
            220000000000000000 + i,
            f"LongDisplayNameFrogPlayer_{i:02d}",
            guild=guild,
        )
        for i in range(25)
    ]
    for v in voters:
        guild.add_member(v)

    cfg = BotConfig(
        pug_channel_id=pug_channel.id,
        announcements_channel_id=ann_channel.id,
        team_size=9,
        planner_min_rsvps=15,
        planner_confident_rsvps=18,
        plans_file=tmp_path / "plans.json",
    )
    mgr = PlanManager(_make_bot_mock(guild), cfg, PugPlanStore(cfg.plans_file))
    mgr._refresh_min_interval = 0.08
    mgr._event_sync_debounce = 0.05

    now_utc = datetime.now(timezone.utc)
    base_ts = int((now_utc + timedelta(hours=3)).timestamp())
    slot_timestamps = [base_ts + i * 3600 for i in range(5)]

    draft = PlanDraft.from_config(
        guild_id=guild.id,
        invoked_channel_id=pug_channel.id,
        creator_id=host.id,
        config=cfg,
    )
    # Validate setup preview embed too
    validate_discord_embed(build_plan_setup_embed(draft, guild))

    plan = PugPlan.create(
        guild_id=guild.id,
        channel_id=ann_channel.id,
        creator_id=host.id,
        slot_timestamps=slot_timestamps,
        title=draft.title,
        timezone_name=draft.timezone_name,
        min_rsvps=15,
        confident_rsvps=18,
        max_players=18,
        announce_before_minutes=60,
        reminder_before_minutes=15,
        ping_role_name="Pugger",
    )
    poll_msg = await ann_channel.send(
        content="Select times you're free:",
        embed=build_plan_embed(plan, config=cfg, pug_channel_id=pug_channel.id),
        view=PlanPollView(mgr, plan),
    )
    plan.message_id = poll_msg.id
    mgr._messages[plan.plan_id] = poll_msg
    mgr.store.save_plan(plan)

    interactions: list[StrictFakeInteraction] = []

    def _inter(m) -> StrictFakeInteraction:
        i = StrictFakeInteraction(m, ann_channel, guild, message=poll_msg, http_latency=0.004)
        interactions.append(i)
        return i

    try:
        # 25 players concurrently RSVP to slot 0 + slot 1 (50 simultaneous clicks),
        # crossing the 18-player auto-confirm threshold mid-burst!
        burst_calls = [
            mgr.handle_slot_toggle(_inter(v), plan.plan_id, slot_timestamps[0])
            for v in voters
        ] + [
            mgr.handle_slot_toggle(_inter(v), plan.plan_id, slot_timestamps[1])
            for v in voters
        ]
        await asyncio.gather(*burst_calls)

        # Drain coalesced refresh & debounced event sync
        await asyncio.sleep(0.35)

        assert len(plan.slots[0].rsvp_ids) == 25
        assert len(plan.slots[1].rsvp_ids) == 25
        assert plan.announced_slot_ts in (slot_timestamps[0], slot_timestamps[1])
        # Exactly 1 original poll + 1 confirmation announcement reply (no duplicate announcement storm!)
        assert ann_channel.send_count == 2
        # 50 concurrent clicks coalesced into far fewer poll edits
        assert poll_msg.edit_count <= 8

        # Worst-case planner fuzz: 60 RSVPs across all 5 slots must stay within Discord limits
        for slot in plan.slots:
            for extra in range(60):
                uid = 290000000000000000 + extra
                slot.rsvp_ids.append(uid)
        validate_discord_embed(
            build_plan_embed(plan, config=cfg, pug_channel_id=pug_channel.id)
        )
        validate_discord_view(PlanPollView(mgr, plan), has_embed=True)

        for inter in interactions:
            assert inter.acked_at is not None
            assert inter.ack_latency is not None and inter.ack_latency < 1.0
            assert inter.followup_count == 0
    finally:
        await mgr.close()


# ---------------------------------------------------------------------------
# 5. Worst-case phase & view fuzz test across every PugPhase
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("use_emojis", [False, True])
def test_all_pug_phases_and_views_worst_case_fuzz_respect_discord_contracts(
    use_emojis: bool,
    tmp_path: Path,
) -> None:
    """Stress-test every phase embed & view with worst-case names, roles, emojis, and notes."""
    guild = StrictFakeGuild(with_class_emojis=False)
    if use_emojis:
        guild.emojis = make_class_emoji_mocks(prefix="tf2_very_long_class_emoji_")
    cfg = BotConfig(
        class_emoji_mode=use_emojis,
        class_emoji_names={
            cls.value: f"tf2_very_long_class_emoji_{short}"
            for cls, short in (
                (TF2Class.SCOUT, "scout"),
                (TF2Class.SOLDIER, "soldier"),
                (TF2Class.PYRO, "pyro"),
                (TF2Class.DEMOMAN, "demo"),
                (TF2Class.HEAVY, "heavy"),
                (TF2Class.ENGINEER, "engi"),
                (TF2Class.MEDIC, "medic"),
                (TF2Class.SNIPER, "sniper"),
                (TF2Class.SPY, "spy"),
            )
        },
        history_file=tmp_path / "history.json",
        plans_file=tmp_path / "plans.json",
    )
    class_emojis = resolve_class_emojis(guild, cfg)
    cog = PugCog(
        bot=_make_bot_mock(guild),
        config=cfg,
        serveme=ServemeClient(api_key=""),
        rcon=SourceRconClient(),
        history=PugHistoryStore(cfg.history_file),
    )

    all_classes = frozenset(TF2Class)
    big_map_pool = tuple(f"pl_custom_highlander_map_{i:02d}_rc12" for i in range(12))
    huge_note = "Expired: " + ", ".join(f"VeryLongPlayerNickname_{i:02d}" for i in range(80))
    now_ts = int(datetime.now(timezone.utc).timestamp()) + 120

    def _base_session(phase: PugPhase) -> PugSession:
        sess = PugSession(
            team_size=9,
            mode_vote_enabled=True,
            map_pool=big_map_pool,
            prev_med_ids=frozenset(500000000000000000 + i for i in range(18)),
        )
        sess.phase = phase
        sess.mode = PugMode.RESTRICTED
        for i in range(18):
            uid = 500000000000000000 + i
            sess.players[uid] = Player(
                uid,
                f"MaximumLengthDiscordNickname_{i:02d}",
                is_tadpole=(i == 0),
                is_experienced=(i > 0),
                banned_classes=frozenset() if i == 0 else all_classes,
            )
        sess.ready_ids = set(sess.players.keys())
        sess.captain_volunteers = [500000000000000001, 500000000000000002]
        sess.blu.captain_id = 500000000000000001
        sess.red.captain_id = 500000000000000002
        sess.auto_picked_ids = set(sess.players.keys())
        return sess

    for phase in PugPhase:
        sess = _base_session(phase)
        if phase == PugPhase.CAPTAIN_CLASS_PICK:
            sess.blu.roster[TF2Class.SOLDIER] = sess.players[sess.blu.captain_id]
        elif phase in (PugPhase.DRAFT_PLAYER_PICK, PugPhase.DRAFT_CLASS_PICK):
            sess.blu.roster[TF2Class.SOLDIER] = sess.players[sess.blu.captain_id]
            sess.red.roster[TF2Class.DEMOMAN] = sess.players[sess.red.captain_id]
            # Put Tadpole on Pyro to trigger 🐸 Tadpole Classes field AND ⛔ hints
            sess.red.roster[TF2Class.PYRO] = sess.players[500000000000000000]
            sess.unpicked_ids = [500000000000000000 + i for i in range(3, 18)]
            if phase == PugPhase.DRAFT_CLASS_PICK:
                sess.pending_class_picks = {
                    "BLU": sess.unpicked_ids.pop(0),
                    "RED": sess.unpicked_ids.pop(0),
                }
                sess.pending_pick_indices = {"BLU": 1, "RED": 2}
        elif phase in (PugPhase.MAP_VOTE, PugPhase.BOOKING, PugPhase.LIVE):
            uids = list(sess.players.keys())
            for idx, cls in enumerate(TF2Class):
                sess.blu.roster[cls] = sess.players[uids[idx]]
                sess.red.roster[cls] = sess.players[uids[idx + 9]]
            for idx, uid in enumerate(uids):
                sess.map_votes[uid] = big_map_pool[idx % len(big_map_pool)]
            sess.selected_map = big_map_pool[0]
            entries = tuple(
                MapVoteEntry(m, 1, 1.0, 1.0, 1.0 / len(big_map_pool))
                for m in big_map_pool
            )
            sess.map_vote_result = MapVoteResult(
                winner=big_map_pool[0],
                roll_point=0.1,
                winner_probability=1.0 / len(big_map_pool),
                winner_votes=2,
                winner_multiplier=0.5,
                entries=entries,
            )
            if phase == PugPhase.LIVE:
                sess.server = ServerInfo(
                    reservation_id=42,
                    server_name="ozfortress #01 (Sydney)",
                    ip_and_port="103.1.2.3:27015",
                    password="secret",
                    rcon="rcon",
                    stv_connect="connect 103.1.2.3:27020; password tv",
                    sdr_ip_and_port="162.254.199.22:42808",
                    sdr_stv_connect="connect 162.254.199.22:42809; password tv",
                )

        embeds = build_pug_embeds(
            sess,
            deadline_ts=now_ts,
            total_seconds=120,
            status_note=huge_note,
            class_emojis=class_emojis,
            plan_notice="📅 **Next PUG:** Tonight 8:00 PM AEDT — 18/18 RSVPs",
        )
        for em in embeds:
            validate_discord_embed(em)
        assert sum(len(em) for em in embeds) <= 6000

        view = build_view_for_phase(
            cog, 1234567890, sess, class_emojis=class_emojis
        )
        if view is not None:
            validate_discord_view(view, has_embed=True)

        if phase == PugPhase.MAP_VOTE:
            v2_attachments = ["map_vote_0.png", "map_vote_1.png", "map_vote_2.png"]
            v2_view = MapVoteGridLayoutView(
                cog,
                1234567890,
                sess,
                grid_attachments=v2_attachments,
                deadline_ts=now_ts,
                total_seconds=300,
                status_note=huge_note,
                class_emojis=class_emojis,
            )
            validate_discord_view(
                v2_view,
                has_embed=False,
                attachment_names=set(v2_attachments),
            )

        if phase == PugPhase.LIVE:
            fin_embed = build_finished_embed(
                sess, reason=huge_note, class_emojis=class_emojis
            )
            validate_discord_embed(fin_embed)


async def test_planner_fill_ping_mentions_close_slots_and_deletes_old_messages(
    tmp_path: Path, monkeypatch
) -> None:
    """Planner Ping for Fills mentions slots within 2 votes and deletes prior fill pings (even after restart)."""
    from datetime import date

    from tf2_pug_bot.pug.planner import parse_time_slots, resolve_timezone

    tz = resolve_timezone("Australia/Sydney")
    slots = parse_time_slots("6pm, 7pm, 8pm, 9pm, 10pm", date(2026, 12, 29), tz)
    now = slots[0] - 7200
    monkeypatch.setattr("tf2_pug_bot.bot.planner_manager.time.time", lambda: now)

    guild = StrictFakeGuild()
    guild.add_role("Pugger")
    ann_channel = guild.add_channel(
        StrictFakeTextChannel(1588026032072556624, "pug-announcements", guild)
    )
    host = make_realistic_member(
        210000000000000999, "HostUser", role_names=["Pug Hosts"], guild=guild
    )
    guild.add_member(host)

    cfg = BotConfig(
        announcements_channel_id=ann_channel.id,
        team_size=9,
        planner_min_rsvps=14,
        planner_confident_rsvps=18,
        planner_fill_ping_cooldown_minutes=15,
        plans_file=tmp_path / "plans.json",
    )
    store = PugPlanStore(cfg.plans_file)
    mgr = PlanManager(_make_bot_mock(guild), cfg, store)

    plan = PugPlan.create(
        guild_id=guild.id,
        channel_id=ann_channel.id,
        creator_id=host.id,
        slot_timestamps=slots,
        max_players=18,
        min_rsvps=14,
        confident_rsvps=18,
        ping_role_name="Pugger",
        now=now,
    )
    poll_msg = await ann_channel.send(
        content="Select times you're free:",
        embed=build_plan_embed(plan, config=cfg),
        view=PlanPollView(mgr, plan, now=now),
    )
    plan.message_id = poll_msg.id
    mgr._messages[plan.plan_id] = poll_msg

    # 7pm = 12/14 (best), 8pm = 11/14 (-1), 6pm = 10/14 (-2), 9pm = 9/14 (-3 excluded), 10pm = 0 (excluded)
    for uid in range(1, 13):
        plan.toggle_rsvp(uid, slots[1], now=now)
    for uid in range(1, 12):
        plan.toggle_rsvp(uid, slots[2], now=now)
    for uid in range(1, 11):
        plan.toggle_rsvp(uid, slots[0], now=now)
    for uid in range(1, 10):
        plan.toggle_rsvp(uid, slots[3], now=now)
    store.save_plan(plan)

    def _inter() -> StrictFakeInteraction:
        return StrictFakeInteraction(host, ann_channel, guild, message=poll_msg)

    try:
        # 1st fill ping: mentions 7pm (headline) + 8pm and 6pm (within 2 votes), NOT 9pm or 10pm
        inter1 = _inter()
        await mgr.handle_call_for_fills(inter1, plan.plan_id)
        assert inter1.acked_at is not None
        assert ann_channel.send_count == 2
        msg1 = ann_channel.sent_messages[-1]
        assert msg1.deleted is False
        assert "**2 more** to confirm **7pm AEDT** PUG (12/14)" in msg1.content
        assert "Also close:" in msg1.content
        assert "**8pm AEDT** (11/14, 3 more" in msg1.content
        assert "**6pm AEDT** (10/14, 4 more" in msg1.content
        assert "9pm AEDT" not in msg1.content
        assert "10pm AEDT" not in msg1.content
        assert plan.fill_ping_message_ids == [msg1.id]

        # 2nd fill ping after cooldown: 7pm reaches 15/18 (to fill), 8pm is at 13/14 (1 more to confirm)
        for uid in range(13, 16):
            plan.toggle_rsvp(uid, slots[1], now=now)
        for uid in range(12, 14):
            plan.toggle_rsvp(uid, slots[2], now=now)
        store.save_plan(plan)

        t2 = now + 15 * 60 + 5
        monkeypatch.setattr("tf2_pug_bot.bot.planner_manager.time.time", lambda: t2)
        inter2 = _inter()
        await mgr.handle_call_for_fills(inter2, plan.plan_id)
        assert ann_channel.send_count == 3
        msg2 = ann_channel.sent_messages[-1]
        assert msg1.deleted is True
        assert msg2.deleted is False
        assert "**3 more** to fill **7pm AEDT** PUG (15/18)" in msg2.content
        assert "**8pm AEDT** (13/14, 1 more to confirm" in msg2.content
        assert "6pm AEDT" not in msg2.content
        assert plan.fill_ping_message_ids == [msg2.id]

        # 3rd fill ping after simulated bot restart (fresh PlanManager reloaded from disk):
        # deletes msg2 via persisted fill_ping_message_ids + get_partial_message!
        restarted_mgr = PlanManager(_make_bot_mock(guild), cfg, PugPlanStore(cfg.plans_file))
        t3 = t2 + 15 * 60 + 5
        monkeypatch.setattr("tf2_pug_bot.bot.planner_manager.time.time", lambda: t3)
        inter3 = _inter()
        await restarted_mgr.handle_call_for_fills(inter3, plan.plan_id)
        assert ann_channel.send_count == 4
        msg3 = ann_channel.sent_messages[-1]
        assert msg2.deleted is True
        assert msg3.deleted is False
        reloaded_plan = restarted_mgr.store.get(plan.plan_id)
        assert reloaded_plan is not None
        assert reloaded_plan.fill_ping_message_ids == [msg3.id]
        await restarted_mgr.close()
    finally:
        await mgr.close()


async def test_lobby_vc_queue_reminder_lifecycle_and_filters(
    tmp_path: Path,
) -> None:
    """Lobby VC joins remind unqueued players in #pugbot after delay, skip returns/cooldowns, and auto-delete."""
    from tf2_pug_bot.bot.pug_cog import is_stale_pug_message

    guild = StrictFakeGuild()
    channel = guild.add_channel(
        StrictFakeTextChannel(1583861873433120900, "pugbot", guild)
    )
    lobby_vc = guild.add_channel(
        StrictFakeVoiceChannel(1583861337937940530, "PUG Lobby", guild)
    )
    blu_vc = guild.add_channel(
        StrictFakeVoiceChannel(1583861415221923931, "BLU", guild)
    )
    red_vc = guild.add_channel(
        StrictFakeVoiceChannel(1583861373622820997, "RED", guild)
    )

    alice = guild.add_member(make_realistic_member(310000000000000001, "Alice", guild=guild))
    bob = guild.add_member(make_realistic_member(310000000000000002, "Bob", guild=guild))
    charlie = guild.add_member(make_realistic_member(310000000000000003, "Charlie", guild=guild))
    dave = guild.add_member(make_realistic_member(310000000000000004, "Dave", guild=guild))
    eve = guild.add_member(make_realistic_member(310000000000000005, "Eve", guild=guild))
    bot_user = make_realistic_member(310000000000000006, "MusicBot", guild=guild)
    bot_user.bot = True
    guild.add_member(bot_user)

    cfg = BotConfig(
        pug_channel_id=channel.id,
        lobby_voice_channel_id=lobby_vc.id,
        blu_voice_channel_id=blu_vc.id,
        red_voice_channel_id=red_vc.id,
        team_size=9,
        history_file=tmp_path / "history.json",
        plans_file=tmp_path / "plans.json",
    )
    cog = PugCog(
        bot=_make_bot_mock(guild),
        config=cfg,
        serveme=ServemeClient(api_key=""),
        rcon=SourceRconClient(),
        history=PugHistoryStore(cfg.history_file),
    )
    cog._lobby_reminder_delay = 0.04
    cog._lobby_reminder_cooldown = 3600.0
    cog._refresh_min_interval = 0.01

    def _vs(vc):
        return MagicMock(channel=vc)

    async def _join_vc(member, from_vc, to_vc) -> None:
        await member.move_to(to_vc)
        await cog.on_voice_state_update(member, _vs(from_vc), _vs(to_vc))

    try:
        await cog.open_new_queue(channel)
        assert channel.send_count == 1  # Queue embed

        # 1. Alice joins Lobby VC (not in queue) -> reminded after delay
        await _join_vc(alice, None, lobby_vc)
        assert channel.send_count == 1  # Not sent immediately
        await asyncio.sleep(0.08)
        assert channel.send_count == 2
        rem_msg1 = channel.sent_messages[-1]
        assert rem_msg1.deleted is False
        assert (
            rem_msg1.content
            == f"<@{alice.id}> join the queue above if you want to play!"
        )
        assert rem_msg1.allowed_mentions is not None
        assert [u.id for u in rem_msg1.allowed_mentions.users] == [alice.id]
        # Stale-message detector cleans up leftover lobby reminders on restart
        assert is_stale_pug_message(rem_msg1, channel.bot_user.id) is True

        # 2. Bob joins Lobby VC -> deletes old reminder, posts combined one pinging ONLY Bob
        await _join_vc(bob, None, lobby_vc)
        await asyncio.sleep(0.08)
        assert channel.send_count == 3
        rem_msg2 = channel.sent_messages[-1]
        assert rem_msg1.deleted is True
        assert rem_msg2.deleted is False
        assert f"<@{alice.id}>" in rem_msg2.content
        assert f"<@{bob.id}>" in rem_msg2.content
        assert rem_msg2.allowed_mentions is not None
        assert [u.id for u in rem_msg2.allowed_mentions.users] == [bob.id]

        # 3. Alice clicks Join -> reminder edits in place (no ping) to show only Bob
        inter_join = StrictFakeInteraction(alice, channel, guild)
        await cog.handle_join(inter_join, channel.id)
        assert rem_msg2.deleted is False
        assert f"<@{alice.id}>" not in rem_msg2.content
        assert f"<@{bob.id}>" in rem_msg2.content
        assert rem_msg2.allowed_mentions is not None
        assert rem_msg2.allowed_mentions.users is False

        # 4. Bob leaves Lobby VC -> reminder is deleted cleanly
        await _join_vc(bob, lobby_vc, None)
        assert rem_msg2.deleted is True
        assert channel.id not in cog._lobby_reminder_messages

        # 5. Charlie joins Lobby VC and clicks Join BEFORE delay expires -> no reminder sent
        sends_before = channel.send_count
        await _join_vc(charlie, None, lobby_vc)
        await cog.handle_join(StrictFakeInteraction(charlie, channel, guild), channel.id)
        await asyncio.sleep(0.08)
        assert channel.send_count == sends_before

        # 6. Dave joins Lobby VC and leaves BEFORE delay expires -> no reminder sent
        await _join_vc(dave, None, lobby_vc)
        await _join_vc(dave, lobby_vc, None)
        await asyncio.sleep(0.08)
        assert channel.send_count == sends_before

        # 7. Eve returns from BLU VC to Lobby VC -> skipped (no reminder)
        await eve.move_to(blu_vc)
        await _join_vc(eve, blu_vc, lobby_vc)
        await asyncio.sleep(0.08)
        assert channel.send_count == sends_before

        # 8. Bot user joins Lobby VC -> skipped
        await _join_vc(bot_user, None, lobby_vc)
        await asyncio.sleep(0.08)
        assert channel.send_count == sends_before

        # 9. Bob rejoins Lobby VC within 1-hour cooldown -> skipped
        await _join_vc(bob, None, lobby_vc)
        await asyncio.sleep(0.08)
        assert channel.send_count == sends_before
    finally:
        await cog.cog_unload()


async def test_sim_fill_produces_prod_like_roster_and_exercises_draft_pool_chunking(
    tmp_path: Path,
) -> None:
    """`/pug sim_fill` generates prod-like class bans, Tadpoles, and Captain Banned sims."""
    guild = StrictFakeGuild(with_class_emojis=True)
    channel = guild.add_channel(
        StrictFakeTextChannel(1583861873433120900, "pugbot", guild)
    )
    host = guild.add_member(
        make_realistic_member(
            210000000000000001,
            "HostBill",
            role_names=["Pug Hosts", "Experienced", "⛔scout", "⛔sniper"],
            guild=guild,
        )
    )
    cfg = BotConfig(
        pug_channel_id=channel.id,
        team_size=9,
        dev_mode=True,
        mock_serveme=True,
        class_emoji_mode=True,
        history_file=tmp_path / "history.json",
        plans_file=tmp_path / "plans.json",
    )
    cog = PugCog(
        bot=_make_bot_mock(guild),
        config=cfg,
        serveme=ServemeClient(api_key=""),
        rcon=SourceRconClient(),
        history=PugHistoryStore(cfg.history_file),
    )

    try:
        await cog.open_new_queue(channel)
        await cog.handle_join(StrictFakeInteraction(host, channel, guild), channel.id)

        inter_sim = StrictFakeInteraction(host, channel, guild)
        await cog.cmd_sim_fill.callback(cog, inter_sim)
        assert inter_sim.acked_at is not None

        state = cog.live_matches[channel.id]
        sess = state.session
        assert sess.phase == PugPhase.READY_UP
        assert len(sess.players) == 18

        sims = [p for uid, p in sess.players.items() if uid < 0]
        assert len(sims) == 17
        assert sum(1 for p in sims if p.is_tadpole) == 2
        assert sum(1 for p in sims if p.is_captain_banned) == 1
        assert sum(1 for p in sims if len(p.banned_classes) >= 2) >= 10

        # Advance to DRAFT_PLAYER_PICK and confirm the sim roster genuinely triggers
        # multi-field Pool (16) chunking (>1024 raw chars) while staying Discord-valid.
        for uid in list(sess.players.keys()):
            sess.mark_ready(uid)
        assert sess.phase == PugPhase.MAP_VOTE
        sess.finalize_map_vote()
        assert sess.phase == PugPhase.CAPTAIN_VOLUNTEER
        sess.finalize_captains()
        assert sess.phase == PugPhase.CAPTAIN_CLASS_PICK
        assert sess.blu.captain_id is not None and sess.red.captain_id is not None
        sess.pick_captain_class(sess.blu.captain_id, TF2Class.SOLDIER)
        sess.pick_captain_class(sess.red.captain_id, TF2Class.DEMOMAN)
        assert sess.phase == PugPhase.DRAFT_PLAYER_PICK

        emojis = resolve_class_emojis(guild, cfg)
        draft_embeds = build_pug_embeds(sess, class_emojis=emojis)
        assert len(draft_embeds) == 2
        for em in draft_embeds:
            validate_discord_embed(em)
        assert sum(len(em) for em in draft_embeds) <= 6000
        assert draft_embeds[1].title == "Pool (16)"
        assert 1024 < len(draft_embeds[1].description or "") <= 4096
    finally:
        await cog.cog_unload()
