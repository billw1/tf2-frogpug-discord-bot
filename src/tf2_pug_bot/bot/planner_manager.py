"""Orchestration, background scheduling, and Discord Scheduled Events for PUG RSVP polls."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import commands

from tf2_pug_bot.bot.planner_ui import (
    PlanDraft,
    PlanHostControlView,
    PlanPollView,
    PlanSetupView,
    build_plan_embed,
    build_plan_setup_embed,
    find_role_by_name,
)
from tf2_pug_bot.config import BotConfig
from tf2_pug_bot.pug.planner import (
    PlanError,
    PugPlan,
    PugPlanStore,
    format_slot_canonical_time,
    format_slot_time_list,
)

logger = logging.getLogger(__name__)

PLANNED_EVENT_PREFIX = "Planned Highlander PUG"
_TICK_INTERVAL_SECONDS = 30
_LIVE_HANDOFF_WINDOW_SECONDS = 90 * 60
_EARLY_START_WINDOW_SECONDS = 45 * 60


@dataclass(frozen=True)
class NearbyAvailability:
    """Players from an active (or recently auto-closed) poll free around `now`."""

    slot_label: str
    users: tuple[tuple[int, str], ...]


class PlanManager:
    """Manages active PUG RSVP polls, auto-announcements, reminders, and planned events."""

    def __init__(
        self,
        bot: commands.Bot,
        config: BotConfig,
        store: PugPlanStore,
    ) -> None:
        self.bot = bot
        self.config = config
        self.store = store
        self._locks: dict[str, asyncio.Lock] = {}
        self._io_locks: dict[str, asyncio.Lock] = {}
        self._event_locks: dict[str, asyncio.Lock] = {}
        self._messages: dict[str, discord.Message] = {}
        self._announcement_messages: dict[str, discord.Message] = {}
        self._announcement_last_key: dict[str, tuple[int, tuple[int, ...]]] = {}
        self._fill_ping_messages: dict[str, list[discord.Message]] = {}
        self._fill_ping_last_content: dict[str, str] = {}
        self._last_open_slots: dict[str, tuple[int, ...]] = {}
        self._event_cache: dict[str, tuple[str, int]] = {}
        self._event_objects: dict[str, discord.ScheduledEvent] = {}
        self._event_sync_tasks: dict[str, asyncio.Task[None]] = {}
        self._event_sync_dirty: dict[str, bool] = {}
        self._event_sync_debounce: float = 3.0
        self._guild_fill_ping_at: dict[int, int] = {}
        for saved_plan in self.store.active_plans():
            if saved_plan.last_fill_ping_at is not None:
                prev = self._guild_fill_ping_at.get(saved_plan.guild_id, 0)
                self._guild_fill_ping_at[saved_plan.guild_id] = max(
                    prev, saved_plan.last_fill_ping_at
                )
        self._last_queue_notice: dict[int, str | None] = {}
        self._recently_expired_plans: dict[int, list[PugPlan]] = {}
        self.on_plan_state_changed: Callable[[int], Awaitable[None]] | None = None
        self.get_queued_user_ids: Callable[[int], set[int]] | None = None
        self._ticker_task: asyncio.Task[None] | None = None
        self._started = False
        # Coalescing & rate-limit protection for simultaneous RSVP bursts
        self._refresh_min_interval: float = 1.25
        self._error_notice_cooldown: float = 4.0
        self._error_notice_timestamps: dict[tuple[str, int, str], float] = {}
        self._refresh_tasks: dict[str, asyncio.Task[None]] = {}
        self._refresh_dirty: dict[str, bool] = {}
        self._refresh_sync_event: dict[str, bool] = {}
        self._refresh_last_edit: dict[str, float] = {}
        self._refresh_context: dict[
            str, tuple[discord.Guild, discord.TextChannel]
        ] = {}

    def _lock_for(self, plan_id: str) -> asyncio.Lock:
        lock = self._locks.get(plan_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[plan_id] = lock
        return lock

    def _io_lock_for(self, plan_id: str) -> asyncio.Lock:
        lock = self._io_locks.get(plan_id)
        if lock is None:
            lock = asyncio.Lock()
            self._io_locks[plan_id] = lock
        return lock

    def _event_lock_for(self, plan_id: str) -> asyncio.Lock:
        lock = self._event_locks.get(plan_id)
        if lock is None:
            lock = asyncio.Lock()
            self._event_locks[plan_id] = lock
        return lock

    @staticmethod
    def _is_interaction_done(interaction: discord.Interaction) -> bool:
        is_done_fn = getattr(interaction.response, "is_done", None)
        if callable(is_done_fn):
            result = is_done_fn()
            if isinstance(result, bool):
                return result
        return False

    def _should_send_error_notice(
        self, plan_id: str, user_id: int, message: str
    ) -> bool:
        if self._error_notice_cooldown <= 0:
            return True
        now = time.monotonic()
        key = (plan_id, user_id, message)
        last = self._error_notice_timestamps.get(key)
        if last is not None and (now - last) < self._error_notice_cooldown:
            return False
        self._error_notice_timestamps[key] = now
        if len(self._error_notice_timestamps) > 256:
            cutoff = now - max(self._error_notice_cooldown * 2, 30.0)
            self._error_notice_timestamps = {
                k: ts
                for k, ts in self._error_notice_timestamps.items()
                if ts >= cutoff
            }
        return True

    async def _ack_silent(self, interaction: discord.Interaction) -> None:
        try:
            if not self._is_interaction_done(interaction):
                await interaction.response.defer()
        except (discord.NotFound, discord.InteractionResponded, discord.HTTPException):
            pass

    async def _respond_ephemeral(
        self,
        interaction: discord.Interaction,
        content: str,
        *,
        plan_id: str | None = None,
        throttle_errors: bool = False,
    ) -> None:
        user = getattr(interaction, "user", None)
        if throttle_errors and plan_id is not None and user is not None:
            if not self._should_send_error_notice(plan_id, user.id, content):
                await self._ack_silent(interaction)
                return
        try:
            if not self._is_interaction_done(interaction):
                await interaction.response.send_message(content, ephemeral=True)
            else:
                await interaction.followup.send(content, ephemeral=True)
        except (discord.NotFound, discord.HTTPException):
            pass

    def _is_pug_host_or_admin(self, member: discord.Member) -> bool:
        if member.guild_permissions.administrator:
            return True
        target = self.config.pug_host_role_name.strip().lower()
        if not target:
            return False
        return any(role.name.strip().lower() == target for role in member.roles)

    def active_message_ids(self, channel_id: int) -> set[int]:
        """Return active poll message IDs in `channel_id` to protect from stale cleanup."""
        ids: set[int] = set()
        for plan in self.store.active_plans():
            if plan.channel_id == channel_id:
                if plan.message_id is not None:
                    ids.add(plan.message_id)
                if plan.announcement_message_id is not None:
                    ids.add(plan.announcement_message_id)
                ids.update(plan.fill_ping_message_ids)
        return ids

    def has_active_plan_for_date(self, guild_id: int, target_date) -> bool:
        return any(
            plan.plan_date == target_date
            for plan in self.store.active_plans_for_guild(guild_id)
        )

    def fill_ping_cooldown_remaining(
        self, guild_id: int, now: float | None = None
    ) -> int:
        """Return remaining shared per-guild cooldown seconds for Ping for Fills."""
        cooldown_minutes = self.config.planner_fill_ping_cooldown_minutes
        if cooldown_minutes <= 0:
            return 0
        last_ts = self._guild_fill_ping_at.get(guild_id)
        if last_ts is None:
            return 0
        current = time.time() if now is None else now
        remaining = cooldown_minutes * 60 - (current - last_ts)
        return max(0, int(remaining + 0.999))

    def record_fill_ping(
        self,
        guild_id: int,
        *,
        plan: PugPlan | None = None,
        now: float | None = None,
    ) -> None:
        """Record a fill ping timestamp for shared guild cooldown (and optional plan)."""
        current = int(time.time() if now is None else now)
        self._guild_fill_ping_at[guild_id] = current
        if plan is not None:
            plan.record_fill_ping(current)

    async def _notify_plan_state_changed(
        self, guild_id: int, *, force: bool = True
    ) -> None:
        cb = self.on_plan_state_changed
        if cb is None:
            return
        notice = self.get_queue_plan_notice(guild_id)
        if (
            not force
            and guild_id in self._last_queue_notice
            and self._last_queue_notice[guild_id] == notice
        ):
            return
        self._last_queue_notice[guild_id] = notice
        try:
            await cb(guild_id)
        except Exception as exc:
            logger.debug("on_plan_state_changed callback error: %s", exc)

    def _remember_expired_plan(self, plan: PugPlan) -> None:
        """Keep auto-closed plans briefly in memory so late fills still match their last slot."""
        if self.config.planner_fill_match_window_minutes <= 0 or not plan.slots:
            return
        bucket = self._recently_expired_plans.setdefault(plan.guild_id, [])
        bucket[:] = [p for p in bucket if p.plan_id != plan.plan_id]
        bucket.append(plan)

    def _prune_expired_plans(self, guild_id: int, now: float) -> list[PugPlan]:
        bucket = self._recently_expired_plans.get(guild_id)
        if not bucket:
            return []
        window_seconds = self.config.planner_fill_match_window_minutes * 60
        kept = [
            p
            for p in bucket
            if p.slots and (p.slots[-1].timestamp + window_seconds) >= now
        ]
        if kept:
            self._recently_expired_plans[guild_id] = kept
        else:
            self._recently_expired_plans.pop(guild_id, None)
        return kept

    def get_nearby_available_players(
        self,
        guild_id: int,
        *,
        now: float | None = None,
        exclude_ids: set[int] | frozenset[int] | None = None,
    ) -> NearbyAvailability | None:
        """Return poll players who selected availability within ±fill_match_window_minutes."""
        window_minutes = self.config.planner_fill_match_window_minutes
        if window_minutes <= 0:
            return None
        current = time.time() if now is None else now
        excluded = set(exclude_ids or ())

        plans = [
            *self.store.active_plans_for_guild(guild_id),
            *self._prune_expired_plans(guild_id, current),
        ]
        if not plans:
            return None

        tz = plans[0].tz
        matched_slots: list[int] = []
        matched_users: list[tuple[int, str]] = []
        seen_slots: set[int] = set()
        seen_users: set[int] = set()

        for plan in plans:
            slot_ts_list, uids = plan.nearby_available_players(
                current,
                window_minutes=window_minutes,
                exclude_ids=excluded | seen_users,
            )
            for ts in slot_ts_list:
                if ts not in seen_slots:
                    seen_slots.add(ts)
                    matched_slots.append(ts)
            for uid in uids:
                seen_users.add(uid)
                matched_users.append((uid, plan.format_user_label(uid)))

        if not matched_users:
            return None
        matched_slots.sort()
        return NearbyAvailability(
            slot_label=format_slot_time_list(matched_slots, tz),
            users=tuple(matched_users),
        )

    def record_direct_fill_pings(
        self,
        guild_id: int,
        user_ids: list[int] | tuple[int, ...],
        *,
        now: float | None = None,
    ) -> None:
        """Persist direct fill-pinged user IDs so each player is pinged at most once per poll."""
        if not user_ids:
            return
        current = time.time() if now is None else now
        for plan in self.store.active_plans_for_guild(guild_id):
            plan.record_direct_fill_pings(user_ids)
            self.store.save_plan(plan)
        for plan in self._prune_expired_plans(guild_id, current):
            plan.record_direct_fill_pings(user_ids)

    def get_queue_plan_notice(
        self, guild_id: int, *, now: float | None = None
    ) -> str | None:
        """Return a 1-line planned PUG / open poll notice for `#pugbot`'s queue embed."""
        current = time.time() if now is None else now
        plans = self.store.active_plans_for_guild(guild_id)
        if not plans:
            return None

        confirmed_candidates: list[tuple[int, PugPlan, int]] = []
        open_poll: PugPlan | None = None

        for plan in plans:
            open_slots = plan.open_slots(current)
            if not open_slots:
                continue
            if open_poll is None:
                open_poll = plan
            ann = plan.announced_slot()
            if ann is not None and plan.is_slot_open(ann.timestamp, current):
                confirmed_candidates.append((ann.timestamp, plan, len(ann.rsvp_ids)))

        if confirmed_candidates:
            confirmed_candidates.sort(key=lambda item: item[0])
            ts, plan, count = confirmed_candidates[0]
            canon = format_slot_canonical_time(ts, plan.tz)
            link = (
                f" · [Poll](https://discord.com/channels/{plan.guild_id}/{plan.channel_id}/{plan.message_id})"
                if plan.message_id is not None
                else ""
            )
            return (
                f"📅 **{canon} PUG confirmed** ({count}/{plan.max_players}) — "
                f"starts <t:{ts}:R> at <t:{ts}:t>{link}"
            )

        if open_poll is not None:
            link = (
                f" · [Vote](https://discord.com/channels/{open_poll.guild_id}/{open_poll.channel_id}/{open_poll.message_id})"
                if open_poll.message_id is not None
                else ""
            )
            return f"📅 **PUG time poll open** in <#{open_poll.channel_id}>{link}"

        return None

    # ------------------------------------------------------------------
    # Startup, Persistent Views, & Background Ticker
    # ------------------------------------------------------------------

    def register_persistent_views(self) -> int:
        """Register persistent PlanPollView instances for all saved active polls."""
        now = time.time()
        registered = 0
        for plan in self.store.active_plans():
            if plan.message_id is None:
                continue
            view = PlanPollView(self, plan, now=now)
            self.bot.add_view(view, message_id=plan.message_id)
            self._last_open_slots[plan.plan_id] = tuple(
                s.timestamp for s in plan.open_slots(now)
            )
            registered += 1
        if registered:
            logger.info("Registered %d persistent PUG planner view(s).", registered)
        return registered

    async def start(self) -> None:
        """Start the background scheduler ticker and clean up orphaned planned events."""
        if self._started:
            return
        self._started = True
        for guild in getattr(self.bot, "guilds", ()) or ():
            await self.cleanup_orphaned_events(guild)
        await self._prune_deleted_poll_messages()
        await self.run_tick()
        if self._ticker_task is None or self._ticker_task.done():
            self._ticker_task = asyncio.create_task(self._ticker_loop())

    def _clear_plan_caches(self, plan_id: str) -> None:
        self._messages.pop(plan_id, None)
        self._announcement_messages.pop(plan_id, None)
        self._announcement_last_key.pop(plan_id, None)
        self._fill_ping_messages.pop(plan_id, None)
        self._fill_ping_last_content.pop(plan_id, None)
        self._last_open_slots.pop(plan_id, None)
        self._event_cache.pop(plan_id, None)
        self._event_objects.pop(plan_id, None)

    async def _prune_deleted_poll_messages(self) -> None:
        """Close any persisted plans whose Discord poll message was deleted while offline."""
        changed_guilds: set[int] = set()
        for plan in list(self.store.active_plans()):
            if plan.message_id is None:
                continue
            guild, channel = self._resolve_guild_and_channel(plan)
            if guild is None or channel is None:
                continue
            try:
                msg = await channel.fetch_message(plan.message_id)
                self._messages[plan.plan_id] = msg
            except discord.NotFound:
                async with self._lock_for(plan.plan_id):
                    plan.closed = True
                    await self._delete_planned_event(guild, plan)
                    self.store.save_plan(plan)
                    self._clear_plan_caches(plan.plan_id)
                changed_guilds.add(guild.id)
            except discord.HTTPException:
                pass
        for gid in changed_guilds:
            await self._notify_plan_state_changed(gid)

    async def on_message_deleted(
        self, guild_id: int | None, message_id: int
    ) -> None:
        """Close a tracked poll immediately if its Discord message is deleted manually."""
        if guild_id is None:
            return
        for plan in list(self.store.active_plans_for_guild(guild_id)):
            if plan.message_id != message_id:
                continue
            guild = self.bot.get_guild(guild_id)
            async with self._lock_for(plan.plan_id):
                live_plan = self.store.get(plan.plan_id)
                if live_plan is None or live_plan.closed:
                    continue
                live_plan.closed = True
                if guild is not None:
                    await self._delete_planned_event(guild, live_plan)
                self.store.save_plan(live_plan)
                self._clear_plan_caches(live_plan.plan_id)
            await self._notify_plan_state_changed(guild_id)

    async def _find_blocking_active_plan(
        self, guild: discord.Guild, *, now: float
    ) -> PugPlan | None:
        """Return an active poll in `guild` that still has open slots, closing expired ones."""
        for plan in list(self.store.active_plans_for_guild(guild.id)):
            async with self._lock_for(plan.plan_id):
                live = self.store.get(plan.plan_id)
                if live is None or live.closed:
                    continue
                if live.open_slots(now):
                    return live
                live.closed = True
                self._remember_expired_plan(live)
                await self._delete_planned_event(guild, live)
                self.store.save_plan(live)
                _, old_channel = self._resolve_guild_and_channel(live)
                if old_channel is not None:
                    await self._refresh_poll_message_locked(
                        guild, old_channel, live, now=now
                    )
                self._clear_plan_caches(live.plan_id)
        return None

    @staticmethod
    def _format_active_poll_block_notice(plan: PugPlan) -> str:
        link = (
            f" ([Jump to poll](https://discord.com/channels/{plan.guild_id}/{plan.channel_id}/{plan.message_id}))"
            if plan.message_id is not None
            else ""
        )
        return (
            f"A PUG poll is already active in <#{plan.channel_id}>{link} — "
            "close it via **⚙️ Host** first to start a new one."
        )

    async def close(self) -> None:
        """Stop the background ticker cleanly while preserving persisted polls & events."""
        current = asyncio.current_task()
        if (
            self._ticker_task is not None
            and not self._ticker_task.done()
            and self._ticker_task is not current
        ):
            self._ticker_task.cancel()
        self._ticker_task = None
        for task in [
            *self._refresh_tasks.values(),
            *self._event_sync_tasks.values(),
        ]:
            if not task.done() and task is not current:
                task.cancel()
        self._refresh_tasks.clear()
        self._event_sync_tasks.clear()
        self._started = False

    async def _ticker_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(_TICK_INTERVAL_SECONDS)
                try:
                    await self.run_tick()
                except Exception:
                    logger.exception("Error during PUG planner tick")
        except asyncio.CancelledError:
            return

    async def run_tick(self, now: float | None = None) -> None:
        """Evaluate all active polls for passed slots, auto-announcements, reminders, and close."""
        current = time.time() if now is None else now
        for plan in list(self.store.active_plans()):
            async with self._lock_for(plan.plan_id):
                # Re-fetch in case closed while waiting on lock
                live_plan = self.store.get(plan.plan_id)
                if live_plan is None or live_plan.closed:
                    continue
                await self._tick_plan_locked(live_plan, current)

    async def _tick_plan_locked(self, plan: PugPlan, now: float) -> None:
        guild, channel = self._resolve_guild_and_channel(plan)
        if guild is None or channel is None:
            return

        dirty = False
        open_key = tuple(s.timestamp for s in plan.open_slots(now))
        prev_open_key = self._last_open_slots.get(plan.plan_id)
        if prev_open_key is not None and open_key != prev_open_key:
            dirty = True
        self._last_open_slots[plan.plan_id] = open_key

        decision = plan.evaluate_auto_announce(now)
        if decision is not None:
            slot_ts, reason = decision
            await self._announce_slot_locked(
                guild, channel, plan, slot_ts, reason=reason, now=now
            )
            dirty = True

        if plan.should_send_reminder(now):
            await self._send_reminder_locked(guild, channel, plan, now=now)
            dirty = True

        if plan.should_auto_close(now):
            plan.closed = True
            self._remember_expired_plan(plan)
            await self._delete_planned_event(guild, plan)
            self.store.save_plan(plan)
            dirty = True

        if dirty:
            await self._refresh_poll_message_locked(guild, channel, plan, now=now)
            if plan.closed:
                self._clear_plan_caches(plan.plan_id)
            if decision is not None or plan.closed:
                await self._notify_plan_state_changed(guild.id)

    # ------------------------------------------------------------------
    # Discord Lookup & Refresh Helpers
    # ------------------------------------------------------------------

    def _resolve_guild_and_channel(
        self, plan: PugPlan
    ) -> tuple[discord.Guild | None, discord.TextChannel | None]:
        guild = self.bot.get_guild(plan.guild_id)
        if guild is None:
            return None, None
        channel = guild.get_channel(plan.channel_id)
        if channel is None:
            return guild, None
        return guild, channel  # type: ignore[return-value]

    async def _get_poll_message(
        self, channel: discord.TextChannel, plan: PugPlan
    ) -> discord.Message | None:
        cached = self._messages.get(plan.plan_id)
        if cached is not None:
            return cached
        if plan.message_id is None:
            return None
        try:
            msg = await channel.fetch_message(plan.message_id)
        except discord.NotFound:
            return None
        except discord.HTTPException as exc:
            logger.warning(
                "Could not fetch poll message %s: %s", plan.message_id, exc
            )
            return None
        self._messages[plan.plan_id] = msg
        return msg

    async def _refresh_poll_message_locked(
        self,
        guild: discord.Guild,
        channel: discord.TextChannel,
        plan: PugPlan,
        *,
        now: float | None = None,
    ) -> None:
        msg = await self._get_poll_message(channel, plan)
        if msg is None:
            if plan.message_id is not None and not plan.closed:
                # Poll message was manually deleted in Discord; stop tracking cleanly
                logger.info(
                    "Poll message %s no longer exists; closing plan %s",
                    plan.message_id,
                    plan.plan_id,
                )
                plan.closed = True
                await self._delete_planned_event(guild, plan)
                self.store.save_plan(plan)
            return

        embed = build_plan_embed(
            plan,
            guild=guild,
            config=self.config,
            pug_channel_id=self.config.pug_channel_id,
            now=now,
        )
        view = PlanPollView(self, plan, now=now)
        try:
            await msg.edit(embed=embed, view=view)
        except discord.NotFound:
            plan.closed = True
            await self._delete_planned_event(guild, plan)
            self.store.save_plan(plan)
            self._messages.pop(plan.plan_id, None)
        except discord.HTTPException as exc:
            logger.warning("Failed to refresh poll %s: %s", plan.plan_id, exc)
            return

        await self._sync_announcement_message_locked(
            guild, channel, plan, now=now
        )
        await self._sync_fill_ping_message_locked(
            guild, channel, plan, now=now
        )

    async def _get_announcement_message(
        self, channel: discord.TextChannel, plan: PugPlan
    ) -> discord.Message | None:
        if plan.announcement_message_id is None:
            return None
        cached = self._announcement_messages.get(plan.plan_id)
        if cached is not None and getattr(cached, "id", None) == plan.announcement_message_id:
            return cached
        try:
            msg = await channel.fetch_message(plan.announcement_message_id)
        except discord.NotFound:
            plan.announcement_message_id = None
            self._announcement_messages.pop(plan.plan_id, None)
            self._announcement_last_key.pop(plan.plan_id, None)
            self.store.save_plan(plan)
            return None
        except discord.HTTPException as exc:
            logger.warning(
                "Could not fetch announcement message %s: %s",
                plan.announcement_message_id,
                exc,
            )
            return None
        self._announcement_messages[plan.plan_id] = msg
        return msg

    async def _sync_announcement_message_locked(
        self,
        guild: discord.Guild,
        channel: discord.TextChannel,
        plan: PugPlan,
        *,
        now: float | None = None,
    ) -> None:
        """Edit the confirmed-slot announcement message in place when its RSVPs change."""
        if plan.announcement_message_id is None or plan.announced_slot_ts is None:
            return
        slot = plan.get_slot(plan.announced_slot_ts)
        if slot is None:
            return
        key = (slot.timestamp, tuple(slot.rsvp_ids))
        if self._announcement_last_key.get(plan.plan_id) == key:
            return

        current = time.time() if now is None else now
        new_text = self._build_slot_announcement_text(
            guild,
            channel.id,
            plan,
            slot.timestamp,
            within_reminder=False,
            now=current,
        )
        msg = await self._get_announcement_message(channel, plan)
        if msg is None:
            return
        if getattr(msg, "content", None) == new_text:
            self._announcement_last_key[plan.plan_id] = key
            return
        try:
            await msg.edit(
                content=new_text,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            self._announcement_last_key[plan.plan_id] = key
        except discord.NotFound:
            plan.announcement_message_id = None
            self._announcement_messages.pop(plan.plan_id, None)
            self._announcement_last_key.pop(plan.plan_id, None)
            self.store.save_plan(plan)
        except discord.HTTPException as exc:
            logger.warning(
                "Failed to edit planner announcement message %s: %s",
                plan.announcement_message_id,
                exc,
            )

    async def _get_latest_fill_ping_message(
        self, channel: discord.TextChannel, plan: PugPlan
    ) -> discord.Message | None:
        if not plan.fill_ping_message_ids:
            return None
        mid = plan.fill_ping_message_ids[-1]
        for cached in self._fill_ping_messages.get(plan.plan_id, ()):
            if getattr(cached, "id", None) == mid:
                return cached
        try:
            msg = await channel.fetch_message(mid)
        except discord.NotFound:
            plan.fill_ping_message_ids = [
                m for m in plan.fill_ping_message_ids if m != mid
            ]
            self._fill_ping_last_content.pop(plan.plan_id, None)
            self.store.save_plan(plan)
            return None
        except discord.HTTPException as exc:
            logger.warning(
                "Could not fetch planner fill-ping message %s: %s", mid, exc
            )
            return None
        bucket = self._fill_ping_messages.setdefault(plan.plan_id, [])
        if all(getattr(m, "id", None) != mid for m in bucket):
            bucket.append(msg)
        return msg

    async def _sync_fill_ping_message_locked(
        self,
        guild: discord.Guild,
        channel: discord.TextChannel,
        plan: PugPlan,
        *,
        now: float | None = None,
    ) -> None:
        """Edit the active planner fill-ping message in place when RSVP counts change."""
        if not plan.fill_ping_message_ids:
            return
        current = time.time() if now is None else now
        target = (
            plan.get_slot(plan.fill_ping_target_ts)
            if plan.fill_ping_target_ts is not None
            else None
        )
        if target is None:
            target = plan.announced_slot() or plan.leading_open_slot(current)
        if target is None:
            return

        role = find_role_by_name(guild, plan.ping_role_name)
        close_others = (
            plan.close_open_slots(target.timestamp, max_deficit=2, now=current)
            if not plan.closed
            and target.timestamp not in plan.started_slot_ts
            and target.timestamp > current
            and len(target.rsvp_ids) < plan.max_players
            else []
        )
        new_text = self._format_fill_ping_message(
            plan, target, close_others, role=role, now=current
        )
        if self._fill_ping_last_content.get(plan.plan_id) == new_text:
            return

        msg = await self._get_latest_fill_ping_message(channel, plan)
        if msg is None:
            return
        if getattr(msg, "content", None) == new_text:
            self._fill_ping_last_content[plan.plan_id] = new_text
            return
        try:
            await msg.edit(
                content=new_text,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            self._fill_ping_last_content[plan.plan_id] = new_text
        except discord.NotFound:
            mid = getattr(msg, "id", None)
            if mid is not None:
                plan.fill_ping_message_ids = [
                    m for m in plan.fill_ping_message_ids if m != mid
                ]
                self._fill_ping_messages[plan.plan_id] = [
                    m
                    for m in self._fill_ping_messages.get(plan.plan_id, ())
                    if getattr(m, "id", None) != mid
                ]
                self.store.save_plan(plan)
            self._fill_ping_last_content.pop(plan.plan_id, None)
        except discord.HTTPException as exc:
            logger.warning(
                "Failed to edit planner fill-ping message %s: %s",
                getattr(msg, "id", "?"),
                exc,
            )

    def _pug_channel_mention(self, guild: discord.Guild, fallback_channel_id: int) -> str:
        ch_id = self.config.pug_channel_id or fallback_channel_id
        return f"<#{ch_id}>"

    # ------------------------------------------------------------------
    # Scheduled Events Lifecycle
    # ------------------------------------------------------------------

    async def _sync_planned_event(
        self,
        guild: discord.Guild,
        poll_channel: discord.TextChannel,
        plan: PugPlan,
        *,
        now: float | None = None,
    ) -> None:
        current = time.time() if now is None else now
        ann_slot = plan.announced_slot()
        if plan.closed or ann_slot is None:
            await self._delete_planned_event(guild, plan)
            return

        # Discord requires external scheduled events to start in the future
        if ann_slot.timestamp <= current + 30:
            return

        count = len(ann_slot.rsvp_ids)
        title = f"{PLANNED_EVENT_PREFIX} ({count}/{plan.max_players})"[:100]
        cached = self._event_cache.get(plan.plan_id)
        if (
            plan.scheduled_event_id is not None
            and cached == (title, ann_slot.timestamp)
        ):
            return

        canon = format_slot_canonical_time(ann_slot.timestamp, plan.tz)
        start_dt = datetime.fromtimestamp(ann_slot.timestamp, tz=timezone.utc)
        end_dt = start_dt + timedelta(hours=2)

        pug_ch = (
            guild.get_channel(self.config.pug_channel_id)
            if self.config.pug_channel_id
            else None
        )
        loc_channel = pug_ch or poll_channel
        location = f"#{getattr(loc_channel, 'name', 'pug')}"[:100]
        description = (
            f"Planned TF2 Highlander PUG — {canon} ({count}/{plan.max_players} players). "
            f"Sign up in #{poll_channel.name}."
        )

        if plan.scheduled_event_id is not None:
            try:
                existing = self._event_objects.get(plan.plan_id)
                if existing is None or existing.id != plan.scheduled_event_id:
                    existing = await guild.fetch_scheduled_event(
                        plan.scheduled_event_id
                    )
                updated = await existing.edit(
                    name=title,
                    description=description,
                    start_time=start_dt,
                    end_time=end_dt,
                    location=location,
                )
                self._event_objects[plan.plan_id] = updated or existing
                self._event_cache[plan.plan_id] = (title, ann_slot.timestamp)
                return
            except discord.NotFound:
                plan.scheduled_event_id = None
                self._event_cache.pop(plan.plan_id, None)
                self._event_objects.pop(plan.plan_id, None)
            except discord.Forbidden as exc:
                if getattr(exc, "code", None) == 180000:
                    plan.scheduled_event_id = None
                    self._event_cache.pop(plan.plan_id, None)
                    self._event_objects.pop(plan.plan_id, None)
                else:
                    logger.warning("Failed to update planned Discord event: %s", exc)
                    return
            except discord.HTTPException as exc:
                logger.warning("Failed to update planned Discord event: %s", exc)
                return

        try:
            event = await guild.create_scheduled_event(
                name=title,
                description=description,
                start_time=start_dt,
                end_time=end_dt,
                entity_type=discord.EntityType.external,
                privacy_level=discord.PrivacyLevel.guild_only,
                location=location,
            )
            plan.scheduled_event_id = event.id
            self._event_objects[plan.plan_id] = event
            self._event_cache[plan.plan_id] = (title, ann_slot.timestamp)
            self.store.save_plan(plan)
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.warning("Failed to create planned Discord event: %s", exc)

    async def _delete_planned_event(
        self, guild: discord.Guild, plan: PugPlan
    ) -> None:
        event_id = plan.scheduled_event_id
        if event_id is None:
            return
        plan.scheduled_event_id = None
        self._event_cache.pop(plan.plan_id, None)
        cached_ev = self._event_objects.pop(plan.plan_id, None)
        try:
            event = (
                cached_ev
                if cached_ev is not None and cached_ev.id == event_id
                else await guild.fetch_scheduled_event(event_id)
            )
            if event.status == discord.EventStatus.active:
                await event.end()
            else:
                await event.delete()
        except discord.NotFound:
            pass
        except discord.Forbidden as exc:
            if getattr(exc, "code", None) != 180000:
                logger.warning("Failed to remove planned Discord event: %s", exc)
        except discord.HTTPException as exc:
            logger.warning("Failed to remove planned Discord event: %s", exc)

    async def cleanup_orphaned_events(self, guild: discord.Guild | None) -> int:
        """Delete bot-created 'Planned Highlander PUG' events not tracked in plans.json."""
        if guild is None or self.bot.user is None:
            return 0
        tracked_ids = {
            p.scheduled_event_id
            for p in self.store.active_plans_for_guild(guild.id)
            if p.scheduled_event_id is not None
        }
        cleaned = 0
        try:
            events = await guild.fetch_scheduled_events()
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.debug(
                "Could not fetch scheduled events in %s: %s", guild.name, exc
            )
            return 0

        for ev in events:
            if ev.creator_id != self.bot.user.id:
                continue
            if not (ev.name or "").startswith(PLANNED_EVENT_PREFIX):
                continue
            if ev.id in tracked_ids:
                continue
            try:
                if ev.status == discord.EventStatus.active:
                    await ev.end()
                else:
                    await ev.delete()
                cleaned += 1
            except discord.HTTPException:
                pass
        if cleaned:
            logger.info("Cleaned up %d orphaned planned Discord event(s).", cleaned)
        return cleaned

    async def claim_planned_event_for_live(
        self, guild: discord.Guild | None, *, now: float | None = None
    ) -> discord.ScheduledEvent | None:
        """Hand ownership of a nearby Planned ScheduledEvent to LiveEventManager without deleting it."""
        if guild is None:
            return None
        current = time.time() if now is None else now
        candidates: list[tuple[float, PugPlan]] = []
        for plan in self.store.active_plans_for_guild(guild.id):
            if plan.scheduled_event_id is None or plan.announced_slot_ts is None:
                continue
            delta = abs(plan.announced_slot_ts - current)
            if delta <= _LIVE_HANDOFF_WINDOW_SECONDS:
                candidates.append((delta, plan))

        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0])

        claimed: discord.ScheduledEvent | None = None
        for _, plan in candidates:
            async with self._lock_for(plan.plan_id):
                ev_id = plan.scheduled_event_id
                if ev_id is None:
                    continue
                sync_task = self._event_sync_tasks.pop(plan.plan_id, None)
                if sync_task is not None and not sync_task.done():
                    sync_task.cancel()
                self._event_sync_dirty.pop(plan.plan_id, None)

                if claimed is None:
                    cached = self._event_objects.pop(plan.plan_id, None)
                    self._event_cache.pop(plan.plan_id, None)
                    plan.scheduled_event_id = None
                    self.store.save_plan(plan)
                    try:
                        ev = (
                            cached
                            if cached is not None and cached.id == ev_id
                            else await guild.fetch_scheduled_event(ev_id)
                        )
                        if ev.status in (
                            discord.EventStatus.scheduled,
                            discord.EventStatus.active,
                        ):
                            claimed = ev
                    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                        pass
                else:
                    await self._delete_planned_event(guild, plan)
                    self.store.save_plan(plan)

        return claimed

    def suppress_imminent_reminders(
        self, guild_id: int, *, now: float | None = None
    ) -> None:
        """Prevent T-15m reminders from firing while #pugbot is already in Ready-Up."""
        current = time.time() if now is None else now
        for plan in self.store.active_plans_for_guild(guild_id):
            if plan.announced_slot_ts is None:
                continue
            if abs(plan.announced_slot_ts - current) <= _EARLY_START_WINDOW_SECONDS:
                if plan.reminder_sent_for_ts != plan.announced_slot_ts:
                    plan.mark_reminder_sent()
                    self.store.save_plan(plan)

    async def on_pug_started(
        self, guild: discord.Guild | None, *, now: float | None = None
    ) -> None:
        """Mark nearby confirmed slot started (and auto-close if no later slots remain)."""
        if guild is None:
            return
        current = time.time() if now is None else now
        changed = False
        for plan in list(self.store.active_plans_for_guild(guild.id)):
            async with self._lock_for(plan.plan_id):
                live_plan = self.store.get(plan.plan_id)
                if (
                    live_plan is None
                    or live_plan.closed
                    or live_plan.announced_slot_ts is None
                ):
                    continue
                if (
                    abs(live_plan.announced_slot_ts - current)
                    > _EARLY_START_WINDOW_SECONDS
                ):
                    continue
                should_close = live_plan.mark_slot_started(
                    live_plan.announced_slot_ts, now=current
                )
                if should_close:
                    live_plan.closed = True
                    self._remember_expired_plan(live_plan)
                    await self._delete_planned_event(guild, live_plan)
                self.store.save_plan(live_plan)
                _, channel = self._resolve_guild_and_channel(live_plan)
                if channel is not None:
                    await self._refresh_poll_message_locked(
                        guild, channel, live_plan, now=current
                    )
                if live_plan.closed:
                    self._clear_plan_caches(live_plan.plan_id)
                changed = True

        if changed:
            await self._notify_plan_state_changed(guild.id)

    async def on_live_event_started(
        self, guild: discord.Guild | None, *, now: float | None = None
    ) -> None:
        """Hand off cleanly when LiveEventManager creates a live Highlander PUG event."""
        if guild is None:
            return
        current = time.time() if now is None else now
        for plan in list(self.store.active_plans_for_guild(guild.id)):
            async with self._lock_for(plan.plan_id):
                if (
                    plan.scheduled_event_id is None
                    or plan.announced_slot_ts is None
                ):
                    continue
                if abs(plan.announced_slot_ts - current) <= _LIVE_HANDOFF_WINDOW_SECONDS:
                    await self._delete_planned_event(guild, plan)
                    self.store.save_plan(plan)

    # ------------------------------------------------------------------
    # Announcements & Reminders
    # ------------------------------------------------------------------

    async def _send_reply_or_channel(
        self,
        channel: discord.TextChannel,
        plan: PugPlan,
        content: str,
        *,
        allowed_mentions: discord.AllowedMentions,
    ) -> discord.Message | None:
        poll_msg = await self._get_poll_message(channel, plan)
        try:
            if poll_msg is not None:
                return await poll_msg.reply(
                    content,
                    allowed_mentions=allowed_mentions,
                    mention_author=False,
                )
            return await channel.send(content, allowed_mentions=allowed_mentions)
        except discord.HTTPException as exc:
            logger.warning("Failed to send planner message: %s", exc)
            return None

    def _build_slot_announcement_text(
        self,
        guild: discord.Guild,
        channel_id: int,
        plan: PugPlan,
        slot_ts: int,
        *,
        within_reminder: bool,
        now: float,
    ) -> str:
        slot = plan.get_slot(slot_ts)
        count = len(slot.rsvp_ids) if slot else 0
        canon = format_slot_canonical_time(slot_ts, plan.tz)
        pug_link = self._pug_channel_mention(guild, channel_id)

        if within_reminder:
            mins_left = max(1, round((slot_ts - now) / 60))
            headline = (
                f"🟢 **{canon} PUG in {mins_left}m** ({count}/{plan.max_players}) — "
                f"starts <t:{slot_ts}:R> at <t:{slot_ts}:t>, join the queue in {pug_link} when you're ready."
            )
        else:
            headline = (
                f"🟢 **{canon} PUG confirmed** ({count}/{plan.max_players}) — "
                f"starts <t:{slot_ts}:R> at <t:{slot_ts}:t>, join the queue in {pug_link} when you're ready."
            )

        lines = [headline]
        if slot and slot.rsvp_ids:
            lines.append(
                " ".join(plan.format_user_label(uid) for uid in slot.rsvp_ids)
            )
        return "\n".join(lines)[:2000]

    def _get_queued_user_ids(self, guild_id: int) -> set[int]:
        cb = self.get_queued_user_ids
        if cb is None:
            return set()
        try:
            return set(cb(guild_id))
        except Exception as exc:
            logger.debug("get_queued_user_ids callback error: %s", exc)
            return set()

    @staticmethod
    def _allowed_mentions_for_users(
        user_ids: list[int] | tuple[int, ...],
        *,
        exclude_ids: set[int] | frozenset[int] = frozenset(),
    ) -> discord.AllowedMentions:
        real_ids = [
            discord.Object(id=uid)
            for uid in user_ids
            if uid > 0 and uid not in exclude_ids
        ][:100]
        return discord.AllowedMentions(
            users=real_ids if real_ids else False,
            roles=False,
            everyone=False,
        )

    async def _announce_slot_locked(
        self,
        guild: discord.Guild,
        channel: discord.TextChannel,
        plan: PugPlan,
        slot_ts: int,
        *,
        reason: str,
        now: float,
        actor_id: int | None = None,
    ) -> None:
        within_reminder = plan.set_announced_slot(slot_ts, reason=reason, now=now)
        text = self._build_slot_announcement_text(
            guild, channel.id, plan, slot_ts, within_reminder=within_reminder, now=now
        )
        ann_slot = plan.get_slot(slot_ts)
        rsvp_ids = list(ann_slot.rsvp_ids) if ann_slot is not None else []

        sent = await self._send_reply_or_channel(
            channel,
            plan,
            text,
            allowed_mentions=self._allowed_mentions_for_users(rsvp_ids),
        )
        if sent is not None:
            plan.announcement_message_id = sent.id
            self._announcement_messages[plan.plan_id] = sent
            if ann_slot is not None:
                self._announcement_last_key[plan.plan_id] = (
                    slot_ts,
                    tuple(ann_slot.rsvp_ids),
                )

        self.store.save_plan(plan)
        await self._sync_planned_event(guild, channel, plan, now=now)

    async def _send_reminder_locked(
        self,
        guild: discord.Guild,
        channel: discord.TextChannel,
        plan: PugPlan,
        *,
        now: float,
    ) -> None:
        ann_slot = plan.announced_slot()
        if ann_slot is None:
            return
        plan.mark_reminder_sent()
        self.store.save_plan(plan)

        slot_ts = ann_slot.timestamp
        canon = format_slot_canonical_time(slot_ts, plan.tz)
        pug_link = self._pug_channel_mention(guild, channel.id)

        mins_left = max(1, round((slot_ts - now) / 60))
        if mins_left < 60:
            rem_line = (
                f"⏰ **{canon} PUG in {mins_left}m** (<t:{slot_ts}:t>) — "
                f"join the queue in {pug_link} when you're ready."
            )
        else:
            rem_line = (
                f"⏰ **{canon} PUG reminder** — starts <t:{slot_ts}:R> at <t:{slot_ts}:t>, "
                f"join the queue in {pug_link} when you're ready."
            )
        queued_ids = self._get_queued_user_ids(guild.id)
        to_remind = [uid for uid in ann_slot.rsvp_ids if uid not in queued_ids]
        lines = [rem_line]
        if to_remind:
            lines.append(
                " ".join(plan.format_user_label(uid) for uid in to_remind)
            )

        await self._send_reply_or_channel(
            channel,
            plan,
            "\n".join(lines)[:2000],
            allowed_mentions=self._allowed_mentions_for_users(to_remind),
        )

    # ------------------------------------------------------------------
    # Slash Command & Interactive Handlers
    # ------------------------------------------------------------------

    async def open_setup_wizard(self, interaction: discord.Interaction) -> None:
        """Handle `/pug plan` by opening the ephemeral setup wizard."""
        if (
            interaction.guild is None
            or not isinstance(interaction.channel, discord.TextChannel)
            or not isinstance(interaction.user, discord.Member)
        ):
            await interaction.response.send_message(
                "Run `/pug plan` in a server text channel.", ephemeral=True
            )
            return

        if not self._is_pug_host_or_admin(interaction.user):
            await interaction.response.send_message(
                f"Only **{self.config.pug_host_role_name}** or Administrators can plan a PUG.",
                ephemeral=True,
            )
            return

        now = time.time()
        blocking = await self._find_blocking_active_plan(interaction.guild, now=now)
        if blocking is not None:
            await interaction.response.send_message(
                self._format_active_poll_block_notice(blocking),
                ephemeral=True,
            )
            return

        draft = PlanDraft.from_config(
            guild_id=interaction.guild.id,
            invoked_channel_id=interaction.channel.id,
            creator_id=interaction.user.id,
            config=self.config,
            now=now,
        )
        # Fall back to current channel if configured plan_channel_id isn't in this guild
        if interaction.guild.get_channel(draft.target_channel_id) is None:
            draft.target_channel_id = interaction.channel.id

        embed = build_plan_setup_embed(draft, interaction.guild, now=now)
        view = PlanSetupView(self, draft, interaction.guild, now=now)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    async def post_plan_from_draft(
        self, interaction: discord.Interaction, draft: PlanDraft
    ) -> None:
        """Publish a new RSVP poll from the ephemeral setup wizard."""
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            return
        if not self._is_pug_host_or_admin(interaction.user):
            await interaction.response.send_message(
                f"Only **{self.config.pug_host_role_name}** or Administrators can post polls.",
                ephemeral=True,
            )
            return

        now = time.time()
        try:
            future_ts, _ = draft.resolve_timestamps(now)
        except PlanError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return

        if not future_ts:
            await interaction.response.send_message(
                "❌ All selected times have already passed. Click Edit to set upcoming times.",
                ephemeral=True,
            )
            return

        target_channel = interaction.guild.get_channel(draft.target_channel_id)
        if not isinstance(target_channel, discord.TextChannel):
            await interaction.response.send_message(
                "❌ Could not access the target text channel.", ephemeral=True
            )
            return

        blocking = await self._find_blocking_active_plan(interaction.guild, now=now)
        if blocking is not None:
            await interaction.response.edit_message(
                content=self._format_active_poll_block_notice(blocking),
                embed=None,
                view=None,
            )
            return

        plan = PugPlan.create(
            guild_id=interaction.guild.id,
            channel_id=target_channel.id,
            creator_id=interaction.user.id,
            slot_timestamps=future_ts,
            title=draft.title,
            timezone_name=draft.timezone_name,
            max_players=draft.max_players,
            min_rsvps=draft.min_rsvps,
            confident_rsvps=draft.confident_rsvps,
            announce_before_minutes=draft.announce_before_minutes,
            reminder_before_minutes=draft.reminder_before_minutes,
            ping_role_name=draft.ping_role_name,
            now=now,
        )

        role = (
            find_role_by_name(interaction.guild, draft.ping_role_name)
            if draft.ping_role and draft.ping_role_name
            else None
        )
        prefix = f"{role.mention} " if role is not None else ""
        content = f"{prefix}{plan.title} tonight? Select times you're free"
        allowed = discord.AllowedMentions(
            roles=[role] if role is not None else False,
            users=False,
            everyone=False,
        )

        embed = build_plan_embed(
            plan,
            guild=interaction.guild,
            config=self.config,
            pug_channel_id=self.config.pug_channel_id,
            now=now,
        )
        view = PlanPollView(self, plan, now=now)

        try:
            sent = await target_channel.send(
                content=content,
                embed=embed,
                view=view,
                allowed_mentions=allowed,
            )
        except (discord.Forbidden, discord.HTTPException) as exc:
            await interaction.response.send_message(
                f"❌ Failed to post poll in {target_channel.mention}: {exc}",
                ephemeral=True,
            )
            return

        plan.message_id = sent.id
        self.store.save_plan(plan)
        self._messages[plan.plan_id] = sent
        self._last_open_slots[plan.plan_id] = tuple(s.timestamp for s in plan.open_slots(now))
        self.bot.add_view(view, message_id=sent.id)

        await interaction.response.edit_message(
            content=f"✅ Posted PUG planner poll in {target_channel.mention}! ([Jump to poll]({sent.jump_url}))",
            embed=None,
            view=None,
        )
        await self._notify_plan_state_changed(interaction.guild.id)

    async def _require_active_plan(
        self, interaction: discord.Interaction, plan_id: str
    ) -> tuple[discord.Guild, discord.TextChannel, PugPlan] | None:
        plan = self.store.get(plan_id)
        if plan is None or plan.closed:
            await interaction.response.send_message(
                "This PUG planner poll is closed.", ephemeral=True
            )
            return None
        guild = interaction.guild or self.bot.get_guild(plan.guild_id)
        if guild is None:
            await interaction.response.send_message(
                "Server unavailable.", ephemeral=True
            )
            return None
        channel = (
            interaction.channel
            if isinstance(interaction.channel, discord.TextChannel)
            else guild.get_channel(plan.channel_id)
        )
        if not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message(
                "Poll channel unavailable.", ephemeral=True
            )
            return None
        return guild, channel, plan

    async def _trigger_coalesced_poll_refresh(
        self,
        guild: discord.Guild,
        channel: discord.TextChannel,
        plan_id: str,
        *,
        sync_event: bool = False,
        await_leading_edge: bool = True,
    ) -> None:
        """Coalesce rapid RSVP poll edits so simultaneous clicks never hit 429s."""
        self._refresh_context[plan_id] = (guild, channel)
        self._refresh_dirty[plan_id] = True
        if sync_event:
            self._refresh_sync_event[plan_id] = True

        last = self._refresh_last_edit.get(plan_id, 0.0)
        can_run_now = last <= 0.0 or (time.monotonic() - last) >= self._refresh_min_interval

        leading_done: asyncio.Event | None = None
        existing = self._refresh_tasks.get(plan_id)
        started_new = existing is None or existing.done()
        if started_new:
            if can_run_now:
                leading_done = asyncio.Event()
            self._refresh_tasks[plan_id] = asyncio.create_task(
                self._poll_refresh_worker(plan_id, first_pass_done=leading_done)
            )

        if await_leading_edge and leading_done is not None:
            await leading_done.wait()

    async def _poll_refresh_worker(
        self,
        plan_id: str,
        *,
        first_pass_done: asyncio.Event | None = None,
    ) -> None:
        try:
            while True:
                if not self._refresh_dirty.get(plan_id, False):
                    return
                last = self._refresh_last_edit.get(plan_id, 0.0)
                elapsed = time.monotonic() - last
                if last > 0.0 and elapsed < self._refresh_min_interval:
                    if first_pass_done is not None:
                        first_pass_done.set()
                        first_pass_done = None
                    await asyncio.sleep(self._refresh_min_interval - elapsed)
                    continue

                self._refresh_dirty[plan_id] = False
                need_event_sync = self._refresh_sync_event.pop(plan_id, False)
                ctx = self._refresh_context.get(plan_id)
                if ctx is None:
                    return
                guild, channel = ctx
                live_plan = self.store.get(plan_id)
                if live_plan is None:
                    return

                async with self._io_lock_for(plan_id):
                    now = time.time()
                    await self._refresh_poll_message_locked(
                        guild, channel, live_plan, now=now
                    )
                    self._refresh_last_edit[plan_id] = time.monotonic()

                if need_event_sync and live_plan.announced_slot_ts is not None:
                    self._schedule_event_sync(guild, channel, plan_id)

                if first_pass_done is not None:
                    first_pass_done.set()
                    first_pass_done = None

                if need_event_sync and live_plan.announced_slot_ts is not None:
                    await self._notify_plan_state_changed(guild.id, force=False)

                if not self._refresh_dirty.get(plan_id, False):
                    return
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("Poll refresh worker error for plan %s", plan_id)
        finally:
            if first_pass_done is not None:
                first_pass_done.set()

    def _schedule_event_sync(
        self,
        guild: discord.Guild,
        channel: discord.TextChannel,
        plan_id: str,
    ) -> None:
        """Debounce Scheduled Event updates in the background so poll edits stay instant."""
        self._refresh_context[plan_id] = (guild, channel)
        self._event_sync_dirty[plan_id] = True
        existing = self._event_sync_tasks.get(plan_id)
        if existing is None or existing.done():
            self._event_sync_tasks[plan_id] = asyncio.create_task(
                self._event_sync_worker(plan_id)
            )

    async def _event_sync_worker(self, plan_id: str) -> None:
        try:
            while self._event_sync_dirty.pop(plan_id, False):
                if self._event_sync_debounce > 0:
                    await asyncio.sleep(self._event_sync_debounce)
                ctx = self._refresh_context.get(plan_id)
                live_plan = self.store.get(plan_id)
                if ctx is None or live_plan is None or live_plan.closed:
                    return
                guild, channel = ctx
                async with self._event_lock_for(plan_id):
                    await self._sync_planned_event(
                        guild, channel, live_plan, now=time.time()
                    )
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("Planned event sync worker error for plan %s", plan_id)

    async def _handle_rsvp_click(
        self,
        interaction: discord.Interaction,
        plan_id: str,
        mutator,
        *,
        refresh_on_error: bool = False,
    ) -> None:
        resolved = await self._require_active_plan(interaction, plan_id)
        if resolved is None:
            return
        guild, channel, plan = resolved

        error_msg: str | None = None
        claimed_announcement: tuple[int, bool] | None = None
        sync_event = False
        now = time.time()

        async with self._lock_for(plan_id):
            live_plan = self.store.get(plan_id)
            if live_plan is None or live_plan.closed:
                error_msg = "This PUG planner poll is closed."
            else:
                plan = live_plan
                try:
                    mutator(plan, interaction.user.id, now)
                except PlanError as exc:
                    error_msg = str(exc)
                else:
                    announce_decision = plan.evaluate_auto_announce(now)
                    if announce_decision is not None:
                        slot_ts, reason = announce_decision
                        within_reminder = plan.set_announced_slot(
                            slot_ts, reason=reason, now=now
                        )
                        claimed_announcement = (slot_ts, within_reminder)
                    else:
                        sync_event = plan.announced_slot_ts is not None
                    self.store.save_plan(plan)

        if error_msg is not None:
            await self._respond_ephemeral(
                interaction,
                error_msg,
                plan_id=plan_id,
                throttle_errors=True,
            )
            if refresh_on_error:
                await self._trigger_coalesced_poll_refresh(guild, channel, plan_id)
            return

        await self._ack_silent(interaction)
        if claimed_announcement is not None:
            slot_ts, within_reminder = claimed_announcement
            async with self._lock_for(plan_id):
                live_plan = self.store.get(plan_id) or plan
                text = self._build_slot_announcement_text(
                    guild,
                    channel.id,
                    live_plan,
                    slot_ts,
                    within_reminder=within_reminder,
                    now=now,
                )
                ann_slot = live_plan.get_slot(slot_ts)
                rsvp_ids = list(ann_slot.rsvp_ids) if ann_slot is not None else []
            sent = await self._send_reply_or_channel(
                channel,
                live_plan,
                text,
                allowed_mentions=self._allowed_mentions_for_users(rsvp_ids),
            )
            if sent is not None:
                async with self._lock_for(plan_id):
                    latest = self.store.get(plan_id) or live_plan
                    latest.announcement_message_id = sent.id
                    self._announcement_messages[plan_id] = sent
                    ann_slot = latest.get_slot(slot_ts)
                    if ann_slot is not None:
                        self._announcement_last_key[plan_id] = (
                            slot_ts,
                            tuple(ann_slot.rsvp_ids),
                        )
                    self.store.save_plan(latest)
            async with self._event_lock_for(plan_id):
                latest = self.store.get(plan_id) or live_plan
                await self._sync_planned_event(guild, channel, latest, now=now)
            async with self._io_lock_for(plan_id):
                latest = self.store.get(plan_id) or live_plan
                await self._refresh_poll_message_locked(
                    guild, channel, latest, now=now
                )
                self._refresh_last_edit[plan_id] = time.monotonic()
            await self._notify_plan_state_changed(guild.id)
            return

        await self._trigger_coalesced_poll_refresh(
            guild, channel, plan_id, sync_event=sync_event
        )

    async def handle_slot_toggle(
        self, interaction: discord.Interaction, plan_id: str, slot_ts: int
    ) -> None:
        await self._handle_rsvp_click(
            interaction,
            plan_id,
            lambda p, uid, ts: p.toggle_rsvp(uid, slot_ts, now=ts),
            refresh_on_error=True,
        )

    async def handle_any_time(
        self, interaction: discord.Interaction, plan_id: str
    ) -> None:
        await self._handle_rsvp_click(
            interaction,
            plan_id,
            lambda p, uid, ts: p.toggle_any_time(uid, now=ts),
            refresh_on_error=True,
        )

    async def handle_clear_rsvps(
        self, interaction: discord.Interaction, plan_id: str
    ) -> None:
        await self._handle_rsvp_click(
            interaction,
            plan_id,
            lambda p, uid, ts: p.clear_rsvps(uid, now=ts),
            refresh_on_error=False,
        )

    async def handle_cant_play(
        self, interaction: discord.Interaction, plan_id: str
    ) -> None:
        await self.handle_clear_rsvps(interaction, plan_id)

    async def _post_rsvp_update_locked(
        self,
        guild: discord.Guild,
        channel: discord.TextChannel,
        plan: PugPlan,
        *,
        now: float,
    ) -> None:
        decision = plan.evaluate_auto_announce(now)
        if decision is not None:
            slot_ts, reason = decision
            await self._announce_slot_locked(
                guild, channel, plan, slot_ts, reason=reason, now=now
            )
        elif plan.announced_slot_ts is not None:
            await self._sync_planned_event(guild, channel, plan, now=now)

        await self._refresh_poll_message_locked(guild, channel, plan, now=now)

    @staticmethod
    def _format_fill_ping_message(
        plan: PugPlan,
        target,
        close_others: list,
        *,
        role: discord.Role | None,
        now: float | None = None,
    ) -> str:
        prefix = f"{role.mention} " if role is not None else ""
        canon = format_slot_canonical_time(target.timestamp, plan.tz)
        count = len(target.rsvp_ids)

        if target.timestamp in plan.started_slot_ts:
            return f"{prefix}✅ **{canon}** PUG started ({count}/{plan.max_players})"[:2000]
        if count >= plan.max_players:
            return (
                f"{prefix}✅ **{canon}** PUG full ({count}/{plan.max_players}) — "
                f"starts <t:{target.timestamp}:R> at <t:{target.timestamp}:t>"
            )[:2000]
        if plan.closed or (now is not None and target.timestamp <= now):
            return f"{prefix}**{canon}** PUG poll closed ({count}/{plan.max_players})"[:2000]

        target_below_min = count < plan.min_rsvps

        if target_below_min:
            needed = plan.min_rsvps - count
            headline = (
                f"{prefix}**{needed} more** to confirm **{canon}** PUG "
                f"({count}/{plan.min_rsvps}) — starts <t:{target.timestamp}:R> at <t:{target.timestamp}:t>"
            )
        else:
            needed = plan.max_players - count
            headline = (
                f"{prefix}**{needed} more** to fill **{canon}** PUG "
                f"({count}/{plan.max_players}) — starts <t:{target.timestamp}:R> at <t:{target.timestamp}:t>"
            )

        if not close_others:
            return headline[:2000]

        runner_parts: list[str] = []
        for slot in close_others:
            s_canon = format_slot_canonical_time(slot.timestamp, plan.tz)
            s_count = len(slot.rsvp_ids)
            if s_count < plan.min_rsvps:
                s_need = plan.min_rsvps - s_count
                need_txt = (
                    f"{s_need} more"
                    if target_below_min
                    else f"{s_need} more to confirm"
                )
                runner_parts.append(
                    f"**{s_canon}** ({s_count}/{plan.min_rsvps}, {need_txt} · <t:{slot.timestamp}:t>)"
                )
            else:
                s_need = plan.max_players - s_count
                need_txt = (
                    f"{s_need} more to fill"
                    if target_below_min
                    else f"{s_need} more"
                )
                runner_parts.append(
                    f"**{s_canon}** ({s_count}/{plan.max_players}, {need_txt} · <t:{slot.timestamp}:t>)"
                )

        return f"{headline}\nAlso close: {' • '.join(runner_parts)}"[:2000]

    async def _delete_previous_fill_pings(
        self,
        channel: discord.TextChannel,
        cached_msgs: list[discord.Message],
        message_ids: list[int],
        *,
        exclude_id: int | None = None,
    ) -> list[int]:
        """Delete previous planner fill-ping messages; return IDs that failed transiently."""
        by_id: dict[int, discord.Message] = {
            m.id: m for m in cached_msgs if getattr(m, "id", None) is not None
        }
        ordered_ids = list(dict.fromkeys([*message_ids, *by_id.keys()]))
        remaining: list[int] = []

        for mid in ordered_ids:
            if exclude_id is not None and mid == exclude_id:
                continue
            target = by_id.get(mid)
            try:
                if target is not None:
                    await target.delete()
                elif hasattr(channel, "get_partial_message"):
                    await channel.get_partial_message(mid).delete()
                else:
                    fetched = await channel.fetch_message(mid)
                    await fetched.delete()
            except discord.NotFound:
                continue
            except (discord.Forbidden, discord.HTTPException) as exc:
                logger.warning(
                    "Failed to delete previous planner fill-ping message %s: %s",
                    mid,
                    exc,
                )
                remaining.append(mid)
        return remaining

    async def handle_call_for_fills(
        self, interaction: discord.Interaction, plan_id: str
    ) -> None:
        if not isinstance(interaction.user, discord.Member):
            return
        if not self._is_pug_host_or_admin(interaction.user):
            await interaction.response.send_message(
                f"Only **{self.config.pug_host_role_name}** or Administrators can ping for fills.",
                ephemeral=True,
            )
            return

        resolved = await self._require_active_plan(interaction, plan_id)
        if resolved is None:
            return
        guild, channel, plan = resolved

        error_msg: str | None = None
        msg_text = ""
        target_ts: int | None = None
        role: discord.Role | None = None
        old_fill_ids: list[int] = []
        old_fill_msgs: list[discord.Message] = []
        warn_missing_role = False

        async with self._lock_for(plan_id):
            now = time.time()
            cooldown_rem = self.fill_ping_cooldown_remaining(guild.id, now=now)
            if cooldown_rem > 0:
                mins, secs = divmod(cooldown_rem, 60)
                wait_txt = f"{mins}m {secs}s" if mins else f"{secs}s"
                error_msg = (
                    f"⏳ Ping for Fills is on cooldown — try again in **{wait_txt}**."
                )
            else:
                target = plan.announced_slot()
                if target is None or not plan.is_slot_open(target.timestamp, now):
                    target = plan.leading_open_slot(now)

                if target is None:
                    error_msg = "No players signed up yet."
                elif len(target.rsvp_ids) >= plan.max_players:
                    count = len(target.rsvp_ids)
                    error_msg = (
                        f"Already at **{count}/{plan.max_players}** players — no fills needed."
                    )
                else:
                    role = find_role_by_name(guild, plan.ping_role_name)
                    target_ts = target.timestamp
                    close_others = plan.close_open_slots(
                        target.timestamp, max_deficit=2, now=now
                    )
                    msg_text = self._format_fill_ping_message(
                        plan, target, close_others, role=role, now=now
                    )
                    old_fill_ids = list(plan.fill_ping_message_ids)
                    old_fill_msgs = list(self._fill_ping_messages.get(plan_id, ()))
                    warn_missing_role = role is None and bool(plan.ping_role_name)
                    self.record_fill_ping(guild.id, plan=plan, now=now)
                    self.store.save_plan(plan)

        if error_msg is not None:
            await interaction.response.send_message(error_msg, ephemeral=True)
            return

        sent = await self._send_reply_or_channel(
            channel,
            plan,
            msg_text,
            allowed_mentions=discord.AllowedMentions(
                roles=[role] if role is not None else False,
                users=False,
                everyone=False,
            ),
        )

        if sent is not None:
            remaining_old_ids = await self._delete_previous_fill_pings(
                channel,
                old_fill_msgs,
                old_fill_ids,
                exclude_id=sent.id,
            )
            remaining_old_msgs = [
                m for m in old_fill_msgs if getattr(m, "id", None) in remaining_old_ids
            ]
            async with self._lock_for(plan_id):
                live_plan = self.store.get(plan_id) or plan
                live_plan.fill_ping_message_ids = [*remaining_old_ids, sent.id]
                live_plan.fill_ping_target_ts = target_ts
                self._fill_ping_messages[plan_id] = [*remaining_old_msgs, sent]
                self._fill_ping_last_content[plan_id] = msg_text
                self.store.save_plan(live_plan)

        if warn_missing_role:
            await interaction.response.send_message(
                f"⚠️ Sent without role ping (role @{plan.ping_role_name} not found).",
                ephemeral=True,
            )
            return
        await self._ack_silent(interaction)

    @staticmethod
    def _format_host_panel_content(
        plan: PugPlan, *, note: str | None = None
    ) -> str:
        ann = plan.announced_slot()
        status = (
            f"Confirmed: **{format_slot_canonical_time(ann.timestamp, plan.tz)}** (<t:{ann.timestamp}:t>)"
            if ann is not None
            else "No confirmed time yet."
        )
        hint = "Picking a time below immediately announces it, pings its players, and creates the Scheduled Event."
        base = f"⚙️ **Host Controls**\n{status}\n{hint}"
        return f"{base}\n*{note}*" if note else base

    @staticmethod
    async def _update_host_panel(
        interaction: discord.Interaction,
        content: str,
        *,
        view: discord.ui.View | None = None,
    ) -> None:
        try:
            await interaction.edit_original_response(content=content, view=view)
        except (discord.NotFound, discord.HTTPException):
            pass

    async def handle_host_panel(
        self, interaction: discord.Interaction, plan_id: str
    ) -> None:
        if not isinstance(interaction.user, discord.Member):
            return
        if not self._is_pug_host_or_admin(interaction.user):
            await interaction.response.send_message(
                f"Only **{self.config.pug_host_role_name}** or Administrators can open Host Controls.",
                ephemeral=True,
            )
            return
        resolved = await self._require_active_plan(interaction, plan_id)
        if resolved is None:
            return
        _, _, plan = resolved
        view = PlanHostControlView(self, plan)
        await interaction.response.send_message(
            self._format_host_panel_content(plan),
            view=view,
            ephemeral=True,
        )

    async def handle_host_select_time(
        self, interaction: discord.Interaction, plan_id: str, slot_ts: int | None
    ) -> None:
        if not isinstance(interaction.user, discord.Member):
            return
        if not self._is_pug_host_or_admin(interaction.user):
            await interaction.response.send_message(
                "Host/Admin permissions required.", ephemeral=True
            )
            return
        resolved = await self._require_active_plan(interaction, plan_id)
        if resolved is None:
            return
        guild, channel, plan = resolved
        await self._ack_silent(interaction)

        async with self._lock_for(plan_id):
            now = time.time()
            if slot_ts is None:
                plan.set_announced_slot(None, now=now)
                plan.announcement_message_id = None
                self._announcement_messages.pop(plan.plan_id, None)
                self._announcement_last_key.pop(plan.plan_id, None)
                await self._delete_planned_event(guild, plan)
                self.store.save_plan(plan)
                await self._refresh_poll_message_locked(guild, channel, plan, now=now)
                note = "Cleared target time."
            else:
                if not plan.is_slot_open(slot_ts, now=now):
                    await self._update_host_panel(
                        interaction,
                        self._format_host_panel_content(
                            plan, note="That time slot has already passed."
                        ),
                        view=PlanHostControlView(self, plan, now=now),
                    )
                    return
                await self._announce_slot_locked(
                    guild,
                    channel,
                    plan,
                    slot_ts,
                    reason="host",
                    now=now,
                    actor_id=interaction.user.id,
                )
                await self._refresh_poll_message_locked(guild, channel, plan, now=now)
                canon = format_slot_canonical_time(slot_ts, plan.tz)
                note = f"Announced {canon}."

        await self._update_host_panel(
            interaction,
            self._format_host_panel_content(plan, note=note),
            view=PlanHostControlView(self, plan, now=now),
        )
        await self._notify_plan_state_changed(guild.id)

    async def handle_host_manual_reminder(
        self, interaction: discord.Interaction, plan_id: str
    ) -> None:
        if not isinstance(interaction.user, discord.Member):
            return
        if not self._is_pug_host_or_admin(interaction.user):
            await interaction.response.send_message(
                "Host/Admin permissions required.", ephemeral=True
            )
            return
        resolved = await self._require_active_plan(interaction, plan_id)
        if resolved is None:
            return
        guild, channel, plan = resolved
        await self._ack_silent(interaction)

        now = time.time()
        async with self._lock_for(plan_id):
            if plan.announced_slot() is None:
                await self._update_host_panel(
                    interaction,
                    self._format_host_panel_content(
                        plan, note="No target time set yet."
                    ),
                    view=PlanHostControlView(self, plan, now=now),
                )
                return
            await self._send_reminder_locked(guild, channel, plan, now=now)

        await self._update_host_panel(
            interaction,
            self._format_host_panel_content(plan, note="Reminder sent."),
            view=PlanHostControlView(self, plan, now=now),
        )

    async def handle_host_close(
        self, interaction: discord.Interaction, plan_id: str
    ) -> None:
        if not isinstance(interaction.user, discord.Member):
            return
        if not self._is_pug_host_or_admin(interaction.user):
            await interaction.response.send_message(
                "Host/Admin permissions required.", ephemeral=True
            )
            return
        resolved = await self._require_active_plan(interaction, plan_id)
        if resolved is None:
            return
        guild, channel, plan = resolved
        await self._ack_silent(interaction)

        async with self._lock_for(plan_id):
            now = time.time()
            plan.closed = True
            await self._delete_planned_event(guild, plan)
            self.store.save_plan(plan)
            await self._refresh_poll_message_locked(guild, channel, plan, now=now)
            self._clear_plan_caches(plan.plan_id)

        await self._update_host_panel(interaction, "🔒 Poll closed.", view=None)
        await self._notify_plan_state_changed(guild.id)

    async def handle_host_sim_fill(
        self, interaction: discord.Interaction, plan_id: str, *, mode: str
    ) -> None:
        if not isinstance(interaction.user, discord.Member):
            return
        if not self._is_pug_host_or_admin(interaction.user) or not self.config.dev_mode:
            await interaction.response.send_message(
                "Simulated players require `dev_mode = true` and Host/Admin permissions.",
                ephemeral=True,
            )
            return
        resolved = await self._require_active_plan(interaction, plan_id)
        if resolved is None:
            return
        guild, channel, plan = resolved
        await self._ack_silent(interaction)

        async with self._lock_for(plan_id):
            now = time.time()
            target = plan.announced_slot()
            if target is None or target.timestamp <= now:
                open_slots = plan.open_slots(now)
                if not open_slots:
                    await self._update_host_panel(
                        interaction,
                        self._format_host_panel_content(
                            plan, note="No open time slots remain."
                        ),
                        view=PlanHostControlView(self, plan, now=now),
                    )
                    return
                target = plan.leading_open_slot(now) or open_slots[0]

            if mode == "one":
                to_add = 1
            else:
                to_add = max(1, plan.confident_rsvps - len(target.rsvp_ids))

            added = plan.add_sim_rsvps(target.timestamp, to_add, now=now)
            self.store.save_plan(plan)
            await self._post_rsvp_update_locked(guild, channel, plan, now=now)
            canon = format_slot_canonical_time(target.timestamp, plan.tz)

        await self._update_host_panel(
            interaction,
            self._format_host_panel_content(
                plan, note=f"Added {len(added)} simulated player(s) to {canon}."
            ),
            view=PlanHostControlView(self, plan, now=now),
        )
        await self._notify_plan_state_changed(guild.id)
