"""Named, configurable agents — CRUD and the per-turn config a run needs.

An agent is a saved configuration: its model (a provider override), persona
(extra system prompt), run mode (chat vs scheduled), and channel bindings.
Every user has one auto-created default agent; chats and channels resolve to an
agent, whose config shapes the turn.

The four resolve functions below (`mark_run_failed`, `mark_run_skipped`,
`mark_run_succeeded`, `resolve_started_runs`) are the whole set of ways a run
state ends, and each one now requires a `RunAccount` so no resolve can happen
unmetered. The split that matters when reading these: `last_run_at`,
`last_run_outcome` and `last_run_error` are the lane's CURRENT state — one shared
slot per agent, read by the API and the watchdogs — while `agent_run_accounts`
is the cost history, one append-only row per dispatch. Nothing here reads
`last_run_*` as a cost record; `agent_run_accounts` is the only accounting reader.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from uuid import UUID

from fastapi import HTTPException

from ..config import settings
from ..database import get_pool
from . import agent_auth, agent_run_accounts
from .agent_run_accounts import RunAccount
from .curation_service import (
    Position,
    drain_derived_through,
    drain_parts_of,
    position_ahead,
    position_of,
    slot_instant,
)

logger = logging.getLogger(__name__)

_COLUMNS = (
    "id, user_id, name, model_provider, system_prompt, run_mode, "
    "schedule_cron, schedule_prompt, is_default, is_curator, slack_bound, "
    "telegram_bound, last_run_at, last_run_error, last_run_outcome, curated_through, "
    "curated_through_event_id, drain_through, drain_cursor, "
    "curator_wiki, curator_folder_id, model_id, credential_id, digest_provider, digest_model_id, "
    "turn_timeout_seconds, max_pass_input_chars, "
    "month_run_count, month_run_anchor, curation_cursor, created_at, "
    "chain_stop_guard, chain_stop_at"
)

# Two positions live on an agent row, and conflating them is the defect STAS-447
# removes. `curated_through` (+ its event half) is the INCREMENTAL watermark: what
# the nightly delta has consumed, and its advance is monotone, because that is what
# makes a deliberate ingest rewind (`memory_service._rewind_curated_through`) safe
# from being clobbered by a run that read before it. `drain_through` + `drain_cursor`
# is the BACKFILL's read position: where a history drain resumes, moved at every
# committed pass and read by the next dispatch. It is the only position a draining
# run reads or writes, and `drain_through IS NULL` means no drain is in flight.
# A drain may move backwards and forwards as its passes land, so it carries no
# monotone clamp; the watermark keeps its, and a backfill never touches it.


# The curator runs nightly, inside a quiet window (08:00–11:59 UTC = midnight–4am
# Pacific): users are asleep so the wiki isn't chasing live edits, and no deploys
# are restarting the worker mid-run (the cron tick is consumed up front, so a
# killed run is lost until the next night). Staggered per user within the window
# so sprite wakes don't all fire at once.
CURATOR_WINDOW_START_HOUR_UTC = 8
CURATOR_WINDOW_HOURS = 4


def next_run_at(agent: dict) -> str | None:
    """When this scheduled agent next fires, by the same rule the beat uses:
    the first cron tick after its last run. None when it isn't scheduled or
    its cron is unusable."""
    from croniter import croniter

    if agent.get("run_mode") != "scheduled" or not agent.get("schedule_cron"):
        return None
    base = agent.get("last_run_at") or datetime.now(UTC)
    try:
        return croniter(agent["schedule_cron"], base).get_next(datetime).isoformat()
    except (ValueError, KeyError):
        return None


def _staggered_nightly_cron(user_id: UUID) -> str:
    n = int.from_bytes(user_id.bytes, "big")
    hour = CURATOR_WINDOW_START_HOUR_UTC + (n // 60) % CURATOR_WINDOW_HOURS
    return f"{n % 60} {hour} * * *"


_VALID_PROVIDERS = {"anthropic", "openai", "openrouter", "local"}
_VALID_RUN_MODES = {"chat", "scheduled"}


def _row(row) -> dict:
    d = dict(row)
    d["id"] = str(d["id"])
    return d


def turn_ceiling_seconds(agent: dict) -> int:
    """Wall seconds one run of this agent may take: its own ceiling when it has
    one, the deployment's when it has not.

    This is the only place a row becomes a wall. The setting is read at call time
    rather than aliased at import, so one retuned number — by env or by a test's
    monkeypatch — reaches every reader of the ceiling."""
    ceiling = agent["turn_timeout_seconds"]
    if ceiling is None:
        return settings.AGENT_TURN_TIMEOUT_SECONDS
    return ceiling


# What has to still happen after the last batch of work returns: the checkpoint
# commit, the `push_event` publish that keeps the log entry and the checkpoint one
# event, and `mark_run_succeeded`. A wall at or above the worker's soft limit is a
# wall the worker beats, and `SoftTimeLimitExceeded` then lands OUTSIDE the
# coroutine, where no `except` can resolve the lane, refund a spent credit, or
# continue the chain — the founder lane measured exactly that on 2026-11-14
# (`agent run aborted before it resolved: SoftTimeLimitExceeded`).
RUN_COMMIT_RESERVE_SECONDS = 30


def run_wall_seconds(agent: dict) -> int:
    """Seconds a curator run may work before it must stop and commit what it holds.

    The run's own ceiling is not enough on its own: a ceiling at or above what the
    worker enforces is never reached, because the worker kills the task from outside
    the coroutine and the chore that marks the run failed, refunds its credit, and
    hands the unread backlog to the next pass never runs. So the wall is the earlier
    of the two ceilings, minus the reserve that the commit itself needs.

    The 2026-11-14 founder measurement sizes that reserve so far: a scoped pass
    checkpointed and published inside the 600 s ceiling it was given, and the worker
    won the 1500 s personal run instead — so 30 s is the starting figure, to be
    corrected from the per-pass `wall=` figure the drain run prints."""
    from ..celery_app import worker_turn_ceiling_seconds

    worker = worker_turn_ceiling_seconds()
    own = turn_ceiling_seconds(agent)
    wall = min(own, worker) - RUN_COMMIT_RESERVE_SECONDS
    if wall <= 0:
        raise ValueError(
            f"no run wall left for agent {agent['id']}: the earlier of its own ceiling "
            f"({own}s) and the worker's ({worker}s) does not exceed the "
            f"{RUN_COMMIT_RESERVE_SECONDS}s a commit needs. Either raise "
            "AGENT_TURN_TIMEOUT_SECONDS or lower the worker's task ceilings."
        )
    return wall


async def _curator_row(row) -> dict:
    """A curator payload: the row plus the ceiling its next run will honour.

    The ceiling is a scoped-lane property — only a run that dispatches through the
    scoped lane resolves one — so a payload for a lane that resolves none carries
    `None` rather than a number that lane will never read. The row's lane is
    decided by exactly the call the dispatcher makes, so the readout and the run
    cannot disagree. Derived in one place so an operator sees the number the next
    run uses rather than a second guess at it, and so only curator payloads carry
    it — a generic agent has no scheduled run for a ceiling to bound."""
    from . import scoped_curation_service

    curator = _row(row)
    # The client prints this number as the allowance already spent, so the payload
    # carries the count of runs that worked IN THE CURRENT PERIOD -- the same
    # reading the allowance gate compares against -- and not the raw column, whose
    # value belongs to the month its own anchor names. A lane that stopped being
    # charged (paused, or running on the customer's own endpoint) keeps that stale
    # value in the row, and a stale number printed as "this month" is a lie about
    # work nobody did.
    curator["month_run_count"] = month_runs_used(curator)
    workspace = await scoped_curation_service.workspace_for_agent(curator)
    if workspace is not None:
        curator["effective_turn_timeout_seconds"] = turn_ceiling_seconds(curator)
    else:
        curator["effective_turn_timeout_seconds"] = None
    return curator


async def list_agents(user_id: UUID) -> list[dict]:
    rows = await get_pool().fetch(
        f"SELECT {_COLUMNS} FROM agents WHERE user_id = $1 ORDER BY is_default DESC, created_at",
        user_id,
    )
    return [_row(r) for r in rows]


async def get_agent(user_id: UUID, agent_id: UUID) -> dict:
    row = await get_pool().fetchrow(
        f"SELECT {_COLUMNS} FROM agents WHERE id = $1 AND user_id = $2", agent_id, user_id
    )
    if row is None:
        raise HTTPException(status_code=404, detail="agent not found")
    return _row(row)


async def get_agent_by_id(agent_id: UUID) -> dict:
    """Unscoped fetch for internal tasks — the enqueuing router already
    authorized the caller."""
    row = await get_pool().fetchrow(f"SELECT {_COLUMNS} FROM agents WHERE id = $1", agent_id)
    if row is None:
        raise ValueError(f"agent {agent_id} not found")
    return _row(row)


async def get_or_create_default(user_id: UUID) -> dict:
    """The user's default agent, created on first use."""
    pool = get_pool()
    row = await pool.fetchrow(
        f"SELECT {_COLUMNS} FROM agents WHERE user_id = $1 AND is_default", user_id
    )
    if row is not None:
        return _row(row)
    row = await pool.fetchrow(
        f"""
        INSERT INTO agents (user_id, name, is_default)
        VALUES ($1, 'Stash Agent', true)
        ON CONFLICT (user_id) WHERE is_default DO NOTHING
        RETURNING {_COLUMNS}
        """,
        user_id,
    )
    if row is None:  # lost the race — read the winner.
        row = await pool.fetchrow(
            f"SELECT {_COLUMNS} FROM agents WHERE user_id = $1 AND is_default", user_id
        )
    return _row(row)


# How far back the first curation looks (the wiki bootstraps from this window).
CURATOR_BACKFILL_DAYS = 90


async def get_or_create_curator(user_id: UUID, wiki: str = "internal") -> dict:
    """The scope's reserved curator for one wiki, created on first use.

    `wiki` is "internal" (the scope's own Memory wiki) or "external" (the
    workspace's cross-user anonymized wiki). They are separate agents: separate
    schedules, watermarks and run histories, because they write to different
    places under opposite privacy rules.

    Scheduled nightly (staggered). Both the cron baseline (last_run_at) and the
    delta watermark (curated_through) seed to a bounded backfill point, so the
    first run is due immediately and bootstraps from real history. The seed is an
    instant with no event half, which is a whole position — everything at that
    instant is still ahead — so the id column needs no backfill."""
    pool = get_pool()
    row = await pool.fetchrow(
        f"SELECT {_COLUMNS} FROM agents "
        "WHERE user_id = $1 AND is_curator AND curator_wiki = $2 AND curator_folder_id IS NULL",
        user_id,
        wiki,
    )
    if row is not None:
        return await _curator_row(row)
    name = "Memory curator" if wiki == "internal" else "External wiki curator"
    row = await pool.fetchrow(
        f"""
        INSERT INTO agents (user_id, name, run_mode, schedule_cron, is_curator,
                            curator_wiki, last_run_at, curated_through)
        SELECT $1, $4, 'scheduled', $2, true, $5, backfill, backfill
        FROM (SELECT greatest((SELECT created_at FROM users WHERE id = $1),
                              now() - make_interval(days => $3)) AS backfill) seed
        ON CONFLICT (
            user_id, curator_wiki,
            COALESCE(curator_folder_id, '00000000-0000-0000-0000-000000000000'::uuid)
        ) WHERE is_curator DO NOTHING
        RETURNING {_COLUMNS}
        """,
        user_id,
        _staggered_nightly_cron(user_id),
        CURATOR_BACKFILL_DAYS,
        name,
        wiki,
    )
    if row is None:  # lost the race — read the winner.
        row = await pool.fetchrow(
            f"SELECT {_COLUMNS} FROM agents "
            "WHERE user_id = $1 AND is_curator AND curator_wiki = $2 AND curator_folder_id IS NULL",
            user_id,
            wiki,
        )
    return await _curator_row(row)


async def list_curators(user_id: UUID) -> list[dict]:
    """Every curator of this scope: the two provisioned ones and folder-scoped ones."""
    pool = get_pool()
    rows = await pool.fetch(
        f"SELECT {_COLUMNS} FROM agents WHERE user_id = $1 AND is_curator ORDER BY created_at",
        user_id,
    )
    return [await _curator_row(r) for r in rows]


async def create_folder_curator(
    user_id: UUID,
    folder_id: UUID,
    model_provider: str | None = None,
    model_id: str | None = None,
    credential_id: UUID | None = None,
    digest_provider: str | None = None,
    digest_model_id: str | None = None,
) -> dict:
    """A curator bound to one session folder: it reads that folder's feed and
    writes that folder's wiki.

    Idempotent like the workspace curators — the per-scope unique index absorbs
    the race. Its watermark seeds at the folder's first event; a folder with no
    events yet seeds NULL, which reads as "never curated" and bootstraps from
    whatever appears.

    With no model selection the curator stores NULL/NULL/NULL and resolves
    exactly like the workspace curator — the same resolver, the oldest connected
    credential, no folder-curator branch. An explicit selection is restricted to
    the local provider while folder scoping is dogfooded against a self-hosted
    endpoint, and may pin one of the user's endpoints by id.

    The project's wiki home is a file-tree folder (pages only hang off
    `folders`): the first curator a project gets opens it under the project's
    name and links it through session_folders.wiki_folder_id; every later one
    reuses it. Its id travels with the curator row so the run knows where to
    write.

    Folder curators sit on the internal wiki scope: the material they read is
    the owner's own project activity, and the external feed is restricted to
    end-user sessions by design."""
    pool = get_pool()
    folder = await pool.fetchrow(
        "SELECT name, wiki_folder_id FROM session_folders WHERE id = $1 AND owner_user_id = $2",
        folder_id,
        user_id,
    )
    if folder is None:
        raise HTTPException(status_code=404, detail="folder not found")
    if model_provider is not None and model_provider != "local":
        raise HTTPException(status_code=400, detail="folder curators run on the local provider")
    await _validate_pin(user_id, model_provider, model_id, credential_id)
    if digest_model_id is not None and digest_provider is None:
        raise HTTPException(status_code=400, detail="digest_model_id needs a digest_provider")
    if digest_provider is not None and digest_provider != "local":
        raise HTTPException(
            status_code=400, detail="folder curator digest models run on the local provider"
        )
    wiki_folder_id = folder["wiki_folder_id"]
    if wiki_folder_id is None:
        home = await pool.fetchrow(
            "INSERT INTO folders (owner_user_id, name, created_by) VALUES ($1, $2, $1) "
            "RETURNING id",
            user_id,
            folder["name"],
        )
        wiki_folder_id = home["id"]
        await pool.execute(
            "UPDATE session_folders SET wiki_folder_id = $2 WHERE id = $1",
            folder_id,
            home["id"],
        )
    row = await pool.fetchrow(
        f"""
        INSERT INTO agents (user_id, name, run_mode, schedule_cron, is_curator,
                            curator_wiki, curator_folder_id, model_provider, model_id,
                            credential_id, digest_provider, digest_model_id,
                            last_run_at, curated_through)
        SELECT $1, 'Wiki curator — ' || $4, 'scheduled', $2, true,
               'internal', $3, $5, $6,
               $7, $8, $9,
               now(),
               (SELECT min(he.created_at)
                FROM history_events he
                JOIN sessions s ON s.owner_user_id = he.owner_user_id
                               AND s.session_id = he.session_id
                WHERE s.owner_user_id = $1 AND s.session_folder_id = $3)
        ON CONFLICT (
            user_id, curator_wiki,
            COALESCE(curator_folder_id, '00000000-0000-0000-0000-000000000000'::uuid)
        ) WHERE is_curator DO NOTHING
        RETURNING {_COLUMNS}
        """,
        user_id,
        _staggered_nightly_cron(user_id),
        folder_id,
        folder["name"],
        model_provider,
        model_id,
        credential_id,
        digest_provider,
        digest_model_id,
    )
    if row is None:  # lost the race (or already existed) — read the winner.
        row = await pool.fetchrow(
            f"SELECT {_COLUMNS} FROM agents "
            "WHERE user_id = $1 AND is_curator AND curator_folder_id = $2",
            user_id,
            folder_id,
        )
    curator = await _curator_row(row)
    curator["wiki_folder_id"] = str(wiki_folder_id)
    return curator


async def disconnect_local_endpoint(user_id: UUID, credential_id: UUID) -> list[dict]:
    """Disconnect a local endpoint — unless one of the user's agents pins it.

    Deleting a pinned box would strand every run that points at it, so the
    referencing agents (id + name) are returned and NOTHING is deleted; the
    caller turns that list into a 409 that names them. An empty list means the
    endpoint is gone.
    """
    refs = await get_pool().fetch(
        "SELECT id, name FROM agents WHERE user_id = $1 AND credential_id = $2 ORDER BY name",
        user_id,
        credential_id,
    )
    if refs:
        return [{"id": str(r["id"]), "name": r["name"]} for r in refs]
    await agent_auth.delete_endpoint(user_id, credential_id)
    return []


async def get_curator_by_id(agent_id: UUID) -> dict | None:
    pool = get_pool()
    row = await pool.fetchrow(
        f"SELECT {_COLUMNS} FROM agents WHERE id = $1 AND is_curator", agent_id
    )
    return await _curator_row(row) if row else None


async def update_curator(
    agent_id: UUID,
    model_provider: str | None = ...,
    model_id: str | None = ...,
    credential_id: UUID | None = ...,
    schedule_cron: str | None = ...,
    curated_through: datetime | None = ...,
    digest_provider: str | None = ...,
    digest_model_id: str | None = ...,
    turn_timeout_seconds: int | None = ...,
) -> dict:
    """PATCH semantics: `...` means leave the field alone, None clears it."""
    fields: dict = {}
    if model_provider is not ...:
        if model_provider is not None and model_provider not in _VALID_PROVIDERS:
            raise HTTPException(status_code=400, detail=f"invalid model_provider: {model_provider}")
        fields["model_provider"] = model_provider
    if model_id is not ...:
        fields["model_id"] = model_id
    if credential_id is not ...:
        fields["credential_id"] = credential_id
    if digest_provider is not ...:
        if digest_provider is not None and digest_provider not in _VALID_PROVIDERS:
            raise HTTPException(
                status_code=400, detail=f"invalid digest_provider: {digest_provider}"
            )
        fields["digest_provider"] = digest_provider
    if digest_model_id is not ...:
        fields["digest_model_id"] = digest_model_id
    if turn_timeout_seconds is not ...:
        if turn_timeout_seconds is not None:
            _refuse_unreachable_ceiling(turn_timeout_seconds)
        # A stored ceiling is only honest on the lane that reads one. The answer is
        # the dispatcher's own predicate, not a re-derivation from the row's columns:
        # a value no run will ever read would make both the column and the readout
        # in Settings lie about what bounds this curator.
        from . import scoped_curation_service

        ceiling_row = await get_curator_by_id(agent_id) or _raise_missing(agent_id)
        if await scoped_curation_service.workspace_for_agent(ceiling_row) is None:
            raise HTTPException(
                status_code=400,
                detail=(
                    "this curator's lane resolves no run ceiling - a per-curator "
                    "ceiling would never be read, and its run is bounded by the "
                    "worker's own task limit"
                ),
            )
        fields["turn_timeout_seconds"] = turn_timeout_seconds
    touches_pin = any(k in fields for k in ("model_provider", "model_id", "credential_id"))
    wants_digest_check = (
        fields.get("digest_provider") is not None or fields.get("digest_model_id") is not None
    )
    if touches_pin or wants_digest_check:
        row = await get_curator_by_id(agent_id) or _raise_missing(agent_id)
        if touches_pin:
            # The create-time folder rule applies to PATCH too: an API that
            # could move a folder curator onto Claude after the fact would make
            # the create-time refusal decorative.
            if (
                row["curator_folder_id"] is not None
                and fields.get("model_provider") is not None
                and fields.get("model_provider") != "local"
            ):
                raise HTTPException(
                    status_code=400, detail="folder curators run on the local provider"
                )
            await _validate_pin(
                UUID(str(row["user_id"])),
                fields.get("model_provider", row["model_provider"]),
                fields.get("model_id", row["model_id"]),
                fields.get("credential_id", row["credential_id"]),
            )
        if wants_digest_check:
            # A digest model reads the raw feed before the curator's own model —
            # on the external curator that feed is end-user material, and a
            # second model on it is a second processor of customer data. Not this
            # knob's call to make silently. Folder curators keep the create-time
            # rule: the self-hosted endpoint only. Any curator may put its digest
            # on a key provider; no curator may pair that provider with a model
            # pick, because a model is the local provider's shape and the digest
            # turn would die mid-run in `resolve`.
            if row["curator_wiki"] == "external":
                raise HTTPException(
                    status_code=400,
                    detail="the external curator runs a single model (its feed is end-user material)",
                )
            effective_provider = fields.get("digest_provider", row["digest_provider"])
            if fields.get("digest_model_id") is not None and effective_provider is None:
                raise HTTPException(
                    status_code=400, detail="digest_model_id needs a digest_provider"
                )
            if (
                row["curator_folder_id"] is not None
                and effective_provider is not None
                and effective_provider != "local"
            ):
                raise HTTPException(
                    status_code=400,
                    detail="folder curator digest models run on the local provider",
                )
            # Both halves are read MERGED, so a pick already on the row counts
            # even when this write only touches the provider: that is what makes
            # a move from a local digest to a key provider have to shed the pick
            # in the same write, and what lets an older row be shed but never
            # re-tuned. The run-time ValueError stays as the belt for rows this
            # door never saw.
            effective_model = fields.get("digest_model_id", row["digest_model_id"])
            if (
                effective_model is not None
                and effective_provider is not None
                and effective_provider != "local"
            ):
                raise HTTPException(
                    status_code=400,
                    detail="digest_model_id only applies to the local provider",
                )
    if schedule_cron is not ...:
        if schedule_cron is None:
            # The runtime has no enabled column: a folder curator is idled by
            # clearing its schedule. A workspace curator without one silently
            # rots, so it must always carry a cadence.
            row = await get_curator_by_id(agent_id) or _raise_missing(agent_id)
            if row["curator_folder_id"] is None:
                raise HTTPException(
                    status_code=400, detail="workspace curators must keep a schedule"
                )
        elif not schedule_cron.strip():
            raise HTTPException(status_code=400, detail="invalid schedule_cron")
        fields["schedule_cron"] = schedule_cron
    if curated_through is not ...:
        # A watermark set from outside is a whole instant, so the event half goes
        # with it: a stale id would claim the new instant had only been half read,
        # and an instant cleared under a surviving id is the half position the
        # column's CHECK forbids.
        fields["curated_through"] = curated_through
        fields["curated_through_event_id"] = None
    if not fields:
        return await get_curator_by_id(agent_id) or _raise_missing(agent_id)
    sets = ", ".join(f"{k} = ${i + 2}" for i, k in enumerate(fields))
    pool = get_pool()
    row = await pool.fetchrow(
        f"UPDATE agents SET {sets} WHERE id = $1 AND is_curator RETURNING {_COLUMNS}",
        agent_id,
        *fields.values(),
    )
    if row is None:
        _raise_missing(agent_id)
    return await _curator_row(row)


def _refuse_unreachable_ceiling(seconds: int) -> None:
    """Refuse a ceiling this worker would beat, naming both numbers.

    The bound is read from the celery conf, so raising either worker ceiling moves
    it. A run the worker kills never reaches `mark_run_failed` or `refund_run`, so a
    curator given a ceiling that high would spend its credit, keep no result, and
    leave its lane reading 'started' forever."""
    from ..celery_app import worker_turn_ceiling_seconds

    ceiling = worker_turn_ceiling_seconds()
    if 1 <= seconds < ceiling:
        return
    raise HTTPException(
        status_code=400,
        detail=(
            f"turn_timeout_seconds must be between 1 and {ceiling - 1} seconds; "
            f"{seconds} is refused because the worker bounds a task at {ceiling} "
            "seconds. A ceiling that high is never reached: the worker kills the "
            "run, its curator credit stays spent, and the lane stays 'started'."
        ),
    )


def _raise_missing(agent_id: UUID):
    raise HTTPException(status_code=404, detail=f"curator {agent_id} not found")


async def delete_curator(agent_id: UUID) -> None:
    """Retire a curator. Folder-scoped ones only via the API; the workspace
    pair is permanent (their `is_curator` guard lives in the callers)."""
    pool = get_pool()
    await pool.execute("DELETE FROM agents WHERE id = $1 AND is_curator", agent_id)


async def rewind_folder_curator_for_sessions(
    owner_user_id: UUID, folder_id: UUID, session_row_ids: list[UUID]
) -> None:
    """Filing sessions into a curated project reopens the folder curator's
    position when the sessions carry events older than it. The curator's promise
    is that everything filed into its project gets read, and the ingest-side
    rewind (memory_service) cannot keep that promise: at ingest a session has
    no folder yet, and rewinding every folder curator for every event would
    hand any unrelated push a leash on every project's position."""
    pool = get_pool()
    oldest = await pool.fetchval(
        "SELECT min(he.created_at) FROM history_events he "
        "JOIN sessions s ON s.owner_user_id = he.owner_user_id AND s.session_id = he.session_id "
        "WHERE s.owner_user_id = $1 AND s.id = ANY($2::uuid[])",
        owner_user_id,
        session_row_ids,
    )
    if oldest is None:
        return
    target = oldest - timedelta(microseconds=1)
    args: list = [folder_id]
    rewind = position_ahead(args, Position(target), "curated_through", "curated_through_event_id")
    moved = await pool.fetch(
        "UPDATE agents a SET curated_through = $2, curated_through_event_id = NULL "
        "FROM (SELECT id, curated_through AS was FROM agents "
        "      WHERE curator_folder_id = $1 AND is_curator "
        f"      AND {rewind}) o "
        "WHERE a.id = o.id RETURNING a.id, o.was",
        *args,
    )
    for row in moved:
        logger.info(
            "folder curator %s watermark rewound: %s -> %s (sessions filed in "
            "carry events older than the watermark)",
            row["id"],
            row["was"],
            target,
        )


def _validate(model_provider, run_mode, schedule_cron) -> None:
    if model_provider is not None and model_provider not in _VALID_PROVIDERS:
        raise HTTPException(status_code=400, detail=f"invalid model_provider: {model_provider}")
    if run_mode not in _VALID_RUN_MODES:
        raise HTTPException(status_code=400, detail=f"invalid run_mode: {run_mode}")
    if run_mode == "scheduled" and not schedule_cron:
        raise HTTPException(status_code=400, detail="scheduled agents need a schedule_cron")


async def _validate_pin(
    user_id: UUID,
    model_provider: str | None,
    model_id: str | None,
    credential_id: UUID | None,
) -> None:
    """A pin must be coherent and must point at something the user owns.

    model_id and credential_id are selections *within* a provider, so an
    inherited row (no model_provider) cannot carry either — a dangling model
    name would silently decide nothing and a dangling endpoint id would read as
    an accidental inheritance change. And credential_id must be one of this
    user's local endpoint rows: a row whose pin cannot resolve would only fail
    at the next turn, when the cause is hardest to see. A pin is the local
    provider's shape — an agent moved to a key provider must shed the pin and
    its model pick in the same write, or the stale id would kill every later
    turn in resolve.
    """
    if model_provider is None and (model_id is not None or credential_id is not None):
        raise HTTPException(
            status_code=400,
            detail="model_id/credential_id require a model_provider; without one the agent inherits",
        )
    if credential_id is not None:
        if model_provider != "local":
            raise HTTPException(
                status_code=400,
                detail="credential_id pins a local endpoint; model_provider must be local",
            )
        if await agent_auth.get_local_endpoint(user_id, credential_id) is None:
            raise HTTPException(
                status_code=400, detail="credential_id is not one of your local endpoints"
            )
    if model_id is not None and model_provider != "local":
        raise HTTPException(status_code=400, detail="model_id only applies to the local provider")


async def create_agent(user_id: UUID, fields: dict) -> dict:
    run_mode = fields.get("run_mode", "chat")
    _validate(fields.get("model_provider"), run_mode, fields.get("schedule_cron"))
    row = await get_pool().fetchrow(
        f"""
        INSERT INTO agents (user_id, name, model_provider, system_prompt,
                            run_mode, schedule_cron, schedule_prompt, last_run_at)
        VALUES ($1, $2, $3, $4, $5, $6, $7,
                CASE WHEN $5 = 'scheduled' THEN now() ELSE NULL END)
        RETURNING {_COLUMNS}
        """,
        user_id,
        (fields.get("name") or "Agent").strip()[:80],
        fields.get("model_provider"),
        fields.get("system_prompt"),
        run_mode,
        fields.get("schedule_cron"),
        fields.get("schedule_prompt"),
    )
    return _row(row)


async def update_agent(user_id: UUID, agent_id: UUID, fields: dict) -> dict:
    current = await get_agent(user_id, agent_id)
    # The curator is a reserved system agent — its name, prompt, and staggered
    # cron are managed by Stash. The one user decision is whether the nightly
    # cloud run happens at all: run_mode 'scheduled' (on) or 'chat' (off, e.g.
    # when curating locally). Off keeps on-demand runs working.
    if current["is_curator"] and set(fields) - {"run_mode"}:
        raise HTTPException(
            status_code=400,
            detail="only run_mode can change on the Memory curator (its schedule on/off switch)",
        )
    merged = {**current, **fields}
    _validate(
        merged.get("model_provider"), merged.get("run_mode", "chat"), merged.get("schedule_cron")
    )

    async with get_pool().acquire() as conn, conn.transaction():
        # Channel bindings are unique per user; clear others in the same tx so
        # the partial unique index can't transiently see two bound agents.
        if merged.get("slack_bound"):
            await conn.execute(
                "UPDATE agents SET slack_bound = false WHERE user_id = $1 AND id <> $2",
                user_id,
                agent_id,
            )
        if merged.get("telegram_bound"):
            await conn.execute(
                "UPDATE agents SET telegram_bound = false WHERE user_id = $1 AND id <> $2",
                user_id,
                agent_id,
            )
        # Seed last_run_at when the agent first becomes scheduled, so the cron
        # has a baseline (a NULL baseline never becomes due).
        row = await conn.fetchrow(
            f"""
            UPDATE agents SET
                name = $3, model_provider = $4, system_prompt = $5, run_mode = $6,
                schedule_cron = $7, schedule_prompt = $8, slack_bound = $9, telegram_bound = $10,
                last_run_at = CASE
                    WHEN $6 = 'scheduled' AND last_run_at IS NULL THEN now()
                    WHEN $6 <> 'scheduled' THEN NULL
                    ELSE last_run_at END
            WHERE id = $1 AND user_id = $2
            RETURNING {_COLUMNS}
            """,
            agent_id,
            user_id,
            (merged.get("name") or "Agent").strip()[:80],
            merged.get("model_provider"),
            merged.get("system_prompt"),
            merged.get("run_mode", "chat"),
            merged.get("schedule_cron"),
            merged.get("schedule_prompt"),
            bool(merged.get("slack_bound")),
            bool(merged.get("telegram_bound")),
        )
    return _row(row)


async def delete_agent(user_id: UUID, agent_id: UUID) -> None:
    agent = await get_agent(user_id, agent_id)
    if agent["is_default"]:
        raise HTTPException(status_code=400, detail="cannot delete the default agent")
    if agent["is_curator"]:
        raise HTTPException(
            status_code=400, detail="cannot delete the Memory curator (turn it off instead)"
        )
    await get_pool().execute("DELETE FROM agents WHERE id = $1 AND user_id = $2", agent_id, user_id)


async def list_scheduled() -> list[dict]:
    """All scheduled agents due for the beat task's check. The curator runs the
    curation prompt (no schedule_prompt); other scheduled agents need one."""
    rows = await get_pool().fetch(
        f"SELECT {_COLUMNS} FROM agents "
        "WHERE run_mode = 'scheduled' AND schedule_cron IS NOT NULL "
        "AND (is_curator OR schedule_prompt IS NOT NULL)"
    )
    return [_row(r) for r in rows]


def month_runs_used(agent: dict) -> int:
    """Scheduled runs that WORKED in the current calendar month. An anchor from a
    prior month means the counter is stale; mark_run resets it on the next run.

    This is the ONLY reading of `month_run_count` a consumer may use: the two
    allowance gates, the stale-curator alert line, and the number the curator
    endpoints hand the client all come through here, because the raw column names
    the period its own anchor carries and a lane that stopped ticking — paused, or
    never charged again because it runs on the customer's endpoint — keeps that
    stale value. Printing the raw column would state last month's runs as this
    month's consumption, which is the misreading this card exists to remove.
    """
    anchor = agent.get("month_run_anchor")
    today = date.today()
    if anchor is None or (anchor.year, anchor.month) != (today.year, today.month):
        return 0
    return agent["month_run_count"]


def free_allowance_spent(agent: dict) -> bool:
    """The free curator allowance, as one predicate.

    Both places that may refuse a run for the allowance call this. Two spellings
    of the same gate — a `>=` cap comparison in the router, a comparison against
    the count `mark_run` had just returned in the beat — drifted apart for as
    long as both existed, and the beat's spelling could only be evaluated after
    it had already charged the run it was refusing. Reading `month_runs_used`
    keeps this synchronous and keeps its subject the runs that actually worked.

    The pro/enterprise exemption is deliberately NOT folded in here: it is a
    billing question, it needs an await, and each call site already has the
    `is_pro` answer at hand. The per-allowance is also per `agents` row, not per
    account, while `config` describes it as an account-level entitlement; this
    card does not widen that meaning.
    """
    return month_runs_used(agent) >= settings.FREE_CURATOR_RUNS_PER_MONTH


async def mark_run(agent_id: UUID, metered: bool = True) -> int:
    """Consume the cron tick and meter the run against the calendar month.
    Returns the run count within the current month (including this one).

    No gate reads that return value any more: the allowance is decided by
    `free_allowance_spent` BEFORE this call, so a tick that refuses never
    charges. The return is the worked count, for callers that want to log it.

    `metered=False` consumes the tick without touching the month counter, and it
    now carries two meanings, both of which are "the platform owes nothing for
    this tick": a run the PLATFORM initiates (the first-day curator and the
    catch-up chain, which must not eat the user's allowance), and a run the
    platform does not PAY for (a curator dialling the customer's own endpoint —
    `agent_auth.costs_platform_tokens`). Never set it by guessing or by
    recovering from a failure; it comes from the credential the run dials.

    Also clears last_run_error and stamps the outcome as started. Every path
    after this call must resolve the outcome as ran, failed, or skipped — except
    a dispatch that never acquired the agent's run lock: it owns nothing and
    writes nothing, and the run in flight resolves the row.

    This is also the ONE clearing point for the chain-stop guard columns
    (`chain_stop_guard`, `chain_stop_at`): a pass of this lane is starting here, so
    the reason a previous chain stopped stops being the current reason. Two
    consequences are deliberate. A drain press accepted at T keeps showing its old
    guard until the worker starts the pass — seconds, and not a state to paper over
    with a second clearing write. And a beat skip (`skipped_no_credential`,
    `skipped_credits`) reaches `mark_run_skipped`, never `mark_run`, so a lane that
    was never dispatched keeps showing the reason its chain stopped: the truth, not
    a stale badge. `resolve_started_runs` is a third non-clearing point, named there.
    """
    if not metered:
        return await get_pool().fetchval(
            """
            UPDATE agents SET
                last_run_at = now(),
                last_run_error = NULL,
                chain_stop_guard = NULL,
                chain_stop_at = NULL,
                last_run_outcome = 'started'
            WHERE id = $1
            RETURNING month_run_count
            """,
            agent_id,
        )
    return await get_pool().fetchval(
        """
        UPDATE agents SET
            last_run_at = now(),
            last_run_error = NULL,
            chain_stop_guard = NULL,
            chain_stop_at = NULL,
            last_run_outcome = 'started',
            month_run_count = CASE
                WHEN month_run_anchor = date_trunc('month', now())::date
                THEN month_run_count + 1 ELSE 1 END,
            month_run_anchor = date_trunc('month', now())::date
        WHERE id = $1
        RETURNING month_run_count
        """,
        agent_id,
    )


async def mark_run_failed(
    agent_id: UUID, error: str, metered: bool = True, *, cost: RunAccount
) -> None:
    """Stamp the failure where the API can surface it, and refund the month
    credit — an outage shouldn't eat the free allowance. An unmetered run
    (`metered=False`) never charged one, so it has nothing to refund. The tick
    itself stays consumed (last_run_at), so the beat won't re-fire the same
    window.

    `cost` is required, so a failure cannot be resolved without being metered; the
    account is written AFTER the outcome row above, which means an accounting bug
    never costs a failure its record. Its `reason` is the cause class the row cannot
    hold (`ceiling`, `stopped`, `error`) and its `cut` separates the wall cut from the
    operator stop, because the row's `last_run_error` names neither.
    """
    await get_pool().execute(
        """
        UPDATE agents SET
            last_run_error = left($2, 500),
            last_run_outcome = 'failed'
        WHERE id = $1
        """,
        agent_id,
        error,
    )
    if metered:
        await refund_run(agent_id)
    await agent_run_accounts.record(agent_id, "failed", cost)


async def refund_run(agent_id: UUID) -> None:
    """Refund a charged run only while its month counter still belongs to this month."""
    await get_pool().execute(
        "UPDATE agents SET month_run_count=GREATEST(0,month_run_count-1) "
        "WHERE id=$1 AND month_run_anchor=date_trunc('month',now())::date",
        agent_id,
    )


async def mark_run_skipped(agent_id: UUID, reason: str, *, cost: RunAccount) -> None:
    """Resolve a consumed tick that stopped at a designed scheduler gate, and own
    the WHOLE resolution of that tick.

    This is the single exit for a skip, so it stamps what `mark_run` used to
    stamp on the way in: the clock slot is consumed (`last_run_at`) so the next
    cron tick is not re-fired a minute later, the stale error is cleared, and the
    outcome is written. A caller must NOT also call `mark_run` for a tick that
    ends here — that charge was the defect this contract removes: a lane whose
    feed was permanently empty or whose allowance was spent kept buying ticks it
    never worked, and a skip refunded nothing back. A skip therefore charges no
    run, and the metered/unmetered question never reaches it.

    The outcome is stored as `skipped_{reason}`, and `agents_last_run_outcome`
    is a CHECK-constrained set (created in migration 0184, widened by 0211) — a
    new gate has to add its value there or the write is rejected.

    `last_run_error` stays NULL by design: a designed skip is not a failed run.
    That is what the stale-curator watchdog reads, which is why it names an
    allowance-stopped curator by its counter and not by an error string.

    `cost` is required for the same reason it is required everywhere: a tick that
    resolved at a gate still spent the seconds it took to decide, and the account
    written after the outcome row above is where those seconds live now. The gate
    word the account carries is stamped here from `reason` rather than handed in on
    the account, because this function already defines what a gate word becomes —
    `skipped_{reason}` — and a caller that restated it would be a second source for
    one fact. A site that named its own reason is refused rather than overwritten.
    """
    if cost.reason is not None:
        raise ValueError(
            f"mark_run_skipped takes its gate word from `reason`, not from the account: "
            f"got reason={reason!r} alongside cost.reason={cost.reason!r}"
        )
    await get_pool().execute(
        "UPDATE agents SET last_run_at = now(), last_run_error = NULL, "
        "last_run_outcome = $2 WHERE id = $1",
        agent_id,
        f"skipped_{reason}",
    )
    await agent_run_accounts.record(agent_id, "skipped", replace(cost, reason=reason))


async def mark_run_succeeded(agent_id: UUID, *, cost: RunAccount) -> None:
    """Resolve a run after execution and all post-run bookkeeping complete.

    `cost` is required, so a pass cannot finish unmetered. The account is filed
    AFTER the outcome row above, in the same order `curator_calibration` files its
    sample last: an accounting bug must never strand a run whose pages are already
    written by losing the record that it ran.
    """
    await get_pool().execute(
        "UPDATE agents SET last_run_outcome = 'ran' WHERE id = $1",
        agent_id,
    )
    await agent_run_accounts.record(agent_id, "ran", cost)


async def resolve_started_runs(agent_ids: list[UUID], error: str, *, metered: bool) -> list[dict]:
    """Close lanes that are still `started` as failures, in one statement, and
    return the ones this call flipped.

    Two rescuers face the same moment from outside the run — the escape guard in
    `tasks.agent_schedules` and the stranded-run sweep — and they share this one
    write. `started` is in the WHERE clause rather than in the caller's reasoning
    because the lane may have resolved itself between being noticed and being
    written: a run that recorded `ran`, a pre-STAS-317 row still carrying the
    `skipped_already_running` its contended dispatch used to write, an earlier
    failure, or a lane whose run died before `mark_run` ever stamped it. Rewriting any of those would report work
    that happened as an outage and hand back an allowance nobody spent, and it
    would erase the cause the founder's `last_run_error` needs.

    `metered` follows `mark_run_failed`: a run that charged the month credit is
    refunded, one that never charged it is not.

    Every lane this call actually flipped also files an estimated account row: the
    rescuer was never alive inside the run, so it holds no clock and can name only
    the outcome and the lane. `lane` is therefore the one thing this statement has
    to compute for itself, and it computes it with `agent_run_accounts.LANE_CASE`,
    the SQL spelling of `lane_of` — a row filed under the wrong lane would answer
    the weekly question wrongly and no caller could correct it after the fact. It
    takes no `cost` argument, which is why the rescuers' call sites did not move
    when the meter arrived: an estimate is not something a caller may assert, so
    this function is its only author.

    It deliberately clears nothing else: resolving `started` to `failed` is not a
    pass of that lane starting, so the chain-stop guard columns keep the reason the
    lane's chain last stopped (`mark_run` is the only clearing point).
    """
    rows = await get_pool().fetch(
        f"""
        UPDATE agents SET
            last_run_error = left($2, 500),
            last_run_outcome = 'failed',
            month_run_count = CASE WHEN $3
                THEN greatest(month_run_count - 1, 0) ELSE month_run_count END
        WHERE id = ANY($1::uuid[]) AND last_run_outcome = 'started'
        RETURNING id, name, {agent_run_accounts.LANE_CASE} AS lane
        """,
        agent_ids,
        error,
        metered,
    )
    flipped = [dict(row) for row in rows]
    for lane in flipped:
        await agent_run_accounts.record(
            lane["id"],
            "failed",
            RunAccount(
                lane=lane["lane"],
                reason="unresolved",
                # NULL, not the default false: a sweep cannot tell a wall cut from a
                # crash by looking at a row that stopped answering, and a `false` here
                # would file that ignorance as a measured fact.
                cut=None,
                estimated=True,
            ),
        )
    return flipped


async def record_chain_stop(agent_id: UUID, guard: str) -> None:
    """Stamp the guard token that stopped this lane's catch-up chain, with its time.

    This is the lane's CURRENT decision, not its cost history: one statement, no
    `RunAccount`, no `agent_run_accounts` row — that table is the cost meter and a
    guard stop is a decision, not a cost. The token vocabulary belongs to the INFO
    lines in `tasks.agent_schedules`; every caller records beside a line that already
    says the same thing, so the row never carries a token the log does not print.

    The single clearing point is `mark_run`: a pass of this lane starting clears both
    columns there. Do not add a second clearing write anywhere — `mark_run_skipped`
    and `resolve_started_runs` resolve a tick without a pass starting and
    deliberately leave these columns alone.
    """
    await get_pool().execute(
        "UPDATE agents SET chain_stop_guard = $2, chain_stop_at = now() WHERE id = $1",
        agent_id,
        guard,
    )


class CuratorWatermarkConflict(Exception):
    """The curator watermark moved between the position a run read and the
    advance it earned, so the completion is refused rather than allowed to write
    over the newer value. A plain monotonic GREATEST would silently accept an
    advance that swallows an ingest rewind (the founder's 2026-09-05 ~4,300-row
    skip) or, from the other direction, clobber an overlapping run — so the
    advance is a compare-and-set on the position the run actually read. The run
    that loses is recorded as a failure, never a silent success. Both attributes are positions: a conflict reporting the instant alone would describe a mid-tie position as its instant, which is not the position anybody read."""

    def __init__(self, agent_id: UUID, read: Position, stored: Position | None):
        self.agent_id = agent_id
        self.read = read
        self.stored = stored
        super().__init__(
            f"curator watermark conflict for agent {agent_id}: the run read "
            f"position {read} but the stored position is now {stored}; "
            f"the watermark moved under the run, so its advance was refused"
        )


async def advance_watermark(
    conn, agent_id: UUID, read: Position, through: Position, cursor: dict | None = None
) -> Position:
    """The one fenced forward write on the curator watermark — every writer that
    moves it ahead runs THIS statement, on the connection that commits it.

    Run it on your own transaction's `conn` (which is why it takes one rather than
    borrowing the pool): the fence holds the agent row locked from the moment the
    match is decided until that transaction commits, so a competing writer cannot
    move the marker inside the window between the fence and the commit of the curation
    it is stamping. It takes `read` — the position the run actually loaded, not what
    the row holds when it finishes writing: a run reading one position and writing
    against another would fence on the value it is trying to overwrite.

    The write lands only while the stored pair is still `read`. If anything moved it
    in the interim — an ingest rewind re-opening deliberately-re-read history, a
    concurrent reset to never, or an overlapping run pushing ahead — no row matches,
    the position is re-read to report where it actually stands, and the completion is
    refused loud as CuratorWatermarkConflict. Inside a match the write stays monotonic:
    a matched read whose proposal sits behind the stored position clamps rather than
    regressing, and that clamp is logged naming the curator and the retained position
    (a run's number vanishing in silence is what read as "completed curation
    discarded"). The only writers allowed to move the watermark backwards are the
    deliberate re-reads — the ingest rewind in memory_service and the folder/revoke
    resets — and this compare-and-set is precisely what makes them un-clobberable by a
    run that read before them.

    Both halves are written by the same statement, and the clamp compares them as one
    position: `position_ahead` is the SQL form of `Position.ahead`, so Python and the
    database cannot disagree about which of two positions is further along.
    `greatest` on the instant alone could not express the case this exists for — a
    mid-tie proposal inside an instant the column already consumed whole must clamp,
    while the same proposal next to a mid-tie stored position must advance.

    `cursor` travels with the write when a caller has one: the scoped lane checkpoints a
    run mid-document, so its watermark and the cursor that resumes the same instant are
    one fact and are written by one statement. Passing nothing leaves the cursor alone,
    which is what every other writer of the watermark wants.
    """
    args: list = [agent_id, read.at, read.event_id]
    clamp = position_ahead(args, through, "curated_through", "curated_through_event_id")
    cursor_write = "" if cursor is None else ", curation_cursor = $6::jsonb"
    row = await conn.fetchrow(
        "UPDATE agents SET "
        "curated_through = CASE WHEN " + clamp + " THEN curated_through ELSE $4::timestamptz END, "
        "curated_through_event_id = CASE WHEN " + clamp + " THEN curated_through_event_id "
        "ELSE $5::uuid END" + cursor_write + " "
        "WHERE id = $1 AND (curated_through, curated_through_event_id) "
        "IS NOT DISTINCT FROM ($2::timestamptz, $3::uuid) "
        "RETURNING curated_through, curated_through_event_id",
        *args,
        *([cursor] if cursor is not None else []),
    )
    if row is None:
        # No row matched: the position moved under the run (or the agent row is
        # gone). Re-read to report where it actually stands, then fail loud.
        current = await conn.fetchrow(
            "SELECT curated_through, curated_through_event_id FROM agents WHERE id = $1",
            agent_id,
        )
        raise CuratorWatermarkConflict(agent_id, read, position_of(current) if current else None)
    stored = position_of(row)
    if stored.ahead(through):
        logger.info(
            "curator %s watermark not moved: run proposed %s, stored position kept at %s "
            "(advance is monotonic; see advance_watermark)",
            agent_id,
            through,
            stored,
        )
    return stored


async def mark_curated(agent_id: UUID, read: Position, through: Position) -> Position:
    """Advance the curator's delta watermark — only after a successful run, so a
    failed run's window is re-covered next time. Returns the stored position.

    This is the completion write for the lanes whose commit sits outside the run's
    own transaction (the Memory and project-folder curators); a scoped workspace run
    calls `advance_watermark` on the transaction that publishes its writes instead.
    Both go through that one statement — the contract is one primitive, so no forward
    writer can hold a looser one (a bare UPDATE here clobbered ingest rewinds and
    overlapping runs until STAS-250)."""
    async with get_pool().acquire() as conn, conn.transaction():
        return await advance_watermark(conn, agent_id, read, through)


class CuratorDrainConflict(Exception):
    """The drain position moved between the pair a pass read and the pair it earned.

    The sibling of `CuratorWatermarkConflict` for the other position a curator owns: a
    history drain's resumable position. Refusing the write is the whole point — the run that
    loses the race would otherwise curate a slice a run that already committed it has
    read, and the drain would report progress it did not make.

    A planned drain names the part whose slot moved: the agent's column can stand
    anywhere among several slots' instants, so a message that stopped at the agent would
    make an operator hunt through the jsonb for the slot that refused them.
    """

    def __init__(
        self,
        agent_id: UUID,
        read_at: datetime | None,
        stored_at: datetime | None,
        part_id: str | None = None,
    ):
        self.agent_id = agent_id
        self.read_at = read_at
        self.stored_at = stored_at
        self.part_id = part_id
        subject = f"agent {agent_id}" if part_id is None else f"agent {agent_id} part {part_id}"
        super().__init__(
            f"curator drain conflict for {subject}: the pass read drain position "
            f"{read_at} but the stored drain position is now {stored_at}; the drain moved "
            "under the pass, so its advance was refused"
        )


async def advance_drain(
    conn,
    agent_id: UUID,
    read_at: datetime | None,
    read_cursor: dict,
    through: datetime,
    cursor: dict,
    *,
    part_id: str | None = None,
) -> None:
    """Move a history drain to where one committed pass read it — never the watermark.

    Run it on your own transaction's `conn`, exactly like `advance_watermark`, so the
    fence holds the agent row until the curation it is stamping commits. Two positions
    exist on this row and they never share a write: `curated_through` is the day-to-day
    delta watermark and is monotone by contract, while `drain_through` + `drain_cursor`
    is the backfill's resumable position and STARTS behind that watermark, which is why it
    cannot travel on `advance_watermark` — the clamp that makes the watermark safe refuses
    every one of a drain's first passes (the measured symptom: `watermark not moved: run
    proposed … stored position kept at …`).

    There is no monotone clamp here on purpose — a drain moving backwards relative to the
    watermark is its whole job — so the safety is the fence: the pair the pass read, both
    halves, since a pass can stop inside one instant and an instant alone would let two
    overlapping passes each claim it. A pair that did not move is not a pass and is not
    written here; the caller's no-move rule covers that. A proposal strictly behind where
    the pair stands is not a pass either, it is a bug, and it raises.

    `part_id` names the slot a planned drain is being advanced under, and its default —
    "the drain's implicit single part" — is the shape every unplanned caller uses. The
    fence then reads and writes ONE slot: two parts of one drain commit in the same
    seconds and touch different slots of one jsonb, so neither can refuse the other.
    The readable form of that is a row lock plus read-modify-write, not a `jsonb_set`
    with an aggregate subselect — under `FOR UPDATE` the readable form is already atomic,
    and a min over `jsonb_each` in SQL is exactly the cleverness this repo refuses.
    The same statement that moves the slot recomputes the DERIVED column: `drain_through`
    is written as the oldest un-composed slot's `from` here and nowhere else while a
    plan lives.

    A planned row refuses the default arm loudly, naming the agent: an un-parted pass
    (the scoped lane, whose lane never plans) advancing a planned row would move one
    slot's facts while the derived instant stands at another slot's edge. An unplanned
    row refuses a named part for the mirror reason: a slot the cursor does not carry
    has no pair to fence on.

    TWO FENCES guard a planned commit, and they answer different questions. The per-slot
    raise below ("would move from … back") asks whether ONE pass stopped reading ahead of
    where it committed. The column raise after the derivation asks whether the AGGREGATE
    lowered, which no slot fence can see: a descent prunes the slot holding its maximum, so
    the correctly-advanced part can be the reason the column fell. Neither may be dropped
    for the other, and neither is a clamp — both raise, because a drain moving behind the
    watermark is its job while a drain moving behind ITSELF is a bug.
    """
    row = await conn.fetchrow(
        "SELECT drain_through, drain_cursor FROM agents WHERE id = $1 FOR UPDATE", agent_id
    )
    if row is None:
        raise CuratorDrainConflict(agent_id, read_at, None, part_id=part_id)
    stored_at = row["drain_through"]
    stored_cursor = row["drain_cursor"] or {}
    planned = "plan" in stored_cursor or "parts" in stored_cursor
    if planned and part_id is None:
        raise RuntimeError(
            f"curator {agent_id} carries a planned drain: only a named part advances it. "
            "An un-parted pass would commit one slot's facts under an instant derived "
            "from another's, and the scoped lane never plans — that is the personal lane's job."
        )
    if part_id is not None and not planned:
        raise RuntimeError(
            f"curator {agent_id} carries no planned drain: part {part_id} names a slot "
            "the row does not carry, and there is no pair under it to fence on"
        )
    if planned:
        drain_parts_of({"id": agent_id, "drain_through": stored_at, "drain_cursor": stored_cursor})
        parts = dict(stored_cursor["parts"])
        slot = parts.get(part_id)
        if slot is None:
            raise CuratorDrainConflict(agent_id, read_at, stored_at, part_id=part_id)
        slot_at = slot_instant(slot, "through") or slot_instant(slot, "from")
        if slot_at != read_at or (slot.get("cursor") or {}) != (read_cursor or {}):
            raise CuratorDrainConflict(agent_id, read_at, slot_at, part_id=part_id)
        if through < slot_at:
            raise ValueError(
                f"curator {agent_id} drain part {part_id} would move from {slot_at} back "
                f"to {through}: a drain commits where its pass stopped reading, never "
                "behind it"
            )
        # A part that moved forward earns its requeue retries back: the cut counter
        # resets to nothing here, so a cut AFTER a commit is a fresh ladder.
        parts[part_id] = {
            **slot,
            "through": through.isoformat(),
            "cursor": cursor or {},
            "cuts": None,
        }
        new_cursor = {**stored_cursor, "parts": parts}
        derived = drain_derived_through(new_cursor)
        # The column's own fence, standing beside the per-slot one above and answering a
        # different question. The slot fence asks whether ONE pass committed behind where it
        # stopped reading; this one asks whether the AGGREGATE moved backwards, which a slot
        # fence structurally cannot see: a descending lane prunes the very slot that holds
        # the maximum of its derivation, so a pass can satisfy "never behind it" exactly and
        # the column it writes can still sit lower, because the winner left the set. And
        # `drain_parts_of` validates the column for equality with the derivation, never for
        # monotonicity, so a regressed-but-matching value validates clean and reaches every
        # reader of it. The row is already locked and the write stays one statement.
        # On the forward plan the derivation cannot fall, because pruning moves its own
        # minimum forward, so a raise from that arm names a bug and never a policy.
        if derived is not None and stored_at is not None and derived < stored_at:
            raise ValueError(
                f"curator {agent_id} drain column would move from {stored_at} back to "
                f"{derived}: the column is the position every reader prices this lane from, "
                "and no commit of a part may lower it however correctly that part advanced"
            )
    else:
        if read_at is not None and through < read_at:
            raise ValueError(
                f"curator {agent_id} drain would move from {read_at} back to {through}: a "
                "drain commits where its pass stopped reading, never behind it"
            )
        if stored_at != read_at or stored_cursor != (read_cursor or {}):
            raise CuratorDrainConflict(agent_id, read_at, stored_at)
        new_cursor = cursor or {}
        derived = through
    moved = await conn.execute(
        "UPDATE agents SET drain_through = $2::timestamptz, drain_cursor = $3::jsonb WHERE id = $1",
        agent_id,
        derived,
        new_cursor,
    )
    assert moved == "UPDATE 1", f"advance_drain matched no row for agent {agent_id}"


async def compose_drain(
    conn,
    agent_id: UUID,
    part_ids: list[str],
    read_at: datetime | None,
    read_cursor: dict,
) -> tuple[datetime, dict]:
    """Retire the slots whose reports a compose pass has folded into the wiki, in that
    pass's own transaction, and return the pair the row now carries.

    Pruning and derivation are one statement because the column is a derivation: a
    slot removed without recomputing it leaves `drain_through` naming an instant the
    parts map no longer contains, and every reader of that column would price the drain
    from a window that no longer exists. The row is fenced on the pair the compose pass
    read — the same fence `advance_drain` and `finish_drain` use — so a pass that
    composed a stale view of the map refuses itself.

    Pruning the LAST slot leaves the plan with an empty parts map and the column at the
    newest composed edge: the fully-composed state that retirement consults before it
    hands the covered past to the watermark. That interval is why the empty map is a
    shape the readers must name rather than a shape they raise on.
    """
    row = await conn.fetchrow(
        "SELECT drain_through, drain_cursor FROM agents WHERE id = $1 FOR UPDATE", agent_id
    )
    if row is None:
        raise CuratorDrainConflict(agent_id, read_at, None)
    stored_cursor = row["drain_cursor"] or {}
    parts = stored_cursor.get("parts")
    if not isinstance(parts, dict):
        raise RuntimeError(
            f"curator {agent_id} carries no parts map to compose: compose_drain prunes "
            "planned slots and nothing else"
        )
    if row["drain_through"] != read_at or stored_cursor != (read_cursor or {}):
        raise CuratorDrainConflict(agent_id, read_at, row["drain_through"])
    drain_parts_of(
        {"id": agent_id, "drain_through": row["drain_through"], "drain_cursor": stored_cursor}
    )
    edges = []
    for part_id in part_ids:
        slot = parts.get(part_id)
        if slot is None:
            raise CuratorDrainConflict(agent_id, read_at, row["drain_through"], part_id=part_id)
        edge = slot_instant(slot, "through")
        if edge is None:
            raise CuratorDrainConflict(agent_id, read_at, row["drain_through"], part_id=part_id)
        edges.append(edge)
    remaining = {k: v for k, v in parts.items() if k not in part_ids}
    new_cursor = {**stored_cursor, "parts": remaining}
    derived = drain_derived_through(new_cursor) or max(edges)
    await conn.execute(
        "UPDATE agents SET drain_through = $2::timestamptz, drain_cursor = $3::jsonb WHERE id = $1",
        agent_id,
        derived,
        new_cursor,
    )
    return derived, new_cursor


async def cut_drain_windows(
    conn,
    agent_id: UUID,
    *,
    part_hours: int,
    target: datetime,
    max_open: int,
    descent: dict | None = None,
    floor: datetime | None = None,
) -> list[str]:
    """Cut every window the planning gate allows and stage them onto the row, under
    the row lock, returning the part ids newly cut (ordered oldest first).

    The cut and the write live in one transaction because they are one fact: a
    coordinator that cut windows in memory and dispatched from that memory would be
    dispatching part ids no row ever carried, and a pass that claimed against the row
    would refuse work the queue believes exists. `drain_pass_budget`'s per-row rule
    is the template: the row is the single source, so the cut re-runs against the
    locked row's own cursor rather than against whatever the caller had read.

    `max_open` is the gate the Design freezes — the coordinator passes 2 x the
    endpoint bound, so claims exist only where a worker could soon run them. When the
    gate is already full the answer is the empty list, not an error: a full plan is a
    normal mid-drain state, and the next completion cuts again.

    The derived column moves with the write exactly as every other writer of the
    jsonb does it — recomputed from the new slot set, never carried from the old one.
    The first cut of a seeded drain is the one moment that column gains a value: the
    oldest slot's `from` is the `DRAIN_BEGINNING` sentinel, which reads to every
    reader as 'nothing is unfolded yet' — the truth for a fresh backfill.

    Which cutter runs is the cursor's own decision, read through `drain_descends`. A
    DESCENDING plan is cut by both of its cutters — the head cell above the stored top,
    then as many descent cells as the gate allows — and for it `target` is the read
    boundary captured for that head cell, a raw clock instant rather than a grid seam.
    That is not the forward plan's `target` read loosely: the head cell IS the descent's
    one non-grid edge, the edge whose job is to cover whatever arrived since the last run,
    and a grid floor applied to it would leave the rows between the last seam and `now` in
    no window at all. The forward arm below answers the locked row line for line.

    `descent` is the plan of a descent being BORN, and it is written in the same statement
    as its first cells for the same reason the cells are never staged in memory: a row that
    carried a plan and no slots would be a promise of work no window exists to do, and a
    row that carried cells with no plan would not know it was descending. Refuses loudly if
    the locked row already carries a cursor — a second seed over a live descent would
    replace the ground the first one promised.

    `floor` is the descent's floor having MOVED: the live `curated_through`, handed here when
    a rewind dropped it below the floor the plan seeded with. It is applied to the locked row's
    own cursor rather than to the caller's read, and only downward, so the row decides — a caller
    that raced another extension finds the floor already low and cuts on from there. Without
    this the descent would stop at a floor that no longer names curated ground and then retire
    its watermark over rows the rewind had re-opened.
    """
    from .curation_service import (
        cut_descent_cell,
        cut_drain_part,
        cut_head_cell,
        drain_derived_through,
        drain_descends,
        extend_descent_floor,
    )

    row = await conn.fetchrow(
        "SELECT drain_through, drain_cursor FROM agents WHERE id = $1 FOR UPDATE", agent_id
    )
    if row is None:
        raise RuntimeError(f"cut_drain_windows: curator {agent_id} does not exist")
    cursor = row["drain_cursor"] or {}
    standing = row["drain_through"]
    if descent is not None and cursor:
        raise RuntimeError(
            f"cut_drain_windows was handed a descent seed for curator {agent_id} whose row "
            f"already carries a cursor: a second seed would replace the windows the first "
            f"one promised, and a descent re-started over its own slots reads twice"
        )
    known: list[str] = list((cursor.get("parts") or {}).keys())
    cut_cursor = {"plan": descent, "parts": {}} if descent is not None else cursor
    if drain_descends(cut_cursor):
        if floor is not None:
            # None here means the floor the row carries is already at or below what the caller
            # measured, which is the raced-rewind case and needs no write to be correct.
            cut_cursor = extend_descent_floor(cut_cursor, floor=floor) or cut_cursor
        head = cut_head_cell(cut_cursor, part_hours=part_hours, now=target)
        if head is not None:
            cut_cursor = head
        while True:
            nxt = cut_descent_cell(cut_cursor, part_hours=part_hours, max_open=max_open)
            if nxt is None:
                break
            cut_cursor = nxt
    else:
        while True:
            nxt = cut_drain_part(
                cut_cursor, standing, part_hours=part_hours, target=target, max_open=max_open
            )
            if nxt is None:
                break
            cut_cursor = nxt
    new_ids = [part_id for part_id in cut_cursor.get("parts", {}) if part_id not in known]
    if cut_cursor == cursor:
        return []
    await conn.execute(
        "UPDATE agents SET drain_through = $2::timestamptz, drain_cursor = $3::jsonb WHERE id = $1",
        agent_id,
        drain_derived_through(cut_cursor),
        cut_cursor,
    )
    return sorted(new_ids)


async def claim_drain_part(
    conn,
    agent_id: UUID,
    part_id: str,
    *,
    now: datetime,
    claim_seconds: int,
) -> bool:
    """Claim one open slot for one dispatch, under the row lock, and answer whether
    the claim was taken.

    A slot whose `claim_expires_at` still lies in the future is held by a dispatch
    that may still be running, and a second part-run onto the same window would
    spend a second paid turn on the same slice — the claim refuses, and the
    coordinator moves on to another slot rather than waiting. A slot whose claim has
    aged out is exactly the dead worker's case: its Redis lane key frees by TTL, the
    sweep cannot reach a part key, and this deadline is what makes the slot
    reclaimable — after it, never before it.

    The answer is a bool, not an exception: a held slot is a normal evening for a
    fan-out, and the refuse-and-continue is the coordinator's loop, not a fault.
    A missing slot (never cut, or composed away) and a `done` slot (its report is
    written; re-running would spend a turn to rewrite it) claim nothing for the same
    reason the slot is not there to run.

    `claim_seconds` is the caller's horizon — the same number family as the lane
    TTL, so Postgres and Redis hold one honest bound on how long a dead dispatch can
    keep a slot from being resumed.
    """
    row = await conn.fetchrow("SELECT drain_cursor FROM agents WHERE id = $1 FOR UPDATE", agent_id)
    if row is None:
        return False
    stored_cursor = row["drain_cursor"] or {}
    parts = stored_cursor.get("parts")
    if not isinstance(parts, dict):
        return False
    slot = parts.get(part_id)
    if not isinstance(slot, dict) or slot.get("state") != "open":
        return False
    expires_at = slot.get("claim_expires_at")
    if expires_at is not None:
        deadline = datetime.fromisoformat(expires_at) if isinstance(expires_at, str) else expires_at
        if deadline > now:
            return False
    parts[part_id] = {
        **slot,
        "claim_expires_at": (now + timedelta(seconds=claim_seconds)).isoformat(),
    }
    await conn.execute(
        "UPDATE agents SET drain_cursor = $2::jsonb WHERE id = $1",
        agent_id,
        {**stored_cursor, "parts": parts},
    )
    return True


async def release_drain_part_claim(
    conn,
    agent_id: UUID,
    part_id: str,
) -> None:
    """Give back a claim this dispatch took and will not use, under the row lock.

    A refusal that spends nothing — the endpoint's gauge is full, the lane cannot dial —
    owns nothing, and a claim left standing would keep its slot out of the next dispatch
    for the whole horizon it was stamped with: one busy moment at the endpoint would cost
    the drain a stall of `claim_seconds` per refused part. Clearing the claim is what
    makes `guard=endpoint_pressure` a retry rather than a postponement. A slot that is
    gone or already `done` keeps whatever it holds: there is no claim of ours there to
    hand back, and a `done` slot's state is not this call's to touch.
    """
    row = await conn.fetchrow("SELECT drain_cursor FROM agents WHERE id = $1 FOR UPDATE", agent_id)
    if row is None:
        return
    stored_cursor = row["drain_cursor"] or {}
    parts = stored_cursor.get("parts")
    if not isinstance(parts, dict):
        return
    slot = parts.get(part_id)
    if not isinstance(slot, dict) or slot.get("state") != "open":
        return
    parts[part_id] = {**slot, "claim_expires_at": None}
    await conn.execute(
        "UPDATE agents SET drain_cursor = $2::jsonb WHERE id = $1",
        agent_id,
        {**stored_cursor, "parts": parts},
    )


async def note_drain_part_cut(
    conn,
    agent_id: UUID,
    part_id: str,
) -> int | None:
    """Record one wall-cut against an open part slot: hand its claim back, count the cut.

    A part the run wall cut committed nothing, and the claim its dispatch took is what
    keeps the slot unclaimable for the whole claim horizon — a requeue that leaves the
    claim standing requeues into a slot that refuses itself. Clearing the claim in the
    same statement that raises the cut counter is therefore the point of this helper.

    The answer is the slot's NEW cut count, or None when the slot is gone or not
    `open`: there is no claim of ours to hand back there, and a cut against a slot
    someone else already closed is not a retry a caller may spend. The caller compares
    the count against its own ceiling — the part dispatches run unmetered, so no
    allowance rations them and the endpoint gauge bounds concurrency rather than
    repetition; without a counted ceiling a part that cannot fit its wall would
    re-dispatch forever. A part that later commits forward resets the counter (the
    planned arm of `advance_drain`), so a cut against a part that HAS moved is a fresh
    ladder, not an inherited debt.
    """
    row = await conn.fetchrow("SELECT drain_cursor FROM agents WHERE id = $1 FOR UPDATE", agent_id)
    if row is None:
        return None
    stored_cursor = row["drain_cursor"] or {}
    parts = stored_cursor.get("parts")
    if not isinstance(parts, dict):
        return None
    slot = parts.get(part_id)
    if not isinstance(slot, dict) or slot.get("state") != "open":
        return None
    cuts = (slot.get("cuts") or 0) + 1
    parts[part_id] = {
        **slot,
        "claim_expires_at": None,
        "cuts": cuts,
    }
    await conn.execute(
        "UPDATE agents SET drain_cursor = $2::jsonb WHERE id = $1",
        agent_id,
        {**stored_cursor, "parts": parts},
    )
    return cuts


async def mark_drain_part_done(
    conn,
    agent_id: UUID,
    part_id: str,
) -> bool:
    """Stamp one open slot `done` under the row lock, and answer whether it was open.

    `done` states one fact: the part's report page is written, so the slot's text is
    an input to the compose pass rather than a turn still owed. The caller writes the
    report BEFORE marking, and only a fully-earned window (`through` at the slot's
    `to`) may call — a half-read window is the resumed pass's business, not this
    stamp's. The claim expires on its own; `done` must not leave a live claim that a
    re-claim could race, so the stamp clears it.

    The derived column does not move: the set of slot boundaries is unchanged, and a
    `done` slot still holds its `from` — the wiki has not absorbed its knowledge yet,
    which is the compose pass's job, not this stamp's. An absent or already-`done`
    slot answers False without writing: the second completion of a part is a replay,
    and a replay that finds its work standing must not rewrite it.

    The scoped lane's descent never calls this. It prunes its published windows instead of
    resting them in `done`: a descent's frontier is a position and not a page, and a `done`
    slot that kept its boundary would hold the derived column at an edge the descent had
    already published past.
    """
    row = await conn.fetchrow("SELECT drain_cursor FROM agents WHERE id = $1 FOR UPDATE", agent_id)
    if row is None:
        return False
    stored_cursor = row["drain_cursor"] or {}
    parts = stored_cursor.get("parts")
    if not isinstance(parts, dict):
        return False
    slot = parts.get(part_id)
    if not isinstance(slot, dict) or slot.get("state") != "open":
        return False
    parts[part_id] = {**slot, "state": "done", "claim_expires_at": None}
    await conn.execute(
        "UPDATE agents SET drain_cursor = $2::jsonb WHERE id = $1",
        agent_id,
        {**stored_cursor, "parts": parts},
    )
    return True


async def prune_published_part(
    conn,
    agent_id: UUID,
    part_id: str,
    read_at: datetime | None,
    read_cursor: dict,
    *,
    published: datetime,
) -> None:
    """Remove the slot whose window a descending lane has just published, and raise the column.

    `done` is not a state on this lane. On the forward plan a slot survives its pass because
    the wiki has not absorbed its report yet, and the compose pass is what prunes it; here
    the pass IS the publication — its pages are the ones the scoped lane writes directly —
    so a slot that has committed its last boundary is history by the time the transaction
    that committed it ends, and keeping it would make the map grow to the size of the corpus.
    `mark_drain_part_done` keeps its meaning and its personal-lane caller; this is the
    descending lane's sibling.

    Fenced on the exact pair the slot carries, which is the pair the caller's pass read when
    the caller is the empty-window path and is the pair that same transaction just advanced
    when the caller committed a boundary first: either way, a slot that moved out from under
    this transaction refuses by part id. An ABSENT part raises rather than answering False,
    because pruning a slot nobody cut is a bug and not a no-op, and no caller is allowed to
    discover it by watching a window silently disappear.

    `published` is the edge THIS window published, and the plan's own published edge only
    ever RISES, so the write stores the maximum of the two. That is not a convenience: a
    descending lane works its cells newest-first, so the cell that finishes tenth always names
    an edge below the one that finished first, and moving the field on such a commit would
    lower the very value that makes removing a slot safe. This matters because a descent
    deletes the slot holding its maximum: `drain_parts_of` validates the column for equality
    with the derivation and never for monotonicity, so a regressed-but-matching value would
    validate clean and reach every reader of it, and a NULL beside a live plan reads as "seeded
    at the beginning" — the corpus paid for twice. The column's own comparison therefore runs
    here too, in the statement that removes a slot: a fence on one writer of the column is
    half a fence.
    """
    from .curation_service import (
        drain_derived_through,
        drain_descends,
        drain_parts_of,
        slot_instant,
    )

    row = await conn.fetchrow(
        "SELECT drain_through, drain_cursor FROM agents WHERE id = $1 FOR UPDATE", agent_id
    )
    if row is None:
        raise CuratorDrainConflict(agent_id, read_at, None, part_id=part_id)
    stored_at = row["drain_through"]
    stored_cursor = row["drain_cursor"] or {}
    parts = stored_cursor.get("parts")
    if not isinstance(parts, dict):
        raise RuntimeError(
            f"curator {agent_id} carries no parts map: prune_published_part removes a planned "
            "slot and nothing else"
        )
    if part_id not in parts:
        raise RuntimeError(
            f"curator {agent_id} drain part {part_id} is not on the row: pruning a slot that "
            "was never cut, or was already pruned, is a bug and not a no-op"
        )
    drain_parts_of({"id": agent_id, "drain_through": stored_at, "drain_cursor": stored_cursor})
    if not drain_descends(stored_cursor):
        raise RuntimeError(
            f"curator {agent_id} carries a forward drain plan: a forward slot is retired by "
            "the compose pass that folds its report into the wiki, and pruning it here would "
            "discard a report the wiki never received"
        )
    slot = parts[part_id]
    slot_at = slot_instant(slot, "through") or slot_instant(slot, "from")
    if slot_at != read_at or (slot.get("cursor") or {}) != (read_cursor or {}):
        raise CuratorDrainConflict(agent_id, read_at, slot_at, part_id=part_id)
    plan = stored_cursor["plan"]
    # Raised, never moved: the cells of a descent finish in the opposite order to the edges
    # they name, and the tenth one published is not evidence that the first one did not happen.
    published = max(slot_instant(plan, "published"), published)
    new_cursor = {
        **stored_cursor,
        "plan": {**plan, "published": published.isoformat()},
        "parts": {k: v for k, v in parts.items() if k != part_id},
    }
    derived = drain_derived_through(new_cursor)
    if derived is None:
        raise RuntimeError(
            f"curator {agent_id} descending drain derives no edge after pruning {part_id}: "
            "the published edge is what keeps this column non-NULL while its plan stands, and "
            "a NULL here reads as a drain seeded at the beginning"
        )
    if stored_at is not None and derived < stored_at:
        raise ValueError(
            f"curator {agent_id} drain column would move from {stored_at} back to {derived}: "
            f"pruning {part_id} removed the slot holding the column, and a published edge that "
            "does not cover what its pass committed is a claim about a read that did not happen"
        )
    await conn.execute(
        "UPDATE agents SET drain_through = $2::timestamptz, drain_cursor = $3::jsonb WHERE id = $1",
        agent_id,
        derived,
        new_cursor,
    )


async def finish_drain(
    conn,
    agent_id: UUID,
    read_at: datetime | None,
    read_cursor: dict,
    watermark_read: Position,
    through: Position,
) -> Position:
    """Retire a finished drain and hand what it covered to the watermark, in one transaction.

    Two fenced statements under one row lock. The pair is cleared where the drain stands —
    a position nothing will read again must not survive, or the next dispatch curates the
    already-curated past. Then the watermark moves forward through `advance_watermark`,
    which is monotone-safe at this instant by construction: everything the drain read sits
    behind what the drain reached.

    A descending drain's retirement is that law and not an exception to it. Its published edge
    is seeded at the live watermark and every window it publishes sits above that seed, so the
    instant handed here is ground the descent read. The case the monotone clamp exists to refuse
    is a hand-off proposed BEHIND the live watermark — which is exactly what seeding the edge at
    the plan's seam would have handed over, since a seam is a guess at the newest end.

    The watermark write fences on `watermark_read` — the stored incremental pair its
    dispatcher loaded BEFORE the drain was seeded, not the drain pair the pass just read.
    Those two pairs are separated by the whole drain, and only one of them names the
    watermark's event half, so anchoring here on the pair that just retired would fence a
    write to one position on the value of another.
    """
    cleared = await conn.execute(
        "UPDATE agents SET drain_through = NULL, drain_cursor = '{}'::jsonb"
        " WHERE id = $1 AND drain_through IS NOT DISTINCT FROM $2::timestamptz"
        " AND drain_cursor = $3::jsonb",
        agent_id,
        read_at,
        read_cursor,
    )
    if cleared != "UPDATE 1":
        current = await conn.fetchrow("SELECT drain_through FROM agents WHERE id = $1", agent_id)
        raise CuratorDrainConflict(agent_id, read_at, current["drain_through"] if current else None)
    return await advance_watermark(conn, agent_id, watermark_read, through)


async def set_system_prompt(agent_id: UUID, text: str | None) -> dict:
    """The agent's persona — appended to its system prompt on every run.
    Empty string clears it back to the default."""
    row = await get_pool().fetchrow(
        f"UPDATE agents SET system_prompt = $2 WHERE id = $1 RETURNING {_COLUMNS}",
        agent_id,
        text or None,
    )
    if row is None:
        raise ValueError(f"agent {agent_id} not found")
    return _row(row)


async def channel_agent(user_id: UUID, channel: str) -> dict:
    """The agent bound to a channel ('slack'|'telegram'), or the default."""
    col = "slack_bound" if channel == "slack" else "telegram_bound"
    row = await get_pool().fetchrow(
        f"SELECT {_COLUMNS} FROM agents WHERE user_id = $1 AND {col}", user_id
    )
    return _row(row) if row is not None else await get_or_create_default(user_id)
