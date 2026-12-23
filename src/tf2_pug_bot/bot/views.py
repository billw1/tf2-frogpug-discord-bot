"""Interactive Discord UI Views (Buttons & Select Menus) for each PUG phase."""

from __future__ import annotations

from typing import TYPE_CHECKING, Mapping

import discord

from tf2_pug_bot.bot.embeds import format_draft_class_hints
from tf2_pug_bot.pug.engine import PugSession
from tf2_pug_bot.pug.models import PugMode, PugPhase, TF2Class

if TYPE_CHECKING:
    from tf2_pug_bot.bot.pug_cog import PugCog


class QueueView(discord.ui.View):
    def __init__(self, cog: PugCog, channel_id: int) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.channel_id = channel_id

    @discord.ui.button(label="Join", style=discord.ButtonStyle.success, emoji="➕")
    async def join_button(
        self, interaction: discord.Interaction, _: discord.ui.Button
    ) -> None:
        await self.cog.handle_join(interaction, self.channel_id)

    @discord.ui.button(label="Leave", style=discord.ButtonStyle.danger, emoji="➖")
    async def leave_button(
        self, interaction: discord.Interaction, _: discord.ui.Button
    ) -> None:
        await self.cog.handle_leave(interaction, self.channel_id)


class QueueNudgeView(discord.ui.View):
    def __init__(self, cog: PugCog, channel_id: int) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.channel_id = channel_id
        btn = discord.ui.Button(
            label="Still here",
            style=discord.ButtonStyle.success,
            emoji="✅",
            custom_id=f"pug_still_here:{channel_id}",
        )
        btn.callback = self._on_still_here
        self.add_item(btn)

    async def _on_still_here(self, interaction: discord.Interaction) -> None:
        await self.cog.handle_still_here(interaction, self.channel_id)


class ReadyUpView(discord.ui.View):
    def __init__(self, cog: PugCog, channel_id: int) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.channel_id = channel_id

    @discord.ui.button(label="Ready", style=discord.ButtonStyle.success, emoji="✅")
    async def ready_button(
        self, interaction: discord.Interaction, _: discord.ui.Button
    ) -> None:
        await self.cog.handle_ready(interaction, self.channel_id)

    @discord.ui.button(label="Not Ready", style=discord.ButtonStyle.danger, emoji="✖️")
    async def not_ready_button(
        self, interaction: discord.Interaction, _: discord.ui.Button
    ) -> None:
        await self.cog.handle_not_ready(interaction, self.channel_id)


class ModeVoteView(discord.ui.View):
    def __init__(self, cog: PugCog, channel_id: int) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.channel_id = channel_id

    @discord.ui.button(label="Restricted", style=discord.ButtonStyle.primary, emoji="🔒")
    async def restricted_button(
        self, interaction: discord.Interaction, _: discord.ui.Button
    ) -> None:
        await self.cog.handle_mode_vote(interaction, self.channel_id, PugMode.RESTRICTED)

    @discord.ui.button(
        label="Unrestricted", style=discord.ButtonStyle.secondary, emoji="🔓"
    )
    async def unrestricted_button(
        self, interaction: discord.Interaction, _: discord.ui.Button
    ) -> None:
        await self.cog.handle_mode_vote(
            interaction, self.channel_id, PugMode.UNRESTRICTED
        )


class CaptainVolunteerView(discord.ui.View):
    def __init__(self, cog: PugCog, channel_id: int) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.channel_id = channel_id

    @discord.ui.button(
        label="Volunteer", style=discord.ButtonStyle.primary, emoji="👑"
    )
    async def volunteer_button(
        self, interaction: discord.Interaction, _: discord.ui.Button
    ) -> None:
        await self.cog.handle_captain_volunteer(interaction, self.channel_id)


class _CaptainClassSelect(discord.ui.Select):
    def __init__(
        self,
        cog: PugCog,
        channel_id: int,
        captain_name: str,
        team_name: str,
        allowed_classes: list[TF2Class],
        class_emojis: Mapping[TF2Class, str] | None = None,
    ) -> None:
        options = [
            discord.SelectOption(
                label=cls.value,
                value=cls.value,
                emoji=(
                    discord.PartialEmoji.from_str(class_emojis[cls])
                    if class_emojis and cls in class_emojis
                    else None
                ),
            )
            for cls in allowed_classes
        ]
        super().__init__(
            placeholder=f"{captain_name} — pick class ({team_name})"[:150],
            min_values=1,
            max_values=1,
            options=options,
            custom_id=f"pug_cap_cls:{channel_id}:{team_name}",
        )
        self.cog = cog
        self.channel_id = channel_id

    async def callback(self, interaction: discord.Interaction) -> None:
        chosen = TF2Class(self.values[0])
        await self.cog.handle_captain_class_pick(interaction, self.channel_id, chosen)


class CaptainClassPickView(discord.ui.View):
    def __init__(
        self,
        cog: PugCog,
        channel_id: int,
        session: PugSession,
        class_emojis: Mapping[TF2Class, str] | None = None,
    ) -> None:
        super().__init__(timeout=None)
        for team in (session.blu, session.red):
            if team.captain_id is not None and not team.has_player(team.captain_id):
                captain = session.players[team.captain_id]
                allowed, _ = session.eligible_classes_for(
                    captain, team, is_captain_pick=True
                )
                self.add_item(
                    _CaptainClassSelect(
                        cog,
                        channel_id,
                        captain.display_name,
                        team.name,
                        allowed,
                        class_emojis=class_emojis,
                    )
                )


class _DraftPlayerSelect(discord.ui.Select):
    def __init__(
        self, cog: PugCog, channel_id: int, session: PugSession
    ) -> None:
        tier_label, eligible = session.eligible_draft_players()
        options = []
        for p in eligible[:25]:
            tags: list[str] = []
            if p.is_tadpole:
                tags.append("🐸 Tadpole")
            elif p.is_experienced:
                tags.append("🎖️ Exp")
            if session.is_med_immune(p.user_id):
                tags.append("🛡️ Med Priority")
            hint_text = format_draft_class_hints(p, session)
            if hint_text:
                tags.append(hint_text)
            desc = " • ".join(tags)[:100] if tags else None
            options.append(
                discord.SelectOption(
                    label=p.display_name[:100],
                    value=str(p.user_id),
                    description=desc,
                )
            )
        cap_id = session.active_team.captain_id
        cap_name = (
            session.players[cap_id].display_name
            if cap_id is not None and cap_id in session.players
            else f"{session.active_team.name} Captain"
        )
        tier_suffix = f" · {tier_label}" if tier_label else ""
        super().__init__(
            placeholder=f"{cap_name} — pick player ({session.active_team.name}{tier_suffix})"[:150],
            min_values=1,
            max_values=1,
            options=options,
            custom_id=f"pug_draft_player:{channel_id}",
        )
        self.cog = cog
        self.channel_id = channel_id

    async def callback(self, interaction: discord.Interaction) -> None:
        target_id = int(self.values[0])
        await self.cog.handle_draft_player(interaction, self.channel_id, target_id)


class DraftPlayerView(discord.ui.View):
    def __init__(self, cog: PugCog, channel_id: int, session: PugSession) -> None:
        super().__init__(timeout=None)
        self.add_item(_DraftPlayerSelect(cog, channel_id, session))


class _DraftClassSelect(discord.ui.Select):
    def __init__(
        self,
        cog: PugCog,
        channel_id: int,
        player_name: str,
        team_name: str,
        allowed_classes: list[TF2Class],
        class_emojis: Mapping[TF2Class, str] | None = None,
    ) -> None:
        options = [
            discord.SelectOption(
                label=cls.value,
                value=cls.value,
                emoji=(
                    discord.PartialEmoji.from_str(class_emojis[cls])
                    if class_emojis and cls in class_emojis
                    else None
                ),
            )
            for cls in allowed_classes
        ]
        super().__init__(
            placeholder=f"{player_name} — pick class ({team_name})"[:150],
            min_values=1,
            max_values=1,
            options=options,
            custom_id=f"pug_draft_class:{channel_id}:{team_name}",
        )
        self.cog = cog
        self.channel_id = channel_id
        self.team_name = team_name

    async def callback(self, interaction: discord.Interaction) -> None:
        chosen = TF2Class(self.values[0])
        await self.cog.handle_draft_class_pick(
            interaction, self.channel_id, chosen, team_name=self.team_name
        )


class DraftClassView(discord.ui.View):
    def __init__(
        self,
        cog: PugCog,
        channel_id: int,
        session: PugSession,
        class_emojis: Mapping[TF2Class, str] | None = None,
    ) -> None:
        super().__init__(timeout=None)
        for team_name in ("BLU", "RED"):
            uid = session.pending_class_picks.get(team_name)
            if uid is not None and uid in session.players:
                player = session.players[uid]
                team = session.team_by_name(team_name)
                allowed, _ = session.eligible_classes_for(
                    player, team, is_captain_pick=False
                )
                self.add_item(
                    _DraftClassSelect(
                        cog,
                        channel_id,
                        player.display_name,
                        team.name,
                        allowed,
                        class_emojis=class_emojis,
                    )
                )


class DraftView(discord.ui.View):
    """Unified draft view supporting cross-team overlap (max 2 dropdowns)."""

    def __init__(
        self,
        cog: PugCog,
        channel_id: int,
        session: PugSession,
        class_emojis: Mapping[TF2Class, str] | None = None,
    ) -> None:
        super().__init__(timeout=None)
        if session.can_draft_next_player():
            self.add_item(_DraftPlayerSelect(cog, channel_id, session))
        for team_name in ("BLU", "RED"):
            uid = session.pending_class_picks.get(team_name)
            if uid is not None and uid in session.players:
                player = session.players[uid]
                team = session.team_by_name(team_name)
                allowed, _ = session.eligible_classes_for(
                    player, team, is_captain_pick=False
                )
                self.add_item(
                    _DraftClassSelect(
                        cog,
                        channel_id,
                        player.display_name,
                        team.name,
                        allowed,
                        class_emojis=class_emojis,
                    )
                )


class _MapVoteButton(discord.ui.Button):
    def __init__(self, cog: PugCog, channel_id: int, map_name: str, votes: int) -> None:
        label = f"{map_name} ({votes})" if votes else map_name
        super().__init__(
            label=label[:80],
            style=discord.ButtonStyle.secondary,
            custom_id=f"pug_map:{channel_id}:{map_name}"[:100],
        )
        self.cog = cog
        self.channel_id = channel_id
        self.map_name = map_name

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.cog.handle_map_vote(interaction, self.channel_id, self.map_name)


class MapVoteView(discord.ui.View):
    def __init__(self, cog: PugCog, channel_id: int, session: PugSession) -> None:
        super().__init__(timeout=None)
        tally = session.map_vote_tally()
        for map_name in session.map_pool:
            self.add_item(_MapVoteButton(cog, channel_id, map_name, tally[map_name]))


class LiveMatchView(discord.ui.View):
    def __init__(self, cog: PugCog, channel_id: int) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        self.channel_id = channel_id

    @discord.ui.button(
        label="Connect", style=discord.ButtonStyle.primary, emoji="🔗"
    )
    async def connect_button(
        self, interaction: discord.Interaction, _: discord.ui.Button
    ) -> None:
        await self.cog.handle_get_connect(interaction, self.channel_id)

    @discord.ui.button(
        label="End PUG", style=discord.ButtonStyle.secondary, emoji="🏁"
    )
    async def end_pug_button(
        self, interaction: discord.Interaction, _: discord.ui.Button
    ) -> None:
        await self.cog.handle_end_pug_button(interaction, self.channel_id)

    @discord.ui.button(
        label="End Server", style=discord.ButtonStyle.danger, emoji="🛑"
    )
    async def end_server_button(
        self, interaction: discord.Interaction, _: discord.ui.Button
    ) -> None:
        await self.cog.handle_end_server_button(interaction, self.channel_id)


def build_view_for_phase(
    cog: PugCog,
    channel_id: int,
    session: PugSession,
    *,
    class_emojis: Mapping[TF2Class, str] | None = None,
) -> discord.ui.View | None:
    """Return the interactive Discord View for the session's current phase."""
    if session.phase == PugPhase.QUEUE:
        return QueueView(cog, channel_id)
    if session.phase == PugPhase.READY_UP:
        return ReadyUpView(cog, channel_id)
    if session.phase == PugPhase.MODE_VOTE:
        return ModeVoteView(cog, channel_id)
    if session.phase == PugPhase.CAPTAIN_VOLUNTEER:
        return CaptainVolunteerView(cog, channel_id)
    if session.phase == PugPhase.CAPTAIN_CLASS_PICK:
        return CaptainClassPickView(
            cog, channel_id, session, class_emojis=class_emojis
        )
    if session.phase in (PugPhase.DRAFT_PLAYER_PICK, PugPhase.DRAFT_CLASS_PICK):
        return DraftView(cog, channel_id, session, class_emojis=class_emojis)
    if session.phase == PugPhase.MAP_VOTE:
        return MapVoteView(cog, channel_id, session)
    if session.phase == PugPhase.LIVE:
        return LiveMatchView(cog, channel_id)
    return None
