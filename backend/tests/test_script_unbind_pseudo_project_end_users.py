"""The pseudo end users release, and nothing is deleted.

A replaying pusher sent its project key (`fusion-proj_<hash>`) as the External
Multiplayer `user_id`, so `end_user_service.get_or_create_end_user` minted an
`end_users` row plus a protected wiki folder per project, and `share_wiki`'s
TRUE default handed each project the shared-wiki gate its developer never
granted. The pass (`backend/scripts/unbind_pseudo_project_end_users.py`)
releases the binding and the gate; these tests pin every direction of it:

- the pseudo row's session comes back with `end_user_id IS NULL` and the row
  carries `share_wiki = FALSE`, while the `end_users` row, its folder and its
  page all still exist. The plan also asked for `wiki_folder_id IS NULL`; the
  schema forbids it (`NOT NULL` + FK since 0189, measured on the founder DB and
  on a fresh chain), so the pointer stays and this test pins that it stays
  unchanged — inert, because the released row's private scope never opens;
- a real customer's row is byte-identical across the run;
- a second `--apply` writes zero rows in both statements;
- a `files` binding on the pseudo row makes the pass refuse and name it, and
  nothing has changed afterwards;
- the gate claim is measured, not asserted in prose: the external backlog
  counts the fusion session before the run and does not after, while the
  internal backlog counts it both times.
"""

from __future__ import annotations

from uuid import UUID

import pytest

from backend.scripts.unbind_pseudo_project_end_users import (
    PseudoBindingRefused,
    apply,
    plan,
)
from backend.services.curation_service import (
    WIKI_EXTERNAL,
    WIKI_INTERNAL,
    Position,
    curator_event_backlog,
)

from .test_developer_platform import _developer, _event, _mint_workspace_key, _push

# The same pair test_migration_purge_replayed_transcript_copies seeds: one
# pseudo project row and one real customer.
PSEUDO_EXTERNAL_ID = "fusion-proj_9326d74a133b421a"
CUSTOMER_EXTERNAL_ID = "customer-42"
PREFIX = "fusion-proj_"


async def _seed(client, pool):
    """A developer workspace with one pseudo project end user, one real
    customer, one session bound to each, and one page owned by the pseudo row
    inside its folder. Returns the handles the assertions read."""
    api_key, _body, workspace = await _developer(client)
    machine_key = await _mint_workspace_key(client, api_key, workspace)
    await _push(
        client,
        machine_key,
        [
            _event("sess-pseudo-1", user_id=PSEUDO_EXTERNAL_ID),
            _event("sess-customer-1", user_id=CUSTOMER_EXTERNAL_ID),
        ],
    )
    owner = UUID(workspace["scope_user_id"])
    rows = {
        row["external_id"]: dict(row)
        for row in await pool.fetch(
            "SELECT id, external_id, share_wiki, wiki_folder_id "
            "FROM end_users WHERE workspace_id = $1",
            UUID(workspace["id"]),
        )
    }
    pseudo = rows[PSEUDO_EXTERNAL_ID]
    await pool.execute(
        "INSERT INTO pages (owner_user_id, name, content_markdown, folder_id, created_by, end_user_id) "
        "VALUES ($1, 'Pseudo note', 'body', $2, $1, $3)",
        owner,
        pseudo["wiki_folder_id"],
        pseudo["id"],
    )
    return {
        "owner": owner,
        "workspace": workspace,
        "pseudo": pseudo,
        "customer": rows[CUSTOMER_EXTERNAL_ID],
    }


async def _session_end_user(pool, owner: UUID, session_id: str):
    return await pool.fetchval(
        "SELECT end_user_id FROM sessions WHERE owner_user_id = $1 AND session_id = $2",
        owner,
        session_id,
    )


async def _backlog(owner: UUID, wiki: str) -> int:
    result = await curator_event_backlog(owner, wiki, Position(None, None))
    return result["distinct_events"]


@pytest.mark.asyncio
async def test_release_clears_the_binding_and_deletes_nothing(client, pool):
    seeded = await _seed(client, pool)
    owner, pseudo = seeded["owner"], seeded["pseudo"]

    result = await apply(pool, PREFIX)

    assert result["sessions_updated"] == 1
    assert result["users_updated"] == 1

    # The session is released...
    assert await _session_end_user(pool, owner, "sess-pseudo-1") is None
    # ...the gate is released...
    row = await pool.fetchrow(
        "SELECT share_wiki, wiki_folder_id FROM end_users WHERE id = $1", pseudo["id"]
    )
    assert row["share_wiki"] is False
    # ...and the folder pointer stays: the column is NOT NULL + FK since 0189,
    # so nulling it would be a schema change this card must not make. It is
    # inert after release — no session: keys remain, and file:/source: keys are
    # what the refusal stops.
    assert row["wiki_folder_id"] == pseudo["wiki_folder_id"]
    # ...and nothing was deleted: the row, the folder and the page all stand.
    assert (await pool.fetchval("SELECT count(*) FROM end_users WHERE id = $1", pseudo["id"])) == 1
    folder_survives = await pool.fetchval(
        "SELECT count(*) FROM folders WHERE owner_user_id = $1 AND name = $2",
        owner,
        PSEUDO_EXTERNAL_ID,
    )
    assert folder_survives == 1
    page_survives = await pool.fetchval(
        "SELECT count(*) FROM pages WHERE owner_user_id = $1 AND name = 'Pseudo note'", owner
    )
    assert page_survives == 1

    # A real customer is byte-identical across the run.
    customer = seeded["customer"]
    untouched = await pool.fetchrow(
        "SELECT share_wiki, wiki_folder_id FROM end_users WHERE id = $1", customer["id"]
    )
    assert untouched["share_wiki"] is True
    assert untouched["wiki_folder_id"] == customer["wiki_folder_id"]
    assert await _session_end_user(pool, owner, "sess-customer-1") == customer["id"]


@pytest.mark.asyncio
async def test_the_shared_wiki_gate_restores_and_the_internal_memory_stays(client, pool):
    """The gate claim, measured: the external feed counts the fusion session
    only while its pseudo end user still shares; the owner's internal feed
    counts it before and after. The internal side is what proves the pass
    released a gate, not the owner's memory."""
    seeded = await _seed(client, pool)
    owner = seeded["owner"]

    external_before = await _backlog(owner, WIKI_EXTERNAL)
    internal_before = await _backlog(owner, WIKI_INTERNAL)
    assert external_before == 2, "both sessions share (the default) before the run"
    assert internal_before == 2

    await apply(pool, PREFIX)

    assert await _backlog(owner, WIKI_EXTERNAL) == 1, (
        "the released session must leave the shared wiki"
    )
    assert await _backlog(owner, WIKI_INTERNAL) == internal_before


@pytest.mark.asyncio
async def test_a_second_apply_writes_zero_rows(client, pool):
    await _seed(client, pool)

    first = await apply(pool, PREFIX)
    assert first["sessions_updated"] == 1
    assert first["users_updated"] == 1

    second = await apply(pool, PREFIX)
    assert second["sessions_updated"] == 0
    assert second["users_updated"] == 0

    # The second plan shows the released shape: no sessions, gate off, and the
    # pointer untouched (the schema keeps it NOT NULL).
    rows = {row["external_id"]: row for row in second["rows"]}
    pseudo = rows[PSEUDO_EXTERNAL_ID]
    assert pseudo["sessions"] == 0
    assert pseudo["share_wiki"] is False
    assert pseudo["wiki_folder_id"] is not None


@pytest.mark.asyncio
async def test_a_files_binding_refuses_the_pass_and_changes_nothing(client, pool):
    """A `files` row bound to the pseudo end user would keep a private curator
    scope open for a row this pass releases — a half-released identity — so the
    pass refuses and names the row, and nothing has changed afterwards."""
    seeded = await _seed(client, pool)
    owner, pseudo = seeded["owner"], seeded["pseudo"]
    await pool.execute(
        "INSERT INTO files (owner_user_id, uploaded_by, end_user_id, name, content_type, size_bytes, storage_key) "
        "VALUES ($1, $1, $2, 'customer-deed.pdf', 'application/pdf', 10, 'refuse-test')",
        owner,
        pseudo["id"],
    )

    with pytest.raises(PseudoBindingRefused) as excinfo:
        await apply(pool, PREFIX)
    assert PSEUDO_EXTERNAL_ID in str(excinfo.value)

    assert await _session_end_user(pool, owner, "sess-pseudo-1") == pseudo["id"]
    row = await pool.fetchrow(
        "SELECT share_wiki, wiki_folder_id FROM end_users WHERE id = $1", pseudo["id"]
    )
    assert row["share_wiki"] is True
    assert row["wiki_folder_id"] == pseudo["wiki_folder_id"]


@pytest.mark.asyncio
async def test_the_plan_names_the_dependency_counts(client, pool):
    """The plan is the Step 1d shape: identity, gate, folder pointer, and the
    four dependent counts, so the operator sees the refusal risk before the
    write."""
    seeded = await _seed(client, pool)

    rows = {row["external_id"]: row for row in await plan(pool, PREFIX)}

    pseudo = rows[PSEUDO_EXTERNAL_ID]
    assert pseudo["sessions"] == 1
    assert pseudo["files"] == 0
    assert pseudo["sources"] == 0
    assert pseudo["pages"] == 1
    assert pseudo["share_wiki"] is True
    assert pseudo["workspace_id"] == UUID(seeded["workspace"]["id"])
    assert set(rows) == {PSEUDO_EXTERNAL_ID}, "customer-42 is not a target"
