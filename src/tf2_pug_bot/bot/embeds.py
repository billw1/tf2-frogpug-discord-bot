"""Concise Discord embed builders for every phase of a TF2 Highlander PUG."""

from __future__ import annotations

import time
from typing import Mapping

import discord

from tf2_pug_bot.config import BotConfig
from tf2_pug_bot.pug.engine import PugSession
from tf2_pug_bot.pug.models import (
    DraftOrder,
    MapVoteResult,
    Player,
    PugMode,
    PugPhase,
    Team,
    TF2Class,
)

QUEUE_LEGEND = "🐸 = Tadpole • 🎖️ = Experienced • 🛡️ = Med Priority"


def resolve_class_emojis(
    guild: discord.Guild | None, config: BotConfig
) -> dict[TF2Class, str]:
    """Resolve custom server emoji strings (<:name:id>) for each TF2Class when enabled."""
    if not config.class_emoji_mode or guild is None:
        return {}
    by_name = {emoji.name.lower(): str(emoji) for emoji in guild.emojis}
    resolved: dict[TF2Class, str] = {}
    for cls in TF2Class:
        target = config.class_emoji_names.get(cls.value, "").strip().lower()
        if target and target in by_name:
            resolved[cls] = by_name[target]
    return resolved


def _class_label(
    cls: TF2Class, class_emojis: Mapping[TF2Class, str] | None
) -> str:
    if class_emojis and cls in class_emojis:
        return class_emojis[cls]
    return cls.value


def format_timer_bar(
    deadline_ts: int | None,
    total_seconds: int | None,
    *,
    now: float | None = None,
    width: int = 12,
) -> str:
    """Render a monospace CLI progress bar paired with Discord's relative timestamp."""
    if not deadline_ts:
        return ""
    if not total_seconds or total_seconds <= 0:
        return f"⏱️ <t:{deadline_ts}:R>"
    current = time.time() if now is None else now
    remaining = max(0.0, deadline_ts - current)
    ratio = min(1.0, remaining / total_seconds)
    filled = round(ratio * width)
    bar = f"{'█' * filled}{'░' * (width - filled)}"
    return f"`[{bar}]` <t:{deadline_ts}:R>"


def format_draft_order_bar(session: PugSession) -> tuple[str, str]:
    """Return (pick_counter, order_strip) grouped into 4-pick snake cycles."""
    schedule = session.draft_pick_schedule()
    if not schedule:
        return "", ""
    total = len(schedule)
    drafted_count = session.draft_picks_made
    pending_indices = set(session.pending_pick_indices.values())
    can_draft = session.can_draft_next_player()
    current = min(drafted_count, total - 1)
    reset_at = (
        session.draft_tadpole_count
        if (
            session.draft_order == DraftOrder.SNAKE
            and session.mode == PugMode.RESTRICTED
            and session.draft_tadpole_count % 2 == 1
            and 0 < session.draft_tadpole_count < total
        )
        else None
    )

    def _token(idx: int) -> str:
        dot = "🔵" if schedule[idx] == "BLU" else "🔴"
        if idx in pending_indices:
            return "⏳"
        if idx < drafted_count:
            return "✓"
        if can_draft and idx == drafted_count:
            return f"**[{dot}]**"
        return dot

    def _chunk_range(start: int, end: int) -> list[str]:
        return [
            "".join(_token(i) for i in range(pos, min(pos + 4, end)))
            for pos in range(start, end, 4)
        ]

    if reset_at is not None:
        left = " ".join(_chunk_range(0, reset_at))
        right = " ".join(_chunk_range(reset_at, total))
        strip = f"{left} │ {right}"
    else:
        strip = " ".join(_chunk_range(0, total))

    if can_draft:
        counter = f"Pick {drafted_count + 1}/{total}"
    elif drafted_count >= total:
        counter = f"Pick {total}/{total}"
    else:
        counter = f"Pick {drafted_count}/{total}"
    return counter, strip


def _mention_or_name(user_id: int | None, session: PugSession) -> str:
    if user_id is None:
        return "—"
    if user_id < 0:
        player = session.players.get(user_id)
        return f"**{player.display_name}**" if player else f"**Sim#{abs(user_id)}**"
    return f"<@{user_id}>"


def format_draft_class_hints(
    player: Player,
    session: PugSession,
    *,
    class_emojis: Mapping[TF2Class, str] | None = None,
) -> str:
    """Format compact ⭐ (strong open class) and ⛔ (active Tadpole ban) hints for drafting."""
    if player.is_tadpole or not player.banned_classes:
        return ""

    active_bans: set[TF2Class] = (
        set(player.banned_classes) & session.tadpole_classes_played()
        if session.mode == PugMode.RESTRICTED
        else set()
    )
    open_classes = set(session.active_team.open_classes())
    strong_open = (set(player.banned_classes) - active_bans) & open_classes

    sep = " " if class_emojis else ", "
    parts: list[str] = []
    if strong_open:
        names = sep.join(
            _class_label(c, class_emojis)
            for c in sorted(strong_open, key=lambda c: c.value)
        )
        parts.append(f"⭐ {names}")
    if active_bans:
        names = sep.join(
            _class_label(c, class_emojis)
            for c in sorted(active_bans, key=lambda c: c.value)
        )
        parts.append(f"⛔ {names}")
    return " · ".join(parts)


def _format_player_tag(
    player: Player,
    session: PugSession,
    *,
    show_draft_hints: bool = False,
    class_emojis: Mapping[TF2Class, str] | None = None,
) -> str:
    badges: list[str] = []
    if player.is_tadpole:
        badges.append("🐸")
    if player.is_experienced:
        badges.append("🎖️")
    if session.is_med_immune(player.user_id):
        badges.append("🛡️")
    badge_str = f" {' '.join(badges)}" if badges else ""

    hints = ""
    if show_draft_hints:
        hint_text = format_draft_class_hints(
            player, session, class_emojis=class_emojis
        )
        if hint_text:
            hints = f" ({hint_text})"
    return f"{_mention_or_name(player.user_id, session)}{badge_str}{hints}"


def _format_team_roster(
    team: Team,
    session: PugSession,
    *,
    class_emojis: Mapping[TF2Class, str] | None = None,
) -> str:
    lines: list[str] = []
    for cls in TF2Class:
        prefix = (
            f"{class_emojis[cls]}"
            if class_emojis and cls in class_emojis
            else f"**{cls.value}:**"
        )
        player = team.roster.get(cls)
        if player is not None:
            icons = ""
            if player.user_id == team.captain_id:
                icons += " 👑"
            if player.is_tadpole:
                icons += " 🐸"
            elif player.is_experienced:
                icons += " 🎖️"
            if player.user_id in session.auto_picked_ids:
                icons += " 🎲"
            lines.append(
                f"{prefix} {_mention_or_name(player.user_id, session)}{icons}"
            )
        else:
            lines.append(f"{prefix} —")
    pending_uid = session.pending_class_picks.get(team.name)
    if pending_uid is not None and pending_uid in session.players:
        auto_badge = " 🎲" if pending_uid in session.auto_picked_ids else ""
        lines.append(
            f"⏳ {_mention_or_name(pending_uid, session)}{auto_badge}"
        )
    return "\n".join(lines)


def _mode_badge(mode: PugMode) -> str:
    return "🔒 Restricted" if mode == PugMode.RESTRICTED else "🔓 Unrestricted"


def _mode_draft_note(session: PugSession) -> str:
    """Return a concise note explaining how the active mode affects the draft."""
    demo_sniper = (
        "Tadpole Demo/Sniper override on"
        if session.allow_tadpole_demo_sniper
        else "Tadpoles can't play Demo/Sniper"
    )
    if session.mode == PugMode.RESTRICTED:
        return (
            f"🐸 Tadpoles drafted first · ⛔ bans active on Tadpoles' classes · {demo_sniper}"
        )
    return f"Open draft · No ⛔ class bans · {demo_sniper}"


def format_map_vote_odds_bar(probability: float, width: int = 10) -> str:
    """Render a compact Unicode bar representing a map's weighted draw odds."""
    clamped = max(0.0, min(1.0, probability))
    filled = round(clamped * width)
    return "█" * filled + "░" * (width - filled)


def format_multiplier_tag(multiplier: float) -> str:
    """Format a recency multiplier cleanly (e.g. 0.5 -> '0.5x', 0.75 -> '0.75x')."""
    if multiplier <= 0.0:
        return "locked"
    return f"{multiplier:.2f}".rstrip("0").rstrip(".") + "x"


def format_map_vote_result_summary(result: MapVoteResult) -> str:
    """Return a concise summary line describing the completed weighted draw."""
    pct = round(result.winner_probability * 100)
    votes_word = "vote" if result.winner_votes == 1 else "votes"
    extra = (
        f", {format_multiplier_tag(result.winner_multiplier)} recent"
        if result.winner_multiplier < 1.0
        else ""
    )
    return (
        f"Weighted draw selected **`{result.winner}`** "
        f"(**{pct}%** odds — {result.winner_votes} {votes_word}{extra})"
    )


def build_pug_embed(
    session: PugSession,
    *,
    deadline_ts: int | None = None,
    total_seconds: int | None = None,
    captain_override_unlocked: bool = False,
    status_note: str | None = None,
    reused_server: bool = False,
    dm_connect: bool = False,
    class_emojis: Mapping[TF2Class, str] | None = None,
    map_grid_attachment: str | None = None,
    active_is_live: bool = True,
    plan_notice: str | None = None,
) -> discord.Embed:
    """Build the live status embed for the current PUG phase."""
    timer = format_timer_bar(deadline_ts, total_seconds)
    footer_text = status_note

    if session.phase == PugPhase.QUEUE:
        if session.is_queue_waiting:
            title = (
                f"Next Highlander PUG ({len(session.players)}/{session.max_players}) — Full"
            )
            description = (
                "⏳ Queue full! Ready-Up will start automatically when the live match finishes."
                if active_is_live
                else "⏳ Queue full! Ready-Up will start automatically when the current PUG finishes."
            )
            color = discord.Color.gold()
        elif session.defer_ready_up:
            title = f"Next Highlander PUG ({len(session.players)}/{session.max_players})"
            description = (
                "Live match in progress — add up for the next PUG."
                if active_is_live
                else "PUG in progress — add up for the next PUG."
            )
            if plan_notice:
                description = f"{description}\n{plan_notice}"
            color = discord.Color.blurple()
        else:
            title = f"Highlander PUG ({len(session.players)}/{session.max_players})"
            description = plan_notice or None
            color = discord.Color.blurple()
        embed = discord.Embed(
            title=title,
            description=description,
            color=color,
        )
        if session.players:
            lines = [
                f"{idx}. {_format_player_tag(p, session)}"
                for idx, p in enumerate(session.players.values(), start=1)
            ]
            embed.add_field(name="Players", value="\n".join(lines), inline=False)
        else:
            embed.add_field(name="Players", value="*Empty*", inline=False)
        footer_text = (
            f"{QUEUE_LEGEND}\n{status_note}" if status_note else QUEUE_LEGEND
        )

    elif session.phase == PugPhase.READY_UP:
        embed = discord.Embed(
            title=f"Ready Up ({len(session.ready_ids)}/{session.max_players})",
            description=timer or None,
            color=discord.Color.gold(),
        )
        lines = [
            f"{'✅' if p.user_id in session.ready_ids else '⏳'} {_mention_or_name(p.user_id, session)}"
            for p in session.players.values()
        ]
        embed.add_field(name="Players", value="\n".join(lines), inline=False)

    elif session.phase == PugPhase.MODE_VOTE:
        desc = f"Ties → **Unrestricted**\n{timer}" if timer else "Ties → **Unrestricted**"
        restricted, unrestricted = session.mode_vote_counts()
        embed = discord.Embed(
            title="Mode Vote",
            description=desc,
            color=discord.Color.teal(),
        )
        embed.add_field(
            name="🔒 Restricted",
            value=f"**{restricted}**\n🐸 Tadpoles drafted first · ⛔ bans active on Tadpoles' classes",
            inline=True,
        )
        embed.add_field(
            name="🔓 Unrestricted",
            value=f"**{unrestricted}**\nOpen draft · No ⛔ class bans",
            inline=True,
        )

    elif session.phase == PugPhase.CAPTAIN_VOLUNTEER:
        desc_lines = [f"-# {_mode_draft_note(session)}", "Random fill if under 2"]
        if timer:
            desc_lines.append(timer)
        embed = discord.Embed(
            title=f"Captains ({len(session.captain_volunteers)}/2) — {_mode_badge(session.mode)}",
            description="\n".join(desc_lines),
            color=discord.Color.orange(),
        )
        vols = (
            "\n".join(
                f"👑 {_mention_or_name(uid, session)}"
                for uid in session.captain_volunteers
            )
            if session.captain_volunteers
            else "*None yet*"
        )
        embed.add_field(name="Volunteers", value=vols, inline=False)

    elif session.phase == PugPhase.CAPTAIN_CLASS_PICK:
        desc_lines = [
            f"-# {_mode_draft_note(session)}",
            (
                f"👑 **BLU:** {_mention_or_name(session.blu.captain_id, session)} • "
                f"**RED:** {_mention_or_name(session.red.captain_id, session)}"
            ),
        ]
        if timer:
            desc_lines.append(timer)
        embed = discord.Embed(
            title=f"Captain Class Pick — {_mode_badge(session.mode)}",
            description="\n".join(desc_lines),
            color=discord.Color.blue(),
        )
        embed.add_field(
            name="🔵 BLU",
            value=_format_team_roster(session.blu, session, class_emojis=class_emojis),
            inline=True,
        )
        embed.add_field(
            name="🔴 RED",
            value=_format_team_roster(session.red, session, class_emojis=class_emojis),
            inline=True,
        )

    elif session.phase in (PugPhase.DRAFT_PLAYER_PICK, PugPhase.DRAFT_CLASS_PICK):
        team = session.active_team
        pick_counter, order_strip = format_draft_order_bar(session)
        desc_lines: list[str] = [f"-# {_mode_draft_note(session)}"]
        if session.can_draft_next_player():
            tier_label, eligible = session.eligible_draft_players()
            if tier_label:
                desc_lines.append(f"Priority: **{tier_label}**")
            next_non_tad = next((p for p in eligible if not p.is_tadpole), None)
            if next_non_tad is not None:
                forced_cls = session.forced_demo_sniper_for_team(
                    team, exclude_user_id=next_non_tad.user_id
                )
                if forced_cls:
                    cls_text = " / ".join(
                        _class_label(c, class_emojis) for c in forced_cls
                    )
                    desc_lines.append(
                        f"⚠️ **{team.name}**'s next non-Tadpole pick must play **{cls_text}** "
                        "(Tadpoles can't play Demo/Sniper)"
                    )
        if pick_counter:
            desc_lines.append(f"**{pick_counter}**")
        if order_strip:
            desc_lines.append(order_strip)

        if session.can_draft_next_player():
            color = discord.Color.blue() if team.name == "BLU" else discord.Color.red()
        else:
            color = discord.Color.purple()

        embed = discord.Embed(
            title=f"Draft — {_mode_badge(session.mode)}",
            description="\n".join(desc_lines) or None,
            color=color,
        )
        embed.add_field(
            name="🔵 BLU",
            value=_format_team_roster(session.blu, session, class_emojis=class_emojis),
            inline=True,
        )
        embed.add_field(
            name="🔴 RED",
            value=_format_team_roster(session.red, session, class_emojis=class_emojis),
            inline=True,
        )

        if session.mode == PugMode.RESTRICTED:
            tad_classes = session.tadpole_classes_played()
            if tad_classes:
                sep = " " if class_emojis else ", "
                tad_text = sep.join(
                    _class_label(c, class_emojis)
                    for c in sorted(tad_classes, key=lambda c: c.value)
                )
                embed.add_field(
                    name="🐸 Tadpole Classes", value=tad_text, inline=False
                )

        if session.unpicked_ids:
            pool_lines = [
                _format_player_tag(
                    session.players[uid],
                    session,
                    show_draft_hints=True,
                    class_emojis=class_emojis,
                )
                for uid in session.unpicked_ids
            ]
            embed.add_field(
                name=f"Pool ({len(session.unpicked_ids)})",
                value="\n".join(pool_lines),
                inline=False,
            )

    elif session.phase == PugPhase.MAP_VOTE:
        voted_count = len(session.map_votes)
        desc_parts: list[str] = []
        if timer:
            desc_parts.append(timer)
        desc_parts.append(
            f"**{voted_count}/{session.max_players}** voted — weighted draw "
            "(each vote adds odds; recently played maps have reduced weight)."
        )
        embed = discord.Embed(
            title=f"Map Vote — {_mode_badge(session.mode)}",
            description="\n".join(desc_parts),
            color=discord.Color.green(),
        )
        embed.add_field(
            name="🔵 BLU",
            value=_format_team_roster(session.blu, session, class_emojis=class_emojis),
            inline=True,
        )
        embed.add_field(
            name="🔴 RED",
            value=_format_team_roster(session.red, session, class_emojis=class_emojis),
            inline=True,
        )
        if map_grid_attachment:
            embed.set_image(url=f"attachment://{map_grid_attachment}")
        else:
            breakdown_lines: list[str] = []
            for entry in session.map_vote_breakdown():
                bar = format_map_vote_odds_bar(entry.probability, width=8)
                pct = round(entry.probability * 100)
                recency = (
                    f" · 🕒 {format_multiplier_tag(entry.multiplier)}"
                    if entry.multiplier < 1.0
                    else ""
                )
                breakdown_lines.append(
                    f"`{bar}` **{pct}%** `{entry.map_name}` ({entry.votes}){recency}"
                )
            if breakdown_lines:
                embed.add_field(
                    name="Weighted Odds",
                    value="\n".join(breakdown_lines),
                    inline=False,
                )

    elif session.phase == PugPhase.BOOKING:
        desc_lines = [f"Map: **`{session.selected_map}`**"]
        if session.map_vote_result is not None:
            desc_lines.append(format_map_vote_result_summary(session.map_vote_result))
        embed = discord.Embed(
            title="Starting Server...",
            description="\n".join(desc_lines),
            color=discord.Color.light_grey(),
        )
        if map_grid_attachment:
            embed.set_image(url=f"attachment://{map_grid_attachment}")

    elif session.phase == PugPhase.LIVE:
        srv = session.server
        reused_tag = " *(reused)*" if reused_server else ""
        connect_hint = (
            "Connect info DM'd (or click **Connect** below)."
            if dm_connect
            else "Click **Connect** below for server info."
        )
        desc_lines = [
            f"**Server:** {srv.server_name if srv else 'N/A'}{reused_tag}",
            connect_hint,
        ]
        if session.map_vote_result is not None:
            desc_lines.append(format_map_vote_result_summary(session.map_vote_result))
        if srv and srv.stv_connect:
            desc_lines.append(f"**STV:** `{srv.stv_connect}`")
        if srv and srv.sdr_stv_connect:
            desc_lines.append(f"**STV (SDR):** `{srv.sdr_stv_connect}`")
        embed = discord.Embed(
            title=f"Live — {session.selected_map} ({_mode_badge(session.mode)})",
            description="\n".join(desc_lines),
            color=discord.Color.brand_green(),
        )
        embed.add_field(
            name="🔵 BLU",
            value=_format_team_roster(session.blu, session, class_emojis=class_emojis),
            inline=True,
        )
        embed.add_field(
            name="🔴 RED",
            value=_format_team_roster(session.red, session, class_emojis=class_emojis),
            inline=True,
        )
        if map_grid_attachment:
            embed.set_image(url=f"attachment://{map_grid_attachment}")

    else:
        embed = discord.Embed(
            title="PUG Cancelled",
            color=discord.Color.dark_grey(),
        )

    if footer_text:
        embed.set_footer(text=footer_text)
    return embed


def build_finished_embed(
    session: PugSession,
    *,
    reason: str,
    returned_vc_count: int = 0,
    class_emojis: Mapping[TF2Class, str] | None = None,
) -> discord.Embed:
    """Build the archived embed replacing the Live PUG message once a match ends."""
    embed = discord.Embed(
        title=f"🏁 Finished — {session.selected_map} ({_mode_badge(session.mode)})",
        description=reason,
        color=discord.Color.dark_grey(),
    )
    embed.add_field(
        name="🔵 BLU",
        value=_format_team_roster(session.blu, session, class_emojis=class_emojis),
        inline=True,
    )
    embed.add_field(
        name="🔴 RED",
        value=_format_team_roster(session.red, session, class_emojis=class_emojis),
        inline=True,
    )
    return embed
