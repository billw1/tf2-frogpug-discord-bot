"""Unit tests for PUG planner time parsing, RSVP rules, auto-announce logic, and JSON store."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import pytest

from tf2_pug_bot.pug.planner import (
    PlanError,
    PugPlan,
    PugPlanStore,
    format_slot_button_time,
    format_slot_canonical_time,
    parse_time_slots,
    parse_time_token,
    resolve_timezone,
    tz_short_label,
)


def test_parse_time_token_formats_and_errors() -> None:
    assert parse_time_token("18:00") == (18, 0)
    assert parse_time_token("19:30") == (19, 30)
    assert parse_time_token("6pm") == (18, 0)
    assert parse_time_token("6:30 pm") == (18, 30)
    assert parse_time_token("12am") == (0, 0)
    assert parse_time_token("12pm") == (12, 0)
    assert parse_time_token("00:15") == (0, 15)

    for bad in ("", "25:00", "13pm", "0am", "18:60", "dinner", "6"):
        with pytest.raises(PlanError):
            parse_time_token(bad)


def test_parse_time_slots_aedt_aest_and_midnight_rollover() -> None:
    tz = resolve_timezone("Australia/Sydney")

    # Summer in Sydney -> AEDT (UTC+11)
    summer_slots = parse_time_slots("6pm, 7:30pm, 22:00, 12am", date(2026, 12, 29), tz)
    assert len(summer_slots) == 4
    assert summer_slots == sorted(summer_slots)
    assert tz_short_label(summer_slots[0], tz) == "AEDT"
    assert format_slot_canonical_time(summer_slots[0], tz) == "6pm AEDT"
    assert format_slot_button_time(summer_slots[0], tz) == "6pm AEDT"
    assert format_slot_button_time(summer_slots[1], tz) == "7:30pm AEDT"
    # Midnight rolled over to Dec 30
    midnight_dt = datetime.fromtimestamp(summer_slots[3], tz=tz)
    assert midnight_dt.date() == date(2026, 12, 30)
    assert midnight_dt.hour == 0

    # Evening reference time + standalone 12am resolves to tonight's midnight
    evening_now = datetime(2026, 12, 29, 23, 0, tzinfo=tz).timestamp()
    late_slots = parse_time_slots("12am, 1am", date(2026, 12, 29), tz, now=evening_now)
    assert len(late_slots) == 2
    assert all(ts > evening_now for ts in late_slots)

    # Winter in Sydney -> AEST (UTC+10)
    winter_slots = parse_time_slots(["18:00", "19:00"], date(2026, 6, 15), tz)
    assert tz_short_label(winter_slots[0], tz) == "AEST"
    assert format_slot_canonical_time(winter_slots[0], tz) == "6pm AEST"
    assert format_slot_button_time(winter_slots[0], tz) == "6pm AEST"

    # Rejects > max_slots
    with pytest.raises(PlanError):
        parse_time_slots(
            "1pm, 2pm, 3pm, 4pm, 5pm, 6pm, 7pm, 8pm, 9pm, 10pm, 11pm",
            date(2026, 12, 29),
            tz,
        )


def test_rsvp_toggles_stay_open_after_announcement_until_slot_passes() -> None:
    s1, s2, s3 = 10_000, 13_600, 17_200
    plan = PugPlan.create(
        guild_id=1,
        channel_id=2,
        creator_id=99,
        slot_timestamps=[s1, s2, s3],
        max_players=18,
        min_rsvps=14,
        confident_rsvps=18,
        now=5_000,
    )

    # Toggle on & off
    assert plan.toggle_rsvp(101, s2, now=5_000) is True
    assert 101 in plan.get_slot(s2).rsvp_ids
    assert plan.toggle_rsvp(101, s2, now=5_000) is False
    assert 101 not in plan.get_slot(s2).rsvp_ids

    # Any Time selects all open slots; clicking again clears them
    assert plan.toggle_any_time(101, now=5_000) is True
    assert all(101 in s.rsvp_ids for s in plan.slots)
    assert plan.toggle_any_time(101, now=5_000) is False
    assert all(101 not in s.rsvp_ids for s in plan.slots)

    # Clear removes open slot RSVPs without recording a declined list
    plan.toggle_rsvp(102, s1, now=5_000)
    plan.toggle_rsvp(102, s2, now=5_000)
    assert plan.clear_rsvps(102, now=5_000) is True
    assert 102 not in plan.get_slot(s1).rsvp_ids
    assert 102 not in plan.get_slot(s2).rsvp_ids
    assert plan.clear_rsvps(102, now=5_000) is False

    assert plan.toggle_rsvp(102, s2, now=5_000) is True

    # Announcing s2 does NOT lock RSVPs on s2 or s3
    plan.set_announced_slot(s2, reason="host", now=5_000)
    assert plan.toggle_rsvp(103, s2, now=6_000) is True
    assert plan.toggle_rsvp(103, s3, now=6_000) is True
    assert plan.toggle_rsvp(103, s2, now=6_000) is False

    # Passing s1 blocks toggling s1, while s2/s3 remain open
    with pytest.raises(PlanError):
        plan.toggle_rsvp(104, s1, now=10_000)
    assert plan.toggle_rsvp(104, s2, now=10_000) is True


def test_auto_announce_confident_and_deadline_decision_rules() -> None:
    s6, s7, s8 = 20_000, 23_600, 27_200  # 1 hour apart
    plan = PugPlan.create(
        guild_id=1,
        channel_id=2,
        creator_id=99,
        slot_timestamps=[s6, s7, s8],
        max_players=18,
        min_rsvps=14,
        confident_rsvps=18,
        announce_before_minutes=60,
        reminder_before_minutes=15,
        now=10_000,
    )

    # Put 14 RSVPs on s6 and 16 RSVPs on s8
    for uid in range(1, 15):
        plan.toggle_rsvp(uid, s6, now=10_000)
    for uid in range(1, 17):
        plan.toggle_rsvp(uid, s8, now=10_000)

    # At T-60m before s6 (16_400): s6 meets min_rsvps (14), but s8 leads with 16 -> HOLD OFF
    assert plan.evaluate_auto_announce(now=16_400) is None

    # If 3 people drop from s8 while still inside s6's window (17_000), s6 (14) now leads -> ANNOUNCE s6
    plan.toggle_rsvp(14, s8, now=17_000)
    plan.toggle_rsvp(15, s8, now=17_000)
    plan.toggle_rsvp(16, s8, now=17_000)
    assert plan.evaluate_auto_announce(now=17_000) == (s6, "deadline")

    # Separate plan: s8 hits confident_rsvps (18) hours early -> ANNOUNCE s8 immediately
    plan2 = PugPlan.create(
        guild_id=1,
        channel_id=2,
        creator_id=99,
        slot_timestamps=[s6, s7, s8],
        max_players=18,
        min_rsvps=14,
        confident_rsvps=18,
        announce_before_minutes=60,
        now=10_000,
    )
    for uid in range(1, 19):
        plan2.toggle_rsvp(uid, s8, now=10_000)
    assert plan2.evaluate_auto_announce(now=10_000) == (s8, "confident")

    # Once announced, evaluate_auto_announce never fires again
    plan2.set_announced_slot(s8, reason="confident", now=10_000)
    assert plan2.evaluate_auto_announce(now=23_600) is None


def test_reminder_window_no_double_ping_and_auto_close() -> None:
    s1, s2 = 20_000, 23_600
    plan = PugPlan.create(
        guild_id=1,
        channel_id=2,
        creator_id=99,
        slot_timestamps=[s1, s2],
        reminder_before_minutes=15,
        now=10_000,
    )

    # Announce 1 hour early -> outside 15m reminder window
    within = plan.set_announced_slot(s1, reason="deadline", now=16_400)
    assert within is False
    assert plan.should_send_reminder(now=18_000) is False  # 33m left
    assert plan.should_send_reminder(now=19_100) is True   # 15m left (900s)
    plan.mark_reminder_sent()
    assert plan.should_send_reminder(now=19_200) is False  # already sent

    # Switching to s2 inside s2's 15m window marks reminder sent to avoid immediate double-ping
    within_s2 = plan.set_announced_slot(s2, reason="host", now=23_000)  # 10m before s2
    assert within_s2 is True
    assert plan.should_send_reminder(now=23_000) is False

    # Auto-close only after ALL slots have passed
    assert plan.should_auto_close(now=20_000) is False
    assert plan.should_auto_close(now=23_599) is False
    assert plan.should_auto_close(now=23_600) is True


def test_plan_store_json_persistence_and_cooldown(tmp_path: Path) -> None:
    store_path = tmp_path / "plans.json"
    store = PugPlanStore(store_path)

    plan = PugPlan.create(
        guild_id=10,
        channel_id=20,
        creator_id=30,
        slot_timestamps=[50_000, 53_600],
        title="Friday HL",
        now=40_000,
    )
    plan.message_id = 777
    plan.toggle_rsvp(101, 50_000, now=40_000)
    plan.add_sim_rsvps(50_000, 2, now=40_000)
    plan.set_announced_slot(50_000, reason="host", now=40_000)
    plan.scheduled_event_id = 999
    plan.record_fill_ping(now=40_000)
    assert plan.fill_ping_cooldown_remaining(15, now=40_100) == 800
    assert plan.fill_ping_cooldown_remaining(15, now=40_900) == 0

    store.save_plan(plan)

    # Reload from disk
    reloaded_store = PugPlanStore(store_path)
    loaded = reloaded_store.get(plan.plan_id)
    assert loaded is not None
    assert loaded.message_id == 777
    assert loaded.title == "Friday HL"
    assert loaded.announced_slot_ts == 50_000
    assert loaded.scheduled_event_id == 999
    assert loaded.last_fill_ping_at == 40_000
    assert loaded.get_slot(50_000).rsvp_ids == [101, -1001, -1002]
    assert loaded.sim_names[-1001] == "Sim_1"

    # Closing removes from active persistence
    loaded.closed = True
    reloaded_store.save_plan(loaded)
    assert PugPlanStore(store_path).active_plans() == []


def test_mark_slot_started_closes_when_last_and_keeps_later_slots_open(
    tmp_path: Path,
) -> None:
    s1, s2 = 20_000, 23_600
    now = 19_500  # 8m before s1 (early start!)
    plan = PugPlan.create(
        guild_id=1,
        channel_id=2,
        creator_id=99,
        slot_timestamps=[s1, s2],
        now=15_000,
    )
    plan.set_announced_slot(s1, reason="confident", now=15_000)

    # Starting s1 while s2 is still in the future keeps poll open & clears announced_slot_ts
    should_close = plan.mark_slot_started(s1, now=now)
    assert should_close is False
    assert s1 in plan.started_slot_ts
    assert plan.is_slot_open(s1, now=now) is False
    assert plan.is_slot_open(s2, now=now) is True
    assert plan.announced_slot_ts is None
    assert plan.reminder_sent_for_ts == s1
    with pytest.raises(PlanError):
        plan.toggle_rsvp(101, s1, now=now)

    # Persists started_slot_ts cleanly
    store = PugPlanStore(tmp_path / "plans.json")
    store.save_plan(plan)
    reloaded = PugPlanStore(tmp_path / "plans.json").get(plan.plan_id)
    assert reloaded is not None
    assert reloaded.started_slot_ts == [s1]

    # Starting the final slot returns True (poll should close)
    reloaded.set_announced_slot(s2, reason="host", now=23_000)
    assert reloaded.mark_slot_started(s2, now=23_100) is True
    assert reloaded.should_auto_close(now=23_100) is True


def test_nearby_available_players_and_slot_time_list_formatting() -> None:
    from tf2_pug_bot.pug.planner import format_slot_time_list

    tz = resolve_timezone("Australia/Sydney")
    slots = parse_time_slots("6pm, 7pm, 8pm, 9pm", date(2026, 12, 29), tz)
    s6, s7, s8, s9 = slots

    assert format_slot_time_list([s8], tz) == "8pm AEDT"
    assert format_slot_time_list([s8, s9], tz) == "8pm/9pm AEDT"
    # Across DST fallback (AEDT -> AEST), each slot retains its own abbreviation
    dst_s1 = int(datetime(2026, 4, 5, 1, 0, tzinfo=tz).timestamp())
    dst_s2 = dst_s1 + 2 * 3600  # 2am AEST
    assert format_slot_time_list([dst_s1, dst_s2], tz) == "1am AEDT / 2am AEST"

    plan = PugPlan.create(
        guild_id=1,
        channel_id=2,
        creator_id=99,
        slot_timestamps=slots,
        now=s6 - 7200,
    )
    plan.toggle_rsvp(101, s6, now=s6 - 7200)
    plan.toggle_rsvp(102, s7, now=s6 - 7200)
    plan.toggle_rsvp(103, s7, now=s6 - 7200)
    plan.toggle_rsvp(103, s8, now=s6 - 7200)
    plan.toggle_rsvp(104, s8, now=s6 - 7200)
    plan.toggle_rsvp(105, s9, now=s6 - 7200)

    # At 7:30pm (within ±45m of 7pm and 8pm), excludes 6pm & 9pm and dedupes user 103
    matched_slots, user_ids = plan.nearby_available_players(
        s7 + 1800, window_minutes=45, exclude_ids={102}
    )
    assert matched_slots == [s7, s8]
    assert user_ids == [103, 104]

    # At 8:05pm (within ±45m of 8pm only)
    matched_slots, user_ids = plan.nearby_available_players(
        s8 + 300, window_minutes=45, exclude_ids={103}
    )
    assert matched_slots == [s8]
    assert user_ids == [104]

    # At 5:00pm (60m before 6pm) -> outside ±45m window
    assert plan.nearby_available_players(s6 - 3600, window_minutes=45) == ([], [])

    # Window 0 disables matching
    assert plan.nearby_available_players(s8, window_minutes=0) == ([], [])

    # Once directly pinged, a user is not matched again unless they actively sign up again
    plan.record_direct_fill_pings([104])
    assert plan.nearby_available_players(s8 + 300, window_minutes=45, exclude_ids={103}) == ([], [])
    plan.toggle_rsvp(104, s9, now=s8 + 300)  # actively confirms availability for 9pm -> eligible again
    assert plan.nearby_available_players(s8 + 1800, window_minutes=45, exclude_ids={103, 105}) == (
        [s8],
        [104],
    )


def test_close_open_slots_and_fill_ping_message_id_persistence(tmp_path: Path) -> None:
    s6, s7, s8, s9, s10 = 20_000, 23_600, 27_200, 30_800, 34_400
    now = s6 - 3600
    store_path = tmp_path / "plans.json"
    store = PugPlanStore(store_path)
    plan = PugPlan.create(
        guild_id=1,
        channel_id=10,
        creator_id=99,
        slot_timestamps=[s6, s7, s8, s9, s10],
        max_players=18,
        min_rsvps=14,
        confident_rsvps=18,
        now=now,
    )

    # 7pm = 12 (best), 8pm = 11 (-1), 6pm = 10 (-2), 9pm = 9 (-3 excluded), 10pm = 0 (excluded)
    for uid in range(1, 13):
        plan.toggle_rsvp(uid, s7, now=now)
    for uid in range(1, 12):
        plan.toggle_rsvp(uid, s8, now=now)
    for uid in range(1, 11):
        plan.toggle_rsvp(uid, s6, now=now)
    for uid in range(1, 10):
        plan.toggle_rsvp(uid, s9, now=now)

    best = plan.leading_open_slot(now=now)
    assert best is not None and best.timestamp == s7

    close = plan.close_open_slots(s7, max_deficit=2, now=now)
    # Sorted by highest RSVPs first, then earliest timestamp
    assert [s.timestamp for s in close] == [s8, s6]

    # Small counts never include empty 0-vote slots
    small_plan = PugPlan.create(
        guild_id=1,
        channel_id=10,
        creator_id=99,
        slot_timestamps=[s6, s7, s8],
        max_players=18,
        min_rsvps=14,
        now=now,
    )
    small_plan.toggle_rsvp(1, s6, now=now)
    small_plan.toggle_rsvp(2, s6, now=now)
    small_plan.toggle_rsvp(1, s7, now=now)
    assert [s.timestamp for s in small_plan.close_open_slots(s6, max_deficit=2, now=now)] == [s7]

    # Persist & reload fill_ping_message_ids and fill_ping_target_ts
    plan.fill_ping_message_ids = [111, 222]
    plan.fill_ping_target_ts = s7
    store.save_plan(plan)
    reloaded = PugPlanStore(store_path).get(plan.plan_id)
    assert reloaded is not None
    assert reloaded.fill_ping_message_ids == [111, 222]
    assert reloaded.fill_ping_target_ts == s7


