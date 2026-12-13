"""The drain estimate: one projection, priced through the grant's own authority.

The estimate is display state — no guard, budget, or dispatch decision reads it —
and these tests pin the three things a number beside a backlog must never get
wrong: its UNITS (the rate is seconds per character and `input_budget` owns the
wall invariant, so a restated raw-rate multiplication reddens the literal test),
its BOUNDS (the same identity collapse and the same clause builders as the
backlog, so `pending_events` is the figure the row quotes), and its HONESTY
(an unpriced lane says None instead of inventing a rate; an unknown wiki raises
by name instead of being swallowed).
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from httpx import AsyncClient

from backend.database import get_pool as real_get_pool
from backend.services import agent_service, curation_service, curator_calibration, memory_service

from .test_curator import _register

INTERNAL = "internal"
BASE = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


async def _set_wall(monkeypatch, wall: int) -> None:
    """Fix the run wall the estimate prices against.

    `run_wall_seconds` is the same function the pass runs on, and the estimate asks
    it rather than restating a ceiling, so pinning it here pins the grant.
    """
    monkeypatch.setattr(agent_service, "run_wall_seconds", lambda agent: wall)


async def _set_rate(monkeypatch, seconds_per_character: float) -> None:
    monkeypatch.setattr(curator_calibration, "price", lambda key: _rate(seconds_per_character))


async def _rate(seconds_per_character: float):
    return seconds_per_character, "seed"


async def _lane_with_events(client: AsyncClient, pool, uid, events: int, chars: int):
    """A curator whose watermark sits at BASE, with `events` fixed-length events
    after it, and the row read back.

    The events start one minute AFTER the watermark: a row standing exactly at the
    position's instant is behind the sharp cursor (its id loses to the COALESCE'd
    max), which is the backlog's own semantics, not a seeding accident.
    """
    curator = await agent_service.get_or_create_curator(uid)
    for i in range(events):
        await memory_service.push_event(
            uid,
            "heavi-chat",
            "user_message",
            "x" * chars,
            uid,
            f"sess-est-{i}",
            created_at=BASE + timedelta(minutes=i + 1),
        )
    await pool.execute(
        "UPDATE agents SET curated_through = $2, curated_through_event_id = NULL WHERE id = $1",
        UUID(curator["id"]),
        BASE,
    )
    return await agent_service.get_agent(uid, UUID(curator["id"]))


@pytest.mark.asyncio
async def test_a_zero_backlog_is_zero_minutes_not_an_estimate_failure(client, pool, monkeypatch):
    """The refused press is never an estimate failure: an empty feed reads zeros."""
    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    await pool.execute(
        "UPDATE agents SET curated_through = $2, curated_through_event_id = NULL WHERE id = $1",
        UUID(curator["id"]),
        BASE,
    )
    row = await agent_service.get_agent(uid, UUID(curator["id"]))
    await _set_wall(monkeypatch, 1410)
    await _set_rate(monkeypatch, 0.2)

    estimate = await curation_service.curator_drain_estimate(uid, row)

    assert estimate is not None
    assert estimate["pending_events"] == 0
    assert estimate["pending_characters"] == 0
    assert estimate["estimated_minutes"] == 0
    assert estimate["window_events"] == 0
    assert estimate["window_characters"] == 0
    assert estimate["passes_in_window"] == 0


@pytest.mark.asyncio
async def test_the_units_are_the_grants_own(client, pool, monkeypatch):
    """The literal: 10 events x 4000 chars, priced at a known rate and wall.

    The constants the literal was computed from, all three of them:
      wall = 1410 s (pinned above; `RUN_COMMIT_RESERVE_SECONDS` is 30),
      rate = 0.2 s/char (pinned above; `curator_calibration.price` answers
      SECONDS PER CHARACTER — the parameter `input_budget` names
      `seconds_per_character`),
      grant = int((1410 - 30) / 0.2) = 6900 chars, below the 8192 deployment
      ceiling so the clamp does not bind.
    40000 chars / 6900 = ceil -> 6 passes; 6 * 1410 / 60 = 141 minutes.
    If the estimate ever multiplied by the raw rate instead of inverting the
    grant, this is the test that goes red.
    """
    key, uid = await _register(client)
    row = await _lane_with_events(client, pool, uid, events=10, chars=4000)
    await _set_wall(monkeypatch, 1410)
    await _set_rate(monkeypatch, 0.2)

    estimate = await curation_service.curator_drain_estimate(uid, row)

    assert estimate["window_characters"] == 40000
    assert estimate["pending_characters"] == 40000
    assert estimate["passes_in_window"] == 6
    assert estimate["minutes_per_window"] == 141
    assert estimate["estimated_minutes"] == 141
    assert estimate["rate_source"] == "seed"


@pytest.mark.asyncio
async def test_the_window_is_really_72_hours(client, pool, monkeypatch):
    """An event at 90 h is outside the window but inside the backlog.

    This pins the `window_end` bound: a half-implemented window silently
    under-forecasts the backlog, and `estimated_minutes` still has to count the
    far event because the backlog is what the drain reads.
    """
    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    for i, at in enumerate((BASE + timedelta(hours=24), BASE + timedelta(hours=90))):
        await memory_service.push_event(
            uid, "heavi-chat", "user_message", "x" * 100, uid, f"sess-win-{i}", created_at=at
        )
    await pool.execute(
        "UPDATE agents SET curated_through = $2, curated_through_event_id = NULL WHERE id = $1",
        UUID(curator["id"]),
        BASE,
    )
    row = await agent_service.get_agent(uid, UUID(curator["id"]))
    await _set_wall(monkeypatch, 1410)
    await _set_rate(monkeypatch, 0.2)

    estimate = await curation_service.curator_drain_estimate(uid, row)

    assert estimate["window_hours"] == 72
    assert estimate["window_end"] == BASE + timedelta(hours=72)
    assert estimate["window_events"] == 1
    assert estimate["pending_events"] == 2
    assert estimate["estimated_minutes"] > 0


@pytest.mark.asyncio
async def test_both_bounds_are_in_the_one_statement(client, pool, monkeypatch):
    """One query carries the position predicate and the window predicate.

    Two scans of an unbounded feed would double what the readout adds to the
    shared DB, so the estimate is ONE statement: the backlog's lower bound (the
    row's live position) and the window's upper edge, both as parameters.
    """
    key, uid = await _register(client)
    row = await _lane_with_events(client, pool, uid, events=2, chars=50)
    await _set_wall(monkeypatch, 1410)
    await _set_rate(monkeypatch, 0.2)

    real_pool = await real_get_pool()
    captured: list[tuple[str, tuple]] = []

    class RecordingPool:
        async def fetchrow(self, sql, *args):
            captured.append((sql, args))
            return await real_pool.fetchrow(sql, *args)

    monkeypatch.setattr(curation_service, "get_pool", lambda: RecordingPool())

    await curation_service.curator_drain_estimate(uid, row)

    assert len(captured) == 1, "the estimate is not one statement"
    sql, args = captured[0]
    # The backlog's lower bound: the watermark, as the instant cursor the backlog uses.
    assert BASE in args, "the position predicate is missing from the statement"
    # The window's upper edge: position + 72 h, in the same statement.
    assert BASE + timedelta(hours=72) in args, "the window predicate is missing"
    assert "created_at < $" in sql


@pytest.mark.asyncio
async def test_a_shared_event_counts_once_and_matches_the_backlog(client, pool, monkeypatch):
    """The estimate's pending figure IS the backlog's distinct figure.

    One identity group carried by three copies counts once — the same collapse the
    backlog runs — so the minutes quote is attached to the number the user was
    shown, never to a second oracle.
    """
    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    # Three copies of ONE event: the identity is (session_id, event_type,
    # created_at, content hash), so copies sharing all four are one group no
    # matter which folder feeds carry them — and the group counts once.
    for i in range(3):
        await memory_service.push_event(
            uid,
            "heavi-chat",
            "user_message",
            "x" * 100,
            uid,
            "sess-shared",
            created_at=BASE + timedelta(minutes=1),
        )
    await pool.execute(
        "UPDATE agents SET curated_through = $2, curated_through_event_id = NULL WHERE id = $1",
        UUID(curator["id"]),
        BASE,
    )
    row = await agent_service.get_agent(uid, UUID(curator["id"]))
    await _set_wall(monkeypatch, 1410)
    await _set_rate(monkeypatch, 0.2)

    backlog = await curation_service.curator_event_backlog(
        uid, INTERNAL, curation_service.readout_position_of(row)
    )
    estimate = await curation_service.curator_drain_estimate(uid, row)

    assert backlog["distinct_events"] == 1
    assert estimate["pending_events"] == backlog["distinct_events"]
    assert estimate["pending_characters"] == 100


@pytest.mark.asyncio
async def test_a_lane_with_an_open_drain_is_priced_over_its_whole_range(client, pool, monkeypatch):
    """The drain edge, not the watermark, is the range a press resumes.

    Events behind the watermark are read by nothing but the drain, so an estimate
    measured from the watermark would promise a throughput the press cannot see.
    """
    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    drain_at = BASE - timedelta(days=30)
    for i in range(3):
        await memory_service.push_event(
            uid,
            "heavi-chat",
            "user_message",
            "x" * 100,
            uid,
            f"sess-drain-{i}",
            created_at=drain_at + timedelta(hours=i + 1),
        )
    # The watermark sits PAST the events: the backlog at the watermark reads zero,
    # the drain edge reads all three.
    await pool.execute(
        "UPDATE agents SET curated_through = $2, curated_through_event_id = NULL,"
        " drain_through = $3, drain_cursor = '{}'::jsonb WHERE id = $1",
        UUID(curator["id"]),
        BASE + timedelta(days=1),
        drain_at,
    )
    row = await agent_service.get_agent(uid, UUID(curator["id"]))
    await _set_wall(monkeypatch, 1410)
    await _set_rate(monkeypatch, 0.2)

    estimate = await curation_service.curator_drain_estimate(uid, row)

    assert estimate["pending_events"] == 3
    assert estimate["window_start"] == drain_at


@pytest.mark.asyncio
async def test_an_unpriced_lane_answers_none_and_the_readout_says_so(client, pool, monkeypatch):
    """A lane whose wall cannot buy a pass says so instead of inventing a rate.

    The backlog still arrives with its own keys: one unknown lane must never blank
    the readout, because this is a display aid on a read endpoint.
    """
    key, uid = await _register(client)
    row = await _lane_with_events(client, pool, uid, events=1, chars=50)

    def no_wall(agent):
        raise ValueError("no run wall left for this agent")

    monkeypatch.setattr(agent_service, "run_wall_seconds", no_wall)

    estimate = await curation_service.curator_drain_estimate(uid, row)
    assert estimate is None

    readout = await curation_service.curator_readout(uid, row)
    assert readout["drain_estimate"] is None
    assert readout["distinct_events"] == 1
    assert {"distinct_events", "raw_rows", "distinct_sessions", "read_from", "draining"} <= set(
        readout
    )


@pytest.mark.asyncio
async def test_an_unknown_wiki_is_refused_by_name_not_swallowed(client, pool):
    """`_feed_conditions` raises for a wiki outside the two real feeds.

    The estimate does not catch it: the list route skips such rows BY NAME, and a
    fallback here would swallow the one error that says the row names no feed.
    """
    key, uid = await _register(client)
    row = await agent_service.get_or_create_curator(uid, wiki="team")

    with pytest.raises(ValueError):
        await curation_service.curator_drain_estimate(uid, row)
