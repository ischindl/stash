"""Folder-bound curators: one project, one curator, one model pick.

The founder's history backfill is the bottleneck a workspace-wide curator
cannot escape: one run reads one feed capped at _MAX_EVENTS across every
session ever recorded. A curator bound to a session folder reads only that
folder's events — the feed SQL scopes them, so out-of-folder material is
never fetched (the privacy invariant holds at the data level, not in the
prompt) — and can run its own model while folder curation is dogfooded
against a self-hosted endpoint. The project's wiki itself lives in the file
tree (pages only hang off `folders`), so the first curator a project gets
opens its wiki home and links it through session_folders.wiki_folder_id.

These tests pin the scope at the feed, the gate, the watermark, and the API
that steers them.
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from cryptography.fernet import Fernet
from httpx import AsyncClient

from backend.config import settings
from backend.services import (
    agent_auth,
    agent_service,
    curation_service,
    scoped_curation_service,
    sprite_agent_service,
)
from backend.services.curation_service import NEVER, Position, position_of

from .test_curator import _auth, _push_events, _register
from .test_developer_platform import _developer

OLD = datetime(2020, 1, 1, tzinfo=UTC)
BASE = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
INTERNAL = "internal"
# The self-hosted box the founder curates against: a qwen endpoint his own
# machine dials, with no backend API key anywhere on it.
BOX = "http://rozvrh-box:11434/v1"
# The window the boxes here state. Every local endpoint row now carries its own, so the
# collateral has to name one: 32768 keeps the shipped 8192 ceiling, so it moves the window
# and nothing else in these tests.
WINDOW = 32768


def _console(api_key: str, workspace: dict) -> dict:
    """The Developer Platform console's headers: the founder's own request,
    aimed at the workspace's login-less scope account — the account that owns
    the workspace's curators, its folders, and its connected boxes."""
    return {**_auth(api_key), "X-Stash-Scope": workspace["scope_user_id"]}


async def _folder(client: AsyncClient, key: str, name: str, headers: dict | None = None) -> str:
    r = await client.post(
        "/api/v1/me/session-folders", json={"name": name}, headers=headers or _auth(key)
    )
    assert r.status_code == 200
    return str(r.json()["id"])


async def _connected_box(client: AsyncClient, api_key: str, workspace: dict, monkeypatch) -> UUID:
    """Connect the box the console offers for the workspace's agents. It lands on
    the scope account, where `agent_auth`'s auto-resolution already points every
    curator of that workspace. The probe is stubbed — the subject of these tests
    is which lane a run takes, not the dial, and no box answers on a runner."""
    monkeypatch.setattr(settings, "INTEGRATIONS_ENCRYPTION_KEY", Fernet.generate_key().decode())

    async def answering_probe(base_url: str, api_key: str | None) -> dict:
        return {"ok": True, "http_status": 200, "models": ["qwen"]}

    monkeypatch.setattr(agent_auth, "probe_local_endpoint", answering_probe)
    r = await client.post(
        "/api/v1/me/developer/agent-credentials",
        json={
            "base_url": BOX,
            "model": "qwen",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
        headers=_console(api_key, workspace),
    )
    assert r.status_code == 200, r.text
    return UUID(r.json()["id"])


async def _file_session(
    client: AsyncClient,
    key: str,
    uid: UUID,
    pool,
    session_id: str,
    folder_id: str,
    content: str,
    at: datetime = BASE,
    headers: dict | None = None,
) -> None:
    """Push one event for `session_id`, then file the session into `folder_id`
    through the production assign route."""
    headers = headers or _auth(key)
    await _push_events(
        client,
        key,
        [
            {
                "agent_name": "heavi-chat",
                "event_type": "user_message",
                "content": content,
                "session_id": session_id,
                "created_at": at.isoformat(),
            }
        ],
        headers=headers,
    )
    row_id = await pool.fetchval(
        "SELECT id FROM sessions WHERE owner_user_id = $1 AND session_id = $2",
        uid,
        session_id,
    )
    r = await client.post(
        "/api/v1/me/session-folders/assign",
        json={"session_row_ids": [str(row_id)], "folder_id": folder_id},
        headers=headers,
    )
    assert r.status_code == 200


@pytest.mark.asyncio
async def test_scoped_feed_reads_only_its_project(client: AsyncClient, _db_pool, pool):
    """The scope is enforced where the feed is built: out-of-folder sessions —
    filed elsewhere or unfiled — are never fetched, and everything the folder
    curator does not read (its own wiki, files, saves, sources) comes back
    empty rather than as a prompt-level "ignore this"."""
    key, uid = await _register(client)
    rozvrh = await _folder(client, key, "Rozvrh")
    models = await _folder(client, key, "Dátový model")
    await _file_session(client, key, uid, pool, "conv-rozvrh", rozvrh, "seminars on tuesday")
    await _file_session(client, key, uid, pool, "conv-model", models, "the embedding table")
    await _push_events(
        client,
        key,
        [
            {
                "agent_name": "heavi-chat",
                "event_type": "user_message",
                "content": "unfiled noise",
                "session_id": "conv-loose",
                "created_at": BASE.isoformat(),
            }
        ],
    )

    feed = await curation_service.changes_since(uid, uid, Position(OLD), INTERNAL, UUID(rozvrh))
    assert feed["counts"]["history"] == 1
    assert feed["history"][0]["content"] == "seminars on tuesday"
    assert feed["pages"] == []
    assert all(
        s == [] for s in (feed["files"], feed["source_docs"], feed["saves"], feed["sources"])
    )
    backlog = await curation_service.curator_event_backlog(
        uid, INTERNAL, Position(OLD), UUID(rozvrh)
    )
    assert backlog["distinct_events"] == 1


@pytest.mark.asyncio
async def test_scoped_watermark_advances_within_its_scope(client: AsyncClient, _db_pool, pool):
    """A folder curator's watermark advances through the folder's events only;
    the unscoped backlog still owes the rest, so the workspace curator's job
    is untouched by the folder curator draining its slice."""
    key, uid = await _register(client)
    rozvrh = await _folder(client, key, "Rozvrh")
    models = await _folder(client, key, "Dátový model")
    await _file_session(client, key, uid, pool, "conv-rozvrh", rozvrh, "seminars on tuesday")
    await _file_session(
        client,
        key,
        uid,
        pool,
        "conv-model",
        models,
        "the embedding table",
        at=BASE + timedelta(hours=1),
    )

    position = await curation_service.complete_through(uid, NEVER, BASE, INTERNAL, UUID(rozvrh))
    assert position == Position(BASE)  # the folder's own event sits at that instant
    scoped = await curation_service.curator_event_backlog(uid, INTERNAL, position, UUID(rozvrh))
    assert scoped["distinct_events"] == 0
    unscoped = await curation_service.curator_event_backlog(uid, INTERNAL, position)
    assert unscoped["distinct_events"] == 1  # the other folder is still owed


@pytest.mark.asyncio
async def test_folder_curator_crud_over_the_api(client: AsyncClient, _db_pool, pool):
    """The founder steers folder curators over the API: create (idempotent,
    opening the project's wiki home), list with progress, retune the model
    pick and cadence, retire."""
    key, uid = await _register(client)
    rozvrh = await _folder(client, key, "Rozvrh")
    await _file_session(client, key, uid, pool, "conv-rozvrh", rozvrh, "seminars on tuesday")

    r = await client.post(
        "/api/v1/me/curators",
        json={"folder_id": rozvrh, "model_provider": "local", "model_id": "qwen"},
        headers=_auth(key),
    )
    assert r.status_code == 201, r.text
    curator = r.json()["curator"]
    assert curator["curator_folder_id"] is not None
    assert curator["model_id"] == "qwen"
    assert curator["curator_wiki"] == "internal"
    assert curator["curated_through"] is not None  # seeded at the folder's first event
    wiki_folder_id = curator["wiki_folder_id"]
    assert wiki_folder_id is not None

    # The wiki home is one file-tree folder per project, reused when the
    # same binding is posted again (idempotency must not fork the wiki).
    again = await client.post(
        "/api/v1/me/curators",
        json={"folder_id": rozvrh, "model_provider": "local", "model_id": "qwen"},
        headers=_auth(key),
    )
    assert again.status_code == 201
    assert again.json()["curator"]["id"] == curator["id"]
    assert again.json()["curator"]["wiki_folder_id"] == wiki_folder_id

    # The list carries the provisioned pair plus this one, with progress.
    r = await client.get("/api/v1/me/curators", headers=_auth(key))
    assert r.status_code == 200
    listed = {c["id"]: c for c in r.json()["curators"]}
    assert curator["id"] in listed
    entry = listed[curator["id"]]
    assert entry["folder_name"] == "Rozvrh"
    assert entry["wiki_folder_id"] == wiki_folder_id
    assert entry["next_run_at"] is not None
    assert entry["event_backlog"]["distinct_events"] == 0  # watermark seeded at that event
    # A plain account is provisioned exactly one workspace curator (internal);
    # the external one only exists on the developer platform.
    assert sum(1 for c in r.json()["curators"] if c["curator_folder_id"] is None) == 1

    # New activity in the folder shows as owed work, nothing else does.
    await _file_session(
        client,
        key,
        uid,
        pool,
        "conv-rozvrh-2",
        rozvrh,
        "office hours moved",
        at=BASE + timedelta(hours=2),
    )
    r = await client.get("/api/v1/me/curators", headers=_auth(key))
    entry = {c["id"]: c for c in r.json()["curators"]}[curator["id"]]
    assert entry["event_backlog"]["distinct_events"] == 1

    # Retune the model pick; absent fields stay untouched.
    r = await client.patch(
        f"/api/v1/me/curators/{curator['id']}",
        json={"model_id": "other-model"},
        headers=_auth(key),
    )
    assert r.status_code == 200
    assert r.json()["curator"]["model_id"] == "other-model"
    assert r.json()["curator"]["schedule_cron"] == curator["schedule_cron"]

    # Clearing the schedule idles it (the runtime has no enabled column).
    r = await client.patch(
        f"/api/v1/me/curators/{curator['id']}",
        json={"schedule_cron": None},
        headers=_auth(key),
    )
    assert r.status_code == 200
    assert r.json()["curator"]["schedule_cron"] is None

    # Retire.
    r = await client.delete(f"/api/v1/me/curators/{curator['id']}", headers=_auth(key))
    assert r.status_code == 200
    r = await client.get("/api/v1/me/curators", headers=_auth(key))
    assert curator["id"] not in {c["id"] for c in r.json()["curators"]}


@pytest.mark.asyncio
async def test_folder_curator_requires_local_provider_and_own_folder(client: AsyncClient, _db_pool):
    key, uid = await _register(client)
    rozvrh = await _folder(client, key, "Rozvrh")

    r = await client.post(
        "/api/v1/me/curators",
        json={"folder_id": rozvrh, "model_provider": "anthropic"},
        headers=_auth(key),
    )
    assert r.status_code == 400

    # Someone else's project folder is not found, not "forbidden".
    other_key, _ = await _register(client)
    r = await client.post(
        "/api/v1/me/curators",
        json={"folder_id": rozvrh, "model_provider": "local"},
        headers=_auth(other_key),
    )
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_workspace_curators_are_permanent_and_scoped(client: AsyncClient, _db_pool):
    """DELETE refuses the provisioned pair to its owner; another account's
    curator — seen or unseen — is a 404, never a 400 that leaks its shape."""
    key, uid = await _register(client)
    internal = await agent_service.get_or_create_curator(uid)
    r = await client.delete(f"/api/v1/me/curators/{internal['id']}", headers=_auth(key))
    assert r.status_code == 400

    other_key, _ = await _register(client)
    r = await client.delete(f"/api/v1/me/curators/{internal['id']}", headers=_auth(other_key))
    assert r.status_code == 404
    r = await client.patch(
        f"/api/v1/me/curators/{internal['id']}", json={"model_id": "x"}, headers=_auth(other_key)
    )
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_folder_curator_turn_builds_the_project_prompt(client: AsyncClient, _db_pool, pool):
    """The scheduled turn a folder curator runs names its project in the read
    scope and its wiki home in the write commands — and a deleted project or a
    curator without its wiki home fails loud instead of running the workspace
    prompt."""
    key, uid = await _register(client)
    rozvrh = await _folder(client, key, "Rozvrh")
    curator = await agent_service.create_folder_curator(uid, UUID(rozvrh), "local", "qwen")
    agent = await agent_service.get_curator_by_id(UUID(curator["id"]))

    session_id, prompt = await sprite_agent_service.build_scheduled_turn(agent, "2026-01-02T03-04")
    assert "Rozvrh" in prompt
    assert f"--folder {rozvrh}" in prompt  # the read side: the project folder scopes the feed
    assert f"--folder {curator['wiki_folder_id']}" in prompt  # the write side: the wiki home
    assert "--parent " + curator["wiki_folder_id"] in prompt

    await pool.execute(
        "UPDATE session_folders SET wiki_folder_id = NULL WHERE id = $1", UUID(rozvrh)
    )
    with pytest.raises(ValueError, match="no wiki home"):
        await sprite_agent_service.build_scheduled_turn(agent, "2026-01-02T03-05")

    await pool.execute("DELETE FROM session_folders WHERE id = $1", UUID(rozvrh))
    with pytest.raises(ValueError, match="no longer exists"):
        await sprite_agent_service.build_scheduled_turn(agent, "2026-01-02T03-06")


@pytest.mark.asyncio
async def test_changes_endpoint_accepts_a_folder(client: AsyncClient, _db_pool, pool):
    """`stash changes --folder` lands here: the feed and the backlog it reports
    are both scoped, and a folder that is not the caller's is a 404."""
    key, uid = await _register(client)
    rozvrh = await _folder(client, key, "Rozvrh")
    other = await _folder(client, key, "Other")
    await _file_session(client, key, uid, pool, "conv-rozvrh", rozvrh, "seminars on tuesday")
    await _file_session(client, key, uid, pool, "conv-other", other, "unrelated work")

    r = await client.get(
        "/api/v1/me/changes",
        params={"wiki": "internal", "since": OLD.isoformat(), "folder": rozvrh},
        headers=_auth(key),
    )
    assert r.status_code == 200
    feed = r.json()
    assert feed["counts"]["history"] == 1
    assert feed["pages"] == []
    assert feed["event_backlog"]["distinct_events"] == 1

    other_key, _ = await _register(client)
    r = await client.get(
        "/api/v1/me/changes",
        params={"wiki": "internal", "folder": rozvrh},
        headers=_auth(other_key),
    )
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_repushed_history_does_not_reopen_the_workspace_watermark(
    client: AsyncClient, _db_pool
):
    """The founder's stall, pinned: his Fusion instance re-pushes its own
    transcripts, and the ingest rewind read every re-push as fresh history —
    pulling the watermark back an hour's run at a time, forever. The feed
    dedupes twins by identity; the rewind must apply the same anti-join, or
    ingest and run spend the day fighting each other instead of draining."""
    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    cid = UUID(curator["id"])
    old = BASE - timedelta(days=1)
    await _db_pool.execute("UPDATE agents SET curated_through = $2 WHERE id = $1", cid, BASE)

    events = [
        {
            "agent_name": "fusion",
            "event_type": "user_message",
            "content": "task SANE-367 transcript, pushed again",
            "session_id": "fusion-task-SANE-367",
            "created_at": old.isoformat(),
        }
    ]
    await _push_events(client, key, events)
    first = await _db_pool.fetchval("SELECT curated_through FROM agents WHERE id = $1", cid)
    assert first == old - timedelta(microseconds=1)  # genuinely old history reopens

    await _push_events(client, key, events)  # the re-push that used to relivelock
    again = await _db_pool.fetchval("SELECT curated_through FROM agents WHERE id = $1", cid)
    assert again == first


@pytest.mark.asyncio
async def test_mixed_batch_rewinds_only_to_the_genuinely_new_event(client: AsyncClient, _db_pool):
    """The shape a real engine capture actually arrives in: one batch carrying
    yesterday's transcript lines again *and* the new line that ends the task.
    The rewind must land on the fresh line alone. A guard that read the oldest
    instant in the batch instead of the oldest FRESH one would still drag the
    position back over every twin, which is the founder's stall in miniature.
    """
    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    cid = UUID(curator["id"])
    twins = [
        {
            "agent_name": "fusion",
            "event_type": "assistant_message",
            "content": "replayed transcript line A",
            "session_id": "fusion-task-mixed",
            "created_at": (BASE - timedelta(days=2)).isoformat(),
        },
        {
            "agent_name": "fusion",
            "event_type": "assistant_message",
            "content": "replayed transcript line B",
            "session_id": "fusion-task-mixed",
            "created_at": (BASE - timedelta(days=1)).isoformat(),
        },
    ]
    # Land the two identities in the feed below BASE, the way a prior capture did.
    await _db_pool.execute("UPDATE agents SET curated_through = $2 WHERE id = $1", cid, BASE)
    await _push_events(client, key, twins)

    # Re-park the lane as if the curator had since drained through BASE. Clearing
    # the event half is what makes the park a whole position — the same write the
    # landed rewind itself performs — and without it the watermark would still sit
    # under the fresh event below and no rewind could be observed at all.
    await _db_pool.execute(
        "UPDATE agents SET curated_through = $2, curated_through_event_id = NULL WHERE id = $1",
        cid,
        BASE,
    )

    fresh_at = BASE - timedelta(hours=6)
    await _push_events(
        client,
        key,
        twins
        + [
            {
                "agent_name": "fusion",
                "event_type": "task_completion",
                "content": "the task's terminal anchor, new in this capture",
                "session_id": "fusion-task-mixed",
                "created_at": fresh_at.isoformat(),
            }
        ],
    )

    moved = await _db_pool.fetchrow(
        "SELECT curated_through, curated_through_event_id FROM agents WHERE id = $1", cid
    )
    # Exactly one rewind, driven by the fresh line: the twins' older instants are
    # already in the feed and must not pull the position earlier than the new event.
    assert moved["curated_through"] == fresh_at - timedelta(microseconds=1)
    assert moved["curated_through_event_id"] is None


@pytest.mark.asyncio
async def test_folder_curator_is_not_at_the_ingest_s_leash(client: AsyncClient, _db_pool, pool):
    """An old event ingested into an unfiled session belongs to no project yet.
    It reopens the workspace curator as always — but must not touch a folder
    curator's position, or any unrelated push holds every project's drain."""
    key, uid = await _register(client)
    rozvrh = await _folder(client, key, "Rozvrh")
    await _file_session(client, key, uid, pool, "conv-rozvrh", rozvrh, "seminars on tuesday")
    curator = await agent_service.create_folder_curator(uid, UUID(rozvrh), "local", "qwen")
    internal = await agent_service.get_or_create_curator(uid)
    future = BASE + timedelta(days=1)
    await _db_pool.execute(
        "UPDATE agents SET curated_through = $2 WHERE id = $1", UUID(internal["id"]), future
    )

    await _push_events(
        client,
        key,
        [
            {
                "agent_name": "fusion",
                "event_type": "user_message",
                "content": "an old transcript in a session with no folder",
                "session_id": "fusion-task-loose",
                "created_at": (BASE - timedelta(hours=3)).isoformat(),
            }
        ],
    )

    folder_wm = await _db_pool.fetchval(
        "SELECT curated_through FROM agents WHERE id = $1", UUID(curator["id"])
    )
    assert folder_wm == BASE  # untouched
    workspace_wm = await _db_pool.fetchval(
        "SELECT curated_through FROM agents WHERE id = $1", UUID(internal["id"])
    )
    assert workspace_wm == BASE - timedelta(
        hours=3, microseconds=1
    )  # workspace rewinds as designed


@pytest.mark.asyncio
async def test_filing_old_sessions_reopens_the_folder_position(client: AsyncClient, _db_pool, pool):
    """The folder curator's promise — everything filed into the project gets
    read — is kept where filing happens: assigning a session whose events
    predate the watermark reopens the folder curator's position to them."""
    key, uid = await _register(client)
    rozvrh = await _folder(client, key, "Rozvrh")
    await _file_session(client, key, uid, pool, "conv-rozvrh", rozvrh, "seminars on tuesday")
    curator = await agent_service.create_folder_curator(uid, UUID(rozvrh), "local", "qwen")
    cid = UUID(curator["id"])
    assert await _db_pool.fetchval("SELECT curated_through FROM agents WHERE id = $1", cid) == BASE

    older = BASE - timedelta(hours=6)
    await _file_session(client, key, uid, pool, "conv-old", rozvrh, "the old kickoff", at=older)

    wm = await _db_pool.fetchval("SELECT curated_through FROM agents WHERE id = $1", cid)
    assert wm == older - timedelta(microseconds=1)
    backlog = await curation_service.curator_event_backlog(
        uid, INTERNAL, Position(wm), UUID(rozvrh)
    )
    assert backlog["distinct_events"] == 2  # both the filed history and the fresh event


@pytest.mark.asyncio
async def test_digest_model_travels_with_the_curator(client: AsyncClient, _db_pool, pool):
    """The two-phase knobs are configuration, not fate: set at create, retuned
    by PATCH, cleared by an explicit null — and never a nonsensical pair
    (a digest model needs a digest provider, and a folder curator's digest
    lives on the self-hosted endpoint like its main model)."""
    key, uid = await _register(client)
    rozvrh = await _folder(client, key, "Rozvrh")
    await _file_session(client, key, uid, pool, "conv-rozvrh", rozvrh, "seminars on tuesday")

    r = await client.post(
        "/api/v1/me/curators",
        json={
            "folder_id": rozvrh,
            "model_provider": "local",
            "model_id": "qwen",
            "digest_provider": "local",
            "digest_model_id": "qwen-fast",
        },
        headers=_auth(key),
    )
    assert r.status_code == 201, r.text
    curator = r.json()["curator"]
    assert curator["digest_provider"] == "local"
    assert curator["digest_model_id"] == "qwen-fast"

    r = await client.patch(
        f"/api/v1/me/curators/{curator['id']}",
        json={"digest_model_id": "other-fast"},
        headers=_auth(key),
    )
    assert r.status_code == 200
    assert r.json()["curator"]["digest_model_id"] == "other-fast"
    assert r.json()["curator"]["digest_provider"] == "local"  # absent, untouched

    # An explicit null drops the curator back to single-phase.
    r = await client.patch(
        f"/api/v1/me/curators/{curator['id']}",
        json={"digest_provider": None},
        headers=_auth(key),
    )
    assert r.status_code == 200
    assert r.json()["curator"]["digest_provider"] is None

    # Nonsensical pairs are refused at both doors.
    r = await client.post(
        "/api/v1/me/curators",
        json={"folder_id": rozvrh, "digest_model_id": "orphan"},
        headers=_auth(key),
    )
    assert r.status_code == 400
    r = await client.post(
        "/api/v1/me/curators",
        json={"folder_id": rozvrh, "digest_provider": "anthropic"},
        headers=_auth(key),
    )
    assert r.status_code == 400
    await client.patch(
        f"/api/v1/me/curators/{curator['id']}",
        json={"digest_provider": None},
        headers=_auth(key),
    )
    r = await client.patch(
        f"/api/v1/me/curators/{curator['id']}",
        json={"digest_provider": "anthropic"},
        headers=_auth(key),
    )
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_external_curator_refuses_a_second_model(client: AsyncClient, _db_pool):
    """The external feed is end-user material: a digest model would be a
    second processor of customer data. The API says no."""
    key, uid = await _register(client)
    internal = await agent_service.get_or_create_curator(uid)
    await _db_pool.execute(
        "UPDATE agents SET curator_wiki = 'external' WHERE id = $1", UUID(internal["id"])
    )
    r = await client.patch(
        f"/api/v1/me/curators/{internal['id']}",
        json={"digest_provider": "local"},
        headers=_auth(key),
    )
    assert r.status_code == 400

    # The workspace (internal, unbound) curator may use the hosters' providers.
    await _db_pool.execute(
        "UPDATE agents SET curator_wiki = 'internal' WHERE id = $1", UUID(internal["id"])
    )
    r = await client.patch(
        f"/api/v1/me/curators/{internal['id']}",
        json={"digest_provider": "anthropic"},
        headers=_auth(key),
    )
    assert r.status_code == 200
    assert r.json()["curator"]["digest_provider"] == "anthropic"


@pytest.mark.asyncio
async def test_two_phase_run_digests_then_writes_from_the_report(
    client: AsyncClient, _db_pool, pool, monkeypatch
):
    """The run the founder asked for: a fast model reads the scoped feed and
    reports extracts, then the curator's own model writes the wiki from the
    report — never rerunning the feed command itself. The digest turn lands in
    its own `agent-curate-` session so its transcript stays out of the feed."""

    async def fake_run_chat(user_id, owner_name, uid, session_id, message, **kwargs):
        calls.append((session_id, message, kwargs))
        return "EXTRACT: seminars moved to thursday (conv-rozvrh)" if len(calls) == 1 else "LOG"

    calls: list = []
    monkeypatch.setattr(sprite_agent_service, "run_chat", fake_run_chat)

    key, uid = await _register(client)
    rozvrh = await _folder(client, key, "Rozvrh")
    await _file_session(client, key, uid, pool, "conv-rozvrh", rozvrh, "seminars on tuesday")
    curator = await agent_service.create_folder_curator(
        uid, UUID(rozvrh), "local", "qwen", digest_provider="local", digest_model_id="qwen-fast"
    )
    agent = await agent_service.get_curator_by_id(UUID(curator["id"]))

    result = await sprite_agent_service.run_scheduled(agent, "20260102030405", position_of(agent))
    assert result == "LOG"

    assert len(calls) == 2
    digest_session, digest_prompt, digest_kwargs = calls[0]
    writer_session, writer_prompt, writer_kwargs = calls[1]

    assert digest_session.startswith(f"agent-curate-{curator['id']}-")
    assert digest_session.endswith("-digest")
    assert not writer_session.endswith("-digest")
    assert digest_kwargs["model_id"] == "qwen-fast"
    assert writer_kwargs["model_id"] == "qwen"

    assert "Digest the Curation Delta" in digest_prompt
    assert f"stash changes --folder {rozvrh}" in digest_prompt  # the same feed, fast model

    assert "## Digest report" in writer_prompt
    assert "EXTRACT: seminars moved to thursday" in writer_prompt
    assert f"stash changes --folder {rozvrh}" not in writer_prompt  # no rereading


@pytest.mark.asyncio
async def test_empty_digest_fails_the_run_before_the_writer(
    client: AsyncClient, _db_pool, pool, monkeypatch
):
    """A digest that yields nothing must fail the run — writing a wiki from an
    empty report would curate nothing and advance the watermark over
    everything, silently dropping the backlog."""

    async def fake_run_chat(user_id, owner_name, uid, session_id, message, **kwargs):
        calls.append(session_id)
        return "   "

    calls: list = []
    monkeypatch.setattr(sprite_agent_service, "run_chat", fake_run_chat)

    key, uid = await _register(client)
    rozvrh = await _folder(client, key, "Rozvrh")
    await _file_session(client, key, uid, pool, "conv-rozvrh", rozvrh, "seminars on tuesday")
    curator = await agent_service.create_folder_curator(
        uid, UUID(rozvrh), "local", "qwen", digest_provider="local", digest_model_id="qwen-fast"
    )
    agent = await agent_service.get_curator_by_id(UUID(curator["id"]))

    with pytest.raises(RuntimeError, match="no extracts"):
        await sprite_agent_service.run_scheduled(agent, "20260102030406", position_of(agent))
    assert len(calls) == 1  # the writer never ran


@pytest.mark.asyncio
async def test_folder_curator_without_model_selection_inherits(client: AsyncClient, _db_pool, pool):
    """Scope B's promise: a curator created with no model selection stores
    NULL/NULL/NULL — the same row shape the workspace curators carry — so its
    turns resolve on the shared path (the default curator model), not through
    a folder-curator branch. A selection without a provider is refused: the
    row would carry a pin that decides nothing and silently reads as someone
    having un-inherited it."""
    key, uid = await _register(client)
    rozvrh = await _folder(client, key, "Rozvrh")

    r = await client.post("/api/v1/me/curators", json={"folder_id": rozvrh}, headers=_auth(key))
    assert r.status_code == 201, r.text
    curator = r.json()["curator"]
    assert curator["model_provider"] is None
    assert curator["model_id"] is None
    assert curator["credential_id"] is None
    stored = await pool.fetchrow(
        "SELECT model_provider, model_id, credential_id FROM agents WHERE id = $1",
        UUID(curator["id"]),
    )
    assert stored["model_provider"] is None
    assert stored["model_id"] is None
    assert stored["credential_id"] is None

    # The provisioned workspace curator carries the identical shape — this is
    # the same resolution path, demonstrably not a new special case.
    workspace = await agent_service.get_or_create_curator(uid)
    assert workspace["model_provider"] is None

    # A dangling selection is refused at PATCH time too, and nothing lands.
    r = await client.patch(
        f"/api/v1/me/curators/{curator['id']}", json={"model_id": "qwen"}, headers=_auth(key)
    )
    assert r.status_code == 400
    r = await client.patch(
        f"/api/v1/me/curators/{curator['id']}",
        json={"credential_id": str(uuid4())},
        headers=_auth(key),
    )
    assert r.status_code == 400
    stored = await pool.fetchrow(
        "SELECT model_provider, model_id, credential_id FROM agents WHERE id = $1",
        UUID(curator["id"]),
    )
    assert stored["model_id"] is None
    assert stored["credential_id"] is None


@pytest.mark.asyncio
async def test_folder_curator_pin_and_digest_round_trip(
    client: AsyncClient, _db_pool, pool, monkeypatch
):
    """Explicit local + credential_id + digest fields: the pin survives later
    PATCHes (digest retunes must not silently drop the curator's box), and
    moving the pin moves the box."""
    monkeypatch.setattr(settings, "INTEGRATIONS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    key, uid = await _register(client)
    rozvrh = await _folder(client, key, "Rozvrh")
    box_a = await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(
            "http://box-a:11434/v1", "llama", WINDOW, thinking_format="none"
        ),
        name="box-a",
    )
    box_b = await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(
            "http://box-b:11434/v1", "qwen", WINDOW, thinking_format="none"
        ),
        name="box-b",
    )

    r = await client.post(
        "/api/v1/me/curators",
        json={
            "folder_id": rozvrh,
            "model_provider": "local",
            "model_id": "llama",
            "credential_id": str(box_a),
        },
        headers=_auth(key),
    )
    assert r.status_code == 201, r.text
    curator = r.json()["curator"]
    assert curator["credential_id"] == str(box_a)
    assert curator["model_id"] == "llama"

    # Retuning the digest leaves the endpoint pin exactly where it was.
    r = await client.patch(
        f"/api/v1/me/curators/{curator['id']}",
        json={"digest_provider": "local", "digest_model_id": "cheap"},
        headers=_auth(key),
    )
    assert r.status_code == 200, r.text
    assert r.json()["curator"]["credential_id"] == str(box_a)
    assert r.json()["curator"]["digest_model_id"] == "cheap"

    # Moving the pin moves the box — the id, not the model name, decides.
    r = await client.patch(
        f"/api/v1/me/curators/{curator['id']}",
        json={"credential_id": str(box_b)},
        headers=_auth(key),
    )
    assert r.status_code == 200, r.text
    assert r.json()["curator"]["credential_id"] == str(box_b)


@pytest.mark.asyncio
async def test_folder_curator_refuses_dangling_and_foreign_pins(
    client: AsyncClient, _db_pool, monkeypatch
):
    """Create-time refusals: credential_id without a model_provider, and a pin
    pointing at someone else's endpoint — saving either would only blow up at
    the next run, when the cause is hardest to see."""
    monkeypatch.setattr(settings, "INTEGRATIONS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    key, uid = await _register(client)
    other_key, other_uid = await _register(client)
    rozvrh = await _folder(client, key, "Rozvrh")
    foreign = await agent_auth.store_credential(
        other_uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(
            "http://not-yours:11434/v1", "llama", WINDOW, thinking_format="none"
        ),
        name="not-yours",
    )

    r = await client.post(
        "/api/v1/me/curators",
        json={"folder_id": rozvrh, "credential_id": str(foreign)},
        headers=_auth(key),
    )
    assert r.status_code == 400  # dangling AND foreign

    r = await client.post(
        "/api/v1/me/curators",
        json={"folder_id": rozvrh, "model_provider": "local", "credential_id": str(foreign)},
        headers=_auth(key),
    )
    assert r.status_code == 400  # foreign, even with a provider

    r = await client.post(
        "/api/v1/me/curators",
        json={"folder_id": rozvrh, "model_id": "qwen"},
        headers=_auth(key),
    )
    assert r.status_code == 400  # model_id without a provider

    # Nothing half-saved: no curator row exists for the folder.
    listed = await client.get("/api/v1/me/curators", headers=_auth(key))
    assert listed.status_code == 200
    assert all(c["curator_folder_id"] is None for c in listed.json()["curators"])


async def _run_once_auth(uid, agent: dict, monkeypatch) -> agent_auth.RunAuth:
    """The RunAuth one scheduled run resolves, captured from the run itself.

    The resolver is spyred so the turn never executes: the spy records the
    selection the run actually passed and aborts the run the way a user with no
    credential would. A digest-less curator must make exactly one resolve — a
    second lookup would mean the plumbing was still paying for a phase the row
    never asked for. The recorded selection is then replayed through the REAL
    resolver, so the assertion lands on RunAuth bytes and not on kwargs."""
    calls: list[dict] = []
    real = agent_auth.resolve

    async def spy(user_id, prefer_provider=None, model_id=None, credential_id=None):
        calls.append(
            {
                "prefer_provider": prefer_provider,
                "model_id": model_id,
                "credential_id": credential_id,
            }
        )
        raise agent_auth.NeedsAuth

    monkeypatch.setattr(agent_auth, "resolve", spy)
    with pytest.raises(sprite_agent_service.NeedsAuth):
        await sprite_agent_service.run_scheduled(agent, "202601011200", position_of(agent))
    monkeypatch.setattr(agent_auth, "resolve", real)
    assert len(calls) == 1  # digest NULL: one phase, one resolve
    return await agent_auth.resolve(uid, **calls[0])


@pytest.mark.asyncio
async def test_an_inherited_curator_resolves_byte_equal_to_the_workspace_curator(
    client: AsyncClient, pool, monkeypatch
):
    """The founder's ruling as an assertion: a folder curator created with no
    model selection carries NULL/NULL/NULL — the workspace curator's own row
    shape — so its run must produce the identical RunAuth: harness, env, files,
    endpoint and model all equal. Both are captured through the scheduled-run
    entry point, so a folder-curator branch reintroduced later breaks here
    rather than silently shipping a second resolution path."""
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "sprites")
    monkeypatch.setattr(settings, "INTEGRATIONS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    key, uid = await _register(client)
    rozvrh = await _folder(client, key, "Rozvrh")
    r = await client.post("/api/v1/me/curators", json={"folder_id": rozvrh}, headers=_auth(key))
    assert r.status_code == 201, r.text
    inherited = await agent_service.get_curator_by_id(UUID(r.json()["curator"]["id"]))
    assert (inherited["model_provider"], inherited["model_id"], inherited["credential_id"]) == (
        None,
        None,
        None,
    )
    workspace = await agent_service.get_or_create_curator(uid)

    await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(
            "http://box-one:11434/v1", "llama", WINDOW, thinking_format="none"
        ),
        name="box-one",
    )

    inherited_auth = await _run_once_auth(uid, inherited, monkeypatch)
    workspace_auth = await _run_once_auth(uid, workspace, monkeypatch)
    assert inherited_auth == workspace_auth
    assert inherited_auth.harness is workspace_auth.harness
    assert inherited_auth.endpoint == "http://box-one:11434/v1"

    # An anthropic key aged to be the OLDEST credential wins for both rows: the
    # inherited curator special-cases no provider, least of all the self-hosted
    # endpoint folder curation was dogfooded against.
    anthropic = await agent_auth.store_credential(
        uid, "anthropic", "api_key", "sk-ant-test", name="anthropic"
    )
    await pool.execute(
        "UPDATE user_agent_credentials SET created_at = created_at - interval '1 day' "
        "WHERE id = $1",
        anthropic,
    )

    inherited_auth = await _run_once_auth(uid, inherited, monkeypatch)
    workspace_auth = await _run_once_auth(uid, workspace, monkeypatch)
    assert inherited_auth == workspace_auth
    assert inherited_auth.endpoint is None  # a key provider dials no box
    assert inherited_auth.env == {"ANTHROPIC_API_KEY": "sk-ant-test"}


@pytest.mark.asyncio
async def test_patching_every_selection_away_returns_a_curator_to_inheritance(
    client: AsyncClient, monkeypatch
):
    """The founder's escape hatch is a round trip, not a theory: pin a folder
    curator to one box and one model, then PATCH explicit nulls over all three
    and the run resolves exactly like the workspace curator's again. The digest
    gate survives the clear — a folder curator's second model still has to live
    on the local endpoint."""
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "sprites")
    monkeypatch.setattr(settings, "INTEGRATIONS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    key, uid = await _register(client)
    box = await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(
            "http://box-one:11434/v1", "llama", WINDOW, thinking_format="none"
        ),
        name="box-one",
    )
    rozvrh = await _folder(client, key, "Rozvrh")
    r = await client.post(
        "/api/v1/me/curators",
        json={
            "folder_id": rozvrh,
            "model_provider": "local",
            "model_id": "qwen",
            "credential_id": str(box),
        },
        headers=_auth(key),
    )
    assert r.status_code == 201, r.text
    curator_id = r.json()["curator"]["id"]

    r = await client.patch(
        f"/api/v1/me/curators/{curator_id}",
        json={"model_provider": None, "model_id": None, "credential_id": None},
        headers=_auth(key),
    )
    assert r.status_code == 200, r.text
    cleared = r.json()["curator"]
    assert (cleared["model_provider"], cleared["model_id"], cleared["credential_id"]) == (
        None,
        None,
        None,
    )

    agent = await agent_service.get_curator_by_id(UUID(curator_id))
    workspace = await agent_service.get_or_create_curator(uid)
    assert await _run_once_auth(uid, agent, monkeypatch) == await _run_once_auth(
        uid, workspace, monkeypatch
    )

    # Clearing the selection does not loosen the digest rule.
    r = await client.patch(
        f"/api/v1/me/curators/{curator_id}",
        json={"digest_provider": "anthropic"},
        headers=_auth(key),
    )
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_a_project_curator_in_an_activated_workspace_keeps_its_own_lane(
    client: AsyncClient, _db_pool, pool, monkeypatch
):
    """Which lane a curator runs on is the curator's shape, not its owner's CV.

    `activate` hands the workspace's scope account an External wiki, so a
    predicate that asks the owner sweeps in every curator that account owns: the
    two lanes scoped curation exists to isolate, and also the project curators
    the console pins to a self-hosted box. The founder's dogfood is that last
    case — rozvrh and saneca on local qwen, every run dying on "Scoped curation
    requires the backend ANTHROPIC_API_KEY" on a machine whose entire point is
    that it needs no backend key. A folder-bound curator reads one project's feed
    and writes one wiki folder, so the credential lane is the only lane it can
    run on, whichever account happens to own it.
    """
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "sprites")
    api_key, _, workspace = await _developer(client)
    scope = UUID(workspace["scope_user_id"])
    box = await _connected_box(client, api_key, workspace, monkeypatch)
    console = _console(api_key, workspace)
    rozvrh = await _folder(client, api_key, "Rozvrh", headers=console)
    await _file_session(
        client, api_key, scope, pool, "conv-rozvrh", rozvrh, "seminars on tuesday", headers=console
    )
    curator = await agent_service.create_folder_curator(
        scope, UUID(rozvrh), "local", "qwen", credential_id=box
    )
    agent = await agent_service.get_curator_by_id(UUID(curator["id"]))
    assert UUID(str(agent["user_id"])) == scope  # the account activate gave a wiki
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "")

    assert await scoped_curation_service.workspace_for_agent(agent) is None

    # The gate and the turn now agree on one box (STAS-552): the preflight names
    # the row's own pin, so the endpoint the beat dials is the endpoint the row
    # names, and the pin is asserted here on the gate call itself.
    calls: list[dict] = []
    real = agent_auth.resolve

    async def spy(user_id, prefer_provider=None, model_id=None, credential_id=None):
        calls.append(
            {
                "prefer_provider": prefer_provider,
                "model_id": model_id,
                "credential_id": credential_id,
            }
        )
        # A recorder that forwards. `require_run_auth` answers the metering
        # question off the RunAuth the resolver returned, so a spy that returned
        # nothing would turn this test's question into an attribute error on None.
        # Forwarding keeps the recorded arguments AND the real answer.
        return await real(
            user_id, prefer_provider=prefer_provider, model_id=model_id, credential_id=credential_id
        )

    monkeypatch.setattr(agent_auth, "resolve", spy)
    await scoped_curation_service.require_run_auth(agent)
    assert calls == [{"prefer_provider": "local", "model_id": "qwen", "credential_id": box}], (
        "the gate resolves the row's own pin, not the account default"
    )

    monkeypatch.setattr(agent_auth, "resolve", real)
    auth = await agent_auth.resolve(scope, **calls[0])
    assert auth.endpoint == BOX  # the founder's own box, not api.anthropic.com
    assert auth.model == "qwen"

    # And the turn it builds carries the row's pin, so the run cannot drift onto a
    # provider the row never chose.
    built: dict = {}

    async def capture_run_chat(user_id, owner_name, scope_user_id, session_id, message, **kwargs):
        built.update(kwargs)
        return "CURATED"

    monkeypatch.setattr(sprite_agent_service, "run_chat", capture_run_chat)
    outcome = await sprite_agent_service.run_scheduled(agent, "202601020304", position_of(agent))
    assert outcome == "CURATED"
    assert (built["model_provider"], built["model_id"], built["credential_id"]) == (
        "local",
        "qwen",
        box,
    ), "the lane runs on the endpoint and model its row names"

    # And the prompt the run sends is the project prompt, not the scoped one.
    _, prompt = await sprite_agent_service.build_scheduled_turn(agent, "2026-01-02T03-04")
    assert "stash changes" in prompt
    assert f"--folder {rozvrh}" in prompt


@pytest.mark.asyncio
async def test_the_two_scoped_lanes_stay_scoped_and_gated_on_a_provider(
    client: AsyncClient, _db_pool, sprite_exec, monkeypatch
):
    """The isolation a folder-lane fix must not leak.

    Two lanes are scoped, and both stay scoped with a local box connected to the
    same account — the box that makes them look runnable to any credential-first
    reading: the External-wiki curator, whose feed mixes every end user's
    transcripts, and the workspace's own internal curator, which a sprite could
    read across. Being scoped is the lane's, never the credential's; which
    provider a scoped run then answers to is the backend's configuration, so
    this stays a refusal only while the account has neither provider — the
    `sprite_exec` seam answers for a stack with no key and no reachable box, and
    test_llm_provider covers the box-connected branch. The internal lane still
    dispatches through the scoped path when the key is present."""
    api_key, _, workspace = await _developer(client)
    scope = UUID(workspace["scope_user_id"])
    await _connected_box(client, api_key, workspace, monkeypatch)
    external = await agent_service.get_curator_by_id(
        UUID((await agent_service.get_or_create_curator(scope, wiki="external"))["id"])
    )
    internal = await agent_service.get_curator_by_id(
        UUID((await agent_service.get_or_create_curator(scope))["id"])
    )
    assert (internal["curator_folder_id"], external["curator_wiki"]) == (None, "external")
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "")

    for lane, why in ((external, "cross-user material"), (internal, "the workspace's own memory")):
        scoped = await scoped_curation_service.workspace_for_agent(lane)
        assert str(scoped["id"]) == workspace["id"], why
        with pytest.raises(
            agent_auth.ProviderNotConfigured, match="Scoped curation requires the backend"
        ):
            await scoped_curation_service.require_run_auth(lane)

    runs: list[tuple[str, str, str]] = []

    async def scoped_run(
        agent,
        scoped_workspace,
        run_stamp,
        read_position,
        draining: bool = False,
        until: str | None = None,
    ):
        runs.append((str(agent["id"]), str(scoped_workspace["id"]), run_stamp))
        return "CURATED"

    monkeypatch.setattr(scoped_curation_service, "run", scoped_run)
    result = await sprite_agent_service.run_scheduled(
        internal, "20260102030405", position_of(internal)
    )
    assert result == "CURATED"
    assert runs == [(str(internal["id"]), workspace["id"], "20260102030405")]


@pytest.mark.asyncio
async def test_run_ceiling_round_trips_through_the_curators_api(
    client: AsyncClient, _db_pool, pool
):
    """The ceiling is a curator property the API writes, not one only an operator
    holding the environment can set.

    It is only a property of a lane that resolves one, so this row is the workspace
    curator of an activated developer account: the kind of curator whose run reads
    the number back. (A folder curator on a plain account used to stand in here, and
    the numbers it echoed were ones nothing on its lane ever read.) PATCH answers
    with both numbers because they mean different things - the one stored and the one
    the next run will use - and a list showing only the stored one would have an
    operator tuning a curator that was never reading it. An absent field must not
    silently clear what a previous save wrote, so clearing takes an explicit null, and
    the answer then names the deployment default the ceiling fell back to rather than
    leaving it blank."""
    key, _, workspace = await _developer(client)
    scope = UUID(workspace["scope_user_id"])
    console = _console(key, workspace)
    curator = await agent_service.get_or_create_curator(scope, wiki="external")
    url = f"/api/v1/me/curators/{curator['id']}"
    assert curator["turn_timeout_seconds"] is None
    assert curator["effective_turn_timeout_seconds"] == settings.AGENT_TURN_TIMEOUT_SECONDS

    saved = await client.patch(url, json={"turn_timeout_seconds": 900}, headers=console)
    assert saved.status_code == 200, saved.text
    assert (
        saved.json()["curator"]["turn_timeout_seconds"],
        saved.json()["curator"]["effective_turn_timeout_seconds"],
    ) == (900, 900)
    listed = {
        c["id"]: c
        for c in (await client.get("/api/v1/me/curators", headers=console)).json()["curators"]
    }[curator["id"]]
    assert (listed["turn_timeout_seconds"], listed["effective_turn_timeout_seconds"]) == (
        900,
        900,
    )

    # A save that names only the cadence leaves the stored ceiling where it is.
    other = await client.patch(url, json={"schedule_cron": "*/2 * * * *"}, headers=console)
    assert other.json()["curator"]["turn_timeout_seconds"] == 900

    # An explicit null falls back to the deployment default, and says which.
    cleared = await client.patch(url, json={"turn_timeout_seconds": None}, headers=console)
    assert cleared.json()["curator"]["turn_timeout_seconds"] is None
    assert (
        cleared.json()["curator"]["effective_turn_timeout_seconds"]
        == settings.AGENT_TURN_TIMEOUT_SECONDS
    )

    # A curator pinned to a local endpoint with no override gets the same default
    # every other lane gets: no provider earns a quiet second number.
    pinned = await client.patch(
        url, json={"model_provider": "local", "model_id": "qwen"}, headers=console
    )
    assert pinned.status_code == 200, pinned.text
    assert pinned.json()["curator"]["turn_timeout_seconds"] is None
    assert pinned.json()["curator"]["effective_turn_timeout_seconds"] == (
        settings.AGENT_TURN_TIMEOUT_SECONDS
    )


@pytest.mark.asyncio
async def test_a_ceiling_the_worker_would_beat_is_refused_and_changes_nothing(
    client: AsyncClient, _db_pool, pool, monkeypatch
):
    """The write path refuses a ceiling the beat would cut off, naming both numbers.

    A curator given 1800 would accept an operator's tuning, dispatch, and then be
    killed by the worker at 1500 with a result no one asked for; the refusal is the
    only place the mismatch is visible. The bound comes from
    `worker_turn_ceiling_seconds()`, which reads the celery conf rather than
    repeating a number here - which is the only way the two stay in step when a
    deployment raises its worker ceilings. The setup ceiling is written on a scoped
    lane because that is the lane the worker bound governs: a lane that resolves no
    ceiling is refused for a different reason, and the test below pins that one."""
    from backend.celery_app import celery, worker_turn_ceiling_seconds

    key, _, workspace = await _developer(client)
    scope = UUID(workspace["scope_user_id"])
    console = _console(key, workspace)
    curator_id = (await agent_service.get_or_create_curator(scope, wiki="external"))["id"]
    url = f"/api/v1/me/curators/{curator_id}"
    setup = await client.patch(url, json={"turn_timeout_seconds": 900}, headers=console)
    assert setup.status_code == 200, setup.text
    before = await agent_service.get_curator_by_id(UUID(curator_id))
    assert before["turn_timeout_seconds"] == 900

    ceiling = worker_turn_ceiling_seconds()
    refused = await client.patch(
        url,
        json={"schedule_cron": "*/2 * * * *", "turn_timeout_seconds": ceiling},
        headers=console,
    )
    assert refused.status_code == 400
    # The message quotes the number sent and the ceiling it ran into, since an
    # operator who typed 1500 needs to learn the live worker bound, not a rule of
    # thumb. And nothing at all was written: not the ceiling, not the cadence.
    assert str(ceiling) in refused.text and str(ceiling - 1) in refused.text
    untouched = await agent_service.get_curator_by_id(UUID(curator_id))
    assert untouched["turn_timeout_seconds"] == before["turn_timeout_seconds"]
    assert untouched["schedule_cron"] == before["schedule_cron"]

    for not_a_duration in (0, -5):
        assert (
            await client.patch(url, json={"turn_timeout_seconds": not_a_duration}, headers=console)
        ).status_code == 400

    # Raising the worker's own ceilings moves the bound, because it was never a
    # second copy of the number. The patch goes through the mapping, not attributes:
    # `celery.conf` is a ChainMap, so its keys never live in the instance dict, and
    # pytest's `setattr` teardown answers a found value with `delattr` on a key it
    # cannot delete. `setitem` is the same override with a teardown that restores.
    monkeypatch.setitem(celery.conf, "task_soft_time_limit", 3300)
    monkeypatch.setitem(celery.conf, "task_time_limit", 3600)
    assert worker_turn_ceiling_seconds() == 3300
    accepted = await client.patch(url, json={"turn_timeout_seconds": 3000}, headers=console)
    assert accepted.status_code == 200
    assert accepted.json()["curator"]["turn_timeout_seconds"] == 3000


@pytest.mark.asyncio
async def test_the_ceiling_readout_names_a_number_only_the_scoped_lane_reads(
    client: AsyncClient, _db_pool, pool
):
    """One account, two curator lanes, and the readout answers differently for each.

    The ceiling is resolved per lane and not per account: asked about the workspace
    curators and a folder curator of the SAME developer account, `workspace_for_agent`
    gives two different answers, so the account cannot be what explains the number.
    A folder row that quoted one would be quoting a number nothing on its lane ever
    reads - the exact lie this test is written to fail on."""
    key, _, workspace = await _developer(client)
    scope = UUID(workspace["scope_user_id"])
    console = _console(key, workspace)
    internal = await agent_service.get_or_create_curator(scope)
    scoped = await agent_service.get_or_create_curator(scope, wiki="external")
    rozvrh = await _folder(client, key, "Rozvrh", headers=console)
    folder = (
        await client.post("/api/v1/me/curators", json={"folder_id": rozvrh}, headers=console)
    ).json()["curator"]

    def rows(payload):
        return {c["id"]: c for c in payload["curators"]}

    listed = rows((await client.get("/api/v1/me/curators", headers=console)).json())
    # Activation had already provisioned the account's Memory curator, so this scope
    # has exactly the provisioned pair plus the project row this test created.
    assert set(listed) == {internal["id"], scoped["id"], folder["id"]}
    # The rows differ IN KIND: both workspace lanes answer with a number, the folder
    # lane declines to answer with one at all.
    assert (listed[internal["id"]]["effective_turn_timeout_seconds"]) == (
        settings.AGENT_TURN_TIMEOUT_SECONDS
    )
    assert listed[scoped["id"]]["effective_turn_timeout_seconds"] == (
        settings.AGENT_TURN_TIMEOUT_SECONDS
    )
    assert listed[folder["id"]]["effective_turn_timeout_seconds"] is None

    tuned = await client.patch(
        f"/api/v1/me/curators/{scoped['id']}",
        json={"turn_timeout_seconds": 900},
        headers=console,
    )
    assert tuned.status_code == 200, tuned.text
    listed = rows((await client.get("/api/v1/me/curators", headers=console)).json())
    assert listed[scoped["id"]]["effective_turn_timeout_seconds"] == 900
    assert listed[internal["id"]]["effective_turn_timeout_seconds"] == (
        settings.AGENT_TURN_TIMEOUT_SECONDS
    )
    assert listed[folder["id"]]["effective_turn_timeout_seconds"] is None

    # The negative half, read off the folder row's own payload: neither the number
    # its account just stored nor the deployment default reaches the ceiling field,
    # and nothing was stored on that row either.
    folder_ceiling = listed[folder["id"]]["effective_turn_timeout_seconds"]
    assert folder_ceiling is None
    assert str(folder_ceiling) not in ("900", str(settings.AGENT_TURN_TIMEOUT_SECONDS))
    assert listed[folder["id"]]["turn_timeout_seconds"] is None


@pytest.mark.asyncio
async def test_a_lane_that_ignores_the_ceiling_refuses_the_write(
    client: AsyncClient, _db_pool, pool
):
    """Storing a ceiling a lane will never read is refused, and that is all the rule touches.

    The second half is the point of the test: the refusal is confined to the ceiling
    key, so the row that cannot take a ceiling still takes every knob it always had.
    Without it, a broad validation rule would quietly idle a project's curator."""
    key, _, workspace = await _developer(client)
    console = _console(key, workspace)
    rozvrh = await _folder(client, key, "Rozvrh", headers=console)
    folder = (
        await client.post("/api/v1/me/curators", json={"folder_id": rozvrh}, headers=console)
    ).json()["curator"]
    url = f"/api/v1/me/curators/{folder['id']}"

    refused = await client.patch(url, json={"turn_timeout_seconds": 900}, headers=console)
    assert refused.status_code == 400
    assert "no run ceiling" in refused.text
    assert (await agent_service.get_curator_by_id(UUID(folder["id"])))[
        "turn_timeout_seconds"
    ] is None

    cadence = await client.patch(url, json={"schedule_cron": "*/2 * * * *"}, headers=console)
    assert cadence.status_code == 200, cadence.text
    assert (await agent_service.get_curator_by_id(UUID(folder["id"])))["schedule_cron"] == (
        "*/2 * * * *"
    )


@pytest.mark.asyncio
async def test_an_account_without_an_external_wiki_resolves_no_ceiling(
    client: AsyncClient, _db_pool, pool
):
    """The other lane that resolves no ceiling: a workspace curator whose account has
    never activated a developer workspace.

    No folder guard explains this row's answer - it is a provisioned workspace curator.
    The account has no External wiki for a scoped run to fold into, so it has no
    scoped run at all, and its curators run on the chat path, where the only wall is
    the worker's task limit. This is the row that would otherwise quote the deployment
    default and send an operator tuning a number their runs never approach."""
    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    assert curator["curator_folder_id"] is None
    assert curator["effective_turn_timeout_seconds"] is None

    refused = await client.patch(
        f"/api/v1/me/curators/{curator['id']}",
        json={"turn_timeout_seconds": 900},
        headers=_auth(key),
    )
    assert refused.status_code == 400
    assert "no run ceiling" in refused.text
    after = await agent_service.get_curator_by_id(UUID(curator["id"]))
    assert after["turn_timeout_seconds"] is None
    assert after["effective_turn_timeout_seconds"] is None


@pytest.mark.asyncio
async def test_a_folder_curator_mid_drain_reports_where_its_drain_stands(client, pool):
    """The founder's backfill is one folder at a time, and the row must show it.

    A folder curator with a month of history behind it is the lane this card was
    opened on: `GET /me/curators` counted from `curated_through`, an instant that
    cannot move until `finish_drain` adopts the drain at the very end, so day 1 and
    day 30 of the same backfill rendered the same number. The seed is the
    discriminating one — watermark past the events, drain behind them — and folder
    scoping is asserted in the same breath, because a readout that widened the
    scope would look like progress and be a lie.
    """
    key, uid = await _register(client)
    rozvrh = await _folder(client, key, "Rozvrh")
    other = await _folder(client, key, "Other")
    await _file_session(client, key, uid, pool, "conv-drain", rozvrh, "seminars on tuesday")
    await _file_session(client, key, uid, pool, "conv-outside", other, "not this project")

    r = await client.post(
        "/api/v1/me/curators",
        json={"folder_id": rozvrh, "model_provider": "local", "model_id": "qwen"},
        headers=_auth(key),
    )
    assert r.status_code == 201, r.text
    curator_id = UUID(r.json()["curator"]["id"])

    drain_at = BASE - timedelta(days=30)
    await pool.execute(
        "UPDATE agents SET curated_through = $2, curated_through_event_id = NULL,"
        " drain_through = $3, drain_cursor = '{}'::jsonb WHERE id = $1",
        curator_id,
        BASE + timedelta(days=1),
        drain_at,
    )

    r = await client.get("/api/v1/me/curators", headers=_auth(key))
    assert r.status_code == 200
    entry = {c["id"]: c for c in r.json()["curators"]}[str(curator_id)]

    assert entry["event_backlog"]["draining"] is True
    assert datetime.fromisoformat(entry["event_backlog"]["read_from"]) == drain_at
    # Only this folder's event, though the other folder holds one at the same instant.
    assert entry["event_backlog"]["distinct_events"] == 1

    # The figure the route used to publish, on these same rows and the same folder.
    stored = await agent_service.get_curator_by_id(curator_id)
    assert await curation_service.curator_event_backlog(
        uid, INTERNAL, position_of(stored), curator_id
    ) == {"distinct_events": 0, "raw_rows": 0, "distinct_sessions": 0}


SEAM = BASE + timedelta(minutes=20)


@pytest.mark.asyncio
async def test_changes_endpoint_closes_a_window_at_its_upper_edge(
    client: AsyncClient, _db_pool, pool
):
    """`--until` arrives here as the part's closing edge: the feed and the
    backlog exclude exactly the rows past it (and admit the row sitting on it —
    `<=`); a bound with no `since` is refused the way `since_event` is, a bound
    at or before `since` describes no window, and a malformed one is a 400 the
    way no malformed input has ever been a 500 on a route an agent drives."""
    key, uid = await _register(client)
    await _push_events(
        client,
        key,
        [
            {
                "agent_name": "heavi-chat",
                "event_type": "user_message",
                "content": f"w{i}",
                "session_id": "conv-window",
                "created_at": (BASE + timedelta(minutes=10 * i)).isoformat(),
            }
            for i in range(4)
        ],
    )

    r = await client.get(
        "/api/v1/me/changes",
        params={"wiki": "internal", "since": OLD.isoformat(), "until": SEAM.isoformat()},
        headers=_auth(key),
    )
    assert r.status_code == 200
    feed = r.json()
    assert feed["counts"]["history"] == 3  # the row on the edge is inside: `<=`
    assert feed["event_backlog"]["distinct_events"] == 3

    # No bound, no change: the open-ended read serves all four.
    r = await client.get(
        "/api/v1/me/changes",
        params={"wiki": "internal", "since": OLD.isoformat()},
        headers=_auth(key),
    )
    assert r.status_code == 200
    assert r.json()["counts"]["history"] == 4
    assert r.json()["event_backlog"]["distinct_events"] == 4

    r = await client.get(
        "/api/v1/me/changes",
        params={"wiki": "internal", "until": SEAM.isoformat()},
        headers=_auth(key),
    )
    assert r.status_code == 400
    assert "since" in r.json()["detail"]

    r = await client.get(
        "/api/v1/me/changes",
        params={"wiki": "internal", "since": SEAM.isoformat(), "until": BASE.isoformat()},
        headers=_auth(key),
    )
    assert r.status_code == 400
    assert "after" in r.json()["detail"]

    r = await client.get(
        "/api/v1/me/changes",
        params={"wiki": "internal", "since": OLD.isoformat(), "until": "last-tuesday"},
        headers=_auth(key),
    )
    assert r.status_code == 400
    assert "ISO" in r.json()["detail"]


@pytest.mark.asyncio
async def test_the_curators_list_answers_who_answers_a_scoped_lane(
    client: AsyncClient, _db_pool, monkeypatch
):
    """The envelope's scoped_lane block, pure: the describer never probes.

    Two shapes. The deployment's named endpoint answers, and the block says so with
    the address and the model it named. An account that marked a default endpoint with
    no deployment endpoint named is refused, in the guard's own sentence -- the one
    that now names SCOPED_MODEL_ENDPOINT as the lever.
    """
    monkeypatch.setattr(settings, "INTEGRATIONS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    _key, uid = await _register(client)

    # The deployment-endpoint shape.
    monkeypatch.setattr(settings, "SCOPED_MODEL_ENDPOINT", "http://deploy-box.lan:8000/v1")
    monkeypatch.setattr(settings, "SCOPED_MODEL_ID", "qwen3-coder")
    monkeypatch.setattr(settings, "SCOPED_MODEL_API_KEY", None)
    r = await client.get("/api/v1/me/curators", headers=_auth(_key))
    assert r.status_code == 200
    lane = r.json()["scoped_lane"]
    assert lane["origin"] == "deployment_endpoint"
    assert lane["endpoint"] == "http://deploy-box.lan:8000/v1"
    assert lane["model_id"] == "qwen3-coder"
    assert lane["detail"]
    assert lane["inherit_label"]

    # The refused shape: the account marked a default, the deployment named nothing.
    monkeypatch.setattr(settings, "SCOPED_MODEL_ENDPOINT", None)
    monkeypatch.setattr(settings, "SCOPED_MODEL_ID", None)
    credential_id = await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(
            "http://acct-box.lan:8000/v1", "qwen", 32768, thinking_format="none"
        ),
        name="acct-box",
    )
    await agent_auth.set_default_local_credential(uid, credential_id)
    r = await client.get("/api/v1/me/curators", headers=_auth(_key))
    assert r.status_code == 200
    lane = r.json()["scoped_lane"]
    assert lane["origin"] == "refused"
    assert "SCOPED_MODEL_ENDPOINT" in lane["detail"]


# ---------------------------------------------------------------------------
# STAS-540: the per-curator drain control. One dispatch of the existing task,
# refused before dispatch in the order the route's docstring names.
# ---------------------------------------------------------------------------


async def _folder_curator(client: AsyncClient, key: str, name: str = "Rozvrh") -> dict:
    """Create a folder curator through the API and return its row."""
    folder_id = await _folder(client, key, name)
    r = await client.post("/api/v1/me/curators", json={"folder_id": folder_id}, headers=_auth(key))
    assert r.status_code == 201, r.text
    return r.json()["curator"]


@pytest.mark.asyncio
async def test_drain_route_refuses_before_dispatching_anything(client, pool, monkeypatch):
    """Every refusal names its cause and dispatches nothing.

    The ordering is the route's contract: a lane with two problems gets the
    runnability sentence before the allowance one, and neither refusal charges.
    The unrunnable refusals are the point of the whole route — a flagged account's
    scoped lane would otherwise accept a press and die inside the worker at
    `require_cross_account_lane`, the same guard asked here.
    """
    from backend.tasks import agent_schedules

    key, uid = await _register(client)
    dispatched: list = []
    monkeypatch.setattr(
        agent_schedules.run_curator_now,
        "delay",
        lambda *a, **kw: dispatched.append((a, kw)),
    )

    # Unknown lane -> 404.
    r = await client.post(f"/api/v1/me/curators/{uuid4()}/drain", headers=_auth(key))
    assert r.status_code == 404

    # A lane owned by another scope -> 404, the same shape the PATCH/DELETE use.
    other_key, other_uid = await _register(client)
    other_curator = await agent_service.get_or_create_curator(other_uid)
    r = await client.post(f"/api/v1/me/curators/{other_curator['id']}/drain", headers=_auth(key))
    assert r.status_code == 404

    # Unrunnable lane: the guard's own sentence, at the guard's own status.
    async def needs_auth(agent, **kwargs):
        raise agent_auth.NeedsAuth("no credential answers for this lane")

    async def not_configured(agent, **kwargs):
        raise agent_auth.ProviderNotConfigured("the pinned endpoint is gone")

    curator = await _folder_curator(client, key)
    monkeypatch.setattr(scoped_curation_service, "require_run_auth", needs_auth)
    r = await client.post(f"/api/v1/me/curators/{curator['id']}/drain", headers=_auth(key))
    assert r.status_code == 402
    assert "Connect a Claude, Codex, or OpenRouter key" in r.json()["detail"]
    monkeypatch.setattr(scoped_curation_service, "require_run_auth", not_configured)
    r = await client.post(f"/api/v1/me/curators/{curator['id']}/drain", headers=_auth(key))
    assert r.status_code == 503
    assert r.json()["detail"] == "the pinned endpoint is gone"

    # Allowance spent -> 402 with the allowance sentence, after the runnability
    # answer says the run would charge the platform.
    async def metered(agent, **kwargs):
        return True

    monkeypatch.setattr(scoped_curation_service, "require_run_auth", metered)
    await pool.execute(
        "UPDATE agents SET month_run_count = $2,"
        " month_run_anchor = date_trunc('month', now())::date WHERE id = $1",
        UUID(curator["id"]),
        settings.FREE_CURATOR_RUNS_PER_MONTH,
    )
    from backend.services import billing_service

    async def not_pro(user_id):
        return False

    monkeypatch.setattr(billing_service, "is_pro", not_pro)
    r = await client.post(f"/api/v1/me/curators/{curator['id']}/drain", headers=_auth(key))
    assert r.status_code == 402
    assert "sleep-time curator runs per month" in r.json()["detail"]

    # Nothing was dispatched by any refusal above.
    assert dispatched == []


@pytest.mark.asyncio
async def test_drain_route_refuses_a_caught_up_lane_quoting_its_zero(client, pool, monkeypatch):
    """A press on a lane with nothing pending is refused, with the row's own number.

    The danger the gate closes: `_run_curator_locked` skips `_plan_backlog_drain`
    precisely for `full_history`, so a caught-up lane re-reads its whole corpus
    from `DRAIN_BEGINNING`. The refused number is the folder-aware readout's
    `distinct_events` — the number the row shows — never `has_changes_since` at
    the watermark.
    """
    from backend.tasks import agent_schedules

    key, uid = await _register(client)
    dispatched: list = []
    monkeypatch.setattr(
        agent_schedules.run_curator_now,
        "delay",
        lambda *a, **kw: dispatched.append((a, kw)),
    )

    async def unmetered(agent, **kwargs):
        return False

    monkeypatch.setattr(scoped_curation_service, "require_run_auth", unmetered)
    curator = await _folder_curator(client, key)
    r = await client.post(f"/api/v1/me/curators/{curator['id']}/drain", headers=_auth(key))
    assert r.status_code == 409
    assert "0 unread events" in r.json()["detail"]
    assert dispatched == []


@pytest.mark.asyncio
async def test_drain_route_accepts_a_lane_with_a_backlog_and_a_drain_in_flight(
    client, pool, monkeypatch
):
    """The two accepted shapes: a backlog to read, and a drain already open.

    The caught-up-but-draining lane is accepted because that press RESUMES the
    pair it finds instead of seeding a fresh drain — refusing it would strand a
    lane mid-descent. This is the `draining` conjunct, the clause most likely to
    be "simplified" away later; the test is why it stays.
    """
    from backend.tasks import agent_schedules

    key, uid = await _register(client)
    dispatched: list = []
    monkeypatch.setattr(
        agent_schedules.run_curator_now,
        "delay",
        lambda *a, **kw: dispatched.append((a, kw)),
    )

    async def unmetered(agent, **kwargs):
        return False

    monkeypatch.setattr(scoped_curation_service, "require_run_auth", unmetered)

    # A caught-up lane with an open drain: nothing pending, draining true.
    curator = await _folder_curator(client, key, "Draining")
    await pool.execute(
        'UPDATE agents SET drain_cursor = \'{"partial": {"file:1": 10}}\'::jsonb WHERE id = $1',
        UUID(curator["id"]),
    )
    r = await client.post(f"/api/v1/me/curators/{curator['id']}/drain", headers=_auth(key))
    assert r.status_code == 202
    assert r.json() == {"status": "draining", "agent_id": curator["id"]}

    # A lane with a backlog: the accepted press dispatches the existing task with
    # `full_history=True` and the `metered` answer it resolved, and passes no
    # `catchup` and no `platform_initiated` — the operator is the trigger.
    dispatched.clear()
    folder_id = await _folder(client, key, "Rozvrh")
    r = await client.post("/api/v1/me/curators", json={"folder_id": folder_id}, headers=_auth(key))
    assert r.status_code == 201, r.text
    curator = r.json()["curator"]
    await _file_session(
        client, key, uid, pool, f"sess-drain-{uuid4()}", folder_id, "x" * 200, at=BASE
    )
    r = await client.post(f"/api/v1/me/curators/{curator['id']}/drain", headers=_auth(key))
    assert r.status_code == 202
    assert len(dispatched) == 1
    ((args, kwargs),) = dispatched
    assert args == (curator["id"],)
    assert kwargs == {"full_history": True, "metered": False}


@pytest.mark.asyncio
async def test_every_curator_row_carries_the_readout_and_an_unfeedable_row_says_so(
    client, pool, monkeypatch
):
    """The drain control is on every row, so every countable row carries its number.

    A row whose wiki names no feed (`test_curator_no_credential_signal.py`'s
    `wiki="team"` shape) is skipped BY NAME: it answers `backlog_unmeasurable` and
    no `event_backlog`, so the client says "nothing counted for this row" instead
    of "counted, and found nothing". A widened loop that asked every row's
    backlog would 500 that whole page at `_feed_conditions`' ValueError.
    """
    key, uid = await _register(client)
    folder_id = await _folder(client, key, "Rozvrh")
    r = await client.post("/api/v1/me/curators", json={"folder_id": folder_id}, headers=_auth(key))
    assert r.status_code == 201
    await _file_session(
        client, key, uid, pool, f"sess-rows-{uuid4()}", folder_id, "x" * 100, at=BASE
    )
    # The landmine row: a curator whose wiki names no feed.
    await agent_service.get_or_create_curator(uid, wiki="team")

    r = await client.get("/api/v1/me/curators", headers=_auth(key))
    assert r.status_code == 200
    rows = {row["id"]: row for row in r.json()["curators"]}
    counted = rows[next(i for i, row in rows.items() if row["curator_folder_id"])]
    backlog = counted["event_backlog"]
    assert backlog is not None
    assert backlog["distinct_events"] >= 1
    # The estimate rides the same readout: nullable, but present as a key either way.
    assert "drain_estimate" in backlog
    # The workspace row carries the readout too: the control is on every row, and a
    # scoped or workspace lane is a legitimate drain target.
    workspace_row = rows[next(i for i, row in rows.items() if row["curator_folder_id"] is None)]
    assert workspace_row["event_backlog"] is not None
    uncounted = rows[next(i for i, row in rows.items() if row["curator_wiki"] == "team")]
    assert "event_backlog" not in uncounted
    assert uncounted["backlog_unmeasurable"]


@pytest.mark.asyncio
async def test_drain_press_chain_shape_re_dispatches_an_unmetered_catchup_pass(
    client, pool, sprite_exec, monkeypatch
):
    """The chain shape's second hop: `metered=False, platform_initiated=True,
    catchup=True, countdown=15` — the dispatch `_queue_curator_catchup`'s tail
    makes, untouched by this card.

    Driven as a personal lane resuming an un-parted serial pair (a folder
    curator with `drain_through` set and no plan): the pass commits its drain
    and the chain answers the next hop. The metering split is what the operator's
    Build list asks about — the press's own dispatch charged nothing after it,
    because the platform is the trigger for the follow-on.
    """
    from backend.tasks import agent_schedules

    key, uid = await _register(client)
    curator = await _folder_curator(client, key)
    await pool.execute(
        "UPDATE agents SET drain_through = $2, drain_cursor = '{}'::jsonb WHERE id = $1",
        UUID(curator["id"]),
        BASE,
    )
    await _file_session(
        client,
        key,
        uid,
        pool,
        f"sess-chain-{uuid4()}",
        curator["curator_folder_id"],
        "x" * 200,
        at=BASE + timedelta(hours=1),
    )

    async def unmetered(agent, **kwargs):
        return False

    async def yes(*args, **kwargs):
        return True

    monkeypatch.setattr(scoped_curation_service, "require_run_auth", unmetered)
    # The pending-input question is the chain's, not this test's subject: the lane
    # owes another pass, which is the shape the hop exists for.
    monkeypatch.setattr(agent_schedules, "_pending_input", yes)
    hops: list = []
    monkeypatch.setattr(
        agent_schedules.run_curator_now, "apply_async", lambda **kw: hops.append(kw)
    )

    await agent_schedules._run_curator_now(UUID(curator["id"]), full_history=True, metered=False)

    assert len(hops) == 1, f"the chain did not hop: {hops}"
    assert hops[0]["kwargs"] == {"metered": False, "platform_initiated": True, "catchup": True}
    assert hops[0]["countdown"] == 15


@pytest.mark.asyncio
async def test_a_switched_off_lane_stops_its_chain_at_curator_off(
    client, pool, sprite_exec, monkeypatch
):
    """The switched-off curator's press still runs its one pass, then stops visibly.

    The off-guard is keyed on the trigger and not on the schedule, so the press's
    own pass runs (the operator is the trigger), and the chain's next hop then
    stops at `guard=curator_off` — recorded on the row, which is the whole point
    of the column: the stop reaches Settings instead of only the worker log.
    """
    from backend.tasks import agent_schedules

    key, uid = await _register(client)
    curator = await _folder_curator(client, key)
    await pool.execute(
        "UPDATE agents SET run_mode = 'chat', drain_through = $2,"
        " drain_cursor = '{}'::jsonb WHERE id = $1",
        UUID(curator["id"]),
        BASE,
    )
    await _file_session(
        client,
        key,
        uid,
        pool,
        f"sess-off-{uuid4()}",
        curator["curator_folder_id"],
        "x" * 200,
        at=BASE + timedelta(hours=1),
    )

    async def unmetered(agent, **kwargs):
        return False

    async def yes(*args, **kwargs):
        return True

    monkeypatch.setattr(scoped_curation_service, "require_run_auth", unmetered)
    monkeypatch.setattr(agent_schedules, "_pending_input", yes)
    hops: list = []
    monkeypatch.setattr(
        agent_schedules.run_curator_now, "apply_async", lambda **kw: hops.append(kw)
    )

    await agent_schedules._run_curator_now(UUID(curator["id"]), full_history=True, metered=False)

    assert hops == [], "a switched-off lane chained its next pass"
    row = await agent_service.get_agent_by_id(UUID(curator["id"]))
    assert row["chain_stop_guard"] == "curator_off"
    assert row["chain_stop_at"] is not None


@pytest.mark.asyncio
async def test_drain_press_planned_shape_dispatches_parts_unmetered(
    client, pool, sprite_exec, monkeypatch
):
    """The planned-drain shape — what a press on a folder curator actually meets.

    A folder curator with no drain pair yet enters the planned-drain branch, and
    the parts are dispatched by the coordinator with `metered=False` and no beat
    and no cron: the operator's own `drain part=` lines are this shape. The
    coordinator reads no `run_mode`, so a switched-off curator's parts keep coming
    too — correction 3's truth, pinned here instead of the behaviour the plan
    assumed. No guard token is written on this shape and none may be invented.
    """
    from backend.tasks import agent_schedules

    key, uid = await _register(client)
    curator = await _folder_curator(client, key)
    await _file_session(
        client,
        key,
        uid,
        pool,
        f"sess-parts-{uuid4()}",
        curator["curator_folder_id"],
        "x" * 200,
        at=BASE,
    )
    await pool.execute("UPDATE agents SET run_mode = 'chat' WHERE id = $1", UUID(curator["id"]))

    parts: list = []
    monkeypatch.setattr(
        agent_schedules.run_curator_part, "apply_async", lambda **kw: parts.append(kw)
    )

    await agent_schedules._run_curator_now(UUID(curator["id"]), full_history=True, metered=False)

    assert parts, "the coordinator dispatched no part"
    assert all(kw["kwargs"] == {"metered": False} for kw in parts)
    row = await agent_service.get_agent_by_id(UUID(curator["id"]))
    assert row["chain_stop_guard"] is None, "a planned drain wrote a chain guard token"
