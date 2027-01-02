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

EMBED_TITLE_LIMIT = 256
EMBED_DESCRIPTION_LIMIT = 4096
EMBED_FIELD_NAME_LIMIT = 256
EMBED_FIELD_VALUE_LIMIT = 1024
EMBED_FOOTER_LIMIT = 2048
EMBED_TOTAL_LIMIT = 6000
EMBED_MAX_FIELDS = 25


def _truncate_text(text: str, limit: int) -> str:
    """Truncate text to at most `limit` chars without slicing mid-mention/emoji tag."""
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[: max(0, limit)]
    cut = text[: limit - 1]
    last_open = cut.rfind("<")
    if last_open != -1 and last_open > cut.rfind(">"):
        cut = cut[:last_open]
    cut = cut.rstrip(" ·,(")
    if not cut:
        return f"{text[: limit - 1]}…"
    return f"{cut}…"


def _chunk_lines(
    lines: list[str], max_len: int = EMBED_FIELD_VALUE_LIMIT
) -> list[str]:
    """Group newline-separated lines into chunks each <= `max_len` characters."""
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    for raw_line in lines:
        line = _truncate_text(raw_line, max_len)
        sep = 1 if current else 0
        if current and current_len + sep + len(line) > max_len:
            chunks.append("\n".join(current))
            current = [line]
            current_len = len(line)
        else:
            current.append(line)
            current_len += sep + len(line)
    if current:
        chunks.append("\n".join(current))
    return chunks


def _add_chunked_field(
    embed: discord.Embed,
    name: str,
    lines: list[str],
    *,
    continuation_name: str = "\u200b",
    inline: bool = False,
    max_len: int = EMBED_FIELD_VALUE_LIMIT,
) -> None:
    """Add a line-based field, splitting cleanly across continuation fields if > 1024 chars."""
    chunks = _chunk_lines(lines, max_len=max_len)
    first_name = _truncate_text(name, EMBED_FIELD_NAME_LIMIT)
    cont_name = _truncate_text(continuation_name, EMBED_FIELD_NAME_LIMIT)
    for idx, chunk in enumerate(chunks):
        if len(embed.fields) >= EMBED_MAX_FIELDS:
            break
        embed.add_field(
            name=first_name if idx == 0 else cont_name,
            value=chunk,
            inline=inline,
        )


def draft_pool_sort_key(player: Player, session: PugSession) -> int:
    """Return rough draft priority bucket for pool display and dropdown ordering.

    Restricted: Tadpoles -> Prev Meds -> Experienced -> Regular.
    Unrestricted: Prev Meds -> Experienced -> Regular -> Tadpoles.
    """
    if session.mode == PugMode.RESTRICTED:
        if player.is_tadpole:
            return 0
        if session.is_med_immune(player.user_id):
            return 1
        if player.is_experienced:
            return 2
        return 3
    if session.is_med_immune(player.user_id):
        return 0
    if player.is_tadpole:
        return 3
    if player.is_experienced:
        return 1
    return 2


def ordered_draft_pool_ids(session: PugSession) -> list[int]:
    """Return `session.unpicked_ids` stably ordered by rough draft priority."""
    return sorted(
        session.unpicked_ids,
        key=lambda uid: draft_pool_sort_key(session.players[uid], session),
    )


def _build_draft_pool_embed(
    session: PugSession,
    *,
    class_emojis: Mapping[TF2Class, str] | None,
    max_total_chars: int,
    footer_text: str | None = None,
) -> discord.Embed | None:
    """Build the 2nd Draft embed (`Pool (N)`) using Embed `description` (4,096-char limit)."""
    ordered_ids = ordered_draft_pool_ids(session)
    if not ordered_ids:
        return None

    pool_title = f"Pool ({len(ordered_ids)})"
    truncated_footer = (
        _truncate_text(footer_text, EMBED_FOOTER_LIMIT) if footer_text else None
    )
    footer_len = len(truncated_footer) if truncated_footer else 0
    desc_budget = min(
        EMBED_DESCRIPTION_LIMIT,
        max(0, max_total_chars - len(pool_title) - footer_len),
    )
    if desc_budget <= 0:
        return None

    candidates: list[tuple[bool, Mapping[TF2Class, str] | None]] = []
    if class_emojis:
        candidates.append((True, class_emojis))
    candidates.append((True, None))
    candidates.append((False, None))

    chosen_desc: str | None = None
    for show_hints, emojis in candidates:
        lines = [
            _format_player_tag(
                session.players[uid],
                session,
                show_draft_hints=show_hints,
                class_emojis=emojis,
            )
            for uid in ordered_ids
        ]
        candidate = "\n".join(lines)
        if len(candidate) <= desc_budget:
            chosen_desc = candidate
            break

    if chosen_desc is None:
        compact_lines = [
            _format_player_tag(session.players[uid], session, show_draft_hints=False)
            for uid in ordered_ids
        ]
        chosen_desc = _truncate_text("\n".join(compact_lines), desc_budget)

    pool_embed = discord.Embed(
        title=pool_title,
        description=chosen_desc,
        color=discord.Color.blurple(),
    )
    if truncated_footer:
        pool_embed.set_footer(text=truncated_footer)
    return pool_embed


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
    def _render(emojis: Mapping[TF2Class, str] | None) -> str:
        lines: list[str] = []
        for cls in TF2Class:
            prefix = (
                f"{emojis[cls]}"
                if emojis and cls in emojis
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

    rendered = _render(class_emojis)
    if len(rendered) > EMBED_FIELD_VALUE_LIMIT and class_emojis:
        rendered = _render(None)
    return _truncate_text(rendered, EMBED_FIELD_VALUE_LIMIT)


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


def build_pug_embeds(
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
) -> list[discord.Embed]:
    """Build the Discord embed list for the current PUG phase.

    During Draft with unpicked players, returns `[draft_embed, pool_embed]` so
    `Pool (N)` uses Embed 2's 4,096-character description (zero field splits).
    All other phases return `[embed]`.
    """
    timer = format_timer_bar(deadline_ts, total_seconds)
    footer_text = status_note
    extra_embeds: list[discord.Embed] = []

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
            _add_chunked_field(embed, "Players", lines, inline=False)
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
            (
                f"✅ {_mention_or_name(p.user_id, session)} *(auto)*"
                if p.user_id in session.auto_ready_ids
                else f"{'✅' if p.user_id in session.ready_ids else '⏳'} {_mention_or_name(p.user_id, session)}"
            )
            for p in session.players.values()
        ]
        _add_chunked_field(embed, "Players", lines, inline=False)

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
        desc_lines = [f"-# {_mode_draft_note(session)}"]
        if session.map_vote_result is not None:
            desc_lines.append(format_map_vote_result_summary(session.map_vote_result))
        elif session.selected_map:
            desc_lines.append(f"🗺️ Map: **`{session.selected_map}`**")
        desc_lines.append("Random fill if under 2")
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
        if map_grid_attachment:
            embed.set_image(url=f"attachment://{map_grid_attachment}")

    elif session.phase == PugPhase.CAPTAIN_CLASS_PICK:
        desc_lines = [f"-# {_mode_draft_note(session)}"]
        if session.selected_map:
            desc_lines.append(f"🗺️ Map: **`{session.selected_map}`**")
        desc_lines.append(
            f"👑 **BLU:** {_mention_or_name(session.blu.captain_id, session)} • "
            f"**RED:** {_mention_or_name(session.red.captain_id, session)}"
        )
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
        if session.selected_map:
            desc_lines.append(f"🗺️ Map: **`{session.selected_map}`**")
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
                    name="🐸 Tadpole Classes",
                    value=_truncate_text(tad_text, EMBED_FIELD_VALUE_LIMIT),
                    inline=False,
                )

        if session.unpicked_ids:
            if embed.title and len(embed.title) > EMBED_TITLE_LIMIT:
                embed.title = _truncate_text(embed.title, EMBED_TITLE_LIMIT)
            if embed.description and len(embed.description) > EMBED_DESCRIPTION_LIMIT:
                embed.description = _truncate_text(
                    embed.description, EMBED_DESCRIPTION_LIMIT
                )
            pool_embed = _build_draft_pool_embed(
                session,
                class_emojis=class_emojis,
                max_total_chars=EMBED_TOTAL_LIMIT - len(embed),
                footer_text=footer_text,
            )
            if pool_embed is not None:
                extra_embeds.append(pool_embed)
                footer_text = None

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
        if session.blu.roster or session.red.roster:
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
                _add_chunked_field(
                    embed, "Weighted Odds", breakdown_lines, inline=False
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

    if embed.title and len(embed.title) > EMBED_TITLE_LIMIT:
        embed.title = _truncate_text(embed.title, EMBED_TITLE_LIMIT)
    if embed.description and len(embed.description) > EMBED_DESCRIPTION_LIMIT:
        embed.description = _truncate_text(
            embed.description, EMBED_DESCRIPTION_LIMIT
        )
    if footer_text:
        embed.set_footer(text=_truncate_text(footer_text, EMBED_FOOTER_LIMIT))
    return [embed, *extra_embeds]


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
    """Build the primary live status embed for the current PUG phase."""
    return build_pug_embeds(
        session,
        deadline_ts=deadline_ts,
        total_seconds=total_seconds,
        captain_override_unlocked=captain_override_unlocked,
        status_note=status_note,
        reused_server=reused_server,
        dm_connect=dm_connect,
        class_emojis=class_emojis,
        map_grid_attachment=map_grid_attachment,
        active_is_live=active_is_live,
        plan_notice=plan_notice,
    )[0]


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
