"""Map thumbnail resolution (local files, cached URLs, stylized fallback) and Pillow card grid."""

from __future__ import annotations

import hashlib
import io
import logging
import math
from pathlib import Path
from typing import Mapping

import aiohttp
from PIL import Image, ImageDraw, ImageEnhance, ImageFont, ImageOps

from tf2_pug_bot.pug.models import MapVoteEntry, MapVoteResult, canonical_map_key

logger = logging.getLogger(__name__)

_IMAGE_EXTENSIONS: tuple[str, ...] = (".png", ".jpg", ".jpeg", ".webp")

# Distinct, high-contrast colors for the weighted draw bar and card accents
_MAP_ACCENT_COLORS: tuple[tuple[int, int, int], ...] = (
    (230, 126, 34),   # orange
    (59, 130, 246),   # blue
    (34, 197, 94),    # green
    (239, 68, 68),    # red
    (168, 85, 247),   # purple
    (6, 182, 212),    # cyan
    (234, 179, 8),    # yellow
    (236, 72, 153),   # pink
    (20, 184, 166),   # teal
    (249, 115, 22),   # amber
)

# Stylized TF2 palette presets (sky_top, sky_bottom, silhouette_back, silhouette_front)
_MAP_PALETTES: dict[str, tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]] = {
    "pl_upward": ((196, 102, 42), (235, 168, 86), (118, 72, 42), (68, 42, 26)),
    "koth_product": ((55, 102, 155), (122, 174, 218), (74, 92, 114), (42, 54, 68)),
    "pl_vigil": ((42, 100, 74), (82, 168, 126), (56, 78, 74), (32, 46, 46)),
    "cp_steel": ((124, 46, 46), (182, 88, 52), (66, 62, 68), (40, 38, 44)),
    "koth_ashville": ((76, 56, 112), (126, 102, 168), (62, 54, 78), (36, 32, 48)),
    "pl_swiftwater": ((42, 118, 144), (96, 190, 214), (48, 92, 80), (30, 58, 50)),
    "koth_cascade": ((84, 122, 162), (152, 184, 212), (72, 92, 78), (44, 58, 48)),
    "koth_proot": ((104, 62, 154), (178, 104, 156), (72, 52, 78), (44, 30, 48)),
}

_BOLD_FONT_CANDIDATES: tuple[str, ...] = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    "C:/Windows/Fonts/segoeuib.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/Library/Fonts/Arial Bold.ttf",
)

_REGULAR_FONT_CANDIDATES: tuple[str, ...] = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/Library/Fonts/Arial.ttf",
)


def _load_font(size: int, *, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = _BOLD_FONT_CANDIDATES if bold else _REGULAR_FONT_CANDIDATES
    for path in candidates:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def map_display_name(map_name: str) -> str:
    """Return a clean short display name for compact card overlays (e.g. 'pl_upward')."""
    key = canonical_map_key(map_name)
    return key or map_name


def _map_mode_tag(map_name: str) -> str:
    lower = map_name.lower()
    if lower.startswith("pl_"):
        return "PAYLOAD"
    if lower.startswith("koth_"):
        return "KOTH"
    if lower.startswith("cp_"):
        return "CONTROL POINT"
    if lower.startswith("ctf_"):
        return "CTF"
    return "TF2 MAP"


def _palette_for_map(map_name: str) -> tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]:
    key = canonical_map_key(map_name)
    if key in _MAP_PALETTES:
        return _MAP_PALETTES[key]
    digest = hashlib.sha256(key.encode("utf-8")).digest()
    r1 = 50 + (digest[0] % 110)
    g1 = 50 + (digest[1] % 110)
    b1 = 60 + (digest[2] % 110)
    r2 = min(230, r1 + 55)
    g2 = min(230, g1 + 55)
    b2 = min(230, b1 + 55)
    return (
        (r1, g1, b1),
        (r2, g2, b2),
        (max(28, r1 // 2), max(28, g1 // 2), max(32, b1 // 2)),
        (max(18, r1 // 3), max(18, g1 // 3), max(22, b1 // 3)),
    )


def generate_fallback_thumbnail(
    map_name: str, size: tuple[int, int] = (320, 200)
) -> Image.Image:
    """Generate a stylized TF2-inspired card background when no image asset is available."""
    w, h = size
    sky_top, sky_bot, back_col, front_col = _palette_for_map(map_name)
    img = Image.new("RGB", (w, h), sky_top)
    draw = ImageDraw.Draw(img)

    # Vertical sky gradient
    for y in range(h):
        t = y / max(1, h - 1)
        col = (
            int(sky_top[0] + (sky_bot[0] - sky_top[0]) * t),
            int(sky_top[1] + (sky_bot[1] - sky_top[1]) * t),
            int(sky_top[2] + (sky_bot[2] - sky_top[2]) * t),
        )
        draw.line([(0, y), (w, y)], fill=col)

    # Subtle architectural / terrain silhouette seeded by map key
    digest = hashlib.md5(canonical_map_key(map_name).encode("utf-8")).digest()
    back_points = [
        (0, h),
        (0, int(h * (0.45 + (digest[0] % 20) / 100))),
        (int(w * 0.25), int(h * (0.34 + (digest[1] % 22) / 100))),
        (int(w * 0.52), int(h * (0.44 + (digest[2] % 18) / 100))),
        (int(w * 0.78), int(h * (0.30 + (digest[3] % 20) / 100))),
        (w, int(h * (0.42 + (digest[4] % 18) / 100))),
        (w, h),
    ]
    draw.polygon(back_points, fill=back_col)

    front_points = [
        (0, h),
        (0, int(h * 0.68)),
        (int(w * 0.30), int(h * (0.56 + (digest[5] % 12) / 100))),
        (int(w * 0.64), int(h * (0.64 + (digest[6] % 12) / 100))),
        (w, int(h * 0.54)),
        (w, h),
    ]
    draw.polygon(front_points, fill=front_col)

    # Subtle industrial structure silhouette in mid-ground
    bx = int(w * (0.35 + (digest[7] % 25) / 100))
    bw = int(w * 0.22)
    by = int(h * 0.42)
    draw.rectangle([bx, by, bx + bw, int(h * 0.76)], fill=front_col)

    # Mode watermark in top-center area (kept subtle so badges remain clear)
    mode_font = _load_font(max(11, int(h * 0.085)), bold=True)
    tag = _map_mode_tag(map_name)
    bbox = draw.textbbox((0, 0), tag, font=mode_font)
    tw = bbox[2] - bbox[0]
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)
    odraw.text(((w - tw) // 2, int(h * 0.36)), tag, font=mode_font, fill=(255, 255, 255, 58))
    return Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")


class MapThumbnailStore:
    """Resolves map thumbnails from local assets, cached URLs, or stylized fallbacks."""

    def __init__(
        self,
        *,
        thumbnails_dir: Path,
        cache_dir: Path,
        url_map: Mapping[str, str] | None = None,
    ) -> None:
        self._thumbnails_dir = thumbnails_dir
        self._cache_dir = cache_dir
        self._url_map: dict[str, str] = {
            k.strip().lower(): v.strip()
            for k, v in (url_map or {}).items()
            if k.strip() and v.strip()
        }
        self._mem_cache: dict[str, Image.Image] = {}

    def find_local_path(self, map_name: str) -> Path | None:
        """Return a matching local image file in `thumbnails_dir`, if present."""
        if not self._thumbnails_dir.exists():
            return None
        exact = map_name.strip().lower()
        base = canonical_map_key(map_name)
        keys = [exact] if exact == base else [exact, base]
        for key in keys:
            for ext in _IMAGE_EXTENSIONS:
                candidate = self._thumbnails_dir / f"{key}{ext}"
                if candidate.is_file():
                    return candidate
        return None

    def get_configured_url(self, map_name: str) -> str | None:
        """Return the configured URL for `map_name` (exact or canonical key), if any."""
        exact = map_name.strip().lower()
        if exact in self._url_map:
            return self._url_map[exact]
        base = canonical_map_key(map_name)
        return self._url_map.get(base)

    def _disk_cache_path(self, url: str) -> Path:
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
        return self._cache_dir / f"{digest}.png"

    async def _fetch_url_image(self, url: str) -> Image.Image | None:
        cache_path = self._disk_cache_path(url)
        try:
            timeout = aiohttp.ClientTimeout(total=5)
            async with aiohttp.ClientSession(timeout=timeout) as http:
                async with http.get(url) as resp:
                    if resp.status == 200:
                        raw = await resp.read()
                        with Image.open(io.BytesIO(raw)) as opened:
                            img = opened.convert("RGB")
                        try:
                            self._cache_dir.mkdir(parents=True, exist_ok=True)
                            img.save(cache_path, format="PNG")
                        except OSError:
                            pass
                        return img
        except Exception as exc:
            logger.debug("Failed to fetch map thumbnail %s: %s", url, exc)

        # Fallback to previously cached disk copy if URL is temporarily down
        if cache_path.is_file():
            try:
                with Image.open(cache_path) as opened:
                    return opened.convert("RGB")
            except OSError:
                return None
        return None

    async def resolve_image(self, map_name: str) -> Image.Image:
        """Resolve a Pillow RGB image for `map_name` (local -> cached URL -> stylized fallback)."""
        local = self.find_local_path(map_name)
        if local is not None:
            try:
                with Image.open(local) as opened:
                    return opened.convert("RGB")
            except OSError as exc:
                logger.warning("Failed to open local map thumbnail %s: %s", local, exc)

        cache_key = map_name.strip().lower()
        cached = self._mem_cache.get(cache_key)
        if cached is not None:
            return cached.copy()

        url = self.get_configured_url(map_name)
        if url:
            fetched = await self._fetch_url_image(url)
            if fetched is not None:
                self._mem_cache[cache_key] = fetched
                return fetched.copy()

        fallback = generate_fallback_thumbnail(map_name)
        self._mem_cache[cache_key] = fallback
        return fallback.copy()


def _format_multiplier_badge(multiplier: float) -> str:
    if multiplier <= 0.0:
        return "LOCKED"
    formatted = f"{multiplier:.2f}".rstrip("0").rstrip(".")
    return f"{formatted}x"


def _draw_rounded_rect(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    radius: int,
    *,
    fill: tuple[int, int, int, int] | tuple[int, int, int] | None = None,
    outline: tuple[int, int, int, int] | tuple[int, int, int] | None = None,
    width: int = 1,
) -> None:
    draw.rounded_rectangle(box, radius=radius, fill=fill, outline=outline, width=width)


def _draw_weighted_strip(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    entries: list[MapVoteEntry],
    *,
    pad: int,
    footer_y: int,
    canvas_w: int,
    total_voters: int,
    max_voters: int,
    result: MapVoteResult | None = None,
) -> None:
    font_footer = _load_font(17, bold=True)
    font_footer_sub = _load_font(15, bold=False)

    if result is not None:
        left_label = f"WEIGHTED DRAW RESULT: {map_display_name(result.winner).upper()}"
        right_label = (
            f"{round(result.winner_probability * 100)}% ODDS  •  "
            f"{result.winner_votes} VOTE{'S' if result.winner_votes != 1 else ''}"
        )
    else:
        left_label = "WEIGHTED DRAW POOL"
        right_label = f"{total_voters}/{max_voters} VOTED"

    draw.text((pad, footer_y), left_label, font=font_footer, fill=(219, 222, 225, 255))
    rb = draw.textbbox((0, 0), right_label, font=font_footer_sub)
    rw = rb[2] - rb[0]
    draw.text(
        (canvas_w - pad - rw, footer_y + 2),
        right_label,
        font=font_footer_sub,
        fill=(148, 155, 164, 255),
    )

    strip_x0 = pad
    strip_x1 = canvas_w - pad
    strip_y0 = footer_y + 28
    strip_y1 = strip_y0 + 22
    strip_w = strip_x1 - strip_x0

    strip_layer = Image.new("RGBA", (strip_w, strip_y1 - strip_y0), (17, 18, 20, 255))
    sdraw = ImageDraw.Draw(strip_layer)
    cursor = 0.0
    for idx, entry in enumerate(entries):
        if entry.probability <= 0.0:
            continue
        seg_w = entry.probability * strip_w
        accent = _MAP_ACCENT_COLORS[idx % len(_MAP_ACCENT_COLORS)]
        sx0 = int(round(cursor))
        sx1 = int(round(cursor + seg_w))
        if sx1 > sx0:
            sdraw.rectangle([sx0, 0, sx1, strip_y1 - strip_y0], fill=(*accent, 255))
            if sx0 > 0:
                sdraw.line(
                    [(sx0, 0), (sx0, strip_y1 - strip_y0)],
                    fill=(30, 31, 34, 230),
                    width=3,
                )
        cursor += seg_w

    strip_mask = Image.new("L", (strip_w, strip_y1 - strip_y0), 0)
    ImageDraw.Draw(strip_mask).rounded_rectangle(
        (0, 0, strip_w - 1, strip_y1 - strip_y0 - 1), radius=10, fill=255
    )
    canvas.paste(strip_layer, (strip_x0, strip_y0), strip_mask)
    _draw_rounded_rect(
        draw,
        (strip_x0, strip_y0, strip_x1 - 1, strip_y1 - 1),
        radius=10,
        outline=(63, 65, 71, 255),
        width=1,
    )

    if result is not None:
        needle_x = strip_x0 + int(max(0.0, min(1.0, result.roll_point)) * strip_w)
        needle_x = max(strip_x0 + 8, min(strip_x1 - 8, needle_x))
        draw.polygon(
            [
                (needle_x, strip_y0 - 1),
                (needle_x - 8, strip_y0 - 11),
                (needle_x + 8, strip_y0 - 11),
            ],
            fill=(255, 255, 255, 255),
        )
        draw.line(
            [(needle_x, strip_y0 - 1), (needle_x, strip_y1 + 3)],
            fill=(255, 255, 255, 255),
            width=3,
        )


def _render_card_chunk(
    chunk: list[tuple[int, MapVoteEntry]],
    all_entries: list[MapVoteEntry],
    images: Mapping[str, Image.Image],
    *,
    total_voters: int,
    max_voters: int,
    include_footer: bool,
    result: MapVoteResult | None = None,
) -> bytes:
    cols = 1 if len(chunk) == 1 else 2
    rows = math.ceil(len(chunk) / cols)

    card_w = 460
    card_h = 166
    gap = 12
    pad = 14
    footer_h = 74 if include_footer else 0

    canvas_w = pad * 2 + cols * card_w + (cols - 1) * gap
    canvas_h = pad * 2 + rows * card_h + (rows - 1) * gap + footer_h

    canvas = Image.new("RGBA", (canvas_w, canvas_h), (30, 31, 34, 255))
    draw = ImageDraw.Draw(canvas)

    font_name = _load_font(25, bold=True)
    font_pct = _load_font(23, bold=True)
    font_badge = _load_font(16, bold=True)
    font_votes = _load_font(18, bold=True)

    scrim = Image.new("RGBA", (card_w, card_h), (0, 0, 0, 0))
    scrim_draw = ImageDraw.Draw(scrim)
    for y in range(card_h):
        frac = y / max(1, card_h - 1)
        if frac < 0.30:
            alpha = int(65 * (1.0 - frac / 0.30))
        else:
            t = (frac - 0.30) / 0.70
            alpha = int(232 * (t ** 1.35))
        scrim_draw.line([(0, y), (card_w, y)], fill=(12, 13, 16, alpha))

    card_mask = Image.new("L", (card_w, card_h), 0)
    ImageDraw.Draw(card_mask).rounded_rectangle(
        (0, 0, card_w - 1, card_h - 1), radius=14, fill=255
    )

    for local_idx, (global_idx, entry) in enumerate(chunk):
        col = local_idx % cols
        row = local_idx // cols
        x0 = pad + col * (card_w + gap)
        y0 = pad + row * (card_h + gap)
        accent = _MAP_ACCENT_COLORS[global_idx % len(_MAP_ACCENT_COLORS)]
        is_winner = result is not None and result.winner == entry.map_name
        is_penalized = entry.multiplier < 1.0

        base_img = images.get(entry.map_name) or generate_fallback_thumbnail(
            entry.map_name, size=(card_w, card_h)
        )
        card = ImageOps.fit(base_img, (card_w, card_h), method=Image.Resampling.LANCZOS)

        if is_penalized and not is_winner:
            card = ImageEnhance.Color(card).enhance(0.35)
            card = ImageEnhance.Brightness(card).enhance(0.75)
        elif result is not None and not is_winner:
            card = ImageEnhance.Brightness(card).enhance(0.55)

        card_rgb = Image.alpha_composite(card.convert("RGBA"), scrim).convert("RGB")
        cdraw = ImageDraw.Draw(card_rgb, "RGBA")

        if is_winner:
            badge_text = "SELECTED"
            tb = cdraw.textbbox((0, 0), badge_text, font=font_badge)
            bw = (tb[2] - tb[0]) + 20
            _draw_rounded_rect(
                cdraw, (14, 14, 14 + bw, 44), radius=8, fill=(35, 165, 90, 240)
            )
            cdraw.text((24, 19), badge_text, font=font_badge, fill=(255, 255, 255, 255))
        elif is_penalized:
            badge_text = (
                "LOCKED"
                if entry.multiplier <= 0.0
                else f"RECENT {_format_multiplier_badge(entry.multiplier)}"
            )
            tb = cdraw.textbbox((0, 0), badge_text, font=font_badge)
            bw = (tb[2] - tb[0]) + 20
            badge_bg = (
                (218, 55, 60, 238)
                if entry.multiplier <= 0.0
                else (245, 158, 11, 238)
            )
            badge_fg = (
                (255, 255, 255, 255)
                if entry.multiplier <= 0.0
                else (20, 20, 22, 255)
            )
            _draw_rounded_rect(cdraw, (14, 14, 14 + bw, 44), radius=8, fill=badge_bg)
            cdraw.text((24, 19), badge_text, font=font_badge, fill=badge_fg)

        pct_text = f"{round(entry.probability * 100)}%"
        pb = cdraw.textbbox((0, 0), pct_text, font=font_pct)
        pw = (pb[2] - pb[0]) + 22
        px0 = card_w - 14 - pw
        _draw_rounded_rect(
            cdraw,
            (px0, 12, card_w - 14, 48),
            radius=8,
            fill=(17, 18, 20, 210),
            outline=(255, 255, 255, 75),
            width=1,
        )
        cdraw.text((px0 + 11, 16), pct_text, font=font_pct, fill=(255, 255, 255, 255))

        short = map_display_name(entry.map_name)
        if len(short) > 20:
            short = short[:19] + "…"
        vote_label = f"{entry.votes} vote" if entry.votes == 1 else f"{entry.votes} votes"
        vb = cdraw.textbbox((0, 0), vote_label, font=font_votes)
        vw = vb[2] - vb[0]

        cdraw.text((16, card_h - 56), short, font=font_name, fill=(255, 255, 255, 255))
        cdraw.text(
            (card_w - 16 - vw, card_h - 50),
            vote_label,
            font=font_votes,
            fill=(219, 222, 225, 245),
        )

        bar_x0, bar_y0 = 16, card_h - 22
        bar_x1, bar_y1 = card_w - 16, card_h - 12
        _draw_rounded_rect(
            cdraw, (bar_x0, bar_y0, bar_x1, bar_y1), radius=5, fill=(255, 255, 255, 55)
        )
        fill_w = int((bar_x1 - bar_x0) * max(0.0, min(1.0, entry.probability)))
        if fill_w > 0:
            _draw_rounded_rect(
                cdraw,
                (bar_x0, bar_y0, max(bar_x0 + 8, bar_x0 + fill_w), bar_y1),
                radius=5,
                fill=(*accent, 255),
            )

        canvas.paste(card_rgb, (x0, y0), card_mask)

        if is_winner:
            border_col = (87, 242, 135, 255)
            border_w = 4
        elif entry.votes > 0:
            border_col = (*accent, 235)
            border_w = 3
        else:
            border_col = (63, 65, 71, 255)
            border_w = 2
        _draw_rounded_rect(
            draw,
            (x0, y0, x0 + card_w - 1, y0 + card_h - 1),
            radius=14,
            outline=border_col,
            width=border_w,
        )

    if include_footer:
        footer_y = pad + rows * card_h + (rows - 1) * gap + 14
        _draw_weighted_strip(
            canvas,
            draw,
            all_entries,
            pad=pad,
            footer_y=footer_y,
            canvas_w=canvas_w,
            total_voters=total_voters,
            max_voters=max_voters,
            result=result,
        )

    out = io.BytesIO()
    canvas.convert("RGB").save(out, format="PNG", optimize=True)
    return out.getvalue()


def render_map_vote_grid_strips(
    entries: list[MapVoteEntry],
    images: Mapping[str, Image.Image],
    *,
    total_voters: int,
    max_voters: int,
    result: MapVoteResult | None = None,
    cards_per_strip: int = 4,
) -> list[bytes]:
    """Render Option A as wide 2x2 landscape PNG strips so Discord renders at full container width."""
    if not entries:
        empty = Image.new("RGB", (600, 140), (30, 31, 34))
        buf = io.BytesIO()
        empty.save(buf, format="PNG")
        return [buf.getvalue()]

    indexed = list(enumerate(entries))
    step = max(2, cards_per_strip)
    chunks = [indexed[i : i + step] for i in range(0, len(indexed), step)]
    strips: list[bytes] = []
    for chunk_idx, chunk in enumerate(chunks):
        strips.append(
            _render_card_chunk(
                chunk,
                entries,
                images,
                total_voters=total_voters,
                max_voters=max_voters,
                include_footer=(chunk_idx == len(chunks) - 1),
                result=result,
            )
        )
    return strips


def render_map_vote_grid(
    entries: list[MapVoteEntry],
    images: Mapping[str, Image.Image],
    *,
    total_voters: int,
    max_voters: int,
    result: MapVoteResult | None = None,
) -> bytes:
    """Render all map cards into a single PNG image (2 columns)."""
    if not entries:
        empty = Image.new("RGB", (600, 140), (30, 31, 34))
        buf = io.BytesIO()
        empty.save(buf, format="PNG")
        return buf.getvalue()
    return _render_card_chunk(
        list(enumerate(entries)),
        entries,
        images,
        total_voters=total_voters,
        max_voters=max_voters,
        include_footer=True,
        result=result,
    )


def render_map_vote_result_banner(
    result: MapVoteResult,
    winner_image: Image.Image | None = None,
) -> bytes:
    """Render a compact widescreen draw-result banner (winning map + weighted roll marker) for LIVE."""
    canvas_w = 960
    pad = 14
    card_w = canvas_w - pad * 2
    card_h = 128
    footer_h = 76
    canvas_h = pad * 2 + card_h + footer_h

    canvas = Image.new("RGBA", (canvas_w, canvas_h), (30, 31, 34, 255))
    draw = ImageDraw.Draw(canvas)

    base_img = winner_image or generate_fallback_thumbnail(
        result.winner, size=(card_w, card_h)
    )
    banner = ImageOps.fit(base_img, (card_w, card_h), method=Image.Resampling.LANCZOS)

    scrim = Image.new("RGBA", (card_w, card_h), (0, 0, 0, 0))
    scrim_draw = ImageDraw.Draw(scrim)
    for x in range(card_w):
        frac = x / max(1, card_w - 1)
        # Darker on left/right edges where text lives, clearer in middle to showcase map art
        edge = max(1.0 - frac * 2.1, (frac - 0.52) * 2.1, 0.0)
        alpha = int(115 + 115 * min(1.0, edge))
        scrim_draw.line([(x, 0), (x, card_h)], fill=(12, 13, 16, alpha))

    banner_rgb = Image.alpha_composite(banner.convert("RGBA"), scrim).convert("RGB")
    bdraw = ImageDraw.Draw(banner_rgb, "RGBA")

    font_badge = _load_font(15, bold=True)
    font_title = _load_font(30, bold=True)
    font_pct = _load_font(28, bold=True)
    font_sub = _load_font(17, bold=True)

    # Top-left SELECTED badge (+ recent multiplier badge if a penalized map won)
    x_badge = 18
    sel_text = "SELECTED MAP"
    sb = bdraw.textbbox((0, 0), sel_text, font=font_badge)
    sw = (sb[2] - sb[0]) + 20
    _draw_rounded_rect(
        bdraw, (x_badge, 16, x_badge + sw, 44), radius=7, fill=(35, 165, 90, 240)
    )
    bdraw.text((x_badge + 10, 21), sel_text, font=font_badge, fill=(255, 255, 255, 255))
    x_badge += sw + 10

    if result.winner_multiplier < 1.0:
        rec_text = f"RECENT {_format_multiplier_badge(result.winner_multiplier)}"
        rb = bdraw.textbbox((0, 0), rec_text, font=font_badge)
        rw = (rb[2] - rb[0]) + 20
        _draw_rounded_rect(
            bdraw, (x_badge, 16, x_badge + rw, 44), radius=7, fill=(245, 158, 11, 240)
        )
        bdraw.text((x_badge + 10, 21), rec_text, font=font_badge, fill=(20, 20, 22, 255))

    # Bottom-left winning map name
    bdraw.text((18, 60), result.winner, font=font_title, fill=(255, 255, 255, 255))

    # Right-side odds & vote count
    pct_str = f"{round(result.winner_probability * 100)}% ODDS"
    pb = bdraw.textbbox((0, 0), pct_str, font=font_pct)
    pw = pb[2] - pb[0]
    bdraw.text((card_w - 20 - pw, 30), pct_str, font=font_pct, fill=(87, 242, 135, 255))

    votes_str = (
        f"{result.winner_votes} vote"
        if result.winner_votes == 1
        else f"{result.winner_votes} votes"
    )
    vb = bdraw.textbbox((0, 0), votes_str, font=font_sub)
    vw = vb[2] - vb[0]
    bdraw.text((card_w - 20 - vw, 70), votes_str, font=font_sub, fill=(219, 222, 225, 245))

    mask = Image.new("L", (card_w, card_h), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (0, 0, card_w - 1, card_h - 1), radius=14, fill=255
    )
    canvas.paste(banner_rgb, (pad, pad), mask)
    _draw_rounded_rect(
        draw,
        (pad, pad, pad + card_w - 1, pad + card_h - 1),
        radius=14,
        outline=(87, 242, 135, 255),
        width=3,
    )

    total_votes = sum(e.votes for e in result.entries)
    _draw_weighted_strip(
        canvas,
        draw,
        list(result.entries),
        pad=pad,
        footer_y=pad + card_h + 14,
        canvas_w=canvas_w,
        total_voters=total_votes,
        max_voters=total_votes,
        result=result,
    )

    out = io.BytesIO()
    canvas.convert("RGB").save(out, format="PNG", optimize=True)
    return out.getvalue()
