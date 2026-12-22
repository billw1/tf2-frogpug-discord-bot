"""Core pure-Python state machine for TF2 Highlander (9v9) PUGs."""

from __future__ import annotations

import random
from dataclasses import dataclass, field

from tf2_pug_bot.config import DEFAULT_MAP_POOL
from tf2_pug_bot.pug.models import (
    TADPOLE_RESTRICTED_CLASSES,
    DraftOrder,
    Player,
    PugMode,
    PugPhase,
    ServerInfo,
    Team,
    TF2Class,
)


class PugError(ValueError):
    """Raised when a user attempts an invalid PUG action."""


@dataclass
class PugSession:
    """Manages the complete lifecycle of one TF2 Highlander PUG."""

    team_size: int = 9
    draft_order: DraftOrder = DraftOrder.SNAKE
    map_pool: tuple[str, ...] = DEFAULT_MAP_POOL
    prev_med_ids: frozenset[int] = frozenset()
    allow_tadpole_demo_sniper: bool = False

    phase: PugPhase = PugPhase.QUEUE
    mode: PugMode = PugMode.UNRESTRICTED

    players: dict[int, Player] = field(default_factory=dict)
    ready_ids: set[int] = field(default_factory=set)
    mode_votes: dict[int, PugMode] = field(default_factory=dict)
    captain_volunteers: list[int] = field(default_factory=list)

    blu: Team = field(default_factory=lambda: Team("BLU"))
    red: Team = field(default_factory=lambda: Team("RED"))
    active_team_name: str = "BLU"
    draft_picks_made: int = 0
    draft_tadpole_count: int = 0
    pending_player_id: int | None = None
    unpicked_ids: list[int] = field(default_factory=list)
    auto_picked_ids: set[int] = field(default_factory=set)

    map_votes: dict[int, str] = field(default_factory=dict)
    selected_map: str | None = None
    server: ServerInfo | None = None

    def __post_init__(self) -> None:
        if not 1 <= self.team_size <= 9:
            raise ValueError("team_size must be between 1 and 9")

    @property
    def max_players(self) -> int:
        return self.team_size * 2

    @property
    def active_team(self) -> Team:
        return self.blu if self.active_team_name == "BLU" else self.red

    @property
    def inactive_team(self) -> Team:
        return self.red if self.active_team_name == "BLU" else self.blu

    def is_participant(self, user_id: int) -> bool:
        return user_id in self.players

    def is_med_immune(self, user_id: int) -> bool:
        return user_id in self.prev_med_ids

    # ------------------------------------------------------------------
    # Phase 1: Queue
    # ------------------------------------------------------------------

    def add_player(self, player: Player) -> PugPhase:
        """Add a player to the queue; transitions to READY_UP when full."""
        if self.phase != PugPhase.QUEUE:
            raise PugError("Players can only join during the queue phase.")
        if player.user_id in self.players:
            raise PugError("You are already in the queue.")
        if len(self.players) >= self.max_players:
            raise PugError("The queue is already full.")

        self.players[player.user_id] = player
        if len(self.players) == self.max_players:
            self.phase = PugPhase.READY_UP
            self.ready_ids.clear()
        return self.phase

    def remove_player(self, user_id: int) -> None:
        """Remove a player from the queue."""
        if self.phase != PugPhase.QUEUE:
            raise PugError("You can only leave during the queue phase.")
        if user_id not in self.players:
            raise PugError("You are not in the queue.")
        del self.players[user_id]

    # ------------------------------------------------------------------
    # Phase 2: CS:GO-Style Ready-Up
    # ------------------------------------------------------------------

    def mark_ready(self, user_id: int) -> PugPhase:
        """Mark a queued player ready; transitions to MODE_VOTE when all are ready."""
        if self.phase != PugPhase.READY_UP:
            raise PugError("Ready-up is not active.")
        if user_id not in self.players:
            raise PugError("You are not part of this ready-up.")

        self.ready_ids.add(user_id)
        if len(self.ready_ids) == self.max_players:
            self.phase = PugPhase.MODE_VOTE
            self.mode_votes.clear()
        return self.phase

    def decline_ready(self, user_id: int) -> Player:
        """Remove a player who clicks Not Ready and immediately reopen the queue."""
        if self.phase != PugPhase.READY_UP:
            raise PugError("Ready-up is not active.")
        if user_id not in self.players:
            raise PugError("You are not part of this ready-up.")

        removed = self.players.pop(user_id)
        self.ready_ids.clear()
        self.phase = PugPhase.QUEUE
        return removed

    def resolve_ready_timeout(self) -> list[Player]:
        """Drop unready players on timeout and reopen the queue."""
        if self.phase != PugPhase.READY_UP:
            return []
        dropped = [
            p for uid, p in self.players.items() if uid not in self.ready_ids
        ]
        for player in dropped:
            del self.players[player.user_id]
        self.ready_ids.clear()
        self.phase = PugPhase.QUEUE
        return dropped

    # ------------------------------------------------------------------
    # Phase 3: Mode Vote (Restricted vs Unrestricted; ties -> Unrestricted)
    # ------------------------------------------------------------------

    def cast_mode_vote(self, user_id: int, mode: PugMode) -> PugPhase:
        """Record a participant's mode vote. Ends early on majority or full vote."""
        if self.phase != PugPhase.MODE_VOTE:
            raise PugError("Mode voting is not active.")
        if user_id not in self.players:
            raise PugError("Only match participants can vote on the mode.")

        self.mode_votes[user_id] = mode
        restricted_count, unrestricted_count = self.mode_vote_counts()
        majority = (self.max_players // 2) + 1
        if (
            restricted_count >= majority
            or unrestricted_count >= majority
            or len(self.mode_votes) == self.max_players
        ):
            self.finalize_mode_vote()
        return self.phase

    def mode_vote_counts(self) -> tuple[int, int]:
        """Return (restricted_votes, unrestricted_votes)."""
        restricted = sum(
            1 for v in self.mode_votes.values() if v == PugMode.RESTRICTED
        )
        unrestricted = sum(
            1 for v in self.mode_votes.values() if v == PugMode.UNRESTRICTED
        )
        return restricted, unrestricted

    def finalize_mode_vote(self) -> PugMode:
        """Tally mode votes (ties default to UNRESTRICTED) and enter CAPTAIN_VOLUNTEER."""
        if self.phase != PugPhase.MODE_VOTE:
            return self.mode
        restricted, unrestricted = self.mode_vote_counts()
        if restricted > unrestricted:
            self.mode = PugMode.RESTRICTED
        else:
            self.mode = PugMode.UNRESTRICTED
        self.captain_volunteers.clear()
        self.phase = PugPhase.CAPTAIN_VOLUNTEER
        return self.mode

    # ------------------------------------------------------------------
    # Phase 4: Captain Volunteer & Random Fallback
    # ------------------------------------------------------------------

    def volunteer_captain(
        self, user_id: int, rng: random.Random | None = None
    ) -> PugPhase:
        """Volunteer as captain (Tadpoles cannot volunteer); starts once 2 volunteer."""
        if self.phase != PugPhase.CAPTAIN_VOLUNTEER:
            raise PugError("Captain volunteering is not active.")
        if user_id not in self.players:
            raise PugError("Only match participants can volunteer as captain.")
        if self.players[user_id].is_tadpole:
            raise PugError("Tadpoles cannot volunteer as captain.")
        if user_id in self.captain_volunteers:
            raise PugError("You have already volunteered as captain.")

        self.captain_volunteers.append(user_id)
        if len(self.captain_volunteers) == 2:
            self.finalize_captains(rng=rng)
        return self.phase

    @staticmethod
    def _captain_tier(player: Player) -> int:
        """Return captain skill tier: Tadpole=0, Neither=1, Experienced=2."""
        if player.is_tadpole:
            return 0
        if player.is_experienced:
            return 2
        return 1

    def finalize_captains(
        self, rng: random.Random | None = None
    ) -> tuple[Player, Player]:
        """Pick 2 captains (preferring non-Tadpoles); lower-tier captain gets first pick (BLU)."""
        if self.phase != PugPhase.CAPTAIN_VOLUNTEER:
            raise PugError("Captain volunteering is not active.")
        chooser = rng or random.Random()

        chosen_ids = list(self.captain_volunteers[:2])
        remaining = [uid for uid in self.players if uid not in chosen_ids]
        non_tadpoles = [uid for uid in remaining if not self.players[uid].is_tadpole]
        tadpoles = [uid for uid in remaining if self.players[uid].is_tadpole]

        while len(chosen_ids) < 2:
            pool = non_tadpoles if non_tadpoles else tadpoles
            pick = chooser.choice(pool)
            chosen_ids.append(pick)
            pool.remove(pick)

        # Lower-tier captain gets BLU (first pick); randomize if same tier
        cap_a = self.players[chosen_ids[0]]
        cap_b = self.players[chosen_ids[1]]
        tier_a = self._captain_tier(cap_a)
        tier_b = self._captain_tier(cap_b)
        if tier_b < tier_a or (tier_a == tier_b and chooser.random() < 0.5):
            first_cap, second_cap = cap_b, cap_a
        else:
            first_cap, second_cap = cap_a, cap_b

        self.blu = Team("BLU", captain_id=first_cap.user_id)
        self.red = Team("RED", captain_id=second_cap.user_id)
        self.unpicked_ids = [
            uid
            for uid in self.players
            if uid not in {first_cap.user_id, second_cap.user_id}
        ]
        self.active_team_name = "BLU"
        self.draft_picks_made = 0
        self.draft_tadpole_count = sum(
            1 for uid in self.unpicked_ids if self.players[uid].is_tadpole
        )
        self.pending_player_id = None
        self.phase = PugPhase.CAPTAIN_CLASS_PICK
        return first_cap, second_cap

    # ------------------------------------------------------------------
    # Class Eligibility & Role Rules
    # ------------------------------------------------------------------

    def tadpole_classes_played(self) -> set[TF2Class]:
        """Return all classes currently picked by any Tadpole across both teams."""
        classes: set[TF2Class] = set()
        for team in (self.blu, self.red):
            for cls, player in team.roster.items():
                if player.is_tadpole:
                    classes.add(cls)
        return classes

    def eligible_classes_for(
        self,
        player: Player,
        team: Team,
        *,
        is_captain_pick: bool = False,
    ) -> tuple[list[TF2Class], bool]:
        """Return (allowed_classes, used_fallback) for a player picking on a team.

        Rules enforced:
        - Class must be open on `team`.
        - Tadpoles cannot pick Demoman or Sniper in BOTH modes (unless overridden).
        - In RESTRICTED mode:
          - Captains may pick any class.
          - Non-Tadpole drafted players cannot pick any class in
            `player.banned_classes & tadpole_classes_played()`.
        - If all open classes would be blocked (edge case on final pick), falls back
          to `team.open_classes()` and sets `used_fallback=True`.
        """
        open_classes = team.open_classes()
        allowed = list(open_classes)

        if player.is_tadpole and not self.allow_tadpole_demo_sniper:
            allowed = [c for c in allowed if c not in TADPOLE_RESTRICTED_CLASSES]

        if self.mode == PugMode.RESTRICTED and not player.is_tadpole and not is_captain_pick:
            blocked = set(player.banned_classes) & self.tadpole_classes_played()
            allowed = [c for c in allowed if c not in blocked]

        if not allowed:
            return open_classes, True
        return allowed, False

    # ------------------------------------------------------------------
    # Phase 5: Captain Class Pick
    # ------------------------------------------------------------------

    def captain_team(self, user_id: int) -> Team | None:
        if self.blu.captain_id == user_id:
            return self.blu
        if self.red.captain_id == user_id:
            return self.red
        return None

    def pick_captain_class(self, captain_id: int, tf2_class: TF2Class) -> PugPhase:
        """Assign a captain's class. Moves to DRAFT_PLAYER_PICK once both pick."""
        if self.phase != PugPhase.CAPTAIN_CLASS_PICK:
            raise PugError("Captain class picking is not active.")
        team = self.captain_team(captain_id)
        if team is None:
            raise PugError("Only team captains can pick a captain class.")
        if team.has_player(captain_id):
            raise PugError("You have already picked your class.")

        player = self.players[captain_id]
        allowed, _ = self.eligible_classes_for(player, team, is_captain_pick=True)
        if tf2_class not in allowed:
            raise PugError(
                f"You cannot pick {tf2_class.value} under the current PUG rules."
            )

        team.roster[tf2_class] = player

        both_picked = (
            self.blu.captain_id is not None
            and self.blu.has_player(self.blu.captain_id)
            and self.red.captain_id is not None
            and self.red.has_player(self.red.captain_id)
        )
        if both_picked:
            if not self.unpicked_ids:
                self.phase = PugPhase.MAP_VOTE
                self.map_votes.clear()
            else:
                self.active_team_name = "BLU"
                self.phase = PugPhase.DRAFT_PLAYER_PICK
        return self.phase

    def auto_pick_captain_classes(
        self, rng: random.Random | None = None
    ) -> list[tuple[Player, TF2Class]]:
        """Auto-pick random legal classes for any captain who timed out."""
        if self.phase != PugPhase.CAPTAIN_CLASS_PICK:
            return []
        chooser = rng or random.Random()
        picked: list[tuple[Player, TF2Class]] = []
        for team in (self.blu, self.red):
            cap_id = team.captain_id
            if (
                cap_id is not None
                and not team.has_player(cap_id)
                and self.phase == PugPhase.CAPTAIN_CLASS_PICK
            ):
                captain = self.players[cap_id]
                allowed, _ = self.eligible_classes_for(
                    captain, team, is_captain_pick=True
                )
                chosen = chooser.choice(allowed)
                self.auto_picked_ids.add(cap_id)
                self.pick_captain_class(cap_id, chosen)
                picked.append((captain, chosen))
        return picked

    # ------------------------------------------------------------------
    # Phase 6: Draft (Snake or Alternating) + Per-Pick Class Selection
    # ------------------------------------------------------------------

    def eligible_draft_players(self) -> tuple[str, list[Player]]:
        """Return (tier_label, eligible_players) enforcing pick priority rules.

        Priority order:
        1. Restricted mode: all unpicked Tadpoles first.
        2. Previous-map Medics (Med Priority).
        3. All remaining unpicked players.
        """
        unpicked = [self.players[uid] for uid in self.unpicked_ids]
        if self.mode == PugMode.RESTRICTED:
            tadpoles = [p for p in unpicked if p.is_tadpole]
            if tadpoles:
                return "Tadpoles", tadpoles

        prev_meds = [p for p in unpicked if p.user_id in self.prev_med_ids]
        if prev_meds:
            return "Prev Medics", prev_meds

        return "", unpicked

    def draft_player(self, captain_id: int, target_user_id: int) -> PugPhase:
        """Active captain drafts an eligible player, who must then pick their class."""
        if self.phase != PugPhase.DRAFT_PLAYER_PICK:
            raise PugError("Player drafting is not active.")
        if captain_id != self.active_team.captain_id:
            raise PugError(f"It is {self.active_team.name} captain's turn to pick.")
        if target_user_id not in self.unpicked_ids:
            raise PugError("That player is not available to be drafted.")

        tier_label, eligible = self.eligible_draft_players()
        if not any(p.user_id == target_user_id for p in eligible):
            raise PugError(f"Must pick from: {tier_label or 'eligible players'}.")

        self.unpicked_ids.remove(target_user_id)
        self.pending_player_id = target_user_id

        # If only 1 class remains open on the active team, assign it automatically
        open_classes = self.active_team.open_classes()
        if len(open_classes) == 1:
            self.active_team.roster[open_classes[0]] = self.players[target_user_id]
            self.pending_player_id = None
            return self._advance_after_class_picked()

        self.phase = PugPhase.DRAFT_CLASS_PICK
        return self.phase

    def draft_pick_schedule(self) -> list[str]:
        """Return the full sequence of 'BLU'/'RED' turns for the draft.

        In Restricted snake drafts with an odd number of Tadpoles, the team forced
        to take the extra Tadpole restarts the snake for the remaining players so
        they aren't double-penalized with an extra Tadpole and back-to-back picks
        going to the opponent. If the scheduled team is already full, the pick
        goes to the other team.
        """
        total_picks = max(0, (self.team_size - 1) * 2)
        schedule: list[str] = []
        counts = {"BLU": 1, "RED": 1}
        for pick_index in range(total_picks):
            if self.draft_order == DraftOrder.SNAKE:
                if (
                    self.mode == PugMode.RESTRICTED
                    and self.draft_tadpole_count % 2 == 1
                    and pick_index >= self.draft_tadpole_count
                ):
                    extra_tadpole_team = (
                        "BLU"
                        if ((self.draft_tadpole_count - 1) % 4) in (0, 3)
                        else "RED"
                    )
                    other_team = "RED" if extra_tadpole_team == "BLU" else "BLU"
                    offset = pick_index - self.draft_tadpole_count
                    scheduled = (
                        extra_tadpole_team if (offset % 4) in (0, 3) else other_team
                    )
                else:
                    scheduled = "BLU" if (pick_index % 4) in (0, 3) else "RED"
            else:
                scheduled = "BLU" if (pick_index % 2) == 0 else "RED"

            if counts[scheduled] >= self.team_size:
                scheduled = "RED" if scheduled == "BLU" else "BLU"
            counts[scheduled] += 1
            schedule.append(scheduled)
        return schedule

    def _team_for_pick_index(self, pick_index: int) -> str:
        """Return 'BLU' or 'RED' for the 0-based draft pick index."""
        schedule = self.draft_pick_schedule()
        if 0 <= pick_index < len(schedule):
            return schedule[pick_index]
        return "RED" if len(self.blu.roster) >= self.team_size else "BLU"

    def _advance_after_class_picked(self) -> PugPhase:
        """Advance turn after a drafted player receives their class, auto-placing the last pick."""
        self.draft_picks_made += 1
        if not self.unpicked_ids:
            self.phase = PugPhase.MAP_VOTE
            self.map_votes.clear()
            return self.phase

        self.active_team_name = self._team_for_pick_index(self.draft_picks_made)

        # If only 1 unpicked player remains, auto-draft them to the remaining team
        if len(self.unpicked_ids) == 1:
            last_uid = self.unpicked_ids.pop(0)
            open_classes = self.active_team.open_classes()
            if len(open_classes) == 1:
                self.active_team.roster[open_classes[0]] = self.players[last_uid]
                self.pending_player_id = None
                self.phase = PugPhase.MAP_VOTE
                self.map_votes.clear()
                return self.phase
            self.pending_player_id = last_uid
            self.phase = PugPhase.DRAFT_CLASS_PICK
            return self.phase

        self.phase = PugPhase.DRAFT_PLAYER_PICK
        return self.phase

    def auto_draft_player(self, rng: random.Random | None = None) -> Player:
        """Auto-draft on captain timeout: Experienced -> Neither -> Tadpole among eligible players."""
        if self.phase != PugPhase.DRAFT_PLAYER_PICK or self.active_team.captain_id is None:
            raise PugError("Player drafting is not active.")
        chooser = rng or random.Random()
        _, eligible = self.eligible_draft_players()
        if not eligible:
            raise PugError("No eligible players left to auto-draft.")

        experienced = [p for p in eligible if p.is_experienced and not p.is_tadpole]
        neither = [p for p in eligible if not p.is_experienced and not p.is_tadpole]
        tadpoles = [p for p in eligible if p.is_tadpole]

        bucket = experienced or neither or tadpoles
        chosen = chooser.choice(bucket)
        self.auto_picked_ids.add(chosen.user_id)
        self.draft_player(self.active_team.captain_id, chosen.user_id)
        return chosen

    def pick_drafted_class(
        self,
        actor_id: int,
        tf2_class: TF2Class,
        *,
        allow_captain_override: bool = False,
    ) -> PugPhase:
        """Picked player chooses their class before the turn flips to the other captain."""
        if self.phase != PugPhase.DRAFT_CLASS_PICK or self.pending_player_id is None:
            raise PugError("No player is currently picking a class.")

        is_picked_player = actor_id == self.pending_player_id
        is_override = (
            allow_captain_override and actor_id == self.active_team.captain_id
        )
        if not (is_picked_player or is_override):
            raise PugError("Only the newly drafted player can choose their class.")

        player = self.players[self.pending_player_id]
        team = self.active_team
        allowed, _ = self.eligible_classes_for(player, team, is_captain_pick=False)
        if tf2_class not in allowed:
            raise PugError(
                f"{player.display_name} cannot pick {tf2_class.value} on {team.name}."
            )

        team.roster[tf2_class] = player
        self.pending_player_id = None
        return self._advance_after_class_picked()

    def auto_pick_drafted_class(
        self, rng: random.Random | None = None
    ) -> tuple[Player, TF2Class]:
        """Auto-pick a random legal class if both drafted player and captain override time out."""
        if self.phase != PugPhase.DRAFT_CLASS_PICK or self.pending_player_id is None:
            raise PugError("No player is currently picking a class.")
        chooser = rng or random.Random()
        player = self.players[self.pending_player_id]
        allowed, _ = self.eligible_classes_for(
            player, self.active_team, is_captain_pick=False
        )
        chosen = chooser.choice(allowed)
        self.auto_picked_ids.add(player.user_id)
        self.pick_drafted_class(player.user_id, chosen)
        return player, chosen

    # ------------------------------------------------------------------
    # Phase 7: Map Vote
    # ------------------------------------------------------------------

    def cast_map_vote(
        self, user_id: int, map_name: str, rng: random.Random | None = None
    ) -> PugPhase:
        """Cast or change a participant's map vote. Ends early on majority or full vote."""
        if self.phase != PugPhase.MAP_VOTE:
            raise PugError("Map voting is not active.")
        if user_id not in self.players:
            raise PugError("Only match participants can vote on the map.")
        if map_name not in self.map_pool:
            raise PugError(f"Unknown map: {map_name}")
        self.map_votes[user_id] = map_name

        tally = self.map_vote_tally()
        majority = (self.max_players // 2) + 1
        if (
            max(tally.values(), default=0) >= majority
            or len(self.map_votes) == self.max_players
        ):
            self.finalize_map_vote(rng=rng)
        return self.phase

    def map_vote_tally(self) -> dict[str, int]:
        """Return vote counts for every map in the map pool."""
        counts = {m: 0 for m in self.map_pool}
        for chosen in self.map_votes.values():
            if chosen in counts:
                counts[chosen] += 1
        return counts

    def finalize_map_vote(self, rng: random.Random | None = None) -> str:
        """Select the winning map (random tie-break) and enter BOOKING."""
        if self.phase != PugPhase.MAP_VOTE:
            raise PugError("Map voting is not active.")
        chooser = rng or random.Random()
        tally = self.map_vote_tally()
        top_votes = max(tally.values(), default=0)
        tied = [m for m, count in tally.items() if count == top_votes]
        winner = chooser.choice(tied)
        self.selected_map = winner
        self.phase = PugPhase.BOOKING
        return winner

    # ------------------------------------------------------------------
    # Phase 8: Booking / Live / Admin Helpers
    # ------------------------------------------------------------------

    def mark_live(self, server: ServerInfo) -> None:
        """Attach the booked/reused server and mark the PUG as LIVE."""
        self.server = server
        self.phase = PugPhase.LIVE

    def medic_user_ids(self) -> list[int]:
        """Return the user IDs of players assigned to Medic on BLU and RED."""
        meds: list[int] = []
        for team in (self.blu, self.red):
            med = team.roster.get(TF2Class.MEDIC)
            if med is not None:
                meds.append(med.user_id)
        return meds

    def sub_player(self, out_user_id: int, in_player: Player) -> str:
        """Replace a participant in the roster or unpicked pool with a substitute."""
        if out_user_id not in self.players:
            raise PugError("That player is not in the current PUG.")
        if in_player.user_id in self.players:
            raise PugError("The substitute is already in the current PUG.")

        del self.players[out_user_id]
        self.players[in_player.user_id] = in_player

        if out_user_id in self.ready_ids:
            self.ready_ids.remove(out_user_id)
            self.ready_ids.add(in_player.user_id)

        if out_user_id in self.unpicked_ids:
            idx = self.unpicked_ids.index(out_user_id)
            self.unpicked_ids[idx] = in_player.user_id

        if self.pending_player_id == out_user_id:
            self.pending_player_id = in_player.user_id

        for team in (self.blu, self.red):
            if team.captain_id == out_user_id:
                team.captain_id = in_player.user_id
            cls = team.class_of(out_user_id)
            if cls is not None:
                team.roster[cls] = in_player
                return f"{team.name} {cls.value}"

        return "player pool"

    def sync_player(self, updated: Player) -> bool:
        """Refresh a participant's metadata/roles in-place. Returns True if changed."""
        existing = self.players.get(updated.user_id)
        if existing is None or existing == updated:
            return False
        self.players[updated.user_id] = updated
        for team in (self.blu, self.red):
            cls = team.class_of(updated.user_id)
            if cls is not None:
                team.roster[cls] = updated
        return True

    def force_assign_class(self, user_id: int, tf2_class: TF2Class) -> str:
        """Host/mod escape hatch to swap or reassign a drafted player's class."""
        for team in (self.blu, self.red):
            current = team.class_of(user_id)
            if current is not None:
                if current == tf2_class:
                    return f"{team.name} {tf2_class.value}"
                player = team.roster.pop(current)
                existing = team.roster.get(tf2_class)
                if existing is not None:
                    team.roster[current] = existing
                team.roster[tf2_class] = player
                return f"{team.name} {tf2_class.value}"
        raise PugError("That player has not been assigned to a team yet.")
