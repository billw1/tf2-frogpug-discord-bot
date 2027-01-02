"""Integration tests for PlanManager, planner embeds/views, Scheduled Events, and cleanup safety."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import discord

from tf2_pug_bot.bot.planner_manager import PLANNED_EVENT_PREFIX, PlanManager
from tf2_pug_bot.bot.planner_ui import (
    PlanCustomizeModal,
    PlanDraft,
    PlanPollView,
    build_plan_embed,
    build_plan_setup_embed,
)
from tf2_pug_bot.bot.pug_cog import is_stale_pug_message
from tf2_pug_bot.config import BotConfig
from tf2_pug_bot.pug.planner import (
    PugPlan,
    PugPlanStore,
    parse_time_slots,
    resolve_timezone,
)


def _make_role(name: str, role_id: int = 500) -> MagicMock:
    r = MagicMock(spec=discord.Role)
    r.name = name
    r.id = role_id
    r.mention = f"<@&{role_id}>"
    return r


def _make_member(
    uid: int,
    *,
    is_admin: bool = False,
    role_names: list[str] | None = None,
) -> MagicMock:
    m = MagicMock(spec=discord.Member)
    m.id = uid
    m.display_name = f"User{uid}"
    m.mention = f"<@{uid}>"
    m.guild_permissions = MagicMock()
    m.guild_permissions.administrator = is_admin
    m.roles = [_make_role(rn, 600 + i) for i, rn in enumerate(role_names or [])]
    return m


def _make_guild_and_channel(
    guild_id: int = 1,
    channel_id: int = 10,
    pug_channel_id: int = 11,
    *,
    roles: list[MagicMock] | None = None,
    members: dict[int, MagicMock] | None = None,
):
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.name = "pug-planning"
    channel.mention = f"<#{channel_id}>"

    pug_channel = MagicMock(spec=discord.TextChannel)
    pug_channel.id = pug_channel_id
    pug_channel.name = "hl-pug"
    pug_channel.mention = f"<#{pug_channel_id}>"

    poll_msg = MagicMock(spec=discord.Message)
    poll_msg.id = 9001
    poll_msg.jump_url = "https://discord.com/channels/1/10/9001"
    poll_msg.edit = AsyncMock()
    reply_msg = MagicMock(spec=discord.Message)
    reply_msg.id = 9002
    poll_msg.reply = AsyncMock(return_value=reply_msg)

    channel.send = AsyncMock(return_value=poll_msg)
    channel.fetch_message = AsyncMock(return_value=poll_msg)

    created_event = MagicMock(spec=discord.ScheduledEvent)
    created_event.id = 7001
    created_event.status = discord.EventStatus.scheduled
    created_event.edit = AsyncMock()
    created_event.delete = AsyncMock()
    created_event.end = AsyncMock()

    guild = MagicMock(spec=discord.Guild)
    guild.id = guild_id
    guild.name = "FrogPug AU"
    guild.roles = roles if roles is not None else [_make_role("Pugger", 555)]
    member_map = members or {}
    guild.get_member = MagicMock(side_effect=lambda uid: member_map.get(uid))
    ch_map = {channel_id: channel, pug_channel_id: pug_channel}
    guild.get_channel = MagicMock(side_effect=lambda cid: ch_map.get(cid))
    guild.create_scheduled_event = AsyncMock(return_value=created_event)
    guild.fetch_scheduled_event = AsyncMock(return_value=created_event)
    guild.fetch_scheduled_events = AsyncMock(return_value=[])

    bot = MagicMock()
    bot.user = MagicMock()
    bot.user.id = 999
    bot.guilds = [guild]
    bot.get_guild = MagicMock(side_effect=lambda gid: guild if gid == guild_id else None)
    bot.add_view = MagicMock()

    return bot, guild, channel, poll_msg, created_event


async def test_plan_embed_displays_aedt_local_time_and_rsvp_lists() -> None:
    tz = resolve_timezone("Australia/Sydney")
    slots = parse_time_slots("6pm, 7pm, 8pm", date(2026, 12, 29), tz)
    now = slots[0] - 3600  # 5pm AEDT

    cfg = BotConfig(team_size=9, pug_channel_id=11)
    alice = _make_member(101, role_names=["Experienced"])
    bob = _make_member(102, role_names=["Tadpole"])
    charlie = _make_member(103)
    _, guild, _, _, _ = _make_guild_and_channel(
        members={101: alice, 102: bob, 103: charlie}
    )

    plan = PugPlan.create(
        guild_id=1,
        channel_id=10,
        creator_id=99,
        slot_timestamps=slots,
        max_players=18,
        min_rsvps=14,
        confident_rsvps=18,
        now=now,
    )
    plan.toggle_rsvp(101, slots[0], now=now)
    plan.toggle_rsvp(102, slots[0], now=now)
    plan.toggle_rsvp(101, slots[2], now=now)
    plan.set_announced_slot(slots[2], reason="host", now=now)

    embed = build_plan_embed(plan, guild=guild, config=cfg, pug_channel_id=11, now=now)
    # No redundant title or separate top banner — chosen slot is highlighted in place
    assert embed.title is None
    assert embed.description is None

    fields_by_name = {f.name: f.value for f in embed.fields}
    # Target 8pm AEDT slot is highlighted in place with the #pugbot link and natural phrasing
    slot2_name = next(n for n in fields_by_name if "8pm AEDT" in n)
    assert slot2_name.startswith("⚠️ ")
    assert f"PUG <t:{slots[2]}:R> at <t:{slots[2]}:t>" in fields_by_name[slot2_name]
    assert "<#11>" in fields_by_name[slot2_name]
    # 6pm AEDT field lists both Alice and Bob with natural phrasing
    slot0_name = next(n for n in fields_by_name if "6pm AEDT" in n)
    assert f"Starts <t:{slots[0]}:R> at <t:{slots[0]}:t>" in fields_by_name[slot0_name]
    assert "<@101>" in fields_by_name[slot0_name]
    assert "<@102>" in fields_by_name[slot0_name]

    # No Can't Play field
    assert not any("Can't Play" in n for n in fields_by_name)

    # Button labels show AEDT + counts + star, Clear replaces Can't Play
    bot, _, _, _, _ = _make_guild_and_channel()
    manager = PlanManager(bot, cfg, PugPlanStore(Path("unused_nonexistent.json")))
    view = PlanPollView(manager, plan, now=now)
    slot_buttons = [c for c in view.children if getattr(c, "custom_id", "").startswith("pug_plan:slot:")]
    assert slot_buttons[0].label == "6pm AEDT (2)"
    assert slot_buttons[2].label == "8pm AEDT (1) ★"
    assert all(not b.disabled for b in slot_buttons)
    clear_buttons = [c for c in view.children if getattr(c, "custom_id", "").startswith("pug_plan:clear:")]
    assert len(clear_buttons) == 1
    assert clear_buttons[0].label == "Clear"

    # Setup preview embed shows both AEDT and local time (and avoids duplicate thresholds when equal)
    draft = PlanDraft.from_config(
        guild_id=1, invoked_channel_id=10, creator_id=99, config=cfg, now=now
    )
    setup_embed = build_plan_setup_embed(draft, guild, now=now)
    slot_field = setup_embed.fields[0].value
    assert "AEDT" in slot_field
    assert "<t:" in slot_field
    assert "Confirms at 14+ (60m before) or 18 early" in (setup_embed.description or "")

    draft.min_rsvps = 15
    draft.confident_rsvps = 15
    equal_setup_embed = build_plan_setup_embed(draft, guild, now=now)
    assert "Confirms at 15+ players · Reminds" in (equal_setup_embed.description or "")
    assert "early" not in (equal_setup_embed.description or "")

    # Edit modal label swaps dynamically between AEDT (DST) and AEST (standard time)
    summer_modal = PlanCustomizeModal(manager, draft, now=now)
    assert summer_modal.slots_input.label == "Times (AEDT)"
    winter_ts = int(datetime(2026, 7, 15, 17, 0, tzinfo=tz).timestamp())
    winter_modal = PlanCustomizeModal(manager, draft, now=winter_ts)
    assert winter_modal.slots_input.label == "Times (AEST)"


def test_plan_embed_respects_discord_size_limits_at_high_scale() -> None:
    tz = resolve_timezone("Australia/Sydney")
    slots = parse_time_slots(
        "1pm, 2pm, 3pm, 4pm, 5pm, 6pm, 7pm, 8pm, 9pm, 10pm",
        date(2026, 12, 29),
        tz,
    )
    now = slots[0] - 3600
    plan = PugPlan.create(
        guild_id=1, channel_id=10, creator_id=99, slot_timestamps=slots, now=now
    )
    for slot in plan.slots:
        for uid in range(100_000_000_000_000_000, 100_000_000_000_000_030):
            slot.rsvp_ids.append(uid)

    embed = build_plan_embed(plan, now=now)
    total_chars = len(embed.title or "") + len(embed.description or "") + len(embed.footer.text or "")
    for field in embed.fields:
        assert len(field.name) <= 256
        assert len(field.value) <= 1024
        total_chars += len(field.name) + len(field.value)
    assert total_chars < 6000


async def test_manager_tick_announce_reminder_live_handoff_and_close(
    tmp_path: Path,
) -> None:
    tz = resolve_timezone("Australia/Sydney")
    slots = parse_time_slots("7pm, 8pm", date(2026, 12, 29), tz)
    t_early = slots[0] - 7200  # 5pm AEDT

    bot, guild, channel, poll_msg, created_event = _make_guild_and_channel()
    cfg = BotConfig(
        team_size=2,
        pug_channel_id=11,
        plans_file=tmp_path / "plans.json",
        planner_announce_before_minutes=60,
        planner_reminder_before_minutes=15,
    )
    store = PugPlanStore(cfg.plans_file)
    manager = PlanManager(bot, cfg, store)

    plan = PugPlan.create(
        guild_id=1,
        channel_id=10,
        creator_id=99,
        slot_timestamps=slots,
        max_players=4,
        min_rsvps=3,
        confident_rsvps=4,
        announce_before_minutes=60,
        reminder_before_minutes=15,
        now=t_early,
    )
    plan.message_id = poll_msg.id
    for uid in (101, 102, 103, 104):
        plan.toggle_rsvp(uid, slots[0], now=t_early)
    store.save_plan(plan)

    # 1) Tick triggers high-confidence early announcement + Scheduled Event creation
    await manager.run_tick(now=t_early)
    assert plan.announced_slot_ts == slots[0]
    assert plan.announced_reason == "confident"
    assert plan.scheduled_event_id == created_event.id
    assert poll_msg.reply.await_count == 1
    ann_text = poll_msg.reply.call_args.args[0]
    assert "**7pm AEDT PUG confirmed**" in ann_text
    assert f"starts <t:{slots[0]}:R> at <t:{slots[0]}:t>" in ann_text
    assert "<@101>" in ann_text
    guild.create_scheduled_event.assert_awaited_once()
    assert guild.create_scheduled_event.call_args.kwargs["name"].startswith(
        PLANNED_EVENT_PREFIX
    )

    # Latecomer RSVPs AFTER announcement -> included in the T-15m reminder!
    plan.toggle_rsvp(105, slots[0], now=slots[0] - 3600)
    store.save_plan(plan)

    # 2) Tick at T-15m sends pre-start reminder to ALL current RSVPs including 105
    await manager.run_tick(now=slots[0] - 900)
    assert poll_msg.reply.await_count == 2
    rem_text = poll_msg.reply.call_args.args[0]
    assert "**7pm AEDT PUG in 15m**" in rem_text
    assert f"<t:{slots[0]}:t>" in rem_text
    assert "<#11>" in rem_text
    assert "<@105>" in rem_text

    # Re-ticking at T-10m does NOT send a duplicate reminder
    await manager.run_tick(now=slots[0] - 600)
    assert poll_msg.reply.await_count == 2

    # 3) Live queue reaches live_event_min_players -> deletes overlapping planned Scheduled Event
    await manager.on_live_event_started(guild, now=slots[0] - 300)
    created_event.delete.assert_awaited_once()
    assert plan.scheduled_event_id is None

    # 4) Once all slots pass, poll auto-closes and is removed from active store
    await manager.run_tick(now=slots[1] + 60)
    assert plan.closed is True
    assert store.active_plans() == []


async def test_call_for_fills_permissions_and_cooldown(
    tmp_path: Path, monkeypatch
) -> None:
    tz = resolve_timezone("Australia/Sydney")
    slots = parse_time_slots("8pm", date(2026, 12, 29), tz)
    now = slots[0] - 3600
    monkeypatch.setattr("tf2_pug_bot.bot.planner_manager.time.time", lambda: now)

    bot, guild, channel, poll_msg, _ = _make_guild_and_channel()
    cfg = BotConfig(
        team_size=9,
        plans_file=tmp_path / "plans.json",
        planner_ping_role="Pugger",
        planner_fill_ping_cooldown_minutes=15,
    )
    store = PugPlanStore(cfg.plans_file)
    manager = PlanManager(bot, cfg, store)

    plan = PugPlan.create(
        guild_id=1,
        channel_id=10,
        creator_id=99,
        slot_timestamps=slots,
        max_players=18,
        min_rsvps=14,
        confident_rsvps=18,
        ping_role_name="Pugger",
        now=now,
    )
    plan.message_id = poll_msg.id
    store.save_plan(plan)

    def _interaction(member: MagicMock) -> MagicMock:
        inter = MagicMock(spec=discord.Interaction)
        inter.user = member
        inter.guild = guild
        inter.channel = channel
        inter.response = MagicMock()
        inter.response.send_message = AsyncMock()
        inter.response.defer = AsyncMock()
        inter.edit_original_response = AsyncMock()
        return inter

    # 0 RSVPs -> Call for Fills button is disabled and handler sends ephemeral notice without pinging
    view_empty = PlanPollView(manager, plan, now=now)
    fills_btn_empty = next(
        c for c in view_empty.children if getattr(c, "custom_id", "").startswith("pug_plan:fills:")
    )
    assert fills_btn_empty.disabled is True

    host = _make_member(201, role_names=["Pug Hosts"])
    inter_empty = _interaction(host)
    await manager.handle_call_for_fills(inter_empty, plan.plan_id)
    assert "No players" in inter_empty.response.send_message.call_args.args[0]
    assert poll_msg.reply.await_count == 0

    # Start below min_rsvps (11/14) -> button enabled, asks for 3 more to confirm
    for uid in range(1, 12):
        plan.toggle_rsvp(uid, slots[0], now=now)
    store.save_plan(plan)

    view_partial = PlanPollView(manager, plan, now=now)
    fills_btn_partial = next(
        c for c in view_partial.children if getattr(c, "custom_id", "").startswith("pug_plan:fills:")
    )
    assert fills_btn_partial.disabled is False

    # Non-host is rejected
    regular = _make_member(200, role_names=["Pugger"])
    inter_non_host = _interaction(regular)
    await manager.handle_call_for_fills(inter_non_host, plan.plan_id)
    assert "Only **Pug Hosts**" in inter_non_host.response.send_message.call_args.args[0]
    assert poll_msg.reply.await_count == 0

    # Pug Host succeeds below min_rsvps -> asks for 3 more to confirm (11/14), silent ack (no ephemeral spam)
    inter_host = _interaction(host)
    await manager.handle_call_for_fills(inter_host, plan.plan_id)
    assert poll_msg.reply.await_count == 1
    inter_host.response.defer.assert_awaited_once()
    inter_host.response.send_message.assert_not_awaited()
    fill_text = poll_msg.reply.call_args.args[0]
    assert "<@&555>" in fill_text
    assert "**3 more** to confirm **8pm AEDT** PUG (11/14)" in fill_text
    assert f"starts <t:{slots[0]}:R> at <t:{slots[0]}:t>" in fill_text

    # Immediate second click hits cooldown
    inter_host_2 = _interaction(host)
    await manager.handle_call_for_fills(inter_host_2, plan.plan_id)
    assert "cooldown" in inter_host_2.response.send_message.call_args.args[0].lower()
    assert poll_msg.reply.await_count == 1

    # Once >= min_rsvps (15/18) and cooldown expires -> asks for 3 more to fill (15/18)
    for uid in range(12, 16):
        plan.toggle_rsvp(uid, slots[0], now=now)
    store.save_plan(plan)
    later = now + 15 * 60 + 1
    monkeypatch.setattr("tf2_pug_bot.bot.planner_manager.time.time", lambda: later)
    inter_host_3 = _interaction(host)
    await manager.handle_call_for_fills(inter_host_3, plan.plan_id)
    assert poll_msg.reply.await_count == 2
    fill_text_2 = poll_msg.reply.call_args.args[0]
    assert "**3 more** to fill **8pm AEDT** PUG (15/18)" in fill_text_2

    # At 18/18 -> button disabled and handler blocks pinging without sending a message
    for uid in range(16, 19):
        plan.toggle_rsvp(uid, slots[0], now=later)
    store.save_plan(plan)
    view_full = PlanPollView(manager, plan, now=later)
    fills_btn_full = next(
        c for c in view_full.children if getattr(c, "custom_id", "").startswith("pug_plan:fills:")
    )
    assert fills_btn_full.disabled is True

    even_later = later + 15 * 60 + 1
    monkeypatch.setattr("tf2_pug_bot.bot.planner_manager.time.time", lambda: even_later)
    inter_host_full = _interaction(host)
    await manager.handle_call_for_fills(inter_host_full, plan.plan_id)
    assert "no fills needed" in inter_host_full.response.send_message.call_args.args[0].lower()
    assert poll_msg.reply.await_count == 2


async def test_cleanup_orphaned_events_and_stale_message_protection(
    tmp_path: Path,
) -> None:
    bot, guild, _, _, _ = _make_guild_and_channel()
    cfg = BotConfig(plans_file=tmp_path / "plans.json")
    store = PugPlanStore(cfg.plans_file)

    tracked_plan = PugPlan.create(
        guild_id=1,
        channel_id=10,
        creator_id=99,
        slot_timestamps=[int(datetime(2026, 12, 29, 20, 0).timestamp())],
    )
    tracked_plan.scheduled_event_id = 8001
    store.save_plan(tracked_plan)

    def _ev(eid: int, name: str, creator_id: int = 999) -> MagicMock:
        e = MagicMock(spec=discord.ScheduledEvent)
        e.id = eid
        e.name = name
        e.creator_id = creator_id
        e.status = discord.EventStatus.scheduled
        e.delete = AsyncMock()
        e.end = AsyncMock()
        return e

    ev_tracked = _ev(8001, "Planned Highlander PUG (15/18)")
    ev_orphan = _ev(8002, "Planned Highlander PUG (14/18)")
    ev_live = _ev(8003, "Highlander PUG (8/18)")
    ev_other_user = _ev(8004, "Planned Highlander PUG (5/18)", creator_id=123)
    guild.fetch_scheduled_events = AsyncMock(
        return_value=[ev_tracked, ev_orphan, ev_live, ev_other_user]
    )

    manager = PlanManager(bot, cfg, store)
    cleaned = await manager.cleanup_orphaned_events(guild)
    assert cleaned == 1
    ev_orphan.delete.assert_awaited_once()
    ev_tracked.delete.assert_not_awaited()
    ev_live.delete.assert_not_awaited()
    ev_other_user.delete.assert_not_awaited()

    # Stale queue message cleanup must NEVER delete planner poll embeds (even titleless with buttons)
    planner_msg = MagicMock()
    planner_msg.author.id = 999
    planner_msg.content = "<@&555> Highlander PUG tonight? Select times you're free"
    planner_msg.components = [MagicMock()]
    planner_embed = MagicMock()
    planner_embed.title = None
    planner_msg.embeds = [planner_embed]
    assert is_stale_pug_message(planner_msg, 999) is False


async def test_post_from_draft_interactive_rsvps_and_persistent_views(
    tmp_path: Path, monkeypatch
) -> None:
    tz = resolve_timezone("Australia/Sydney")
    slots = parse_time_slots("7pm, 8pm", date(2026, 12, 29), tz)
    now = slots[0] - 7200  # 5pm AEDT
    monkeypatch.setattr("tf2_pug_bot.bot.planner_manager.time.time", lambda: now)

    bot, guild, channel, poll_msg, _ = _make_guild_and_channel()
    cfg = BotConfig(
        team_size=2,
        pug_channel_id=11,
        plan_channel_id=10,
        plans_file=tmp_path / "plans.json",
        dev_mode=True,
    )
    store = PugPlanStore(cfg.plans_file)
    manager = PlanManager(bot, cfg, store)

    draft = PlanDraft.from_config(
        guild_id=1, invoked_channel_id=11, creator_id=201, config=cfg, now=now
    )
    draft.time_tokens = ["7pm", "8pm"]

    host = _make_member(201, role_names=["Pug Hosts"])
    inter_post = MagicMock(spec=discord.Interaction)
    inter_post.user = host
    inter_post.guild = guild
    inter_post.channel = channel
    inter_post.response = MagicMock()
    inter_post.response.edit_message = AsyncMock()
    inter_post.response.send_message = AsyncMock()

    await manager.post_plan_from_draft(inter_post, draft)
    channel.send.assert_awaited_once()
    assert "<@&555>" in channel.send.call_args.kwargs["content"]
    active = store.active_plans()
    assert len(active) == 1
    plan = active[0]
    assert plan.message_id == poll_msg.id
    bot.add_view.assert_called_once()

    # Player clicks a slot button -> toggles RSVP & refreshes poll
    player = _make_member(301)
    inter_click = MagicMock(spec=discord.Interaction)
    inter_click.user = player
    inter_click.guild = guild
    inter_click.channel = channel
    inter_click.response = MagicMock()
    inter_click.response.defer = AsyncMock()
    inter_click.followup = MagicMock()
    inter_click.followup.send = AsyncMock()

    await manager.handle_slot_toggle(inter_click, plan.plan_id, slots[1])
    assert 301 in plan.get_slot(slots[1]).rsvp_ids
    poll_msg.edit.assert_awaited()

    # Host uses dev_mode Sim Fill to Confident -> immediately triggers confident auto-announce!
    inter_sim = MagicMock(spec=discord.Interaction)
    inter_sim.user = host
    inter_sim.guild = guild
    inter_sim.channel = channel
    inter_sim.response = MagicMock()
    inter_sim.response.defer = AsyncMock()
    inter_sim.edit_original_response = AsyncMock()
    inter_sim.followup = MagicMock()
    inter_sim.followup.send = AsyncMock()

    await manager.handle_host_sim_fill(inter_sim, plan.plan_id, mode="confident")
    assert plan.announced_slot_ts == slots[1]
    assert plan.announced_reason == "confident"
    assert len(plan.get_slot(slots[1]).rsvp_ids) == 4
    assert poll_msg.reply.await_count == 1
    inter_sim.edit_original_response.assert_awaited_once()
    inter_sim.followup.send.assert_not_awaited()

    # Simulated bot restart reloads from disk and re-registers persistent views
    bot2 = MagicMock()
    bot2.add_view = MagicMock()
    reloaded_manager = PlanManager(bot2, cfg, PugPlanStore(cfg.plans_file))
    assert reloaded_manager.register_persistent_views() == 1
    bot2.add_view.assert_called_once()


async def test_planner_rsvp_burst_coalesces_message_edits_and_throttles_errors(
    tmp_path: Path, monkeypatch
) -> None:
    import asyncio

    tz = resolve_timezone("Australia/Sydney")
    slots = parse_time_slots("8pm", date(2026, 12, 29), tz)
    now = slots[0] - 7200
    monkeypatch.setattr("tf2_pug_bot.bot.planner_manager.time.time", lambda: now)

    bot, guild, channel, poll_msg, _ = _make_guild_and_channel()

    async def _slow_edit(*args, **kwargs):
        await asyncio.sleep(0.03)

    poll_msg.edit = AsyncMock(side_effect=_slow_edit)

    cfg = BotConfig(team_size=9, plans_file=tmp_path / "plans.json")
    store = PugPlanStore(cfg.plans_file)
    manager = PlanManager(bot, cfg, store)
    manager._refresh_min_interval = 0.08

    plan = PugPlan.create(
        guild_id=1,
        channel_id=10,
        creator_id=99,
        slot_timestamps=slots,
        max_players=18,
        min_rsvps=14,
        confident_rsvps=18,
        now=now,
    )
    plan.message_id = poll_msg.id
    store.save_plan(plan)

    def _make_inter(uid: int) -> MagicMock:
        inter = MagicMock(spec=discord.Interaction)
        inter.user = _make_member(uid)
        inter.guild = guild
        inter.channel = channel
        inter.response = MagicMock()
        inter.response.defer = AsyncMock()
        inter.response.send_message = AsyncMock()
        inter.followup = MagicMock()
        inter.followup.send = AsyncMock()
        return inter

    # 17 players click the 8pm RSVP button simultaneously
    inters = [_make_inter(uid) for uid in range(1, 18)]
    await asyncio.gather(
        *(manager.handle_slot_toggle(inter, plan.plan_id, slots[0]) for inter in inters)
    )
    task = manager._refresh_tasks.get(plan.plan_id)
    if task is not None:
        await task

    assert len(plan.get_slot(slots[0]).rsvp_ids) == 17
    assert 1 <= poll_msg.edit.await_count <= 2
    assert all(i.followup.send.await_count == 0 for i in inters)
    await manager.close()


async def test_confirmed_slot_toggle_updates_poll_without_waiting_on_scheduled_event(
    tmp_path: Path, monkeypatch
) -> None:
    import asyncio

    tz = resolve_timezone("Australia/Sydney")
    slots = parse_time_slots("8pm", date(2026, 12, 29), tz)
    now = slots[0] - 7200
    monkeypatch.setattr("tf2_pug_bot.bot.planner_manager.time.time", lambda: now)

    bot, guild, channel, poll_msg, created_event = _make_guild_and_channel()
    # Simulate a heavily rate-limited Discord Scheduled Event edit (e.g. 2 seconds)
    event_edit_started = asyncio.Event()
    release_event_edit = asyncio.Event()

    async def _slow_event_edit(*args, **kwargs):
        event_edit_started.set()
        await release_event_edit.wait()
        return created_event

    created_event.edit = AsyncMock(side_effect=_slow_event_edit)

    cfg = BotConfig(team_size=9, plans_file=tmp_path / "plans.json")
    store = PugPlanStore(cfg.plans_file)
    manager = PlanManager(bot, cfg, store)
    manager._event_sync_debounce = 0.01

    plan = PugPlan.create(
        guild_id=1,
        channel_id=10,
        creator_id=99,
        slot_timestamps=slots,
        max_players=18,
        min_rsvps=14,
        confident_rsvps=18,
        now=now,
    )
    plan.message_id = poll_msg.id
    plan.set_announced_slot(slots[0], reason="host", now=now)
    plan.scheduled_event_id = created_event.id
    manager._event_objects[plan.plan_id] = created_event
    store.save_plan(plan)

    inter = MagicMock(spec=discord.Interaction)
    inter.user = _make_member(101)
    inter.guild = guild
    inter.channel = channel
    inter.response = MagicMock()
    inter.response.defer = AsyncMock()

    # Clicking the confirmed slot must complete the poll edit immediately without waiting on event.edit
    await asyncio.wait_for(
        manager.handle_slot_toggle(inter, plan.plan_id, slots[0]),
        timeout=0.5,
    )
    assert poll_msg.edit.await_count == 1
    assert 101 in plan.get_slot(slots[0]).rsvp_ids

    # Background debounced event sync still fires and reuses cached ScheduledEvent (no extra fetch!)
    await asyncio.wait_for(event_edit_started.wait(), timeout=0.5)
    guild.fetch_scheduled_event.assert_not_awaited()
    release_event_edit.set()
    await manager.close()


async def test_live_event_adopts_planned_event_without_creating_duplicate(
    tmp_path: Path,
) -> None:
    from datetime import timezone
    from tf2_pug_bot.bot.events import LiveEventManager
    from tf2_pug_bot.pug.engine import PugSession
    from tf2_pug_bot.pug.models import Player

    tz = resolve_timezone("Australia/Sydney")
    slots = parse_time_slots("8pm", date(2026, 12, 29), tz)
    now = slots[0] - 600  # 10m before planned slot

    bot, guild, channel, poll_msg, planned_event = _make_guild_and_channel()
    planned_event.start_time = datetime.fromtimestamp(slots[0], tz=timezone.utc)
    planned_event.edit = AsyncMock(return_value=planned_event)
    planned_event.start = AsyncMock(return_value=planned_event)

    cfg = BotConfig(
        team_size=2,
        pug_channel_id=11,
        live_event_min_players=2,
        plans_file=tmp_path / "plans.json",
    )
    store = PugPlanStore(cfg.plans_file)
    planner = PlanManager(bot, cfg, store)

    plan = PugPlan.create(
        guild_id=1,
        channel_id=10,
        creator_id=99,
        slot_timestamps=slots,
        max_players=4,
        min_rsvps=3,
        confident_rsvps=4,
        now=now - 3600,
    )
    plan.message_id = poll_msg.id
    plan.set_announced_slot(slots[0], reason="confident", now=now - 3600)
    plan.scheduled_event_id = planned_event.id
    planner._event_objects[plan.plan_id] = planned_event
    store.save_plan(plan)

    live_events = LiveEventManager(cfg)
    session = PugSession(team_size=2)
    session.add_player(Player(1, "A"))
    session.add_player(Player(2, "B"))

    started = await live_events.sync(
        guild,
        "hl-pug",
        session,
        adopt_event=lambda: planner.claim_planned_event_for_live(guild, now=now),
    )
    assert started is True
    # Adopted & started the exact same planned event instead of creating a second one!
    guild.create_scheduled_event.assert_not_awaited()
    planned_event.delete.assert_not_awaited()
    planned_event.edit.assert_awaited_once()
    assert planned_event.edit.call_args.kwargs["name"] == "Highlander PUG (2/4)"
    planned_event.start.assert_awaited_once()
    assert plan.scheduled_event_id is None


async def test_queue_plan_notice_early_start_and_shared_ping_for_fills(
    tmp_path: Path, monkeypatch
) -> None:
    from tf2_pug_bot.bot.embeds import build_pug_embed
    from tf2_pug_bot.bot.pug_cog import ChannelPugState, PugCog
    from tf2_pug_bot.pug.engine import PugSession
    from tf2_pug_bot.pug.history import PugHistoryStore
    from tf2_pug_bot.pug.models import Player
    from tf2_pug_bot.serveme.client import ServemeClient
    from tf2_pug_bot.serveme.rcon import SourceRconClient

    tz = resolve_timezone("Australia/Sydney")
    slots = parse_time_slots("8pm, 9pm", date(2026, 12, 29), tz)
    now = slots[0] - 900  # 15m before 8pm
    monkeypatch.setattr("tf2_pug_bot.bot.planner_manager.time.time", lambda: now)
    monkeypatch.setattr("tf2_pug_bot.bot.pug_cog.time.time", lambda: now)

    bot, guild, ann_channel, poll_msg, _ = _make_guild_and_channel(
        channel_id=10, pug_channel_id=11
    )
    pug_channel = guild.get_channel(11)

    cfg = BotConfig(
        team_size=2,
        pug_channel_id=11,
        announcements_channel_id=10,
        plans_file=tmp_path / "plans.json",
        planner_ping_role="Pugger",
        planner_fill_ping_cooldown_minutes=15,
    )
    store = PugPlanStore(cfg.plans_file)
    planner = PlanManager(bot, cfg, store)
    cog = PugCog(
        bot=bot,
        config=cfg,
        serveme=ServemeClient(api_key=""),
        rcon=SourceRconClient(),
        history=PugHistoryStore(tmp_path / "history.json"),
        planner=planner,
    )

    plan = PugPlan.create(
        guild_id=1,
        channel_id=10,
        creator_id=99,
        slot_timestamps=slots,
        max_players=4,
        min_rsvps=3,
        confident_rsvps=4,
        now=now - 3600,
    )
    plan.message_id = poll_msg.id
    store.save_plan(plan)

    # 1) Open poll notice renders in #pugbot queue embed
    open_notice = planner.get_queue_plan_notice(guild.id, now=now)
    assert open_notice is not None and "PUG time poll open" in open_notice
    session = PugSession(team_size=2)
    session.add_player(Player(1, "Alice"))
    session.add_player(Player(2, "Bob"))
    q_embed = build_pug_embed(session, plan_notice=open_notice)
    assert open_notice in (q_embed.description or "")

    # 2) Confirmed time updates the queue notice
    plan.toggle_rsvp(1, slots[0], now=now - 100)
    plan.toggle_rsvp(2, slots[0], now=now - 100)
    plan.toggle_rsvp(3, slots[0], now=now - 100)
    plan.set_announced_slot(slots[0], reason="deadline", now=now - 1000)
    store.save_plan(plan)
    conf_notice = planner.get_queue_plan_notice(guild.id, now=now)
    assert conf_notice is not None and "8pm AEDT PUG confirmed" in conf_notice

    # 3) Standalone queue Ping for Fills posts to #pug-announcements and shares cooldown with poll!
    cog.channels[11] = ChannelPugState(session=session)
    host = _make_member(201, role_names=["Pug Hosts"])

    def _inter(ch, itype=discord.InteractionType.component) -> MagicMock:
        inter = MagicMock(spec=discord.Interaction)
        inter.user = host
        inter.guild = guild
        inter.channel = ch
        inter.channel_id = ch.id
        inter.type = itype
        inter.response = MagicMock()
        inter.response.send_message = AsyncMock()
        inter.response.defer = AsyncMock()
        return inter

    inter_q = _inter(pug_channel)
    await cog.handle_queue_ping_for_fills(inter_q, 11)
    ann_channel.send.assert_awaited_once()
    q_fill_msg = ann_channel.send.call_args.args[0]
    assert "<@&555>" in q_fill_msg
    assert "**2 more** needed in <#11> (2/4)" in q_fill_msg
    # Players 1 & 2 are already in the queue (excluded); player 3 selected 8pm (within ±45m) -> pinged!
    assert q_fill_msg.endswith("\n<@3>")
    assert "<@1>" not in q_fill_msg and "<@2>" not in q_fill_msg
    am = ann_channel.send.call_args.kwargs["allowed_mentions"]
    assert [u.id for u in am.users] == [3]
    assert "Posted in <#10> (pinged 1 from poll)" in inter_q.response.send_message.call_args.args[0]

    # Clicking Ping for Fills on the poll immediately hits the SHARED cooldown!
    inter_poll = _inter(ann_channel)
    await planner.handle_call_for_fills(inter_poll, plan.plan_id)
    assert "cooldown" in inter_poll.response.send_message.call_args.args[0].lower()
    assert poll_msg.reply.await_count == 0

    # 4) Early start marks 8pm started, suppresses reminder, keeps 9pm open
    planner.suppress_imminent_reminders(guild.id, now=now)
    assert plan.should_send_reminder(now=now) is False
    await planner.on_pug_started(guild, now=now)
    assert slots[0] in plan.started_slot_ts
    assert plan.closed is False  # 9pm still open!
    assert plan.announced_slot_ts is None
    # Embed marks 8pm as started in #pugbot
    started_embed = build_plan_embed(plan, guild=guild, config=cfg, pug_channel_id=11, now=now)
    passed_field = next(f.value for f in started_embed.fields if f.name == "Passed")
    assert "🎮 8pm AEDT — started in <#11>" in passed_field

    # 5) Attempting /pug plan while a poll still has open slots is blocked (does not overwrite)
    inter_dup = _inter(ann_channel, discord.InteractionType.application_command)
    await planner.open_setup_wizard(inter_dup)
    assert "already active" in inter_dup.response.send_message.call_args.args[0]
    assert len(store.active_plans()) == 1

    # 6) Manually deleting the poll message closes it and clears the queue notice
    await planner.on_message_deleted(guild.id, poll_msg.id)
    assert store.active_plans() == []
    assert planner.get_queue_plan_notice(guild.id, now=now) is None


async def test_queue_ping_for_fills_excludes_live_players_and_matches_auto_closed_poll(
    tmp_path: Path, monkeypatch
) -> None:
    from tf2_pug_bot.bot.pug_cog import ChannelPugState, PugCog
    from tf2_pug_bot.pug.engine import PugSession
    from tf2_pug_bot.pug.history import PugHistoryStore
    from tf2_pug_bot.pug.models import Player, PugPhase
    from tf2_pug_bot.serveme.client import ServemeClient
    from tf2_pug_bot.serveme.rcon import SourceRconClient

    tz = resolve_timezone("Australia/Sydney")
    slots = parse_time_slots("8pm", date(2026, 12, 29), tz)
    now = slots[0] + 600  # 8:10pm (poll has auto-closed because 8pm passed, still within ±45m!)
    monkeypatch.setattr("tf2_pug_bot.bot.planner_manager.time.time", lambda: now)
    monkeypatch.setattr("tf2_pug_bot.bot.pug_cog.time.time", lambda: now)

    bot, guild, ann_channel, poll_msg, _ = _make_guild_and_channel(
        channel_id=10, pug_channel_id=11
    )
    pug_channel = guild.get_channel(11)
    cfg = BotConfig(
        team_size=2,
        pug_channel_id=11,
        announcements_channel_id=10,
        plans_file=tmp_path / "plans.json",
        planner_ping_role="Pugger",
        planner_fill_match_window_minutes=45,
    )
    store = PugPlanStore(cfg.plans_file)
    planner = PlanManager(bot, cfg, store)
    cog = PugCog(
        bot=bot,
        config=cfg,
        serveme=ServemeClient(api_key=""),
        rcon=SourceRconClient(),
        history=PugHistoryStore(tmp_path / "history.json"),
        planner=planner,
    )

    plan = PugPlan.create(
        guild_id=1,
        channel_id=10,
        creator_id=99,
        slot_timestamps=slots,
        max_players=4,
        min_rsvps=3,
        confident_rsvps=4,
        now=slots[0] - 3600,
    )
    plan.message_id = poll_msg.id
    for uid in (10, 11, 12, 13):
        plan.toggle_rsvp(uid, slots[0], now=slots[0] - 3600)
    plan.add_sim_rsvps(slots[0], 1, now=slots[0] - 3600)  # -1001 Sim_1
    store.save_plan(plan)

    # Tick auto-closes poll (8pm passed) but retains it in memory for ±45m
    await planner.run_tick(now=now)
    assert plan.closed is True
    assert store.active_plans() == []

    # Live match has player 10; Next Queue has player 11 -> only 12, 13, and Sim_1 should be mentioned
    live_session = PugSession(team_size=2)
    live_session.add_player(Player(10, "InLive"))
    live_session.phase = PugPhase.LIVE
    cog.live_matches[11] = ChannelPugState(session=live_session)

    next_session = PugSession(team_size=2, defer_ready_up=True)
    next_session.add_player(Player(11, "InQueue"))
    cog.channels[11] = ChannelPugState(session=next_session)

    host = _make_member(201, role_names=["Pug Hosts"])
    inter = MagicMock(spec=discord.Interaction)
    inter.user = host
    inter.guild = guild
    inter.channel = pug_channel
    inter.channel_id = 11
    inter.type = discord.InteractionType.component
    inter.response = MagicMock()
    inter.response.send_message = AsyncMock()
    inter.response.defer = AsyncMock()

    await cog.handle_queue_ping_for_fills(inter, 11)
    msg = ann_channel.send.call_args.args[0]
    assert "**3 more** needed for next PUG in <#11> (1/4)" in msg
    assert msg.endswith("\n<@12> <@13> **Sim_1**")
    assert "<@10>" not in msg and "<@11>" not in msg
    am = ann_channel.send.call_args.kwargs["allowed_mentions"]
    assert [u.id for u in am.users] == [12, 13]

    # Clicking Ping for Fills again after cooldown does NOT re-ping 12, 13, or Sim_1
    later = now + 15 * 60 + 1
    monkeypatch.setattr("tf2_pug_bot.bot.planner_manager.time.time", lambda: later)
    monkeypatch.setattr("tf2_pug_bot.bot.pug_cog.time.time", lambda: later)
    inter2 = MagicMock(spec=discord.Interaction)
    inter2.user = host
    inter2.guild = guild
    inter2.channel = pug_channel
    inter2.channel_id = 11
    inter2.type = discord.InteractionType.component
    inter2.response = MagicMock()
    inter2.response.send_message = AsyncMock()
    inter2.response.defer = AsyncMock()
    await cog.handle_queue_ping_for_fills(inter2, 11)
    msg2 = ann_channel.send.call_args.args[0]
    assert msg2 == "<@&555> **3 more** needed for next PUG in <#11> (1/4)"
    assert ann_channel.send.call_args.kwargs["allowed_mentions"].users is False

    # After the ±45m window expires, auto-closed poll is pruned and no longer pings anyone
    assert planner.get_nearby_available_players(guild.id, now=slots[0] + 46 * 60) is None
    assert guild.id not in planner._recently_expired_plans

    # Manually closed polls are NEVER retained for direct fill pings
    plan2 = PugPlan.create(
        guild_id=1,
        channel_id=10,
        creator_id=99,
        slot_timestamps=[slots[0] + 3600],
        now=now,
    )
    plan2.message_id = poll_msg.id
    plan2.toggle_rsvp(20, slots[0] + 3600, now=now)
    store.save_plan(plan2)
    inter_close = MagicMock(spec=discord.Interaction)
    inter_close.user = host
    inter_close.guild = guild
    inter_close.channel = ann_channel
    inter_close.response = MagicMock()
    inter_close.response.is_done = MagicMock(return_value=False)
    inter_close.response.defer = AsyncMock()
    inter_close.edit_original_response = AsyncMock()
    await planner.handle_host_close(inter_close, plan2.plan_id)
    assert planner.get_nearby_available_players(guild.id, now=slots[0] + 3600) is None


async def test_planner_fill_ping_and_announcement_messages_edit_live_on_rsvp_changes(
    tmp_path: Path, monkeypatch
) -> None:
    tz = resolve_timezone("Australia/Sydney")
    slots = parse_time_slots("8pm, 9pm", date(2026, 12, 29), tz)
    now = slots[0] - 2 * 3600  # 6:00pm (well before 8pm)
    monkeypatch.setattr("tf2_pug_bot.bot.planner_manager.time.time", lambda: now)

    pugger_role = _make_role("Pugger", 555)
    bot, guild, ann_channel, poll_msg, _ = _make_guild_and_channel(roles=[pugger_role])

    replies: list[MagicMock] = []

    async def _fake_reply(content: str = "", **kwargs):
        msg = MagicMock(spec=discord.Message)
        msg.id = 9100 + len(replies)
        msg.content = content
        msg.delete = AsyncMock()
        msg._edits: list[tuple[str, discord.AllowedMentions | None]] = []

        async def _fake_edit(**edit_kwargs):
            if "content" in edit_kwargs:
                msg.content = edit_kwargs["content"]
            msg._edits.append((msg.content, edit_kwargs.get("allowed_mentions")))

        msg.edit = AsyncMock(side_effect=_fake_edit)
        replies.append(msg)
        return msg

    poll_msg.reply = AsyncMock(side_effect=_fake_reply)

    cfg = BotConfig(
        plans_file=tmp_path / "plans.json",
        pug_channel_id=11,
        planner_ping_role="Pugger",
        planner_fill_ping_cooldown_minutes=15,
    )
    store = PugPlanStore(cfg.plans_file)
    manager = PlanManager(bot, cfg, store)
    manager._refresh_min_interval = 0.0
    manager._event_sync_debounce = 0.0

    plan = PugPlan.create(
        guild_id=1,
        channel_id=10,
        creator_id=99,
        slot_timestamps=slots,
        max_players=4,
        min_rsvps=3,
        confident_rsvps=4,
        now=now,
    )
    plan.message_id = poll_msg.id
    plan.toggle_rsvp(1, slots[0], now=now)
    plan.toggle_rsvp(2, slots[0], now=now)
    plan.toggle_rsvp(1, slots[1], now=now)
    store.save_plan(plan)
    manager._messages[plan.plan_id] = poll_msg

    def _inter(member) -> MagicMock:
        inter = MagicMock(spec=discord.Interaction)
        inter.user = member
        inter.guild = guild
        inter.channel = ann_channel
        inter.response = MagicMock()
        inter.response.is_done = MagicMock(return_value=False)
        inter.response.send_message = AsyncMock()
        inter.response.defer = AsyncMock()
        inter.edit_original_response = AsyncMock()
        return inter

    host = _make_member(201, role_names=["Pug Hosts"])

    # 1) Host pings for fills at 2/3 (below min_rsvps) with 9pm also close (1/3)
    await manager.handle_call_for_fills(_inter(host), plan.plan_id)
    assert len(replies) == 1
    fill_msg = replies[0]
    assert "**1 more** to confirm **8pm AEDT** PUG (2/3)" in fill_msg.content
    assert "**9pm AEDT** (1/3, 2 more" in fill_msg.content
    assert plan.fill_ping_target_ts == slots[0]

    # 2) Player 3 RSVPs for 8pm -> fill ping edits live from 2/3 (to confirm) -> 3/4 (to fill) without re-pinging!
    await manager.handle_slot_toggle(_inter(_make_member(3)), plan.plan_id, slots[0])
    assert "**1 more** to fill **8pm AEDT** PUG (3/4)" in fill_msg.content
    assert fill_msg._edits[-1][1].to_dict() == discord.AllowedMentions.none().to_dict()

    # 3) Host confirms 8pm -> announcement sent at (3/4)
    await manager.handle_host_select_time(_inter(host), plan.plan_id, slots[0])
    assert len(replies) == 2
    ann_msg = replies[1]
    assert "🟢 **8pm AEDT PUG confirmed** (3/4)" in ann_msg.content
    assert "<@1> <@2> <@3>" in ann_msg.content
    assert ann_msg._edits == []

    # 4) Player 4 RSVPs for 8pm -> BOTH announcement (4/4) and fill ping (full 4/4) edit live without re-pinging!
    await manager.handle_slot_toggle(_inter(_make_member(4)), plan.plan_id, slots[0])
    assert "🟢 **8pm AEDT PUG confirmed** (4/4)" in ann_msg.content
    assert "<@4>" in ann_msg.content
    assert ann_msg._edits[-1][1].to_dict() == discord.AllowedMentions.none().to_dict()
    assert "✅ **8pm AEDT** PUG full (4/4)" in fill_msg.content
    assert fill_msg._edits[-1][1].to_dict() == discord.AllowedMentions.none().to_dict()

    # 5) Player 4 un-RSVPs -> BOTH announcement and fill ping revert back to 3/4 live!
    await manager.handle_slot_toggle(_inter(_make_member(4)), plan.plan_id, slots[0])
    assert "🟢 **8pm AEDT PUG confirmed** (3/4)" in ann_msg.content
    assert "<@4>" not in ann_msg.content
    assert "**1 more** to fill **8pm AEDT** PUG (3/4)" in fill_msg.content

    # 6) PUG starts -> fill ping updates to started!
    await manager.on_pug_started(guild, now=slots[0] - 600)
    assert "✅ **8pm AEDT** PUG started (3/4)" in fill_msg.content
    assert fill_msg._edits[-1][1].to_dict() == discord.AllowedMentions.none().to_dict()

    await manager.close()


async def test_queue_fill_ping_edits_live_across_joins_ready_up_revert_and_cancel(
    tmp_path: Path, monkeypatch
) -> None:
    from discord import app_commands

    from tf2_pug_bot.bot.pug_cog import PugCog
    from tf2_pug_bot.pug.history import PugHistoryStore
    from tf2_pug_bot.pug.models import PugPhase
    from tf2_pug_bot.serveme.client import ServemeClient
    from tf2_pug_bot.serveme.rcon import SourceRconClient

    tz = resolve_timezone("Australia/Sydney")
    slots = parse_time_slots("8pm", date(2026, 12, 29), tz)
    now = slots[0] - 600
    monkeypatch.setattr("tf2_pug_bot.bot.planner_manager.time.time", lambda: now)
    monkeypatch.setattr("tf2_pug_bot.bot.pug_cog.time.time", lambda: now)

    pugger_role = _make_role("Pugger", 555)
    bot, guild, ann_channel, poll_msg, _ = _make_guild_and_channel(
        channel_id=10, pug_channel_id=11, roles=[pugger_role]
    )
    pug_channel = guild.get_channel(11)
    guild.emojis = []
    guild.get_member.return_value = None

    def _make_tracked_msg(msg_id: int, content: str = "") -> MagicMock:
        m = MagicMock(spec=discord.Message)
        m.id = msg_id
        m.content = content
        m.delete = AsyncMock()
        m._edits: list[tuple[str | None, discord.AllowedMentions | None]] = []

        async def _fake_edit(**kwargs):
            if "content" in kwargs:
                m.content = kwargs["content"]
            m._edits.append((kwargs.get("content"), kwargs.get("allowed_mentions")))

        m.edit = AsyncMock(side_effect=_fake_edit)
        return m

    ann_sent: list[MagicMock] = []
    pug_sent: list[MagicMock] = []

    async def _ann_send(content: str = "", **kwargs):
        m = _make_tracked_msg(8000 + len(ann_sent), content)
        ann_sent.append(m)
        return m

    async def _pug_send(*args, **kwargs):
        content = args[0] if args else kwargs.get("content", "")
        m = _make_tracked_msg(7000 + len(pug_sent), content or "")
        pug_sent.append(m)
        return m

    ann_channel.send = AsyncMock(side_effect=_ann_send)
    pug_channel.send = AsyncMock(side_effect=_pug_send)

    cfg = BotConfig(
        team_size=2,
        pug_channel_id=11,
        announcements_channel_id=10,
        plans_file=tmp_path / "plans.json",
        planner_ping_role="Pugger",
        planner_fill_ping_cooldown_minutes=0,
        queue_expire_timeout=0,
        auto_ready_timeout=0,
        live_event_min_players=0,
        mock_serveme=True,
    )
    store = PugPlanStore(cfg.plans_file)
    planner = PlanManager(bot, cfg, store)
    cog = PugCog(
        bot=bot,
        config=cfg,
        serveme=ServemeClient(api_key=""),
        rcon=SourceRconClient(),
        history=PugHistoryStore(tmp_path / "history.json"),
        planner=planner,
    )
    cog._refresh_min_interval = 0.0

    # Add one nearby poll player (99) so the queue fill ping includes a mentions line
    plan = PugPlan.create(
        guild_id=1,
        channel_id=10,
        creator_id=99,
        slot_timestamps=slots,
        now=now - 600,
    )
    plan.message_id = poll_msg.id
    plan.toggle_rsvp(99, slots[0], now=now - 600)
    store.save_plan(plan)

    def _inter(member, ch=pug_channel) -> MagicMock:
        inter = MagicMock(spec=discord.Interaction)
        inter.user = member
        inter.guild = guild
        inter.channel = ch
        inter.channel_id = ch.id
        inter.type = discord.InteractionType.component
        inter.response = MagicMock()
        inter.response.is_done = MagicMock(return_value=False)
        inter.response.send_message = AsyncMock()
        inter.response.defer = AsyncMock()
        inter.followup = MagicMock()
        inter.followup.send = AsyncMock()
        return inter

    host = _make_member(201, is_admin=True, role_names=["Pug Hosts"])

    state = await cog.open_new_queue(pug_channel)
    for uid in (1, 2):
        await cog.handle_join(_inter(_make_member(uid)), 11)

    # 1) Ping for fills at 2/4
    await cog.handle_queue_ping_for_fills(_inter(host), 11)
    assert len(ann_sent) == 1
    fill_msg = ann_sent[0]
    assert fill_msg.content == "<@&555> **2 more** needed in <#11> (2/4)\n<@99>"

    # 2) Player 3 joins -> fill ping updates live to 1 more (3/4) with AllowedMentions.none()
    await cog.handle_join(_inter(_make_member(3)), 11)
    assert fill_msg.content == "<@&555> **1 more** needed in <#11> (3/4)\n<@99>"
    assert fill_msg._edits[-1][1].to_dict() == discord.AllowedMentions.none().to_dict()

    # 3) Player 4 joins -> enters READY_UP -> fill ping updates to Queue full (4/4) — ready-up in progress
    await cog.handle_join(_inter(_make_member(4)), 11)
    assert state.session.phase == PugPhase.READY_UP
    assert (
        fill_msg.content
        == "<@&555> ✅ **Queue full** in <#11> (4/4) — ready-up in progress\n<@99>"
    )

    # 4) Player 4 clicks Not Ready -> reverts to QUEUE (3/4) -> fill ping edits BACK to 1 more (3/4)!
    await cog.handle_not_ready(_inter(_make_member(4)), 11)
    assert state.session.phase == PugPhase.QUEUE
    assert fill_msg.content == "<@&555> **1 more** needed in <#11> (3/4)\n<@99>"

    # 5) Player 4 rejoins & all 4 ready -> enters CAPTAIN_VOLUNTEER -> fill ping marks PUG full — match starting and stops tracking
    await cog.handle_join(_inter(_make_member(4)), 11)
    for uid in (1, 2, 3, 4):
        await cog.handle_ready(_inter(_make_member(uid)), 11)
    assert state.session.phase == PugPhase.CAPTAIN_VOLUNTEER
    assert (
        fill_msg.content
        == "<@&555> ✅ **PUG full** in <#11> (4/4) — match starting\n<@99>"
    )
    assert state.fill_pings == []

    # 6) Next Queue fill ping updates when Next Queue promotes to single queue and when cancelled!
    next_q = cog.channels[11]
    await cog.handle_join(_inter(_make_member(10)), 11)
    await cog.handle_queue_ping_for_fills(_inter(host), 11)
    assert len(ann_sent) == 2
    next_fill_msg = ann_sent[1]
    assert next_fill_msg.content == "<@&555> **3 more** needed for next PUG in <#11> (1/4)"

    # Cancel Current PUG -> Next Queue becomes single queue -> drops "for next PUG"!
    await cog.cmd_cancel.callback(
        cog,
        _inter(host),
        target=app_commands.Choice(name="Current PUG", value="live"),
    )
    assert next_fill_msg.content == "<@&555> **3 more** needed in <#11> (1/4)"
    assert next_fill_msg._edits[-1][1].to_dict() == discord.AllowedMentions.none().to_dict()

    # Cancel queue -> fill ping updates to Queue cancelled!
    await cog.cmd_cancel.callback(cog, _inter(host), target=None)
    assert next_fill_msg.content == "<@&555> Queue cancelled in <#11>."
    assert next_q.fill_pings == []

    await cog.cog_unload()


async def test_pug_reminder_skips_players_already_in_queue(
    tmp_path: Path,
) -> None:
    from tf2_pug_bot.bot.pug_cog import ChannelPugState, PugCog
    from tf2_pug_bot.pug.engine import PugSession
    from tf2_pug_bot.pug.history import PugHistoryStore
    from tf2_pug_bot.pug.models import Player
    from tf2_pug_bot.serveme.client import ServemeClient
    from tf2_pug_bot.serveme.rcon import SourceRconClient

    tz = resolve_timezone("Australia/Sydney")
    slots = parse_time_slots("8pm", date(2026, 12, 29), tz)
    bot, guild, ann_channel, poll_msg, _ = _make_guild_and_channel(
        channel_id=10, pug_channel_id=11
    )

    replies: list[tuple[str, discord.AllowedMentions | None]] = []

    async def _fake_reply(content: str = "", **kwargs):
        msg = MagicMock(spec=discord.Message)
        msg.id = 9200 + len(replies)
        msg.content = content
        msg.edit = AsyncMock()
        msg.delete = AsyncMock()
        replies.append((content, kwargs.get("allowed_mentions")))
        return msg

    poll_msg.reply = AsyncMock(side_effect=_fake_reply)

    cfg = BotConfig(
        team_size=2,
        pug_channel_id=11,
        announcements_channel_id=10,
        plans_file=tmp_path / "plans.json",
        planner_reminder_before_minutes=15,
    )
    store = PugPlanStore(cfg.plans_file)
    planner = PlanManager(bot, cfg, store)
    cog = PugCog(
        bot=bot,
        config=cfg,
        serveme=ServemeClient(api_key=""),
        rcon=SourceRconClient(),
        history=PugHistoryStore(tmp_path / "history.json"),
        planner=planner,
    )

    # Players 1 & 2 are already in the #pugbot queue; players 3 & 4 are not
    q_session = PugSession(team_size=2)
    q_session.add_player(Player(1, "Queued1"))
    q_session.add_player(Player(2, "Queued2"))
    cog.channels[11] = ChannelPugState(session=q_session)

    plan = PugPlan.create(
        guild_id=1,
        channel_id=10,
        creator_id=99,
        slot_timestamps=slots,
        max_players=4,
        min_rsvps=3,
        confident_rsvps=4,
        reminder_before_minutes=15,
        now=slots[0] - 7200,
    )
    plan.message_id = poll_msg.id
    for uid in (1, 2, 3, 4):
        plan.toggle_rsvp(uid, slots[0], now=slots[0] - 7200)
    plan.set_announced_slot(slots[0], reason="confident", now=slots[0] - 3600)
    store.save_plan(plan)
    planner._messages[plan.plan_id] = poll_msg

    # 1) T-15m automatic reminder pings ONLY players 3 & 4 (not 1 & 2 who are already queued!)
    await planner.run_tick(now=slots[0] - 900)
    assert len(replies) == 1
    rem_text, rem_mentions = replies[0]
    assert "⏰ **8pm AEDT PUG in 15m**" in rem_text
    assert "<@3>" in rem_text and "<@4>" in rem_text
    assert "<@1>" not in rem_text and "<@2>" not in rem_text
    assert rem_mentions is not None
    assert [u.id for u in rem_mentions.users] == [3, 4]

    # 2) If everyone who RSVPed is already in the queue, manual reminder pings nobody
    q_session.add_player(Player(3, "Queued3"))
    q_session.players[4] = Player(4, "Queued4")
    await planner._send_reminder_locked(guild, ann_channel, plan, now=slots[0] - 600)
    assert len(replies) == 2
    quiet_text, quiet_mentions = replies[1]
    assert "<@1>" not in quiet_text and "<@3>" not in quiet_text
    assert quiet_mentions is not None
    assert quiet_mentions.users is False

    # 3) PUG confirmed announcement still pings all RSVPs (including queued players)
    del q_session.players[4]
    plan2 = PugPlan.create(
        guild_id=1,
        channel_id=10,
        creator_id=99,
        slot_timestamps=slots,
        max_players=4,
        min_rsvps=3,
        confident_rsvps=4,
        reminder_before_minutes=15,
        now=slots[0] - 7200,
    )
    plan2.message_id = poll_msg.id
    for uid in (1, 2, 3, 4):
        plan2.toggle_rsvp(uid, slots[0], now=slots[0] - 7200)
    store.save_plan(plan2)
    planner._messages[plan2.plan_id] = poll_msg

    await planner._announce_slot_locked(
        guild, ann_channel, plan2, slots[0], reason="deadline", now=slots[0] - 600
    )
    assert len(replies) == 3
    ann_text, ann_mentions = replies[2]
    assert "🟢 **8pm AEDT PUG in 10m** (4/4)" in ann_text
    assert "<@1>" in ann_text and "<@4>" in ann_text
    assert ann_mentions is not None
    assert [u.id for u in ann_mentions.users] == [1, 2, 3, 4]

    await cog.cog_unload()







