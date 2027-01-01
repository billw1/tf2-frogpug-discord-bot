"""Compact Discord UI embeds, setup wizard, persistent poll views, and host controls."""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import date, datetime, tzinfo
from typing import TYPE_CHECKING

import discord

from tf2_pug_bot.config import BotConfig
from tf2_pug_bot.pug.planner import (
    PlanError,
    PugPlan,
    format_slot_button_time,
    format_slot_canonical_time,
    parse_time_slots,
    resolve_timezone,
    tz_short_label,
)

if TYPE_CHECKING:
    from tf2_pug_bot.bot.planner_manager import PlanManager

PLAN_EMBED_TITLE_PREFIX = "📅 "


def find_role_by_name(
    guild: discord.Guild | None, role_name: str
) -> discord.Role | None:
    """Return the first role in `guild` matching `role_name` case-insensitively."""
    target = role_name.strip().lower()
    if guild is None or not target:
        return None
    for role in guild.roles:
        if role.name.strip().lower() == target:
            return role
    return None


def _format_user_list_bounded(items: list[str], *, max_chars: int) -> str:
    """Join player tags with commas while never exceeding `max_chars`."""
    if not items:
        return ""
    if max_chars <= 20:
        return f"*{len(items)} players*"

    rendered: list[str] = []
    used = 0
    for idx, item in enumerate(items):
        remaining_after = len(items) - idx - 1
        sep = ", " if rendered else ""
        reserve = len(f" … +{remaining_after}") if remaining_after > 0 else 0
        candidate_len = used + len(sep) + len(item)
        if candidate_len + reserve > max_chars:
            leftover = len(items) - idx
            if rendered:
                return f"{', '.join(rendered)} … +{leftover}"
            return f"*{leftover} players*"
        rendered.append(item)
        used = candidate_len
    return ", ".join(rendered)


@dataclass
class PlanDraft:
    """Mutable setup state backing the ephemeral `/pug plan` wizard (tonight only)."""

    guild_id: int
    invoked_channel_id: int
    target_channel_id: int
    creator_id: int
    time_tokens: list[str]
    min_rsvps: int
    confident_rsvps: int
    ping_role: bool
    title: str = "Highlander PUG"
    timezone_name: str = "Australia/Sydney"
    announce_before_minutes: int = 60
    reminder_before_minutes: int = 15
    ping_role_name: str = "Pugger"
    max_players: int = 18

    @classmethod
    def from_config(
        cls,
        *,
        guild_id: int,
        invoked_channel_id: int,
        creator_id: int,
        config: BotConfig,
        now: float | None = None,
    ) -> PlanDraft:
        target_ch = config.effective_announcements_channel_id or invoked_channel_id
        return cls(
            guild_id=guild_id,
            invoked_channel_id=invoked_channel_id,
            target_channel_id=target_ch,
            creator_id=creator_id,
            time_tokens=list(config.planner_default_slots),
            min_rsvps=config.effective_planner_min_rsvps,
            confident_rsvps=config.effective_planner_confident_rsvps,
            ping_role=bool(config.planner_ping_role.strip()),
            timezone_name=config.planner_timezone,
            announce_before_minutes=config.planner_announce_before_minutes,
            reminder_before_minutes=config.planner_reminder_before_minutes,
            ping_role_name=config.planner_ping_role.strip(),
            max_players=max(2, config.team_size * 2),
        )

    @property
    def tz(self) -> tzinfo:
        return resolve_timezone(self.timezone_name)

    def target_date(self, now: float | None = None) -> date:
        current = time.time() if now is None else now
        return datetime.fromtimestamp(current, tz=self.tz).date()

    def resolve_timestamps(
        self, now: float | None = None
    ) -> tuple[list[int], list[int]]:
        """Return (future_timestamps, skipped_past_timestamps) for tonight."""
        current = time.time() if now is None else now
        all_ts = parse_time_slots(
            self.time_tokens, self.target_date(current), self.tz, now=current
        )
        future = [ts for ts in all_ts if ts > current]
        past = [ts for ts in all_ts if ts <= current]
        return future, past


def build_plan_setup_embed(
    draft: PlanDraft,
    guild: discord.Guild | None,
    *,
    now: float | None = None,
) -> discord.Embed:
    """Build the compact ephemeral preview embed for `/pug plan`."""
    current = time.time() if now is None else now
    tz = draft.tz

    role = find_role_by_name(guild, draft.ping_role_name)
    if not draft.ping_role or not draft.ping_role_name:
        ping_text = "Off"
    elif role is not None:
        ping_text = role.mention
    else:
        ping_text = f"⚠️ @{draft.ping_role_name} not found"

    future, past = draft.resolve_timestamps(current)
    if draft.confident_rsvps <= draft.min_rsvps:
        confirm_text = f"Confirms at {draft.min_rsvps}+ players"
    else:
        confirm_text = (
            f"Confirms at {draft.min_rsvps}+ ({draft.announce_before_minutes}m before) "
            f"or {draft.confident_rsvps} early"
        )
    desc = (
        f"Posting in <#{draft.target_channel_id}> · Ping: {ping_text}\n"
        f"{confirm_text} · Reminds {draft.reminder_before_minutes}m before"
    )

    embed = discord.Embed(
        title=f"📅 {draft.title}",
        description=desc,
        color=discord.Color.blurple() if future else discord.Color.orange(),
    )

    lines = [
        f"• **{format_slot_canonical_time(ts, tz)}** — <t:{ts}:R> at <t:{ts}:t>"
        for ts in future
    ]
    if past:
        skipped = ", ".join(format_slot_canonical_time(ts, tz) for ts in past)
        lines.append(f"*Skipped (passed): {skipped}*")
    if not future:
        lines.append("⚠️ No upcoming times left — click **Edit** to set times.")

    embed.add_field(name="Times", value="\n".join(lines)[:1024], inline=False)
    return embed


class PlanCustomizeModal(discord.ui.Modal, title="Edit PUG Poll"):
    """Modal letting a host edit time slots, thresholds, and optional title."""

    def __init__(
        self, manager: PlanManager, draft: PlanDraft, *, now: float | None = None
    ) -> None:
        super().__init__()
        self.manager = manager
        self.draft = draft

        tz_label = tz_short_label(int(time.time() if now is None else now), draft.tz)
        slots_label = f"Times ({tz_label})" if tz_label else "Times"

        self.slots_input = discord.ui.TextInput(
            label=slots_label,
            placeholder="6pm, 7pm, 8pm, 9pm, 10pm",
            default=", ".join(draft.time_tokens),
            required=True,
            max_length=150,
        )
        self.min_rsvps_input = discord.ui.TextInput(
            label="Min players (deadline confirm)",
            default=str(draft.min_rsvps),
            required=True,
            max_length=6,
        )
        self.confident_rsvps_input = discord.ui.TextInput(
            label="Early confirm players",
            default=str(draft.confident_rsvps),
            required=True,
            max_length=6,
        )
        self.title_input = discord.ui.TextInput(
            label="Title (optional)",
            default=draft.title,
            required=False,
            max_length=100,
        )
        self.add_item(self.slots_input)
        self.add_item(self.min_rsvps_input)
        self.add_item(self.confident_rsvps_input)
        self.add_item(self.title_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw_slots = self.slots_input.value.strip()
        now = time.time()
        try:
            parse_time_slots(
                raw_slots, self.draft.target_date(now), self.draft.tz, now=now
            )
        except PlanError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return

        try:
            min_rsvps = int(self.min_rsvps_input.value.strip())
            confident_rsvps = int(self.confident_rsvps_input.value.strip())
        except ValueError:
            await interaction.response.send_message(
                "❌ Thresholds must be whole numbers.",
                ephemeral=True,
            )
            return

        if min_rsvps < 1 or confident_rsvps < min_rsvps:
            await interaction.response.send_message(
                "❌ Ensure `1 ≤ Min players ≤ Early confirm players`.",
                ephemeral=True,
            )
            return

        self.draft.time_tokens = [
            tok.strip() for tok in raw_slots.replace(";", ",").split(",") if tok.strip()
        ]
        self.draft.min_rsvps = min_rsvps
        self.draft.confident_rsvps = confident_rsvps
        self.draft.title = self.title_input.value.strip() or "Highlander PUG"

        embed = build_plan_setup_embed(self.draft, interaction.guild, now=now)
        view = PlanSetupView(self.manager, self.draft, interaction.guild, now=now)
        await interaction.response.edit_message(embed=embed, view=view)


class PlanSetupView(discord.ui.View):
    """Compact ephemeral setup wizard for `/pug plan`."""

    def __init__(
        self,
        manager: PlanManager,
        draft: PlanDraft,
        guild: discord.Guild | None,
        *,
        now: float | None = None,
    ) -> None:
        super().__init__(timeout=300)
        self.manager = manager
        self.draft = draft

        future, _ = draft.resolve_timestamps(now)

        post_btn = discord.ui.Button(
            label="Post",
            style=discord.ButtonStyle.success,
            emoji="📣",
            disabled=not future,
            row=0,
        )
        post_btn.callback = self._on_post
        self.add_item(post_btn)

        if draft.ping_role_name:
            ping_label = (
                f"@{draft.ping_role_name}: ON"
                if draft.ping_role
                else f"@{draft.ping_role_name}: OFF"
            )
            ping_btn = discord.ui.Button(
                label=ping_label[:80],
                style=(
                    discord.ButtonStyle.primary
                    if draft.ping_role
                    else discord.ButtonStyle.secondary
                ),
                emoji="🔔" if draft.ping_role else "🔕",
                row=0,
            )
            ping_btn.callback = self._on_toggle_ping
            self.add_item(ping_btn)

        edit_btn = discord.ui.Button(
            label="Edit",
            style=discord.ButtonStyle.secondary,
            emoji="✏️",
            row=0,
        )
        edit_btn.callback = self._on_edit
        self.add_item(edit_btn)

        cancel_btn = discord.ui.Button(
            label="Cancel",
            style=discord.ButtonStyle.danger,
            emoji="✖️",
            row=0,
        )
        cancel_btn.callback = self._on_cancel
        self.add_item(cancel_btn)

        cfg_plan_ch = manager.config.effective_announcements_channel_id
        if (
            cfg_plan_ch is not None
            and cfg_plan_ch != draft.invoked_channel_id
            and guild is not None
        ):
            target_obj = guild.get_channel(draft.target_channel_id)
            ch_name = getattr(target_obj, "name", str(draft.target_channel_id))
            ch_btn = discord.ui.Button(
                label=f"#{ch_name}"[:80],
                style=discord.ButtonStyle.secondary,
                emoji="📍",
                row=1,
            )
            ch_btn.callback = self._on_toggle_channel
            self.add_item(ch_btn)

    async def _refresh_draft(self, interaction: discord.Interaction) -> None:
        embed = build_plan_setup_embed(self.draft, interaction.guild)
        view = PlanSetupView(self.manager, self.draft, interaction.guild)
        await interaction.response.edit_message(embed=embed, view=view)

    async def _on_post(self, interaction: discord.Interaction) -> None:
        await self.manager.post_plan_from_draft(interaction, self.draft)

    async def _on_toggle_ping(self, interaction: discord.Interaction) -> None:
        self.draft.ping_role = not self.draft.ping_role
        await self._refresh_draft(interaction)

    async def _on_edit(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            PlanCustomizeModal(self.manager, self.draft)
        )

    async def _on_toggle_channel(self, interaction: discord.Interaction) -> None:
        cfg_plan_ch = self.manager.config.effective_announcements_channel_id
        if cfg_plan_ch is None:
            return
        if self.draft.target_channel_id == cfg_plan_ch:
            self.draft.target_channel_id = self.draft.invoked_channel_id
        else:
            self.draft.target_channel_id = cfg_plan_ch
        await self._refresh_draft(interaction)

    async def _on_cancel(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(
            content="Cancelled.", embed=None, view=None
        )


def build_plan_embed(
    plan: PugPlan,
    *,
    guild: discord.Guild | None = None,
    config: BotConfig | None = None,
    pug_channel_id: int | None = None,
    now: float | None = None,
) -> discord.Embed:
    """Build a concise public RSVP poll embed showing AEDT + local times and RSVPs."""
    current = time.time() if now is None else now
    tz = plan.tz

    ann_slot = plan.announced_slot()
    description: str | None = None

    if plan.closed:
        color = discord.Color.dark_grey()
        if plan.started_slot_ts:
            pug_txt = f" in <#{pug_channel_id}>" if pug_channel_id else ""
            description = f"🎮 Poll closed — PUG started{pug_txt}."
        elif ann_slot is not None:
            canon = format_slot_canonical_time(ann_slot.timestamp, tz)
            description = (
                f"🏁 Poll closed — PUG was confirmed for <t:{ann_slot.timestamp}:t> ({canon}) "
                f"({len(ann_slot.rsvp_ids)}/{plan.max_players} players)."
            )
        else:
            description = "🏁 Poll closed."
    elif ann_slot is not None:
        ann_count = len(ann_slot.rsvp_ids)
        color = (
            discord.Color.green()
            if ann_count >= plan.min_rsvps
            else discord.Color.gold()
        )
    else:
        color = discord.Color.blurple()

    embed = discord.Embed(description=description, color=color)

    open_slots = [] if plan.closed else plan.open_slots(current)
    passed_slots = list(plan.slots) if plan.closed else plan.passed_slots(current)

    per_slot_budget = min(850, max(160, 4200 // max(1, len(open_slots))))

    for slot in open_slots:
        canon = format_slot_canonical_time(slot.timestamp, tz)
        count = len(slot.rsvp_ids)
        is_target = slot.timestamp == plan.announced_slot_ts
        if is_target:
            icon = "🟢" if count >= plan.min_rsvps else "⚠️"
            field_name = f"{icon} {canon} — {count}/{plan.max_players}"
            pug_suffix = f" · Join <#{pug_channel_id}>" if pug_channel_id else ""
            time_line = f"**PUG <t:{slot.timestamp}:R> at <t:{slot.timestamp}:t>**{pug_suffix}"
        elif count >= plan.min_rsvps:
            field_name = f"🔥 {canon} — {count}/{plan.max_players}"
            time_line = f"Starts <t:{slot.timestamp}:R> at <t:{slot.timestamp}:t>"
        else:
            field_name = f"{canon} — {count}/{plan.max_players}"
            time_line = f"Starts <t:{slot.timestamp}:R> at <t:{slot.timestamp}:t>"

        if slot.rsvp_ids:
            tags = [plan.format_user_label(uid) for uid in slot.rsvp_ids]
            players = _format_user_list_bounded(
                tags, max_chars=max(60, per_slot_budget - len(time_line) - 4)
            )
            value = f"{time_line}\n{players}"
        else:
            value = time_line

        embed.add_field(name=field_name[:256], value=value[:1024], inline=False)

    if passed_slots:
        parts: list[str] = []
        for s in passed_slots:
            canon = format_slot_canonical_time(s.timestamp, tz)
            if s.timestamp in plan.started_slot_ts:
                pug_txt = f" in <#{pug_channel_id}>" if pug_channel_id else ""
                parts.append(f"🎮 {canon} — started{pug_txt} ({len(s.rsvp_ids)})")
            else:
                star = " 🟢" if s.timestamp == plan.announced_slot_ts else ""
                parts.append(f"~~{canon}~~ ({len(s.rsvp_ids)}){star}")
        embed.add_field(
            name="Results" if plan.closed else "Passed",
            value=" · ".join(parts)[:1024],
            inline=False,
        )

    if not plan.closed:
        embed.set_footer(
            text=f"Confirms at {plan.min_rsvps}+ players · Reminds {plan.reminder_before_minutes}m before start"
        )
    return embed


class _PlanSlotButton(discord.ui.Button):
    def __init__(
        self,
        manager: PlanManager,
        plan: PugPlan,
        slot_ts: int,
        rsvp_count: int,
        *,
        is_target: bool,
        disabled: bool,
        row: int,
    ) -> None:
        btn_time = format_slot_button_time(slot_ts, plan.tz)
        star = " ★" if is_target else ""
        label = f"{btn_time} ({rsvp_count}){star}"[:80]

        if disabled:
            style = discord.ButtonStyle.secondary
        elif is_target:
            style = discord.ButtonStyle.success
        elif rsvp_count >= plan.min_rsvps:
            style = discord.ButtonStyle.primary
        else:
            style = discord.ButtonStyle.secondary

        super().__init__(
            label=label,
            style=style,
            disabled=disabled,
            custom_id=f"pug_plan:slot:{plan.plan_id}:{slot_ts}"[:100],
            row=row,
        )
        self.manager = manager
        self.plan_id = plan.plan_id
        self.slot_ts = slot_ts

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.manager.handle_slot_toggle(interaction, self.plan_id, self.slot_ts)


class PlanPollView(discord.ui.View):
    """Persistent Discord View for a public PUG RSVP interest poll."""

    def __init__(
        self,
        manager: PlanManager,
        plan: PugPlan,
        *,
        now: float | None = None,
    ) -> None:
        super().__init__(timeout=None)
        self.manager = manager
        self.plan_id = plan.plan_id
        current = time.time() if now is None else now

        for idx, slot in enumerate(plan.slots):
            is_open = (not plan.closed) and plan.is_slot_open(slot.timestamp, current)
            self.add_item(
                _PlanSlotButton(
                    manager,
                    plan,
                    slot.timestamp,
                    len(slot.rsvp_ids),
                    is_target=(slot.timestamp == plan.announced_slot_ts),
                    disabled=not is_open,
                    row=idx // 5,
                )
            )

        if not plan.closed:
            util_row = ((len(plan.slots) - 1) // 5) + 1
            has_open = bool(plan.open_slots(current))

            any_btn = discord.ui.Button(
                label="Any Time",
                style=discord.ButtonStyle.secondary,
                emoji="✅",
                disabled=not has_open,
                custom_id=f"pug_plan:any:{plan.plan_id}"[:100],
                row=util_row,
            )
            any_btn.callback = self._on_any_time
            self.add_item(any_btn)

            clear_btn = discord.ui.Button(
                label="Clear",
                style=discord.ButtonStyle.secondary,
                emoji="❌",
                disabled=not has_open,
                custom_id=f"pug_plan:clear:{plan.plan_id}"[:100],
                row=util_row,
            )
            clear_btn.callback = self._on_clear_rsvps
            self.add_item(clear_btn)

            target_for_fills = plan.announced_slot()
            if (
                target_for_fills is None
                or not plan.is_slot_open(target_for_fills.timestamp, current)
            ):
                target_for_fills = plan.leading_open_slot(current)
            fills_disabled = (
                not has_open
                or target_for_fills is None
                or len(target_for_fills.rsvp_ids) >= plan.max_players
            )

            fills_btn = discord.ui.Button(
                label="Ping for Fills",
                style=discord.ButtonStyle.primary,
                emoji="📣",
                disabled=fills_disabled,
                custom_id=f"pug_plan:fills:{plan.plan_id}"[:100],
                row=util_row,
            )
            fills_btn.callback = self._on_call_for_fills
            self.add_item(fills_btn)

            host_btn = discord.ui.Button(
                label="Host",
                style=discord.ButtonStyle.secondary,
                emoji="⚙️",
                custom_id=f"pug_plan:host:{plan.plan_id}"[:100],
                row=util_row,
            )
            host_btn.callback = self._on_host_panel
            self.add_item(host_btn)

    async def _on_any_time(self, interaction: discord.Interaction) -> None:
        await self.manager.handle_any_time(interaction, self.plan_id)

    async def _on_clear_rsvps(self, interaction: discord.Interaction) -> None:
        await self.manager.handle_clear_rsvps(interaction, self.plan_id)

    async def _on_call_for_fills(self, interaction: discord.Interaction) -> None:
        await self.manager.handle_call_for_fills(interaction, self.plan_id)

    async def _on_host_panel(self, interaction: discord.Interaction) -> None:
        await self.manager.handle_host_panel(interaction, self.plan_id)


class _HostTargetSelect(discord.ui.Select):
    def __init__(
        self,
        manager: PlanManager,
        plan: PugPlan,
        *,
        now: float | None = None,
    ) -> None:
        open_slots = plan.open_slots(now)
        options: list[discord.SelectOption] = []
        for slot in open_slots[:24]:
            canon = format_slot_canonical_time(slot.timestamp, plan.tz)
            count = len(slot.rsvp_ids)
            if count > 0:
                noun = "player" if count == 1 else "players"
                desc = f"Announces now, pings {count} {noun}, and creates event"
            else:
                desc = "Announces now and creates Scheduled Event (no pings)"
            options.append(
                discord.SelectOption(
                    label=f"Confirm {canon} ({count}/{plan.max_players})"[:100],
                    value=str(slot.timestamp),
                    description=desc[:100],
                    default=(slot.timestamp == plan.announced_slot_ts),
                )
            )
        if plan.announced_slot_ts is not None:
            options.append(
                discord.SelectOption(
                    label="Unconfirm PUG time",
                    value="clear",
                    description="Clears confirmed time and removes Scheduled Event (no ping)",
                )
            )
        super().__init__(
            placeholder="Force-confirm a time (announces & pings immediately)...",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )
        self.manager = manager
        self.plan_id = plan.plan_id

    async def callback(self, interaction: discord.Interaction) -> None:
        choice = self.values[0]
        slot_ts = None if choice == "clear" else int(choice)
        await self.manager.handle_host_select_time(interaction, self.plan_id, slot_ts)


class PlanHostControlView(discord.ui.View):
    """Ephemeral host-only control panel opened from a poll's `⚙️ Host` button."""

    def __init__(
        self,
        manager: PlanManager,
        plan: PugPlan,
        *,
        now: float | None = None,
    ) -> None:
        super().__init__(timeout=300)
        self.manager = manager
        self.plan_id = plan.plan_id

        open_slots = plan.open_slots(now)
        if open_slots or plan.announced_slot_ts is not None:
            self.add_item(_HostTargetSelect(manager, plan, now=now))

        rem_btn = discord.ui.Button(
            label="Remind Now",
            style=discord.ButtonStyle.primary,
            emoji="🔔",
            disabled=(plan.announced_slot_ts is None),
            row=1,
        )
        rem_btn.callback = self._on_send_reminder
        self.add_item(rem_btn)

        close_btn = discord.ui.Button(
            label="Close Poll",
            style=discord.ButtonStyle.danger,
            emoji="🔒",
            row=1,
        )
        close_btn.callback = self._on_close_poll
        self.add_item(close_btn)

        if manager.config.dev_mode and open_slots:
            sim_one = discord.ui.Button(
                label="Sim +1",
                style=discord.ButtonStyle.secondary,
                emoji="🤖",
                row=2,
            )
            sim_one.callback = self._on_sim_one
            self.add_item(sim_one)

            sim_fill = discord.ui.Button(
                label="Sim Fill",
                style=discord.ButtonStyle.secondary,
                emoji="🤖",
                row=2,
            )
            sim_fill.callback = self._on_sim_confident
            self.add_item(sim_fill)

    async def _on_send_reminder(self, interaction: discord.Interaction) -> None:
        await self.manager.handle_host_manual_reminder(interaction, self.plan_id)

    async def _on_close_poll(self, interaction: discord.Interaction) -> None:
        await self.manager.handle_host_close(interaction, self.plan_id)

    async def _on_sim_one(self, interaction: discord.Interaction) -> None:
        await self.manager.handle_host_sim_fill(
            interaction, self.plan_id, mode="one"
        )

    async def _on_sim_confident(self, interaction: discord.Interaction) -> None:
        await self.manager.handle_host_sim_fill(
            interaction, self.plan_id, mode="confident"
        )
