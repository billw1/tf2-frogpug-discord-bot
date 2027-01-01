"""List the PUG queue on tf2esports.com."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import aiohttp
import discord
from discord.ext import commands, tasks

from tf2_pug_bot.bot.pug_cog import PugCog
from tf2_pug_bot.pug.models import PugPhase

logger = logging.getLogger(__name__)

STATUS_URL = "https://tf2esports.com/api/leaderboard/pug-queues"
INVITE_CACHE_TTL_SECONDS = 3600.0
INVITE_FALLBACK_TTL_SECONDS = 600.0


class StatusPushCog(commands.Cog):
    """Periodically posts queue count and live match map to tf2esports.com."""

    def __init__(
        self,
        bot: commands.Bot,
        pugs: PugCog,
        *,
        status_url: str = STATUS_URL,
        session: aiohttp.ClientSession | None = None,
        invite_cache_ttl: float = INVITE_CACHE_TTL_SECONDS,
        invite_fallback_ttl: float = INVITE_FALLBACK_TTL_SECONDS,
    ) -> None:
        self.bot = bot
        self.pugs = pugs
        self.status_url = status_url
        self._external_session = session
        self._session: aiohttp.ClientSession | None = session
        self._invite_cache_ttl = invite_cache_ttl
        self._invite_fallback_ttl = invite_fallback_ttl
        # channel_id -> (url, expires_at_monotonic)
        self._invite_cache: dict[int, tuple[str, float]] = {}
        self._failing_channels: set[int] = set()

    async def cog_load(self) -> None:
        self.push.start()

    async def cog_unload(self) -> None:
        self.push.cancel()
        if (
            self._external_session is None
            and self._session is not None
            and not self._session.closed
        ):
            await self._session.close()

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=10)
            )
        return self._session

    def _has_active_session(self, channel_id: int) -> bool:
        queue = self.pugs.channels.get(channel_id)
        if queue is not None and queue.session.phase != PugPhase.CANCELLED:
            return True
        active = self.pugs.live_matches.get(channel_id)
        return active is not None and active.session.phase != PugPhase.CANCELLED

    def _target_channel_ids(self) -> list[int]:
        configured_id = self.pugs.config.pug_channel_id
        if configured_id is not None:
            return [configured_id] if self._has_active_session(configured_id) else []
        return sorted(
            cid
            for cid in {*self.pugs.channels, *self.pugs.live_matches}
            if self._has_active_session(cid)
        )

    async def invite(self, channel: discord.TextChannel) -> str:
        custom_url = self.pugs.config.tf2esports_invite_url.strip()
        if custom_url:
            return custom_url

        vanity_url = channel.guild.vanity_url
        if vanity_url:
            self._invite_cache.pop(channel.id, None)
            return vanity_url

        now = time.monotonic()
        cached = self._invite_cache.get(channel.id)
        if cached is not None:
            url, expires_at = cached
            if now < expires_at:
                return url

        try:
            created = await channel.create_invite(
                unique=False,
                reason="tf2esports.com live PUG listing",
            )
            url = created.url
            self._invite_cache[channel.id] = (url, now + self._invite_cache_ttl)
            return url
        except discord.HTTPException as exc:
            logger.debug(
                "Could not create invite in #%s for tf2esports.com listing (%s); using channel link.",
                getattr(channel, "name", channel.id),
                exc,
            )
            url = channel.jump_url
            self._invite_cache[channel.id] = (url, now + self._invite_fallback_ttl)
            return url

    def payload(
        self, channel_id: int, name: str, url: str
    ) -> dict[str, Any] | None:
        queue = self.pugs.channels.get(channel_id)
        if queue is not None and queue.session.phase == PugPhase.CANCELLED:
            queue = None

        active = self.pugs.live_matches.get(channel_id)
        if active is not None and active.session.phase == PugPhase.CANCELLED:
            active = None

        if queue is None and active is None:
            return None

        live = active is not None and active.session.phase == PugPhase.LIVE
        current = queue if live or active is None else active
        session = current.session if current is not None else None
        games = (
            [{"map": active.session.selected_map}]
            if live and active is not None and active.session.selected_map
            else []
        )
        return {
            "id": str(channel_id),
            "name": name,
            "url": url,
            "region": self.pugs.config.tf2esports_region or "AU",
            "format": self.pugs.config.tf2esports_format or "Highlander",
            "queued": len(session.players) if session is not None else 0,
            "capacity": self.pugs.config.team_size * 2,
            "state": session.phase.value if session is not None else None,
            "games": games,
        }

    @tasks.loop(seconds=30)
    async def push(self) -> None:
        channel_ids = self._target_channel_ids()
        if not channel_ids:
            return

        http = await self._get_session()
        for channel_id in channel_ids:
            channel = self.bot.get_channel(channel_id)
            if not isinstance(channel, discord.TextChannel):
                continue
            try:
                url = await self.invite(channel)
                body = self.payload(channel_id, channel.guild.name, url)
                if body is None:
                    continue
                async with http.post(self.status_url, json=body) as resp:
                    resp.raise_for_status()
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                if channel_id not in self._failing_channels:
                    self._failing_channels.add(channel_id)
                    logger.warning(
                        "tf2esports.com status push failed for #%s: %s",
                        channel.name,
                        exc,
                    )
                else:
                    logger.debug(
                        "tf2esports.com status push still failing for #%s: %s",
                        channel.name,
                        exc,
                    )
            except Exception:
                if channel_id not in self._failing_channels:
                    self._failing_channels.add(channel_id)
                    logger.exception(
                        "Unexpected error pushing tf2esports.com status for #%s",
                        channel.name,
                    )
                else:
                    logger.debug(
                        "Unexpected error still occurring pushing tf2esports.com status for #%s",
                        channel.name,
                        exc_info=True,
                    )
            else:
                if channel_id in self._failing_channels:
                    self._failing_channels.discard(channel_id)
                    logger.info(
                        "tf2esports.com status push recovered for #%s",
                        channel.name,
                    )

    @push.before_loop
    async def before_push(self) -> None:
        await self.bot.wait_until_ready()
