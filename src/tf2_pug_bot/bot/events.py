"""Auto-managed Discord Live Scheduled Events for PUG queue discovery."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone

import discord

from tf2_pug_bot.config import BotConfig
from tf2_pug_bot.pug.engine import PugSession
from tf2_pug_bot.pug.models import PugPhase

logger = logging.getLogger(__name__)

_EVENT_TITLE_PREFIX = "Highlander PUG"


def format_live_event_title(
    session: PugSession,
    min_players: int,
    *,
    next_queue: PugSession | None = None,
) -> str | None:
    """Return the Live Scheduled Event title, or None if no event should be active."""
    if min_players <= 0:
        return None
    if session.phase == PugPhase.CANCELLED:
        return None
    if len(session.players) < min_players:
        return None

    phase = session.phase
    if phase == PugPhase.QUEUE:
        return f"{_EVENT_TITLE_PREFIX} ({len(session.players)}/{session.max_players})"
    if phase == PugPhase.READY_UP:
        return (
            f"{_EVENT_TITLE_PREFIX} — Ready Up "
            f"({len(session.ready_ids)}/{session.max_players})"
        )
    if phase in (
        PugPhase.MODE_VOTE,
        PugPhase.CAPTAIN_VOLUNTEER,
        PugPhase.CAPTAIN_CLASS_PICK,
    ):
        return f"{_EVENT_TITLE_PREFIX} — Starting"
    if phase in (PugPhase.DRAFT_PLAYER_PICK, PugPhase.DRAFT_CLASS_PICK):
        total = len(session.draft_pick_schedule())
        if total > 0:
            pick = min(session.draft_picks_made + 1, total)
            return f"{_EVENT_TITLE_PREFIX} — Drafting ({pick}/{total})"
        return f"{_EVENT_TITLE_PREFIX} — Drafting"
    if phase == PugPhase.MAP_VOTE:
        return f"{_EVENT_TITLE_PREFIX} — Map Vote"
    if phase == PugPhase.BOOKING:
        return f"{_EVENT_TITLE_PREFIX} — Starting Server"
    if phase == PugPhase.LIVE:
        base = (
            f"{_EVENT_TITLE_PREFIX} — Live: {session.selected_map}"
            if session.selected_map
            else f"{_EVENT_TITLE_PREFIX} — Live"
        )
        if (
            next_queue is not None
            and next_queue.phase == PugPhase.QUEUE
            and len(next_queue.players) > 0
        ):
            return (
                f"{base} (Next: {len(next_queue.players)}/{next_queue.max_players})"
            )[:100]
        return base[:100]
    return None


class LiveEventManager:
    """Creates, updates, and ends a live external ScheduledEvent per guild."""

    def __init__(self, config: BotConfig) -> None:
        self.config = config
        self._events: dict[int, discord.ScheduledEvent] = {}
        self._titles: dict[int, str] = {}

    async def sync(
        self,
        guild: discord.Guild | None,
        channel_name: str,
        session: PugSession | None,
        *,
        next_queue: PugSession | None = None,
        adopt_event: Callable[[], Awaitable[discord.ScheduledEvent | None]] | None = None,
    ) -> bool:
        """Ensure the guild's live event matches `session` (or is ended when below threshold).

        Returns True when a new live ScheduledEvent was started (either adopted from a
        planned event or freshly created).
        """
        if guild is None or self.config.live_event_min_players <= 0:
            return False

        title = (
            format_live_event_title(
                session,
                self.config.live_event_min_players,
                next_queue=next_queue,
            )
            if session is not None
            else None
        )
        existing = self._events.get(guild.id)

        if title is None:
            if existing is not None:
                await self._end_event(guild.id, existing)
            return False

        if existing is not None:
            if self._titles.get(guild.id) == title:
                return False
            try:
                updated = await existing.edit(name=title)
                self._events[guild.id] = updated or existing
                self._titles[guild.id] = title
                return False
            except discord.NotFound:
                self._events.pop(guild.id, None)
                self._titles.pop(guild.id, None)
            except discord.Forbidden as exc:
                if getattr(exc, "code", None) == 180000:
                    logger.info(
                        "Live Discord event in %s already finished; recreating.",
                        guild.name,
                    )
                    self._events.pop(guild.id, None)
                    self._titles.pop(guild.id, None)
                else:
                    logger.warning("Failed to update live Discord event: %s", exc)
                    return False
            except discord.HTTPException as exc:
                logger.warning("Failed to update live Discord event: %s", exc)
                return False

        location = f"#{channel_name}"[:100]
        if adopt_event is not None:
            try:
                planned = await adopt_event()
            except Exception as exc:
                logger.warning("Failed to claim planned Discord event: %s", exc)
                planned = None
            if planned is not None:
                now_utc = datetime.now(timezone.utc)
                planned_start = getattr(planned, "start_time", None)
                base_start = (
                    max(now_utc, planned_start)
                    if isinstance(planned_start, datetime)
                    and planned_start.tzinfo is not None
                    else now_utc
                )
                adopted_end = base_start + timedelta(hours=4)
                try:
                    updated = await planned.edit(
                        name=title,
                        description="TF2 Highlander PUG in progress — join in #"
                        + channel_name,
                        end_time=adopted_end,
                        location=location,
                    )
                    target_ev = updated or planned
                    if target_ev.status == discord.EventStatus.scheduled:
                        started = await target_ev.start()
                        target_ev = started or target_ev
                    self._events[guild.id] = target_ev
                    self._titles[guild.id] = title
                    return True
                except (
                    discord.NotFound,
                    discord.Forbidden,
                    discord.HTTPException,
                ) as exc:
                    logger.warning(
                        "Failed to adopt planned Discord event, creating fresh live event: %s",
                        exc,
                    )

        start_time = datetime.now(timezone.utc) + timedelta(seconds=15)
        end_time = start_time + timedelta(hours=4)
        try:
            event = await guild.create_scheduled_event(
                name=title,
                description="TF2 Highlander PUG in progress — join in #" + channel_name,
                start_time=start_time,
                end_time=end_time,
                entity_type=discord.EntityType.external,
                privacy_level=discord.PrivacyLevel.guild_only,
                location=location,
            )
            started = await event.start()
            self._events[guild.id] = started or event
            self._titles[guild.id] = title
            return True
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.warning("Failed to start live Discord event: %s", exc)
            return False

    async def cleanup_stale(
        self, guild: discord.Guild | None, bot_user_id: int | None
    ) -> int:
        """End any leftover bot-created Highlander PUG events after a restart."""
        if guild is None or bot_user_id is None:
            return 0
        cleaned = 0
        try:
            events = await guild.fetch_scheduled_events()
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.debug("Could not fetch scheduled events in %s: %s", guild.name, exc)
            return 0

        for ev in events:
            if ev.creator_id != bot_user_id:
                continue
            if not (ev.name or "").startswith(_EVENT_TITLE_PREFIX):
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
            logger.info("Cleaned up %d stale live Discord event(s)", cleaned)
        return cleaned

    async def end_all(self) -> None:
        """End all live events currently managed by this bot (called on shutdown)."""
        for guild_id, event in list(self._events.items()):
            await self._end_event(guild_id, event)

    async def _end_event(
        self, guild_id: int, event: discord.ScheduledEvent
    ) -> None:
        self._events.pop(guild_id, None)
        self._titles.pop(guild_id, None)
        try:
            if event.status == discord.EventStatus.active:
                await event.end()
            else:
                await event.delete()
        except discord.NotFound:
            pass
        except discord.Forbidden as exc:
            if getattr(exc, "code", None) != 180000:
                logger.warning("Failed to end live Discord event: %s", exc)
        except discord.HTTPException as exc:
            logger.warning("Failed to end live Discord event: %s", exc)
