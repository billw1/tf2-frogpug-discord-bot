"""List the PUG queue on tf2esports.com."""

from __future__ import annotations

import asyncio
import logging

import aiohttp
import discord
from discord.ext import commands, tasks

from tf2_pug_bot.bot.pug_cog import PugCog
from tf2_pug_bot.pug.models import PugPhase

logger = logging.getLogger(__name__)

STATUS_URL = "https://tf2esports.com/api/leaderboard/pug-queues"


class StatusPushCog(commands.Cog):
    def __init__(self, bot: commands.Bot, pugs: PugCog) -> None:
        self.bot = bot
        self.pugs = pugs
        self.invites: dict[int, str] = {}

    async def cog_load(self) -> None:
        self.push.start()

    async def cog_unload(self) -> None:
        self.push.cancel()

    async def invite(self, channel: discord.TextChannel) -> str:
        if channel.id not in self.invites:
            url = channel.guild.vanity_url
            if url is None:
                try:
                    url = (await channel.create_invite(unique=False)).url
                except discord.HTTPException:
                    url = channel.jump_url
            self.invites[channel.id] = url
        return self.invites[channel.id]

    def payload(self, channel_id: int, name: str, url: str) -> dict:
        queue = self.pugs.channels.get(channel_id)
        active = self.pugs.live_matches.get(channel_id)
        live = active is not None and active.session.phase in (
            PugPhase.BOOKING,
            PugPhase.LIVE,
        )
        current = queue if live or active is None else active
        session = current.session if current is not None else None
        return {
            "id": str(channel_id),
            "name": name,
            "url": url,
            "region": "AU",
            "format": "Highlander",
            "queued": len(session.players) if session else 0,
            "capacity": self.pugs.config.team_size * 2,
            "state": session.phase.value if session else None,
            "games": [{"map": active.session.selected_map}] if live else [],
        }

    @tasks.loop(seconds=30)
    async def push(self) -> None:
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=10)
            ) as http:
                for channel_id in {*self.pugs.channels, *self.pugs.live_matches}:
                    channel = self.bot.get_channel(channel_id)
                    if channel is None:
                        continue
                    payload = self.payload(
                        channel_id, channel.guild.name, await self.invite(channel)
                    )
                    async with http.post(STATUS_URL, json=payload) as resp:
                        resp.raise_for_status()
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            logger.warning("tf2esports.com status push failed: %s", exc)
