"""The guarded close: a session lands only when Fusion names it AND it is quiet.

`test_fusion_session_close.py` pins the product's division of labor — the pusher
decides, the server stamps, and the server never closes a `fusion-task-*` row on
its own. STAS-550 narrows that decision for exactly one input and no other: a
list the pusher itself hands over, plus a quiet window on `last_event_at`. The
operator's 2026-12-06 decision is the reason for the second guard — the same id
space holds the sessions he converses with the CEO in (`fusion-Fusion-*`), and
a chat that went quiet in August is not a finished chat, so exact id naming and
the timing test are both required and neither is sufficient alone.

`backend/scripts/close_fusion_sessions.py` writes through the one existing site,
`session_service.upsert_session`, with `finished_at = last_event_at`. These tests
pin both guards in both failure directions, the whole-run failure on a missing
id, the named reason words, and the shape guard `test_session_close_ingestion.py`
cannot see: a second `finished_at` write site in `backend/scripts/`.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import asyncpg
import pytest

from backend.database import get_pool
from backend.scripts import close_fusion_sessions as script

from .conftest import unique_name

CWD = "/srv/fusion/worktrees/fn-1234"


def _cutoff(hours: int = 24) -> datetime:
    return datetime.now(UTC) - timedelta(hours=hours)


async def _owner() -> UUID:
    return UUID(
        str(
            await get_pool().fetchval(
                "INSERT INTO users (name, display_name) VALUES ($1, 'Fusion owner') RETURNING id",
                unique_name("fusion"),
            )
        )
    )


async def _session(
    owner: UUID,
    session_id: str,
    *,
    last_event_at: datetime,
    finished_at: datetime | None = None,
    deleted_at: datetime | None = None,
) -> None:
    await get_pool().execute(
        "INSERT INTO sessions (owner_user_id, created_by, session_id, agent_name, cwd, "
        "started_at, last_event_at, finished_at, deleted_at) "
        "VALUES ($1, $1, $2, 'fusion', $3, $4, $5, $6, $7)",
        owner,
        session_id,
        CWD,
        last_event_at - timedelta(hours=1),
        last_event_at,
        finished_at,
        deleted_at,
    )


async def _row(session_id: str) -> dict:
    row = await get_pool().fetchrow(
        "SELECT agent_name, cwd, created_by, end_user_id, session_folder_id, started_at, "
        "finished_at, last_event_at, deleted_at FROM sessions WHERE session_id = $1",
        session_id,
    )
    assert row is not None, "the seed must exist"
    return dict(row)


async def _run(session_ids: list[str], *, cutoff: datetime, apply: bool) -> int:
    return await script.close_fusion_sessions(
        pool=get_pool(), session_ids=session_ids, cutoff=cutoff, apply=apply
    )


@pytest.mark.asyncio
async def test_a_listed_quiet_session_closes_at_its_own_last_event(_db_pool, capsys):
    """The close stamps the row's own last word, never now(), and invents no
    filing: every other column is byte-identical after the write."""
    owner = await _owner()
    last_event = datetime.now(UTC) - timedelta(hours=48)
    sid = script.TASK_SESSION_PREFIX + "STAS-505"
    await _session(owner, sid, last_event_at=last_event)
    before = await _row(sid)

    closed = await _run([sid], cutoff=_cutoff(), apply=True)

    assert closed == 1
    after = await _row(sid)
    assert after["finished_at"] == last_event
    assert datetime.now(UTC) - after["finished_at"] > timedelta(hours=1), "the close is not now()"
    for column in (
        "agent_name",
        "cwd",
        "created_by",
        "end_user_id",
        "session_folder_id",
        "started_at",
        "last_event_at",
        "deleted_at",
    ):
        assert after[column] == before[column], column
    # Seeded NULL on purpose: a close invents no filing of its own.
    assert before["end_user_id"] is None
    assert before["session_folder_id"] is None


@pytest.mark.asyncio
async def test_the_close_invents_no_transcript_event(_db_pool):
    """A `session_end` event would feed the curator feed, the backlog, and the
    wiki. This close is a row, not a story: no event row exists after it."""
    owner = await _owner()
    sid = script.TASK_SESSION_PREFIX + "STAS-506"
    await _session(owner, sid, last_event_at=datetime.now(UTC) - timedelta(hours=48))

    assert await _run([sid], cutoff=_cutoff(), apply=True) == 1

    count = await get_pool().fetchval(
        "SELECT count(*) FROM history_events WHERE session_id = $1", sid
    )
    assert count == 0


@pytest.mark.asyncio
async def test_a_session_with_a_recent_event_is_refused_naming_not_quiet(_db_pool, capsys):
    """The fresh event refuses the run by name, and the same row closes under a
    wider window — which is what proves the window is the knob, not a constant."""
    owner = await _owner()
    last_event = datetime.now(UTC) - timedelta(hours=3)
    sid = script.TASK_SESSION_PREFIX + "RUFU-803"
    await _session(owner, sid, last_event_at=last_event)

    refused = await _run([sid], cutoff=_cutoff(24), apply=True)

    assert refused == 0
    assert "not-quiet" in capsys.readouterr().out
    assert (await _row(sid))["finished_at"] is None

    closed = await _run([sid], cutoff=_cutoff(1), apply=True)

    assert closed == 1
    assert (await _row(sid))["finished_at"] == last_event


@pytest.mark.asyncio
async def test_a_session_absent_from_the_list_is_never_touched(_db_pool):
    """Condition one in its pure form: two equally quiet sessions, one named,
    and only the named one closes."""
    owner = await _owner()
    named = script.TASK_SESSION_PREFIX + "STAS-505"
    stranger = script.TASK_SESSION_PREFIX + "STAS-999"
    last_event = datetime.now(UTC) - timedelta(hours=48)
    await _session(owner, named, last_event_at=last_event)
    await _session(owner, stranger, last_event_at=last_event)

    assert await _run([named], cutoff=_cutoff(), apply=True) == 1

    assert (await _row(named))["finished_at"] == last_event
    assert (await _row(stranger))["finished_at"] is None


@pytest.mark.asyncio
async def test_a_listed_id_with_no_session_row_fails_the_run_and_writes_nothing(_db_pool, capsys):
    """The list is an instruction: an id with no row fails the whole run, names
    every missing id, and lands nothing — the known quiet row stays open."""
    owner = await _owner()
    known = script.TASK_SESSION_PREFIX + "STAS-505"
    await _session(owner, known, last_event_at=datetime.now(UTC) - timedelta(hours=48))

    with pytest.raises(SystemExit) as excinfo:
        await _run([known, script.TASK_SESSION_PREFIX + "GHOST-1"], cutoff=_cutoff(), apply=True)

    assert excinfo.value.code != 0
    out = capsys.readouterr().out
    assert "missing GHOST-1" in out
    assert "error missing_task_ids=1" in out
    assert (await _row(known))["finished_at"] is None


@pytest.mark.asyncio
async def test_a_second_run_closes_nothing(_db_pool, capsys):
    """Idempotence: the same list over the same rows reports `already-closed`
    on every line, closes 0, and the landed close does not move."""
    owner = await _owner()
    last_event = datetime.now(UTC) - timedelta(hours=48)
    sid = script.TASK_SESSION_PREFIX + "STAS-505"
    await _session(owner, sid, last_event_at=last_event)

    assert await _run([sid], cutoff=_cutoff(), apply=True) == 1
    landed = (await _row(sid))["finished_at"]
    capsys.readouterr()

    closed = await _run([sid], cutoff=_cutoff(), apply=True)

    assert closed == 0
    out = capsys.readouterr().out
    assert "already-closed" in out
    assert "closed=0" in out
    assert (await _row(sid))["finished_at"] == landed


@pytest.mark.asyncio
async def test_without_apply_nothing_is_written(_db_pool, capsys):
    """Plan-first: the plan prints what the apply would close and writes nothing."""
    owner = await _owner()
    sid = script.TASK_SESSION_PREFIX + "STAS-505"
    await _session(owner, sid, last_event_at=datetime.now(UTC) - timedelta(hours=48))

    assert await _run([sid], cutoff=_cutoff(), apply=False) == 0

    out = capsys.readouterr().out
    assert f"close {sid} finished_at=" in out
    assert "closable=1" in out and "closed=0" in out
    assert (await _row(sid))["finished_at"] is None


@pytest.mark.asyncio
async def test_the_other_fusion_families_are_unreachable(_db_pool):
    """Both halves of the structural claim: the chat and memory families survive
    a task-id list untouched, and a chat-shaped line fails the run rather than
    closing a conversation."""
    owner = await _owner()
    chat = "fusion-Fusion-c5a69b9f0d"
    memory = "fusion-mem:Fusion-c5a69b9f0d:memory.md:2d62c497b1"
    task = script.TASK_SESSION_PREFIX + "STAS-505"
    last_event = datetime.now(UTC) - timedelta(hours=720)  # months quiet
    await _session(owner, chat, last_event_at=last_event)
    await _session(owner, memory, last_event_at=last_event)
    await _session(owner, task, last_event_at=last_event)

    assert await _run([task], cutoff=_cutoff(), apply=True) == 1

    assert (await _row(task))["finished_at"] == last_event
    assert (await _row(chat))["finished_at"] is None
    assert (await _row(memory))["finished_at"] is None

    # A line can at best form `fusion-task-Fusion-c5a69b9f0d`, which is not a
    # row: the run fails, it does not reach the chat.
    with pytest.raises(SystemExit):
        await _run([script.session_id_for("Fusion-c5a69b9f0d")], cutoff=_cutoff(), apply=True)

    assert (await _row(chat))["finished_at"] is None


@pytest.mark.asyncio
async def test_an_illegal_id_line_is_refused_before_anything_runs(_db_pool, tmp_path):
    """One spelling of an id: a prefixed line, a colon line, and an empty file
    are each refused by name, and a rejected knob never reaches the database."""
    owner = await _owner()
    sid = script.TASK_SESSION_PREFIX + "STAS-505"
    last_event = datetime.now(UTC) - timedelta(hours=48)
    await _session(owner, sid, last_event_at=last_event)
    before = await _row(sid)

    with pytest.raises(ValueError, match="already carries"):
        script.session_id_for("fusion-task-STAS-1")
    with pytest.raises(ValueError, match=r"\[A-Za-z0-9._-\]"):
        script.session_id_for("STAS:1")

    blank = tmp_path / "blank.txt"
    blank.write_text("\n\n")
    with pytest.raises(ValueError, match="no task ids"):
        script.read_task_ids(blank)

    ids = tmp_path / "ids.txt"
    ids.write_text("STAS-505\n")
    with pytest.raises(SystemExit):
        script.build_parser().parse_args(["--task-ids-file", str(ids), "--settle-hours", "0"])

    assert await _row(sid) == before


@pytest.mark.asyncio
async def test_an_already_closed_or_undated_or_deleted_row_is_reported_not_written(
    _db_pool, capsys
):
    """The three remaining reason words, each proven the way its schema allows:
    `already-closed` and `deleted` on seeded rows, and `no-last-event-at` —
    unseedable because 0199 made the column NOT NULL — against the pure
    `verdict()` with a synthesized dict."""
    owner = await _owner()
    quiet = datetime.now(UTC) - timedelta(hours=48)

    closed_at = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)
    closed_sid = script.TASK_SESSION_PREFIX + "STAS-451"
    await _session(owner, closed_sid, last_event_at=quiet, finished_at=closed_at)

    deleted_sid = script.TASK_SESSION_PREFIX + "STAS-452"
    await _session(owner, deleted_sid, last_event_at=quiet, deleted_at=quiet)

    assert await _run([closed_sid, deleted_sid], cutoff=_cutoff(), apply=True) == 0

    out = capsys.readouterr().out
    assert "already-closed" in out
    assert "deleted" in out
    assert (await _row(closed_sid))["finished_at"] == closed_at
    assert (await _row(deleted_sid))["finished_at"] is None

    # Unseedability is the fact to prove, not to inherit: migration 0199 made
    # `last_event_at` NOT NULL and no later migration drops it, so an INSERT
    # carrying NULL dies at the constraint before the script is reached.
    with pytest.raises(asyncpg.exceptions.IntegrityConstraintViolationError):
        await get_pool().execute(
            "INSERT INTO sessions (owner_user_id, created_by, session_id, agent_name, "
            "started_at, last_event_at) VALUES ($1, $1, $2, 'fusion', now(), NULL)",
            owner,
            script.TASK_SESSION_PREFIX + "STAS-453",
        )

    assert script.verdict(
        {"deleted_at": None, "finished_at": None, "last_event_at": None}, cutoff=_cutoff()
    ) == ("no-last-event-at", "")


def test_the_script_writes_through_the_service_and_nothing_else():
    """The shape guard the ingestion suite cannot see: it walks only
    `services/` and `routers/`, so a second `finished_at` write site in
    `backend/scripts/` would be invisible to it. This file reads the script's
    source and holds the single-write-site invariant over it."""
    source = Path(script.__file__).read_text()

    assert "UPDATE" not in source
    assert not re.search(r"SET\s+finished_at", source, re.IGNORECASE)
    assert source.count("await session_service.upsert_session(") == 1
