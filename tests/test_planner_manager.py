"""Integration tests for PlanManager, planner embeds/views, Scheduled Events, and cleanup safety."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import discord

from tf2_pug_bot.bot.planner_manager import PLANNED_EVENT_PREFIX, PlanManager
from tf2_pug_bot.bot.planner_ui import (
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
    assert embed.title == "📅 Highlander PUG"
    # No date clutter and no separate top banner — chosen slot is highlighted in place
    assert "Dec" not in embed.title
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

    # Setup preview embed shows both AEDT and local time (and no Tomorrow button)
    draft = PlanDraft.from_config(
        guild_id=1, invoked_channel_id=10, creator_id=99, config=cfg, now=now
    )
    setup_embed = build_plan_setup_embed(draft, guild, now=now)
    slot_field = setup_embed.fields[0].value
    assert "AEDT" in slot_field
    assert "<t:" in slot_field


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

    # Stale queue message cleanup must NEVER delete planner poll embeds (even with buttons)
    planner_msg = MagicMock()
    planner_msg.author.id = 999
    planner_msg.content = ""
    planner_msg.components = [MagicMock()]
    planner_embed = MagicMock()
    planner_embed.title = "📅 Highlander PUG Planner — Tue 29 Dec"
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


