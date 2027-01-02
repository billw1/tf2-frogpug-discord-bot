"""Configuration loader splitting secrets (.env) and settings (settings.toml)."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

DEFAULT_MAP_POOL: tuple[str, ...] = (
    # "cp_steel_f12",
    "koth_ashville_final1",
    "koth_cascade_rc1a",
    "koth_product_final",
    "koth_proot_b6c-alt2",
    "pl_swiftwater_final1",
    "pl_upward_f12",
    "pl_vigil_rc10",
)

DEFAULT_CLASS_EMOJI_NAMES: dict[str, str] = {
    "Scout": "scout",
    "Soldier": "soldier",
    "Pyro": "pyro",
    "Demoman": "demo",
    "Heavy": "heavy",
    "Engineer": "engi",
    "Medic": "medic",
    "Sniper": "sniper",
    "Spy": "spy",
}

DEFAULT_MAP_VOTE_RECENCY_WEIGHTS: tuple[float, ...] = (0.5, 0.75)
VALID_VC_MOVE_MODES: frozenset[str] = frozenset(
    {"immediate", "log_only", "match_start"}
)

DEFAULT_PLANNER_SLOTS: tuple[str, ...] = (
    "18:00",
    "19:00",
    "20:00",
    "21:00",
    "22:00",
)


def _optional_int_env(name: str) -> int | None:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw else None


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw else default


def _bool_env(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _section_val(
    toml_data: dict[str, Any], section: str, key: str
) -> tuple[bool, Any]:
    sec = toml_data.get(section)
    if isinstance(sec, dict) and key in sec:
        return True, sec[key]
    return False, None


def _pick_str(
    toml_data: dict[str, Any], section: str, key: str, env_name: str, default: str
) -> str:
    found, val = _section_val(toml_data, section, key)
    if found:
        return str(val).strip()
    return os.getenv(env_name, default).strip()


def _pick_int(
    toml_data: dict[str, Any], section: str, key: str, env_name: str, default: int
) -> int:
    found, val = _section_val(toml_data, section, key)
    if found:
        return int(val)
    return _int_env(env_name, default)


def _pick_optional_id(
    toml_data: dict[str, Any], section: str, key: str, env_name: str
) -> int | None:
    found, val = _section_val(toml_data, section, key)
    if found:
        if val is None or val == "" or val == 0:
            return None
        return int(val)
    return _optional_int_env(env_name)


def _pick_bool(
    toml_data: dict[str, Any], section: str, key: str, env_name: str, default: bool
) -> bool:
    found, val = _section_val(toml_data, section, key)
    if found:
        return bool(val)
    return _bool_env(env_name, default)


@dataclass(frozen=True)
class BotConfig:
    """Typed runtime configuration loaded from `.env` (secrets) and `settings.toml`."""

    discord_token: str = ""
    serveme_api_key: str = ""
    serveme_base_url: str = "https://au.serveme.tf"
    preferred_server_prefix: str = ""
    hl_stopwatch_config: str = "ozfortress_hl_stopwatch"
    hl_koth_config: str = "ozfortress_hl_koth"
    hl_whitelist_keyword: str = ""
    tournament_readymode: int = 0
    reuse_server: bool = True
    auto_extend_server: bool = True

    pug_channel_id: int | None = None
    announcements_channel_id: int | None = None
    plan_channel_id: int | None = None
    lobby_voice_channel_id: int | None = None
    blu_voice_channel_id: int | None = None
    red_voice_channel_id: int | None = None
    dm_connect: bool = False
    live_event_min_players: int = 6

    tadpole_role_name: str = "Tadpole"
    experienced_role_name: str = "Experienced"
    pug_host_role_name: str = "Pug Hosts"
    captain_banned_role_name: str = "Captain Banned"
    class_ban_role_prefix: str = "⛔"

    team_size: int = 9
    draft_order: str = "snake"
    mode_vote: bool = False
    restricted_max_tadpoles: int = 4
    queue_expire_timeout: int = 5400
    queue_nudge_grace: int = 600
    ready_up_timeout: int = 120
    auto_ready_timeout: int = 300
    mode_vote_timeout: int = 30
    captain_volunteer_timeout: int = 60
    draft_pick_timeout: int = 120
    class_pick_timeout: int = 90
    map_vote_timeout: int = 30

    match_poll_interval: int = 30
    match_start_grace_seconds: int = 300
    match_end_min_players: int = 2
    match_end_consecutive_checks: int = 2
    rcon_log_host: str = ""
    rcon_log_port: int = 0
    vc_move_mode: str = "immediate"

    dev_mode: bool = False
    mock_serveme: bool = False
    class_emoji_mode: bool = False
    class_emoji_names: dict[str, str] = field(
        default_factory=lambda: dict(DEFAULT_CLASS_EMOJI_NAMES)
    )
    map_vote_recency_weights: tuple[float, ...] = DEFAULT_MAP_VOTE_RECENCY_WEIGHTS
    map_thumbnails_dir: Path = field(default_factory=lambda: Path("assets") / "maps")
    map_thumbnail_cache_dir: Path = field(
        default_factory=lambda: Path("data") / "map_thumbnails"
    )
    map_thumbnails: dict[str, str] = field(default_factory=dict)

    map_pool: tuple[str, ...] = field(default_factory=lambda: DEFAULT_MAP_POOL)
    history_file: Path = field(default_factory=lambda: Path("data") / "history.json")
    plans_file: Path = field(default_factory=lambda: Path("data") / "plans.json")

    planner_timezone: str = "Australia/Sydney"
    planner_default_slots: tuple[str, ...] = DEFAULT_PLANNER_SLOTS
    planner_ping_role: str = "Pugger"
    planner_min_rsvps: int = 0
    planner_confident_rsvps: int = 0
    planner_announce_before_minutes: int = 60
    planner_reminder_before_minutes: int = 15
    planner_fill_ping_cooldown_minutes: int = 15
    planner_fill_match_window_minutes: int = 45

    tf2esports_enabled: bool = True
    tf2esports_invite_url: str = ""
    tf2esports_region: str = "AU"
    tf2esports_format: str = "Highlander"

    @property
    def effective_announcements_channel_id(self) -> int | None:
        """Return `#pug-announcements` channel ID, falling back to legacy `plan_channel_id`."""
        return self.announcements_channel_id or self.plan_channel_id

    @property
    def effective_planner_min_rsvps(self) -> int:
        """Return effective minimum RSVPs for deadline auto-announce."""
        max_players = max(2, self.team_size * 2)
        if self.planner_min_rsvps > 0:
            return self.planner_min_rsvps
        return min(max_players, max(2, round(max_players * 0.78)))

    @property
    def effective_planner_confident_rsvps(self) -> int:
        """Return effective high-confidence RSVP threshold for early auto-announce."""
        max_players = max(2, self.team_size * 2)
        base = (
            self.planner_confident_rsvps
            if self.planner_confident_rsvps > 0
            else max_players
        )
        return max(self.effective_planner_min_rsvps, base)

    def config_keyword_for_map(self, map_name: str) -> str:
        """Return the Ozfortress HL config keyword matching the given TF2 map."""
        lower = map_name.lower()
        if lower.startswith("koth_"):
            return self.hl_koth_config
        return self.hl_stopwatch_config

    @classmethod
    def load(
        cls,
        env_path: str | Path | None = None,
        settings_path: str | Path | None = Path("settings.toml"),
    ) -> BotConfig:
        """Load secrets from `.env` and bot settings from `settings.toml`.

        Values in `settings.toml` take precedence for non-secret settings, with
        environment variables supported as a fallback.
        """
        if env_path is not None:
            load_dotenv(env_path)
        else:
            load_dotenv()

        toml_data: dict[str, Any] = {}
        if settings_path is not None:
            path = Path(settings_path)
            if path.exists():
                with path.open("rb") as fh:
                    toml_data = tomllib.load(fh)

        found_maps, raw_toml_maps = _section_val(toml_data, "pug", "maps")
        if found_maps and isinstance(raw_toml_maps, list):
            map_pool = tuple(str(m).strip() for m in raw_toml_maps if str(m).strip())
        else:
            raw_maps = os.getenv("MAP_POOL", "").strip()
            map_pool = (
                tuple(m.strip() for m in raw_maps.split(",") if m.strip())
                if raw_maps
                else DEFAULT_MAP_POOL
            )

        found_weights, raw_toml_weights = _section_val(
            toml_data, "pug", "map_vote_recency_weights"
        )
        if found_weights and isinstance(raw_toml_weights, list):
            recency_weights = tuple(
                max(0.0, float(w)) for w in raw_toml_weights
            )
        else:
            raw_weights = os.getenv("MAP_VOTE_RECENCY_WEIGHTS", "").strip()
            recency_weights = (
                tuple(
                    max(0.0, float(w.strip()))
                    for w in raw_weights.split(",")
                    if w.strip()
                )
                if raw_weights
                else DEFAULT_MAP_VOTE_RECENCY_WEIGHTS
            )

        raw_thumbs_dir = _pick_str(
            toml_data, "maps", "thumbnails_dir", "MAP_THUMBNAILS_DIR", "assets/maps"
        )
        map_thumbnails_dir = Path(raw_thumbs_dir) if raw_thumbs_dir else Path("assets") / "maps"

        raw_thumbs_section = (
            toml_data.get("maps", {}).get("thumbnails", {})
            if isinstance(toml_data.get("maps"), dict)
            and isinstance(toml_data.get("maps", {}).get("thumbnails"), dict)
            else {}
        )
        map_thumbnails = {
            str(k).strip().lower(): str(v).strip()
            for k, v in raw_thumbs_section.items()
            if str(k).strip() and str(v).strip()
        }

        found_plan_slots, raw_plan_slots = _section_val(
            toml_data, "planner", "default_slots"
        )
        if found_plan_slots and isinstance(raw_plan_slots, list):
            planner_default_slots = tuple(
                str(s).strip() for s in raw_plan_slots if str(s).strip()
            ) or DEFAULT_PLANNER_SLOTS
        else:
            raw_slots_env = os.getenv("PLANNER_DEFAULT_SLOTS", "").strip()
            planner_default_slots = (
                tuple(s.strip() for s in raw_slots_env.split(",") if s.strip())
                if raw_slots_env
                else DEFAULT_PLANNER_SLOTS
            )

        raw_vc_move_mode = _pick_str(
            toml_data, "match_monitor", "vc_move_mode", "VC_MOVE_MODE", "immediate"
        ).lower()
        vc_move_mode = (
            raw_vc_move_mode if raw_vc_move_mode in VALID_VC_MOVE_MODES else "immediate"
        )

        return cls(
            discord_token=os.getenv("DISCORD_TOKEN", "").strip(),
            serveme_api_key=os.getenv("SERVEME_API_KEY", "").strip(),
            serveme_base_url=_pick_str(
                toml_data, "serveme", "base_url", "SERVEME_BASE_URL", "https://au.serveme.tf"
            ).rstrip("/"),
            preferred_server_prefix=_pick_str(
                toml_data, "serveme", "preferred_server_prefix", "PREFERRED_SERVER_PREFIX", ""
            ),
            hl_stopwatch_config=_pick_str(
                toml_data,
                "serveme",
                "hl_stopwatch_config",
                "HL_STOPWATCH_CONFIG",
                "ozfortress_hl_stopwatch",
            ),
            hl_koth_config=_pick_str(
                toml_data, "serveme", "hl_koth_config", "HL_KOTH_CONFIG", "ozfortress_hl_koth"
            ),
            hl_whitelist_keyword=_pick_str(
                toml_data, "serveme", "hl_whitelist_keyword", "HL_WHITELIST_KEYWORD", ""
            ),
            tournament_readymode=_pick_int(
                toml_data, "serveme", "tournament_readymode", "TOURNAMENT_READYMODE", 0
            ),
            reuse_server=_pick_bool(
                toml_data, "serveme", "reuse_server", "REUSE_SERVER", True
            ),
            auto_extend_server=_pick_bool(
                toml_data,
                "serveme",
                "auto_extend_server",
                "AUTO_EXTEND_SERVER",
                True,
            ),
            pug_channel_id=_pick_optional_id(
                toml_data, "discord", "pug_channel_id", "PUG_CHANNEL_ID"
            ),
            announcements_channel_id=_pick_optional_id(
                toml_data,
                "discord",
                "announcements_channel_id",
                "ANNOUNCEMENTS_CHANNEL_ID",
            ),
            plan_channel_id=_pick_optional_id(
                toml_data, "discord", "plan_channel_id", "PLAN_CHANNEL_ID"
            ),
            lobby_voice_channel_id=_pick_optional_id(
                toml_data, "discord", "lobby_voice_channel_id", "LOBBY_VOICE_CHANNEL_ID"
            ),
            blu_voice_channel_id=_pick_optional_id(
                toml_data, "discord", "blu_voice_channel_id", "BLU_VOICE_CHANNEL_ID"
            ),
            red_voice_channel_id=_pick_optional_id(
                toml_data, "discord", "red_voice_channel_id", "RED_VOICE_CHANNEL_ID"
            ),
            dm_connect=_pick_bool(
                toml_data, "discord", "dm_connect", "DM_CONNECT", False
            ),
            live_event_min_players=_pick_int(
                toml_data,
                "discord",
                "live_event_min_players",
                "LIVE_EVENT_MIN_PLAYERS",
                6,
            ),
            tadpole_role_name=_pick_str(
                toml_data, "roles", "tadpole", "TADPOLE_ROLE_NAME", "Tadpole"
            ),
            experienced_role_name=_pick_str(
                toml_data, "roles", "experienced", "EXPERIENCED_ROLE_NAME", "Experienced"
            ),
            pug_host_role_name=_pick_str(
                toml_data, "roles", "pug_host", "PUG_HOST_ROLE_NAME", "Pug Hosts"
            ),
            captain_banned_role_name=_pick_str(
                toml_data,
                "roles",
                "captain_banned",
                "CAPTAIN_BANNED_ROLE_NAME",
                "Captain Banned",
            ),
            class_ban_role_prefix=_pick_str(
                toml_data, "roles", "class_ban_prefix", "CLASS_BAN_ROLE_PREFIX", "⛔"
            ),
            team_size=_pick_int(toml_data, "pug", "team_size", "TEAM_SIZE", 9),
            draft_order=_pick_str(
                toml_data, "pug", "draft_order", "DRAFT_ORDER", "snake"
            ).lower(),
            mode_vote=_pick_bool(
                toml_data, "pug", "mode_vote", "MODE_VOTE", False
            ),
            restricted_max_tadpoles=_pick_int(
                toml_data,
                "pug",
                "restricted_max_tadpoles",
                "RESTRICTED_MAX_TADPOLES",
                4,
            ),
            queue_expire_timeout=_pick_int(
                toml_data, "timers", "queue_expire", "QUEUE_EXPIRE_TIMEOUT", 5400
            ),
            queue_nudge_grace=_pick_int(
                toml_data, "timers", "queue_nudge_grace", "QUEUE_NUDGE_GRACE", 600
            ),
            ready_up_timeout=_pick_int(
                toml_data, "timers", "ready_up", "READY_UP_TIMEOUT", 120
            ),
            auto_ready_timeout=max(
                0,
                _pick_int(
                    toml_data, "timers", "auto_ready", "AUTO_READY_TIMEOUT", 300
                ),
            ),
            mode_vote_timeout=_pick_int(
                toml_data, "timers", "mode_vote", "MODE_VOTE_TIMEOUT", 30
            ),
            captain_volunteer_timeout=_pick_int(
                toml_data, "timers", "captain_volunteer", "CAPTAIN_VOLUNTEER_TIMEOUT", 60
            ),
            draft_pick_timeout=_pick_int(
                toml_data, "timers", "draft_pick", "DRAFT_PICK_TIMEOUT", 120
            ),
            class_pick_timeout=_pick_int(
                toml_data, "timers", "class_pick", "CLASS_PICK_TIMEOUT", 90
            ),
            map_vote_timeout=_pick_int(
                toml_data, "timers", "map_vote", "MAP_VOTE_TIMEOUT", 30
            ),
            match_poll_interval=_pick_int(
                toml_data, "match_monitor", "poll_interval", "MATCH_POLL_INTERVAL", 30
            ),
            match_start_grace_seconds=_pick_int(
                toml_data,
                "match_monitor",
                "start_grace_seconds",
                "MATCH_START_GRACE_SECONDS",
                300,
            ),
            match_end_min_players=_pick_int(
                toml_data, "match_monitor", "end_min_players", "MATCH_END_MIN_PLAYERS", 2
            ),
            match_end_consecutive_checks=_pick_int(
                toml_data,
                "match_monitor",
                "end_consecutive_checks",
                "MATCH_END_CONSECUTIVE_CHECKS",
                2,
            ),
            rcon_log_host=_pick_str(
                toml_data, "match_monitor", "rcon_log_host", "RCON_LOG_HOST", ""
            ),
            rcon_log_port=max(
                0,
                _pick_int(
                    toml_data, "match_monitor", "rcon_log_port", "RCON_LOG_PORT", 0
                ),
            ),
            vc_move_mode=vc_move_mode,
            dev_mode=_pick_bool(toml_data, "dev", "dev_mode", "DEV_MODE", False),
            mock_serveme=_pick_bool(
                toml_data, "dev", "mock_serveme", "MOCK_SERVEME", False
            ),
            class_emoji_mode=_pick_bool(
                toml_data, "display", "class_emoji_mode", "CLASS_EMOJI_MODE", False
            ),
            class_emoji_names={
                **DEFAULT_CLASS_EMOJI_NAMES,
                **(
                    toml_data.get("display", {}).get("class_emojis", {})
                    if isinstance(toml_data.get("display"), dict)
                    and isinstance(toml_data.get("display", {}).get("class_emojis"), dict)
                    else {}
                ),
            },
            map_vote_recency_weights=recency_weights,
            map_thumbnails_dir=map_thumbnails_dir,
            map_thumbnails=map_thumbnails,
            map_pool=map_pool,
            planner_timezone=_pick_str(
                toml_data, "planner", "timezone", "PLANNER_TIMEZONE", "Australia/Sydney"
            )
            or "Australia/Sydney",
            planner_default_slots=planner_default_slots,
            planner_ping_role=_pick_str(
                toml_data, "planner", "ping_role", "PLANNER_PING_ROLE", "Pugger"
            ),
            planner_min_rsvps=max(
                0,
                _pick_int(
                    toml_data, "planner", "min_rsvps", "PLANNER_MIN_RSVPS", 0
                ),
            ),
            planner_confident_rsvps=max(
                0,
                _pick_int(
                    toml_data,
                    "planner",
                    "confident_rsvps",
                    "PLANNER_CONFIDENT_RSVPS",
                    0,
                ),
            ),
            planner_announce_before_minutes=max(
                1,
                _pick_int(
                    toml_data,
                    "planner",
                    "announce_before_minutes",
                    "PLANNER_ANNOUNCE_BEFORE_MINUTES",
                    60,
                ),
            ),
            planner_reminder_before_minutes=max(
                1,
                _pick_int(
                    toml_data,
                    "planner",
                    "reminder_before_minutes",
                    "PLANNER_REMINDER_BEFORE_MINUTES",
                    15,
                ),
            ),
            planner_fill_ping_cooldown_minutes=max(
                0,
                _pick_int(
                    toml_data,
                    "planner",
                    "fill_ping_cooldown_minutes",
                    "PLANNER_FILL_PING_COOLDOWN_MINUTES",
                    15,
                ),
            ),
            planner_fill_match_window_minutes=max(
                0,
                _pick_int(
                    toml_data,
                    "planner",
                    "fill_match_window_minutes",
                    "PLANNER_FILL_MATCH_WINDOW_MINUTES",
                    45,
                ),
            ),
            tf2esports_enabled=_pick_bool(
                toml_data,
                "tf2esports",
                "enabled",
                "TF2ESPORTS_ENABLED",
                True,
            ),
            tf2esports_invite_url=_pick_str(
                toml_data,
                "tf2esports",
                "invite_url",
                "TF2ESPORTS_INVITE_URL",
                "",
            ),
            tf2esports_region=(
                _pick_str(
                    toml_data,
                    "tf2esports",
                    "region",
                    "TF2ESPORTS_REGION",
                    "AU",
                )
                or "AU"
            ),
            tf2esports_format=(
                _pick_str(
                    toml_data,
                    "tf2esports",
                    "format",
                    "TF2ESPORTS_FORMAT",
                    "Highlander",
                )
                or "Highlander"
            ),
        )

    @classmethod
    def from_env(cls, env_path: str | Path | None = None) -> BotConfig:
        """Backward-compatible alias for `BotConfig.load()`."""
        return cls.load(env_path=env_path)
