"""Domain models, scheduling logic, and JSON persistence for PUG RSVP interest polls."""

from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_TIMEZONE = "Australia/Sydney"
MAX_PLAN_SLOTS = 10

_TIME_12H_RE = re.compile(r"^(\d{1,2})(?::(\d{2}))?\s*(am|pm)$", re.IGNORECASE)
_TIME_24H_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
_WHITESPACE_SPLIT_RE = re.compile(r"\s+(?!(?:am|pm)\b)", re.IGNORECASE)


class PlanError(Exception):
    """Domain validation or state error for a PUG planner poll."""


def resolve_timezone(tz_name: str | None) -> tzinfo:
    """Resolve an IANA timezone name with a safe fallback."""
    cleaned = (tz_name or "").strip() or DEFAULT_TIMEZONE
    try:
        return ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        local_tz = datetime.now().astimezone().tzinfo
        return local_tz or timezone(timedelta(hours=10))


def tz_short_label(timestamp: int, tz: tzinfo) -> str:
    """Return the short timezone abbreviation (e.g. 'AEDT' or 'AEST') at `timestamp`."""
    dt = datetime.fromtimestamp(timestamp, tz=tz)
    label = (dt.tzname() or "").strip()
    return label


def format_slot_canonical_time(timestamp: int, tz: tzinfo) -> str:
    """Format a compact canonical time with timezone (e.g. '6pm AEDT' or '6:30pm AEDT')."""
    dt = datetime.fromtimestamp(timestamp, tz=tz)
    hour12 = dt.hour % 12 or 12
    ampm = "am" if dt.hour < 12 else "pm"
    tz_label = tz_short_label(timestamp, tz)
    base = (
        f"{hour12}{ampm}"
        if dt.minute == 0
        else f"{hour12}:{dt.minute:02d}{ampm}"
    )
    return f"{base} {tz_label}" if tz_label else base


def format_slot_button_time(timestamp: int, tz: tzinfo) -> str:
    """Format a compact button label time with timezone (e.g. '6pm AEDT' or '6:30pm AEDT')."""
    return format_slot_canonical_time(timestamp, tz)


def format_slot_time_list(timestamps: Sequence[int], tz: tzinfo) -> str:
    """Format one or more slot times compactly (e.g. '8pm AEDT' or '8pm/9pm AEDT')."""
    if not timestamps:
        return ""
    if len(timestamps) == 1:
        return format_slot_canonical_time(timestamps[0], tz)
    tz_labels = [tz_short_label(ts, tz) for ts in timestamps]
    if len(set(tz_labels)) == 1 and tz_labels[0]:
        suffix = f" {tz_labels[0]}"
        compact = [
            format_slot_canonical_time(ts, tz).removesuffix(suffix)
            for ts in timestamps
        ]
        return f"{'/'.join(compact)}{suffix}"
    return " / ".join(format_slot_canonical_time(ts, tz) for ts in timestamps)


def format_date_heading(target_date: date) -> str:
    """Format a date cleanly across platforms (e.g. 'Tue 29 Dec')."""
    return f"{target_date.strftime('%a')} {target_date.day} {target_date.strftime('%b')}"


def parse_time_token(raw: str) -> tuple[int, int]:
    """Parse a single time string ('6pm', '6:30pm', '18:00') into (hour_24, minute)."""
    token = raw.strip()
    if not token:
        raise PlanError("Empty time value.")

    m12 = _TIME_12H_RE.match(token)
    if m12:
        hour = int(m12.group(1))
        minute = int(m12.group(2) or "0")
        meridiem = m12.group(3).lower()
        if not (1 <= hour <= 12) or not (0 <= minute <= 59):
            raise PlanError(
                f"Invalid time `{token}`. Use formats like `6pm`, `6:30pm`, or `18:00`."
            )
        if meridiem == "am":
            hour24 = 0 if hour == 12 else hour
        else:
            hour24 = 12 if hour == 12 else hour + 12
        return hour24, minute

    m24 = _TIME_24H_RE.match(token)
    if m24:
        hour = int(m24.group(1))
        minute = int(m24.group(2))
        if not (0 <= hour <= 23) or not (0 <= minute <= 59):
            raise PlanError(
                f"Invalid time `{token}`. Use formats like `6pm`, `6:30pm`, or `18:00`."
            )
        return hour, minute

    raise PlanError(
        f"Invalid time `{token}`. Use formats like `6pm`, `6:30pm`, or `18:00`."
    )


def _tokenize_time_input(raw: str | Sequence[str]) -> list[str]:
    if isinstance(raw, str):
        tokens: list[str] = []
        for segment in re.split(r"[,;\n]+", raw):
            seg = segment.strip()
            if not seg:
                continue
            if _TIME_12H_RE.match(seg) or _TIME_24H_RE.match(seg):
                tokens.append(seg)
            else:
                for piece in _WHITESPACE_SPLIT_RE.split(seg):
                    p = piece.strip()
                    if p:
                        tokens.append(p)
        return tokens
    return [str(item).strip() for item in raw if str(item).strip()]


def parse_time_slots(
    raw: str | Sequence[str],
    target_date: date,
    tz: tzinfo,
    *,
    max_slots: int = MAX_PLAN_SLOTS,
    now: float | None = None,
) -> list[int]:
    """Parse time slot tokens on `target_date` in `tz` into sorted unique UTC timestamps.

    If a later token has a smaller clock time than the preceding token (e.g.
    `10pm, 11pm, 12am` or `22:00, 23:00, 00:00`), it rolls over to the next day.
    Similarly, if `now` is in the evening (>= 18:00) and the first slot is an
    after-midnight hour (00:00–04:59), it resolves to tonight's early morning.
    """
    tokens = _tokenize_time_input(raw)
    if not tokens:
        raise PlanError(
            "Provide at least one time slot (e.g. `6pm, 7pm, 8pm, 9pm, 10pm`)."
        )

    current_date = target_date
    prev_minutes: int | None = None
    timestamps: list[int] = []
    seen: set[int] = set()

    evening_now = False
    if now is not None:
        now_dt = datetime.fromtimestamp(now, tz=tz)
        evening_now = now_dt.date() == target_date and now_dt.hour >= 18

    for idx, token in enumerate(tokens):
        hour, minute = parse_time_token(token)
        total_minutes = hour * 60 + minute
        if idx == 0 and evening_now and hour < 5:
            current_date += timedelta(days=1)
        elif prev_minutes is not None and total_minutes < prev_minutes:
            current_date += timedelta(days=1)
        prev_minutes = total_minutes

        dt = datetime(
            current_date.year,
            current_date.month,
            current_date.day,
            hour,
            minute,
            tzinfo=tz,
        )
        ts = int(dt.timestamp())
        if ts not in seen:
            seen.add(ts)
            timestamps.append(ts)

    timestamps.sort()
    if len(timestamps) > max_slots:
        raise PlanError(f"Too many time slots (maximum {max_slots}).")
    return timestamps


@dataclass
class PlanSlot:
    """A single time slot in a PUG interest poll."""

    timestamp: int
    rsvp_ids: list[int] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": int(self.timestamp),
            "rsvp_ids": [int(uid) for uid in self.rsvp_ids],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PlanSlot:
        raw_ids = data.get("rsvp_ids", [])
        deduped = list(dict.fromkeys(int(uid) for uid in raw_ids))
        return cls(timestamp=int(data["timestamp"]), rsvp_ids=deduped)


@dataclass
class PugPlan:
    """Persistent state and decision engine for a single PUG RSVP interest poll."""

    plan_id: str
    guild_id: int
    channel_id: int
    creator_id: int
    slots: list[PlanSlot]
    message_id: int | None = None
    title: str = "Highlander PUG"
    timezone_name: str = DEFAULT_TIMEZONE
    max_players: int = 18
    min_rsvps: int = 14
    confident_rsvps: int = 18
    announce_before_minutes: int = 60
    reminder_before_minutes: int = 15
    ping_role_name: str = "Pugger"
    declined_ids: list[int] = field(default_factory=list)
    sim_names: dict[int, str] = field(default_factory=dict)
    announced_slot_ts: int | None = None
    announced_at: int | None = None
    announced_reason: str | None = None
    announcement_message_id: int | None = None
    reminder_sent_for_ts: int | None = None
    scheduled_event_id: int | None = None
    started_slot_ts: list[int] = field(default_factory=list)
    fill_pinged_ids: list[int] = field(default_factory=list)
    fill_ping_message_ids: list[int] = field(default_factory=list)
    fill_ping_target_ts: int | None = None
    last_fill_ping_at: int | None = None
    closed: bool = False
    created_at: int = field(default_factory=lambda: int(time.time()))

    def __post_init__(self) -> None:
        self.slots.sort(key=lambda s: s.timestamp)

    @classmethod
    def create(
        cls,
        *,
        guild_id: int,
        channel_id: int,
        creator_id: int,
        slot_timestamps: Sequence[int],
        title: str = "Highlander PUG",
        timezone_name: str = DEFAULT_TIMEZONE,
        max_players: int = 18,
        min_rsvps: int = 14,
        confident_rsvps: int = 18,
        announce_before_minutes: int = 60,
        reminder_before_minutes: int = 15,
        ping_role_name: str = "Pugger",
        now: float | None = None,
    ) -> PugPlan:
        unique_sorted = sorted({int(ts) for ts in slot_timestamps})
        if not unique_sorted:
            raise PlanError("A plan requires at least one time slot.")
        if len(unique_sorted) > MAX_PLAN_SLOTS:
            raise PlanError(f"Too many time slots (maximum {MAX_PLAN_SLOTS}).")
        cleaned_title = title.strip() or "Highlander PUG"
        created_ts = int(time.time() if now is None else now)
        eff_max = max(2, int(max_players))
        eff_min = max(1, int(min_rsvps))
        eff_conf = max(eff_min, int(confident_rsvps))
        return cls(
            plan_id=uuid.uuid4().hex[:8],
            guild_id=int(guild_id),
            channel_id=int(channel_id),
            creator_id=int(creator_id),
            slots=[PlanSlot(timestamp=ts) for ts in unique_sorted],
            title=cleaned_title,
            timezone_name=timezone_name or DEFAULT_TIMEZONE,
            max_players=eff_max,
            min_rsvps=eff_min,
            confident_rsvps=eff_conf,
            announce_before_minutes=max(1, int(announce_before_minutes)),
            reminder_before_minutes=max(1, int(reminder_before_minutes)),
            ping_role_name=ping_role_name.strip(),
            created_at=created_ts,
        )

    @property
    def tz(self) -> tzinfo:
        return resolve_timezone(self.timezone_name)

    @property
    def plan_date(self) -> date:
        """Canonical local date of the earliest slot in this poll."""
        if not self.slots:
            return datetime.fromtimestamp(self.created_at, tz=self.tz).date()
        return datetime.fromtimestamp(self.slots[0].timestamp, tz=self.tz).date()

    def get_slot(self, slot_ts: int) -> PlanSlot | None:
        for slot in self.slots:
            if slot.timestamp == slot_ts:
                return slot
        return None

    def open_slots(self, now: float | None = None) -> list[PlanSlot]:
        current = time.time() if now is None else now
        return [
            s
            for s in self.slots
            if s.timestamp > current and s.timestamp not in self.started_slot_ts
        ]

    def passed_slots(self, now: float | None = None) -> list[PlanSlot]:
        current = time.time() if now is None else now
        return [
            s
            for s in self.slots
            if s.timestamp <= current or s.timestamp in self.started_slot_ts
        ]

    def is_slot_open(self, slot_ts: int, now: float | None = None) -> bool:
        current = time.time() if now is None else now
        slot = self.get_slot(slot_ts)
        return (
            slot is not None
            and slot.timestamp > current
            and slot.timestamp not in self.started_slot_ts
        )

    def format_user_label(self, user_id: int) -> str:
        """Render a user mention for real Discord users or bold name for simulated users."""
        if user_id < 0:
            name = self.sim_names.get(user_id) or f"Sim_{abs(user_id)}"
            return f"**{name}**"
        return f"<@{user_id}>"

    def toggle_rsvp(
        self, user_id: int, slot_ts: int, now: float | None = None
    ) -> bool:
        """Toggle a user's RSVP on a future slot. Returns True if now RSVP'd."""
        if self.closed:
            raise PlanError("This PUG planner poll is closed.")
        slot = self.get_slot(slot_ts)
        if slot is None:
            raise PlanError("Time slot not found.")
        current = time.time() if now is None else now
        if slot.timestamp in self.started_slot_ts:
            raise PlanError("That PUG has already started.")
        if slot.timestamp <= current:
            raise PlanError("That time slot has already passed.")

        if user_id in slot.rsvp_ids:
            slot.rsvp_ids.remove(user_id)
            return False

        slot.rsvp_ids.append(user_id)
        if user_id in self.declined_ids:
            self.declined_ids.remove(user_id)
        if user_id in self.fill_pinged_ids:
            self.fill_pinged_ids.remove(user_id)
        return True

    def toggle_any_time(self, user_id: int, now: float | None = None) -> bool:
        """Toggle RSVP on all open slots. Returns True if added to all, False if cleared."""
        if self.closed:
            raise PlanError("This PUG planner poll is closed.")
        future = self.open_slots(now)
        if not future:
            raise PlanError("All time slots in this poll have already passed.")

        already_all = all(user_id in s.rsvp_ids for s in future)
        if already_all:
            for slot in future:
                if user_id in slot.rsvp_ids:
                    slot.rsvp_ids.remove(user_id)
            return False

        for slot in future:
            if user_id not in slot.rsvp_ids:
                slot.rsvp_ids.append(user_id)
        if user_id in self.declined_ids:
            self.declined_ids.remove(user_id)
        if user_id in self.fill_pinged_ids:
            self.fill_pinged_ids.remove(user_id)
        return True

    def clear_rsvps(self, user_id: int, now: float | None = None) -> bool:
        """Remove `user_id` from all open time slots. Returns True if any RSVP was cleared."""
        if self.closed:
            raise PlanError("This PUG planner poll is closed.")
        removed = False
        for slot in self.open_slots(now):
            if user_id in slot.rsvp_ids:
                slot.rsvp_ids.remove(user_id)
                removed = True
        if user_id in self.declined_ids:
            self.declined_ids.remove(user_id)
        return removed

    def toggle_declined(self, user_id: int, now: float | None = None) -> bool:
        """Deprecated alias: clears RSVPs on all open slots."""
        return self.clear_rsvps(user_id, now=now)

    def leading_open_slot(self, now: float | None = None) -> PlanSlot | None:
        """Return the open slot with the most RSVPs (earliest tie-break), or None if all empty."""
        future = self.open_slots(now)
        if not future:
            return None
        best = max(future, key=lambda s: (len(s.rsvp_ids), -s.timestamp))
        return best if best.rsvp_ids else None

    def close_open_slots(
        self,
        target_ts: int,
        *,
        max_deficit: int = 2,
        now: float | None = None,
    ) -> list[PlanSlot]:
        """Return other non-empty, non-full open slots within `max_deficit` RSVPs of `target_ts`."""
        target = self.get_slot(target_ts)
        if target is None or not target.rsvp_ids:
            return []
        min_count = max(1, len(target.rsvp_ids) - max(0, max_deficit))
        others = [
            slot
            for slot in self.open_slots(now)
            if slot.timestamp != target_ts
            and min_count <= len(slot.rsvp_ids) < self.max_players
        ]
        others.sort(key=lambda s: (-len(s.rsvp_ids), s.timestamp))
        return others

    def announced_slot(self) -> PlanSlot | None:
        if self.announced_slot_ts is None:
            return None
        return self.get_slot(self.announced_slot_ts)

    def evaluate_auto_announce(
        self, now: float | None = None
    ) -> tuple[int, str] | None:
        """Determine whether an open slot should be automatically announced right now.

        Returns `(slot_timestamp, reason)` where reason is `'confident'` or `'deadline'`,
        or `None` if no auto-announcement should occur yet.
        """
        if self.closed or self.announced_slot_ts is not None:
            return None
        current = time.time() if now is None else now
        future = self.open_slots(current)
        if not future:
            return None

        # Trigger 1: High-confidence early announcement (e.g. full 18/18 RSVPs)
        confident_candidates = [
            s for s in future if len(s.rsvp_ids) >= self.confident_rsvps
        ]
        if confident_candidates:
            best = max(
                confident_candidates,
                key=lambda s: (len(s.rsvp_ids), -s.timestamp),
            )
            return best.timestamp, "confident"

        # Trigger 2: Remaining-time announcement for the leading slot when >= min_rsvps
        max_count = max(len(s.rsvp_ids) for s in future)
        if max_count < self.min_rsvps:
            return None

        window_seconds = self.announce_before_minutes * 60
        for slot in future:
            if (
                slot.timestamp - current <= window_seconds
                and len(slot.rsvp_ids) == max_count
            ):
                return slot.timestamp, "deadline"

        return None

    def set_announced_slot(
        self,
        slot_ts: int | None,
        *,
        reason: str | None = None,
        now: float | None = None,
    ) -> bool:
        """Set or clear the announced target PUG time.

        Returns True if the announced slot is already within the pre-start reminder
        window (in which case `reminder_sent_for_ts` is marked to prevent double-pinging).
        """
        if slot_ts is None:
            self.announced_slot_ts = None
            self.announced_at = None
            self.announced_reason = None
            self.reminder_sent_for_ts = None
            return False

        slot = self.get_slot(slot_ts)
        if slot is None:
            raise PlanError("Time slot not found.")

        current = time.time() if now is None else now
        if self.announced_slot_ts != slot_ts:
            self.reminder_sent_for_ts = None

        self.announced_slot_ts = slot_ts
        self.announced_at = int(current)
        self.announced_reason = reason or "host"

        within_reminder_window = (
            slot_ts - current <= self.reminder_before_minutes * 60
        )
        if within_reminder_window:
            self.reminder_sent_for_ts = slot_ts
        return within_reminder_window

    def should_send_reminder(self, now: float | None = None) -> bool:
        """Return True when the pre-start reminder should be sent for the announced slot."""
        if self.closed or self.announced_slot_ts is None:
            return False
        if self.reminder_sent_for_ts == self.announced_slot_ts:
            return False
        current = time.time() if now is None else now
        remaining = self.announced_slot_ts - current
        return 0 < remaining <= self.reminder_before_minutes * 60

    def mark_reminder_sent(self) -> None:
        if self.announced_slot_ts is not None:
            self.reminder_sent_for_ts = self.announced_slot_ts

    def should_auto_close(self, now: float | None = None) -> bool:
        """Return True once every time slot in the poll has passed or started."""
        if self.closed:
            return False
        current = time.time() if now is None else now
        return all(
            s.timestamp <= current or s.timestamp in self.started_slot_ts
            for s in self.slots
        )

    def mark_slot_started(
        self, slot_ts: int, now: float | None = None
    ) -> bool:
        """Mark `slot_ts` as started in #pugbot and suppress any pending reminder.

        Clears `announced_slot_ts` if later open slots remain so a later PUG can
        still be confirmed; returns True if no open slots remain (poll should close).
        """
        if slot_ts not in self.started_slot_ts:
            self.started_slot_ts.append(slot_ts)
        if self.announced_slot_ts == slot_ts:
            self.reminder_sent_for_ts = slot_ts

        remaining_open = self.open_slots(now)
        if remaining_open:
            if self.announced_slot_ts == slot_ts:
                self.announced_slot_ts = None
                self.announced_at = None
                self.announced_reason = None
            return False
        return True

    def fill_ping_cooldown_remaining(
        self, cooldown_minutes: int, now: float | None = None
    ) -> int:
        """Return remaining cooldown seconds for 'Ping for Fills' (0 if ready)."""
        if cooldown_minutes <= 0 or self.last_fill_ping_at is None:
            return 0
        current = time.time() if now is None else now
        elapsed = current - self.last_fill_ping_at
        remaining = cooldown_minutes * 60 - elapsed
        return max(0, int(remaining + 0.999))

    def nearby_available_players(
        self,
        now: float | None = None,
        *,
        window_minutes: int = 45,
        exclude_ids: set[int] | frozenset[int] | None = None,
    ) -> tuple[list[int], list[int]]:
        """Return (matching_slot_timestamps, deduped_user_ids) within ±window_minutes of `now`."""
        if window_minutes <= 0:
            return [], []
        current = time.time() if now is None else now
        window_seconds = window_minutes * 60
        excluded = set(exclude_ids or ()) | set(self.fill_pinged_ids)

        matched_slots: list[int] = []
        seen: set[int] = set()
        user_ids: list[int] = []

        for slot in self.slots:
            if abs(slot.timestamp - current) > window_seconds:
                continue
            slot_matches = [
                uid
                for uid in slot.rsvp_ids
                if uid not in excluded and uid not in seen
            ]
            if slot_matches:
                matched_slots.append(slot.timestamp)
                for uid in slot_matches:
                    seen.add(uid)
                    user_ids.append(uid)

        return matched_slots, user_ids

    def record_direct_fill_pings(self, user_ids: Sequence[int]) -> None:
        """Mark users as already directly pinged for fills so they aren't pinged twice."""
        existing = set(self.fill_pinged_ids)
        for uid in user_ids:
            val = int(uid)
            if val not in existing:
                existing.add(val)
                self.fill_pinged_ids.append(val)

    def record_fill_ping(self, now: float | None = None) -> None:
        current = time.time() if now is None else now
        self.last_fill_ping_at = int(current)

    def add_sim_rsvps(
        self, slot_ts: int, count: int, now: float | None = None
    ) -> list[int]:
        """Add simulated player RSVPs to `slot_ts` (for dev_mode solo testing)."""
        if self.closed:
            raise PlanError("This PUG planner poll is closed.")
        slot = self.get_slot(slot_ts)
        if slot is None:
            raise PlanError("Time slot not found.")
        current = time.time() if now is None else now
        if slot.timestamp in self.started_slot_ts:
            raise PlanError("That PUG has already started.")
        if slot.timestamp <= current:
            raise PlanError("That time slot has already passed.")

        used_ids: set[int] = set(self.sim_names.keys()) | set(self.declined_ids)
        for s in self.slots:
            used_ids.update(s.rsvp_ids)

        added: list[int] = []
        next_id = -1001
        for _ in range(max(0, count)):
            while next_id in used_ids:
                next_id -= 1
            used_ids.add(next_id)
            sim_num = abs(next_id) - 1000
            self.sim_names[next_id] = f"Sim_{sim_num}"
            slot.rsvp_ids.append(next_id)
            added.append(next_id)
        return added

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "guild_id": self.guild_id,
            "channel_id": self.channel_id,
            "message_id": self.message_id,
            "creator_id": self.creator_id,
            "title": self.title,
            "timezone_name": self.timezone_name,
            "max_players": self.max_players,
            "min_rsvps": self.min_rsvps,
            "confident_rsvps": self.confident_rsvps,
            "announce_before_minutes": self.announce_before_minutes,
            "reminder_before_minutes": self.reminder_before_minutes,
            "ping_role_name": self.ping_role_name,
            "slots": [s.to_dict() for s in self.slots],
            "declined_ids": list(self.declined_ids),
            "sim_names": {str(k): v for k, v in self.sim_names.items()},
            "announced_slot_ts": self.announced_slot_ts,
            "announced_at": self.announced_at,
            "announced_reason": self.announced_reason,
            "announcement_message_id": self.announcement_message_id,
            "reminder_sent_for_ts": self.reminder_sent_for_ts,
            "scheduled_event_id": self.scheduled_event_id,
            "started_slot_ts": list(self.started_slot_ts),
            "fill_pinged_ids": list(self.fill_pinged_ids),
            "fill_ping_message_ids": list(self.fill_ping_message_ids),
            "fill_ping_target_ts": self.fill_ping_target_ts,
            "last_fill_ping_at": self.last_fill_ping_at,
            "closed": self.closed,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PugPlan:
        raw_sim = data.get("sim_names", {})
        sim_names = (
            {int(k): str(v) for k, v in raw_sim.items()}
            if isinstance(raw_sim, dict)
            else {}
        )
        raw_declined = data.get("declined_ids", [])
        declined_ids = list(dict.fromkeys(int(uid) for uid in raw_declined))
        raw_started = data.get("started_slot_ts", [])
        started_slot_ts = list(dict.fromkeys(int(ts) for ts in raw_started))
        raw_fill_pinged = data.get("fill_pinged_ids", [])
        fill_pinged_ids = list(dict.fromkeys(int(uid) for uid in raw_fill_pinged))
        raw_fill_msg_ids = data.get("fill_ping_message_ids", [])
        fill_ping_message_ids = list(
            dict.fromkeys(int(mid) for mid in raw_fill_msg_ids)
        )
        return cls(
            plan_id=str(data["plan_id"]),
            guild_id=int(data["guild_id"]),
            channel_id=int(data["channel_id"]),
            message_id=(
                int(data["message_id"])
                if data.get("message_id") is not None
                else None
            ),
            creator_id=int(data["creator_id"]),
            title=str(data.get("title") or "Highlander PUG"),
            timezone_name=str(data.get("timezone_name") or DEFAULT_TIMEZONE),
            max_players=int(data.get("max_players", 18)),
            min_rsvps=int(data.get("min_rsvps", 14)),
            confident_rsvps=int(data.get("confident_rsvps", 18)),
            announce_before_minutes=int(data.get("announce_before_minutes", 60)),
            reminder_before_minutes=int(data.get("reminder_before_minutes", 15)),
            ping_role_name=str(data.get("ping_role_name", "Pugger")),
            slots=[PlanSlot.from_dict(s) for s in data.get("slots", [])],
            declined_ids=declined_ids,
            sim_names=sim_names,
            announced_slot_ts=(
                int(data["announced_slot_ts"])
                if data.get("announced_slot_ts") is not None
                else None
            ),
            announced_at=(
                int(data["announced_at"])
                if data.get("announced_at") is not None
                else None
            ),
            announced_reason=(
                str(data["announced_reason"])
                if data.get("announced_reason") is not None
                else None
            ),
            announcement_message_id=(
                int(data["announcement_message_id"])
                if data.get("announcement_message_id") is not None
                else None
            ),
            reminder_sent_for_ts=(
                int(data["reminder_sent_for_ts"])
                if data.get("reminder_sent_for_ts") is not None
                else None
            ),
            scheduled_event_id=(
                int(data["scheduled_event_id"])
                if data.get("scheduled_event_id") is not None
                else None
            ),
            started_slot_ts=started_slot_ts,
            fill_pinged_ids=fill_pinged_ids,
            fill_ping_message_ids=fill_ping_message_ids,
            fill_ping_target_ts=(
                int(data["fill_ping_target_ts"])
                if data.get("fill_ping_target_ts") is not None
                else None
            ),
            last_fill_ping_at=(
                int(data["last_fill_ping_at"])
                if data.get("last_fill_ping_at") is not None
                else None
            ),
            closed=bool(data.get("closed", False)),
            created_at=int(data.get("created_at", int(time.time()))),
        )


class PugPlanStore:
    """Lightweight JSON persistence for active PUG RSVP polls across restarts."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._plans: dict[str, PugPlan] = {}
        self._load()

    def _load(self) -> None:
        if not self._path.exists():
            self._plans = {}
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            self._plans = {}
            return

        entries = raw.get("plans", {}) if isinstance(raw, dict) else {}
        if not isinstance(entries, dict):
            self._plans = {}
            return

        loaded: dict[str, PugPlan] = {}
        for plan_id, payload in entries.items():
            if not isinstance(payload, dict):
                continue
            try:
                plan = PugPlan.from_dict(payload)
            except (KeyError, TypeError, ValueError):
                continue
            if not plan.closed:
                loaded[plan.plan_id or str(plan_id)] = plan
        self._plans = loaded

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "plans": {
                pid: plan.to_dict()
                for pid, plan in self._plans.items()
                if not plan.closed
            }
        }
        tmp_path = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp_path.write_text(
            json.dumps(payload, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        tmp_path.replace(self._path)

    def get(self, plan_id: str) -> PugPlan | None:
        return self._plans.get(plan_id)

    def active_plans(self) -> list[PugPlan]:
        return [p for p in self._plans.values() if not p.closed]

    def active_plans_for_guild(self, guild_id: int) -> list[PugPlan]:
        return [
            p for p in self._plans.values() if not p.closed and p.guild_id == guild_id
        ]

    def save_plan(self, plan: PugPlan) -> None:
        if plan.closed:
            self._plans.pop(plan.plan_id, None)
        else:
            self._plans[plan.plan_id] = plan
        self._save()

    def remove_plan(self, plan_id: str) -> None:
        if plan_id in self._plans:
            self._plans.pop(plan_id, None)
            self._save()
