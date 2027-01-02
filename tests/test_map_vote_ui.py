"""Unit tests for weighted map vote grid rendering, thumbnails, config, and LIVE result banner."""

from __future__ import annotations

import io
import random
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import discord
from PIL import Image

from tf2_pug_bot.bot.map_cards import (
    MapThumbnailStore,
    render_map_vote_grid,
    render_map_vote_grid_strips,
    render_map_vote_result_banner,
)
from tf2_pug_bot.bot.pug_cog import ChannelPugState, PugCog
from tf2_pug_bot.bot.views import MapVoteGridLayoutView, MapVoteView
from tf2_pug_bot.config import BotConfig
from tf2_pug_bot.pug.engine import PugSession
from tf2_pug_bot.pug.history import PugHistoryStore
from tf2_pug_bot.pug.models import Player, PugPhase, ServerInfo, canonical_map_key
from tf2_pug_bot.serveme.client import ServemeClient
from tf2_pug_bot.serveme.rcon import SourceRconClient


def test_canonical_map_key_strips_common_tf2_versions() -> None:
    assert canonical_map_key("cp_steel_f12") == "cp_steel"
    assert canonical_map_key("koth_ashville_final1") == "koth_ashville"
    assert canonical_map_key("koth_cascade_rc1a") == "koth_cascade"
    assert canonical_map_key("koth_product_final") == "koth_product"
    assert canonical_map_key("koth_proot_b6c-alt2") == "koth_proot"
    assert canonical_map_key("pl_swiftwater_final1") == "pl_swiftwater"
    assert canonical_map_key("pl_upward_f12") == "pl_upward"
    assert canonical_map_key("pl_vigil_rc10") == "pl_vigil"
    assert canonical_map_key("pl_borneo") == "pl_borneo"


def test_config_loads_map_vote_recency_and_thumbnails(tmp_path: Path) -> None:
    settings = tmp_path / "settings.toml"
    settings.write_text(
        """
[pug]
map_vote_recency_weights = [0.5, 0.75]

[maps]
thumbnails_dir = "custom/maps"

[maps.thumbnails]
pl_upward = "https://example.com/upward.jpg"
koth_product_final = "https://example.com/product.png"
""".strip(),
        encoding="utf-8",
    )
    cfg = BotConfig.load(env_path=tmp_path / ".env", settings_path=settings)
    assert cfg.map_vote_recency_weights == (0.5, 0.75)
    assert cfg.map_thumbnails_dir == Path("custom/maps")
    assert cfg.map_thumbnails["pl_upward"] == "https://example.com/upward.jpg"
    assert cfg.map_thumbnails["koth_product_final"] == "https://example.com/product.png"


async def test_thumbnail_store_priority_local_url_and_fallback(tmp_path: Path) -> None:
    thumbs_dir = tmp_path / "assets" / "maps"
    cache_dir = tmp_path / "cache"
    thumbs_dir.mkdir(parents=True)

    # Save a local solid-red PNG for base key pl_upward
    local_img = Image.new("RGB", (64, 64), (220, 20, 20))
    local_img.save(thumbs_dir / "pl_upward.png", format="PNG")

    store = MapThumbnailStore(
        thumbnails_dir=thumbs_dir,
        cache_dir=cache_dir,
        url_map={
            "pl_upward": "https://example.com/should_be_overridden.png",
            "koth_product": "https://example.com/product.jpg",
        },
    )

    # Local file overrides configured URL
    assert store.find_local_path("pl_upward_f12") == thumbs_dir / "pl_upward.png"
    resolved_local = await store.resolve_image("pl_upward_f12")
    assert resolved_local.getpixel((10, 10)) == (220, 20, 20)

    # Configured URL is matched by canonical base key
    assert (
        store.get_configured_url("koth_product_final")
        == "https://example.com/product.jpg"
    )

    # Unknown map generates stylized fallback cleanly
    fallback = await store.resolve_image("pl_vigil_rc10")
    assert fallback.size == (320, 200)


def test_pillow_grid_strips_and_result_banner_render() -> None:
    session = PugSession(
        team_size=2,
        recent_maps=("pl_upward_f12", "koth_product_final"),
        map_vote_recency_weights=(0.5, 0.75),
    )
    for uid in range(1, 5):
        session.players[uid] = Player(uid, f"Player{uid}")
    session.phase = PugPhase.MAP_VOTE
    session.cast_map_vote(1, "pl_upward_f12")
    session.cast_map_vote(2, "koth_product_final")
    session.cast_map_vote(3, "pl_vigil_rc10")

    entries = session.map_vote_breakdown()
    png_single = render_map_vote_grid(
        entries,
        {},
        total_voters=len(session.map_votes),
        max_voters=session.max_players,
    )
    with Image.open(io.BytesIO(png_single)) as img:
        assert img.format == "PNG"
        assert img.width >= 900

    # 2x2 landscape strips keep width >> height so Discord renders at full container width
    strips = render_map_vote_grid_strips(
        entries,
        {},
        total_voters=len(session.map_votes),
        max_voters=session.max_players,
    )
    assert len(strips) == 2
    for strip_bytes in strips:
        with Image.open(io.BytesIO(strip_bytes)) as img:
            assert img.format == "PNG"
            assert img.width >= 900
            assert img.width > img.height * 2

    session.finalize_map_vote(rng=random.Random(7))
    assert session.map_vote_result is not None
    banner_bytes = render_map_vote_result_banner(session.map_vote_result)
    with Image.open(io.BytesIO(banner_bytes)) as img:
        assert img.format == "PNG"
        assert img.width >= 900
        assert img.height < 300


async def test_map_vote_grid_layout_fits_discord_limits_and_keeps_prefixes(
    tmp_path: Path,
) -> None:
    cog = PugCog(
        bot=MagicMock(),
        config=BotConfig(),
        serveme=ServemeClient(api_key=""),
        rcon=SourceRconClient(),
        history=PugHistoryStore(tmp_path / "history.json"),
    )

    session8 = PugSession(
        team_size=2,
        recent_maps=("pl_upward_f12", "koth_product_final"),
    )
    for uid in range(1, 5):
        session8.players[uid] = Player(uid, f"Player{uid}")
    session8.phase = PugPhase.MAP_VOTE
    session8.cast_map_vote(1, "pl_upward_f12")

    # Buttons keep pl_/koth_/cp_ prefixes while stripping version suffixes
    legacy_view = MapVoteView(cog, 123, session8)
    labels = [
        item.label for item in legacy_view.children if isinstance(item, discord.ui.Button)
    ]
    assert "pl_upward (1)" in labels
    assert "koth_product" in labels
    assert "cp_steel" not in labels
    assert "koth_ashville" in labels

    v2_grid = MapVoteGridLayoutView(
        cog, 123, session8, grid_attachments=("map_vote_0.png", "map_vote_1.png")
    )
    assert v2_grid._total_children <= 40
    assert v2_grid.has_components_v2() is True


async def test_pug_cog_map_vote_strips_to_live_result_banner_lifecycle(
    tmp_path: Path,
) -> None:
    cfg = BotConfig(
        map_thumbnails_dir=tmp_path / "maps",
        map_thumbnail_cache_dir=tmp_path / "cache",
    )
    cog = PugCog(
        bot=MagicMock(),
        config=cfg,
        serveme=ServemeClient(api_key=""),
        rcon=SourceRconClient(),
        history=PugHistoryStore(tmp_path / "history.json"),
    )
    cog._sync_vc_status = AsyncMock()
    cog.live_events.sync = AsyncMock()

    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 555
    channel.name = "hl-pug"
    channel.guild = MagicMock(spec=discord.Guild)
    channel.guild.id = 777
    channel.guild.emojis = []

    def _make_msg() -> MagicMock:
        msg = MagicMock(spec=discord.Message)
        msg.edit = AsyncMock()
        msg.delete = AsyncMock()
        return msg

    channel.send = AsyncMock(side_effect=lambda *a, **kw: _make_msg())

    session = PugSession(
        team_size=2,
        recent_maps=("pl_upward_f12", "koth_product_final"),
    )
    for uid in range(1, 5):
        session.players[uid] = Player(uid, f"Player{uid}")
    session.phase = PugPhase.MAP_VOTE
    state = ChannelPugState(session=session)

    # 1. MAP_VOTE sends wide Components V2 MapVoteGridLayoutView + two 2x2 strips
    await cog._refresh_message(channel, state)
    assert state.message_is_v2 is True
    assert state.message_has_attachments is True
    assert isinstance(state.current_view, MapVoteGridLayoutView)
    first_send_kwargs = channel.send.call_args.kwargs
    assert [f.filename for f in first_send_kwargs["files"]] == [
        "map_vote_0.png",
        "map_vote_1.png",
    ]

    # 2. Live vote update edits in-place with updated 2x2 strips
    session.cast_map_vote(1, "pl_vigil_rc10")
    grid_msg = state.message
    await cog._refresh_message(channel, state)
    assert grid_msg is not None
    grid_msg.edit.assert_awaited_once()
    assert isinstance(grid_msg.edit.call_args.kwargs["view"], MapVoteGridLayoutView)
    assert len(grid_msg.edit.call_args.kwargs["attachments"]) == 2

    # 3. Transition MAP_VOTE -> CAPTAIN_VOLUNTEER replaces V2 message with embed + result banner
    session.finalize_map_vote(rng=random.Random(3))
    assert session.phase == PugPhase.CAPTAIN_VOLUNTEER
    await cog._refresh_message(channel, state)
    grid_msg.delete.assert_awaited_once()
    assert state.message_is_v2 is False
    assert state.result_banner_attached is True
    cap_kwargs = channel.send.call_args.kwargs
    cap_embed = cap_kwargs["embed"]
    assert cap_embed.title.startswith("Captains (0/2)")
    assert "Weighted draw selected" in (cap_embed.description or "")
    assert cap_kwargs["file"].filename == "map_vote_result.png"
    assert cap_embed.image.url == "attachment://map_vote_result.png"

    # 4. Transition to BOOKING and LIVE keeps draw summary and result banner visible
    status_msg = state.message
    session.phase = PugPhase.BOOKING
    await cog._refresh_message(channel, state)
    assert status_msg is not None
    booking_embed = status_msg.edit.call_args.kwargs["embed"]
    assert booking_embed.title == "Starting Server..."
    assert "Weighted draw selected" in (booking_embed.description or "")
    assert booking_embed.image.url == "attachment://map_vote_result.png"

    session.mark_live(
        ServerInfo(
            reservation_id=1,
            server_name="AU Sydney #1",
            ip_and_port="127.0.0.1:27015",
            password="pw",
            rcon="rc",
        )
    )
    await cog._refresh_message(channel, state)
    live_embed = status_msg.edit.call_args.kwargs["embed"]
    assert live_embed.title.startswith("Live —")
    assert "Weighted draw selected" in (live_embed.description or "")
    assert live_embed.image.url == "attachment://map_vote_result.png"
