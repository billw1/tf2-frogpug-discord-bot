"""Voice channel helpers for moving players between Lobby, BLU, and RED VCs."""

from __future__ import annotations

import logging

import discord

from tf2_pug_bot.config import BotConfig
from tf2_pug_bot.pug.engine import PugSession
from tf2_pug_bot.pug.models import PugPhase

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


def format_vc_status(
    session: PugSession,
    *,
    next_queue: PugSession | None = None,
) -> str | None:
    """Return a concise Voice Channel status line for the current PUG phase."""
    phase = session.phase
    if phase == PugPhase.QUEUE:
        return f"Queue: {len(session.players)}/{session.max_players}"
    if phase == PugPhase.READY_UP:
        return f"Ready Up: {len(session.ready_ids)}/{session.max_players}"
    if phase == PugPhase.MODE_VOTE:
        return "Mode Vote"
    if phase == PugPhase.CAPTAIN_VOLUNTEER:
        return f"Captains: {len(session.captain_volunteers)}/2"
    if phase == PugPhase.CAPTAIN_CLASS_PICK:
        return "Captains Picking"
    if phase in (PugPhase.DRAFT_PLAYER_PICK, PugPhase.DRAFT_CLASS_PICK):
        total = len(session.draft_pick_schedule())
        if total > 0:
            pick = min(session.draft_picks_made + 1, total)
            return f"Drafting ({pick}/{total})"
        return "Drafting"
    if phase == PugPhase.MAP_VOTE:
        return "Map Vote"
    if phase == PugPhase.BOOKING:
        return "Starting Server..."
    if phase == PugPhase.LIVE:
        base = f"Live: {session.selected_map}" if session.selected_map else "Live Match"
        if (
            next_queue is not None
            and next_queue.phase == PugPhase.QUEUE
            and len(next_queue.players) > 0
        ):
            return f"{base} • Next: {len(next_queue.players)}/{next_queue.max_players}"
        return base
    return None


async def set_lobby_vc_status(
    guild: discord.Guild | None,
    config: BotConfig,
    status: str | None,
) -> bool:
    """Update the Lobby Voice Channel status subtitle in the Discord sidebar."""
    if guild is None or not config.lobby_voice_channel_id:
        return False
    lobby_vc = guild.get_channel(config.lobby_voice_channel_id)
    if not isinstance(lobby_vc, discord.VoiceChannel):
        return False
    try:
        await lobby_vc.edit(status=status)
        return True
    except (discord.Forbidden, discord.HTTPException) as exc:
        logger.warning("Failed to update Lobby VC status: %s", exc)
        return False
