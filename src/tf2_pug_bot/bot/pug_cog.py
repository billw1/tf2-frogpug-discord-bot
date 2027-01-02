"""Discord Cog orchestrating the TF2 Highlander PUG lifecycle, timers, RCON, and VC."""

from __future__ import annotations

import asyncio
import io
import logging
import random
import time
from dataclasses import dataclass, field
from datetime import datetime

import discord
from discord import app_commands
from discord.ext import commands

from tf2_pug_bot.bot.embeds import (
    build_finished_embed,
    build_pug_embed,
    build_pug_embeds,
    format_multiplier_tag,
    resolve_class_emojis,
)
from tf2_pug_bot.bot.events import LiveEventManager
from tf2_pug_bot.bot.map_cards import (
    MapThumbnailStore,
    render_map_vote_grid_strips,
    render_map_vote_result_banner,
)
from tf2_pug_bot.bot.planner_manager import PlanManager
from tf2_pug_bot.bot.planner_ui import PLAN_EMBED_TITLE_PREFIX, find_role_by_name
from tf2_pug_bot.bot.views import (
    MapVoteGridLayoutView,
    QueueNudgeView,
    build_view_for_phase,
)
from tf2_pug_bot.bot.voice import (
    format_vc_status,
    move_teams_to_vc,
    return_players_to_lobby,
    set_lobby_vc_status,
)
from tf2_pug_bot.config import BotConfig
from tf2_pug_bot.pug.engine import PugError, PugSession
from tf2_pug_bot.pug.history import PugHistoryStore
from tf2_pug_bot.pug.planner import PugPlanStore
from tf2_pug_bot.pug.models import (
    DraftOrder,
    Player,
    PugMode,
    PugPhase,
    ServerInfo,
    TF2Class,
    parse_class_ban_role,
)
from tf2_pug_bot.serveme.client import (
    ServemeAPIError,
    ServemeClient,
    remaining_minutes,
)
from tf2_pug_bot.serveme.log_listener import (
    SrcdsLogListener,
    classify_match_start_event,
    is_diagnostic_log_event,
)
from tf2_pug_bot.serveme.logstf import LogsTfClient
from tf2_pug_bot.serveme.rcon import RconError, SourceRconClient

logger = logging.getLogger(__name__)

_ACTIVE_EMBED_PREFIXES: tuple[str, ...] = (
    "Highlander PUG",
    "Next Highlander PUG",
    "TF2 Highlander PUG Queue",
    "Ready Up",
    "Ready-Up!",
    "Mode Vote",
    "Vote: Restricted",
    "Captains (",
    "Captain Volunteer",
    "Captain Class Pick",
    "Captains: Pick Your Class",
    "Draft —",
    "Highlander Draft",
    "Map Vote",
    "Starting Server",
    "Setting Up TF2 Server",
    "Live —",
    "PUG Live!",
    "PUG Cancelled",
)


_PING_PREFIXES: tuple[str, ...] = ("🔔", "👑", "⏱️", "🔵", "🔴", "Still in queue?", "👋")

_PUG_TARGET_CHOICES: list[app_commands.Choice[str]] = [
    app_commands.Choice(name="Current PUG", value="live"),
    app_commands.Choice(name="Next Queue", value="queue"),
]


def is_player_queue_immune(member: discord.Member, config: BotConfig) -> bool:
    """Return True if a queued member is immune to idle expiry.

    Immune while ANY of the following holds:
    - Discord status is green Online (not Idle, DND, or Offline/Invisible).
    - Connected to the configured Lobby voice channel.
    - Currently playing Team Fortress 2.
    """
    if getattr(member, "status", None) == discord.Status.online:
        return True
    if (
        config.lobby_voice_channel_id is not None
        and member.voice is not None
        and member.voice.channel is not None
        and member.voice.channel.id == config.lobby_voice_channel_id
    ):
        return True
    for activity in getattr(member, "activities", ()) or ():
        name = getattr(activity, "name", None)
        if isinstance(name, str) and name.strip().lower() == "team fortress 2":
            return True
    return False


def _has_planner_component(msg: discord.Message) -> bool:
    for row in getattr(msg, "components", ()) or ():
        for child in getattr(row, "children", ()) or ():
            cid = getattr(child, "custom_id", None)
            if isinstance(cid, str) and cid.startswith("pug_plan:"):
                return True
    return False


def is_stale_pug_message(msg: discord.Message, bot_user_id: int) -> bool:
    """Return True if `msg` is a stale active/cancelled PUG or ping message (never a finished archive)."""
    if msg.author.id != bot_user_id:
        return False
    content = msg.content or ""
    if "Select times you're free" in content or _has_planner_component(msg):
        return False
    if not msg.embeds:
        return (
            bool(msg.components)
            or content.startswith(_PING_PREFIXES)
            or "**your turn**" in content
            or "above if you want to play!" in content
        )
    title = msg.embeds[0].title or ""
    if title.startswith(("🏁 Finished", "🏁 PUG Finished", PLAN_EMBED_TITLE_PREFIX)):
        return False
    if msg.components:
        return True
    return title.startswith(_ACTIVE_EMBED_PREFIXES)


def member_to_player(member: discord.Member, config: BotConfig) -> Player:
    """Convert a Discord guild member and their roles into a PUG Player."""
    is_tadpole = False
    is_experienced = False
    is_captain_banned = False
    banned: set[TF2Class] = set()

    tadpole_target = config.tadpole_role_name.strip().lower()
    experienced_target = config.experienced_role_name.strip().lower()
    captain_banned_target = config.captain_banned_role_name.strip().lower()

    for role in member.roles:
        role_lower = role.name.strip().lower()
        if tadpole_target and role_lower == tadpole_target:
            is_tadpole = True
        if experienced_target and role_lower == experienced_target:
            is_experienced = True
        if captain_banned_target and role_lower == captain_banned_target:
            is_captain_banned = True
        ban_cls = parse_class_ban_role(role.name, config.class_ban_role_prefix)
        if ban_cls is not None:
            banned.add(ban_cls)

    return Player(
        user_id=member.id,
        display_name=member.display_name,
        is_tadpole=is_tadpole,
        is_experienced=is_experienced,
        banned_classes=frozenset(banned),
        is_captain_banned=is_captain_banned,
    )


@dataclass
class _PhaseIOPlan:
    phase: PugPhase
    phase_seq: int
    status_note: str | None = None
    ping: str | None = None
    draft_prompts: list[tuple[tuple, int | None, str]] | None = None
    should_book: bool = False
    should_drive_sim: bool = False


@dataclass
class _QueueFillPing:
    message: discord.Message
    queue_channel_id: int
    role_prefix: str
    mentions_line: str | None = None
    last_content: str = ""


@dataclass
class ChannelPugState:
    session: PugSession
    message: discord.Message | None = None
    ping_message: discord.Message | None = None
    stale_ping_messages: list[discord.Message] = field(default_factory=list)
    fill_pings: list[_QueueFillPing] = field(default_factory=list)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    io_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    timer_task: asyncio.Task[None] | None = None
    monitor_task: asyncio.Task[None] | None = None
    refresh_task: asyncio.Task[None] | None = None
    refresh_wakeup: asyncio.Event = field(default_factory=asyncio.Event)
    refresh_dirty: bool = False
    refresh_urgent: bool = False
    refresh_keep_view: bool = True
    refresh_status_note: str | None = None
    refresh_has_status_note: bool = False
    last_edit_monotonic: float = 0.0
    phase_seq: int = 0
    deadline_ts: int | None = None
    phase_total_seconds: int | None = None
    captain_override_unlocked: bool = False
    reused_server: bool = False
    view_phase: PugPhase | None = None
    current_view: discord.ui.View | discord.ui.LayoutView | None = None
    message_is_v2: bool = False
    message_has_attachments: bool = False
    v2_grid_filenames: list[str] = field(default_factory=list)
    result_banner_attached: bool = False
    queue_last_active: dict[int, float] = field(default_factory=dict)
    queue_nudge_deadlines: dict[int, int] = field(default_factory=dict)
    pending_expired_names: list[str] = field(default_factory=list)
    draft_pick_deadline: int | None = None
    draft_pick_index_for_timer: int | None = None
    draft_class_uids: dict[str, int] = field(default_factory=dict)
    draft_class_deadlines: dict[str, int] = field(default_factory=dict)
    draft_class_override_unlocked: dict[str, bool] = field(default_factory=dict)
    draft_notified_keys: set[tuple] = field(default_factory=set)


class PugCog(commands.Cog):
    """Slash commands and interactive state orchestration for Highlander PUGs."""

    pug_group = app_commands.Group(
        name="pug", description="TF2 Highlander PUG commands"
    )

    def __init__(
        self,
        bot: commands.Bot,
        config: BotConfig,
        serveme: ServemeClient,
        rcon: SourceRconClient,
        history: PugHistoryStore,
        logstf: LogsTfClient | None = None,
        planner: PlanManager | None = None,
        log_listener: SrcdsLogListener | None = None,
    ) -> None:
        self.bot = bot
        self.config = config
        self.serveme = serveme
        self.rcon = rcon
        self.history = history
        self.logstf = logstf or LogsTfClient()
        self.planner = planner or PlanManager(
            bot, config, PugPlanStore(config.plans_file)
        )
        self.planner.on_plan_state_changed = self._refresh_guild_queue_embeds
        self.planner.get_queued_user_ids = self._get_guild_queued_user_ids
        if log_listener is not None:
            self.log_listener: SrcdsLogListener | None = log_listener
        elif (
            config.rcon_log_host
            and config.rcon_log_port > 0
            and config.vc_move_mode in {"log_only", "match_start"}
        ):
            self.log_listener = SrcdsLogListener(port=config.rcon_log_port)
        else:
            self.log_listener = None
        self._live_monitor_initial_delay: float = 15.0
        self.map_thumbnails = MapThumbnailStore(
            thumbnails_dir=config.map_thumbnails_dir,
            cache_dir=config.map_thumbnail_cache_dir,
            url_map=config.map_thumbnails,
        )
        self.channels: dict[int, ChannelPugState] = {}
        self.live_matches: dict[int, ChannelPugState] = {}
        self.active_servers: dict[int, ServerInfo] = {}
        self.match_counters: dict[int, int] = {}
        self._last_vc_status: dict[int, str | None] = {}
        self.live_events = LiveEventManager(config)
        self.auto_reopen_channels: set[int] = set()
        if config.pug_channel_id is not None:
            self.auto_reopen_channels.add(config.pug_channel_id)
        # Coalescing & rate-limit protection intervals (staying safely below Discord's
        # 5 edits / 5s per-message bucket and stricter VC/event update limits)
        self._refresh_min_interval: float = 1.25
        self._map_vote_refresh_interval: float = 1.75
        self._presence_min_interval: float = 5.0
        self._error_notice_cooldown: float = 4.0
        self._reuse_extend_threshold_minutes: int = 60
        self._reuse_min_minutes: int = 45
        self._live_extend_threshold_minutes: int = 25
        self._extend_retry_cooldown: float = 300.0
        self._error_notice_timestamps: dict[tuple[int, int, str], float] = {}
        self._presence_tasks: dict[int, asyncio.Task[None]] = {}
        self._presence_dirty: dict[int, bool] = {}
        self._presence_urgent: dict[int, bool] = {}
        self._presence_wakeups: dict[int, asyncio.Event] = {}
        self._presence_last_sync: dict[int, float] = {}
        self._presence_channels: dict[int, discord.TextChannel] = {}
        self._presence_fallbacks: dict[int, PugSession | None] = {}
        self._lobby_reminder_delay: float = 15.0
        self._lobby_reminder_cooldown: float = 3600.0
        self._lobby_reminder_tasks: dict[tuple[int, int], asyncio.Task[None]] = {}
        self._lobby_reminder_last_sent: dict[tuple[int, int], float] = {}
        self._lobby_reminder_users: dict[int, list[int]] = {}
        self._lobby_reminder_messages: dict[int, discord.Message] = {}
        self._lobby_reminder_locks: dict[int, asyncio.Lock] = {}
        self._stale_messages: dict[int, list[discord.Message]] = {}

    def _active_pug_is_live(self, channel_id: int) -> bool:
        active = self.live_matches.get(channel_id)
        return active is not None and active.session.phase == PugPhase.LIVE

    def _channel_presence_sessions(
        self,
        channel_id: int,
        *,
        fallback_session: PugSession | None = None,
    ) -> tuple[PugSession | None, PugSession | None]:
        """Return (primary_session, next_queue_session) for VC status & Scheduled Events."""
        live = self.live_matches.get(channel_id)
        queue = self.channels.get(channel_id)
        if live is not None and live.session.phase != PugPhase.CANCELLED:
            next_q = (
                queue.session
                if queue is not None and queue.session.phase == PugPhase.QUEUE
                else None
            )
            return live.session, next_q
        if queue is not None:
            return queue.session, None
        return fallback_session, None

    def _guild_sessions(
        self, guild: discord.Guild
    ) -> tuple[PugSession | None, PugSession | None]:
        if self.config.pug_channel_id is not None and (
            self.config.pug_channel_id in self.live_matches
            or self.config.pug_channel_id in self.channels
        ):
            return self._channel_presence_sessions(self.config.pug_channel_id)
        for ch_id in list(self.live_matches.keys()) + list(self.channels.keys()):
            if guild.get_channel(ch_id) is not None:
                return self._channel_presence_sessions(ch_id)
        return None, None

    def _active_session_for_guild(self, guild: discord.Guild) -> PugSession | None:
        primary, _ = self._guild_sessions(guild)
        return primary

    async def _sync_vc_status(
        self,
        guild: discord.Guild | None,
        session: PugSession | None,
        *,
        next_queue: PugSession | None = None,
        force: bool = False,
    ) -> None:
        if guild is None or not self.config.lobby_voice_channel_id:
            return
        status = (
            format_vc_status(session, next_queue=next_queue)
            if session is not None
            else None
        )
        vc_id = self.config.lobby_voice_channel_id
        if (
            not force
            and vc_id in self._last_vc_status
            and self._last_vc_status[vc_id] == status
        ):
            return
        if await set_lobby_vc_status(guild, self.config, status):
            self._last_vc_status[vc_id] = status

    async def _sync_channel_presence(
        self,
        channel: discord.TextChannel,
        *,
        fallback_session: PugSession | None = None,
        force_vc: bool = False,
    ) -> None:
        primary, next_queue = self._channel_presence_sessions(
            channel.id, fallback_session=fallback_session
        )
        await self._sync_vc_status(
            channel.guild, primary, next_queue=next_queue, force=force_vc
        )
        created_live = await self.live_events.sync(
            channel.guild,
            channel.name,
            primary,
            next_queue=next_queue,
            adopt_event=lambda: self.planner.claim_planned_event_for_live(
                channel.guild
            ),
        )
        if created_live:
            await self.planner.on_live_event_started(channel.guild)

    def _get_guild_queued_user_ids(self, guild_id: int) -> set[int]:
        """Return user IDs currently in an active PUG queue (or Ready-Up) in `guild_id`."""
        guild = self.bot.get_guild(guild_id)
        queued: set[int] = set()
        for ch_id, state in list(self.channels.items()):
            if state.session.phase != PugPhase.QUEUE:
                continue
            if guild is None or guild.get_channel(ch_id) is not None:
                queued.update(state.session.players.keys())
        for ch_id, state in list(self.live_matches.items()):
            if state.session.phase != PugPhase.READY_UP:
                continue
            if guild is None or guild.get_channel(ch_id) is not None:
                queued.update(state.session.players.keys())
        return queued

    async def _refresh_guild_queue_embeds(self, guild_id: int) -> None:
        """Refresh open QUEUE embeds in `guild_id` when planner state changes."""
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return
        for ch_id, state in list(self.channels.items()):
            if state.session.phase != PugPhase.QUEUE or state.message is None:
                continue
            channel = guild.get_channel(ch_id)
            if isinstance(channel, discord.TextChannel):
                await self._trigger_coalesced_refresh(
                    channel, state, keep_view=True, urgent=True
                )

    def _schedule_presence_sync(
        self,
        channel: discord.TextChannel,
        *,
        fallback_session: PugSession | None = None,
        urgent: bool = False,
    ) -> None:
        """Coalesce VC status & Scheduled Event updates off the critical UI edit path."""
        channel_id = channel.id
        self._presence_channels[channel_id] = channel
        self._presence_fallbacks[channel_id] = fallback_session
        self._presence_dirty[channel_id] = True
        if urgent:
            self._presence_urgent[channel_id] = True
        wakeup = self._presence_wakeups.get(channel_id)
        if wakeup is None:
            wakeup = asyncio.Event()
            self._presence_wakeups[channel_id] = wakeup
        task = self._presence_tasks.get(channel_id)
        if task is None or task.done():
            self._presence_tasks[channel_id] = asyncio.create_task(
                self._presence_sync_worker(channel_id)
            )
        if urgent:
            wakeup.set()

    async def _presence_sync_worker(self, channel_id: int) -> None:
        try:
            while True:
                if not self._presence_dirty.get(channel_id, False):
                    return
                urgent = self._presence_urgent.get(channel_id, False)
                last = self._presence_last_sync.get(channel_id, 0.0)
                elapsed = time.monotonic() - last
                if (
                    not urgent
                    and last > 0.0
                    and elapsed < self._presence_min_interval
                ):
                    wakeup = self._presence_wakeups.setdefault(
                        channel_id, asyncio.Event()
                    )
                    try:
                        await asyncio.wait_for(
                            wakeup.wait(),
                            timeout=self._presence_min_interval - elapsed,
                        )
                    except asyncio.TimeoutError:
                        pass
                    wakeup.clear()
                    continue

                self._presence_dirty[channel_id] = False
                self._presence_urgent[channel_id] = False
                wakeup = self._presence_wakeups.get(channel_id)
                if wakeup is not None:
                    wakeup.clear()
                ch = self._presence_channels.get(channel_id)
                if ch is None:
                    return
                fallback = self._presence_fallbacks.get(channel_id)
                await self._sync_channel_presence(ch, fallback_session=fallback)
                self._presence_last_sync[channel_id] = time.monotonic()
                if not self._presence_dirty.get(channel_id, False):
                    return
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("Presence sync worker error in channel %s", channel_id)

    def _lobby_reminder_lock(self, channel_id: int) -> asyncio.Lock:
        lock = self._lobby_reminder_locks.get(channel_id)
        if lock is None:
            lock = asyncio.Lock()
            self._lobby_reminder_locks[channel_id] = lock
        return lock

    def _cancel_lobby_reminder_task(self, guild_id: int, user_id: int) -> None:
        key = (guild_id, user_id)
        task = self._lobby_reminder_tasks.pop(key, None)
        current = asyncio.current_task()
        if task is not None and not task.done() and task is not current:
            task.cancel()

    def _resolve_lobby_reminder_queue(
        self, guild: discord.Guild
    ) -> tuple[discord.TextChannel, ChannelPugState] | None:
        candidate_ids: list[int] = []
        if (
            self.config.pug_channel_id is not None
            and self.config.pug_channel_id in self.channels
        ):
            candidate_ids.append(self.config.pug_channel_id)
        for ch_id in self.channels:
            if ch_id not in candidate_ids:
                candidate_ids.append(ch_id)

        for ch_id in candidate_ids:
            state = self.channels.get(ch_id)
            if state is None or state.session.phase != PugPhase.QUEUE:
                continue
            if len(state.session.players) >= state.session.max_players:
                continue
            ch = guild.get_channel(ch_id)
            if isinstance(ch, discord.TextChannel):
                return ch, state
        return None

    def _is_eligible_for_lobby_reminder(
        self,
        guild_id: int,
        channel_id: int,
        queue_state: ChannelPugState,
        user_id: int,
    ) -> bool:
        if user_id in queue_state.session.players:
            return False
        live_state = self.live_matches.get(channel_id)
        if (
            live_state is not None
            and live_state.session.phase != PugPhase.CANCELLED
            and live_state.session.is_participant(user_id)
        ):
            return False
        last = self._lobby_reminder_last_sent.get((guild_id, user_id))
        if last is not None and (time.monotonic() - last) < self._lobby_reminder_cooldown:
            return False
        return True

    async def _sync_lobby_reminder_message_locked(
        self,
        channel: discord.TextChannel,
        *,
        newly_added: int | None = None,
        is_next_queue: bool = False,
    ) -> None:
        """Create, edit, or delete the shared Lobby VC reminder message. Caller holds channel reminder lock."""
        user_ids = self._lobby_reminder_users.get(channel.id, [])
        existing = self._lobby_reminder_messages.get(channel.id)
        if not user_ids:
            self._lobby_reminder_users.pop(channel.id, None)
            if existing is not None:
                self._lobby_reminder_messages.pop(channel.id, None)
                await self._try_delete_message(existing)
            return

        mentions = ", ".join(f"<@{uid}>" for uid in user_ids)
        queue_label = "next queue" if is_next_queue else "queue"
        content = (
            f"{mentions} join the {queue_label} above if you want to play!"
        )[:2000]

        if newly_added is not None:
            if existing is not None:
                self._lobby_reminder_messages.pop(channel.id, None)
                await self._try_delete_message(existing)
            allowed = discord.AllowedMentions(
                users=[discord.Object(id=newly_added)],
                roles=False,
                everyone=False,
            )
            try:
                self._lobby_reminder_messages[channel.id] = await channel.send(
                    content, allowed_mentions=allowed
                )
            except discord.HTTPException as exc:
                logger.warning("Failed to send lobby queue reminder: %s", exc)
            return

        if existing is not None:
            try:
                await existing.edit(
                    content=content,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return
            except discord.NotFound:
                self._lobby_reminder_messages.pop(channel.id, None)
            except discord.HTTPException as exc:
                logger.warning("Failed to edit lobby queue reminder: %s", exc)
                self._lobby_reminder_messages.pop(channel.id, None)
                await self._try_delete_message(existing)

        try:
            self._lobby_reminder_messages[channel.id] = await channel.send(
                content, allowed_mentions=discord.AllowedMentions.none()
            )
        except discord.HTTPException as exc:
            logger.warning("Failed to repost lobby queue reminder: %s", exc)

    async def _dismiss_lobby_reminder_user(
        self, guild: discord.Guild, user_id: int, *, channel_id: int | None = None
    ) -> None:
        """Remove `user_id` from pending/active Lobby VC queue reminders."""
        self._cancel_lobby_reminder_task(guild.id, user_id)
        target_ids = (
            [channel_id]
            if channel_id is not None
            else [
                ch_id
                for ch_id, uids in list(self._lobby_reminder_users.items())
                if user_id in uids
            ]
        )
        for ch_id in target_ids:
            async with self._lobby_reminder_lock(ch_id):
                uids = self._lobby_reminder_users.get(ch_id)
                if not uids or user_id not in uids:
                    continue
                uids.remove(user_id)
                ch = guild.get_channel(ch_id)
                if isinstance(ch, discord.TextChannel):
                    q_state = self.channels.get(ch_id)
                    is_next = bool(q_state and q_state.session.defer_ready_up)
                    await self._sync_lobby_reminder_message_locked(
                        ch, newly_added=None, is_next_queue=is_next
                    )
                elif not uids:
                    self._lobby_reminder_users.pop(ch_id, None)
                    existing = self._lobby_reminder_messages.pop(ch_id, None)
                    if existing is not None:
                        await self._try_delete_message(existing)

    async def _clear_lobby_reminder(self, channel_id: int) -> None:
        """Delete the channel's active Lobby VC reminder message (e.g. when queue fills)."""
        async with self._lobby_reminder_lock(channel_id):
            self._lobby_reminder_users.pop(channel_id, None)
            existing = self._lobby_reminder_messages.pop(channel_id, None)
            if existing is not None:
                await self._try_delete_message(existing)

    def _schedule_lobby_reminder(self, member: discord.Member) -> None:
        guild = member.guild
        user_id = member.id
        lobby_id = self.config.lobby_voice_channel_id
        if lobby_id is None:
            return
        self._cancel_lobby_reminder_task(guild.id, user_id)
        key = (guild.id, user_id)

        async def _runner() -> None:
            try:
                if self._lobby_reminder_delay > 0:
                    await asyncio.sleep(self._lobby_reminder_delay)
                latest = guild.get_member(user_id)
                if (
                    latest is None
                    or latest.voice is None
                    or latest.voice.channel is None
                    or latest.voice.channel.id != lobby_id
                ):
                    return
                resolved = self._resolve_lobby_reminder_queue(guild)
                if resolved is None:
                    return
                channel, queue_state = resolved
                async with queue_state.lock:
                    if (
                        queue_state.session.phase != PugPhase.QUEUE
                        or len(queue_state.session.players)
                        >= queue_state.session.max_players
                    ):
                        return
                    if not self._is_eligible_for_lobby_reminder(
                        guild.id, channel.id, queue_state, user_id
                    ):
                        return
                    is_next_queue = queue_state.session.defer_ready_up

                async with self._lobby_reminder_lock(channel.id):
                    # Re-check eligibility & Lobby presence right before sending
                    latest_again = guild.get_member(user_id)
                    if (
                        latest_again is None
                        or latest_again.voice is None
                        or latest_again.voice.channel is None
                        or latest_again.voice.channel.id != lobby_id
                    ):
                        return
                    if not self._is_eligible_for_lobby_reminder(
                        guild.id, channel.id, queue_state, user_id
                    ):
                        return
                    self._lobby_reminder_last_sent[key] = time.monotonic()
                    uids = self._lobby_reminder_users.setdefault(channel.id, [])
                    if user_id not in uids:
                        uids.append(user_id)
                    await self._sync_lobby_reminder_message_locked(
                        channel,
                        newly_added=user_id,
                        is_next_queue=is_next_queue,
                    )
            except asyncio.CancelledError:
                return
            except Exception:
                logger.exception(
                    "Lobby queue reminder error for user %s in guild %s",
                    user_id,
                    guild.id,
                )
            finally:
                if self._lobby_reminder_tasks.get(key) is asyncio.current_task():
                    self._lobby_reminder_tasks.pop(key, None)

        self._lobby_reminder_tasks[key] = asyncio.create_task(_runner())

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        lobby_id = self.config.lobby_voice_channel_id
        if not lobby_id or before.channel == after.channel:
            return

        if not getattr(member, "bot", False):
            # Leaving Lobby VC -> cancel pending reminder and dismiss active reminder
            if before.channel is not None and before.channel.id == lobby_id:
                await self._dismiss_lobby_reminder_user(member.guild, member.id)
            # Joining Lobby VC -> remind after delay unless returning from team VC or on cooldown
            elif after.channel is not None and after.channel.id == lobby_id:
                team_vc_ids = {
                    vc_id
                    for vc_id in (
                        self.config.blu_voice_channel_id,
                        self.config.red_voice_channel_id,
                    )
                    if vc_id is not None
                }
                returning_from_match = (
                    before.channel is not None and before.channel.id in team_vc_ids
                )
                last = self._lobby_reminder_last_sent.get(
                    (member.guild.id, member.id)
                )
                on_cooldown = (
                    last is not None
                    and (time.monotonic() - last) < self._lobby_reminder_cooldown
                )
                if not returning_from_match and not on_cooldown:
                    self._schedule_lobby_reminder(member)

        if (
            before.channel is not None
            and before.channel.id == lobby_id
            and len(before.channel.members) == 0
        ):
            # Discord automatically wipes a VC's status when the last user leaves;
            # pause briefly so Discord's clear finishes, then re-apply it.
            await asyncio.sleep(1.0)
            guild = before.channel.guild
            primary, next_queue = self._guild_sessions(guild)
            if primary is not None:
                await self._sync_vc_status(
                    guild, primary, next_queue=next_queue, force=True
                )

    def _refresh_session_roles(
        self, guild: discord.Guild, session: PugSession
    ) -> bool:
        """Re-read Discord roles & display names for all real participants in `session`."""
        changed = False
        for uid in list(session.players.keys()):
            if uid < 0:
                continue
            member = guild.get_member(uid)
            if member is not None:
                if session.sync_player(member_to_player(member, self.config)):
                    changed = True
        return changed

    @commands.Cog.listener()
    async def on_raw_message_delete(
        self, payload: discord.RawMessageDeleteEvent
    ) -> None:
        await self.planner.on_message_deleted(payload.guild_id, payload.message_id)

    @commands.Cog.listener()
    async def on_member_update(
        self, before: discord.Member, after: discord.Member
    ) -> None:
        if before.roles == after.roles and before.display_name == after.display_name:
            return
        updated = member_to_player(after, self.config)
        seen: set[int] = set()
        for channel_id, state in [
            *list(self.channels.items()),
            *list(self.live_matches.items()),
        ]:
            if id(state) in seen:
                continue
            seen.add(id(state))
            if after.id not in state.session.players:
                continue
            if state.session.phase in (PugPhase.LIVE, PugPhase.CANCELLED):
                continue
            channel = after.guild.get_channel(channel_id)
            if not isinstance(channel, discord.TextChannel):
                continue
            async with state.lock:
                if not state.session.sync_player(updated):
                    continue
                keep_view = state.session.phase not in (
                    PugPhase.DRAFT_PLAYER_PICK,
                    PugPhase.DRAFT_CLASS_PICK,
                )
            await self._trigger_coalesced_refresh(
                channel, state, keep_view=keep_view
            )

    async def cog_unload(self) -> None:
        for task in list(self._presence_tasks.values()):
            if not task.done():
                task.cancel()
        self._presence_tasks.clear()
        for task in list(self._lobby_reminder_tasks.values()):
            if not task.done():
                task.cancel()
        self._lobby_reminder_tasks.clear()
        for ch_id in list(self._lobby_reminder_messages.keys()):
            await self._clear_lobby_reminder(ch_id)
        seen: set[int] = set()
        for state in [*self.channels.values(), *self.live_matches.values()]:
            if id(state) in seen:
                continue
            seen.add(id(state))
            self._cancel_tasks(state)
            async with state.io_lock:
                await self._clear_ping(state)
                if state.message is not None:
                    try:
                        await state.message.delete()
                    except discord.HTTPException:
                        pass
                    state.message = None
        for ch_id in list(self._stale_messages.keys()):
            await self._flush_stale_messages(ch_id)
        if self.config.lobby_voice_channel_id:
            vc = self.bot.get_channel(self.config.lobby_voice_channel_id)
            if isinstance(vc, discord.VoiceChannel):
                await set_lobby_vc_status(vc.guild, self.config, None)
        await self.planner.close()
        await self.live_events.end_all()
        if self.log_listener is not None:
            self.log_listener.close()
        await self.serveme.close()
        await self.logstf.close()

    def _live_message_ids(self, channel_id: int) -> set[int]:
        """Return message IDs belonging to an active live match so cleanup never deletes them."""
        live_state = self.live_matches.get(channel_id)
        if live_state is None:
            return set()
        ids: set[int] = set()
        for msg in (
            live_state.message,
            live_state.ping_message,
            *live_state.stale_ping_messages,
        ):
            if msg is not None and getattr(msg, "id", None) is not None:
                ids.add(msg.id)
        return ids

    async def _cleanup_stale_messages(
        self,
        channel: discord.TextChannel,
        *,
        exclude_ids: set[int] | None = None,
    ) -> int:
        """Delete stale in-progress PUG messages while preserving finished match archives."""
        if self.bot.user is None:
            return 0
        protected = exclude_ids or set()
        deleted = 0
        try:
            async for msg in channel.history(limit=50):
                if msg.id in protected:
                    continue
                if is_stale_pug_message(msg, self.bot.user.id):
                    try:
                        await msg.delete()
                        deleted += 1
                    except discord.HTTPException:
                        pass
        except discord.HTTPException as exc:
            logger.debug("Could not scan #%s for stale messages: %s", channel.name, exc)
        if deleted:
            logger.info("Cleaned up %d stale PUG message(s) in #%s", deleted, channel.name)
        return deleted

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """Start planner ticker, clean up stale queue messages, and auto-open queue in PUG_CHANNEL_ID."""
        await self.planner.start()
        if self.config.pug_channel_id is None:
            return
        if self.config.pug_channel_id in self.channels:
            return
        channel = self.bot.get_channel(self.config.pug_channel_id)
        if isinstance(channel, discord.TextChannel):
            await self._cleanup_stale_messages(
                channel,
                exclude_ids=self.planner.active_message_ids(channel.id),
            )
            if self.bot.user is not None:
                await self.live_events.cleanup_stale(channel.guild, self.bot.user.id)
            logger.info("Opening self-starting PUG queue in #%s", channel.name)
            await self.open_new_queue(channel)

    # ------------------------------------------------------------------
    # Internal Lifecycle Helpers
    # ------------------------------------------------------------------

    def _cancel_timer(self, state: ChannelPugState) -> None:
        current = asyncio.current_task()
        if (
            state.timer_task
            and not state.timer_task.done()
            and state.timer_task is not current
        ):
            state.timer_task.cancel()
        state.timer_task = None
        state.deadline_ts = None
        state.phase_total_seconds = None

    def _cancel_monitor(self, state: ChannelPugState) -> None:
        current = asyncio.current_task()
        if (
            state.monitor_task
            and not state.monitor_task.done()
            and state.monitor_task is not current
        ):
            state.monitor_task.cancel()
        state.monitor_task = None

    def _cancel_refresh(self, state: ChannelPugState) -> None:
        current = asyncio.current_task()
        if (
            state.refresh_task
            and not state.refresh_task.done()
            and state.refresh_task is not current
        ):
            state.refresh_task.cancel()
        state.refresh_task = None
        state.refresh_dirty = False
        state.refresh_urgent = False
        state.refresh_keep_view = True
        state.refresh_status_note = None
        state.refresh_has_status_note = False
        state.refresh_wakeup.clear()

    def _cancel_tasks(self, state: ChannelPugState) -> None:
        self._cancel_timer(state)
        self._cancel_monitor(state)
        self._cancel_refresh(state)

    @staticmethod
    def _is_interaction_done(interaction: discord.Interaction) -> bool:
        is_done_fn = getattr(interaction.response, "is_done", None)
        if callable(is_done_fn):
            result = is_done_fn()
            if isinstance(result, bool):
                return result
        return False

    def _should_send_error_notice(
        self, channel_id: int, user_id: int, message: str
    ) -> bool:
        """Throttle repeated identical ephemeral errors from rapid button mashing."""
        if self._error_notice_cooldown <= 0:
            return True
        now = time.monotonic()
        key = (channel_id, user_id, message)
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
        """Acknowledge a component interaction without using the followup webhook."""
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
        channel_id: int | None = None,
        throttle_errors: bool = False,
    ) -> None:
        """Send an ephemeral reply safely, preferring direct interaction callback over webhook followup."""
        user = getattr(interaction, "user", None)
        if throttle_errors and channel_id is not None and user is not None:
            if not self._should_send_error_notice(channel_id, user.id, content):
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

    @staticmethod
    def _format_connect_block(server: ServerInfo) -> str:
        text = f"**Direct:**\n```\n{server.connect_string}\n```"
        if server.sdr_connect_string:
            text += f"**SDR:**\n```\n{server.sdr_connect_string}\n```"
        else:
            text += "*(SDR string will appear under **Connect** once server finishes booting.)*"
        return text

    @staticmethod
    def _display_mention(session: PugSession, user_id: int | None) -> str:
        if user_id is None:
            return "—"
        if user_id < 0:
            player = session.players.get(user_id)
            return f"**{player.display_name}**" if player else f"**Sim#{abs(user_id)}**"
        return f"<@{user_id}>"

    async def _try_delete_message(self, msg: discord.Message) -> bool:
        """Delete a Discord message; return True if deleted or already gone."""
        try:
            await msg.delete()
            return True
        except discord.NotFound:
            return True
        except Exception as exc:
            logger.warning(
                "Failed to delete message %s: %s", getattr(msg, "id", "?"), exc
            )
            return False

    async def _flush_stale_pings(self, state: ChannelPugState) -> None:
        if not state.stale_ping_messages:
            return
        remaining: list[discord.Message] = []
        seen_ids: set[int] = set()
        for msg in state.stale_ping_messages:
            key = id(msg)
            if key in seen_ids:
                continue
            seen_ids.add(key)
            if not await self._try_delete_message(msg):
                remaining.append(msg)
        state.stale_ping_messages = remaining

    async def _clear_ping(self, state: ChannelPugState) -> None:
        if state.ping_message is not None:
            state.stale_ping_messages.append(state.ping_message)
            state.ping_message = None
        await self._flush_stale_pings(state)

    async def _set_ping(
        self,
        channel: discord.TextChannel,
        state: ChannelPugState,
        text: str | None,
    ) -> None:
        await self._clear_ping(state)
        if text:
            try:
                state.ping_message = await channel.send(text)
            except discord.HTTPException as exc:
                logger.warning("Failed to send ping message: %s", exc)

    @staticmethod
    def _format_auto_mode_note(session: PugSession) -> str:
        tads = session.tadpole_count()
        noun = "Tadpole" if tads == 1 else "Tadpoles"
        return f"Auto-mode: {session.mode.value.title()} ({tads} {noun})"

    async def open_new_queue(
        self,
        channel: discord.TextChannel,
        *,
        allow_tadpole_demo_sniper: bool = False,
        mode_vote_enabled: bool | None = None,
        defer_ready_up: bool = False,
        status_note: str | None = None,
        reuse_message: discord.Message | None = None,
    ) -> ChannelPugState:
        """Create and post a fresh QUEUE session in the channel."""
        prev_state = self.channels.get(channel.id)
        if prev_state is not None and prev_state is not self.live_matches.get(channel.id):
            self._cancel_tasks(prev_state)
            async with prev_state.io_lock:
                await self._clear_ping(prev_state)
                if (
                    prev_state.message is not None
                    and prev_state.message is not reuse_message
                ):
                    await self._delete_message_safely(
                        prev_state, channel_id=channel.id
                    )

        try:
            draft_order = DraftOrder(self.config.draft_order)
        except ValueError:
            draft_order = DraftOrder.SNAKE

        prev_meds = frozenset(self.history.get_prev_med_ids(channel.guild.id))
        raw_recent_maps = self.history.get_recent_maps(channel.guild.id)
        recent_maps = (
            tuple(raw_recent_maps)
            if isinstance(raw_recent_maps, (list, tuple))
            else ()
        )
        effective_mode_vote = (
            self.config.mode_vote
            if mode_vote_enabled is None
            else mode_vote_enabled
        )
        session = PugSession(
            team_size=self.config.team_size,
            draft_order=draft_order,
            map_pool=self.config.map_pool,
            prev_med_ids=prev_meds,
            recent_maps=recent_maps,
            map_vote_recency_weights=self.config.map_vote_recency_weights,
            allow_tadpole_demo_sniper=allow_tadpole_demo_sniper,
            mode_vote_enabled=effective_mode_vote,
            restricted_max_tadpoles=self.config.restricted_max_tadpoles,
            defer_ready_up=defer_ready_up,
            auto_ready_timeout=self.config.auto_ready_timeout,
        )
        state = ChannelPugState(session=session)
        if reuse_message is not None:
            state.message = reuse_message

        class_emojis = resolve_class_emojis(channel.guild, self.config)
        embed = build_pug_embed(
            session,
            status_note=status_note,
            dm_connect=self.config.dm_connect,
            class_emojis=class_emojis,
            active_is_live=self._active_pug_is_live(channel.id),
            plan_notice=self.planner.get_queue_plan_notice(channel.guild.id),
        )
        view = build_view_for_phase(
            self, channel.id, session, class_emojis=class_emojis
        )
        state.view_phase = session.phase
        state.current_view = view

        async with state.io_lock:
            self.channels[channel.id] = state
            await self._flush_stale_messages(channel.id)
            if reuse_message is not None:
                try:
                    await reuse_message.edit(content=None, embed=embed, view=view)
                    state.message = reuse_message
                except discord.HTTPException as exc:
                    logger.warning(
                        "Failed to reuse queue message for Next Queue, sending new one: %s",
                        exc,
                    )
                    state.message = None
                    if not isinstance(exc, discord.NotFound):
                        await self._delete_or_track_stale_message(
                            channel.id, reuse_message
                        )
                    if (
                        state.session.phase == PugPhase.QUEUE
                        and self.channels.get(channel.id) is state
                    ):
                        state.message = await channel.send(embed=embed, view=view)
            else:
                state.message = await channel.send(embed=embed, view=view)
            state.last_edit_monotonic = time.monotonic()

            if (
                state.session.phase == PugPhase.CANCELLED
                or self.channels.get(channel.id) is not state
            ):
                if state.message is not None:
                    await self._delete_message_safely(state, channel_id=channel.id)
                return state

        self._schedule_presence_sync(channel, fallback_session=session, urgent=True)
        self._schedule_queue_expiry(channel, state)
        return state

    async def _promote_to_ready_up_and_open_next_queue(
        self,
        channel: discord.TextChannel,
        state: ChannelPugState,
        plan: _PhaseIOPlan,
    ) -> None:
        """Move `state` (promoted out of QUEUE) to `live_matches`, open held Next Queue above it, then post below."""
        reusable_msg: discord.Message | None = None
        should_open_next = False
        async with state.lock:
            if (
                state.session.phase in (PugPhase.QUEUE, PugPhase.CANCELLED)
                or state.phase_seq != plan.phase_seq
            ):
                return
            self._cancel_refresh(state)
            if self.channels.get(channel.id) is state:
                self.channels.pop(channel.id, None)
            self.live_matches[channel.id] = state
            if channel.id not in self.channels:
                should_open_next = True
                if state.message is not None and not state.message_is_v2:
                    reusable_msg = state.message
                    state.message = None
                    state.message_has_attachments = False
                    state.v2_grid_filenames.clear()
                    state.result_banner_attached = False
                    state.view_phase = None
                    state.current_view = None

        await self._clear_lobby_reminder(channel.id)
        if should_open_next:
            async with state.io_lock:
                await self._clear_ping(state)
            async with state.lock:
                still_active = (
                    self.live_matches.get(channel.id) is state
                    and state.session.phase
                    not in (PugPhase.QUEUE, PugPhase.CANCELLED)
                    and state.phase_seq == plan.phase_seq
                    and channel.id not in self.channels
                )
            if still_active:
                await self.open_new_queue(
                    channel,
                    defer_ready_up=True,
                    reuse_message=reusable_msg,
                )
            elif reusable_msg is not None:
                active_msgs = {
                    s.message
                    for s in (
                        self.channels.get(channel.id),
                        self.live_matches.get(channel.id),
                    )
                    if s is not None and s.message is not None
                }
                if reusable_msg not in active_msgs:
                    await self._delete_or_track_stale_message(
                        channel.id, reusable_msg
                    )
                return

        await self._apply_phase_io(channel, state, plan)

    async def _reposition_queue_to_bottom(
        self, channel: discord.TextChannel, queue_state: ChannelPugState
    ) -> None:
        """Delete the Next Queue message above the PUG and repost it at the bottom below LIVE."""
        async with queue_state.io_lock:
            if (
                queue_state.session.phase != PugPhase.QUEUE
                or self.channels.get(channel.id) is not queue_state
            ):
                return
            await self._delete_message_safely(queue_state, channel_id=channel.id)
            queue_state.view_phase = None
            queue_state.current_view = None
            await self._refresh_message_unlocked(
                channel, queue_state, urgent_presence=True
            )
            if queue_state.queue_nudge_deadlines:
                await self._sync_nudge_message(channel, queue_state)

    async def _build_map_grid_files(
        self, session: PugSession
    ) -> tuple[list[str], list[discord.File]]:
        """Render Option A 2x2 landscape PNG strips without blocking the event loop."""
        entries = session.map_vote_breakdown()
        images = {}
        for entry in entries:
            images[entry.map_name] = await self.map_thumbnails.resolve_image(
                entry.map_name
            )
        strip_bytes_list = await asyncio.to_thread(
            render_map_vote_grid_strips,
            entries,
            images,
            total_voters=len(session.map_votes),
            max_voters=session.max_players,
        )
        filenames: list[str] = []
        files: list[discord.File] = []
        for idx, png_bytes in enumerate(strip_bytes_list):
            fname = f"map_vote_{idx}.png"
            filenames.append(fname)
            files.append(discord.File(io.BytesIO(png_bytes), filename=fname))
        return filenames, files

    async def _build_map_result_banner_file(
        self, session: PugSession, *, filename: str = "map_vote_result.png"
    ) -> discord.File | None:
        """Render the compact winning-map + roll-marker banner for BOOKING and LIVE."""
        result = session.map_vote_result
        if result is None:
            return None
        winner_img = await self.map_thumbnails.resolve_image(result.winner)
        png_bytes = await asyncio.to_thread(
            render_map_vote_result_banner, result, winner_img
        )
        return discord.File(io.BytesIO(png_bytes), filename=filename)

    async def _delete_or_track_stale_message(
        self, channel_id: int | None, msg: discord.Message
    ) -> None:
        if await self._try_delete_message(msg):
            return
        cid = channel_id or getattr(getattr(msg, "channel", None), "id", None)
        if cid is not None:
            bucket = self._stale_messages.setdefault(cid, [])
            if all(existing is not msg for existing in bucket):
                bucket.append(msg)

    async def _flush_stale_messages(self, channel_id: int) -> None:
        pending = self._stale_messages.get(channel_id)
        if not pending:
            return
        active_msgs = {
            s.message
            for s in (
                self.channels.get(channel_id),
                self.live_matches.get(channel_id),
            )
            if s is not None and s.message is not None
        }
        remaining: list[discord.Message] = []
        seen: set[int] = set()
        for msg in list(pending):
            key = id(msg)
            if key in seen or msg in active_msgs:
                continue
            seen.add(key)
            if not await self._try_delete_message(msg):
                remaining.append(msg)
        if remaining:
            self._stale_messages[channel_id] = remaining
        else:
            self._stale_messages.pop(channel_id, None)

    async def _delete_message_safely(
        self, state: ChannelPugState, *, channel_id: int | None = None
    ) -> None:
        if state.message is not None:
            msg = state.message
            state.message = None
            await self._delete_or_track_stale_message(channel_id, msg)
        state.message_is_v2 = False
        state.message_has_attachments = False
        state.v2_grid_filenames.clear()
        state.result_banner_attached = False

    async def _refresh_message(
        self,
        channel: discord.TextChannel,
        state: ChannelPugState,
        *,
        status_note: str | None = None,
        keep_view: bool = False,
        urgent_presence: bool = False,
        expected_phase_seq: int | None = None,
    ) -> None:
        async with state.io_lock:
            await self._refresh_message_unlocked(
                channel,
                state,
                status_note=status_note,
                keep_view=keep_view,
                urgent_presence=urgent_presence,
                expected_phase_seq=expected_phase_seq,
            )

    async def _refresh_message_unlocked(
        self,
        channel: discord.TextChannel,
        state: ChannelPugState,
        *,
        status_note: str | None = None,
        keep_view: bool = False,
        urgent_presence: bool = False,
        expected_phase_seq: int | None = None,
    ) -> None:
        """Render and edit/send the PUG message. Caller must hold `state.io_lock`."""
        await self._flush_stale_messages(channel.id)
        if expected_phase_seq is not None:
            if state.phase_seq != expected_phase_seq:
                return
            if state.session.phase == PugPhase.CANCELLED and state.message is None:
                return
        class_emojis = resolve_class_emojis(channel.guild, self.config)
        expected_phase = state.session.phase
        prev_view_phase = state.view_phase

        # Weighted Map Vote: full-width 2x2 Pillow map-card strips inside a Components V2 Container
        if expected_phase == PugPhase.MAP_VOTE:
            can_edit_grid = state.message is not None and state.message_is_v2
            grid_files: list[discord.File] = []
            if can_edit_grid and keep_view and state.v2_grid_filenames:
                grid_filenames = list(state.v2_grid_filenames)
            else:
                grid_filenames, grid_files = await self._build_map_grid_files(
                    state.session
                )

            # Abort if phase advanced (e.g. final vote -> BOOKING) while Pillow rendered
            if state.session.phase != PugPhase.MAP_VOTE:
                return

            grid_view = MapVoteGridLayoutView(
                self,
                channel.id,
                state.session,
                grid_attachments=grid_filenames,
                deadline_ts=state.deadline_ts,
                total_seconds=state.phase_total_seconds,
                status_note=status_note,
                class_emojis=class_emojis,
            )
            state.view_phase = state.session.phase
            state.current_view = grid_view

            if can_edit_grid and state.message is not None:
                try:
                    if keep_view and not grid_files:
                        await state.message.edit(view=grid_view)
                    else:
                        await state.message.edit(
                            view=grid_view, attachments=grid_files
                        )
                        state.message_has_attachments = bool(grid_files)
                        state.v2_grid_filenames = list(grid_filenames)
                    state.last_edit_monotonic = time.monotonic()
                    await self._sync_queue_fill_pings_unlocked(state)
                    self._schedule_presence_sync(
                        channel,
                        fallback_session=state.session,
                        urgent=urgent_presence or (prev_view_phase != expected_phase),
                    )
                    return
                except discord.HTTPException as exc:
                    logger.warning(
                        "Failed to edit map vote message, sending new one: %s",
                        exc,
                    )
                    if not grid_files:
                        grid_filenames, grid_files = await self._build_map_grid_files(
                            state.session
                        )
                        if state.session.phase != PugPhase.MAP_VOTE:
                            return
                        grid_view = MapVoteGridLayoutView(
                            self,
                            channel.id,
                            state.session,
                            grid_attachments=grid_filenames,
                            deadline_ts=state.deadline_ts,
                            total_seconds=state.phase_total_seconds,
                            status_note=status_note,
                            class_emojis=class_emojis,
                        )
                        state.current_view = grid_view

            if state.message is not None:
                await self._delete_message_safely(state, channel_id=channel.id)

            state.message = await channel.send(view=grid_view, files=grid_files)
            state.message_is_v2 = True
            state.message_has_attachments = bool(grid_files)
            state.v2_grid_filenames = list(grid_filenames)
            state.last_edit_monotonic = time.monotonic()
            await self._sync_queue_fill_pings_unlocked(state)
            self._schedule_presence_sync(
                channel,
                fallback_session=state.session,
                urgent=True,
            )
            return

        # Leaving a Components V2 message for a standard embed phase requires a fresh message
        if state.message_is_v2:
            await self._delete_message_safely(state, channel_id=channel.id)

        # Show compact winning-map + roll-marker result banner on CAPTAIN_VOLUNTEER, BOOKING, and LIVE embeds
        want_result_banner = (
            state.session.phase
            in (PugPhase.CAPTAIN_VOLUNTEER, PugPhase.BOOKING, PugPhase.LIVE)
            and state.session.map_vote_result is not None
        )
        grid_filename: str | None = None
        grid_file: discord.File | None = None
        if want_result_banner:
            grid_filename = "map_vote_result.png"
            if not (state.message is not None and state.result_banner_attached):
                grid_file = await self._build_map_result_banner_file(
                    state.session, filename=grid_filename
                )

        if state.session.phase != expected_phase:
            return

        plan_notice = (
            self.planner.get_queue_plan_notice(channel.guild.id)
            if state.session.phase == PugPhase.QUEUE
            else None
        )
        embeds = build_pug_embeds(
            state.session,
            deadline_ts=state.deadline_ts,
            total_seconds=state.phase_total_seconds,
            captain_override_unlocked=state.captain_override_unlocked,
            status_note=status_note,
            reused_server=state.reused_server,
            dm_connect=self.config.dm_connect,
            class_emojis=class_emojis,
            map_grid_attachment=grid_filename,
            active_is_live=self._active_pug_is_live(channel.id),
            plan_notice=plan_notice,
        )
        embed_kwargs: dict[str, object] = (
            {"embeds": embeds} if len(embeds) > 1 else {"embed": embeds[0]}
        )
        # Timer-only updates edit just the embed(s) so open dropdowns/buttons are never disturbed
        if keep_view and state.message is not None:
            try:
                await state.message.edit(**embed_kwargs)
                state.last_edit_monotonic = time.monotonic()
                await self._sync_queue_fill_pings_unlocked(state)
                return
            except discord.HTTPException as exc:
                logger.warning("Failed to edit PUG timer embed: %s", exc)
                return

        # Reuse static views within the same phase when editing in place
        static_phases = {
            PugPhase.QUEUE,
            PugPhase.READY_UP,
            PugPhase.MODE_VOTE,
            PugPhase.CAPTAIN_VOLUNTEER,
            PugPhase.LIVE,
        }
        if (
            state.session.phase in static_phases
            and state.view_phase == state.session.phase
            and state.current_view is not None
            and isinstance(state.current_view, discord.ui.View)
        ):
            view = state.current_view
        else:
            view = build_view_for_phase(
                self, channel.id, state.session, class_emojis=class_emojis
            )
            state.view_phase = state.session.phase
            state.current_view = view

        old_message: discord.Message | None = None
        if state.message is not None:
            try:
                if grid_file is not None:
                    await state.message.edit(
                        content=None,
                        **embed_kwargs,
                        view=view,
                        attachments=[grid_file],
                    )
                    state.message_has_attachments = True
                    state.result_banner_attached = want_result_banner
                elif state.message_has_attachments and not want_result_banner:
                    await state.message.edit(
                        content=None,
                        **embed_kwargs,
                        view=view,
                        attachments=[],
                    )
                    state.message_has_attachments = False
                    state.result_banner_attached = False
                else:
                    await state.message.edit(
                        content=None, **embed_kwargs, view=view
                    )
                state.last_edit_monotonic = time.monotonic()
                await self._sync_queue_fill_pings_unlocked(state)
                self._schedule_presence_sync(
                    channel,
                    fallback_session=state.session,
                    urgent=urgent_presence or (prev_view_phase != expected_phase),
                )
                return
            except discord.HTTPException as exc:
                logger.warning("Failed to edit PUG message, sending new one: %s", exc)
                if not isinstance(exc, discord.NotFound):
                    old_message = state.message
                if want_result_banner and grid_file is None:
                    grid_file = await self._build_map_result_banner_file(
                        state.session, filename="map_vote_result.png"
                    )

        if grid_file is not None:
            state.message = await channel.send(
                **embed_kwargs, view=view, file=grid_file
            )
            state.message_has_attachments = True
            state.result_banner_attached = want_result_banner
        else:
            state.message = await channel.send(**embed_kwargs, view=view)
            state.message_has_attachments = False
            state.result_banner_attached = False
        if old_message is not None and old_message is not state.message:
            await self._delete_or_track_stale_message(channel.id, old_message)
        state.message_is_v2 = False
        state.last_edit_monotonic = time.monotonic()
        await self._sync_queue_fill_pings_unlocked(state)
        self._schedule_presence_sync(
            channel,
            fallback_session=state.session,
            urgent=True,
        )

    def _refresh_interval_for(self, state: ChannelPugState) -> float:
        if state.session.phase == PugPhase.MAP_VOTE:
            return self._map_vote_refresh_interval
        return self._refresh_min_interval

    def _schedule_ui_refresh(
        self,
        channel: discord.TextChannel,
        state: ChannelPugState,
        *,
        status_note: str | None = None,
        set_status_note: bool = False,
        keep_view: bool = False,
        urgent: bool = False,
    ) -> tuple[asyncio.Task[None], asyncio.Event | None]:
        """Mark the PUG message dirty and ensure one coalescing refresh worker is active.

        Returns `(task, leading_done_event)` where `leading_done_event` is set once the
        immediate leading-edge edit completes (or None when coalesced into an active/throttled worker).
        """
        state.refresh_dirty = True
        if not keep_view:
            state.refresh_keep_view = False
        if urgent:
            state.refresh_urgent = True
        if set_status_note or status_note is not None:
            state.refresh_status_note = status_note
            state.refresh_has_status_note = True

        min_interval = self._refresh_interval_for(state)
        can_run_now = (
            urgent
            or state.last_edit_monotonic <= 0.0
            or (time.monotonic() - state.last_edit_monotonic) >= min_interval
        )

        leading_done: asyncio.Event | None = None
        started_new = state.refresh_task is None or state.refresh_task.done()
        if started_new:
            if can_run_now:
                leading_done = asyncio.Event()
            state.refresh_task = asyncio.create_task(
                self._ui_refresh_worker(
                    channel, state, first_pass_done=leading_done
                )
            )
        if urgent:
            state.refresh_wakeup.set()

        return state.refresh_task, leading_done

    async def _trigger_coalesced_refresh(
        self,
        channel: discord.TextChannel,
        state: ChannelPugState,
        *,
        status_note: str | None = None,
        set_status_note: bool = False,
        keep_view: bool = False,
        urgent: bool = False,
        await_leading_edge: bool = True,
    ) -> None:
        """Schedule a coalesced UI refresh without holding `state.lock`.

        When idle (`await_leading_edge=True` and not within cooldown), awaits the leading
        edit so single-click operations complete immediately; concurrent burst clicks return
        immediately and batch into a single trailing edit once the cooldown elapses.
        """
        async with state.lock:
            _, leading_done = self._schedule_ui_refresh(
                channel,
                state,
                status_note=status_note,
                set_status_note=set_status_note,
                keep_view=keep_view,
                urgent=urgent,
            )
        if await_leading_edge and leading_done is not None:
            await leading_done.wait()

    async def _ui_refresh_worker(
        self,
        channel: discord.TextChannel,
        state: ChannelPugState,
        *,
        first_pass_done: asyncio.Event | None = None,
    ) -> None:
        """Single background worker per channel that coalesces rapid UI edits."""
        try:
            while True:
                if not state.refresh_dirty:
                    return
                urgent = state.refresh_urgent
                min_interval = self._refresh_interval_for(state)
                elapsed = time.monotonic() - state.last_edit_monotonic
                if (
                    not urgent
                    and state.last_edit_monotonic > 0.0
                    and elapsed < min_interval
                ):
                    if first_pass_done is not None:
                        first_pass_done.set()
                        first_pass_done = None
                    try:
                        await asyncio.wait_for(
                            state.refresh_wakeup.wait(),
                            timeout=min_interval - elapsed,
                        )
                    except asyncio.TimeoutError:
                        pass
                    state.refresh_wakeup.clear()
                    continue

                async with state.lock:
                    if not state.refresh_dirty:
                        return
                    if (
                        state.session.phase == PugPhase.CANCELLED
                        and state.message is None
                    ):
                        state.refresh_dirty = False
                        return
                    keep_view = state.refresh_keep_view
                    status_note = (
                        state.refresh_status_note
                        if state.refresh_has_status_note
                        else None
                    )
                    urgent_now = state.refresh_urgent
                    expected_phase_seq = state.phase_seq
                    state.refresh_dirty = False
                    state.refresh_urgent = False
                    state.refresh_keep_view = True
                    state.refresh_status_note = None
                    state.refresh_has_status_note = False
                    state.refresh_wakeup.clear()

                await self._refresh_message(
                    channel,
                    state,
                    status_note=status_note,
                    keep_view=keep_view,
                    urgent_presence=urgent_now,
                    expected_phase_seq=expected_phase_seq,
                )
                if first_pass_done is not None:
                    first_pass_done.set()
                    first_pass_done = None
                if not state.refresh_dirty:
                    return
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("UI refresh worker error in channel %s", channel.id)
        finally:
            if first_pass_done is not None:
                first_pass_done.set()

    def _schedule_phase_timer(
        self,
        channel: discord.TextChannel,
        state: ChannelPugState,
        seconds: int,
        callback,
    ) -> None:
        self._cancel_timer(state)
        state.deadline_ts = int(time.time()) + seconds
        state.phase_total_seconds = seconds
        target_phase = state.session.phase
        tick_step = 10 if seconds >= 60 else 5

        async def _runner() -> None:
            try:
                while True:
                    remaining = (state.deadline_ts or 0) - time.time()
                    if remaining <= 0:
                        break
                    await asyncio.sleep(min(tick_step, remaining))
                    if (state.deadline_ts or 0) - time.time() <= 0.5:
                        break
                    async with state.lock:
                        if state.session.phase != target_phase:
                            return
                        # Skip redundant countdown tick if a real user action just refreshed
                        if (
                            state.last_edit_monotonic > 0.0
                            and (time.monotonic() - state.last_edit_monotonic)
                            < max(2.0, tick_step * 0.4)
                        ):
                            continue
                        self._schedule_ui_refresh(channel, state, keep_view=True)
                await callback(channel, state)
            except asyncio.CancelledError:
                return
            except Exception:
                logger.exception("Phase timer error in channel %s", channel.id)

        state.timer_task = asyncio.create_task(_runner())

    async def _sync_nudge_message(
        self,
        channel: discord.TextChannel,
        state: ChannelPugState,
        *,
        newly_nudged: list[int] | None = None,
    ) -> None:
        if not state.queue_nudge_deadlines:
            await self._clear_ping(state)
            return

        entries = ", ".join(
            f"<@{uid}> (<t:{deadline}:R>)"
            for uid, deadline in sorted(
                state.queue_nudge_deadlines.items(), key=lambda kv: kv[1]
            )
        )
        content = f"Still in queue? {entries}"
        view = QueueNudgeView(self, channel.id)

        if newly_nudged:
            await self._clear_ping(state)
            allowed = discord.AllowedMentions(
                users=[discord.Object(id=uid) for uid in newly_nudged],
                roles=False,
                everyone=False,
            )
            try:
                state.ping_message = await channel.send(
                    content, view=view, allowed_mentions=allowed
                )
            except discord.HTTPException as exc:
                logger.warning("Failed to send queue nudge message: %s", exc)
            return

        await self._flush_stale_pings(state)
        if state.ping_message is not None:
            try:
                await state.ping_message.edit(
                    content=content,
                    view=view,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return
            except discord.NotFound:
                state.ping_message = None
            except discord.HTTPException as exc:
                logger.warning("Failed to edit queue nudge message, replacing: %s", exc)
                await self._clear_ping(state)
        try:
            state.ping_message = await channel.send(
                content,
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException as exc:
            logger.warning("Failed to update queue nudge message: %s", exc)

    async def _sweep_queue_expiry(
        self,
        channel: discord.TextChannel,
        state: ChannelPugState,
        *,
        now: float | None = None,
    ) -> None:
        """Check queued players for immunity, nudges, and grace-window expiry."""
        async with state.lock:
            if (
                state.session.phase != PugPhase.QUEUE
                or self.config.queue_expire_timeout <= 0
            ):
                return

            ts = time.time() if now is None else now
            newly_nudged: list[int] = []
            removed_names: list[str] = []
            nudge_changed = False

            # Prune any stale nudge/activity entries for players no longer in the queue
            for uid in list(state.queue_nudge_deadlines.keys()):
                if uid not in state.session.players:
                    state.queue_nudge_deadlines.pop(uid, None)
                    nudge_changed = True
            for uid in list(state.queue_last_active.keys()):
                if uid not in state.session.players:
                    state.queue_last_active.pop(uid, None)

            for uid in list(state.session.players.keys()):
                if uid < 0:
                    continue
                member = channel.guild.get_member(uid)
                if member is not None and is_player_queue_immune(member, self.config):
                    state.queue_last_active[uid] = ts
                    if uid in state.queue_nudge_deadlines:
                        state.queue_nudge_deadlines.pop(uid, None)
                        nudge_changed = True
                    continue

                deadline = state.queue_nudge_deadlines.get(uid)
                if deadline is not None:
                    if ts >= deadline:
                        player = state.session.players.get(uid)
                        try:
                            state.session.remove_player(uid)
                            if player is not None:
                                removed_names.append(player.display_name)
                        except PugError:
                            pass
                        state.queue_nudge_deadlines.pop(uid, None)
                        state.queue_last_active.pop(uid, None)
                        nudge_changed = True
                    continue

                last_active = state.queue_last_active.setdefault(uid, ts)
                if ts - last_active >= self.config.queue_expire_timeout:
                    state.queue_nudge_deadlines[uid] = (
                        int(ts) + self.config.queue_nudge_grace
                    )
                    newly_nudged.append(uid)
                    nudge_changed = True

            if removed_names:
                state.pending_expired_names.extend(removed_names)

            note_names = list(state.pending_expired_names)
            needs_ping_reconcile = (
                nudge_changed
                or bool(state.stale_ping_messages)
                or (not state.queue_nudge_deadlines and state.ping_message is not None)
                or (bool(state.queue_nudge_deadlines) and state.ping_message is None)
            )

        refresh_err: Exception | None = None
        if note_names:
            try:
                await self._refresh_message(
                    channel,
                    state,
                    status_note=f"Expired: {', '.join(note_names)}",
                )
                async with state.lock:
                    if state.pending_expired_names[: len(note_names)] == note_names:
                        del state.pending_expired_names[: len(note_names)]
                    else:
                        state.pending_expired_names.clear()
            except Exception as exc:
                refresh_err = exc
                logger.warning(
                    "Failed to refresh queue embed after expiry in channel %s: %s",
                    channel.id,
                    exc,
                )

        if needs_ping_reconcile:
            async with state.io_lock:
                await self._sync_nudge_message(
                    channel, state, newly_nudged=newly_nudged or None
                )

        if refresh_err is not None:
            raise refresh_err

    def _schedule_queue_expiry(
        self, channel: discord.TextChannel, state: ChannelPugState
    ) -> None:
        """Run periodic queue expiry sweeps while the session is in QUEUE phase."""
        self._cancel_timer(state)
        if self.config.queue_expire_timeout <= 0:
            return

        async def _sweeper() -> None:
            while True:
                try:
                    await asyncio.sleep(30)
                    if state.session.phase != PugPhase.QUEUE:
                        return
                    await self._sweep_queue_expiry(channel, state)
                except asyncio.CancelledError:
                    return
                except Exception:
                    logger.exception(
                        "Queue expiry sweeper error in channel %s; will retry",
                        channel.id,
                    )

        state.timer_task = asyncio.create_task(_sweeper())

    def _clear_draft_tracking(self, state: ChannelPugState) -> None:
        state.draft_pick_deadline = None
        state.draft_pick_index_for_timer = None
        state.draft_class_uids.clear()
        state.draft_class_deadlines.clear()
        state.draft_class_override_unlocked.clear()
        state.draft_notified_keys.clear()

    def _sync_draft_deadlines(
        self, state: ChannelPugState, *, now: float | None = None
    ) -> list[tuple[tuple, int | None, str]]:
        """Update independent draft deadlines and build active ping lines."""
        ts = time.time() if now is None else now
        session = state.session

        if session.can_draft_next_player():
            if state.draft_pick_index_for_timer != session.draft_picks_made:
                state.draft_pick_index_for_timer = session.draft_picks_made
                state.draft_pick_deadline = int(ts) + self.config.draft_pick_timeout
        else:
            state.draft_pick_index_for_timer = None
            state.draft_pick_deadline = None

        for tname in list(state.draft_class_uids.keys()):
            if tname not in session.pending_class_picks:
                state.draft_class_uids.pop(tname, None)
                state.draft_class_deadlines.pop(tname, None)
                state.draft_class_override_unlocked.pop(tname, None)

        for tname, uid in session.pending_class_picks.items():
            if state.draft_class_uids.get(tname) != uid:
                state.draft_class_uids[tname] = uid
                state.draft_class_deadlines[tname] = (
                    int(ts) + self.config.class_pick_timeout
                )
                state.draft_class_override_unlocked[tname] = False

        prompts: list[tuple[tuple, int | None, str]] = []
        if session.can_draft_next_player() and state.draft_pick_deadline is not None:
            team = session.active_team
            cap_id = team.captain_id
            dot = "🔵" if team.name == "BLU" else "🔴"
            key = ("pick", session.draft_picks_made)
            notify_uid = cap_id if (cap_id is not None and cap_id > 0) else None
            line = (
                f"{dot} {self._display_mention(session, cap_id)} — pick a player for "
                f"**{team.name}** (<t:{state.draft_pick_deadline}:R>)"
            )
            prompts.append((key, notify_uid, line))

        for tname in ("BLU", "RED"):
            uid = session.pending_class_picks.get(tname)
            deadline = state.draft_class_deadlines.get(tname)
            if uid is None or deadline is None:
                continue
            dot = "🔵" if tname == "BLU" else "🔴"
            auto_badge = " 🎲" if uid in session.auto_picked_ids else ""
            if state.draft_class_override_unlocked.get(tname):
                cap_id = session.team_by_name(tname).captain_id
                key = ("override", tname, uid)
                notify_uid = cap_id if (cap_id is not None and cap_id > 0) else None
                line = (
                    f"⏱️ {self._display_mention(session, cap_id)} (**{tname}** Override) — "
                    f"pick class for {self._display_mention(session, uid)}{auto_badge} "
                    f"(<t:{deadline}:R>)"
                )
            else:
                key = ("class", tname, uid)
                notify_uid = uid if uid > 0 else None
                line = (
                    f"{dot} {self._display_mention(session, uid)}{auto_badge} — "
                    f"pick your class for **{tname}** (<t:{deadline}:R>)"
                )
            prompts.append((key, notify_uid, line))

        return prompts

    async def _sync_draft_ping_message(
        self,
        channel: discord.TextChannel,
        state: ChannelPugState,
        prompts: list[tuple[tuple, int | None, str]],
    ) -> None:
        if not prompts:
            state.draft_notified_keys.clear()
            await self._clear_ping(state)
            return

        newly_notified = list(
            dict.fromkeys(
                notify_uid
                for key, notify_uid, _ in prompts
                if key not in state.draft_notified_keys and notify_uid is not None
            )
        )
        state.draft_notified_keys = {key for key, _, _ in prompts}
        content = "\n".join(line for _, _, line in prompts)

        if newly_notified:
            await self._clear_ping(state)
            allowed = discord.AllowedMentions(
                users=[discord.Object(id=uid) for uid in newly_notified],
                roles=False,
                everyone=False,
            )
            try:
                state.ping_message = await channel.send(
                    content, allowed_mentions=allowed
                )
            except discord.HTTPException as exc:
                logger.warning("Failed to send draft ping message: %s", exc)
            return

        await self._flush_stale_pings(state)
        if state.ping_message is not None:
            try:
                await state.ping_message.edit(
                    content=content,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return
            except discord.NotFound:
                state.ping_message = None
            except discord.HTTPException as exc:
                logger.warning("Failed to edit draft ping message, replacing: %s", exc)
                await self._clear_ping(state)
        try:
            state.ping_message = await channel.send(
                content, allowed_mentions=discord.AllowedMentions.none()
            )
        except discord.HTTPException as exc:
            logger.warning("Failed to update draft ping message: %s", exc)

    def _schedule_draft_watchdog(
        self, channel: discord.TextChannel, state: ChannelPugState
    ) -> None:
        self._cancel_timer(state)
        deadlines: list[int] = []
        if state.draft_pick_deadline is not None:
            deadlines.append(state.draft_pick_deadline)
        deadlines.extend(state.draft_class_deadlines.values())
        if not deadlines:
            return
        next_deadline = min(deadlines)

        async def _watchdog() -> None:
            try:
                wait_for = max(0.0, next_deadline - time.time())
                await asyncio.sleep(wait_for)
                await self._on_draft_deadline(channel, state)
            except asyncio.CancelledError:
                return
            except Exception:
                logger.exception("Draft watchdog error in channel %s", channel.id)

        state.timer_task = asyncio.create_task(_watchdog())

    async def _on_draft_deadline(
        self, channel: discord.TextChannel, state: ChannelPugState
    ) -> None:
        async with state.lock:
            session = state.session
            if session.phase not in (
                PugPhase.DRAFT_PLAYER_PICK,
                PugPhase.DRAFT_CLASS_PICK,
            ):
                return

            now = time.time()
            notes: list[str] = []

            # 1. Resolve expired class picks / captain overrides
            for tname in ("BLU", "RED"):
                deadline = state.draft_class_deadlines.get(tname)
                if (
                    tname in session.pending_class_picks
                    and deadline is not None
                    and now >= deadline - 0.5
                ):
                    if state.draft_class_override_unlocked.get(tname):
                        player, chosen = session.auto_pick_drafted_class(
                            team_name=tname
                        )
                        notes.append(f"🎲 Auto-picked {player.display_name} → {chosen.value}")
                    else:
                        state.draft_class_override_unlocked[tname] = True
                        state.draft_class_deadlines[tname] = (
                            int(now) + self.config.class_pick_timeout
                        )

            # 2. Resolve expired captain player pick
            if (
                session.can_draft_next_player()
                and state.draft_pick_deadline is not None
                and now >= state.draft_pick_deadline - 0.5
            ):
                chosen = session.auto_draft_player()
                notes.append(f"🎲 Captain timed out — auto-picked {chosen.display_name}")

            plan = self._prepare_phase_locked(
                channel,
                state,
                status_note=" • ".join(notes) if notes else None,
            )
        await self._apply_phase_io(channel, state, plan)

    def _prepare_phase_locked(
        self,
        channel: discord.TextChannel,
        state: ChannelPugState,
        *,
        status_note: str | None = None,
    ) -> _PhaseIOPlan:
        """Synchronously configure timers/deadlines for `state.session.phase` under `state.lock`."""
        session = state.session
        state.phase_seq += 1
        phase_seq = state.phase_seq
        state.captain_override_unlocked = False
        self._cancel_timer(state)
        state.queue_nudge_deadlines.clear()
        state.pending_expired_names.clear()

        in_draft = session.phase in (
            PugPhase.DRAFT_PLAYER_PICK,
            PugPhase.DRAFT_CLASS_PICK,
        )
        if not in_draft:
            self._clear_draft_tracking(state)

        if session.phase in (
            PugPhase.READY_UP,
            PugPhase.MAP_VOTE,
            PugPhase.CAPTAIN_VOLUNTEER,
            PugPhase.CAPTAIN_CLASS_PICK,
        ):
            self._refresh_session_roles(channel.guild, session)

        ch_name = getattr(channel, "name", str(channel.id))
        logger.info(
            "PUG phase -> %s in #%s (%d/%d players%s)",
            session.phase.value,
            ch_name,
            len(session.players),
            session.max_players,
            f", note={status_note!r}" if status_note else "",
        )

        ping: str | None = None
        draft_prompts: list[tuple[tuple, int | None, str]] | None = None
        should_book = False

        if session.phase == PugPhase.QUEUE:
            now = time.time()
            state.queue_last_active = {
                uid: now for uid in session.players if uid > 0
            }
            self._schedule_queue_expiry(channel, state)

        elif session.phase == PugPhase.READY_UP:
            self.planner.suppress_imminent_reminders(channel.guild.id)
            self._schedule_phase_timer(
                channel,
                state,
                self.config.ready_up_timeout,
                self._on_ready_timeout,
            )
            unready_real_ids = [
                uid
                for uid in session.players
                if uid > 0 and uid not in session.ready_ids
            ]
            if unready_real_ids:
                ping = (
                    f"🔔 **Ready up!** "
                    f"{' '.join(f'<@{uid}>' for uid in unready_real_ids)}"
                )

        elif session.phase == PugPhase.MODE_VOTE:
            self._schedule_phase_timer(
                channel,
                state,
                self.config.mode_vote_timeout,
                self._on_mode_vote_timeout,
            )

        elif session.phase == PugPhase.CAPTAIN_VOLUNTEER:
            self._schedule_phase_timer(
                channel,
                state,
                self.config.captain_volunteer_timeout,
                self._on_captain_volunteer_timeout,
            )

        elif session.phase == PugPhase.CAPTAIN_CLASS_PICK:
            self._schedule_phase_timer(
                channel,
                state,
                self.config.draft_pick_timeout,
                self._on_captain_class_timeout,
            )
            real_caps = [
                uid
                for uid in (session.blu.captain_id, session.red.captain_id)
                if uid is not None and uid > 0
            ]
            if real_caps:
                blu_label = self._display_mention(session, session.blu.captain_id)
                red_label = self._display_mention(session, session.red.captain_id)
                ping = f"👑 {blu_label} (**BLU**) & {red_label} (**RED**) — pick your classes above!"

        elif in_draft:
            draft_prompts = self._sync_draft_deadlines(state)
            self._schedule_draft_watchdog(channel, state)

        elif session.phase == PugPhase.MAP_VOTE:
            self._schedule_phase_timer(
                channel,
                state,
                self.config.map_vote_timeout,
                self._on_map_vote_timeout,
            )
            real_ids = [uid for uid in session.players if uid > 0]
            if real_ids:
                ping = f"🗺️ **Map vote!** {' '.join(f'<@{uid}>' for uid in real_ids)}"

        elif session.phase == PugPhase.BOOKING:
            should_book = True

        # Clear any stale pending non-urgent refresh so this phase transition renders cleanly
        state.refresh_dirty = False
        state.refresh_urgent = False
        state.refresh_keep_view = True
        state.refresh_status_note = None
        state.refresh_has_status_note = False
        state.refresh_wakeup.set()

        should_drive_sim = bool(
            self.config.dev_mode and any(uid < 0 for uid in session.players)
        )
        return _PhaseIOPlan(
            phase=session.phase,
            phase_seq=phase_seq,
            status_note=status_note,
            ping=ping,
            draft_prompts=draft_prompts,
            should_book=should_book,
            should_drive_sim=should_drive_sim,
        )

    async def _apply_phase_io(
        self,
        channel: discord.TextChannel,
        state: ChannelPugState,
        plan: _PhaseIOPlan,
    ) -> None:
        """Perform Discord message/ping I/O for a phase transition outside `state.lock`."""
        async with state.io_lock:
            if state.phase_seq != plan.phase_seq:
                return
            await self._refresh_message_unlocked(
                channel,
                state,
                status_note=plan.status_note,
                keep_view=False,
                urgent_presence=True,
            )
            if state.phase_seq != plan.phase_seq:
                return
            if plan.draft_prompts is not None:
                await self._sync_draft_ping_message(channel, state, plan.draft_prompts)
            else:
                await self._set_ping(channel, state, plan.ping)

        if plan.phase in (PugPhase.MODE_VOTE, PugPhase.MAP_VOTE):
            await self.planner.on_pug_started(channel.guild)
        if plan.should_book and state.phase_seq == plan.phase_seq:
            asyncio.create_task(self._book_and_go_live(channel, state))
        if plan.should_drive_sim and state.phase_seq == plan.phase_seq:
            asyncio.create_task(self._drive_sim_players(channel, state))

    async def _enter_phase(
        self,
        channel: discord.TextChannel,
        state: ChannelPugState,
        *,
        status_note: str | None = None,
    ) -> None:
        """Start timers/pings for whatever phase `state.session` just entered."""
        plan = self._prepare_phase_locked(channel, state, status_note=status_note)
        await self._apply_phase_io(channel, state, plan)

    # ------------------------------------------------------------------
    # Timer Callbacks
    # ------------------------------------------------------------------

    async def _finalize_ready_up_revert_locked(
        self,
        channel: discord.TextChannel,
        state: ChannelPugState,
        *,
        base_note: str | None,
    ) -> tuple[_PhaseIOPlan, ChannelPugState | None, bool, bool]:
        """Backfill from Next Queue (FIFO) after Ready-Up reverts to QUEUE.

        Caller must hold `state.lock`. Returns `(plan, next_q, collapse_next_q, refresh_next_q)`.
        """
        next_q = self.channels.get(channel.id)
        collapse_next_q = False
        refresh_next_q = False
        status_note = base_note

        if (
            next_q is not None
            and next_q is not state
            and next_q.session.phase == PugPhase.QUEUE
        ):
            async with next_q.lock:
                backfilled: list[Player] = []
                for uid in list(next_q.session.players.keys()):
                    if state.session.phase != PugPhase.QUEUE:
                        break
                    if uid in state.session.players:
                        continue
                    player = next_q.session.players.pop(uid)
                    carried_auto_ready = next_q.session.auto_ready_until.pop(
                        uid, None
                    )
                    next_q.session.auto_ready_ids.discard(uid)
                    next_q.queue_last_active.pop(uid, None)
                    next_q.queue_nudge_deadlines.pop(uid, None)
                    if len(state.session.players) + 1 >= state.session.max_players:
                        self._refresh_session_roles(channel.guild, state.session)
                    state.session.add_player(
                        player,
                        grant_auto_ready=False,
                        auto_ready_until=carried_auto_ready,
                    )
                    backfilled.append(player)

                if backfilled:
                    bf_names = ", ".join(p.display_name for p in backfilled)
                    bf_note = f"Backfilled: {bf_names}"
                    status_note = f"{base_note} • {bf_note}" if base_note else bf_note

                if state.session.phase != PugPhase.QUEUE:
                    refresh_next_q = True
                    if state.session.phase in (
                        PugPhase.MODE_VOTE,
                        PugPhase.MAP_VOTE,
                    ):
                        extra_parts = ["All players auto-readied"]
                        if state.session.phase == PugPhase.MAP_VOTE:
                            extra_parts.append(
                                self._format_auto_mode_note(state.session)
                            )
                        extra_note = " • ".join(extra_parts)
                        status_note = (
                            f"{status_note} • {extra_note}"
                            if status_note
                            else extra_note
                        )
                else:
                    self._cancel_tasks(next_q)
                    next_q.session.phase = PugPhase.CANCELLED
                    next_q.phase_seq += 1
                    if next_q.fill_pings:
                        state.fill_pings.extend(next_q.fill_pings)
                        next_q.fill_pings.clear()
                    if self.live_matches.get(channel.id) is state:
                        self.live_matches.pop(channel.id, None)
                    self.channels[channel.id] = state
                    collapse_next_q = True
        else:
            if self.live_matches.get(channel.id) is state:
                self.live_matches.pop(channel.id, None)
                self.channels[channel.id] = state
            next_q = None

        plan = self._prepare_phase_locked(channel, state, status_note=status_note)
        return plan, next_q, collapse_next_q, refresh_next_q

    async def _apply_ready_up_revert_io(
        self,
        channel: discord.TextChannel,
        state: ChannelPugState,
        plan: _PhaseIOPlan,
        next_q: ChannelPugState | None,
        collapse_next_q: bool,
        refresh_next_q: bool,
    ) -> None:
        if collapse_next_q and next_q is not None:
            async with next_q.io_lock:
                await self._clear_ping(next_q)
                await self._delete_message_safely(next_q, channel_id=channel.id)
        elif refresh_next_q and next_q is not None:
            await self._refresh_message(channel, next_q)
            if next_q.ping_message is not None or next_q.stale_ping_messages:
                async with next_q.io_lock:
                    await self._sync_nudge_message(channel, next_q)
        await self._apply_phase_io(channel, state, plan)

    async def _on_ready_timeout(
        self, channel: discord.TextChannel, state: ChannelPugState
    ) -> None:
        async with state.lock:
            if state.session.phase != PugPhase.READY_UP:
                return
            dropped = state.session.resolve_ready_timeout()
            names = ", ".join(p.display_name for p in dropped)
            plan, next_q, collapse_next_q, refresh_next_q = (
                await self._finalize_ready_up_revert_locked(
                    channel,
                    state,
                    base_note=f"Dropped: {names}" if names else None,
                )
            )
        await self._apply_ready_up_revert_io(
            channel, state, plan, next_q, collapse_next_q, refresh_next_q
        )

    async def _on_mode_vote_timeout(
        self, channel: discord.TextChannel, state: ChannelPugState
    ) -> None:
        async with state.lock:
            if state.session.phase != PugPhase.MODE_VOTE:
                return
            chosen = state.session.finalize_mode_vote()
            plan = self._prepare_phase_locked(
                channel,
                state,
                status_note=f"Mode: {chosen.value.title()}",
            )
        await self._apply_phase_io(channel, state, plan)

    async def _on_captain_volunteer_timeout(
        self, channel: discord.TextChannel, state: ChannelPugState
    ) -> None:
        async with state.lock:
            if state.session.phase != PugPhase.CAPTAIN_VOLUNTEER:
                return
            state.session.finalize_captains()
            plan = self._prepare_phase_locked(channel, state)
        await self._apply_phase_io(channel, state, plan)

    async def _on_captain_class_timeout(
        self, channel: discord.TextChannel, state: ChannelPugState
    ) -> None:
        async with state.lock:
            if state.session.phase != PugPhase.CAPTAIN_CLASS_PICK:
                return
            picked = state.session.auto_pick_captain_classes()
            summary = ", ".join(f"{p.display_name} → {c.value}" for p, c in picked)
            plan = self._prepare_phase_locked(
                channel,
                state,
                status_note=f"Auto-picked: {summary}" if summary else None,
            )
        await self._apply_phase_io(channel, state, plan)

    async def _on_map_vote_timeout(
        self, channel: discord.TextChannel, state: ChannelPugState
    ) -> None:
        async with state.lock:
            if state.session.phase != PugPhase.MAP_VOTE:
                return
            state.session.finalize_map_vote()
            plan = self._prepare_phase_locked(channel, state)
        await self._apply_phase_io(channel, state, plan)

    # ------------------------------------------------------------------
    # Server Booking, RCON Reuse, DM Distribution & Match-End Monitor
    # ------------------------------------------------------------------

    async def _try_extend_server(
        self,
        server: ServerInfo,
        *,
        current_ends_at: datetime | None = None,
    ) -> tuple[bool, datetime | None, str | None]:
        """Attempt to extend an active serveme.tf reservation.

        Returns `(extended, latest_ends_at, error_message)`.
        """
        prev_ends_at = current_ends_at or server.ends_at
        try:
            new_ends_at = await self.serveme.extend_reservation(server.reservation_id)
        except ServemeAPIError as exc:
            return False, prev_ends_at, str(exc)

        if new_ends_at is None:
            _, new_ends_at = await self.serveme.check_reservation(server.reservation_id)

        if new_ends_at is not None and (
            prev_ends_at is None or new_ends_at > prev_ends_at
        ):
            server.ends_at = new_ends_at
            return True, new_ends_at, None

        return False, new_ends_at or prev_ends_at, "Reservation end time did not increase."

    async def _book_and_go_live(
        self, channel: discord.TextChannel, state: ChannelPugState
    ) -> None:
        async with state.lock:
            session = state.session
            if session.phase != PugPhase.BOOKING or not session.selected_map:
                return
            winning_map = session.selected_map
            config_keyword = self.config.config_keyword_for_map(winning_map)
            existing = (
                self.active_servers.get(channel.id)
                if self.config.reuse_server
                else None
            )

        server: ServerInfo | None = None
        reused = False

        # 0. Mock booking when MOCK_SERVEME=true (solo testing)
        if self.config.mock_serveme:
            if existing is not None:
                server = existing
                reused = True
            else:
                server = ServerInfo(
                    reservation_id=99999,
                    server_name="AU Sydney #1 (SIMULATED)",
                    ip_and_port="127.0.0.1:27015",
                    password="sim_password",
                    rcon="sim_rcon",
                    stv_connect="connect 127.0.0.1:27020; password sim_stv",
                    sdr_ip_and_port="162.254.199.10:42808",
                    sdr_stv_connect="connect 162.254.199.10:42809; password sim_stv",
                )
                self.active_servers[channel.id] = server

        # 1. Try reusing an existing active server via Source RCON (when enabled)
        if server is None and existing is not None:
            running, ends_at = await self.serveme.check_reservation(
                existing.reservation_id
            )
            if running:
                if ends_at is not None:
                    existing.ends_at = ends_at
                rem = remaining_minutes(existing.ends_at)
                if (
                    self.config.auto_extend_server
                    and rem is not None
                    and rem < self._reuse_extend_threshold_minutes
                ):
                    extended, new_ends_at, err = await self._try_extend_server(
                        existing, current_ends_at=existing.ends_at
                    )
                    if extended and new_ends_at is not None:
                        rem = remaining_minutes(new_ends_at)
                        logger.info(
                            "Extended reservation %s (%s) before reuse until %s",
                            existing.reservation_id,
                            existing.server_name,
                            new_ends_at.isoformat(),
                        )
                    elif err:
                        logger.warning(
                            "Could not extend reservation %s (%s) before reuse: %s",
                            existing.reservation_id,
                            existing.server_name,
                            err,
                        )

                if rem is None or rem >= self._reuse_min_minutes:
                    try:
                        await self.rcon.configure_for_map(
                            existing, winning_map, config_keyword
                        )
                        server = existing
                        reused = True
                    except RconError as exc:
                        logger.warning(
                            "RCON reuse failed for reservation %s, booking fresh: %s",
                            existing.reservation_id,
                            exc,
                        )
                else:
                    logger.info(
                        "Reservation %s (%s) only has %.1f min left and could not be extended; booking fresh.",
                        existing.reservation_id,
                        existing.server_name,
                        rem,
                    )
                    try:
                        await self.serveme.end_reservation(existing.reservation_id)
                    except ServemeAPIError as exc:
                        logger.warning(
                            "Failed to end expiring reservation %s before rebooking: %s",
                            existing.reservation_id,
                            exc,
                        )
            if server is None:
                self.active_servers.pop(channel.id, None)

        # 2. Otherwise book a fresh server via au.serveme.tf
        if server is None:
            try:
                server = await self.serveme.book_server(
                    winning_map,
                    config_keyword,
                    preferred_server_prefix=self.config.preferred_server_prefix,
                    whitelist_keyword=self.config.hl_whitelist_keyword,
                )
                self.active_servers[channel.id] = server
            except ServemeAPIError as exc:
                logger.error("Failed to book server: %s", exc)
                err_text = str(exc)[:1500]
                await channel.send(
                    f"❌ **Failed to book `au.serveme.tf` server:** {err_text}\n"
                    "You can book manually or run `/pug cancel` to reset the queue."
                )
                return

        async with state.lock:
            if state.session.phase != PugPhase.BOOKING:
                # Host cancelled while booking was in flight
                return
            state.reused_server = reused
            state.session.mark_live(server)
            state.phase_seq += 1
            if self.channels.get(channel.id) is state:
                self.channels.pop(channel.id, None)
            self.live_matches[channel.id] = state
            real_ids = [uid for uid in state.session.players if uid > 0]
            self._cancel_monitor(state)
            if not self.config.mock_serveme:
                seq = self.match_counters.get(channel.id, 0) + 1
                self.match_counters[channel.id] = seq
                log_title = f"FrogPUG #{server.reservation_id}-{seq}"
                state.monitor_task = asyncio.create_task(
                    self._monitor_live_match(
                        channel,
                        state,
                        server,
                        log_title=log_title,
                        winning_map=winning_map,
                        config_keyword=config_keyword if reused else None,
                    )
                )

        logger.info(
            "PUG live in #%s on %s (map=%s, reused=%s)",
            getattr(channel, "name", str(channel.id)),
            server.server_name,
            winning_map,
            reused,
        )

        live_ping = (
            f"🚀 **Server is live ({winning_map})!** Click **Connect** above. "
            f"{' '.join(f'<@{uid}>' for uid in real_ids)}"
            if real_ids
            else None
        )
        async with state.io_lock:
            await self._refresh_message_unlocked(
                channel, state, urgent_presence=True
            )
            await self._set_ping(channel, state, live_ping)

        # 3. Move players in Lobby VC -> BLU / RED VCs (or defer until SRCDS match start)
        if (
            self.config.vc_move_mode == "match_start"
            and self._uses_rcon_log_stream()
        ):
            logger.info(
                "Deferring BLU/RED VC move until SRCDS match start (map=%s)",
                winning_map,
            )
        else:
            moved = await move_teams_to_vc(channel.guild, state.session, self.config)
            if moved:
                logger.info("Moved %d players into BLU/RED VCs", moved)

        # 4. Optionally DM connect string to all participants
        if self.config.dm_connect:
            failed_dms = await self._dm_connect_strings(
                channel.guild, state.session, server
            )
            if failed_dms:
                mentions = " ".join(f"<@{uid}>" for uid in failed_dms)
                await channel.send(
                    f"📬 DMs closed for {mentions} — click **Connect** above.",
                    delete_after=60,
                )

        # 5. Reposition existing held Next Queue to the bottom below LIVE (or open a fresh one)
        if (
            self.live_matches.get(channel.id) is state
            and state.session.phase == PugPhase.LIVE
        ):
            queue_state = self.channels.get(channel.id)
            if queue_state is not None and queue_state.session.phase == PugPhase.QUEUE:
                await self._reposition_queue_to_bottom(channel, queue_state)
            elif channel.id not in self.channels:
                await self.open_new_queue(channel, defer_ready_up=True)

    async def _dm_connect_strings(
        self, guild: discord.Guild, session: PugSession, server: ServerInfo
    ) -> list[int]:
        failed: list[int] = []

        async def _send_one(user_id: int) -> None:
            team_name = "BLU" if session.blu.has_player(user_id) else "RED"
            cls = (
                session.blu.class_of(user_id)
                if team_name == "BLU"
                else session.red.class_of(user_id)
            )
            cls_label = cls.value if cls else "Player"
            msg = (
                f"**Highlander PUG** — `{session.selected_map}` • **{team_name}** ({cls_label})\n"
                f"{self._format_connect_block(server)}"
            )

            member = guild.get_member(user_id)
            if member is None:
                failed.append(user_id)
                return
            try:
                await member.send(msg)
            except (discord.Forbidden, discord.HTTPException):
                failed.append(user_id)

        real_ids = [uid for uid in session.players if uid > 0]
        await asyncio.gather(*(_send_one(uid) for uid in real_ids))
        return failed

    async def _drive_sim_players(
        self, channel: discord.TextChannel, state: ChannelPugState
    ) -> None:
        """Automatically perform actions for simulated players (user_id < 0) in DEV_MODE."""
        try:
            await asyncio.sleep(1.5)
            async with state.lock:
                session = state.session
                sim_ids = [uid for uid in session.players if uid < 0]
                if not sim_ids:
                    return

                prev_phase = session.phase
                prev_pending = dict(session.pending_class_picks)
                prev_picks = session.draft_picks_made
                acted = False

                if session.phase == PugPhase.READY_UP:
                    for uid in sim_ids:
                        if uid not in session.ready_ids and session.phase == PugPhase.READY_UP:
                            session.mark_ready(uid)
                            acted = True

                elif session.phase == PugPhase.MODE_VOTE:
                    # Cast all sim votes alternating R/U (ceil(M/2) R, floor(M/2) U):
                    # neither side has majority yet, and your single vote decides the exact mode!
                    for idx, uid in enumerate(sim_ids):
                        if uid not in session.mode_votes and session.phase == PugPhase.MODE_VOTE:
                            vote = PugMode.RESTRICTED if idx % 2 == 0 else PugMode.UNRESTRICTED
                            session.cast_mode_vote(uid, vote)
                            acted = True

                elif session.phase == PugPhase.CAPTAIN_VOLUNTEER:
                    # One eligible non-Tadpole sim player volunteers, leaving the second slot open for you
                    eligible_sim = [
                        uid
                        for uid in sim_ids
                        if not session.players[uid].is_tadpole
                        and not session.players[uid].is_captain_banned
                    ]
                    if eligible_sim and not any(
                        uid < 0 for uid in session.captain_volunteers
                    ):
                        session.volunteer_captain(eligible_sim[0])
                        acted = True

                elif session.phase == PugPhase.CAPTAIN_CLASS_PICK:
                    for team in (session.blu, session.red):
                        cap_id = team.captain_id
                        if (
                            cap_id is not None
                            and cap_id < 0
                            and not team.has_player(cap_id)
                            and session.phase == PugPhase.CAPTAIN_CLASS_PICK
                        ):
                            allowed, _ = session.eligible_classes_for(
                                session.players[cap_id], team, is_captain_pick=True
                            )
                            session.pick_captain_class(cap_id, random.choice(allowed))
                            acted = True

                elif session.phase in (
                    PugPhase.DRAFT_PLAYER_PICK,
                    PugPhase.DRAFT_CLASS_PICK,
                ):
                    # Drive any sim pending class picks (or sim captain overrides)
                    for tname, pending in list(session.pending_class_picks.items()):
                        team = session.team_by_name(tname)
                        cap_id = team.captain_id
                        if pending < 0:
                            allowed, _ = session.eligible_classes_for(
                                session.players[pending],
                                team,
                                is_captain_pick=False,
                            )
                            session.pick_drafted_class(
                                pending, random.choice(allowed), team_name=tname
                            )
                            acted = True
                        elif (
                            state.draft_class_override_unlocked.get(tname)
                            and cap_id is not None
                            and cap_id < 0
                        ):
                            allowed, _ = session.eligible_classes_for(
                                session.players[pending],
                                team,
                                is_captain_pick=False,
                            )
                            session.pick_drafted_class(
                                cap_id,
                                random.choice(allowed),
                                team_name=tname,
                                allow_captain_override=True,
                            )
                            acted = True

                    # Drive sim captain player pick if drafting is open
                    if session.can_draft_next_player():
                        cap_id = session.active_team.captain_id
                        if cap_id is not None and cap_id < 0:
                            _, eligible = session.eligible_draft_players()
                            if eligible:
                                session.draft_player(cap_id, eligible[0].user_id)
                                acted = True

                elif session.phase == PugPhase.MAP_VOTE:
                    # Spread sim votes across up to 4 votable maps while waiting for human voters
                    votable = [
                        m
                        for m in session.map_pool
                        if session.map_recency_info(m)[0] > 0.0
                    ]
                    spread = min(4, len(votable))
                    for idx, uid in enumerate(sim_ids):
                        if (
                            spread > 0
                            and uid not in session.map_votes
                            and session.phase == PugPhase.MAP_VOTE
                        ):
                            session.cast_map_vote(uid, votable[idx % spread])
                            acted = True

                if not acted:
                    return

                plan: _PhaseIOPlan | None = None
                if (
                    session.phase != prev_phase
                    or session.pending_class_picks != prev_pending
                    or session.draft_picks_made != prev_picks
                ):
                    auto_note = (
                        self._format_auto_mode_note(session)
                        if prev_phase == PugPhase.READY_UP
                        and session.phase == PugPhase.MAP_VOTE
                        else None
                    )
                    plan = self._prepare_phase_locked(
                        channel, state, status_note=auto_note
                    )

            if plan is not None:
                await self._apply_phase_io(channel, state, plan)
            else:
                await self._refresh_message(channel, state)
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("Simulation driver error in channel %s", channel.id)

    def _uses_rcon_log_stream(self) -> bool:
        """Return True if SRCDS UDP log streaming is enabled and configured."""
        return (
            not self.config.mock_serveme
            and self.log_listener is not None
            and bool(self.config.rcon_log_host)
            and self.config.rcon_log_port > 0
            and self.config.vc_move_mode in {"log_only", "match_start"}
        )

    async def _monitor_live_match(
        self,
        channel: discord.TextChannel,
        state: ChannelPugState,
        server: ServerInfo,
        *,
        log_title: str,
        winning_map: str,
        config_keyword: str | None = None,
    ) -> None:
        """Detect match start (UDP logs) and match completion via logs.tf, serveme.tf, and RCON."""
        log_stream_attached = False
        log_stream_failed = False
        match_start_detected = False
        vc_moved_on_start = False
        attached_at = 0.0

        async def _on_srcds_log(message: str) -> None:
            nonlocal match_start_detected, vc_moved_on_start
            if state.session.phase != PugPhase.LIVE:
                return
            elapsed = max(0.0, time.monotonic() - attached_at)
            if is_diagnostic_log_event(message):
                logger.info(
                    "SRCDS log [%s | +%.1fs]: %s",
                    server.server_name,
                    elapsed,
                    message,
                )
            trigger = classify_match_start_event(message)
            if trigger is None or match_start_detected:
                return
            match_start_detected = True
            if self.config.vc_move_mode == "log_only":
                logger.info(
                    "[log_only] Match start detected on %s via %r (+%.1fs); would move teams to VC now.",
                    server.server_name,
                    trigger,
                    elapsed,
                )
            elif self.config.vc_move_mode == "match_start" and not vc_moved_on_start:
                vc_moved_on_start = True
                logger.info(
                    "Match start detected on %s via %r (+%.1fs); moving teams to VC.",
                    server.server_name,
                    trigger,
                    elapsed,
                )
                moved = await move_teams_to_vc(
                    channel.guild, state.session, self.config
                )
                if moved:
                    logger.info(
                        "Moved %d players into BLU/RED VCs on match start", moved
                    )

        try:
            started_at = int(time.time())
            tag_applied = False
            armed = False
            low_streak = 0
            arm_threshold = (
                1 if self.config.dev_mode else max(2, state.session.team_size)
            )
            last_extend_attempt: float | None = None
            extend_warned_ends_at: datetime | None = None

            # Give the server ~15s to finish booting or completing changelevel
            if self._live_monitor_initial_delay > 0:
                await asyncio.sleep(self._live_monitor_initial_delay)

            while state.session.phase == PugPhase.LIVE:
                # Populate finalized Valve SDR IP/port once the server finishes booting
                if server.sdr_ip_and_port is None:
                    if await self.serveme.refresh_sdr_info(server):
                        if state.session.phase == PugPhase.LIVE:
                            await self._refresh_message(channel, state)

                # Apply unique logstf_title (and re-exec config after changelevel on reuse)
                if not tag_applied:
                    try:
                        await self.rcon.set_logstf_tag(
                            server,
                            log_title,
                            config_name=config_keyword,
                            team_size=state.session.team_size,
                            readymode=self.config.tournament_readymode,
                        )
                        tag_applied = True
                        logger.info(
                            "Applied LogsTF title %r on %s",
                            log_title,
                            server.server_name,
                        )
                    except RconError as exc:
                        logger.debug(
                            "Waiting for RCON to set logstf_title on %s: %s",
                            server.server_name,
                            exc,
                        )

                # Attach SRCDS UDP log listener once tournament setup has been applied
                if (
                    tag_applied
                    and self._uses_rcon_log_stream()
                    and not log_stream_attached
                    and not log_stream_failed
                    and self.log_listener is not None
                ):
                    try:
                        await self.log_listener.start()
                        secret = await self.rcon.get_logsecret(server)
                        attached_at = time.monotonic()
                        await self.log_listener.register(
                            channel.id,
                            server.host,
                            server.port,
                            secret=secret,
                            on_message=_on_srcds_log,
                        )
                        await self.rcon.add_logaddress(
                            server,
                            self.config.rcon_log_host,
                            self.config.rcon_log_port,
                        )
                        log_stream_attached = True
                        logger.info(
                            "Attached SRCDS UDP log listener on %s -> %s:%d (secret=%s, mode=%s)",
                            server.server_name,
                            self.config.rcon_log_host,
                            self.config.rcon_log_port,
                            bool(secret),
                            self.config.vc_move_mode,
                        )
                    except OSError as exc:
                        log_stream_failed = True
                        self.log_listener.unregister(channel.id)
                        logger.warning(
                            "Failed to bind SRCDS UDP log listener on port %d: %s",
                            self.config.rcon_log_port,
                            exc,
                        )
                        if (
                            self.config.vc_move_mode == "match_start"
                            and not vc_moved_on_start
                        ):
                            vc_moved_on_start = True
                            moved = await move_teams_to_vc(
                                channel.guild, state.session, self.config
                            )
                            if moved:
                                logger.info(
                                    "Fallback: moved %d players into BLU/RED VCs",
                                    moved,
                                )
                    except RconError as exc:
                        self.log_listener.unregister(channel.id)
                        logger.warning(
                            "Failed to attach logaddress_add on %s: %s",
                            server.server_name,
                            exc,
                        )

                # Primary signal: logs.tf upload (works even if players stay on the server!)
                if tag_applied:
                    match_log = await self.logstf.find_match_log(
                        log_title,
                        map_name=winning_map,
                        min_date=started_at - 60,
                    )
                    if match_log is not None:
                        await self.finish_live_pug(
                            channel,
                            reason=f"📊 **Logs:** {match_log.url}",
                        )
                        return

                # Backup signal 1: serveme.tf reservation status & auto-extend
                running, ends_at = await self.serveme.check_reservation(
                    server.reservation_id
                )
                if ends_at is not None:
                    server.ends_at = ends_at
                rem = remaining_minutes(server.ends_at)
                if not running or (rem is not None and rem < 1):
                    self.active_servers.pop(channel.id, None)
                    await self.finish_live_pug(
                        channel,
                        reason="Server reservation expired.",
                    )
                    return

                if (
                    self.config.auto_extend_server
                    and rem is not None
                    and rem < self._live_extend_threshold_minutes
                ):
                    now_mono = time.monotonic()
                    if (
                        last_extend_attempt is None
                        or (now_mono - last_extend_attempt)
                        >= self._extend_retry_cooldown
                    ):
                        last_extend_attempt = now_mono
                        extended, new_ends_at, err = await self._try_extend_server(
                            server, current_ends_at=server.ends_at
                        )
                        if extended and new_ends_at is not None:
                            last_extend_attempt = None
                            extend_warned_ends_at = None
                            logger.info(
                                "Auto-extended live reservation %s (%s) until %s",
                                server.reservation_id,
                                server.server_name,
                                new_ends_at.isoformat(),
                            )
                        else:
                            logger.warning(
                                "Failed to auto-extend live reservation %s (%s): %s",
                                server.reservation_id,
                                server.server_name,
                                err,
                            )
                            if (
                                server.ends_at is not None
                                and extend_warned_ends_at != server.ends_at
                            ):
                                extend_warned_ends_at = server.ends_at
                                try:
                                    await channel.send(
                                        f"⏱️ Could not auto-extend **{server.server_name}** — "
                                        f"reservation ends <t:{int(server.ends_at.timestamp())}:R>."
                                    )
                                except discord.HTTPException as exc:
                                    logger.warning(
                                        "Failed to send auto-extend warning: %s", exc
                                    )

                # Backup signal 2: empty server after grace period (e.g. abandoned match)
                if time.time() - started_at >= self.config.match_start_grace_seconds:
                    try:
                        humans = await self.rcon.get_human_player_count(server)
                    except RconError:
                        humans = None

                    if humans is not None:
                        if humans >= arm_threshold:
                            armed = True
                            low_streak = 0
                        elif armed and humans <= self.config.match_end_min_players:
                            low_streak += 1
                            if low_streak >= self.config.match_end_consecutive_checks:
                                await self.finish_live_pug(
                                    channel,
                                    reason="Server empty — match ended.",
                                )
                                return
                        else:
                            low_streak = 0

                await asyncio.sleep(self.config.match_poll_interval)
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("Live match monitor crashed in channel %s", channel.id)
        finally:
            if self.log_listener is not None:
                self.log_listener.unregister(channel.id)
            if log_stream_attached:
                try:
                    await self.rcon.remove_logaddress(
                        server,
                        self.config.rcon_log_host,
                        self.config.rcon_log_port,
                    )
                except (RconError, asyncio.CancelledError, Exception) as exc:
                    logger.debug(
                        "Could not remove logaddress on %s during monitor cleanup: %s",
                        server.server_name,
                        exc,
                    )

    async def _release_or_open_next_queue(
        self,
        channel: discord.TextChannel,
        *,
        status_note: str | None = None,
        open_if_missing: bool = True,
    ) -> PugPhase | None:
        """Promote an existing held Next Queue after a live match ends, or open a fresh queue."""
        queue_state = self.channels.get(channel.id)
        if queue_state is not None and queue_state.session.phase == PugPhase.QUEUE:
            plan: _PhaseIOPlan | None = None
            new_phase: PugPhase | None = None
            async with queue_state.lock:
                if queue_state.session.phase == PugPhase.QUEUE:
                    queue_state.session.prev_med_ids = frozenset(
                        self.history.get_prev_med_ids(channel.guild.id)
                    )
                    raw_recent = self.history.get_recent_maps(channel.guild.id)
                    queue_state.session.recent_maps = (
                        tuple(raw_recent)
                        if isinstance(raw_recent, (list, tuple))
                        else ()
                    )
                    prev_phase = queue_state.session.phase
                    if len(queue_state.session.players) >= queue_state.session.max_players:
                        self._refresh_session_roles(channel.guild, queue_state.session)
                    new_phase = queue_state.session.release_queue_hold()
                    if new_phase != prev_phase:
                        auto_note: str | None = None
                        if new_phase == PugPhase.MAP_VOTE:
                            auto_note = (
                                f"All players auto-readied • "
                                f"{self._format_auto_mode_note(queue_state.session)}"
                            )
                        elif new_phase == PugPhase.MODE_VOTE:
                            auto_note = "All players auto-readied"
                        plan = self._prepare_phase_locked(
                            channel, queue_state, status_note=auto_note
                        )
            if new_phase is None:
                return queue_state.session.phase
            if plan is not None:
                if new_phase in (
                    PugPhase.READY_UP,
                    PugPhase.MODE_VOTE,
                    PugPhase.MAP_VOTE,
                ):
                    await self._promote_to_ready_up_and_open_next_queue(
                        channel, queue_state, plan
                    )
                else:
                    await self._apply_phase_io(channel, queue_state, plan)
            else:
                await self._refresh_message(
                    channel,
                    queue_state,
                    status_note=status_note,
                    urgent_presence=True,
                )
            return new_phase

        if open_if_missing:
            await self.open_new_queue(channel, status_note=status_note)
            return PugPhase.QUEUE

        self._schedule_presence_sync(channel, urgent=True)
        return None

    async def finish_live_pug(
        self, channel: discord.TextChannel, *, reason: str
    ) -> None:
        """Save Med history, return players to Lobby VC, keep server alive, and promote/reopen queue."""
        state = self.live_matches.get(channel.id)
        if state is None:
            return

        old_server: ServerInfo | None = None
        async with state.lock:
            if (
                self.live_matches.get(channel.id) is not state
                or state.session.phase != PugPhase.LIVE
            ):
                return
            self.live_matches.pop(channel.id, None)
            self._cancel_tasks(state)

            has_sim_players = any(uid < 0 for uid in state.session.players)
            if not has_sim_players:
                meds = state.session.medic_user_ids()
                self.history.set_prev_med_ids(channel.guild.id, meds)
                if state.session.selected_map:
                    self.history.record_played_map(
                        channel.guild.id, state.session.selected_map
                    )

            if not self.config.reuse_server:
                old_server = self.active_servers.pop(channel.id, None)

        logger.info(
            "Finished live PUG in #%s (map=%s, reason=%s)",
            getattr(channel, "name", str(channel.id)),
            state.session.selected_map,
            reason,
        )

        # Release server immediately when reuse_server is disabled
        if old_server is not None and not self.config.mock_serveme:
            try:
                await self.serveme.end_reservation(old_server.reservation_id)
            except ServemeAPIError as exc:
                logger.warning(
                    "Failed to release reservation %s on PUG end: %s",
                    old_server.reservation_id,
                    exc,
                )

        returned = await return_players_to_lobby(
            channel.guild, state.session, self.config
        )
        finished_embed = build_finished_embed(
            state.session,
            reason=reason,
            returned_vc_count=returned,
            class_emojis=resolve_class_emojis(channel.guild, self.config),
        )
        async with state.io_lock:
            await self._flush_stale_messages(channel.id)
            await self._clear_ping(state)
            if state.message is not None:
                try:
                    if state.message_has_attachments:
                        await state.message.edit(
                            content=None,
                            embed=finished_embed,
                            view=None,
                            attachments=[],
                        )
                        state.message_has_attachments = False
                        state.result_banner_attached = False
                    else:
                        await state.message.edit(
                            content=None, embed=finished_embed, view=None
                        )
                except discord.HTTPException:
                    await channel.send(embed=finished_embed)
            else:
                await channel.send(embed=finished_embed)

        # Promote existing held Next Queue (auto-starting Ready-Up if full) or open a fresh queue
        server_note = (
            "Server active (/pug end_server to release)"
            if channel.id in self.active_servers
            else None
        )
        await self._release_or_open_next_queue(
            channel, status_note=server_note, open_if_missing=True
        )

    # ------------------------------------------------------------------
    # Interactive UI Handlers
    # ------------------------------------------------------------------

    async def _require_state(
        self, interaction: discord.Interaction, channel_id: int
    ) -> tuple[discord.TextChannel, ChannelPugState] | None:
        state = self.channels.get(channel_id)
        if state is None or not isinstance(interaction.channel, discord.TextChannel):
            await self._respond_ephemeral(
                interaction,
                "No active PUG in this channel.",
                channel_id=channel_id,
                throttle_errors=True,
            )
            return None
        return interaction.channel, state

    async def _require_active_state(
        self, interaction: discord.Interaction, channel_id: int
    ) -> tuple[discord.TextChannel, ChannelPugState] | None:
        """Resolve the active pre-live/live PUG state for Ready-Up through Map Vote handlers."""
        state = self.live_matches.get(channel_id)
        if state is None or state.session.phase == PugPhase.CANCELLED:
            candidate = self.channels.get(channel_id)
            if (
                candidate is not None
                and candidate.session.phase not in (PugPhase.QUEUE, PugPhase.CANCELLED)
            ):
                state = candidate
            else:
                state = None
        if state is None or not isinstance(interaction.channel, discord.TextChannel):
            await self._respond_ephemeral(
                interaction,
                "No active PUG in this channel.",
                channel_id=channel_id,
                throttle_errors=True,
            )
            return None
        return interaction.channel, state

    async def _require_live_state(
        self, interaction: discord.Interaction, channel_id: int
    ) -> tuple[discord.TextChannel, ChannelPugState] | None:
        state = self.live_matches.get(channel_id)
        if (
            state is None
            or state.session.phase != PugPhase.LIVE
            or not isinstance(interaction.channel, discord.TextChannel)
        ):
            await self._respond_ephemeral(
                interaction,
                "No live PUG in this channel.",
                channel_id=channel_id,
                throttle_errors=True,
            )
            return None
        return interaction.channel, state

    async def handle_join(
        self, interaction: discord.Interaction, channel_id: int
    ) -> None:
        resolved = await self._require_state(interaction, channel_id)
        if resolved is None or not isinstance(interaction.user, discord.Member):
            return
        channel, state = resolved

        error_msg: str | None = None
        phase_plan: _PhaseIOPlan | None = None
        async with state.lock:
            live_state = self.live_matches.get(channel_id)
            if (
                live_state is not None
                and live_state.session.phase != PugPhase.CANCELLED
                and live_state.session.is_participant(interaction.user.id)
            ):
                if live_state.session.phase == PugPhase.LIVE:
                    error_msg = (
                        "You cannot join the next queue while you are in the live match."
                    )
                else:
                    error_msg = (
                        "You cannot join the next queue while you are in the current PUG."
                    )
            else:
                player = member_to_player(interaction.user, self.config)
                try:
                    prev_phase = state.session.phase
                    if (
                        prev_phase == PugPhase.QUEUE
                        and not state.session.defer_ready_up
                        and len(state.session.players) + 1
                        >= state.session.max_players
                    ):
                        self._refresh_session_roles(channel.guild, state.session)
                    new_phase = state.session.add_player(player)
                except PugError as exc:
                    error_msg = str(exc)
                else:
                    if new_phase != prev_phase:
                        auto_note: str | None = None
                        if new_phase == PugPhase.MAP_VOTE:
                            auto_note = (
                                f"All players auto-readied • "
                                f"{self._format_auto_mode_note(state.session)}"
                            )
                        elif new_phase == PugPhase.MODE_VOTE:
                            auto_note = "All players auto-readied"
                        phase_plan = self._prepare_phase_locked(
                            channel, state, status_note=auto_note
                        )
                    else:
                        state.queue_last_active[player.user_id] = time.time()
                        state.pending_expired_names.clear()

        if error_msg is not None:
            await self._respond_ephemeral(
                interaction,
                error_msg,
                channel_id=channel_id,
                throttle_errors=True,
            )
            return

        await self._ack_silent(interaction)
        self._cancel_lobby_reminder_task(channel.guild.id, interaction.user.id)
        if phase_plan is not None:
            if phase_plan.phase in (
                PugPhase.READY_UP,
                PugPhase.MODE_VOTE,
                PugPhase.MAP_VOTE,
            ):
                await self._promote_to_ready_up_and_open_next_queue(
                    channel, state, phase_plan
                )
            else:
                await self._apply_phase_io(channel, state, phase_plan)
        else:
            await self._trigger_coalesced_refresh(channel, state)
            await self._dismiss_lobby_reminder_user(
                channel.guild, interaction.user.id, channel_id=channel.id
            )

    async def handle_leave(
        self, interaction: discord.Interaction, channel_id: int
    ) -> None:
        resolved = await self._require_state(interaction, channel_id)
        if resolved is None:
            return
        channel, state = resolved

        error_msg: str | None = None
        needs_nudge_sync = False
        async with state.lock:
            try:
                state.session.remove_player(interaction.user.id)
            except PugError as exc:
                error_msg = str(exc)
            else:
                state.queue_last_active.pop(interaction.user.id, None)
                state.pending_expired_names.clear()
                was_nudged = (
                    state.queue_nudge_deadlines.pop(interaction.user.id, None)
                    is not None
                )
                needs_nudge_sync = was_nudged or (
                    not state.queue_nudge_deadlines
                    and (state.ping_message is not None or bool(state.stale_ping_messages))
                )

        if error_msg is not None:
            await self._respond_ephemeral(
                interaction,
                error_msg,
                channel_id=channel_id,
                throttle_errors=True,
            )
            return

        await self._ack_silent(interaction)
        try:
            await self._trigger_coalesced_refresh(channel, state)
        finally:
            if needs_nudge_sync:
                async with state.io_lock:
                    await self._sync_nudge_message(channel, state)

    async def handle_still_here(
        self, interaction: discord.Interaction, channel_id: int
    ) -> None:
        resolved = await self._require_state(interaction, channel_id)
        if resolved is None:
            return
        channel, state = resolved

        uid = interaction.user.id
        msg = interaction.message
        reply_text = ""
        delete_stale_msg = False
        clear_ping_id = False
        sync_nudge = False
        clear_all_pings = False
        throttle = False

        async with state.lock:
            is_stale_msg = msg is not None and (
                state.session.phase != PugPhase.QUEUE
                or not state.queue_nudge_deadlines
                or (state.ping_message is not None and msg.id != state.ping_message.id)
            )
            if state.session.phase != PugPhase.QUEUE or uid not in state.session.players:
                if is_stale_msg and msg is not None:
                    delete_stale_msg = True
                    if state.ping_message is not None and state.ping_message.id == msg.id:
                        clear_ping_id = True
                reply_text = "You are not currently in the queue."
                throttle = True
            else:
                state.queue_last_active[uid] = time.time()
                was_nudged = state.queue_nudge_deadlines.pop(uid, None) is not None
                if was_nudged:
                    sync_nudge = True
                    reply_text = "✅ Kept your spot in the queue!"
                else:
                    if is_stale_msg and msg is not None:
                        delete_stale_msg = True
                    elif not state.queue_nudge_deadlines and (
                        state.ping_message is not None or state.stale_ping_messages
                    ):
                        clear_all_pings = True
                    reply_text = "✅ Your queue timer has been refreshed."
                    throttle = True

        await self._respond_ephemeral(
            interaction,
            reply_text,
            channel_id=channel_id,
            throttle_errors=throttle,
        )
        if delete_stale_msg and msg is not None:
            async with state.io_lock:
                await self._try_delete_message(msg)
                if clear_ping_id and state.ping_message is not None and state.ping_message.id == msg.id:
                    state.ping_message = None
        elif sync_nudge:
            async with state.io_lock:
                await self._sync_nudge_message(channel, state)
        elif clear_all_pings:
            async with state.io_lock:
                await self._clear_ping(state)

    async def handle_ready(
        self, interaction: discord.Interaction, channel_id: int
    ) -> None:
        resolved = await self._require_active_state(interaction, channel_id)
        if resolved is None:
            return
        channel, state = resolved

        error_msg: str | None = None
        noop = False
        phase_plan: _PhaseIOPlan | None = None
        async with state.lock:
            if (
                state.session.phase == PugPhase.READY_UP
                and interaction.user.id in state.session.ready_ids
                and interaction.user.id not in state.session.auto_ready_ids
            ):
                noop = True
            else:
                try:
                    prev_phase = state.session.phase
                    if (
                        prev_phase == PugPhase.READY_UP
                        and not state.session.mode_vote_enabled
                        and interaction.user.id not in state.session.ready_ids
                        and len(state.session.ready_ids) + 1
                        >= state.session.max_players
                    ):
                        self._refresh_session_roles(channel.guild, state.session)
                    new_phase = state.session.mark_ready(interaction.user.id)
                except PugError as exc:
                    error_msg = str(exc)
                else:
                    if new_phase != prev_phase:
                        auto_note = (
                            self._format_auto_mode_note(state.session)
                            if new_phase == PugPhase.MAP_VOTE
                            else None
                        )
                        phase_plan = self._prepare_phase_locked(
                            channel, state, status_note=auto_note
                        )

        if noop:
            await self._ack_silent(interaction)
            return
        if error_msg is not None:
            await self._respond_ephemeral(
                interaction,
                error_msg,
                channel_id=channel_id,
                throttle_errors=True,
            )
            return

        await self._ack_silent(interaction)
        if phase_plan is not None:
            await self._apply_phase_io(channel, state, phase_plan)
        else:
            await self._trigger_coalesced_refresh(channel, state)

    async def handle_not_ready(
        self, interaction: discord.Interaction, channel_id: int
    ) -> None:
        resolved = await self._require_active_state(interaction, channel_id)
        if resolved is None:
            return
        channel, state = resolved

        error_msg: str | None = None
        phase_plan: _PhaseIOPlan | None = None
        next_q: ChannelPugState | None = None
        collapse_next_q = False
        refresh_next_q = False
        async with state.lock:
            try:
                removed = state.session.decline_ready(interaction.user.id)
            except PugError as exc:
                error_msg = str(exc)
            else:
                phase_plan, next_q, collapse_next_q, refresh_next_q = (
                    await self._finalize_ready_up_revert_locked(
                        channel,
                        state,
                        base_note=f"{removed.display_name} declined ready-up.",
                    )
                )

        if error_msg is not None:
            await self._respond_ephemeral(
                interaction,
                error_msg,
                channel_id=channel_id,
                throttle_errors=True,
            )
            return

        await self._ack_silent(interaction)
        if phase_plan is not None:
            await self._apply_ready_up_revert_io(
                channel, state, phase_plan, next_q, collapse_next_q, refresh_next_q
            )

    async def handle_mode_vote(
        self, interaction: discord.Interaction, channel_id: int, mode: PugMode
    ) -> None:
        resolved = await self._require_active_state(interaction, channel_id)
        if resolved is None:
            return
        channel, state = resolved

        error_msg: str | None = None
        noop = False
        phase_plan: _PhaseIOPlan | None = None
        async with state.lock:
            if (
                state.session.phase == PugPhase.MODE_VOTE
                and state.session.mode_votes.get(interaction.user.id) == mode
            ):
                noop = True
            else:
                try:
                    prev_phase = state.session.phase
                    new_phase = state.session.cast_mode_vote(interaction.user.id, mode)
                except PugError as exc:
                    error_msg = str(exc)
                else:
                    if new_phase != prev_phase:
                        phase_plan = self._prepare_phase_locked(
                            channel,
                            state,
                            status_note=f"Mode decided: {state.session.mode.value.title()}",
                        )

        if noop:
            await self._ack_silent(interaction)
            return
        if error_msg is not None:
            await self._respond_ephemeral(
                interaction,
                error_msg,
                channel_id=channel_id,
                throttle_errors=True,
            )
            return

        await self._ack_silent(interaction)
        if phase_plan is not None:
            await self._apply_phase_io(channel, state, phase_plan)
        else:
            await self._trigger_coalesced_refresh(channel, state)

    async def handle_captain_volunteer(
        self, interaction: discord.Interaction, channel_id: int
    ) -> None:
        resolved = await self._require_active_state(interaction, channel_id)
        if resolved is None:
            return
        channel, state = resolved

        error_msg: str | None = None
        phase_plan: _PhaseIOPlan | None = None
        async with state.lock:
            try:
                prev_phase = state.session.phase
                new_phase = state.session.volunteer_captain(interaction.user.id)
            except PugError as exc:
                error_msg = str(exc)
            else:
                if new_phase != prev_phase:
                    phase_plan = self._prepare_phase_locked(channel, state)

        if error_msg is not None:
            await self._respond_ephemeral(
                interaction,
                error_msg,
                channel_id=channel_id,
                throttle_errors=True,
            )
            return

        await self._ack_silent(interaction)
        if phase_plan is not None:
            await self._apply_phase_io(channel, state, phase_plan)
        else:
            await self._trigger_coalesced_refresh(channel, state)

    async def handle_captain_class_pick(
        self, interaction: discord.Interaction, channel_id: int, chosen: TF2Class
    ) -> None:
        resolved = await self._require_active_state(interaction, channel_id)
        if resolved is None:
            return
        channel, state = resolved

        error_msg: str | None = None
        phase_plan: _PhaseIOPlan | None = None
        async with state.lock:
            try:
                prev_phase = state.session.phase
                new_phase = state.session.pick_captain_class(
                    interaction.user.id, chosen
                )
            except PugError as exc:
                error_msg = str(exc)
            else:
                if new_phase != prev_phase:
                    phase_plan = self._prepare_phase_locked(channel, state)

        if error_msg is not None:
            await self._respond_ephemeral(
                interaction,
                error_msg,
                channel_id=channel_id,
                throttle_errors=True,
            )
            return

        await self._ack_silent(interaction)
        if phase_plan is not None:
            await self._apply_phase_io(channel, state, phase_plan)
        else:
            await self._trigger_coalesced_refresh(channel, state, urgent=True)

    async def handle_draft_player(
        self, interaction: discord.Interaction, channel_id: int, target_id: int
    ) -> None:
        resolved = await self._require_active_state(interaction, channel_id)
        if resolved is None:
            return
        channel, state = resolved

        error_msg: str | None = None
        phase_plan: _PhaseIOPlan | None = None
        async with state.lock:
            try:
                state.session.draft_player(interaction.user.id, target_id)
            except PugError as exc:
                error_msg = str(exc)
            else:
                phase_plan = self._prepare_phase_locked(channel, state)

        if error_msg is not None:
            await self._respond_ephemeral(
                interaction,
                error_msg,
                channel_id=channel_id,
                throttle_errors=True,
            )
            return

        await self._ack_silent(interaction)
        if phase_plan is not None:
            await self._apply_phase_io(channel, state, phase_plan)

    async def handle_draft_class_pick(
        self,
        interaction: discord.Interaction,
        channel_id: int,
        chosen: TF2Class,
        *,
        team_name: str | None = None,
    ) -> None:
        resolved = await self._require_active_state(interaction, channel_id)
        if resolved is None:
            return
        channel, state = resolved

        error_msg: str | None = None
        phase_plan: _PhaseIOPlan | None = None
        async with state.lock:
            allow_override = (
                state.draft_class_override_unlocked.get(team_name, False)
                if team_name is not None
                else any(state.draft_class_override_unlocked.values())
                or state.captain_override_unlocked
            )
            try:
                state.session.pick_drafted_class(
                    interaction.user.id,
                    chosen,
                    team_name=team_name,
                    allow_captain_override=allow_override,
                )
            except PugError as exc:
                error_msg = str(exc)
            else:
                phase_plan = self._prepare_phase_locked(channel, state)

        if error_msg is not None:
            await self._respond_ephemeral(
                interaction,
                error_msg,
                channel_id=channel_id,
                throttle_errors=True,
            )
            return

        await self._ack_silent(interaction)
        if phase_plan is not None:
            await self._apply_phase_io(channel, state, phase_plan)

    async def handle_map_vote(
        self, interaction: discord.Interaction, channel_id: int, map_name: str
    ) -> None:
        resolved = await self._require_active_state(interaction, channel_id)
        if resolved is None:
            return
        channel, state = resolved

        error_msg: str | None = None
        noop = False
        phase_plan: _PhaseIOPlan | None = None
        async with state.lock:
            if (
                state.session.phase == PugPhase.MAP_VOTE
                and state.session.map_votes.get(interaction.user.id) == map_name
            ):
                noop = True
            else:
                try:
                    prev_phase = state.session.phase
                    new_phase = state.session.cast_map_vote(
                        interaction.user.id, map_name
                    )
                except PugError as exc:
                    error_msg = str(exc)
                else:
                    if new_phase != prev_phase:
                        phase_plan = self._prepare_phase_locked(channel, state)

        if noop:
            await self._ack_silent(interaction)
            return
        if error_msg is not None:
            await self._respond_ephemeral(
                interaction,
                error_msg,
                channel_id=channel_id,
                throttle_errors=True,
            )
            return

        await self._ack_silent(interaction)
        if phase_plan is not None:
            await self._apply_phase_io(channel, state, phase_plan)
        else:
            await self._trigger_coalesced_refresh(channel, state)

    async def handle_get_connect(
        self, interaction: discord.Interaction, channel_id: int
    ) -> None:
        resolved = await self._require_live_state(interaction, channel_id)
        if resolved is None:
            return
        _, state = resolved
        session = state.session
        if not session.is_participant(interaction.user.id):
            await self._respond_ephemeral(
                interaction,
                "Only players in this PUG can view the connect string.",
                channel_id=channel_id,
                throttle_errors=True,
            )
            return
        if session.server is None:
            await self._respond_ephemeral(
                interaction,
                "No server is booked yet.",
                channel_id=channel_id,
                throttle_errors=True,
            )
            return

        text = f"**{session.server.server_name}**\n{self._format_connect_block(session.server)}"
        await self._respond_ephemeral(interaction, text)

    async def handle_end_pug_button(
        self, interaction: discord.Interaction, channel_id: int
    ) -> None:
        resolved = await self._require_live_state(interaction, channel_id)
        if resolved is None or not isinstance(interaction.user, discord.Member):
            return
        channel, _ = resolved
        if not self._is_pug_host_or_admin(interaction.user):
            await self._respond_ephemeral(
                interaction,
                f"Only **{self.config.pug_host_role_name}** or Administrators can end the PUG.",
                channel_id=channel_id,
                throttle_errors=True,
            )
            return
        await self._ack_silent(interaction)
        await self.finish_live_pug(
            channel,
            reason=f"Ended by {interaction.user.display_name}.",
        )

    async def handle_end_server_button(
        self, interaction: discord.Interaction, channel_id: int
    ) -> None:
        if not isinstance(interaction.user, discord.Member) or not isinstance(
            interaction.channel, discord.TextChannel
        ):
            return
        if not self._is_pug_host_or_admin(interaction.user):
            await self._respond_ephemeral(
                interaction,
                f"Only **{self.config.pug_host_role_name}** or Administrators can end the server booking.",
                channel_id=channel_id,
                throttle_errors=True,
            )
            return
        live_state = self.live_matches.get(channel_id)
        queue_state = self.channels.get(channel_id)
        server = self.active_servers.pop(channel_id, None)
        if server is None and live_state and live_state.session.server is not None:
            server = live_state.session.server

        if server is None:
            await self._respond_ephemeral(
                interaction,
                "No active `au.serveme.tf` server booking to end.",
                channel_id=channel_id,
                throttle_errors=True,
            )
            return

        await interaction.response.defer(ephemeral=True)
        if not self.config.mock_serveme:
            try:
                await self.serveme.end_reservation(server.reservation_id)
            except ServemeAPIError as exc:
                await self._respond_ephemeral(
                    interaction, f"Failed to end reservation: {exc}"
                )
                return

        if live_state is not None and live_state.session.phase == PugPhase.LIVE:
            await self.finish_live_pug(
                interaction.channel,
                reason=f"Server released & PUG ended by {interaction.user.display_name}.",
            )
        elif queue_state is not None and queue_state.session.phase == PugPhase.QUEUE:
            await self._refresh_message(
                interaction.channel, queue_state, status_note=None
            )

        await self._respond_ephemeral(
            interaction,
            f"🛑 Released **{server.server_name}** (#{server.reservation_id}).",
        )

    def _resolve_command_target(
        self, channel_id: int, target_value: str | None
    ) -> tuple[str | None, ChannelPugState | None, str | None]:
        """Resolve which PUG session ('live' or 'queue') a host command operates on."""
        live_state = self.live_matches.get(channel_id)
        has_live = (
            live_state is not None
            and live_state.session.phase != PugPhase.CANCELLED
        )
        queue_state = self.channels.get(channel_id)
        has_queue = (
            queue_state is not None
            and queue_state.session.phase != PugPhase.CANCELLED
        )

        if target_value == "live":
            if not has_live or live_state is None:
                return None, None, "No active PUG in this channel."
            return "live", live_state, None

        if target_value == "queue":
            if not has_queue or queue_state is None:
                return None, None, "No active queue in this channel."
            return "queue", queue_state, None

        if has_live and has_queue:
            return (
                None,
                None,
                "Both a **Current PUG** and a **Next Queue** are active in this channel — "
                "please specify `target` (`Current PUG` or `Next Queue`).",
            )
        if has_live and live_state is not None:
            return "live", live_state, None
        if has_queue and queue_state is not None:
            return "queue", queue_state, None
        return None, None, "No active PUG in this channel."

    # ------------------------------------------------------------------
    # Slash Commands
    # ------------------------------------------------------------------

    @pug_group.command(
        name="setup",
        description="Bind this channel as a self-starting PUG channel and open a queue",
    )
    async def cmd_setup(self, interaction: discord.Interaction) -> None:
        if not isinstance(interaction.channel, discord.TextChannel) or not isinstance(
            interaction.user, discord.Member
        ):
            await interaction.response.send_message(
                "Run this in a server text channel.", ephemeral=True
            )
            return
        if not self._is_pug_host_or_admin(interaction.user):
            await interaction.response.send_message(
                f"Only **{self.config.pug_host_role_name}** or Administrators can run `/pug setup`.",
                ephemeral=True,
            )
            return
        self.auto_reopen_channels.add(interaction.channel.id)
        existing = self.channels.get(interaction.channel.id)
        if existing is not None and existing.session.phase != PugPhase.CANCELLED:
            await interaction.response.send_message(
                "✅ This channel is now set up for self-starting Highlander PUGs (existing queue kept).",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            "✅ This channel is now set up for self-starting Highlander PUGs!",
            ephemeral=True,
        )
        await self._cleanup_stale_messages(
            interaction.channel,
            exclude_ids=(
                self._live_message_ids(interaction.channel.id)
                | self.planner.active_message_ids(interaction.channel.id)
            ),
        )
        await self.open_new_queue(
            interaction.channel,
            defer_ready_up=(interaction.channel.id in self.live_matches),
        )

    @pug_group.command(
        name="plan",
        description="Post a PUG time poll to check player availability",
    )
    async def cmd_plan(self, interaction: discord.Interaction) -> None:
        await self.planner.open_setup_wizard(interaction)

    def _resolve_queue_channel_for_fills(
        self, guild: discord.Guild, channel_id: int | None
    ) -> tuple[int, ChannelPugState] | None:
        if channel_id is not None:
            st = self.channels.get(channel_id)
            if st is not None and st.session.phase == PugPhase.QUEUE:
                return channel_id, st
        if self.config.pug_channel_id is not None:
            st = self.channels.get(self.config.pug_channel_id)
            if st is not None and st.session.phase == PugPhase.QUEUE:
                return self.config.pug_channel_id, st
        for cid, st in self.channels.items():
            if st.session.phase == PugPhase.QUEUE and guild.get_channel(cid) is not None:
                return cid, st
        return None

    @staticmethod
    def _format_queue_fill_ping_text(
        session: PugSession,
        queue_channel_id: int,
        *,
        role_prefix: str,
        mentions_line: str | None = None,
    ) -> str:
        count = len(session.players)
        max_players = session.max_players
        if session.phase == PugPhase.QUEUE:
            if count < max_players:
                needed = max_players - count
                if session.defer_ready_up:
                    headline = (
                        f"{role_prefix}**{needed} more** needed for next PUG "
                        f"in <#{queue_channel_id}> ({count}/{max_players})"
                    )
                else:
                    headline = (
                        f"{role_prefix}**{needed} more** needed "
                        f"in <#{queue_channel_id}> ({count}/{max_players})"
                    )
            else:
                headline = (
                    f"{role_prefix}✅ **Next PUG queue full** "
                    f"in <#{queue_channel_id}> ({count}/{max_players})"
                )
        elif session.phase == PugPhase.READY_UP:
            headline = (
                f"{role_prefix}✅ **Queue full** "
                f"in <#{queue_channel_id}> ({max_players}/{max_players}) — ready-up in progress"
            )
        elif session.phase == PugPhase.CANCELLED:
            headline = f"{role_prefix}Queue cancelled in <#{queue_channel_id}>."
        else:
            headline = (
                f"{role_prefix}✅ **PUG full** "
                f"in <#{queue_channel_id}> ({max_players}/{max_players}) — match starting"
            )
        if mentions_line:
            return f"{headline}\n{mentions_line}"[:2000]
        return headline[:2000]

    async def _sync_queue_fill_pings_unlocked(
        self, state: ChannelPugState
    ) -> None:
        """Edit tracked queue fill-ping messages in place so counts stay up to date."""
        if not state.fill_pings:
            return
        terminal = state.session.phase not in (PugPhase.QUEUE, PugPhase.READY_UP)
        remaining: list[_QueueFillPing] = []
        for fp in list(state.fill_pings):
            new_text = self._format_queue_fill_ping_text(
                state.session,
                fp.queue_channel_id,
                role_prefix=fp.role_prefix,
                mentions_line=fp.mentions_line,
            )
            if new_text == fp.last_content:
                if not terminal:
                    remaining.append(fp)
                continue
            try:
                await fp.message.edit(
                    content=new_text,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                fp.last_content = new_text
                if not terminal:
                    remaining.append(fp)
            except discord.NotFound:
                continue
            except discord.HTTPException as exc:
                logger.warning(
                    "Failed to edit queue fill-ping message %s: %s",
                    getattr(fp.message, "id", "?"),
                    exc,
                )
                if not terminal:
                    remaining.append(fp)
        state.fill_pings = remaining

    async def handle_queue_ping_for_fills(
        self, interaction: discord.Interaction, channel_id: int | None = None
    ) -> None:
        """Host-only Ping for Fills for the live queue, posting to #pug-announcements."""
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "Run this in a server text channel.", ephemeral=True
            )
            return
        if not self._is_pug_host_or_admin(interaction.user):
            await interaction.response.send_message(
                f"Only **{self.config.pug_host_role_name}** or Administrators can ping for fills.",
                ephemeral=True,
            )
            return

        guild = interaction.guild
        resolved = self._resolve_queue_channel_for_fills(guild, channel_id)
        if resolved is None:
            await interaction.response.send_message(
                "No active PUG queue right now.", ephemeral=True
            )
            return
        queue_ch_id, state = resolved

        now = time.time()
        async with state.lock:
            if state.session.phase != PugPhase.QUEUE:
                await interaction.response.send_message(
                    "Queue is no longer open.", ephemeral=True
                )
                return
            count = len(state.session.players)
            max_players = state.session.max_players
            exclude_ids = set(state.session.players.keys())

        live_state = self.live_matches.get(queue_ch_id)
        if live_state is not None and live_state.session.phase != PugPhase.CANCELLED:
            exclude_ids.update(live_state.session.players.keys())

        if count == 0:
            await interaction.response.send_message(
                "No players in queue yet.", ephemeral=True
            )
            return
        if count >= max_players:
            await interaction.response.send_message(
                f"Queue is already full (**{count}/{max_players}**) — no fills needed.",
                ephemeral=True,
            )
            return

        cooldown_rem = self.planner.fill_ping_cooldown_remaining(guild.id, now=now)
        if cooldown_rem > 0:
            mins, secs = divmod(cooldown_rem, 60)
            wait_txt = f"{mins}m {secs}s" if mins else f"{secs}s"
            await interaction.response.send_message(
                f"⏳ Ping for Fills is on cooldown — try again in **{wait_txt}**.",
                ephemeral=True,
            )
            return

        ann_id = self.config.effective_announcements_channel_id
        dest_channel = guild.get_channel(ann_id) if ann_id else None
        if not isinstance(dest_channel, discord.TextChannel):
            fallback = guild.get_channel(queue_ch_id)
            dest_channel = (
                fallback
                if isinstance(fallback, discord.TextChannel)
                else (
                    interaction.channel
                    if isinstance(interaction.channel, discord.TextChannel)
                    else None
                )
            )
        if dest_channel is None:
            await interaction.response.send_message(
                "Could not find a text channel to post the fill ping.",
                ephemeral=True,
            )
            return

        role = find_role_by_name(guild, self.config.planner_ping_role)
        prefix = f"{role.mention} " if role is not None else ""
        msg_text = self._format_queue_fill_ping_text(
            state.session, queue_ch_id, role_prefix=prefix
        )

        nearby = self.planner.get_nearby_available_players(
            guild.id, now=now, exclude_ids=exclude_ids
        )
        pinged_count = 0
        included_all_ids: list[int] = []
        mentions_line: str | None = None
        user_mentions: list[discord.Object] | bool = False
        if nearby is not None:
            budget = 2000 - len(msg_text) - 1
            included_labels: list[str] = []
            included_real_ids: list[int] = []
            used = 0
            for uid, label in nearby.users[:100]:
                sep = " " if included_labels else ""
                if used + len(sep) + len(label) > budget:
                    break
                included_labels.append(label)
                included_all_ids.append(uid)
                used += len(sep) + len(label)
                if uid > 0:
                    included_real_ids.append(uid)
            if included_labels:
                mentions_line = " ".join(included_labels)
                msg_text += "\n" + mentions_line
                pinged_count = len(included_labels)
                if included_real_ids:
                    user_mentions = [
                        discord.Object(id=uid) for uid in included_real_ids
                    ]

        try:
            sent_fill_msg = await dest_channel.send(
                msg_text,
                allowed_mentions=discord.AllowedMentions(
                    roles=[role] if role is not None else False,
                    users=user_mentions,
                    everyone=False,
                ),
            )
        except (discord.Forbidden, discord.HTTPException) as exc:
            await interaction.response.send_message(
                f"❌ Failed to post in {dest_channel.mention}: {exc}",
                ephemeral=True,
            )
            return

        if sent_fill_msg is not None:
            needs_immediate_sync = False
            async with state.lock:
                fp = _QueueFillPing(
                    message=sent_fill_msg,
                    queue_channel_id=queue_ch_id,
                    role_prefix=prefix,
                    mentions_line=mentions_line,
                    last_content=msg_text,
                )
                state.fill_pings.append(fp)
                latest_text = self._format_queue_fill_ping_text(
                    state.session,
                    queue_ch_id,
                    role_prefix=prefix,
                    mentions_line=mentions_line,
                )
                needs_immediate_sync = latest_text != msg_text
            if needs_immediate_sync:
                async with state.io_lock:
                    await self._sync_queue_fill_pings_unlocked(state)

        self.planner.record_fill_ping(guild.id, now=now)
        if included_all_ids:
            self.planner.record_direct_fill_pings(
                guild.id, included_all_ids, now=now
            )

        poll_note = (
            f" (pinged {pinged_count} from poll)" if pinged_count > 0 else ""
        )
        if role is None and self.config.planner_ping_role:
            await interaction.response.send_message(
                f"⚠️ Posted in {dest_channel.mention}{poll_note} without role ping (role @{self.config.planner_ping_role} not found).",
                ephemeral=True,
            )
            return

        is_component = (
            getattr(interaction, "type", None) == discord.InteractionType.component
        )
        if is_component and interaction.channel_id == dest_channel.id:
            await self.planner._ack_silent(interaction)
        else:
            await interaction.response.send_message(
                f"📣 Posted in {dest_channel.mention}{poll_note}.", ephemeral=True
            )

    @pug_group.command(
        name="fills",
        description="Ping for fills for the current PUG queue in #pug-announcements",
    )
    async def cmd_fills(self, interaction: discord.Interaction) -> None:
        await self.handle_queue_ping_for_fills(interaction)

    @pug_group.command(name="start", description="Open a new Highlander PUG queue")
    @app_commands.describe(
        allow_tadpole_demo_sniper="Host override: allow Tadpoles to pick Demoman/Sniper this PUG",
        mode_vote="Host override: enable or disable the Restricted/Unrestricted mode vote this PUG",
    )
    async def cmd_start(
        self,
        interaction: discord.Interaction,
        allow_tadpole_demo_sniper: bool = False,
        mode_vote: bool | None = None,
    ) -> None:
        if not isinstance(interaction.channel, discord.TextChannel) or not isinstance(
            interaction.user, discord.Member
        ):
            await interaction.response.send_message(
                "Run this in a server text channel.", ephemeral=True
            )
            return
        if not self._is_pug_host_or_admin(interaction.user):
            await interaction.response.send_message(
                f"Only **{self.config.pug_host_role_name}** or Administrators can run `/pug start`.",
                ephemeral=True,
            )
            return
        existing = self.channels.get(interaction.channel.id)
        if existing is not None and existing.session.phase != PugPhase.CANCELLED:
            if existing.session.phase == PugPhase.QUEUE:
                notes: list[str] = []
                async with existing.lock:
                    if (
                        allow_tadpole_demo_sniper
                        != existing.session.allow_tadpole_demo_sniper
                    ):
                        existing.session.allow_tadpole_demo_sniper = (
                            allow_tadpole_demo_sniper
                        )
                        notes.append(
                            "Tadpole Demo/Sniper override enabled."
                            if allow_tadpole_demo_sniper
                            else "Tadpole Demo/Sniper override disabled."
                        )
                    if (
                        mode_vote is not None
                        and mode_vote != existing.session.mode_vote_enabled
                    ):
                        existing.session.mode_vote_enabled = mode_vote
                        notes.append(
                            "Mode vote enabled."
                            if mode_vote
                            else "Mode vote disabled (auto-mode by Tadpole count)."
                        )
                if notes:
                    note = " ".join(notes)
                    await interaction.response.send_message(f"✅ {note}", ephemeral=True)
                    await self._trigger_coalesced_refresh(
                        interaction.channel, existing, status_note=note, urgent=True
                    )
                    return
            await interaction.response.send_message(
                "A PUG is already active in this channel.", ephemeral=True
            )
            return
        await interaction.response.send_message("Opening PUG queue...", ephemeral=True)
        await self._cleanup_stale_messages(
            interaction.channel,
            exclude_ids=(
                self._live_message_ids(interaction.channel.id)
                | self.planner.active_message_ids(interaction.channel.id)
            ),
        )
        await self.open_new_queue(
            interaction.channel,
            allow_tadpole_demo_sniper=allow_tadpole_demo_sniper,
            mode_vote_enabled=mode_vote,
            defer_ready_up=(interaction.channel.id in self.live_matches),
        )

    @pug_group.command(name="cancel", description="Cancel the current PUG")
    @app_commands.choices(target=_PUG_TARGET_CHOICES)
    @app_commands.describe(
        target="Which PUG to cancel when both a live match and next queue are active"
    )
    async def cmd_cancel(
        self,
        interaction: discord.Interaction,
        target: app_commands.Choice[str] | None = None,
    ) -> None:
        if not isinstance(interaction.channel, discord.TextChannel) or not isinstance(
            interaction.user, discord.Member
        ):
            return
        if not self._is_pug_host_or_admin(interaction.user):
            await interaction.response.send_message(
                f"Only **{self.config.pug_host_role_name}** or Administrators can cancel the PUG.",
                ephemeral=True,
            )
            return

        kind, state, err = self._resolve_command_target(
            interaction.channel.id, target.value if target else None
        )
        if err is not None or state is None or kind is None:
            await interaction.response.send_message(
                err or "No active PUG in this channel.", ephemeral=True
            )
            return

        if kind == "live":
            await interaction.response.defer(ephemeral=True)
            old_server: ServerInfo | None = None
            was_live = False
            async with state.lock:
                if (
                    self.live_matches.get(interaction.channel.id) is not state
                    or state.session.phase == PugPhase.CANCELLED
                ):
                    await self._respond_ephemeral(
                        interaction, "No active PUG in this channel."
                    )
                    return
                was_live = state.session.phase == PugPhase.LIVE
                self.live_matches.pop(interaction.channel.id, None)
                self._cancel_tasks(state)
                state.session.phase = PugPhase.CANCELLED
                state.phase_seq += 1
                if was_live and not self.config.reuse_server:
                    old_server = self.active_servers.pop(interaction.channel.id, None)

            logger.info(
                "Current PUG cancelled in #%s by %s (was_live=%s)",
                interaction.channel.name,
                interaction.user.display_name,
                was_live,
            )

            if old_server is not None and not self.config.mock_serveme:
                try:
                    await self.serveme.end_reservation(old_server.reservation_id)
                except ServemeAPIError as exc:
                    logger.warning(
                        "Failed to release reservation %s on live cancel: %s",
                        old_server.reservation_id,
                        exc,
                    )

            if was_live:
                await return_players_to_lobby(
                    interaction.channel.guild, state.session, self.config
                )
            async with state.io_lock:
                await self._clear_ping(state)
                await self._sync_queue_fill_pings_unlocked(state)
                if (
                    interaction.channel.id in self.auto_reopen_channels
                    and state.message
                ):
                    await self._delete_message_safely(
                        state, channel_id=interaction.channel.id
                    )
                else:
                    await self._refresh_message_unlocked(
                        interaction.channel, state, urgent_presence=True
                    )

            server_note = (
                "Server active (/pug end_server to release)"
                if interaction.channel.id in self.active_servers
                else (
                    "Previous live match cancelled."
                    if was_live
                    else "Previous PUG cancelled."
                )
            )
            await self._release_or_open_next_queue(
                interaction.channel,
                status_note=server_note,
                open_if_missing=(
                    interaction.channel.id in self.auto_reopen_channels
                ),
            )
            await self._respond_ephemeral(
                interaction,
                (
                    "Live match cancelled (history not recorded)."
                    if was_live
                    else "Current PUG cancelled."
                ),
            )
            return

        await interaction.response.defer(ephemeral=True)
        active_state = self.live_matches.get(interaction.channel.id)
        keep_queue_above = (
            interaction.channel.id in self.auto_reopen_channels
            and active_state is not None
            and active_state.session.phase not in (PugPhase.LIVE, PugPhase.CANCELLED)
        )
        reusable_msg: discord.Message | None = None
        async with state.lock:
            self._cancel_tasks(state)
            state.session.phase = PugPhase.CANCELLED
            state.phase_seq += 1
            if keep_queue_above and state.message is not None and not state.message_is_v2:
                reusable_msg = state.message
                state.message = None

        logger.info(
            "PUG cancelled in #%s by %s",
            interaction.channel.name,
            interaction.user.display_name,
        )

        async with state.io_lock:
            await self._flush_stale_messages(interaction.channel.id)
            await self._clear_ping(state)
            await self._sync_queue_fill_pings_unlocked(state)
            if reusable_msg is None:
                if interaction.channel.id in self.auto_reopen_channels and state.message:
                    await self._delete_message_safely(
                        state, channel_id=interaction.channel.id
                    )
                else:
                    await self._refresh_message_unlocked(
                        interaction.channel, state, urgent_presence=True
                    )

        if interaction.channel.id in self.auto_reopen_channels:
            await self.open_new_queue(
                interaction.channel,
                defer_ready_up=(interaction.channel.id in self.live_matches),
                status_note="Previous PUG cancelled.",
                reuse_message=reusable_msg,
            )
        else:
            self._schedule_presence_sync(interaction.channel, urgent=True)
        await self._respond_ephemeral(interaction, "PUG cancelled.")

    @pug_group.command(
        name="end",
        description="End the live PUG, return VC players, save Meds, and keep the server alive",
    )
    async def cmd_end(self, interaction: discord.Interaction) -> None:
        if not isinstance(interaction.channel, discord.TextChannel) or not isinstance(
            interaction.user, discord.Member
        ):
            return
        if not self._is_pug_host_or_admin(interaction.user):
            await interaction.response.send_message(
                f"Only **{self.config.pug_host_role_name}** or Administrators can end the PUG.",
                ephemeral=True,
            )
            return
        state = self.live_matches.get(interaction.channel.id)
        if state is None or state.session.phase != PugPhase.LIVE:
            await interaction.response.send_message(
                "No live PUG to end in this channel.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        await self.finish_live_pug(
            interaction.channel,
            reason=f"Ended by {interaction.user.display_name}.",
        )
        active_state = self.live_matches.get(interaction.channel.id)
        if active_state is not None and active_state.session.phase == PugPhase.READY_UP:
            msg = "PUG ended — full next queue is starting Ready-Up!"
        else:
            msg = "PUG ended and queue is ready."
        await self._respond_ephemeral(interaction, msg)

    @pug_group.command(
        name="end_server",
        description="End the active au.serveme.tf reservation (and any live PUG)",
    )
    async def cmd_end_server(self, interaction: discord.Interaction) -> None:
        if interaction.channel is None or not isinstance(
            interaction.user, discord.Member
        ):
            return
        await self.handle_end_server_button(interaction, interaction.channel.id)

    @pug_group.command(name="sub", description="Substitute a player in the active PUG")
    @app_commands.choices(target=_PUG_TARGET_CHOICES)
    @app_commands.describe(
        target="Which PUG to substitute in when both a live match and next queue are active"
    )
    async def cmd_sub(
        self,
        interaction: discord.Interaction,
        out_player: discord.Member,
        in_player: discord.Member,
        target: app_commands.Choice[str] | None = None,
    ) -> None:
        if not isinstance(interaction.channel, discord.TextChannel) or not isinstance(
            interaction.user, discord.Member
        ):
            return
        if not self._is_pug_host_or_admin(interaction.user):
            await interaction.response.send_message(
                f"Only **{self.config.pug_host_role_name}** or Administrators can sub players.",
                ephemeral=True,
            )
            return

        kind, state, err = self._resolve_command_target(
            interaction.channel.id, target.value if target else None
        )
        if err is not None or state is None or kind is None:
            await interaction.response.send_message(
                err or "No active PUG in this channel.", ephemeral=True
            )
            return

        if kind == "queue":
            live_state = self.live_matches.get(interaction.channel.id)
            if (
                live_state is not None
                and live_state.session.phase != PugPhase.CANCELLED
                and live_state.session.is_participant(in_player.id)
            ):
                label = (
                    "live match"
                    if live_state.session.phase == PugPhase.LIVE
                    else "current PUG"
                )
                await interaction.response.send_message(
                    f"{in_player.mention} is currently in the {label} and cannot be subbed into the next queue.",
                    ephemeral=True,
                )
                return

        was_nudged = False
        send_dm_server: ServerInfo | None = None
        async with state.lock:
            new_player = member_to_player(in_player, self.config)
            try:
                slot = state.session.sub_player(out_player.id, new_player)
            except PugError as exc:
                error_text = str(exc)
            else:
                error_text = None
                if state.session.phase == PugPhase.QUEUE:
                    state.queue_last_active.pop(out_player.id, None)
                    state.queue_last_active[in_player.id] = time.time()
                    was_nudged = (
                        state.queue_nudge_deadlines.pop(out_player.id, None)
                        is not None
                    )
                if (
                    self.config.dm_connect
                    and state.session.phase == PugPhase.LIVE
                    and state.session.server
                ):
                    send_dm_server = state.session.server

        if error_text is not None:
            await self._respond_ephemeral(interaction, error_text)
            return

        removed_from_next_queue = False
        queue_state: ChannelPugState | None = None
        needs_q_nudge_sync = False
        if kind == "live":
            queue_state = self.channels.get(interaction.channel.id)
            if queue_state is not None and queue_state.session.phase == PugPhase.QUEUE:
                async with queue_state.lock:
                    if (
                        queue_state.session.phase == PugPhase.QUEUE
                        and in_player.id in queue_state.session.players
                    ):
                        try:
                            queue_state.session.remove_player(in_player.id)
                            removed_from_next_queue = True
                        except PugError:
                            pass
                        if removed_from_next_queue:
                            queue_state.queue_last_active.pop(in_player.id, None)
                            was_q_nudged = (
                                queue_state.queue_nudge_deadlines.pop(
                                    in_player.id, None
                                )
                                is not None
                            )
                            needs_q_nudge_sync = was_q_nudged or (
                                not queue_state.queue_nudge_deadlines
                                and (
                                    queue_state.ping_message is not None
                                    or bool(queue_state.stale_ping_messages)
                                )
                            )

        extra = " *(removed from next queue)*" if removed_from_next_queue else ""
        try:
            await interaction.response.send_message(
                f"✅ Subbed {in_player.mention} in for {out_player.mention} (**{slot}**).{extra}"
            )
        except (discord.NotFound, discord.HTTPException):
            pass

        await self._refresh_message(
            interaction.channel,
            state,
            status_note=f"Subbed {in_player.display_name} in for {out_player.display_name} ({slot})",
        )
        if was_nudged:
            async with state.io_lock:
                await self._sync_nudge_message(interaction.channel, state)
        if send_dm_server is not None:
            try:
                await in_player.send(
                    f"**Subbed into Highlander PUG** ({slot})\n"
                    f"{self._format_connect_block(send_dm_server)}"
                )
            except (discord.Forbidden, discord.HTTPException):
                pass
        if removed_from_next_queue and queue_state is not None:
            await self._refresh_message(
                interaction.channel,
                queue_state,
                status_note=f"{in_player.display_name} subbed into live match.",
            )
            if needs_q_nudge_sync:
                async with queue_state.io_lock:
                    await self._sync_nudge_message(interaction.channel, queue_state)

    @pug_group.command(
        name="force_class",
        description="Host/admin override: assign or swap a player's TF2 class",
    )
    @app_commands.choices(
        tf2_class=[
            app_commands.Choice(name=cls.value, value=cls.value) for cls in TF2Class
        ]
    )
    async def cmd_force_class(
        self,
        interaction: discord.Interaction,
        player: discord.Member,
        tf2_class: app_commands.Choice[str],
    ) -> None:
        if not isinstance(interaction.channel, discord.TextChannel) or not isinstance(
            interaction.user, discord.Member
        ):
            return
        if not self._is_pug_host_or_admin(interaction.user):
            await interaction.response.send_message(
                f"Only **{self.config.pug_host_role_name}** or Administrators can force class swaps.",
                ephemeral=True,
            )
            return
        live_state = self.live_matches.get(interaction.channel.id)
        if live_state is not None and live_state.session.phase != PugPhase.CANCELLED:
            state = live_state
        else:
            state = self.channels.get(interaction.channel.id)
        if state is None:
            await interaction.response.send_message(
                "No active PUG in this channel.", ephemeral=True
            )
            return

        error_text: str | None = None
        result = ""
        async with state.lock:
            try:
                result = state.session.force_assign_class(
                    player.id, TF2Class(tf2_class.value)
                )
            except PugError as exc:
                error_text = str(exc)

        if error_text is not None:
            await self._respond_ephemeral(interaction, error_text)
            return

        try:
            await interaction.response.send_message(
                f"✅ Assigned {player.mention} to **{result}**."
            )
        except (discord.NotFound, discord.HTTPException):
            pass
        await self._refresh_message(interaction.channel, state)

    @pug_group.command(
        name="history",
        description="Show previous-map Medics and recent maps with recency decay weights",
    )
    async def cmd_history(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            return
        meds = self.history.get_prev_med_ids(interaction.guild.id)
        recent_maps = self.history.get_recent_maps(interaction.guild.id)
        if not isinstance(recent_maps, (list, tuple)):
            recent_maps = []

        lines: list[str] = []
        if meds:
            mentions = ", ".join(
                f"<@{uid}>" if uid > 0 else f"Sim#{abs(uid)}" for uid in meds
            )
            lines.append(
                f"🛡️ **Previous-Map Medics (Med Priority & Immunity):** {mentions}"
            )
        else:
            lines.append("🛡️ **Previous-Map Medics:** None recorded yet.")

        if recent_maps:
            decay_weights = self.config.map_vote_recency_weights
            map_lines = []
            for idx, m in enumerate(recent_maps[:5]):
                mult = decay_weights[idx] if idx < len(decay_weights) else 1.0
                weight_note = (
                    f" (`{format_multiplier_tag(mult)}` next vote)"
                    if mult < 1.0
                    else " (`1x`)"
                )
                map_lines.append(f"{idx + 1}. `{m}`{weight_note}")
            lines.append("🗺️ **Recent Maps (most recent first):**\n" + "\n".join(map_lines))
        else:
            lines.append("🗺️ **Recent Maps:** None recorded yet.")

        await interaction.response.send_message("\n\n".join(lines), ephemeral=True)

    @pug_group.command(
        name="sim_fill",
        description="[DEV_MODE] Fill remaining queue slots with simulated players to test solo",
    )
    async def cmd_sim_fill(self, interaction: discord.Interaction) -> None:
        if not isinstance(interaction.channel, discord.TextChannel) or not isinstance(
            interaction.user, discord.Member
        ):
            return
        if not self._is_pug_host_or_admin(interaction.user):
            await interaction.response.send_message(
                f"Only **{self.config.pug_host_role_name}** or Administrators can run `/pug sim_fill`.",
                ephemeral=True,
            )
            return
        if not self.config.dev_mode:
            await interaction.response.send_message(
                "Simulation mode is disabled. Set `dev_mode = true` in `settings.toml`.",
                ephemeral=True,
            )
            return
        state = self.channels.get(interaction.channel.id)
        if state is None or state.session.phase != PugPhase.QUEUE:
            await interaction.response.send_message(
                "Start or open a PUG queue first (and join it yourself before running `/pug sim_fill`).",
                ephemeral=True,
            )
            return

        async with state.lock:
            session = state.session
            needed = session.max_players - len(session.players)
            if needed <= 0:
                await interaction.response.send_message(
                    "Queue is already full.", ephemeral=True
                )
                return

            # Realistic 9v9 roster templates matching prod role/class-ban density
            # (display_name, is_tadpole, is_experienced, banned_classes, is_captain_banned)
            sim_templates: list[
                tuple[str, bool, bool, frozenset[TF2Class], bool]
            ] = [
                (
                    "Sim_Exp_ScoutDemo",
                    False,
                    True,
                    frozenset({TF2Class.SCOUT, TF2Class.DEMOMAN, TF2Class.SNIPER}),
                    False,
                ),
                ("Sim_Tadpole_One", True, False, frozenset(), False),
                ("Sim_Regular_Three", False, False, frozenset({TF2Class.SOLDIER}), False),
                ("Sim_Tadpole_Two", True, False, frozenset(), False),
                (
                    "Sim_CapBanned_05",
                    False,
                    True,
                    frozenset({TF2Class.PYRO, TF2Class.DEMOMAN, TF2Class.HEAVY}),
                    True,
                ),
                (
                    "Sim_Exp_Sniper06",
                    False,
                    True,
                    frozenset(
                        {TF2Class.SNIPER, TF2Class.SCOUT, TF2Class.SOLDIER, TF2Class.SPY}
                    ),
                    False,
                ),
                (
                    "Sim_Exp_Medic07",
                    False,
                    True,
                    frozenset({TF2Class.MEDIC, TF2Class.PYRO, TF2Class.ENGINEER}),
                    False,
                ),
                (
                    "Sim_Exp_DemoSolly",
                    False,
                    True,
                    frozenset(
                        {
                            TF2Class.DEMOMAN,
                            TF2Class.SOLDIER,
                            TF2Class.HEAVY,
                            TF2Class.SNIPER,
                        }
                    ),
                    False,
                ),
                ("Sim_Regular_09", False, False, frozenset(), False),
                (
                    "Sim_Exp_Flex10",
                    False,
                    True,
                    frozenset(
                        {
                            TF2Class.SCOUT,
                            TF2Class.PYRO,
                            TF2Class.ENGINEER,
                            TF2Class.MEDIC,
                            TF2Class.SPY,
                        }
                    ),
                    False,
                ),
                (
                    "Sim_Exp_HeavyEngi",
                    False,
                    True,
                    frozenset({TF2Class.HEAVY, TF2Class.ENGINEER, TF2Class.PYRO}),
                    False,
                ),
                (
                    "Sim_Exp_SpySniper",
                    False,
                    True,
                    frozenset({TF2Class.SPY, TF2Class.SNIPER, TF2Class.SCOUT}),
                    False,
                ),
                (
                    "Sim_Regular_13",
                    False,
                    False,
                    frozenset({TF2Class.PYRO, TF2Class.ENGINEER}),
                    False,
                ),
                (
                    "Sim_Exp_Combo14",
                    False,
                    True,
                    frozenset(
                        {
                            TF2Class.DEMOMAN,
                            TF2Class.HEAVY,
                            TF2Class.MEDIC,
                            TF2Class.PYRO,
                        }
                    ),
                    False,
                ),
                (
                    "Sim_Exp_Flank15",
                    False,
                    True,
                    frozenset(
                        {
                            TF2Class.SCOUT,
                            TF2Class.SOLDIER,
                            TF2Class.ENGINEER,
                            TF2Class.SPY,
                        }
                    ),
                    False,
                ),
                (
                    "Sim_Exp_AllMain16",
                    False,
                    True,
                    frozenset(
                        {
                            TF2Class.SCOUT,
                            TF2Class.SOLDIER,
                            TF2Class.DEMOMAN,
                            TF2Class.SNIPER,
                            TF2Class.MEDIC,
                        }
                    ),
                    False,
                ),
                (
                    "Sim_Exp_Pocket17",
                    False,
                    True,
                    frozenset(
                        {TF2Class.SOLDIER, TF2Class.HEAVY, TF2Class.DEMOMAN}
                    ),
                    False,
                ),
            ]
            live_state = self.live_matches.get(interaction.channel.id)
            used_ids = set(session.players.keys())
            if live_state is not None:
                used_ids.update(live_state.session.players.keys())
            next_id = -1
            while next_id in used_ids:
                next_id -= 1

            prev_phase = session.phase
            for idx in range(needed):
                if idx < len(sim_templates):
                    name, is_tad, is_exp, bans, is_cap_banned = sim_templates[idx]
                else:
                    fallback_bans = sim_templates[idx % len(sim_templates)][3]
                    name, is_tad, is_exp, bans, is_cap_banned = (
                        f"Sim_Exp_Extra_{idx + 1:02d}",
                        False,
                        True,
                        fallback_bans,
                        False,
                    )
                session.add_player(
                    Player(
                        user_id=next_id,
                        display_name=name,
                        is_tadpole=is_tad,
                        is_experienced=is_exp,
                        banned_classes=bans,
                        is_captain_banned=is_cap_banned,
                    ),
                    grant_auto_ready=False,
                )
                used_ids.add(next_id)
                while next_id in used_ids:
                    next_id -= 1

            phase_plan: _PhaseIOPlan | None = None
            if session.phase != prev_phase:
                auto_note = (
                    self._format_auto_mode_note(session)
                    if session.phase == PugPhase.MAP_VOTE
                    else None
                )
                phase_plan = self._prepare_phase_locked(
                    interaction.channel, state, status_note=auto_note
                )

        await self._respond_ephemeral(
            interaction,
            f"🤖 Added **{needed}** simulated player(s) to the queue!",
        )
        if phase_plan is not None:
            if phase_plan.phase in (
                PugPhase.READY_UP,
                PugPhase.MODE_VOTE,
                PugPhase.MAP_VOTE,
            ):
                await self._promote_to_ready_up_and_open_next_queue(
                    interaction.channel, state, phase_plan
                )
            else:
                await self._apply_phase_io(interaction.channel, state, phase_plan)
        else:
            await self._trigger_coalesced_refresh(interaction.channel, state)
