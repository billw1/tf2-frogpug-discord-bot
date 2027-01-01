"""Strict in-memory Discord API contract validators and latency-aware test fakes.

Unlike permissive `AsyncMock`s, these fakes enforce Discord's real HTTP/gateway
constraints on every call:
- Embed field (<=1024), name/title (<=256), description (<=4096), footer (<=2048),
  field count (<=25), and total embed length (<=6000)
- Message content (<=2000) and attachment references (`attachment://...`)
- Standard View limits (<=5 rows, <=5 buttons/row, <=25 select options,
  label/value/description <=100, placeholder <=150, unique custom_ids & values)
- Components V2 `LayoutView` limits (no content/embed mixing, total TextDisplay <=4000,
  <=40 items, V2-flag immutability on message edits)
- Interaction lifecycle (no double-ack, followup requires prior ack, ack-latency tracking)
- Scheduled Event limits (name <=100, description <=1000, location <=100, valid status transitions)
- Optional simulated HTTP latency (`http_latency`) to expose concurrency/lock bugs
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from unittest.mock import MagicMock

import discord

from tf2_pug_bot.pug.models import TF2Class


class DiscordContractError(AssertionError):
    """Raised when bot code emits a payload or API call Discord would reject."""


def _make_http_response(status: int = 404, reason: str = "Not Found") -> MagicMock:
    resp = MagicMock()
    resp.status = status
    resp.reason = reason
    return resp


def validate_discord_embed(embed: discord.Embed) -> None:
    """Validate a `discord.Embed` against Discord's documented API limits."""
    if not isinstance(embed, discord.Embed):
        raise DiscordContractError(f"Expected discord.Embed, got {type(embed)!r}")

    if embed.title is not None and len(embed.title) > 256:
        raise DiscordContractError(
            f"Embed title exceeds 256 chars ({len(embed.title)}): {embed.title[:80]!r}"
        )
    if embed.description is not None and len(embed.description) > 4096:
        raise DiscordContractError(
            f"Embed description exceeds 4096 chars ({len(embed.description)})"
        )
    if embed.author and embed.author.name is not None and len(embed.author.name) > 256:
        raise DiscordContractError(
            f"Embed author.name exceeds 256 chars ({len(embed.author.name)})"
        )
    if embed.footer and embed.footer.text is not None and len(embed.footer.text) > 2048:
        raise DiscordContractError(
            f"Embed footer.text exceeds 2048 chars ({len(embed.footer.text)})"
        )

    if len(embed.fields) > 25:
        raise DiscordContractError(
            f"Embed has {len(embed.fields)} fields (max 25)"
        )

    for idx, fld in enumerate(embed.fields):
        name = fld.name or ""
        value = fld.value or ""
        if not 1 <= len(name) <= 256:
            raise DiscordContractError(
                f"embeds.0.fields.{idx}.name must be 1..256 chars (got {len(name)}: {name!r})"
            )
        if not 1 <= len(value) <= 1024:
            raise DiscordContractError(
                f"embeds.0.fields.{idx}.value ({name!r}) must be 1..1024 chars (got {len(value)})"
            )

    total = len(embed)
    if total > 6000:
        raise DiscordContractError(
            f"Total embed length exceeds 6000 chars (got {total})"
        )

    # Ensure discord.py itself serializes cleanly
    embed.to_dict()


def _validate_select(item: discord.ui.Select, path: str) -> None:
    if item.placeholder is not None and len(item.placeholder) > 150:
        raise DiscordContractError(
            f"{path}.placeholder exceeds 150 chars ({len(item.placeholder)})"
        )
    options = list(item.options)
    if not 1 <= len(options) <= 25:
        raise DiscordContractError(
            f"{path}.options must have 1..25 items (got {len(options)})"
        )
    if item.min_values < 0 or item.min_values > len(options):
        raise DiscordContractError(
            f"{path}.min_values ({item.min_values}) out of range for {len(options)} options"
        )
    if item.max_values < max(1, item.min_values) or item.max_values > len(options):
        raise DiscordContractError(
            f"{path}.max_values ({item.max_values}) out of range for {len(options)} options"
        )
    seen_values: set[str] = set()
    for oidx, opt in enumerate(options):
        if not 1 <= len(opt.label) <= 100:
            raise DiscordContractError(
                f"{path}.options[{oidx}].label must be 1..100 chars (got {len(opt.label)})"
            )
        if not 1 <= len(opt.value) <= 100:
            raise DiscordContractError(
                f"{path}.options[{oidx}].value must be 1..100 chars (got {len(opt.value)})"
            )
        if opt.value in seen_values:
            raise DiscordContractError(
                f"{path}.options[{oidx}] has duplicate value {opt.value!r}"
            )
        seen_values.add(opt.value)
        if opt.description is not None and not 1 <= len(opt.description) <= 100:
            raise DiscordContractError(
                f"{path}.options[{oidx}].description must be 1..100 chars (got {len(opt.description)})"
            )


def _validate_button(item: discord.ui.Button, path: str) -> None:
    if item.label is not None and len(item.label) > 80:
        raise DiscordContractError(
            f"{path}.label exceeds 80 chars ({len(item.label)}: {item.label!r})"
        )
    if not item.label and item.emoji is None:
        raise DiscordContractError(f"{path} must have a label or emoji")


def _validate_action_row_dict(row: dict[str, Any], path: str) -> None:
    comps = row.get("components", [])
    if not comps:
        raise DiscordContractError(f"{path} has empty components list")
    types = [c.get("type") for c in comps]
    if 2 in types:
        if any(t != 2 for t in types):
            raise DiscordContractError(f"{path} mixes buttons with other component types")
        if len(comps) > 5:
            raise DiscordContractError(f"{path} has {len(comps)} buttons (max 5)")
    else:
        if len(comps) > 1:
            raise DiscordContractError(
                f"{path} has {len(comps)} non-button components (max 1)"
            )


def validate_discord_view(
    view: discord.ui.BaseView,
    *,
    has_content: bool = False,
    has_embed: bool = False,
    attachment_names: set[str] | None = None,
) -> None:
    """Validate a `discord.ui.View` or `discord.ui.LayoutView` against Discord's limits."""
    is_v2 = isinstance(view, discord.ui.LayoutView)
    if is_v2:
        if has_content or has_embed:
            raise DiscordContractError(
                "Components V2 LayoutView cannot be sent with content or embeds"
            )
        text_len = view.content_length()
        if text_len > 4000:
            raise DiscordContractError(
                f"LayoutView total TextDisplay length exceeds 4000 chars (got {text_len})"
            )

    seen_custom_ids: set[str] = set()
    item_count = 0
    for idx, child in enumerate(view.walk_children()):
        item_count += 1
        path = f"view.{type(child).__name__}[{idx}]"
        cid = getattr(child, "custom_id", None)
        if cid is not None:
            if not 1 <= len(cid) <= 100:
                raise DiscordContractError(
                    f"{path}.custom_id must be 1..100 chars (got {len(cid)})"
                )
            if cid in seen_custom_ids:
                raise DiscordContractError(
                    f"{path} duplicates custom_id {cid!r} in the same view"
                )
            seen_custom_ids.add(cid)

        if isinstance(child, discord.ui.Select):
            _validate_select(child, path)
        elif isinstance(child, discord.ui.Button):
            _validate_button(child, path)
        elif isinstance(child, discord.ui.MediaGallery) and attachment_names is not None:
            for midx, media_item in enumerate(child.items):
                url = getattr(media_item.media, "url", "")
                if url.startswith("attachment://"):
                    fname = url.removeprefix("attachment://")
                    if fname not in attachment_names:
                        raise DiscordContractError(
                            f"{path}.items[{midx}] references missing attachment {fname!r} "
                            f"(available: {sorted(attachment_names)})"
                        )

    if is_v2 and item_count > 40:
        raise DiscordContractError(
            f"LayoutView exceeds 40 total components (got {item_count})"
        )

    payload = view.to_components()
    if not is_v2:
        if len(payload) > 5:
            raise DiscordContractError(
                f"View exceeds 5 action rows (got {len(payload)})"
            )
        for ridx, row in enumerate(payload):
            _validate_action_row_dict(row, f"view.row[{ridx}]")
    else:
        for cidx, comp in enumerate(payload):
            if comp.get("type") == 1:
                _validate_action_row_dict(comp, f"layout.row[{cidx}]")
            elif comp.get("type") == 17:  # Container
                for sub_idx, sub in enumerate(comp.get("components", [])):
                    if sub.get("type") == 1:
                        _validate_action_row_dict(
                            sub, f"layout.container[{cidx}].row[{sub_idx}]"
                        )


def validate_discord_message_payload(
    *,
    content: str | None = None,
    embed: discord.Embed | None = None,
    embeds: list[discord.Embed] | None = None,
    view: discord.ui.BaseView | None = None,
    files: list[discord.File] | None = None,
    attachment_names: set[str] | None = None,
) -> None:
    """Validate a Discord send/edit message payload."""
    if content is not None and len(content) > 2000:
        raise DiscordContractError(
            f"Message content exceeds 2000 chars (got {len(content)})"
        )

    all_embeds: list[discord.Embed] = []
    if embed is not None:
        all_embeds.append(embed)
    if embeds:
        all_embeds.extend(embeds)

    if len(all_embeds) > 10:
        raise DiscordContractError(f"Message has {len(all_embeds)} embeds (max 10)")

    total_embed_chars = 0
    for em in all_embeds:
        validate_discord_embed(em)
        total_embed_chars += len(em)
        if attachment_names is not None and em.image and em.image.url:
            if em.image.url.startswith("attachment://"):
                fname = em.image.url.removeprefix("attachment://")
                if fname not in attachment_names:
                    raise DiscordContractError(
                        f"Embed image references missing attachment {fname!r} "
                        f"(available: {sorted(attachment_names)})"
                    )
    if total_embed_chars > 6000:
        raise DiscordContractError(
            f"Combined embeds exceed 6000 chars (got {total_embed_chars})"
        )

    if files is not None and len(files) > 10:
        raise DiscordContractError(f"Message has {len(files)} files (max 10)")

    if view is not None:
        validate_discord_view(
            view,
            has_content=bool(content),
            has_embed=bool(all_embeds),
            attachment_names=attachment_names,
        )


def make_class_emoji_mocks(prefix: str = "") -> list[MagicMock]:
    """Build realistic 19-digit custom Discord guild emojis for all 9 TF2 classes."""
    names = [
        f"{prefix}scout",
        f"{prefix}soldier",
        f"{prefix}pyro",
        f"{prefix}demo",
        f"{prefix}heavy",
        f"{prefix}engi",
        f"{prefix}medic",
        f"{prefix}sniper",
        f"{prefix}spy",
    ]
    emojis: list[MagicMock] = []
    for idx, ename in enumerate(names):
        eid = 1234567890123456780 + idx
        em = MagicMock()
        em.id = eid
        em.name = ename
        em.__str__.return_value = f"<:{ename}:{eid}>"
        emojis.append(em)
    return emojis


def make_realistic_member(
    user_id: int,
    display_name: str,
    *,
    role_names: list[str] | tuple[str, ...] = (),
    guild: Any = None,
    is_admin: bool = False,
    status: discord.Status = discord.Status.online,
    voice_channel: Any = None,
) -> MagicMock:
    """Create a realistic `discord.Member` mock with roles, permissions, and voice state."""
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.bot = False
    member.display_name = display_name
    member.name = display_name
    member.mention = f"<@{user_id}>"
    member.guild = guild
    member.status = status
    member.activities = []
    member.guild_permissions = MagicMock(administrator=is_admin)
    roles = []
    for idx, rname in enumerate(role_names, start=1):
        role = MagicMock(spec=discord.Role)
        role.id = 900000000000000000 + idx
        role.name = rname
        role.mention = f"<@&{role.id}>"
        roles.append(role)
    member.roles = roles
    if voice_channel is not None:
        member.voice = MagicMock(channel=voice_channel)
        if hasattr(voice_channel, "_fake_members") and member not in voice_channel._fake_members:
            voice_channel._fake_members.append(member)
    else:
        member.voice = None

    async def _move_to(target_vc: Any, *, reason: str | None = None) -> None:
        prev_vc = member.voice.channel if member.voice is not None else None
        if prev_vc is not None and hasattr(prev_vc, "_fake_members"):
            if member in prev_vc._fake_members:
                prev_vc._fake_members.remove(member)
        member.voice = MagicMock(channel=target_vc) if target_vc is not None else None
        if target_vc is not None and hasattr(target_vc, "_fake_members"):
            if member not in target_vc._fake_members:
                target_vc._fake_members.append(member)

    member.move_to = _move_to
    return member


@dataclass
class StrictFakeMessage:
    """Strict Discord Message fake enforcing limits, V2 immutability, and latency."""

    id: int
    channel: StrictFakeTextChannel
    author: Any
    content: str = ""
    embeds: list[discord.Embed] = field(default_factory=list)
    view: discord.ui.BaseView | None = None
    attachment_names: set[str] = field(default_factory=set)
    allowed_mentions: discord.AllowedMentions | None = None
    is_v2: bool = False
    deleted: bool = False
    edit_count: int = 0
    edit_timestamps: list[float] = field(default_factory=list)
    history: list[dict[str, Any]] = field(default_factory=list)

    @property
    def components(self) -> list[Any]:
        if self.view is None:
            return []
        return self.view.to_components()

    @property
    def jump_url(self) -> str:
        return f"https://discord.com/channels/{self.channel.guild.id}/{self.channel.id}/{self.id}"

    async def reply(self, content: str | None = None, **kwargs: Any) -> StrictFakeMessage:
        return await self.channel.send(content=content, **kwargs)

    async def edit(self, **kwargs: Any) -> StrictFakeMessage:
        if self.channel.http_latency > 0:
            await asyncio.sleep(self.channel.http_latency)
        if self.deleted:
            raise discord.NotFound(
                _make_http_response(404, "Not Found"),
                {"code": 10008, "message": "Unknown Message"},
            )

        new_content = (
            kwargs["content"] if "content" in kwargs else self.content
        )
        new_embeds = list(self.embeds)
        if "embed" in kwargs:
            new_embeds = [kwargs["embed"]] if kwargs["embed"] is not None else []
        if "embeds" in kwargs:
            new_embeds = list(kwargs["embeds"] or [])

        new_view = kwargs["view"] if "view" in kwargs else self.view
        new_is_v2 = isinstance(new_view, discord.ui.LayoutView)

        # Discord forbids mutating the IS_COMPONENTS_V2 flag after message creation
        if self.is_v2 and ("embed" in kwargs or "content" in kwargs):
            if new_embeds or new_content:
                raise DiscordContractError(
                    "Cannot edit a Components V2 message to add content or embeds"
                )
        if not self.is_v2 and new_is_v2:
            raise DiscordContractError(
                "Cannot edit a non-V2 message into a Components V2 LayoutView"
            )

        new_attachments = set(self.attachment_names)
        raw_files: list[discord.File] | None = None
        if "attachments" in kwargs:
            raw_files = list(kwargs["attachments"] or [])
            new_attachments = {f.filename for f in raw_files}

        validate_discord_message_payload(
            content=new_content or None,
            embeds=new_embeds,
            view=new_view,
            files=raw_files,
            attachment_names=new_attachments,
        )

        self.content = new_content or ""
        self.embeds = new_embeds
        self.view = new_view
        self.attachment_names = new_attachments
        if "allowed_mentions" in kwargs:
            self.allowed_mentions = kwargs["allowed_mentions"]
        self.edit_count += 1
        now = time.monotonic()
        self.edit_timestamps.append(now)
        self.history.append(
            {
                "op": "edit",
                "ts": now,
                "content": self.content,
                "embed_title": self.embeds[0].title if self.embeds else None,
                "view_type": type(self.view).__name__ if self.view else None,
            }
        )
        return self

    async def delete(self) -> None:
        if self.channel.http_latency > 0:
            await asyncio.sleep(self.channel.http_latency)
        if self.deleted:
            raise discord.NotFound(
                _make_http_response(404, "Not Found"),
                {"code": 10008, "message": "Unknown Message"},
            )
        self.deleted = True


class StrictFakeTextChannel(discord.TextChannel):
    """Strict TextChannel fake validating every `send`/`edit` and tracking metrics."""

    def __init__(
        self,
        channel_id: int,
        name: str,
        guild: StrictFakeGuild,
        *,
        http_latency: float = 0.0,
        bot_user_id: int = 999000000000000001,
    ) -> None:
        self.id = channel_id
        self.name = name
        self.guild = guild  # type: ignore[assignment]
        self.http_latency = http_latency
        self.bot_user = MagicMock(id=bot_user_id)
        self._next_msg_id = 500000000000000000
        self.messages: dict[int, StrictFakeMessage] = {}
        self.sent_messages: list[StrictFakeMessage] = []
        self.send_count: int = 0

    async def send(self, content: str | None = None, **kwargs: Any) -> StrictFakeMessage:
        if self.http_latency > 0:
            await asyncio.sleep(self.http_latency)

        embed = kwargs.get("embed")
        embeds = list(kwargs.get("embeds") or [])
        if embed is not None:
            embeds = [embed]
        view = kwargs.get("view")

        raw_files: list[discord.File] = []
        if kwargs.get("file") is not None:
            raw_files.append(kwargs["file"])
        if kwargs.get("files"):
            raw_files.extend(kwargs["files"])
        att_names = {f.filename for f in raw_files}

        validate_discord_message_payload(
            content=content,
            embeds=embeds,
            view=view,
            files=raw_files or None,
            attachment_names=att_names,
        )

        self._next_msg_id += 1
        msg = StrictFakeMessage(
            id=self._next_msg_id,
            channel=self,
            author=self.bot_user,
            content=content or "",
            embeds=embeds,
            view=view,
            attachment_names=att_names,
            allowed_mentions=kwargs.get("allowed_mentions"),
            is_v2=isinstance(view, discord.ui.LayoutView),
        )
        msg.history.append(
            {
                "op": "send",
                "ts": time.monotonic(),
                "content": msg.content,
                "embed_title": embeds[0].title if embeds else None,
                "view_type": type(view).__name__ if view else None,
            }
        )
        self.messages[msg.id] = msg
        self.sent_messages.append(msg)
        self.send_count += 1
        return msg

    async def fetch_message(self, message_id: int) -> StrictFakeMessage:
        if self.http_latency > 0:
            await asyncio.sleep(self.http_latency)
        msg = self.messages.get(message_id)
        if msg is None or msg.deleted:
            raise discord.NotFound(
                _make_http_response(404, "Not Found"),
                {"code": 10008, "message": "Unknown Message"},
            )
        return msg

    def get_partial_message(self, message_id: int) -> Any:
        channel = self

        class _PartialProxy:
            id = message_id

            async def delete(self) -> None:
                msg = channel.messages.get(message_id)
                if msg is None or msg.deleted:
                    raise discord.NotFound(
                        _make_http_response(404, "Not Found"),
                        {"code": 10008, "message": "Unknown Message"},
                    )
                await msg.delete()

        return _PartialProxy()

    async def history(self, *, limit: int = 50):
        live = [m for m in reversed(self.sent_messages) if not m.deleted][:limit]
        for msg in live:
            yield msg

    @property
    def total_edits(self) -> int:
        return sum(m.edit_count for m in self.sent_messages)

    def __repr__(self) -> str:
        return f"<StrictFakeTextChannel id={self.id} name={self.name!r}>"


class StrictFakeVoiceChannel(discord.VoiceChannel):
    """Strict VoiceChannel fake validating status edits (<=500 chars)."""

    def __init__(self, channel_id: int, name: str, guild: StrictFakeGuild) -> None:
        self.id = channel_id
        self.name = name
        self.guild = guild  # type: ignore[assignment]
        self._fake_members: list[Any] = []
        self.status: str | None = None
        self.edit_count: int = 0

    @property
    def members(self) -> list[Any]:  # type: ignore[override]
        return self._fake_members

    @members.setter
    def members(self, value: list[Any]) -> None:
        self._fake_members = list(value)

    async def edit(self, **kwargs: Any) -> None:
        if "status" in kwargs:
            status = kwargs["status"]
            if status is not None and len(status) > 500:
                raise DiscordContractError(
                    f"Voice channel status exceeds 500 chars ({len(status)})"
                )
            self.status = status
        self.edit_count += 1

    def __repr__(self) -> str:
        return f"<StrictFakeVoiceChannel id={self.id} name={self.name!r}>"


class StrictFakeScheduledEvent:
    """Strict Discord ScheduledEvent fake validating length & status rules."""

    def __init__(
        self,
        event_id: int,
        guild: StrictFakeGuild,
        *,
        name: str,
        description: str = "",
        start_time: datetime,
        end_time: datetime,
        location: str = "",
        creator_id: int = 999000000000000001,
    ) -> None:
        self._validate(name=name, description=description, location=location, start_time=start_time, end_time=end_time)
        self.id = event_id
        self.guild = guild
        self.name = name
        self.description = description
        self.start_time = start_time
        self.end_time = end_time
        self.location = location
        self.creator_id = creator_id
        self.status = discord.EventStatus.scheduled
        self.edit_count = 0

    @staticmethod
    def _validate(
        *,
        name: str | None = None,
        description: str | None = None,
        location: str | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
    ) -> None:
        if name is not None and not 1 <= len(name) <= 100:
            raise DiscordContractError(
                f"ScheduledEvent.name must be 1..100 chars (got {len(name)}: {name!r})"
            )
        if description is not None and len(description) > 1000:
            raise DiscordContractError(
                f"ScheduledEvent.description exceeds 1000 chars ({len(description)})"
            )
        if location is not None and len(location) > 100:
            raise DiscordContractError(
                f"ScheduledEvent.location exceeds 100 chars ({len(location)})"
            )
        if start_time is not None and end_time is not None and end_time <= start_time:
            raise DiscordContractError("ScheduledEvent.end_time must be after start_time")

    async def edit(self, **kwargs: Any) -> StrictFakeScheduledEvent:
        if self.guild.http_latency > 0:
            await asyncio.sleep(self.guild.http_latency)
        if self.status in (discord.EventStatus.completed, discord.EventStatus.cancelled):
            raise discord.Forbidden(
                _make_http_response(403, "Forbidden"),
                {"code": 180000, "message": "Cannot update finished event"},
            )
        new_name = kwargs.get("name", self.name)
        new_desc = kwargs.get("description", self.description)
        new_start = kwargs.get("start_time", self.start_time)
        new_end = kwargs.get("end_time", self.end_time)
        new_loc = kwargs.get("location", self.location)
        self._validate(
            name=new_name,
            description=new_desc,
            location=new_loc,
            start_time=new_start,
            end_time=new_end,
        )
        self.name = new_name
        self.description = new_desc
        self.start_time = new_start
        self.end_time = new_end
        self.location = new_loc
        self.edit_count += 1
        return self

    async def start(self) -> StrictFakeScheduledEvent:
        if self.guild.http_latency > 0:
            await asyncio.sleep(self.guild.http_latency)
        if self.status != discord.EventStatus.scheduled:
            raise DiscordContractError(
                f"Cannot start ScheduledEvent in status {self.status!r}"
            )
        self.status = discord.EventStatus.active
        return self

    async def end(self) -> None:
        if self.guild.http_latency > 0:
            await asyncio.sleep(self.guild.http_latency)
        if self.status != discord.EventStatus.active:
            raise DiscordContractError(
                f"Cannot end ScheduledEvent in status {self.status!r}"
            )
        self.status = discord.EventStatus.completed

    async def delete(self) -> None:
        if self.guild.http_latency > 0:
            await asyncio.sleep(self.guild.http_latency)
        self.status = discord.EventStatus.cancelled


class StrictFakeGuild:
    """Strict Guild fake storing channels, members, roles, emojis, and scheduled events."""

    def __init__(
        self,
        guild_id: int = 800000000000000001,
        name: str = "FrogPUGs",
        *,
        with_class_emojis: bool = True,
        http_latency: float = 0.0,
    ) -> None:
        self.id = guild_id
        self.name = name
        self.http_latency = http_latency
        self.emojis: list[MagicMock] = (
            make_class_emoji_mocks() if with_class_emojis else []
        )
        self.roles: list[MagicMock] = []
        self._channels: dict[int, Any] = {}
        self._members: dict[int, Any] = {}
        self._events: dict[int, StrictFakeScheduledEvent] = {}
        self._next_event_id = 700000000000000000

    def add_channel(self, channel: Any) -> Any:
        self._channels[channel.id] = channel
        return channel

    def get_channel(self, channel_id: int) -> Any:
        return self._channels.get(channel_id)

    def add_member(self, member: Any) -> Any:
        self._members[member.id] = member
        return member

    def get_member(self, user_id: int) -> Any:
        return self._members.get(user_id)

    def add_role(self, name: str, role_id: int | None = None) -> MagicMock:
        role = MagicMock(spec=discord.Role)
        role.id = role_id or (910000000000000000 + len(self.roles) + 1)
        role.name = name
        role.mention = f"<@&{role.id}>"
        self.roles.append(role)
        return role

    async def create_scheduled_event(self, **kwargs: Any) -> StrictFakeScheduledEvent:
        if self.http_latency > 0:
            await asyncio.sleep(self.http_latency)
        self._next_event_id += 1
        ev = StrictFakeScheduledEvent(
            self._next_event_id,
            self,
            name=kwargs["name"],
            description=kwargs.get("description", ""),
            start_time=kwargs["start_time"],
            end_time=kwargs["end_time"],
            location=kwargs.get("location", ""),
        )
        self._events[ev.id] = ev
        return ev

    async def fetch_scheduled_events(self) -> list[StrictFakeScheduledEvent]:
        if self.http_latency > 0:
            await asyncio.sleep(self.http_latency)
        return [
            ev
            for ev in self._events.values()
            if ev.status in (discord.EventStatus.scheduled, discord.EventStatus.active)
        ]

    async def fetch_scheduled_event(self, event_id: int) -> StrictFakeScheduledEvent:
        ev = self._events.get(event_id)
        if ev is None:
            raise discord.NotFound(
                _make_http_response(404, "Not Found"),
                {"code": 10070, "message": "Unknown Guild Scheduled Event"},
            )
        return ev


class _StrictInteractionResponse:
    def __init__(self, parent: StrictFakeInteraction) -> None:
        self._parent = parent
        self._done = False

    def is_done(self) -> bool:
        return self._done

    def _mark_done(self, kind: str) -> None:
        if self._done:
            raise discord.InteractionResponded(self._parent)  # type: ignore[arg-type]
        self._done = True
        self._parent.acked_at = time.monotonic()
        self._parent.response_kind = kind

    async def defer(self, *, ephemeral: bool = False, thinking: bool = False) -> None:
        if self._parent.http_latency > 0:
            await asyncio.sleep(self._parent.http_latency)
        self._mark_done("defer")

    async def send_message(self, content: str | None = None, **kwargs: Any) -> None:
        if self._parent.http_latency > 0:
            await asyncio.sleep(self._parent.http_latency)
        validate_discord_message_payload(
            content=content,
            embed=kwargs.get("embed"),
            embeds=kwargs.get("embeds"),
            view=kwargs.get("view"),
        )
        self._mark_done("send_message")
        self._parent.replies.append(
            {"via": "response", "content": content, "ephemeral": kwargs.get("ephemeral", False)}
        )

    async def edit_message(self, **kwargs: Any) -> None:
        if self._parent.http_latency > 0:
            await asyncio.sleep(self._parent.http_latency)
        validate_discord_message_payload(
            content=kwargs.get("content"),
            embed=kwargs.get("embed"),
            embeds=kwargs.get("embeds"),
            view=kwargs.get("view"),
        )
        self._mark_done("edit_message")


class _StrictInteractionFollowup:
    def __init__(self, parent: StrictFakeInteraction) -> None:
        self._parent = parent

    async def send(self, content: str | None = None, **kwargs: Any) -> None:
        if not self._parent.response.is_done():
            raise DiscordContractError(
                "Called interaction.followup.send() before acknowledging interaction"
            )
        if self._parent.http_latency > 0:
            await asyncio.sleep(self._parent.http_latency)
        validate_discord_message_payload(
            content=content,
            embed=kwargs.get("embed"),
            embeds=kwargs.get("embeds"),
            view=kwargs.get("view"),
        )
        self._parent.followup_count += 1
        self._parent.replies.append(
            {"via": "followup", "content": content, "ephemeral": kwargs.get("ephemeral", False)}
        )


class StrictFakeInteraction:
    """Strict Discord Interaction fake enforcing ack lifecycle and timing."""

    def __init__(
        self,
        user: Any,
        channel: StrictFakeTextChannel,
        guild: StrictFakeGuild,
        *,
        message: StrictFakeMessage | None = None,
        http_latency: float = 0.0,
    ) -> None:
        self.user = user
        self.channel = channel
        self.guild = guild
        self.message = message
        self.http_latency = http_latency
        self.created_at = time.monotonic()
        self.acked_at: float | None = None
        self.response_kind: str | None = None
        self.followup_count: int = 0
        self.replies: list[dict[str, Any]] = []
        self.response = _StrictInteractionResponse(self)
        self.followup = _StrictInteractionFollowup(self)

    @property
    def ack_latency(self) -> float | None:
        if self.acked_at is None:
            return None
        return self.acked_at - self.created_at


def make_prod_like_roster_members(
    guild: StrictFakeGuild,
    *,
    count: int = 18,
    tadpole_count: int = 2,
    captain_banned_count: int = 1,
    voice_channel: Any = None,
) -> list[MagicMock]:
    """Generate a realistic 18-player FrogPUG roster with 18-digit IDs and heavy ⛔ class bans."""
    ban_sets = [
        ["⛔scout", "⛔soldier", "⛔pyro", "⛔demo", "⛔sniper"],
        ["⛔demo", "⛔heavy", "⛔engi", "⛔medic"],
        ["⛔scout", "⛔sniper", "⛔spy", "⛔soldier"],
        ["⛔pyro", "⛔heavy", "⛔medic", "⛔spy", "⛔engi"],
        ["⛔soldier", "⛔demo", "⛔sniper"],
        ["⛔scout", "⛔soldier", "⛔demo", "⛔heavy", "⛔medic", "⛔sniper"],
    ]
    members: list[MagicMock] = []
    for i in range(count):
        uid = 210000000000000000 + i
        roles: list[str] = []
        if i < tadpole_count:
            roles.append("Tadpole")
        else:
            roles.append("Experienced")
            roles.extend(ban_sets[i % len(ban_sets)])
            if i - tadpole_count < captain_banned_count:
                roles.append("Captain Banned")
        if i == tadpole_count + captain_banned_count:
            roles.append("Pug Hosts")
        member = make_realistic_member(
            uid,
            f"FrogPlayer_{i:02d}",
            role_names=roles,
            guild=guild,
            voice_channel=voice_channel,
        )
        guild.add_member(member)
        members.append(member)
    return members
