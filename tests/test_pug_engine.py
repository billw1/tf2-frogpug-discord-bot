"""Unit tests for the TF2 Highlander PUG state machine and history store."""

from __future__ import annotations

import random
from pathlib import Path

import pytest

from tf2_pug_bot.pug.engine import PugError, PugSession
from tf2_pug_bot.pug.history import PugHistoryStore
from tf2_pug_bot.pug.models import (
    DraftOrder,
    Player,
    PugMode,
    PugPhase,
    TF2Class,
    parse_class_ban_role,
)


def _make_players(
    count: int, overrides: dict[int, dict] | None = None
) -> list[Player]:
    overrides = overrides or {}
    players: list[Player] = []
    for uid in range(1, count + 1):
        extra = overrides.get(uid, {})
        players.append(Player(user_id=uid, display_name=f"Player{uid}", **extra))
    return players


def _advance_to_mode_vote(session: PugSession, players: list[Player]) -> None:
    session.mode_vote_enabled = True
    for p in players:
        session.add_player(p)
    assert session.phase == PugPhase.READY_UP
    for p in players:
        session.mark_ready(p.user_id)
    assert session.phase == PugPhase.MODE_VOTE


def test_parse_class_ban_roles() -> None:
    assert parse_class_ban_role("⛔scout") == TF2Class.SCOUT
    assert parse_class_ban_role("⛔Demo") == TF2Class.DEMOMAN
    assert parse_class_ban_role("⛔DEMOMAN") == TF2Class.DEMOMAN
    assert parse_class_ban_role("⛔engie") == TF2Class.ENGINEER
    assert parse_class_ban_role("⛔med") == TF2Class.MEDIC
    assert parse_class_ban_role("⛔ sniper") == TF2Class.SNIPER
    assert parse_class_ban_role("Tadpole") is None
    assert parse_class_ban_role("⛔unknown") is None


def test_queue_and_ready_timeout_drops_only_unready() -> None:
    session = PugSession(team_size=2)
    players = _make_players(4)
    for p in players:
        session.add_player(p)
    assert session.phase == PugPhase.READY_UP

    session.mark_ready(1)
    session.mark_ready(2)
    dropped = session.resolve_ready_timeout()

    assert session.phase == PugPhase.QUEUE
    assert {p.user_id for p in dropped} == {3, 4}
    assert set(session.players.keys()) == {1, 2}


def test_mode_vote_tie_defaults_to_unrestricted() -> None:
    session = PugSession(team_size=2)
    players = _make_players(4)
    _advance_to_mode_vote(session, players)

    session.cast_mode_vote(1, PugMode.RESTRICTED)
    session.cast_mode_vote(2, PugMode.UNRESTRICTED)
    session.cast_mode_vote(3, PugMode.RESTRICTED)
    phase = session.cast_mode_vote(4, PugMode.UNRESTRICTED)

    assert phase == PugPhase.CAPTAIN_VOLUNTEER
    assert session.mode == PugMode.UNRESTRICTED


def test_mode_vote_early_majority_restricted() -> None:
    session = PugSession(team_size=2)
    players = _make_players(4)
    _advance_to_mode_vote(session, players)

    session.cast_mode_vote(1, PugMode.RESTRICTED)
    session.cast_mode_vote(2, PugMode.RESTRICTED)
    # 3 out of 4 is strict majority
    phase = session.cast_mode_vote(3, PugMode.RESTRICTED)

    assert phase == PugPhase.CAPTAIN_VOLUNTEER
    assert session.mode == PugMode.RESTRICTED


def test_captain_volunteer_and_random_fallback() -> None:
    session = PugSession(team_size=2)
    players = _make_players(4)
    _advance_to_mode_vote(session, players)
    session.finalize_mode_vote()

    # Only 1 volunteer; second should be filled randomly
    session.volunteer_captain(2)
    assert session.phase == PugPhase.CAPTAIN_VOLUNTEER
    blu_cap, red_cap = session.finalize_captains(rng=random.Random(42))

    assert session.phase == PugPhase.CAPTAIN_CLASS_PICK
    assert 2 in {blu_cap.user_id, red_cap.user_id}
    assert {blu_cap.user_id, red_cap.user_id}.issubset({1, 2, 3, 4})
    assert len(session.unpicked_ids) == 2


def test_tadpole_cannot_volunteer_and_lower_tier_captain_gets_first_pick() -> None:
    # 1 = Experienced, 2 = Neither (lower tier), 3 = Tadpole, 4 = Regular
    session = PugSession(team_size=2)
    players = _make_players(
        4,
        overrides={
            1: {"is_experienced": True},
            2: {},
            3: {"is_tadpole": True},
        },
    )
    _advance_to_mode_vote(session, players)
    session.finalize_mode_vote()

    # Tadpole cannot volunteer as captain
    with pytest.raises(PugError):
        session.volunteer_captain(3)

    # Experienced (1) volunteers first, Neither (2) volunteers second ->
    # lower-tier captain (2) MUST get BLU (first pick)!
    session.volunteer_captain(1)
    session.volunteer_captain(2, rng=random.Random(99))
    assert session.blu.captain_id == 2
    assert session.red.captain_id == 1


def test_same_tier_captains_randomize_first_pick() -> None:
    blu_winners: set[int] = set()
    for seed in range(20):
        session = PugSession(team_size=2)
        players = _make_players(
            4,
            overrides={1: {"is_experienced": True}, 2: {"is_experienced": True}},
        )
        _advance_to_mode_vote(session, players)
        session.finalize_mode_vote()
        session.volunteer_captain(1)
        session.volunteer_captain(2, rng=random.Random(seed))
        assert session.blu.captain_id is not None
        blu_winners.add(session.blu.captain_id)
    assert blu_winners == {1, 2}


def test_restricted_captain_can_pick_any_class() -> None:
    session = PugSession(team_size=2)
    players = _make_players(
        4,
        overrides={
            1: {"is_experienced": True, "banned_classes": frozenset({TF2Class.SCOUT, TF2Class.SNIPER})},
            2: {"is_experienced": True},
            3: {"is_tadpole": True},
        },
    )
    _advance_to_mode_vote(session, players)
    session.cast_mode_vote(1, PugMode.RESTRICTED)
    session.cast_mode_vote(2, PugMode.RESTRICTED)
    session.cast_mode_vote(3, PugMode.RESTRICTED)
    assert session.mode == PugMode.RESTRICTED

    session.volunteer_captain(1)
    session.volunteer_captain(2)
    assert session.phase == PugPhase.CAPTAIN_CLASS_PICK

    # Captains pick before Tadpoles and may pick any class (even one they have ⛔ for)
    session.pick_captain_class(1, TF2Class.SCOUT)
    session.pick_captain_class(2, TF2Class.PYRO)

    # Only 1 Tadpole (3) exists in Restricted mode -> auto-drafted straight to class pick
    assert session.phase == PugPhase.DRAFT_CLASS_PICK
    assert session.pending_class_picks == {"BLU": 3}


def test_tadpole_demo_sniper_ban_applies_in_unrestricted_too() -> None:
    session = PugSession(team_size=2)
    players = _make_players(4, overrides={3: {"is_tadpole": True}})
    _advance_to_mode_vote(session, players)
    session.finalize_mode_vote()  # tie -> UNRESTRICTED
    assert session.mode == PugMode.UNRESTRICTED

    session.volunteer_captain(1)
    session.volunteer_captain(2, rng=random.Random(0))
    session.pick_captain_class(1, TF2Class.SOLDIER)
    session.pick_captain_class(2, TF2Class.SOLDIER)

    active_cap = session.active_team.captain_id
    assert active_cap is not None
    session.draft_player(active_cap, 3)

    with pytest.raises(PugError):
        session.pick_drafted_class(3, TF2Class.SNIPER)
    with pytest.raises(PugError):
        session.pick_drafted_class(3, TF2Class.DEMOMAN)
    session.pick_drafted_class(3, TF2Class.SCOUT)


def test_restricted_draft_priority_and_dynamic_tadpole_class_bans() -> None:
    # 3v3 (6 players):
    # 1, 2 = Experienced captains
    # 3 = Tadpole (must be picked first in Restricted)
    # 4 = Previous-map Medic (must be picked second, after Tadpole)
    # 5 = Non-Tadpole with ⛔scout and ⛔pyro
    # 6 = Regular player
    session = PugSession(team_size=3, prev_med_ids=frozenset({4}))
    players = _make_players(
        6,
        overrides={
            3: {"is_tadpole": True},
            5: {"banned_classes": frozenset({TF2Class.SCOUT, TF2Class.PYRO})},
        },
    )
    _advance_to_mode_vote(session, players)
    for uid in (1, 2, 3, 4):
        session.cast_mode_vote(uid, PugMode.RESTRICTED)
    assert session.mode == PugMode.RESTRICTED

    session.volunteer_captain(1)
    session.volunteer_captain(2)
    blu_cap = session.blu.captain_id
    red_cap = session.red.captain_id
    assert blu_cap is not None and red_cap is not None
    session.pick_captain_class(blu_cap, TF2Class.SOLDIER)
    session.pick_captain_class(red_cap, TF2Class.DEMOMAN)

    # Tier 1: Only 1 Tadpole (3) -> auto-drafted directly to BLU for class pick
    assert session.phase == PugPhase.DRAFT_CLASS_PICK
    assert session.pending_class_picks == {"BLU": 3}

    # Tadpole (3) picks Scout on BLU.
    # Because there is an odd number of Tadpoles (1) in Restricted snake mode,
    # BLU (the team that took the extra Tadpole) restarts the non-Tadpole snake.
    # Tier 2: Only 1 Previous-map Medic (4) -> auto-drafted directly to BLU, and
    # RED is immediately unlocked to draft in parallel (cross-team overlap)!
    session.pick_drafted_class(3, TF2Class.SCOUT)
    assert session.phase == PugPhase.DRAFT_PLAYER_PICK
    assert session.active_team.name == "RED"
    assert session.pending_class_picks == {"BLU": 4}
    session.pick_drafted_class(4, TF2Class.HEAVY)
    assert session.active_team.name == "RED"  # BLU is now full (3/3); RED gets picks 3 & 4

    # Tier 3: Remaining players (5, 6). RED picks 5.
    session.draft_player(red_cap, 5)
    assert session.phase == PugPhase.DRAFT_CLASS_PICK
    assert session.pending_player_id == 5

    # On RED, Scout is open AND a Tadpole is playing Scout on BLU -> 5 CANNOT pick Scout!
    with pytest.raises(PugError):
        session.pick_drafted_class(5, TF2Class.SCOUT)
    # Pyro is NOT played by any Tadpole, so 5 CAN pick Pyro even though they have ⛔pyro!
    session.pick_drafted_class(5, TF2Class.PYRO)

    # Player 6 is auto-drafted to RED (the only remaining open slot)
    assert session.active_team.name == "RED"
    assert session.phase == PugPhase.DRAFT_CLASS_PICK
    assert session.pending_player_id == 6
    session.pick_drafted_class(6, TF2Class.MEDIC)

    assert session.phase == PugPhase.MAP_VOTE
    assert session.medic_user_ids() == [6]


def test_captain_override_on_draft_class_pick() -> None:
    session = PugSession(team_size=2)
    players = _make_players(4)
    _advance_to_mode_vote(session, players)
    session.finalize_mode_vote()
    session.volunteer_captain(1)
    session.volunteer_captain(2)
    blu_cap = session.blu.captain_id
    assert blu_cap is not None
    session.pick_captain_class(1, TF2Class.SCOUT)
    session.pick_captain_class(2, TF2Class.SCOUT)

    session.draft_player(blu_cap, 3)
    # Captain cannot override before timeout
    with pytest.raises(PugError):
        session.pick_drafted_class(blu_cap, TF2Class.MEDIC, allow_captain_override=False)
    # Captain CAN override once timeout unlocks it
    session.pick_drafted_class(blu_cap, TF2Class.MEDIC, allow_captain_override=True)
    assert session.blu.class_of(3) == TF2Class.MEDIC


def test_map_vote_and_tie_break() -> None:
    session = PugSession(team_size=2)
    players = _make_players(4)
    _advance_to_mode_vote(session, players)
    session.finalize_mode_vote()
    session.volunteer_captain(1)
    session.volunteer_captain(2)
    blu_cap = session.blu.captain_id
    assert blu_cap is not None
    session.pick_captain_class(1, TF2Class.SCOUT)
    session.pick_captain_class(2, TF2Class.SCOUT)
    session.draft_player(blu_cap, 3)
    session.pick_drafted_class(3, TF2Class.MEDIC)
    # Player 4 is the only remaining unpicked player -> auto-drafted to RED
    assert session.phase == PugPhase.DRAFT_CLASS_PICK
    assert session.pending_player_id == 4
    session.pick_drafted_class(4, TF2Class.MEDIC)
    assert session.phase == PugPhase.MAP_VOTE

    session.cast_map_vote(1, "pl_upward_f12")
    session.cast_map_vote(2, "koth_product_final")
    session.cast_map_vote(3, "pl_upward_f12")
    phase = session.cast_map_vote(4, "koth_product_final", rng=random.Random(1))

    assert phase == PugPhase.BOOKING
    assert session.selected_map in {"pl_upward_f12", "koth_product_final"}


def test_weighted_map_vote_waits_for_all_players_and_applies_recency_decay() -> None:
    session = PugSession(
        team_size=2,
        recent_maps=("pl_upward_f12", "koth_product_final"),
        map_vote_recency_weights=(0.5, 0.75),
    )
    players = _make_players(4)
    _advance_to_mode_vote(session, players)
    session.finalize_mode_vote()
    session.volunteer_captain(1)
    session.volunteer_captain(2)
    blu_cap = session.blu.captain_id
    assert blu_cap is not None
    session.pick_captain_class(1, TF2Class.SCOUT)
    session.pick_captain_class(2, TF2Class.SCOUT)
    session.draft_player(blu_cap, 3)
    session.pick_drafted_class(3, TF2Class.MEDIC)
    assert session.pending_player_id == 4
    session.pick_drafted_class(4, TF2Class.MEDIC)
    assert session.phase == PugPhase.MAP_VOTE

    # 3 out of 4 votes on the same map must NOT end early because player 4's vote still changes odds
    session.cast_map_vote(1, "pl_upward_f12")
    session.cast_map_vote(2, "pl_upward_f12")
    phase = session.cast_map_vote(3, "pl_upward_f12")
    assert phase == PugPhase.MAP_VOTE

    # Check soft decay: upward (last game) = 0.5x, product (2 games ago) = 0.75x, vigil (fresh) = 1.0x
    by_name = {e.map_name: e for e in session.map_vote_breakdown()}
    assert by_name["pl_upward_f12"].multiplier == pytest.approx(0.5)
    assert by_name["pl_upward_f12"].recent_games_ago == 1
    assert by_name["koth_product_final"].multiplier == pytest.approx(0.75)
    assert by_name["koth_product_final"].recent_games_ago == 2
    assert by_name["pl_vigil_rc10"].multiplier == pytest.approx(1.0)
    assert by_name["pl_vigil_rc10"].recent_games_ago is None

    # Player 4 votes fresh map pl_vigil_rc10 -> upward weight = 3*0.5 = 1.5 (60%), vigil = 1*1.0 = 1.0 (40%)
    phase = session.cast_map_vote(4, "pl_vigil_rc10", rng=random.Random(1))
    assert phase == PugPhase.BOOKING
    assert session.map_vote_result is not None
    res_by_name = {e.map_name: e for e in session.map_vote_result.entries}
    assert res_by_name["pl_upward_f12"].weight == pytest.approx(1.5)
    assert res_by_name["pl_upward_f12"].probability == pytest.approx(0.6)
    assert res_by_name["pl_vigil_rc10"].weight == pytest.approx(1.0)
    assert res_by_name["pl_vigil_rc10"].probability == pytest.approx(0.4)
    assert session.selected_map in {"pl_upward_f12", "pl_vigil_rc10"}


def test_weighted_map_vote_zero_votes_timeout_respects_recency_decay() -> None:
    session = PugSession(
        team_size=1,
        map_pool=("pl_upward_f12", "koth_product_final", "pl_vigil_rc10"),
        recent_maps=("pl_upward_f11", "koth_product_final"),
        map_vote_recency_weights=(0.5, 0.75),
    )
    session.phase = PugPhase.MAP_VOTE
    breakdown = {e.map_name: e for e in session.map_vote_breakdown()}
    # pl_upward_f11 matches pl_upward_f12 via canonical base name -> 0.5x
    total = 0.5 + 0.75 + 1.0
    assert breakdown["pl_upward_f12"].probability == pytest.approx(0.5 / total)
    assert breakdown["koth_product_final"].probability == pytest.approx(0.75 / total)
    assert breakdown["pl_vigil_rc10"].probability == pytest.approx(1.0 / total)

    winner = session.finalize_map_vote(rng=random.Random(42))
    assert winner in session.map_pool
    assert session.phase == PugPhase.BOOKING
    assert session.map_vote_result is not None
    assert session.map_vote_result.winner == winner


def test_history_store_roundtrip(tmp_path: Path) -> None:
    store = PugHistoryStore(tmp_path / "history.json")
    assert store.get_prev_med_ids(12345) == set()
    assert store.get_recent_maps(12345) == []

    store.set_prev_med_ids(12345, [10, 20, 10])
    store.record_played_map(12345, "koth_product_final")
    store.record_played_map(12345, "pl_upward_f12")
    # Updating med IDs again must NOT clobber recent maps
    store.set_prev_med_ids(12345, [30])

    reloaded = PugHistoryStore(tmp_path / "history.json")
    assert reloaded.get_prev_med_ids(12345) == {30}
    assert reloaded.get_recent_maps(12345) == ["pl_upward_f12", "koth_product_final"]


def test_decline_ready_removes_player_and_reopens_queue() -> None:
    session = PugSession(team_size=2)
    players = _make_players(4)
    for p in players:
        session.add_player(p)
    assert session.phase == PugPhase.READY_UP

    session.mark_ready(1)
    removed = session.decline_ready(3)
    assert removed.user_id == 3
    assert session.phase == PugPhase.QUEUE
    assert set(session.players.keys()) == {1, 2, 4}
    assert session.ready_ids == set()


def test_auto_draft_player_priority_order() -> None:
    # Unrestricted mode: auto-draft should pick Experienced -> Neither -> Tadpole
    session = PugSession(team_size=3)
    players = _make_players(
        6,
        overrides={
            3: {"is_tadpole": True},
            4: {},  # neither
            5: {"is_experienced": True},
            6: {"is_tadpole": True},
        },
    )
    _advance_to_mode_vote(session, players)
    session.finalize_mode_vote()  # UNRESTRICTED
    session.volunteer_captain(1)
    session.volunteer_captain(2)
    session.pick_captain_class(1, TF2Class.SCOUT)
    session.pick_captain_class(2, TF2Class.SCOUT)

    rng = random.Random(7)
    # 1st auto-pick: Experienced (5)
    p1 = session.auto_draft_player(rng=rng)
    assert p1.user_id == 5
    session.pick_drafted_class(5, TF2Class.SOLDIER)

    # 2nd auto-pick: Neither (4)
    p2 = session.auto_draft_player(rng=rng)
    assert p2.user_id == 4
    session.pick_drafted_class(4, TF2Class.SOLDIER)

    # 3rd auto-pick: Tadpole (3 or 6)
    p3 = session.auto_draft_player(rng=rng)
    assert p3.user_id in {3, 6}


def test_auto_draft_player_respects_restricted_tadpole_priority() -> None:
    session = PugSession(team_size=3)
    players = _make_players(
        6,
        overrides={
            3: {"is_tadpole": True},
            4: {"is_tadpole": True},
            5: {"is_experienced": True},
        },
    )
    _advance_to_mode_vote(session, players)
    for uid in (1, 2, 3, 4):
        session.cast_mode_vote(uid, PugMode.RESTRICTED)
    session.volunteer_captain(1)
    session.volunteer_captain(2)
    session.pick_captain_class(1, TF2Class.SCOUT)
    session.pick_captain_class(2, TF2Class.SCOUT)

    # Even though 5 is Experienced, Restricted mode forces one of the Tadpoles (3 or 4) first
    chosen = session.auto_draft_player(rng=random.Random(1))
    assert chosen.user_id in {3, 4}


def test_full_9v9_last_pick_auto_assigns_team_and_class() -> None:
    session = PugSession(team_size=9)
    players = _make_players(18)
    _advance_to_mode_vote(session, players)
    session.finalize_mode_vote()
    session.volunteer_captain(1)
    session.volunteer_captain(2)
    session.pick_captain_class(1, TF2Class.SCOUT)
    session.pick_captain_class(2, TF2Class.SCOUT)

    remaining_classes = [c for c in TF2Class if c != TF2Class.SCOUT]
    # Picks 1..14 (7 more per team -> each team ends up with 8 classes, 1 open class each)
    for idx in range(14):
        cap_id = session.active_team.captain_id
        assert cap_id is not None
        target_id = session.unpicked_ids[0]
        session.draft_player(cap_id, target_id)
        cls = remaining_classes[idx // 2]
        session.pick_drafted_class(target_id, cls)

    # Now 2 unpicked players left (17 & 18) and 1 open class left on BLU & RED (Spy)
    assert len(session.unpicked_ids) == 2
    assert session.blu.open_classes() == [TF2Class.SPY]
    assert session.red.open_classes() == [TF2Class.SPY]

    # In default snake draft, pick #15 is RED and pick #16 is BLU.
    # RED captain drafts player 17 -> auto-assigned RED Spy AND player 18 auto-assigned BLU Spy -> MAP_VOTE!
    assert session.active_team.name == "RED"
    assert session.red.captain_id is not None
    phase = session.draft_player(session.red.captain_id, 17)
    assert phase == PugPhase.MAP_VOTE
    assert session.red.class_of(17) == TF2Class.SPY
    assert session.blu.class_of(18) == TF2Class.SPY
    assert session.unpicked_ids == []


def test_snake_draft_16_pick_order() -> None:
    session = PugSession(team_size=9, draft_order=DraftOrder.SNAKE)
    players = _make_players(18)
    _advance_to_mode_vote(session, players)
    session.finalize_mode_vote()
    session.volunteer_captain(1)
    session.volunteer_captain(2)
    session.pick_captain_class(1, TF2Class.SCOUT)
    session.pick_captain_class(2, TF2Class.SCOUT)

    remaining_classes = [c for c in TF2Class if c != TF2Class.SCOUT]
    observed_order: list[str] = []
    for idx in range(15):
        observed_order.append(session.active_team.name)
        cap_id = session.active_team.captain_id
        assert cap_id is not None
        target_id = session.unpicked_ids[0]
        session.draft_player(cap_id, target_id)
        if target_id in session.pending_class_picks.values():
            session.pick_drafted_class(target_id, remaining_classes[idx // 2])
    # 16th pick was auto-assigned to the remaining team
    observed_order.append("BLU" if session.blu.class_of(18) == TF2Class.SPY else "RED")

    assert observed_order == [
        "BLU", "RED", "RED", "BLU",
        "BLU", "RED", "RED", "BLU",
        "BLU", "RED", "RED", "BLU",
        "BLU", "RED", "RED", "BLU",
    ]
    assert session.phase == PugPhase.MAP_VOTE


def test_alternating_draft_order_option() -> None:
    session = PugSession(team_size=9, draft_order=DraftOrder.ALTERNATING)
    players = _make_players(18)
    _advance_to_mode_vote(session, players)
    session.finalize_mode_vote()
    session.volunteer_captain(1)
    session.volunteer_captain(2)
    session.pick_captain_class(1, TF2Class.SCOUT)
    session.pick_captain_class(2, TF2Class.SCOUT)

    remaining_classes = [c for c in TF2Class if c != TF2Class.SCOUT]
    observed_order: list[str] = []
    for idx in range(15):
        observed_order.append(session.active_team.name)
        cap_id = session.active_team.captain_id
        assert cap_id is not None
        target_id = session.unpicked_ids[0]
        session.draft_player(cap_id, target_id)
        if target_id in session.pending_class_picks.values():
            session.pick_drafted_class(target_id, remaining_classes[idx // 2])
    observed_order.append("BLU" if session.blu.class_of(18) == TF2Class.SPY else "RED")

    assert observed_order == ["BLU", "RED"] * 8
    assert session.phase == PugPhase.MAP_VOTE


@pytest.mark.parametrize(
    ("tadpole_count", "expected_order"),
    [
        # 1 Tadpole (odd): BLU takes T1, then BLU restarts the non-Tadpole snake
        (
            1,
            [
                "BLU",
                "BLU", "RED", "RED", "BLU",
                "BLU", "RED", "RED", "BLU",
                "BLU", "RED", "RED", "BLU",
                "BLU", "RED", "RED",
            ],
        ),
        # 2 Tadpoles (even): normal unbroken snake
        (
            2,
            [
                "BLU", "RED",
                "RED", "BLU", "BLU", "RED",
                "RED", "BLU", "BLU", "RED",
                "RED", "BLU", "BLU", "RED",
                "RED", "BLU",
            ],
        ),
        # 3 Tadpoles (odd): BLU(T1), RED(T2), RED(T3), then RED restarts non-Tadpole snake;
        # RED fills on pick #15 so BLU gets pick #16.
        (
            3,
            [
                "BLU", "RED", "RED",
                "RED", "BLU", "BLU", "RED",
                "RED", "BLU", "BLU", "RED",
                "RED", "BLU", "BLU", "RED",
                "BLU",
            ],
        ),
    ],
)
def test_restricted_snake_odd_tadpole_compensation(
    tadpole_count: int, expected_order: list[str]
) -> None:
    overrides = {uid: {"is_tadpole": True} for uid in range(3, 3 + tadpole_count)}
    session = PugSession(team_size=9, draft_order=DraftOrder.SNAKE)
    players = _make_players(18, overrides=overrides)
    _advance_to_mode_vote(session, players)
    for uid in range(1, 11):
        session.cast_mode_vote(uid, PugMode.RESTRICTED)
    assert session.mode == PugMode.RESTRICTED

    session.volunteer_captain(1)
    session.volunteer_captain(2)
    session.pick_captain_class(1, TF2Class.SCOUT)
    session.pick_captain_class(2, TF2Class.SCOUT)

    observed_order: list[str] = []
    while session.phase in (PugPhase.DRAFT_PLAYER_PICK, PugPhase.DRAFT_CLASS_PICK):
        if session.can_draft_next_player():
            team_name = session.active_team.name
            observed_order.append(team_name)
            cap_id = session.active_team.captain_id
            assert cap_id is not None
            _, eligible = session.eligible_draft_players()
            target = eligible[0]
            session.draft_player(cap_id, target.user_id)
            if team_name in session.pending_class_picks:
                team = session.team_by_name(team_name)
                allowed, _ = session.eligible_classes_for(target, team)
                session.pick_drafted_class(target.user_id, allowed[0], team_name=team_name)
        else:
            # Resolve any pending class pick (e.g. final auto-drafted player)
            tname, puid = next(iter(session.pending_class_picks.items()))
            if len(observed_order) < session.draft_picks_made:
                observed_order.append(tname)
            target = session.players[puid]
            team = session.team_by_name(tname)
            allowed, _ = session.eligible_classes_for(target, team)
            session.pick_drafted_class(target.user_id, allowed[0], team_name=tname)

    # If the 16th pick was auto-assigned directly to MAP_VOTE (1 open class), append its team
    if len(observed_order) == 15:
        last_team = "BLU" if session.blu.class_of(18) is not None else "RED"
        observed_order.append(last_team)

    assert observed_order == expected_order
    assert len(session.blu.roster) == 9
    assert len(session.red.roster) == 9
    assert session.phase == PugPhase.MAP_VOTE


def test_cross_team_overlap_and_restricted_tadpole_sync() -> None:
    # Unrestricted 9v9: Pick #1 (BLU) -> RED can draft Pick #2 immediately while
    # BLU's pickee is still choosing their class; RED then pauses before Pick #3.
    session = PugSession(team_size=9, draft_order=DraftOrder.SNAKE)
    players = _make_players(18)
    _advance_to_mode_vote(session, players)
    session.finalize_mode_vote()
    session.volunteer_captain(1)
    session.volunteer_captain(2)
    blu_cap = session.blu.captain_id
    red_cap = session.red.captain_id
    assert blu_cap is not None and red_cap is not None
    session.pick_captain_class(blu_cap, TF2Class.SCOUT)
    session.pick_captain_class(red_cap, TF2Class.SCOUT)

    # Pick #1: BLU drafts 3 -> RED is immediately open to draft Pick #2!
    phase = session.draft_player(blu_cap, 3)
    assert phase == PugPhase.DRAFT_PLAYER_PICK
    assert session.active_team.name == "RED"
    assert session.pending_class_picks == {"BLU": 3}

    # Pick #2: RED drafts 4 while 3 is STILL picking class on BLU!
    phase = session.draft_player(red_cap, 4)
    # Pick #3 is also RED (snake), so RED must wait for 4's class first
    assert phase == PugPhase.DRAFT_CLASS_PICK
    assert session.can_draft_next_player() is False
    assert session.pending_class_picks == {"BLU": 3, "RED": 4}

    # 4 picks Soldier on RED -> RED is immediately unlocked for Pick #3 while 3 still picks on BLU!
    phase = session.pick_drafted_class(4, TF2Class.SOLDIER, team_name="RED")
    assert phase == PugPhase.DRAFT_PLAYER_PICK
    assert session.active_team.name == "RED"
    assert session.pending_class_picks == {"BLU": 3}

    # 3 picks Soldier on BLU (no conflict — different teams!)
    session.pick_drafted_class(3, TF2Class.SOLDIER, team_name="BLU")
    assert session.pending_class_picks == {}

    # Restricted 9v9 with 2 Tadpoles (3, 4): BLU drafts Tadpole 3 -> Tadpole 4 is the only
    # Tadpole left so RED auto-drafts Tadpole 4 in parallel, then non-Tadpole drafting pauses
    # until BOTH Tadpoles finish choosing their classes!
    r_session = PugSession(team_size=9, draft_order=DraftOrder.SNAKE)
    r_players = _make_players(18, overrides={3: {"is_tadpole": True}, 4: {"is_tadpole": True}})
    _advance_to_mode_vote(r_session, r_players)
    for uid in range(1, 11):
        r_session.cast_mode_vote(uid, PugMode.RESTRICTED)
    r_session.volunteer_captain(1)
    r_session.volunteer_captain(2)
    r_blu = r_session.blu.captain_id
    r_red = r_session.red.captain_id
    assert r_blu is not None and r_red is not None
    r_session.pick_captain_class(r_blu, TF2Class.SCOUT)
    r_session.pick_captain_class(r_red, TF2Class.SCOUT)

    # Pick #1: BLU drafts Tadpole 3 -> last Tadpole (4) auto-drafts to RED in parallel;
    # all Tadpoles are now drafted, so non-Tadpole drafting pauses until both pick classes.
    assert r_session.draft_player(r_blu, 3) == PugPhase.DRAFT_CLASS_PICK
    assert r_session.pending_class_picks == {"BLU": 3, "RED": 4}
    assert r_session.can_draft_next_player() is False
    # Even after RED's Tadpole (4) picks Pyro, BLU's Tadpole (3) is still picking -> still paused!
    assert r_session.pick_drafted_class(4, TF2Class.PYRO, team_name="RED") == PugPhase.DRAFT_CLASS_PICK
    # Once BLU's Tadpole (3) picks Heavy -> non-Tadpole drafting unlocks for RED!
    assert r_session.pick_drafted_class(3, TF2Class.HEAVY, team_name="BLU") == PugPhase.DRAFT_PLAYER_PICK
    assert r_session.active_team.name == "RED"


def test_auto_pick_marks_dice_and_auto_picks_drafted_class() -> None:
    session = PugSession(team_size=2)
    players = _make_players(4, overrides={3: {"is_experienced": True}})
    _advance_to_mode_vote(session, players)
    session.finalize_mode_vote()
    session.volunteer_captain(1)
    session.volunteer_captain(2)
    session.pick_captain_class(1, TF2Class.SCOUT)
    session.pick_captain_class(2, TF2Class.SCOUT)

    # Captain times out -> auto-draft player 3 (marked in auto_picked_ids)
    picked = session.auto_draft_player(rng=random.Random(1))
    assert picked.user_id == 3
    assert 3 in session.auto_picked_ids

    # Both player 3 and captain override time out -> auto-pick a legal class
    player, cls = session.auto_pick_drafted_class(rng=random.Random(1))
    assert player.user_id == 3
    assert cls != TF2Class.SCOUT
    assert session.blu.class_of(3) == cls
    assert 3 in session.auto_picked_ids


def test_priority_tier_enforcement_and_single_option_auto_skip() -> None:
    # 4v4 Restricted with 2 Tadpoles (3, 4) and 2 Prev Meds (5, 6)
    session = PugSession(team_size=4, prev_med_ids=frozenset({5, 6}))
    players = _make_players(
        8,
        overrides={
            3: {"is_tadpole": True},
            4: {"is_tadpole": True},
        },
    )
    _advance_to_mode_vote(session, players)
    for uid in range(1, 6):
        session.cast_mode_vote(uid, PugMode.RESTRICTED)
    session.volunteer_captain(1)
    session.volunteer_captain(2)
    blu_cap = session.blu.captain_id
    red_cap = session.red.captain_id
    assert blu_cap is not None and red_cap is not None
    session.pick_captain_class(blu_cap, TF2Class.SCOUT)
    session.pick_captain_class(red_cap, TF2Class.SCOUT)

    # 2 Tadpoles -> BLU must choose between them, cannot pick a Prev Med
    assert session.phase == PugPhase.DRAFT_PLAYER_PICK
    with pytest.raises(PugError):
        session.draft_player(blu_cap, 5)

    # BLU picks Tadpole 3 -> Tadpole 4 is the only Tadpole left so RED auto-drafts 4
    session.draft_player(blu_cap, 3)
    assert session.pending_class_picks == {"BLU": 3, "RED": 4}
    assert session.phase == PugPhase.DRAFT_CLASS_PICK

    session.pick_drafted_class(3, TF2Class.SOLDIER, team_name="BLU")
    session.pick_drafted_class(4, TF2Class.PYRO, team_name="RED")

    # 2 Prev Meds (5, 6) -> RED (pick #3 in snake) must choose between them, cannot pick 7
    assert session.phase == PugPhase.DRAFT_PLAYER_PICK
    assert session.active_team.name == "RED"
    with pytest.raises(PugError):
        session.draft_player(red_cap, 7)

    # RED picks Prev Med 5 -> Prev Med 6 is the only Prev Med left, so BLU (pick #4) auto-drafts 6!
    session.draft_player(red_cap, 5)
    assert session.pending_class_picks == {"RED": 5, "BLU": 6}
    assert session.phase == PugPhase.DRAFT_CLASS_PICK


def test_auto_assigns_single_eligible_class_when_multiple_open() -> None:
    # Case 1: Tadpole drafted to a team with only Demo, Sniper, and Medic open -> auto-assigned Medic
    session = PugSession(team_size=9)
    players = _make_players(18, overrides={17: {"is_tadpole": True}})
    _advance_to_mode_vote(session, players)
    session.finalize_mode_vote()  # UNRESTRICTED (Tadpoles still can't pick Demo/Sniper)
    session.volunteer_captain(1)
    session.volunteer_captain(2)
    session.pick_captain_class(1, TF2Class.SCOUT)
    session.pick_captain_class(2, TF2Class.SCOUT)

    # Fill BLU with 6 classes (leaving Demo, Sniper, Medic open)
    blu_cap = session.blu.captain_id
    assert blu_cap is not None
    for cls, uid in [
        (TF2Class.SOLDIER, 3),
        (TF2Class.PYRO, 4),
        (TF2Class.HEAVY, 5),
        (TF2Class.ENGINEER, 6),
        (TF2Class.SPY, 7),
    ]:
        session.blu.roster[cls] = session.players[uid]
        session.unpicked_ids.remove(uid)
    session.active_team_name = "BLU"
    session.draft_picks_made = 0  # pick_index 0 -> BLU
    session.phase = PugPhase.DRAFT_PLAYER_PICK

    assert set(session.blu.open_classes()) == {
        TF2Class.DEMOMAN,
        TF2Class.SNIPER,
        TF2Class.MEDIC,
    }
    session.draft_player(blu_cap, 17)
    # Tadpole 17 can only legally play Medic -> auto-assigned without pending class pick!
    assert session.blu.class_of(17) == TF2Class.MEDIC
    assert "BLU" not in session.pending_class_picks

    # Case 2: Restricted non-Tadpole with active bans leaving only 1 legal class out of 3 open
    r_session = PugSession(team_size=9)
    r_players = _make_players(
        18,
        overrides={
            3: {"is_tadpole": True},
            4: {"is_tadpole": True},
            10: {"banned_classes": frozenset({TF2Class.SCOUT, TF2Class.PYRO})},
            11: {"banned_classes": frozenset({TF2Class.SCOUT, TF2Class.PYRO, TF2Class.HEAVY})},
        },
    )
    _advance_to_mode_vote(r_session, r_players)
    for uid in range(1, 11):
        r_session.cast_mode_vote(uid, PugMode.RESTRICTED)
    r_session.volunteer_captain(1)
    r_session.volunteer_captain(2)
    r_blu = r_session.blu.captain_id
    assert r_blu is not None
    r_session.pick_captain_class(1, TF2Class.MEDIC)
    r_session.pick_captain_class(2, TF2Class.MEDIC)

    # Tadpoles take Scout (BLU) and Pyro (RED)
    r_session.draft_player(r_blu, 3)
    r_session.pick_drafted_class(3, TF2Class.SCOUT, team_name="BLU")
    r_session.pick_drafted_class(4, TF2Class.PYRO, team_name="RED")

    # Fill RED so only Scout, Pyro, and Heavy remain open
    for cls, uid in [
        (TF2Class.SOLDIER, 5),
        (TF2Class.DEMOMAN, 6),
        (TF2Class.ENGINEER, 7),
        (TF2Class.SNIPER, 8),
        (TF2Class.SPY, 9),
    ]:
        r_session.red.roster[cls] = r_session.players[uid]
        r_session.unpicked_ids.remove(uid)
    r_session.red.roster.pop(TF2Class.PYRO)  # keep Pyro open on RED too (move Tadpole 4 to BLU Pyro? Keep 4 on BLU Pyro!)
    r_session.blu.roster[TF2Class.PYRO] = r_session.players[4]
    r_red = r_session.red.captain_id
    assert r_red is not None
    r_session.active_team_name = "RED"
    r_session.draft_picks_made = 2  # RED's turn in snake
    r_session.phase = PugPhase.DRAFT_PLAYER_PICK

    assert set(r_session.red.open_classes()) == {
        TF2Class.SCOUT,
        TF2Class.PYRO,
        TF2Class.HEAVY,
    }
    # Player 10 is banned from Scout & Pyro (both played by Tadpoles) -> only Heavy is eligible!
    r_session.draft_player(r_red, 10)
    assert r_session.red.class_of(10) == TF2Class.HEAVY
    assert "RED" not in r_session.pending_class_picks

    # Player 11 is banned from Scout & Pyro, and only Scout & Pyro remain open on RED ->
    # fallback unlocks both open classes, so player 11 still gets a class choice (not auto-assigned)
    r_session.active_team_name = "RED"
    r_session.draft_picks_made = 1  # RED's turn
    r_session.phase = PugPhase.DRAFT_PLAYER_PICK
    r_session.draft_player(r_red, 11)
    assert r_session.pending_class_picks.get("RED") == 11
    allowed, used_fallback = r_session.eligible_classes_for(
        r_session.players[11], r_session.red
    )
    assert used_fallback is True
    assert set(allowed) == {TF2Class.SCOUT, TF2Class.PYRO}


def test_non_tadpole_forced_onto_demo_or_sniper_to_protect_remaining_tadpoles() -> None:
    # 9v9 Unrestricted with 2 Tadpoles (17, 18) left at the end of the draft
    session = PugSession(team_size=9)
    players = _make_players(
        18,
        overrides={
            17: {"is_tadpole": True},
            18: {"is_tadpole": True},
        },
    )
    _advance_to_mode_vote(session, players)
    session.finalize_mode_vote()  # UNRESTRICTED
    session.volunteer_captain(1)
    session.volunteer_captain(2)
    session.pick_captain_class(1, TF2Class.SCOUT)
    session.pick_captain_class(2, TF2Class.SCOUT)

    # Fill BLU with 6 classes (leaving Demo, Sniper, Medic open) and RED with 7 classes
    for cls, uid in [
        (TF2Class.SOLDIER, 3),
        (TF2Class.PYRO, 4),
        (TF2Class.HEAVY, 5),
        (TF2Class.ENGINEER, 6),
        (TF2Class.SPY, 7),
    ]:
        session.blu.roster[cls] = session.players[uid]
        session.unpicked_ids.remove(uid)
    for cls, uid in [
        (TF2Class.SOLDIER, 8),
        (TF2Class.PYRO, 9),
        (TF2Class.DEMOMAN, 10),
        (TF2Class.HEAVY, 11),
        (TF2Class.ENGINEER, 12),
        (TF2Class.SNIPER, 13),
    ]:
        session.red.roster[cls] = session.players[uid]
        session.unpicked_ids.remove(uid)

    # Remaining unpicked: 14 (non-Tad), 15 (non-Tad), 16 (non-Tad), 17 (Tad), 18 (Tad)
    # Remove 14 so only 15, 16 (non-Tadpoles) and 17, 18 (Tadpoles) remain,
    # and place 14 on RED (8/9 on RED, leaving 1 slot on RED and 3 slots on BLU).
    session.red.roster[TF2Class.SPY] = session.players[14]
    session.unpicked_ids.remove(14)

    # BLU has 3 open classes: Demo, Sniper, Medic (slots_after = 2 for next pick).
    # If 15 is drafted to BLU, unpicked_non_tadpoles = 1 (player 16) -> min_future_tadpoles = 1.
    # open_non_restricted = [Medic] (len 1 <= 1) -> 15 MUST pick Demo or Sniper!
    allowed, used_fallback = session.eligible_classes_for(session.players[15], session.blu)
    assert used_fallback is False
    assert set(allowed) == {TF2Class.DEMOMAN, TF2Class.SNIPER}

    # Simulate 15 picking Demoman on BLU -> BLU now has [Sniper, Medic] open (slots_after = 1).
    session.blu.roster[TF2Class.DEMOMAN] = session.players[15]
    session.unpicked_ids.remove(15)

    # Now 16 is the ONLY non-Tadpole left (unpicked_non_tadpoles = 0 when 16 is picking).
    # For 16 on BLU: slots_after = 1, min_future_tadpoles = 1, open_non_restricted = [Medic] (len 1 <= 1)
    # -> 16 is forced onto Sniper!
    allowed_16, _ = session.eligible_classes_for(session.players[16], session.blu)
    assert allowed_16 == [TF2Class.SNIPER]

    # Draft 16 onto BLU -> because only Sniper is eligible, 16 is auto-assigned Sniper,
    # leaving Medic open for the remaining Tadpole!
    session.active_team_name = "BLU"
    session.draft_picks_made = 12  # pick_index 12 -> BLU in snake
    session.phase = PugPhase.DRAFT_PLAYER_PICK
    blu_cap = session.blu.captain_id
    assert blu_cap is not None
    session.draft_player(blu_cap, 16)
    assert session.blu.class_of(16) == TF2Class.SNIPER
    assert session.blu.open_classes() == [TF2Class.MEDIC]

    # When allow_tadpole_demo_sniper is True, non-Tadpoles are NOT forced onto Sniper
    session.allow_tadpole_demo_sniper = True
    session.blu.roster.pop(TF2Class.SNIPER)
    allowed_override, _ = session.eligible_classes_for(session.players[16], session.blu)
    assert set(allowed_override) == {TF2Class.SNIPER, TF2Class.MEDIC}


def test_deferred_ready_up_holds_full_queue_until_released() -> None:
    session = PugSession(team_size=2, defer_ready_up=True)
    for uid in range(1, 5):
        phase = session.add_player(Player(uid, f"P{uid}"))
        assert phase == PugPhase.QUEUE

    assert session.phase == PugPhase.QUEUE
    assert session.is_queue_waiting is True

    # Extra player still rejected once full
    with pytest.raises(PugError, match="already full"):
        session.add_player(Player(5, "P5"))

    # Leaving while full works and clears waiting flag
    session.remove_player(4)
    assert session.is_queue_waiting is False

    # Re-filling holds again in QUEUE
    assert session.add_player(Player(5, "P5")) == PugPhase.QUEUE
    assert session.is_queue_waiting is True

    # Releasing the hold on a full queue transitions immediately to READY_UP
    assert session.release_queue_hold() == PugPhase.READY_UP
    assert session.defer_ready_up is False
    assert session.is_queue_waiting is False
    assert session.ready_ids == set()


def test_release_queue_hold_on_partial_queue_stays_in_queue() -> None:
    session = PugSession(team_size=2, defer_ready_up=True)
    session.add_player(Player(1, "P1"))
    assert session.is_queue_waiting is False

    assert session.release_queue_hold() == PugPhase.QUEUE
    assert session.defer_ready_up is False
    assert len(session.players) == 1


@pytest.mark.parametrize(
    "tadpole_count,expected_mode",
    [
        (0, PugMode.UNRESTRICTED),
        (1, PugMode.RESTRICTED),
        (4, PugMode.RESTRICTED),
        (5, PugMode.UNRESTRICTED),
        (6, PugMode.UNRESTRICTED),
    ],
)
def test_auto_mode_selection_skips_mode_vote_by_default(
    tadpole_count: int, expected_mode: PugMode
) -> None:
    session = PugSession(team_size=4)
    assert session.mode_vote_enabled is False
    overrides = {uid: {"is_tadpole": True} for uid in range(1, tadpole_count + 1)}
    players = _make_players(8, overrides=overrides)
    for p in players:
        session.add_player(p)
    assert session.phase == PugPhase.READY_UP

    for p in players:
        session.mark_ready(p.user_id)

    assert session.phase == PugPhase.CAPTAIN_VOLUNTEER
    assert session.mode == expected_mode


def test_auto_mode_respects_custom_restricted_max_tadpoles() -> None:
    session = PugSession(team_size=3, restricted_max_tadpoles=2)
    players = _make_players(
        6, overrides={1: {"is_tadpole": True}, 2: {"is_tadpole": True}, 3: {"is_tadpole": True}}
    )
    for p in players:
        session.add_player(p)
    for p in players:
        session.mark_ready(p.user_id)

    assert session.phase == PugPhase.CAPTAIN_VOLUNTEER
    assert session.mode == PugMode.UNRESTRICTED


def test_captain_banned_cannot_volunteer_or_be_randomly_picked() -> None:
    # 1, 2 = Captain Banned (even if Experienced), 3, 4 = eligible non-Tadpoles
    session = PugSession(team_size=2)
    players = _make_players(
        4,
        overrides={
            1: {"is_experienced": True, "is_captain_banned": True},
            2: {"is_captain_banned": True},
        },
    )
    for p in players:
        session.add_player(p)
    for p in players:
        session.mark_ready(p.user_id)
    assert session.phase == PugPhase.CAPTAIN_VOLUNTEER

    # Captain-banned players cannot volunteer
    with pytest.raises(PugError, match="banned from captaining"):
        session.volunteer_captain(1)
    with pytest.raises(PugError, match="banned from captaining"):
        session.volunteer_captain(2)

    # Random fallback MUST choose eligible players (3 & 4), never captain-banned (1 & 2)
    blu_cap, red_cap = session.finalize_captains(rng=random.Random(123))
    assert {blu_cap.user_id, red_cap.user_id} == {3, 4}


def test_captain_fallback_prefers_tadpoles_over_captain_banned_and_survives_all_banned() -> None:
    # 1, 2 = Captain Banned non-Tadpoles; 3, 4 = Tadpoles -> pick Tadpoles over Captain Banned
    session = PugSession(team_size=2)
    players = _make_players(
        4,
        overrides={
            1: {"is_captain_banned": True},
            2: {"is_captain_banned": True},
            3: {"is_tadpole": True},
            4: {"is_tadpole": True},
        },
    )
    for p in players:
        session.add_player(p)
    for p in players:
        session.mark_ready(p.user_id)

    blu_cap, red_cap = session.finalize_captains(rng=random.Random(7))
    assert {blu_cap.user_id, red_cap.user_id} == {3, 4}

    # Edge case: all 4 players are Captain Banned -> still assigns 2 captains cleanly without crashing
    all_banned = PugSession(team_size=2)
    banned_players = _make_players(
        4,
        overrides={
            1: {"is_captain_banned": True},
            2: {"is_captain_banned": True},
            3: {"is_tadpole": True, "is_captain_banned": True},
            4: {"is_tadpole": True, "is_captain_banned": True},
        },
    )
    for p in banned_players:
        all_banned.add_player(p)
    for p in banned_players:
        all_banned.mark_ready(p.user_id)

    b_cap, r_cap = all_banned.finalize_captains(rng=random.Random(7))
    assert {b_cap.user_id, r_cap.user_id} == {1, 2}


def test_sync_player_removes_newly_captain_banned_volunteer() -> None:
    session = PugSession(team_size=2)
    players = _make_players(4)
    for p in players:
        session.add_player(p)
    for p in players:
        session.mark_ready(p.user_id)

    session.volunteer_captain(1)
    assert session.captain_volunteers == [1]

    # Admin assigns Captain Banned role mid-volunteer phase
    assert session.sync_player(Player(1, "Player1", is_captain_banned=True)) is True
    assert session.captain_volunteers == []

    blu_cap, red_cap = session.finalize_captains(rng=random.Random(0))
    assert 1 not in {blu_cap.user_id, red_cap.user_id}


def test_auto_ready_from_join_and_ready_with_expiry_and_no_self_extend() -> None:
    session = PugSession(team_size=2, auto_ready_timeout=300)
    players = _make_players(6)

    # Players 1 & 2 join early (valid until t=400)
    session.add_player(players[0], now=100.0)
    session.add_player(players[1], now=100.0)
    # Players 3 & 4 join later (valid until t=750 and t=760) -> triggers READY_UP at t=460
    session.add_player(players[2], now=450.0)
    phase = session.add_player(players[3], now=460.0)

    assert phase == PugPhase.READY_UP
    assert session.ready_ids == {3, 4}
    assert session.auto_ready_ids == {3, 4}
    assert set(session.auto_ready_until.keys()) == {3, 4}

    # Player 1 manually clicks Ready at t=470 -> valid until t=770
    assert session.mark_ready(1, now=470.0) == PugPhase.READY_UP
    assert session.ready_ids == {1, 3, 4}
    assert session.auto_ready_ids == {3, 4}
    assert session.auto_ready_until[1] == 770.0

    # Player 2 times out -> dropped; 1, 3, 4 stay queued with original deadlines (no self-extend!)
    dropped = session.resolve_ready_timeout()
    assert [p.user_id for p in dropped] == [2]
    assert session.phase == PugPhase.QUEUE
    assert session.ready_ids == set()
    assert session.auto_ready_ids == set()
    assert session.auto_ready_until == {1: 770.0, 3: 750.0, 4: 760.0}

    # Player 5 joins at t=755 -> Player 3 expired (750 <= 755), while 1, 4, 5 auto-ready!
    phase2 = session.add_player(players[4], now=755.0)
    assert phase2 == PugPhase.READY_UP
    assert session.ready_ids == {1, 4, 5}
    assert session.auto_ready_ids == {1, 4, 5}
    assert 3 not in session.ready_ids

    # Player 3 manually clicks Ready -> completes ready-up and clears auto-ready memory
    assert session.mark_ready(3, now=760.0) == PugPhase.CAPTAIN_VOLUNTEER
    assert session.auto_ready_until == {}
    assert session.auto_ready_ids == set()


def test_auto_ready_clears_on_leave_decline_and_sub() -> None:
    session = PugSession(team_size=2, auto_ready_timeout=300)
    players = _make_players(6)

    session.add_player(players[0], now=100.0)
    session.add_player(players[1], now=100.0)
    # Leaving queue clears auto-ready
    session.remove_player(1)
    assert 1 not in session.auto_ready_until

    # Re-add 1 without granting auto-ready, then fill queue at t=110
    session.add_player(players[0], now=110.0, grant_auto_ready=False)
    session.add_player(players[2], now=110.0)
    assert session.add_player(players[3], now=110.0) == PugPhase.READY_UP
    assert session.ready_ids == {2, 3, 4}
    assert session.auto_ready_ids == {2, 3, 4}

    # Subbing out an auto-readied player clears their grace & auto badge
    session.sub_player(2, players[4])
    assert 2 not in session.auto_ready_until
    assert 2 not in session.auto_ready_ids
    assert 5 not in session.auto_ready_until
    assert 5 not in session.auto_ready_ids

    # Auto-readied player 3 can still decline -> clears 3's grace while 4 keeps theirs
    removed = session.decline_ready(3)
    assert removed.user_id == 3
    assert session.phase == PugPhase.QUEUE
    assert 3 not in session.auto_ready_until
    assert 4 in session.auto_ready_until


def test_auto_ready_all_players_within_window_skips_ready_up() -> None:
    session = PugSession(team_size=2, auto_ready_timeout=300)
    players = _make_players(4)

    for idx, p in enumerate(players[:3]):
        assert session.add_player(p, now=1000.0 + idx * 10) == PugPhase.QUEUE
    # 4th player joins within 5m -> all 4 auto-ready -> skips straight to CAPTAIN_VOLUNTEER
    assert session.add_player(players[3], now=1050.0) == PugPhase.CAPTAIN_VOLUNTEER
    assert session.auto_ready_until == {}
    assert session.auto_ready_ids == set()

    # Same with mode_vote_enabled=True -> skips straight to MODE_VOTE
    vote_session = PugSession(
        team_size=2, auto_ready_timeout=300, mode_vote_enabled=True
    )
    for idx, p in enumerate(players[:3]):
        vote_session.add_player(p, now=2000.0 + idx)
    assert vote_session.add_player(players[3], now=2010.0) == PugPhase.MODE_VOTE

