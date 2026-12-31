"""Domain models for TF2 Highlander (9v9) PUGs."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum


class TF2Class(StrEnum):
    """The 9 unique Highlander TF2 classes."""

    SCOUT = "Scout"
    SOLDIER = "Soldier"
    PYRO = "Pyro"
    DEMOMAN = "Demoman"
    HEAVY = "Heavy"
    ENGINEER = "Engineer"
    MEDIC = "Medic"
    SNIPER = "Sniper"
    SPY = "Spy"


TADPOLE_RESTRICTED_CLASSES: frozenset[TF2Class] = frozenset(
    {TF2Class.DEMOMAN, TF2Class.SNIPER}
)

_CLASS_ALIASES: dict[str, TF2Class] = {
    "scout": TF2Class.SCOUT,
    "soldier": TF2Class.SOLDIER,
    "solly": TF2Class.SOLDIER,
    "pyro": TF2Class.PYRO,
    "demoman": TF2Class.DEMOMAN,
    "demo": TF2Class.DEMOMAN,
    "heavy": TF2Class.HEAVY,
    "hoovy": TF2Class.HEAVY,
    "engineer": TF2Class.ENGINEER,
    "engie": TF2Class.ENGINEER,
    "engy": TF2Class.ENGINEER,
    "eng": TF2Class.ENGINEER,
    "medic": TF2Class.MEDIC,
    "med": TF2Class.MEDIC,
    "sniper": TF2Class.SNIPER,
    "spy": TF2Class.SPY,
}


def parse_class_ban_role(role_name: str, prefix: str = "⛔") -> TF2Class | None:
    """Parse a Discord role name like '⛔scout' or '⛔demo' into a TF2Class."""
    cleaned = role_name.strip()
    if not prefix or not cleaned.startswith(prefix):
        return None
    suffix = cleaned[len(prefix) :].strip().lower()
    return _CLASS_ALIASES.get(suffix)


class PugMode(StrEnum):
    """Restricted vs Unrestricted PUG ruleset."""

    RESTRICTED = "restricted"
    UNRESTRICTED = "unrestricted"


class DraftOrder(StrEnum):
    """Captain pick order during the draft."""

    SNAKE = "snake"
    ALTERNATING = "alternating"


class PugPhase(StrEnum):
    """Lifecycle phases of a single PUG session."""

    QUEUE = "queue"
    READY_UP = "ready_up"
    MODE_VOTE = "mode_vote"
    CAPTAIN_VOLUNTEER = "captain_volunteer"
    CAPTAIN_CLASS_PICK = "captain_class_pick"
    DRAFT_PLAYER_PICK = "draft_player_pick"
    DRAFT_CLASS_PICK = "draft_class_pick"
    MAP_VOTE = "map_vote"
    BOOKING = "booking"
    LIVE = "live"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class Player:
    """A Discord user participating in a PUG with parsed role metadata."""

    user_id: int
    display_name: str
    is_tadpole: bool = False
    is_experienced: bool = False
    banned_classes: frozenset[TF2Class] = frozenset()
    is_captain_banned: bool = False


@dataclass
class Team:
    """One side (BLU or RED) of a Highlander PUG."""

    name: str
    captain_id: int | None = None
    roster: dict[TF2Class, Player] = field(default_factory=dict)

    def open_classes(self) -> list[TF2Class]:
        """Return all TF2 classes not yet assigned on this team."""
        return [cls for cls in TF2Class if cls not in self.roster]

    def has_player(self, user_id: int) -> bool:
        """Check whether a player is currently assigned to a class on this team."""
        return any(p.user_id == user_id for p in self.roster.values())

    def class_of(self, user_id: int) -> TF2Class | None:
        """Return the TF2Class assigned to user_id, or None."""
        for cls, player in self.roster.items():
            if player.user_id == user_id:
                return cls
        return None

    def players(self) -> list[Player]:
        """Return all players assigned to this team."""
        return list(self.roster.values())


@dataclass
class ServerInfo:
    """Connection and management details for an au.serveme.tf reservation."""

    reservation_id: int
    server_name: str
    ip_and_port: str
    password: str
    rcon: str
    ends_at: datetime | None = None
    stv_connect: str | None = None
    sdr_ip_and_port: str | None = None
    sdr_stv_connect: str | None = None

    @property
    def host(self) -> str:
        return self.ip_and_port.rsplit(":", 1)[0]

    @property
    def port(self) -> int:
        if ":" not in self.ip_and_port:
            return 27015
        return int(self.ip_and_port.rsplit(":", 1)[1])

    @property
    def connect_string(self) -> str:
        if self.password:
            return f"connect {self.ip_and_port}; password {self.password}"
        return f"connect {self.ip_and_port}"

    @property
    def sdr_connect_string(self) -> str | None:
        if not self.sdr_ip_and_port:
            return None
        if self.password:
            return f"connect {self.sdr_ip_and_port}; password {self.password}"
        return f"connect {self.sdr_ip_and_port}"


_MAP_VERSION_SUFFIX_RE = re.compile(
    r"_(?:final\d*[a-z0-9]*|rc(?:\d+[a-z0-9]*|x)|f\d+[a-z0-9]*|b\d+[a-z0-9]*|a\d+[a-z0-9]*|v\d+[a-z0-9]*|u\d+[a-z0-9]*)(?:-[a-z0-9]+)*$",
    re.IGNORECASE,
)


def canonical_map_key(map_name: str) -> str:
    """Return a version-stripped lowercase map key (e.g. 'pl_upward_f12' -> 'pl_upward')."""
    cleaned = map_name.strip().lower()
    if not cleaned:
        return ""
    return _MAP_VERSION_SUFFIX_RE.sub("", cleaned) or cleaned


@dataclass(frozen=True)
class MapVoteEntry:
    """Computed weighted-vote state for a single map in the map pool."""

    map_name: str
    votes: int
    multiplier: float
    weight: float
    probability: float
    recent_games_ago: int | None = None


@dataclass(frozen=True)
class MapVoteResult:
    """Snapshot of a completed weighted map draw."""

    winner: str
    roll_point: float
    winner_probability: float
    winner_votes: int
    winner_multiplier: float
    entries: tuple[MapVoteEntry, ...]

