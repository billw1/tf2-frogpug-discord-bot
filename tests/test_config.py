"""Unit tests for split .env (secrets) + settings.toml (configuration) loading."""

from __future__ import annotations

from pathlib import Path

from tf2_pug_bot.config import BotConfig


def test_load_split_env_and_settings_toml(tmp_path: Path, monkeypatch) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "DISCORD_TOKEN=secret_discord_token\nSERVEME_API_KEY=secret_serveme_key\n",
        encoding="utf-8",
    )

    settings_file = tmp_path / "settings.toml"
    settings_file.write_text(
        """
[discord]
pug_channel_id = 111222333
lobby_voice_channel_id = 0
live_event_min_players = 8

[roles]
tadpole = "Newbie"
experienced = "Vet"
captain_banned = "No Cap"
class_ban_prefix = "🚫"

[pug]
team_size = 3
draft_order = "alternating"
mode_vote = true
restricted_max_tadpoles = 3
maps = ["pl_upward_f12", "koth_product_final"]

[timers]
queue_expire = 3600
queue_nudge_grace = 300
ready_up = 90
auto_ready = 180
draft_pick = 75
class_pick = 70

[serveme]
tournament_readymode = 1
reuse_server = false
auto_extend_server = false

[match_monitor]
rcon_log_host = "159.13.35.11"
rcon_log_port = 27500
vc_move_mode = "log_only"

[dev]
dev_mode = true
mock_serveme = true

[display]
class_emoji_mode = true
""".strip(),
        encoding="utf-8",
    )

    monkeypatch.delenv("DISCORD_TOKEN", raising=False)
    monkeypatch.delenv("SERVEME_API_KEY", raising=False)

    cfg = BotConfig.load(env_path=env_file, settings_path=settings_file)
    assert cfg.discord_token == "secret_discord_token"
    assert cfg.serveme_api_key == "secret_serveme_key"
    assert cfg.pug_channel_id == 111222333
    assert cfg.lobby_voice_channel_id is None
    assert cfg.live_event_min_players == 8
    assert cfg.tadpole_role_name == "Newbie"
    assert cfg.experienced_role_name == "Vet"
    assert cfg.captain_banned_role_name == "No Cap"
    assert cfg.class_ban_role_prefix == "🚫"
    assert cfg.team_size == 3
    assert cfg.draft_order == "alternating"
    assert cfg.mode_vote is True
    assert cfg.restricted_max_tadpoles == 3
    assert cfg.map_pool == ("pl_upward_f12", "koth_product_final")
    assert cfg.queue_expire_timeout == 3600
    assert cfg.queue_nudge_grace == 300
    assert cfg.ready_up_timeout == 90
    assert cfg.auto_ready_timeout == 180
    assert cfg.draft_pick_timeout == 75
    assert cfg.class_pick_timeout == 70
    assert cfg.tournament_readymode == 1
    assert cfg.reuse_server is False
    assert cfg.auto_extend_server is False
    assert cfg.rcon_log_host == "159.13.35.11"
    assert cfg.rcon_log_port == 27500
    assert cfg.vc_move_mode == "log_only"
    assert cfg.dev_mode is True
    assert cfg.mock_serveme is True
    assert cfg.class_emoji_mode is True
    assert cfg.class_emoji_names["Demoman"] == "demo"
    assert cfg.class_emoji_names["Engineer"] == "engi"

    default_cfg = BotConfig()
    assert default_cfg.captain_banned_role_name == "Captain Banned"
    assert default_cfg.mode_vote is False
    assert default_cfg.restricted_max_tadpoles == 4
    assert default_cfg.ready_up_timeout == 120
    assert default_cfg.auto_ready_timeout == 300
    assert default_cfg.class_pick_timeout == 90
    assert default_cfg.auto_extend_server is True
    assert default_cfg.rcon_log_host == ""
    assert default_cfg.rcon_log_port == 0
    assert default_cfg.vc_move_mode == "immediate"

    disabled_auto_file = tmp_path / "disabled_auto.toml"
    disabled_auto_file.write_text("[timers]\nauto_ready = 0\n", encoding="utf-8")
    assert (
        BotConfig.load(env_path=env_file, settings_path=disabled_auto_file).auto_ready_timeout
        == 0
    )

    invalid_mode_file = tmp_path / "invalid_mode.toml"
    invalid_mode_file.write_text(
        '[match_monitor]\nvc_move_mode = "bogus"\n', encoding="utf-8"
    )
    invalid_cfg = BotConfig.load(env_path=env_file, settings_path=invalid_mode_file)
    assert invalid_cfg.vc_move_mode == "immediate"


def test_load_planner_settings_and_autoscaling(tmp_path: Path, monkeypatch) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("DISCORD_TOKEN=tok\n", encoding="utf-8")

    # Auto-scaled defaults for 9v9 (18 players)
    cfg_9v9 = BotConfig(team_size=9)
    assert cfg_9v9.effective_planner_min_rsvps == 14
    assert cfg_9v9.effective_planner_confident_rsvps == 18

    # Auto-scaled defaults for dev 2v2 (4 players)
    cfg_2v2 = BotConfig(team_size=2)
    assert cfg_2v2.effective_planner_min_rsvps == 3
    assert cfg_2v2.effective_planner_confident_rsvps == 4

    settings_file = tmp_path / "settings.toml"
    settings_file.write_text(
        """
[discord]
plan_channel_id = 444555666

[pug]
team_size = 9

[planner]
timezone = "Australia/Sydney"
default_slots = ["19:00", "20:00", "21:00"]
ping_role = "Pugger"
min_rsvps = 15
confident_rsvps = 18
announce_before_minutes = 45
reminder_before_minutes = 20
fill_ping_cooldown_minutes = 10
""".strip(),
        encoding="utf-8",
    )

    monkeypatch.delenv("PLAN_CHANNEL_ID", raising=False)
    monkeypatch.delenv("ANNOUNCEMENTS_CHANNEL_ID", raising=False)
    cfg = BotConfig.load(env_path=env_file, settings_path=settings_file)
    assert cfg.plan_channel_id == 444555666
    assert cfg.effective_announcements_channel_id == 444555666
    assert cfg.planner_timezone == "Australia/Sydney"
    assert cfg.planner_default_slots == ("19:00", "20:00", "21:00")
    assert cfg.planner_ping_role == "Pugger"
    assert cfg.effective_planner_min_rsvps == 15
    assert cfg.effective_planner_confident_rsvps == 18
    assert cfg.planner_announce_before_minutes == 45
    assert cfg.planner_reminder_before_minutes == 20
    assert cfg.planner_fill_ping_cooldown_minutes == 10
    assert cfg.planner_fill_match_window_minutes == 45

    # Explicit fill_match_window_minutes = 0 disables direct poll pings
    win_file = tmp_path / "win.toml"
    win_file.write_text("[planner]\nfill_match_window_minutes = 0\n", encoding="utf-8")
    assert BotConfig.load(env_path=env_file, settings_path=win_file).planner_fill_match_window_minutes == 0

    # announcements_channel_id takes precedence over legacy plan_channel_id
    ann_file = tmp_path / "ann.toml"
    ann_file.write_text(
        "[discord]\nannouncements_channel_id = 777888999\nplan_channel_id = 444555666\n",
        encoding="utf-8",
    )
    ann_cfg = BotConfig.load(env_path=env_file, settings_path=ann_file)
    assert ann_cfg.announcements_channel_id == 777888999
    assert ann_cfg.effective_announcements_channel_id == 777888999


def test_load_tf2esports_settings(tmp_path: Path, monkeypatch) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("DISCORD_TOKEN=tok\n", encoding="utf-8")

    monkeypatch.delenv("TF2ESPORTS_ENABLED", raising=False)
    monkeypatch.delenv("TF2ESPORTS_INVITE_URL", raising=False)
    monkeypatch.delenv("TF2ESPORTS_REGION", raising=False)
    monkeypatch.delenv("TF2ESPORTS_FORMAT", raising=False)

    defaults = BotConfig.load(env_path=env_file, settings_path=tmp_path / "missing.toml")
    assert defaults.tf2esports_enabled is True
    assert defaults.tf2esports_invite_url == ""
    assert defaults.tf2esports_region == "AU"
    assert defaults.tf2esports_format == "Highlander"

    settings_file = tmp_path / "settings.toml"
    settings_file.write_text(
        """
[tf2esports]
enabled = false
invite_url = "https://discord.gg/frogpug"
region = "NA"
format = "6v6"
""".strip(),
        encoding="utf-8",
    )
    cfg = BotConfig.load(env_path=env_file, settings_path=settings_file)
    assert cfg.tf2esports_enabled is False
    assert cfg.tf2esports_invite_url == "https://discord.gg/frogpug"
    assert cfg.tf2esports_region == "NA"
    assert cfg.tf2esports_format == "6v6"
