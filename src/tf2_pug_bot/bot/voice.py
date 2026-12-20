"""Voice channel helpers for moving players between Lobby, BLU, and RED VCs."""

from __future__ import annotations

import logging

import discord

from tf2_pug_bot.config import BotConfig
from tf2_pug_bot.pug.engine import PugSession

logger = logging.getLogger(__name__)


async def move_teams_to_vc(
    guild: discord.Guild, session: PugSession, config: BotConfig
) -> int:
    """Move participants currently in the Lobby VC into BLU and RED team VCs."""
    if not (
        config.lobby_voice_channel_id
        and config.blu_voice_channel_id
        and config.red_voice_channel_id
    ):
        return 0

    blu_vc = guild.get_channel(config.blu_voice_channel_id)
    red_vc = guild.get_channel(config.red_voice_channel_id)
    if not isinstance(blu_vc, discord.VoiceChannel) or not isinstance(
        red_vc, discord.VoiceChannel
    ):
        logger.warning("Configured BLU/RED voice channels could not be found.")
        return 0

    moved = 0
    for team, target_vc in ((session.blu, blu_vc), (session.red, red_vc)):
        for player in team.players():
            member = guild.get_member(player.user_id)
            if (
                member is None
                or member.voice is None
                or member.voice.channel is None
                or member.voice.channel.id != config.lobby_voice_channel_id
            ):
                continue
            try:
                await member.move_to(target_vc, reason="TF2 Highlander PUG started")
                moved += 1
            except (discord.Forbidden, discord.HTTPException) as exc:
                logger.warning("Failed to move %s to %s: %s", member, target_vc, exc)
    return moved


async def return_players_to_lobby(
    guild: discord.Guild, session: PugSession, config: BotConfig
) -> int:
    """Move players from BLU/RED VCs back to the Lobby VC after a PUG ends."""
    if not (
        config.lobby_voice_channel_id
        and config.blu_voice_channel_id
        and config.red_voice_channel_id
    ):
        return 0

    lobby_vc = guild.get_channel(config.lobby_voice_channel_id)
    if not isinstance(lobby_vc, discord.VoiceChannel):
        logger.warning("Configured Lobby voice channel could not be found.")
        return 0

    team_vc_ids = {config.blu_voice_channel_id, config.red_voice_channel_id}
    moved = 0

    # Move any member currently in BLU or RED VC (including subs) back to Lobby
    seen_ids: set[int] = set()
    for vc_id in team_vc_ids:
        vc = guild.get_channel(vc_id)
        if not isinstance(vc, discord.VoiceChannel):
            continue
        for member in list(vc.members):
            if member.id in seen_ids:
                continue
            seen_ids.add(member.id)
            try:
                await member.move_to(lobby_vc, reason="TF2 Highlander PUG ended")
                moved += 1
            except (discord.Forbidden, discord.HTTPException) as exc:
                logger.warning("Failed to return %s to Lobby VC: %s", member, exc)
    return moved
