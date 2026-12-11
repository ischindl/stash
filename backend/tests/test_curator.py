"""The daily Memory curator: provisioning, change feed, cost gate, prompt."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import asyncpg
import pytest
from httpx import AsyncClient

from backend.services import (
    agent_service,
    alert_service,
    curation_service,
    prompts,
    session_folder_service,
)
from backend.services.curation_service import NEVER, Position

from .conftest import unique_name
from .test_source_sync_claims import _configure_alerts


async def _register(client: AsyncClient) -> tuple[str, UUID]:
    r = await client.post(
        "/api/v1/users/register",
        json={"name": unique_name("cur"), "password": "securepassword1"},
    )
    return r.json()["api_key"], UUID(r.json()["id"])


def _auth(k: str) -> dict:
    return {"Authorization": f"Bearer {k}"}


@pytest.mark.asyncio
async def test_curator_provisioned_reserved_and_due(client: AsyncClient, _db_pool):
    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    assert curator["is_curator"] and curator["run_mode"] == "scheduled"
    assert curator["schedule_cron"] and curator["schedule_prompt"] is None
    # Seeded baseline + watermark (backfill), so the cron can become due and
    # the first run bootstraps from real history — not NULL.
    assert curator["last_run_at"] is not None
    assert curator["curated_through"] is not None
    # Idempotent — same row on second call.
    again = await agent_service.get_or_create_curator(uid)
    assert again["id"] == curator["id"]


@pytest.mark.asyncio
async def test_watermark_pair_accepts_a_whole_instant(client: AsyncClient, _db_pool):
    """Migration 0242: the event half is a nullable uuid column, and NULL there is
    a complete position — the instant alone, every event at it behind — which is
    what every watermark stored before the column existed. That reading is why the
    migration backfills nothing and why this legal write needs no event id."""
    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    await _db_pool.execute(
        "UPDATE agents SET curated_through = $2, curated_through_event_id = NULL WHERE id = $1",
        UUID(curator["id"]),
        datetime(2026, 1, 1, tzinfo=UTC),
    )
    stored = await _db_pool.fetchrow(
        "SELECT curated_through, curated_through_event_id FROM agents WHERE id = $1",
        UUID(curator["id"]),
    )
    assert stored["curated_through"] == datetime(2026, 1, 1, tzinfo=UTC)
    assert stored["curated_through_event_id"] is None


@pytest.mark.asyncio
async def test_watermark_pair_rejects_an_event_with_no_instant(client: AsyncClient, _db_pool):
    """The pair's CHECK: an event id at no instant is a half-written position, not
    a position that bounds nothing. Every reader may treat the two columns as one
    value only because no row can hold half of it."""
    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    with pytest.raises(asyncpg.CheckViolationError):
        await _db_pool.execute(
            "UPDATE agents SET curated_through = NULL, curated_through_event_id = $2 WHERE id = $1",
            UUID(curator["id"]),
            uuid4(),
        )


@pytest.mark.asyncio
async def test_curator_cannot_be_deleted(client: AsyncClient):
    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    r = await client.delete(f"/api/v1/me/agents/{curator['id']}", headers=_auth(key))
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_curator_schedule_turns_off_and_back_on(client: AsyncClient, _db_pool):
    """The off switch for users who curate locally (e.g. Chainbase): run_mode
    'chat' takes the curator out of the beat's pickup so the nightly cloud run
    can't fire mid-work, while the watermark survives so nothing un-curated is
    lost when the schedule comes back on."""
    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)

    r = await client.patch(
        f"/api/v1/me/agents/{curator['id']}", json={"run_mode": "chat"}, headers=_auth(key)
    )
    assert r.status_code == 200
    off = r.json()
    assert off["run_mode"] == "chat"
    # The cron baseline clears; the delta watermark stays.
    assert off["last_run_at"] is None
    assert datetime.fromisoformat(off["curated_through"]) == curator["curated_through"]
    assert curator["id"] not in {a["id"] for a in await agent_service.list_scheduled()}

    r = await client.patch(
        f"/api/v1/me/agents/{curator['id']}", json={"run_mode": "scheduled"}, headers=_auth(key)
    )
    assert r.status_code == 200
    on = r.json()
    assert on["run_mode"] == "scheduled"
    # Baseline re-seeds to now, so the schedule resumes at the next cron tick
    # rather than firing immediately for the paused window.
    assert on["last_run_at"] is not None
    assert curator["id"] in {a["id"] for a in await agent_service.list_scheduled()}


@pytest.mark.asyncio
async def test_curator_only_run_mode_is_editable(client: AsyncClient):
    """The curator is reserved: its staggered cron, name, and prompt are
    Stash-managed. A PATCH touching anything but run_mode is refused."""
    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    r = await client.patch(
        f"/api/v1/me/agents/{curator['id']}",
        json={"schedule_cron": "0 9 * * *"},
        headers=_auth(key),
    )
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_curator_provisioned_at_signup(client: AsyncClient):
    """Every account gets sleep-time curation from day one — including
    API-key-only production integrations that never touch chat or channels."""
    key, uid = await _register(client)
    agents = (await client.get("/api/v1/me/agents", headers=_auth(key))).json()["agents"]
    assert any(a["is_curator"] for a in agents)


@pytest.mark.asyncio
async def test_has_changes_and_feed_exclude_memory(client: AsyncClient, _db_pool):
    key, uid = await _register(client)
    old = datetime(2020, 1, 1, tzinfo=UTC)

    # A page in Files counts as a change.
    await client.post(
        "/api/v1/me/pages/new",
        json={"name": "Notes", "content": "a real note"},
        headers=_auth(key),
    )
    assert (
        await curation_service.has_changes_since(uid, uid, Position(old), wiki="internal") is True
    )

    feed = await curation_service.changes_since(uid, uid, Position(old), wiki="internal")
    assert any(p["name"] == "Notes" for p in feed["pages"])

    # A page written INTO the Memory folder must NOT appear (no self-curation).
    mem = (await client.get("/api/v1/me/memory-folder", headers=_auth(key))).json()
    await client.post(
        "/api/v1/me/pages/new",
        json={"name": "Wiki Page", "content": "curated", "folder_id": mem["id"]},
        headers=_auth(key),
    )
    feed2 = await curation_service.changes_since(uid, uid, Position(old), wiki="internal")
    assert all(p["name"] != "Wiki Page" for p in feed2["pages"])


@pytest.mark.asyncio
async def test_hydrated_saves_flow_through_the_feed(client: AsyncClient, _db_pool):
    """An X/Instagram save is deliberate curation input like an upload, so a
    newly hydrated save must both trip the cheap gate and appear as an item
    in the delta — a still-pending skeleton row must do neither."""
    from backend.services import source_service

    key, uid = await _register(client)
    old = datetime(2020, 1, 1, tzinfo=UTC)
    source = await source_service.create_source(
        owner_user_id=str(uid),
        source_type="x_saves",
        external_ref=unique_name("acct"),
        display_name="X",
    )
    await _db_pool.execute(
        "INSERT INTO x_save_docs (owner_user_id, source_id, path, name, kind, external_ref, "
        "content, hydration_status) "
        "VALUES ($1, $2, '77', '@bob - 77', 'Bookmark', '77', 'a saved thread', 'done'), "
        "       ($1, $2, '78', '78', 'Bookmark', '78', NULL, 'pending')",
        uid,
        UUID(source["id"]),
    )

    assert (
        await curation_service.has_changes_since(uid, uid, Position(old), wiki="internal") is True
    )
    feed = await curation_service.changes_since(uid, uid, Position(old), wiki="internal")
    assert feed["counts"]["saves"] == 1
    save = feed["saves"][0]
    assert save["name"] == "@bob - 77"
    assert save["url"] == "https://x.com/i/status/77"
    assert save["snippet"] == "a saved thread"


@pytest.mark.asyncio
async def test_changed_drive_docs_flow_through_the_feed(client: AsyncClient, _db_pool):
    """A doc edited in a connected Drive folder is curation input like an
    upload: once its new body is extracted it must trip the cheap gate and
    appear in the delta. A doc still mid-extraction or deleted must do
    neither — the curator only sees documents whose text is readable."""
    from backend.services import source_service

    key, uid = await _register(client)
    old = datetime(2020, 1, 1, tzinfo=UTC)
    source = await source_service.create_source(
        owner_user_id=str(uid),
        source_type="google_drive_folder",
        external_ref=unique_name("folder"),
        display_name="Part Cheat Sheets",
    )
    await _db_pool.execute(
        "INSERT INTO drive_documents (owner_user_id, source_id, path, name, kind, "
        "external_ref, content, extraction_status, deleted_at) VALUES "
        "($1, $2, 'Sheets/Brakes', 'Brakes', 'file', 'g1', 'the final recipe', 'done', NULL), "
        "($1, $2, 'Sheets/Hubs', 'Hubs', 'file', 'g2', NULL, 'pending', NULL), "
        "($1, $2, 'Sheets/Old', 'Old', 'file', 'g3', 'stale', 'done', now())",
        uid,
        UUID(source["id"]),
    )

    assert (
        await curation_service.has_changes_since(uid, uid, Position(old), wiki="internal") is True
    )
    feed = await curation_service.changes_since(uid, uid, Position(old), wiki="internal")
    assert feed["counts"]["source_docs"] == 1
    doc = feed["source_docs"][0]
    assert doc["path"] == "Sheets/Brakes"
    assert doc["snippet"] == "the final recipe"


async def _push_events(
    client: AsyncClient, key: str, events: list[dict], headers: dict | None = None
) -> None:
    r = await client.post(
        "/api/v1/me/sessions/events/batch",
        json={"events": events},
        headers=headers or _auth(key),
    )
    assert r.status_code == 201


@pytest.mark.asyncio
async def test_feed_overflow_never_drops_events(client: AsyncClient, _db_pool, monkeypatch):
    """A busy account can produce more events than one delta holds. The feed
    truncates, but the watermark bound stops at the last event that fit — so
    the next run picks up exactly where this one left off, and every event is
    eventually curated."""
    monkeypatch.setattr(curation_service, "_MAX_EVENTS", 3)
    key, uid = await _register(client)
    old = datetime(2020, 1, 1, tzinfo=UTC)
    base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)

    await _push_events(
        client,
        key,
        [
            {
                "agent_name": "heavi-chat",
                "event_type": "user_message",
                "content": f"turn {i}",
                "session_id": f"conv-{i}",
                "created_at": (base + timedelta(minutes=i)).isoformat(),
            }
            for i in range(5)
        ],
    )

    feed = await curation_service.changes_since(uid, uid, Position(old), wiki="internal")
    assert feed["history_has_more"] is True
    assert [h["content"] for h in feed["history"]] == ["turn 0", "turn 1", "turn 2"]

    until = base + timedelta(hours=1)
    through = await curation_service.complete_through(uid, Position(old), until, wiki="internal")
    # Complete only through the last event that fit — the third one, mid-instant —
    # not through `until`. The instant is not the boundary any more either: these
    # three events have distinct timestamps, so its event half names `turn 2`.
    boundary_event = await _db_pool.fetchval(
        "SELECT id FROM history_events WHERE owner_user_id = $1 AND content = $2", uid, "turn 2"
    )
    assert through == Position(base + timedelta(minutes=2), boundary_event)

    # The next run's feed starts where this one stopped: nothing was lost. And
    # unlike the instant-only cursor, the boundary event does NOT re-appear — the
    # position says which event at that instant was read, so a resuming run sees
    # each event exactly once instead of paying for a duplicate on every overflow.
    next_feed = await curation_service.changes_since(uid, uid, through, wiki="internal")
    assert [h["content"] for h in next_feed["history"]] == ["turn 3", "turn 4"]
    assert next_feed["history_has_more"] is False
    assert await curation_service.complete_through(
        uid, through, until, wiki="internal"
    ) == Position(until)


@pytest.mark.asyncio
async def test_curate_sessions_do_not_consume_feed_slots(
    client: AsyncClient, _db_pool, monkeypatch
):
    """The curator's own run transcripts are excluded in SQL. If they were
    filtered after the query they would eat delta slots and could crowd real
    activity out of the feed entirely."""
    monkeypatch.setattr(curation_service, "_MAX_EVENTS", 3)
    key, uid = await _register(client)
    old = datetime(2020, 1, 1, tzinfo=UTC)
    base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)

    curate_noise = [
        {
            "agent_name": "curator",
            "event_type": "assistant_message",
            "content": f"curator step {i}",
            "session_id": "agent-curate-abc-202601011200",
            "created_at": (base + timedelta(seconds=i)).isoformat(),
        }
        for i in range(4)
    ]
    real = [
        {
            "agent_name": "heavi-chat",
            "event_type": "user_message",
            "content": f"real {i}",
            "session_id": f"conv-{i}",
            "created_at": (base + timedelta(minutes=1 + i)).isoformat(),
        }
        for i in range(2)
    ]
    await _push_events(client, key, curate_noise + real)

    feed = await curation_service.changes_since(uid, uid, Position(old), wiki="internal")
    assert [h["content"] for h in feed["history"]] == ["real 0", "real 1"]
    assert feed["history_has_more"] is False
    assert await curation_service.complete_through(
        uid, Position(old), base + timedelta(hours=1), wiki="internal"
    ) == Position(base + timedelta(hours=1))


async def test_has_changes_false_after_watermark(client: AsyncClient, _db_pool):
    key, uid = await _register(client)
    await client.post(
        "/api/v1/me/pages/new", json={"name": "P", "content": "x"}, headers=_auth(key)
    )
    future = datetime.now(UTC) + timedelta(hours=1)
    # Nothing changed after a future watermark → no changes → curator skipped.
    assert (
        await curation_service.has_changes_since(uid, uid, Position(future), wiki="internal")
        is False
    )


@pytest.mark.asyncio
async def test_changes_endpoint(client: AsyncClient):
    key, uid = await _register(client)
    r = await client.get("/api/v1/me/changes?since=2020-01-01T00:00:00", headers=_auth(key))
    assert r.status_code == 200
    body = r.json()
    assert "counts" in body and "history" in body and "pages" in body


def test_curator_prompt_demands_a_curator_log():
    """The run's final message is the home page's log entry — the prompt must
    demand it in log form, with the quiet-night escape hatch so empty deltas
    never get padded into fake activity."""
    prompt = prompts.render_curator_prompt("folder-123", "2026-08-01T00:00:00")
    assert "Curator log" in prompt
    assert "A quiet night is reported as quiet" in prompt


def test_curator_prompt_embeds_folder_and_window():
    boot = prompts.render_curator_prompt("folder-123", None)
    assert "folder-123" in boot and "bootstrap" in boot.lower()
    # No dangling `--since` (it would swallow the next flag as its value).
    assert "stash changes --json" in boot and "--since" not in boot
    maint = prompts.render_curator_prompt("folder-123", "2026-07-06T09:00:00")
    assert "2026-07-06T09:00:00" in maint and "stash changes --since" in maint
    # The onboarding promise is upload → recompute → see it in the wiki: the
    # prompt must make uploads first-class content and forbid silent drops
    # (a bootstrap run once ignored a fresh upload entirely).
    assert "content, not context" in boot
    assert "never a silent drop" in boot
    # Links must be real markdown routes — double-bracket wiki syntax renders
    # as plain text in the product, so the prompt must never ask for it.
    assert "](/p/" in boot
    assert "[[" not in boot


async def _make_due(pool, agent_id: str, watermark: datetime) -> None:
    """Every-minute cron with a consumed-tick baseline in the past (due now),
    and the delta watermark set independently."""
    await pool.execute(
        "UPDATE agents SET schedule_cron = '* * * * *', "
        "last_run_at = now() - interval '5 minutes', curated_through = $2 "
        "WHERE id = $1",
        UUID(agent_id),
        watermark,
    )


@pytest.mark.asyncio
async def test_idle_curator_skipped_by_beat(client: AsyncClient, sprite_exec, _db_pool):
    """A due curator with no changes since its watermark must not wake the
    sprite; the skip consumes the cron tick but preserves the watermark."""
    from backend.tasks.agent_schedules import _run_due

    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    # Due now, but nothing changed since a future watermark.
    future = datetime.now(UTC) + timedelta(hours=1)
    await _make_due(_db_pool, curator["id"], future)

    await _run_due()

    row = await _db_pool.fetchrow(
        "SELECT last_run_at, curated_through, last_run_outcome FROM agents WHERE id = $1",
        UUID(curator["id"]),
    )
    assert sprite_exec.calls == []  # no sprite wake
    assert row["curated_through"] == future  # watermark preserved
    # Tick consumed — the next beat won't re-check until the next cron tick.
    assert row["last_run_at"] > datetime.now(UTC) - timedelta(minutes=1)
    assert row["last_run_outcome"] == "skipped_no_changes"


@pytest.mark.asyncio
async def test_curator_run_does_not_echo_loop(
    client: AsyncClient, sprite_exec, _db_pool, monkeypatch
):
    """A curator run writes its own transcript into history_events; that must
    not count as new changes, or the daily gate would fire forever."""
    from backend.services import curation_service
    from backend.tasks.agent_schedules import _run_due, _run_scheduled_agent, run_scheduled_agent

    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    await client.post(
        "/api/v1/me/pages/new", json={"name": "N", "content": "x"}, headers=_auth(key)
    )
    await _make_due(_db_pool, curator["id"], datetime.now(UTC) - timedelta(minutes=2))

    dispatched = []
    monkeypatch.setattr(
        run_scheduled_agent, "delay", lambda *args, **kwargs: dispatched.append(args)
    )
    assert await _run_due() == 1
    await _run_scheduled_agent(UUID(dispatched[0][0]), dispatched[0][1])

    row = await _db_pool.fetchrow(
        "SELECT curated_through, curated_through_event_id, last_run_outcome FROM agents "
        "WHERE id = $1",
        UUID(curator["id"]),
    )
    # Watermark advanced past the page change, and the run's own transcript
    # doesn't re-trigger the gate or appear in the feed.
    assert row["last_run_outcome"] == "ran"
    advanced_position = curation_service.position_of(row)
    assert (
        await curation_service.has_changes_since(uid, uid, advanced_position, wiki="internal")
        is False
    )
    feed = await curation_service.changes_since(uid, uid, advanced_position, wiki="internal")
    assert all(not str(e["session_id"] or "").startswith("agent-curate-") for e in feed["history"])


@pytest.mark.asyncio
async def test_curator_run_keeps_full_toolset(
    client: AsyncClient, sprite_exec, _db_pool, monkeypatch
):
    """The curator is a trusted headless run — it must NOT inherit the
    untrusted-channel tool restrictions (it needs to write the wiki)."""
    from backend.tasks.agent_schedules import _run_due, _run_scheduled_agent, run_scheduled_agent

    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    await client.post(
        "/api/v1/me/pages/new", json={"name": "N", "content": "x"}, headers=_auth(key)
    )
    await _make_due(_db_pool, curator["id"], datetime.now(UTC) - timedelta(minutes=2))

    dispatched = []
    monkeypatch.setattr(
        run_scheduled_agent, "delay", lambda *args, **kwargs: dispatched.append(args)
    )
    await _run_due()
    await _run_scheduled_agent(UUID(dispatched[0][0]), dispatched[0][1])

    curator_argv = [a for a in sprite_exec.calls if "Memory Wiki Curation" in " ".join(a)]
    assert curator_argv and "--disallowedTools" not in curator_argv[0]


@pytest.mark.asyncio
async def test_failed_curator_run_preserves_watermark(
    client: AsyncClient, sprite_exec, _db_pool, monkeypatch
):
    """A failed run consumes the cron tick but must not advance the watermark —
    the un-curated delta is re-covered on the next successful run."""
    from backend.services import sprite_agent_service
    from backend.tasks.agent_schedules import _run_due, _run_scheduled_agent, run_scheduled_agent

    # A patched `send_alert` claims configured mode (STAS-268 gates the call).
    _configure_alerts(monkeypatch)
    send_alert = AsyncMock()
    monkeypatch.setattr(alert_service, "send_alert", send_alert)

    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    await client.post(
        "/api/v1/me/pages/new", json={"name": "N", "content": "x"}, headers=_auth(key)
    )
    watermark = datetime.now(UTC) - timedelta(minutes=2)
    await _make_due(_db_pool, curator["id"], watermark)

    async def boom(
        agent,
        stamp,
        read_position,
        draining: bool = False,
        until: str | None = None,
        **_window,
    ):
        raise RuntimeError("sprite exploded")

    monkeypatch.setattr(sprite_agent_service, "run_scheduled", boom)
    dispatched = []
    monkeypatch.setattr(
        run_scheduled_agent, "delay", lambda *args, **kwargs: dispatched.append(args)
    )
    assert await _run_due() == 1
    await _run_scheduled_agent(UUID(dispatched[0][0]), dispatched[0][1])
    send_alert.assert_awaited_once()
    assert "sprite exploded" in send_alert.call_args.args[0]

    after = await _db_pool.fetchval(
        "SELECT curated_through FROM agents WHERE id = $1", UUID(curator["id"])
    )
    assert after == watermark  # delta window intact


@pytest.mark.asyncio
async def test_failed_run_records_error_and_refunds_credit(
    client: AsyncClient, sprite_exec, _db_pool, monkeypatch
):
    """A failed run must be visible (last_run_error) and must not eat the
    free monthly allowance — an infra outage would otherwise silently burn
    all credits.

    The recovery below reads both founder-visible columns: the error clearing is what
    this test always proved, and the outcome returning to 'ran' is the half that was
    never read anywhere for a lane that had genuinely failed. The scoped lane pins the
    same pair in
    `test_scoped_curation.py::test_the_next_run_resumes_at_the_watermark_the_last_run_committed`."""
    from backend.services import sprite_agent_service
    from backend.tasks.agent_schedules import _run_due, _run_scheduled_agent, run_scheduled_agent

    # A patched `send_alert` claims configured mode (STAS-268 gates the call).
    _configure_alerts(monkeypatch)
    send_alert = AsyncMock()
    monkeypatch.setattr(alert_service, "send_alert", send_alert)

    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    await client.post(
        "/api/v1/me/pages/new", json={"name": "N", "content": "x"}, headers=_auth(key)
    )
    await _make_due(_db_pool, curator["id"], datetime.now(UTC) - timedelta(minutes=2))

    async def boom(
        agent,
        stamp,
        read_position,
        draining: bool = False,
        until: str | None = None,
        **_window,
    ):
        raise RuntimeError("sprite exploded")

    real_run_scheduled = sprite_agent_service.run_scheduled
    monkeypatch.setattr(sprite_agent_service, "run_scheduled", boom)
    dispatched = []
    monkeypatch.setattr(
        run_scheduled_agent, "delay", lambda *args, **kwargs: dispatched.append(args)
    )
    await _run_due()
    await _run_scheduled_agent(UUID(dispatched[0][0]), dispatched[0][1])
    send_alert.assert_awaited_once()
    assert "sprite exploded" in send_alert.call_args.args[0]

    row = await _db_pool.fetchrow(
        "SELECT last_run_error, month_run_count FROM agents WHERE id = $1",
        UUID(curator["id"]),
    )
    assert "sprite exploded" in row["last_run_error"]
    assert row["month_run_count"] == 0  # consumed by mark_run, refunded on failure

    # The next successful run clears the error. Re-patch the real function
    # rather than monkeypatch.undo() — the fixture is shared with sprite_exec,
    # so undo() would also drop the fake sprite exec and this "successful run"
    # would exec a real `claude` binary (passes on a dev machine, dies in CI).
    monkeypatch.setattr(sprite_agent_service, "run_scheduled", real_run_scheduled)
    await _make_due(_db_pool, curator["id"], datetime.now(UTC) - timedelta(minutes=2))
    assert await _run_due() == 1
    await _run_scheduled_agent(UUID(dispatched[1][0]), dispatched[1][1])
    row = await _db_pool.fetchrow(
        "SELECT last_run_error, last_run_outcome, month_run_count FROM agents WHERE id = $1",
        UUID(curator["id"]),
    )
    assert row["last_run_error"] is None
    assert row["last_run_outcome"] == "ran"  # the lane reads healthy, not merely quiet
    assert row["month_run_count"] == 1


# --- Manual recompute (POST /me/memory/recompute) ---


@pytest.mark.asyncio
async def test_recompute_runs_curator_now(client: AsyncClient, sprite_exec, _db_pool):
    """The onboarding flow: upload documents, recompute, watch the wiki build —
    no waiting for the daily tick. The run advances the watermark."""
    from backend.tasks.agent_schedules import _run_curator_now, run_curator_now

    key, uid = await _register(client)
    await client.post(
        "/api/v1/me/pages/new", json={"name": "N", "content": "x"}, headers=_auth(key)
    )

    # On-demand runs are independent of the nightly switch: a user who turned
    # the schedule off (curating locally) can still trigger a cloud pass.
    curator = await agent_service.get_or_create_curator(uid)
    await client.patch(
        f"/api/v1/me/agents/{curator['id']}", json={"run_mode": "chat"}, headers=_auth(key)
    )

    started = []
    run_curator_now.delay = lambda agent_id, **kwargs: started.append(agent_id)
    r = await client.post("/api/v1/me/memory/recompute", headers=_auth(key))
    assert r.status_code == 202
    curator = await agent_service.get_or_create_curator(uid)
    assert started == [curator["id"]]

    before = datetime.now(UTC)
    await _run_curator_now(UUID(curator["id"]))
    row = await _db_pool.fetchrow(
        "SELECT curated_through, last_run_at, last_run_outcome FROM agents WHERE id = $1",
        UUID(curator["id"]),
    )
    assert sprite_exec.calls  # the run actually woke the sprite
    assert row["curated_through"] >= before - timedelta(seconds=5)
    assert row["last_run_outcome"] == "ran"

    # The run's events carry the curator's own name, so its sessions are
    # attributable in the Agents/Sessions lists (not generic "Stash Agent").
    names = await _db_pool.fetch(
        "SELECT DISTINCT agent_name FROM history_events WHERE session_id LIKE 'agent-curate-%'"
    )
    assert [n["agent_name"] for n in names] == ["Memory curator"]


@pytest.mark.asyncio
async def test_failed_manual_recompute_records_error(
    client: AsyncClient, sprite_exec, _db_pool, monkeypatch
):
    """The recompute endpoint answers 202 before the worker runs, so the
    agent row is the only place a crash can surface."""
    from backend.services import sprite_agent_service
    from backend.tasks.agent_schedules import _run_curator_now

    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)

    async def boom(
        agent,
        stamp,
        read_position,
        draining: bool = False,
        until: str | None = None,
        **_window,
    ):
        raise RuntimeError("harness missing")

    monkeypatch.setattr(sprite_agent_service, "run_scheduled", boom)
    with pytest.raises(RuntimeError):
        await _run_curator_now(UUID(curator["id"]))

    row = await _db_pool.fetchrow(
        "SELECT last_run_error, month_run_count FROM agents WHERE id = $1",
        UUID(curator["id"]),
    )
    assert "harness missing" in row["last_run_error"]
    assert row["month_run_count"] == 0

    # The error is visible through the API the CLI reads.
    r = await client.get("/api/v1/me/agents", headers=_auth(key))
    fetched = next(a for a in r.json()["agents"] if a["is_curator"])
    assert fetched["last_run_error"] == "harness missing"


@pytest.mark.asyncio
async def test_manual_recompute_bookkeeping_failure_records_failed_outcome(
    client: AsyncClient, sprite_exec, _db_pool, monkeypatch
):
    """A successful turn is not a successful curator run until its watermark
    advances. The outcome must cover that post-turn work too."""
    from backend.services import curation_service
    from backend.tasks.agent_schedules import _run_curator_now

    _key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)

    async def boom(user_id, curated_through, now, wiki, folder_id=None, **kwargs):
        raise RuntimeError("watermark write failed")

    monkeypatch.setattr(curation_service, "complete_through", boom)
    with pytest.raises(RuntimeError):
        await _run_curator_now(UUID(curator["id"]))

    row = await _db_pool.fetchrow(
        "SELECT last_run_error, last_run_outcome FROM agents WHERE id = $1",
        UUID(curator["id"]),
    )
    assert "watermark write failed" in row["last_run_error"]
    assert row["last_run_outcome"] == "failed"


@pytest.mark.asyncio
async def test_recompute_409_when_nothing_changed(client: AsyncClient, _db_pool):
    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    future = datetime.now(UTC) + timedelta(hours=1)
    await _db_pool.execute(
        "UPDATE agents SET curated_through = $2 WHERE id = $1", UUID(curator["id"]), future
    )
    r = await client.post("/api/v1/me/memory/recompute", headers=_auth(key))
    assert r.status_code == 409


@pytest.mark.asyncio
async def test_recompute_dispatches_a_lane_whose_drain_is_starving(
    client: AsyncClient, sprite_exec, _db_pool
):
    """The recompute gate must refuse only when the run would also decline.

    The gate asked `has_changes_since(..., position_of(curator), ...)`, so a lane
    whose entire unread backlog sits behind the watermark got a 409 while its drain
    had work: the button answered "nothing new" at the one lane that had something
    to read, and the run's own decline path — which already honours the drain — was
    never reached. `sprite_exec` is what supplies the credential the route resolves
    (measured: without it, this same request answers 402 NeedsAuth for BOTH lanes,
    so it cannot be the thing this test is about), and the assertion is the 202 plus
    the recorded dispatch rather than "not 409", which that 402 would also satisfy.
    """
    from backend.services import memory_service
    from backend.tasks.agent_schedules import run_curator_now

    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    base = datetime(2026, 1, 1, 12, tzinfo=UTC)
    # Pushed through the service rather than the batch route: that route dispatches a
    # title task whenever a key is configured, and the key `sprite_exec` installs has no
    # broker behind it — which is a fixture fact about this file, not this gate.
    for i in range(2):
        await memory_service.push_event(
            uid,
            "heavi-chat",
            "user_message",
            f"unread turn {i}",
            uid,
            f"conv-recompute-{i}",
            created_at=base + timedelta(minutes=i),
        )
    drain_at = base - timedelta(days=30)
    await _db_pool.execute(
        "UPDATE agents SET curated_through = $2, curated_through_event_id = NULL,"
        " drain_through = $3, drain_cursor = '{}'::jsonb WHERE id = $1",
        UUID(curator["id"]),
        base + timedelta(hours=1),
        drain_at,
    )
    # The discriminating half: at the watermark this lane really has nothing new,
    # which is exactly why today's gate 409s it.
    stored = await agent_service.get_curator_by_id(UUID(curator["id"]))
    assert not await curation_service.has_changes_since(
        uid, uid, curation_service.position_of(stored), stored["curator_wiki"]
    )

    await client.patch(
        f"/api/v1/me/agents/{curator['id']}", json={"run_mode": "chat"}, headers=_auth(key)
    )
    started: list = []
    run_curator_now.delay = lambda agent_id, **kwargs: started.append(agent_id)

    r = await client.post("/api/v1/me/memory/recompute", headers=_auth(key))

    assert r.status_code == 202, r.text
    assert started == [curator["id"]]


@pytest.mark.asyncio
async def test_recompute_metered_like_the_scheduler(
    client: AsyncClient, _db_pool, monkeypatch, billing_on
):
    """Manual runs draw from the same monthly sleep-time allowance: free
    accounts stop at the cap, enterprise is unlimited.

    The lane is a CLOUD credential, because that is the only lane an allowance
    can bind: a curator dialling the customer's own endpoint costs the platform no
    tokens, so it is never metered and no cap applies to it (pinned by
    `test_a_manual_run_on_a_box_lane_spends_no_allowance`). The local endpoint this
    fixture used to connect was chosen as the cheapest runnable credential, not as
    the subject; once metering follows the credential, keeping it would have made
    the fixture contradict the assertion right below it. STAS-131 removed the
    no-credential fallback, so a credential is needed either way.
    """
    from backend.config import settings
    from backend.services import agent_auth
    from backend.tasks.agent_schedules import run_curator_now

    async def cloud_cred(user_id, provider=None):
        if provider in (None, "anthropic"):
            return {
                "provider": "anthropic",
                "kind": "api_key",
                "secret": "sk-ant-test-key",
                "models_json": None,
            }
        return None

    monkeypatch.setattr(agent_auth, "_get_credential", cloud_cred)
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "sprites")

    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    await client.post(
        "/api/v1/me/pages/new", json={"name": "N", "content": "x"}, headers=_auth(key)
    )
    await _db_pool.execute(
        "UPDATE agents SET month_run_count = $2, "
        "month_run_anchor = date_trunc('month', now())::date WHERE id = $1",
        UUID(curator["id"]),
        settings.FREE_CURATOR_RUNS_PER_MONTH,
    )

    r = await client.post("/api/v1/me/memory/recompute", headers=_auth(key))
    assert r.status_code == 402

    await _db_pool.execute("UPDATE users SET plan = 'enterprise' WHERE id = $1", uid)
    run_curator_now.delay = lambda agent_id, **kwargs: None
    r = await client.post("/api/v1/me/memory/recompute", headers=_auth(key))
    assert r.status_code == 202


# --- Memory wiki graph (GET /me/memory-graph) ---


@pytest.mark.asyncio
async def test_memory_graph_nodes_edges_and_scope(client: AsyncClient):
    key, uid = await _register(client)
    mem = (await client.get("/api/v1/me/memory-folder", headers=_auth(key))).json()

    async def add_page(name: str, content: str, folder_id: str | None) -> str:
        r = await client.post(
            "/api/v1/me/pages/new",
            json={"name": name, "content": content, "folder_id": folder_id},
            headers=_auth(key),
        )
        assert r.status_code == 201
        return r.json()["id"]

    alpha = await add_page("Alpha", "seed page", mem["id"])
    beta = await add_page("Beta", f"see [Alpha](/p/{alpha})", mem["id"])
    # A Files page linking into the wiki is not a wiki node and adds no edge.
    await add_page("Outside", f"see [Alpha](/p/{alpha})", None)

    r = await client.get("/api/v1/me/memory-graph", headers=_auth(key))
    assert r.status_code == 200
    graph = r.json()
    assert {n["name"] for n in graph["nodes"]} == {"Alpha", "Beta"}
    a, b = sorted([alpha, beta])
    assert graph["edges"] == [{"source": a, "target": b}]
    # The link is one undirected edge — both ends count it in their degree.
    assert {n["name"]: n["degree"] for n in graph["nodes"]} == {"Alpha": 1, "Beta": 1}


# --- Memory wiki file-system tree (GET /me/memory-tree) ---


@pytest.mark.asyncio
async def test_memory_tree_nests_folders_and_scopes_to_memory(client: AsyncClient):
    key, uid = await _register(client)
    mem = (await client.get("/api/v1/me/memory-folder", headers=_auth(key))).json()

    sub = (
        await client.post(
            "/api/v1/me/folders",
            json={"name": "Research", "parent_folder_id": mem["id"]},
            headers=_auth(key),
        )
    ).json()

    async def add_page(name: str, folder_id: str | None) -> str:
        r = await client.post(
            "/api/v1/me/pages/new",
            json={"name": name, "content": "x", "folder_id": folder_id},
            headers=_auth(key),
        )
        assert r.status_code == 201
        return r.json()["id"]

    root_page = await add_page("Index", mem["id"])
    nested_page = await add_page("Deep Dive", sub["id"])
    # A Files page is not part of the wiki tree.
    await add_page("Outside", None)

    r = await client.get("/api/v1/me/memory-tree", headers=_auth(key))
    assert r.status_code == 200
    tree = r.json()
    assert [p["id"] for p in tree["pages"]] == [root_page]
    assert [f["name"] for f in tree["folders"]] == ["Research"]
    assert [p["id"] for p in tree["folders"][0]["pages"]] == [nested_page]

    # The Files tree keeps hiding the Memory subtree — the two stay MECE.
    files_tree = (await client.get("/api/v1/me/tree", headers=_auth(key))).json()
    assert [p["name"] for p in files_tree["pages"]] == ["Outside"]
    assert all(f["id"] != mem["id"] for f in files_tree["folders"])


async def _file_session_into_folder(
    client: AsyncClient, key: str, uid: UUID, pool, session_id: str
) -> str:
    """Create the "Acme Corp" folder, push one event for `session_id`, and
    file that session into the folder through the production assign route.
    Returns the folder id."""
    r = await client.post(
        "/api/v1/me/session-folders", json={"name": "Acme Corp"}, headers=_auth(key)
    )
    assert r.status_code == 200
    folder = r.json()

    await _push_events(
        client,
        key,
        [
            {
                "agent_name": "heavi-chat",
                "event_type": "user_message",
                "content": "filing the session",
                "session_id": session_id,
                "created_at": datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC).isoformat(),
            }
        ],
    )
    row_id = await pool.fetchval(
        "SELECT id FROM sessions WHERE owner_user_id = $1 AND session_id = $2",
        uid,
        session_id,
    )
    r = await client.post(
        "/api/v1/me/session-folders/assign",
        json={"session_row_ids": [str(row_id)], "folder_id": str(folder["id"])},
        headers=_auth(key),
    )
    assert r.status_code == 200
    assert r.json() == {"ok": True, "moved": 1}
    return folder["id"]


@pytest.mark.asyncio
async def test_feed_carries_session_folder(client: AsyncClient, _db_pool):
    """The personal curator prompt tells the curator that each history event
    carries its session's folder — folder placement is the owner's deliberate
    curation signal. The feed must actually deliver it: a filed session
    presents its folder name (plus the id at row level), a bare session
    presents null, and the pre-existing keys stay untouched."""
    key, uid = await _register(client)
    old = datetime(2020, 1, 1, tzinfo=UTC)

    folder_id = await _file_session_into_folder(client, key, uid, _db_pool, "conv-folder")
    await _push_events(
        client,
        key,
        [
            {
                "agent_name": "heavi-chat",
                "event_type": "user_message",
                "content": "no folder here",
                "session_id": "conv-bare",
                "created_at": datetime(2026, 1, 1, 12, 5, 0, tzinfo=UTC).isoformat(),
            }
        ],
    )

    feed = await curation_service.changes_since(uid, uid, Position(old), wiki="internal")
    by_session = {h["session_id"]: h for h in feed["history"]}
    filed, bare = by_session["conv-folder"], by_session["conv-bare"]
    assert filed["session_folder"] == "Acme Corp"
    assert bare["session_folder"] is None
    # The pre-existing contract is untouched: same keys, same values.
    for h in (filed, bare):
        assert h["agent_name"] == "heavi-chat"
        assert h["event_type"] == "user_message"
        assert h["content"]
        assert h["created_at"]
        assert h["user"] is None
        assert h["user_share_wiki"] is None

    # Row level carries the id too — 1:1, so no fan-out and no missing row.
    rows, has_more = await curation_service._feed_events(
        uid, Position(old), None, 100, wiki="internal"
    )
    assert has_more is False
    rows_by_session = {r["session_id"]: r for r in rows}
    assert rows_by_session["conv-folder"]["session_folder"] == "Acme Corp"
    assert rows_by_session["conv-folder"]["session_folder_id"] == UUID(folder_id)
    assert rows_by_session["conv-bare"]["session_folder"] is None
    assert rows_by_session["conv-bare"]["session_folder_id"] is None


@pytest.mark.asyncio
async def test_changes_endpoint_exposes_session_folder(client: AsyncClient, _db_pool):
    """GET /api/v1/me/changes is the exact JSON `stash changes --json` passes
    through — the curator's actual input must carry the session's folder,
    since the prompt's folder rules are dead text without it."""
    key, uid = await _register(client)
    old = datetime(2020, 1, 1, tzinfo=UTC)

    await _file_session_into_folder(client, key, uid, _db_pool, "conv-folder")

    r = await client.get(
        "/api/v1/me/changes", params={"since": old.isoformat()}, headers=_auth(key)
    )
    assert r.status_code == 200
    body = r.json()
    entry = next(h for h in body["history"] if h["session_id"] == "conv-folder")
    assert entry["session_folder"] == "Acme Corp"


async def _push_one(client: AsyncClient, key: str, session_id: str, when: datetime) -> None:
    await _push_events(
        client,
        key,
        [
            {
                "agent_name": "heavi-chat",
                "event_type": "user_message",
                "content": f"work in {session_id}",
                "session_id": session_id,
                "created_at": when.isoformat(),
            }
        ],
    )


async def _file_session(
    client: AsyncClient, key: str, uid: UUID, pool, session_id: str, folder_id: str
) -> None:
    row_id = await pool.fetchval(
        "SELECT id FROM sessions WHERE owner_user_id = $1 AND session_id = $2",
        uid,
        session_id,
    )
    r = await client.post(
        "/api/v1/me/session-folders/assign",
        json={"session_row_ids": [str(row_id)], "folder_id": str(folder_id)},
        headers=_auth(key),
    )
    assert r.status_code == 200, r.text


async def _default_folder_id(client: AsyncClient, key: str) -> str:
    """Listing a scope's folders lazily ensures its Default — like any console
    visit does."""
    r = await client.get("/api/v1/me/session-folders", headers=_auth(key))
    assert r.status_code == 200
    return next(f["id"] for f in r.json()["folders"] if f["is_default"])


@pytest.mark.asyncio
async def test_feed_marks_which_projects_are_cleared(client: AsyncClient, _db_pool):
    """The shared wiki now clears whole projects, not just whole users, so each
    history event has to say whether ITS project is cleared.

    Four data states, because only the middle distinction is the product:
    a session under no folder and a session in the Default folder are both
    UNFILED (nobody deliberately placed them, so there is no project decision to
    honor) — while a filed session reports its project's switch either way.
    `session_folder` keeps its raw value throughout: the name is the personal
    curator's context signal and is not this field's business.
    """
    key, uid = await _register(client)
    old = datetime(2020, 1, 1, tzinfo=UTC)
    at = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)

    await _push_one(client, key, "conv-unfiled", at)

    default_id = await _default_folder_id(client, key)
    await _push_one(client, key, "conv-default", at)
    await _file_session(client, key, uid, _db_pool, "conv-default", default_id)

    off_folder = await client.post(
        "/api/v1/me/session-folders", json={"name": "quiet-project"}, headers=_auth(key)
    )
    assert off_folder.status_code == 200
    await _push_one(client, key, "conv-off", at)
    await _file_session(client, key, uid, _db_pool, "conv-off", off_folder.json()["id"])

    on_folder = await client.post(
        "/api/v1/me/session-folders", json={"name": "loud-project"}, headers=_auth(key)
    )
    assert on_folder.status_code == 200
    await session_folder_service.set_folder_share_wiki(
        scope_user_id=uid,
        folder_id=UUID(on_folder.json()["id"]),
        share_wiki=True,
    )
    await _push_one(client, key, "conv-on", at)
    await _file_session(client, key, uid, _db_pool, "conv-on", on_folder.json()["id"])

    feed = await curation_service.changes_since(uid, uid, Position(old), wiki="internal")
    by_session = {h["session_id"]: h for h in feed["history"]}

    assert by_session["conv-unfiled"]["session_folder_share_wiki"] is None
    assert by_session["conv-default"]["session_folder_share_wiki"] is None
    assert by_session["conv-off"]["session_folder_share_wiki"] is False
    assert by_session["conv-on"]["session_folder_share_wiki"] is True

    # The raw name survives untouched for the personal curator — Default still
    # reads as "Default" even though its clearance normalized to null.
    assert by_session["conv-unfiled"]["session_folder"] is None
    assert by_session["conv-default"]["session_folder"] == "Default"
    assert by_session["conv-off"]["session_folder"] == "quiet-project"
    assert by_session["conv-on"]["session_folder"] == "loud-project"

    # The user contract is untouched by the new field.
    for h in by_session.values():
        assert h["user"] is None
        assert h["user_share_wiki"] is None


@pytest.mark.asyncio
async def test_changes_endpoint_exposes_project_clearance(client: AsyncClient, _db_pool):
    """`stash changes --json` passes this payload through verbatim, so the
    project clearance the prompt routes on has to be in the HTTP shape too — the
    cleared project reads true and its sibling reads false."""
    key, uid = await _register(client)
    old = datetime(2020, 1, 1, tzinfo=UTC)
    at = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)

    on = await client.post(
        "/api/v1/me/session-folders", json={"name": "loud-project"}, headers=_auth(key)
    )
    await session_folder_service.set_folder_share_wiki(
        scope_user_id=uid, folder_id=UUID(on.json()["id"]), share_wiki=True
    )
    await _push_one(client, key, "conv-on", at)
    await _file_session(client, key, uid, _db_pool, "conv-on", on.json()["id"])

    r = await client.get(
        "/api/v1/me/changes", params={"since": old.isoformat()}, headers=_auth(key)
    )
    assert r.status_code == 200
    entry = next(h for h in r.json()["history"] if h["session_id"] == "conv-on")
    assert entry["session_folder_share_wiki"] is True
    assert entry["session_folder"] == "loud-project"


@pytest.mark.asyncio
async def test_mark_curated_cannot_walk_the_watermark_back(client: AsyncClient, _db_pool):
    """The watermark advance is a compare-and-set that stays monotonic inside a
    match: the write lands only while the stored PAIR is the position the run
    read, and the clamp in the SET means a matched-but-behind proposal keeps the
    stored position rather than clobbering it — a run that computed its position
    from a snapshot taken before an overlapping run finished cannot walk the
    watermark backwards. A run whose read position moved under it raises instead
    of writing (see test_a_pre_rewind_completion_cannot_swallow_a_reopened_window).
    A never-curated lane must still accept its first advance, and a proposal is
    only legal as a pair: the clamp compares the whole (instant, event), which an
    instant-only comparison could not do.

    The row's OTHER position is tested here too, because the two are only safe while
    they stay separate: a history drain reads from behind the watermark by design, so
    its passes move `drain_through` and must leave this column alone. A drain that
    travelled on the watermark would be clamped away and read as a discarded run; a
    drain that wrote it without the clamp would drag the incremental position back
    through history it had only just started reading."""
    _key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    cid = UUID(curator["id"])
    never = datetime(2020, 1, 1, tzinfo=UTC)
    later = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)

    async def stored() -> datetime:
        return await _db_pool.fetchval("SELECT curated_through FROM agents WHERE id = $1", cid)

    await _db_pool.execute("UPDATE agents SET curated_through = NULL WHERE id = $1", cid)
    await agent_service.mark_curated(cid, NEVER, Position(never))  # seed from NULL
    assert await stored() == never

    await agent_service.mark_curated(cid, Position(never), Position(later))
    await agent_service.mark_curated(
        cid, Position(later), Position(never)
    )  # matched read, behind proposal: clamps
    assert await stored() == later

    # Drift under the run: the position it read is no longer the stored one.
    with pytest.raises(agent_service.CuratorWatermarkConflict):
        await agent_service.mark_curated(
            cid, Position(never), Position(datetime(2030, 1, 1, tzinfo=UTC))
        )
    assert await stored() == later

    # A backfill drains this same lane from BEFORE the watermark the clamp just
    # protected. Its first pass stops years behind that watermark, which is what a
    # drain is for, and it lands — while `curated_through` does not move at all.
    drain_first = datetime(2021, 5, 1, tzinfo=UTC)
    drain_second = datetime(2022, 9, 1, tzinfo=UTC)

    async def drain_stored() -> tuple:
        return await _db_pool.fetchrow(
            "SELECT drain_through, drain_cursor FROM agents WHERE id = $1", cid
        )

    async def commit_pass(read_at, read_cursor, through, cursor):
        async with _db_pool.acquire() as conn, conn.transaction():
            await agent_service.advance_drain(conn, cid, read_at, read_cursor, through, cursor)

    await commit_pass(None, {}, drain_first, {})
    assert await stored() == later, "a draining pass moved the incremental watermark"
    assert (await drain_stored())["drain_through"] == drain_first

    # One committed pass, one advance: the second pass fences on where the first left
    # the pair and moves it forward, still never touching the watermark.
    await commit_pass(drain_first, {}, drain_second, {"partial": {"file:1": 10}})
    assert await stored() == later, "a draining pass moved the incremental watermark"
    moved = await drain_stored()
    assert moved["drain_through"] == drain_second
    assert moved["drain_cursor"] == {"partial": {"file:1": 10}}, (
        "the drain cursor did not travel with its instant"
    )

    # The pair is a fence, not a hint: a pass that read the first position cannot
    # commit after the pair moved under it, and a proposal behind where the pair
    # stands is a bug, not a pass — it raises rather than plateauing the drain.
    with pytest.raises(agent_service.CuratorDrainConflict):
        await commit_pass(drain_first, {}, datetime(2023, 1, 1, tzinfo=UTC), {})
    with pytest.raises(ValueError, match="would move"):
        await commit_pass(drain_second, {}, drain_first, {})
    assert (await drain_stored())["drain_through"] == drain_second
    assert await stored() == later


@pytest.mark.asyncio
async def test_a_personal_drain_that_reaches_the_end_retires_its_pair_and_hands_off(
    client: AsyncClient, sprite_exec, _db_pool
):
    """The last pass of a personal-lane drain hands its covered past to the watermark.

    Retiring a drain is a second fenced write inside the transaction that advanced it, so it
    can only fence on where that advance PUT the pair: a hand-off fenced on the pair the pass
    READ refuses the run's own commit. The failure is not rare, it is the END of every
    personal-lane drain — the feed empties, the hand-off raises a conflict blaming some other
    run, the pair survives, and the next dispatch raises again forever. This lane is the one
    the measured incident ran on, so the shape the card was opened on is exactly this one.

    The assertion is therefore about the two positions after the run, not about the run
    succeeding: the pair must be gone and the watermark must have taken the ground the drain
    covered, or the same history is read again on the next tick.
    """
    from backend.tasks.agent_schedules import _run_curator_now

    _key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    cid = UUID(curator["id"])
    base = datetime(2026, 1, 1, tzinfo=UTC)
    await _db_pool.executemany(
        "INSERT INTO history_events (owner_user_id,created_by,agent_name,event_type,"
        "session_id,content,created_at) "
        "VALUES ($1,$1,'test','user_message',$2,$3,$4)",
        [(uid, f"handoff-{i}", f"work {i}", base + timedelta(days=i)) for i in range(3)],
    )
    # A drain in flight over a backlog one pass can carry, on a lane that never curated:
    # the watermark's only write in this run is the hand-off.
    await _db_pool.execute(
        "UPDATE agents SET curated_through = NULL, drain_through = $2 WHERE id = $1",
        cid,
        base - timedelta(days=1),
    )

    await _run_curator_now(cid, full_history=True, metered=False)

    row = await agent_service.get_agent_by_id(cid)
    assert row["last_run_outcome"] == "ran", row["last_run_error"]
    assert curation_service.drain_of(row) is None, (
        "the finished drain outlived its own hand-off, so its past is still pending"
    )
    assert row["curated_through"] >= base + timedelta(days=2), (
        "the watermark never took the ground the drain covered"
    )


@pytest.mark.asyncio
async def test_a_refused_watermark_advance_is_visible_in_the_log(
    client: AsyncClient, _db_pool, caplog
):
    """The monotonic clamp must not erase a number in silence: when a run
    proposes a position behind the stored one — a full_history re-read or a
    stale overlapping completion — the log names the curator, the refused
    position, and the position that was kept. The CEO read a silently-vanished
    advance as 'the curator never curates'."""
    import logging

    caplog.set_level(logging.INFO, logger="backend.services.agent_service")
    _key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    cid = UUID(curator["id"])
    ahead = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    behind = datetime(2020, 1, 1, tzinfo=UTC)

    await _db_pool.execute("UPDATE agents SET curated_through = NULL WHERE id = $1", cid)
    assert await agent_service.mark_curated(cid, NEVER, Position(behind)) == Position(
        behind
    )  # seed from NULL
    assert await agent_service.mark_curated(cid, Position(behind), Position(ahead)) == Position(
        ahead
    )  # matched read, advance
    assert "not moved" not in caplog.text  # genuine advances stay quiet

    # A matched read whose proposal sits behind the stored value clamps (does not
    # raise — that is the drift case) and the refusal is logged.
    assert await agent_service.mark_curated(cid, Position(ahead), Position(behind)) == Position(
        ahead
    )  # refused clamp
    assert "not moved" in caplog.text
    assert str(cid) in caplog.text
    assert str(behind) in caplog.text and str(ahead) in caplog.text


@pytest.mark.asyncio
async def test_full_history_backfill_cannot_regress_an_advanced_watermark(
    client: AsyncClient, sprite_exec, _db_pool, monkeypatch
):
    """The backfill reads from the oldest event, so when its feed overflows the
    position it computes sits BELOW the stored watermark. The successful run
    keeps the advanced cursor — 'the full history' is a re-read, not a reset."""
    from backend.services import curation_service
    from backend.tasks import agent_schedules
    from backend.tasks.agent_schedules import _run_curator_now
    from backend.tasks.session_titles import generate_session_title

    # sprite_exec sets the test Anthropic key, which arms the title dispatch —
    # no broker here (same neutralization conftest applies to the first-day tick).
    monkeypatch.setattr(generate_session_title, "delay", lambda *a, **k: None)
    # STAS-461 moved this scenario's shape: a full-history run no longer reads the
    # whole corpus in one serial pass — it plans the drain and HANDS THE PARTS OFF,
    # and the hand-off is a broker dispatch the suite stubs the same way the
    # catch-up chain's is stubbed (test_agent_schedule_alerts). What this test has
    # always owned — a backfill never regresses an advanced watermark — is asserted
    # unchanged, plus the new face of the same run: the drain it leaves is planned.
    monkeypatch.setattr(agent_schedules.run_curator_part, "apply_async", lambda *a, **k: None)
    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    cid = UUID(curator["id"])
    old = datetime.now(UTC) - timedelta(days=3)
    await _push_one(client, key, "conv-old-a", old)
    await _push_one(client, key, "conv-old-b", old + timedelta(hours=1))
    stored = datetime.now(UTC) - timedelta(hours=2)
    await _db_pool.execute("UPDATE agents SET curated_through = $2 WHERE id = $1", cid, stored)

    # Two events under a cap of one: the full-history feed overflows, so
    # complete_through lands mid-instant on the single event it read — below
    # the stored watermark.
    monkeypatch.setattr(curation_service, "_MAX_EVENTS", 1)
    await _run_curator_now(cid, full_history=True, metered=False)

    row = await _db_pool.fetchrow(
        "SELECT curated_through, last_run_outcome, drain_cursor FROM agents WHERE id = $1",
        cid,
    )
    assert row["last_run_outcome"] == "ran"
    assert row["curated_through"] == stored
    assert "plan" in (row["drain_cursor"] or {}), (
        "the backfill dispatch planned nothing: its history was left un-drained in silence"
    )


@pytest.mark.asyncio
async def test_stale_completion_cannot_regress_an_overlapping_run(
    client: AsyncClient, sprite_exec, _db_pool, monkeypatch
):
    """Two overlapping curator runs: the slower one finished its turn after the
    faster one had already advanced the watermark. The slower run's bookkeeping
    is computed from its pre-turn snapshot, and the position it read has moved
    under it — so under the compare-and-set contract it is refused loudly rather
    than clamped into silence, while the other run's progress survives untouched.
    Refuse-loud replaces the old clamp-and-succeed: 'must not discard the other
    run's progress' (the CEO invariant) still holds, but the discarded-looking
    run now records a visible failure instead of resolving as `ran`."""
    from backend.services import sprite_agent_service
    from backend.tasks.agent_schedules import _run_curator_now
    from backend.tasks.session_titles import generate_session_title

    # sprite_exec sets the test Anthropic key, which arms the title dispatch —
    # no broker here (same neutralization conftest applies to the first-day tick).
    monkeypatch.setattr(generate_session_title, "delay", lambda *a, **k: None)
    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    cid = UUID(curator["id"])
    await _push_one(client, key, "conv-live", datetime.now(UTC) - timedelta(minutes=5))
    seeded = datetime.now(UTC) - timedelta(days=1)
    await _db_pool.execute("UPDATE agents SET curated_through = $2 WHERE id = $1", cid, seeded)
    advanced = datetime.now(UTC) + timedelta(minutes=10)

    async def overlapping_run_finished(
        agent,
        stamp,
        read_position,
        draining: bool = False,
        until: str | None = None,
        **_window,
    ):
        # Stands in for the other run completing mid-turn. It started from the
        # same stored position this run read, so ITS compare-and-set matches and
        # its (newer) watermark lands.
        await agent_service.mark_curated(cid, Position(seeded), Position(advanced))

    monkeypatch.setattr(sprite_agent_service, "run_scheduled", overlapping_run_finished)
    with pytest.raises(agent_service.CuratorWatermarkConflict):
        await _run_curator_now(cid, metered=False)

    row = await _db_pool.fetchrow(
        "SELECT curated_through, last_run_outcome FROM agents WHERE id = $1", cid
    )
    assert row["last_run_outcome"] == "failed"
    assert row["curated_through"] == advanced  # the other run's progress survives


@pytest.mark.asyncio
async def test_a_pre_rewind_completion_cannot_swallow_a_reopened_window(
    client: AsyncClient, _db_pool
):
    """The founder interleaving of 2026-09-05 (measured live on that account),
    now refused: an ingest rewind re-opened history the curator had already
    passed, and a run that had read its position *before* that rewind then tried
    to complete. Its proposal is HIGHER than the rewound cursor, so a plain
    monotonic `greatest()` would accept it and close the deliberately re-opened
    window unread — the ~4,300-row silent skip. The advance is instead a
    compare-and-set on the position the run actually read: because that position
    moved under the run, the write is refused and raised, the rewound cursor
    stands exactly, and the window stays open for the next run to re-read."""
    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    cid = UUID(curator["id"])
    re_imported = datetime.now(UTC) - timedelta(days=3)
    position = datetime.now(UTC) - timedelta(days=1)

    await _push_one(client, key, "conv-imported", re_imported)
    await _db_pool.execute("UPDATE agents SET curated_through = $2 WHERE id = $1", cid, position)

    # A late import older than the watermark drags it back — the rewind doing its
    # job: history the curator had walked past is pending again.
    await _push_one(client, key, "conv-imported-late", re_imported + timedelta(days=1))
    rewound = await _db_pool.fetchval("SELECT curated_through FROM agents WHERE id = $1", cid)
    assert rewound < position
    assert await curation_service.has_changes_since(
        uid, uid, Position(rewound), curation_service.WIKI_INTERNAL
    )

    # A run dispatched before the rewind, completing from its own pre-rewind read
    # (`position`) and proposing a point ahead of it. The stored value moved to
    # `rewound`, so this completion may not write.
    stale_proposal = datetime.now(UTC) + timedelta(hours=1)
    with pytest.raises(agent_service.CuratorWatermarkConflict):
        await agent_service.mark_curated(cid, Position(position), Position(stale_proposal))

    assert (
        await _db_pool.fetchval("SELECT curated_through FROM agents WHERE id = $1", cid) == rewound
    )  # the rewind is honored exactly — nothing swallowed it
    assert await curation_service.has_changes_since(
        uid, uid, Position(rewound), curation_service.WIKI_INTERNAL
    )  # the re-opened window stays open, not shut unread


@pytest.mark.asyncio
async def test_a_mid_run_ingest_rewind_fails_the_curator_run_loud(
    client: AsyncClient, sprite_exec, _db_pool, monkeypatch
):
    """The same loss reached through the real entry point, not a hand-set value:
    an ingest rewind fires *while* the curator's turn is in flight (the exact
    `push_event` call the ingest endpoint makes), moving the stored watermark
    below the position the run read. The completion is refused and the conflict
    propagates out of `_run_curator_now`, the run resolves `failed`, the rewind
    survives, the metered credit it charged is refunded (mark_run_failed's job —
    pinned here), and the re-opened window stays open for the next run."""
    from backend.services import sprite_agent_service
    from backend.tasks.agent_schedules import _run_curator_now
    from backend.tasks.session_titles import generate_session_title

    monkeypatch.setattr(generate_session_title, "delay", lambda *a, **k: None)
    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    cid = UUID(curator["id"])
    await _push_one(client, key, "conv-live", datetime.now(UTC) - timedelta(minutes=5))
    position = datetime.now(UTC) - timedelta(days=1)
    await _db_pool.execute("UPDATE agents SET curated_through = $2 WHERE id = $1", cid, position)
    meter_before = await _db_pool.fetchval("SELECT month_run_count FROM agents WHERE id = $1", cid)

    async def ingest_older_history(
        agent,
        stamp,
        read_position,
        draining: bool = False,
        until: str | None = None,
        **_window,
    ):
        # A late import lands mid-turn; its rewind drags the stored watermark
        # below the position this run read at start. Real ingest path.
        await _push_one(client, key, "conv-late-import", datetime.now(UTC) - timedelta(days=3))

    monkeypatch.setattr(sprite_agent_service, "run_scheduled", ingest_older_history)

    with pytest.raises(agent_service.CuratorWatermarkConflict):
        await _run_curator_now(cid)  # metered: the user-requested path

    rewound = await _db_pool.fetchval("SELECT curated_through FROM agents WHERE id = $1", cid)
    assert rewound < position  # the mid-run rewind survived the refused write
    row = await _db_pool.fetchrow(
        "SELECT last_run_outcome, month_run_count FROM agents WHERE id = $1", cid
    )
    assert row["last_run_outcome"] == "failed"
    assert row["month_run_count"] == meter_before  # the metered run was refunded
    assert await curation_service.has_changes_since(
        uid, uid, Position(rewound), curation_service.WIKI_INTERNAL
    )  # the re-opened window stays open


@pytest.mark.asyncio
async def test_the_scheduled_curator_run_fails_loud_when_the_watermark_moves(
    client: AsyncClient, sprite_exec, _db_pool, monkeypatch
):
    """The beat caller (`_run_scheduled_agent`) honors the same CAS contract. It
    records failures rather than re-raising to the broker, so the refusal surfaces
    as a visible `failed` outcome + alert on the agent row, and the other writer's
    stored value — the progress this run must never clobber — survives untouched."""
    from backend.services import alert_service, sprite_agent_service
    from backend.tasks.agent_schedules import _run_scheduled_agent
    from backend.tasks.session_titles import generate_session_title

    monkeypatch.setattr(generate_session_title, "delay", lambda *a, **k: None)
    # A patched `send_alert` claims configured mode (STAS-268 gates the call).
    _configure_alerts(monkeypatch)
    alerts: list[str] = []

    async def capture_alert(text: str) -> None:
        alerts.append(text)

    monkeypatch.setattr(alert_service, "send_alert", capture_alert)

    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    cid = UUID(curator["id"])
    await _push_one(client, key, "conv-live", datetime.now(UTC) - timedelta(minutes=5))
    seeded = datetime.now(UTC) - timedelta(days=1)
    await _db_pool.execute("UPDATE agents SET curated_through = $2 WHERE id = $1", cid, seeded)
    advanced = datetime.now(UTC) + timedelta(minutes=10)

    async def overlapping_writer(
        agent,
        stamp,
        read_position,
        draining: bool = False,
        until: str | None = None,
        **_window,
    ):
        # The other run advanced the watermark mid-turn; its own CAS matches
        # (it started from the same stored position), so its write lands.
        await agent_service.mark_curated(cid, Position(seeded), Position(advanced))

    monkeypatch.setattr(sprite_agent_service, "run_scheduled", overlapping_writer)

    await _run_scheduled_agent(cid, "202609050000")  # records the failure, no re-raise

    row = await _db_pool.fetchrow(
        "SELECT curated_through, last_run_outcome, last_run_error FROM agents WHERE id = $1", cid
    )
    assert row["curated_through"] == advanced  # the other writer's value survives
    assert row["last_run_outcome"] == "failed"
    assert "watermark" in (row["last_run_error"] or "")
    assert alerts  # the failure is escalated, not swallowed


@pytest.mark.asyncio
async def test_double_dispatch_on_one_agent_runs_single_flight(
    client: AsyncClient, sprite_exec, _db_pool, monkeypatch
):
    """The live fingerprint: two `run_curator_now` dispatches for the same agent
    arriving seconds apart, each holding a 13–80 minute turn. Overlap is what
    made one run discard the other's finished curation, so the second dispatch
    must not get a second turn — it writes nothing at all, leaving the meter and
    the watermark the run in flight is responsible for untouched."""
    import asyncio

    from backend.services import sprite_agent_service
    from backend.tasks.agent_schedules import _run_curator_now
    from backend.tasks.session_titles import generate_session_title

    # sprite_exec sets the test Anthropic key, which arms the title dispatch on
    # ingest — no broker here (same neutralization the sibling tests apply).
    monkeypatch.setattr(generate_session_title, "delay", lambda *a, **k: None)

    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    cid = UUID(curator["id"])
    await _push_one(client, key, "conv-flight", datetime.now(UTC) - timedelta(minutes=30))
    seeded = datetime.now(UTC) - timedelta(hours=2)
    await _db_pool.execute("UPDATE agents SET curated_through = $2 WHERE id = $1", cid, seeded)
    meter_before = await _db_pool.fetchval("SELECT month_run_count FROM agents WHERE id = $1", cid)

    turn_started = asyncio.Event()
    turn_released = asyncio.Event()
    turns: list[str] = []

    async def turn_holds_the_agent(
        agent,
        stamp,
        read_position,
        draining: bool = False,
        until: str | None = None,
        **_window,
    ):
        turns.append(stamp)
        turn_started.set()
        await turn_released.wait()
        return "curated"

    monkeypatch.setattr(sprite_agent_service, "run_scheduled", turn_holds_the_agent)

    running = asyncio.create_task(_run_curator_now(cid, metered=False))
    await turn_started.wait()

    # A manual run / recompute / first-day tick lands mid-turn: no second turn,
    # no charge, the watermark stays exactly where the running run left it, and
    # the lane still reads as the run in flight. The contended dispatch consumed
    # no tick, so it must not resolve the outcome as its own skip — 'started' is
    # what `alert_stale_curators` pages on, and overwriting it would make a run
    # that dies mid-turn look like a designed skip forever.
    await _run_curator_now(cid)
    row = await _db_pool.fetchrow(
        "SELECT curated_through, last_run_outcome, month_run_count FROM agents WHERE id = $1", cid
    )
    assert len(turns) == 1, "the contended dispatch must not wake a second harness turn"
    assert row["curated_through"] == seeded
    assert row["month_run_count"] == meter_before
    assert row["last_run_outcome"] == "started", (
        "the in-flight run's state must survive the contended dispatch"
    )

    # The in-flight run finishes normally, and the lock went with it: the next
    # dispatch is not locked out by a run that is already over.
    turn_released.set()
    await running
    done = await _db_pool.fetchrow(
        "SELECT curated_through, last_run_outcome, month_run_count FROM agents WHERE id = $1", cid
    )
    assert done["last_run_outcome"] == "ran"
    assert done["curated_through"] > seeded

    turn_started.clear()
    await _run_curator_now(cid, metered=False)
    assert len(turns) == 2, "a dispatch after the run released the lock must execute"


@pytest.mark.asyncio
async def test_a_requeued_beat_dispatch_never_resolves_the_run_in_flight_outcome(
    client: AsyncClient, sprite_exec, _db_pool, monkeypatch
):
    """The founder fingerprint of 2026-10-01 (schedule 9f0cab42, task 11c28222):
    the beat consumed the tick at 11:42:20Z and the run worked for 90 minutes;
    at 12:42:21Z the broker's 3600-second visibility timeout re-delivered the
    SAME still-unacked dispatch, the copy hit the single-flight guard, and it
    stamped `skipped_already_running` over the live run's row. The original died
    only at 13:12:20Z to the soft-time-limit kill, so for half an hour the
    operator-readable outcome column reported a verdict that had not happened —
    and because `alert_stale_curators` pages on an unresolved 'started', the
    false skip muted the alarm too.

    A dispatch that never acquired the run lock owns no outcome, so it writes
    nothing: the row keeps reading 'started' until the run that holds the lock
    resolves it as 'ran' or 'failed'. This is the same rule `_run_curator_now`
    already enforces, applied to the beat's path."""
    import asyncio

    from backend.services import sprite_agent_service
    from backend.tasks.agent_schedules import _run_scheduled_agent
    from backend.tasks.session_titles import generate_session_title

    monkeypatch.setattr(generate_session_title, "delay", lambda *a, **k: None)

    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    cid = UUID(curator["id"])
    await _push_one(client, key, "conv-requeued", datetime.now(UTC) - timedelta(minutes=30))
    seeded = datetime.now(UTC) - timedelta(hours=2)
    await _db_pool.execute("UPDATE agents SET curated_through = $2 WHERE id = $1", cid, seeded)

    turn_started = asyncio.Event()
    turn_released = asyncio.Event()
    turns: list[str] = []

    async def turn_holds_the_agent(
        agent,
        stamp,
        read_position,
        draining: bool = False,
        until: str | None = None,
        **_window,
    ):
        turns.append(stamp)
        turn_started.set()
        await turn_released.wait()
        return "curated"

    monkeypatch.setattr(sprite_agent_service, "run_scheduled", turn_holds_the_agent)

    # The beat: `_run_due` consumes the tick and meters the run BEFORE dispatching.
    await agent_service.mark_run(cid)
    metered = await _db_pool.fetchval("SELECT month_run_count FROM agents WHERE id = $1", cid)

    running = asyncio.create_task(_run_scheduled_agent(cid, "202610011142"))
    await turn_started.wait()

    # The re-delivered copy of that same dispatch, carrying the same minute stamp.
    await _run_scheduled_agent(cid, "202610011142")

    row = await _db_pool.fetchrow(
        "SELECT curated_through, last_run_outcome, last_run_error, month_run_count "
        "FROM agents WHERE id = $1",
        cid,
    )
    assert row["last_run_outcome"] == "started", (
        "the requeued copy wrote its own skip over the in-flight run's outcome — "
        "the operator column now reports a verdict no run made"
    )
    assert row["month_run_count"] == metered, "the contended dispatch must not re-meter the tick"
    assert row["last_run_error"] is None
    assert len(turns) == 1, "the contended dispatch must not wake a second harness turn"
    assert row["curated_through"] == seeded

    turn_released.set()
    await running
    done = await _db_pool.fetchrow(
        "SELECT curated_through, last_run_outcome FROM agents WHERE id = $1", cid
    )
    assert done["last_run_outcome"] == "ran", "the run in flight still owns its terminal outcome"
    assert done["curated_through"] > seeded


# --- The window the fence is responsible for (STAS-250). A compare-and-set only
# protects what it covers: the statement refuses a position that already moved,
# but it has to also hold the row from the moment it decides until the curation it
# is stamping is committed. These two pin that window and the crash boundary.


async def _fenced_commit(conn, cid: UUID, read: Position, through: Position) -> Position:
    """One lane's whole commit: the fenced advance on the transaction that publishes
    its writes. This is the shape `scoped_curation_service.run` commits under."""
    async with conn.transaction():
        return await agent_service.advance_watermark(conn, cid, read, through)


@pytest.mark.asyncio
async def test_the_fence_holds_the_agent_row_until_its_commit_lands(client: AsyncClient, _db_pool):
    """The window between deciding and committing is the one a competing writer used
    to fall into: two lanes reading the same position both pass their own fence, and
    the second discards the first. Holding the row from the match to the commit is
    what makes that impossible, so a rival that starts its fenced commit while the
    first transaction is still open provably waits on it — and is then refused, so
    the first run's progress stands. Nothing here assumes a duration: the test polls
    until Postgres reports the rival blocked BY the holding backend (the row lock the
    fence leaves uncommitted), then releases the holder, and a rival that finished
    early fails the assertion outright rather than passing."""
    _key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    cid = UUID(curator["id"])
    seed = Position(datetime(2026, 6, 1, tzinfo=UTC))
    await _db_pool.execute(
        "UPDATE agents SET curated_through = NULL, curated_through_event_id = NULL WHERE id = $1",
        cid,
    )
    await agent_service.mark_curated(cid, NEVER, seed)

    first = Position(datetime(2026, 7, 1, tzinfo=UTC))
    rival = Position(datetime(2026, 8, 1, tzinfo=UTC))

    async with _db_pool.acquire() as holder, _db_pool.acquire() as rival_conn:
        holder_pid = await holder.fetchval("SELECT pg_backend_pid()")
        rival_pid = await rival_conn.fetchval("SELECT pg_backend_pid()")
        async with holder.transaction():
            assert await agent_service.advance_watermark(holder, cid, seed, first) == first
            rival_write = asyncio.create_task(_fenced_commit(rival_conn, cid, seed, rival))

            for _ in range(600):  # a 3s ceiling on reaching the lock, not a timing bet
                assert not rival_write.done(), (
                    "the competing writer completed its advance while the first run's "
                    "transaction was still open — the fence does not cover the commit window"
                )
                blocked_by = await _db_pool.fetchval(
                    "SELECT pg_blocking_pids($1) @> array[$2::int]",
                    rival_pid,
                    holder_pid,
                )
                if blocked_by:
                    break
                await asyncio.sleep(0.005)
            else:
                pytest.fail("the competing writer never blocked on the first run's open fence")

        with pytest.raises(agent_service.CuratorWatermarkConflict):
            await rival_write

    kept = await _db_pool.fetchrow(
        "SELECT curated_through, curated_through_event_id FROM agents WHERE id = $1", cid
    )
    assert curation_service.position_of(kept) == first


@pytest.mark.asyncio
async def test_a_failure_after_the_fence_publishes_neither_the_watermark_nor_the_window(
    client: AsyncClient, _db_pool
):
    """The crash boundary of the same window. A lane commits its watermark in the one
    transaction that publishes its writes, so a failure raised after the fenced
    statement has already matched must roll the stamp back with everything else: a
    run that advanced the marker and then died would report a stretch of history as
    curated that it never wrote, and the feed would never offer it again — which is
    the loss this card exists to make impossible, in the opposite direction."""
    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    cid = UUID(curator["id"])
    read = Position(datetime(2026, 6, 1, tzinfo=UTC))
    await _db_pool.execute(
        "UPDATE agents SET curated_through = NULL, curated_through_event_id = NULL WHERE id = $1",
        cid,
    )
    await agent_service.mark_curated(cid, NEVER, read)
    await client.post(
        "/api/v1/me/pages/new", json={"name": "After the fence", "content": "x"}, headers=_auth(key)
    )

    async with _db_pool.acquire() as conn:
        with pytest.raises(RuntimeError, match="publish failed after the fence"):
            async with conn.transaction():
                await agent_service.advance_watermark(
                    conn, cid, read, Position(datetime(2026, 7, 1, tzinfo=UTC))
                )
                raise RuntimeError("publish failed after the fence")

    kept = await _db_pool.fetchrow(
        "SELECT curated_through, curated_through_event_id FROM agents WHERE id = $1", cid
    )
    assert curation_service.position_of(kept) == read, "the crashed run advanced the marker"
    assert await curation_service.has_changes_since(uid, uid, read, wiki="internal"), (
        "the crashed run's window stopped being offered to the next one"
    )


@pytest.mark.asyncio
async def test_text_bounded_feed_eventually_covers_every_event(client, pool):
    """A text budget slows the watermark but never strands an event.

    Each pass must hand the curator at most `max_event_chars` of content and must
    still move forward, so an oversized corpus drains run by run instead of
    plateauing on the same first batch (#1272)."""
    _, uid = await _register(client)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    await pool.executemany(
        "INSERT INTO history_events (owner_user_id,created_by,agent_name,event_type,session_id,content,created_at) "
        "VALUES ($1,$1,'test','user_message','text-budget-test',$2,$3)",
        [(uid, str(i) * 60, base + timedelta(minutes=i)) for i in range(5)],
    )
    since = base - timedelta(seconds=1)
    target = base + timedelta(hours=1)
    position = Position(since)
    seen = []
    passes = 0
    while since < target:
        through = await curation_service.complete_through(
            uid, position, target, wiki="internal", max_event_chars=100
        )
        assert through.at > since
        batch = await pool.fetch(
            "SELECT content FROM history_events WHERE owner_user_id=$1 "
            "AND created_at>$2 AND created_at<=$3 ORDER BY created_at,id",
            uid,
            since,
            through.at,
        )
        assert sum(len(row["content"]) for row in batch) <= 100
        seen.extend(row["content"] for row in batch)
        since = through.at
        position = through
        passes += 1
        assert passes <= 5
    assert passes == 5
    assert seen == [str(i) * 60 for i in range(5)]


@pytest.mark.asyncio
async def test_an_oversized_first_timestamp_group_is_forfeited_and_named(client, pool, caplog):
    """INVERTED ON PURPOSE: #1272 kept an oversized first group, this card writes it off.

    The rule this test used to pin — "an oversized FIRST group is never refused" — existed
    because a drain that refused its first group re-read the same characters forever (#1272).
    STAS-497 measured why keeping that rule costs a lane: the largest same-instant group ahead
    of one founder watermark is 390,825 characters, which is about 35 hours of read at the
    priced 0.326s a character, against a personal read share of 270 seconds. A group nobody
    can carry is therefore not a pass, and cramming it into one is what made that lane spend
    566s of its 570s wall and commit nothing, night after night.

    The plateau #1272 feared cannot come back through this door, and the assertion below is
    the proof of that and not only of the skip: the watermark stands on the LAST EVENT THE
    PASS WAS HANDED, at a later instant than the forfeited one, so the forfeited instant sits
    behind the watermark and is never offered again. `test_text_bounded_feed_eventually_covers
    _every_event` stays green as the same proof at the walk level.

    What replaces the old guarantee is the loud record: 514 characters that will never be
    curated are named by instant and size, because after this line no part of the system
    remembers they existed.
    """
    _, uid = await _register(client)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    await pool.executemany(
        "INSERT INTO history_events (owner_user_id,created_by,agent_name,event_type,session_id,content,created_at) "
        "VALUES ($1,$1,'test','user_message','text-budget-test',$2,$3)",
        [
            (uid, "large" * 100, base),
            (uid, "same timestamp", base),
            (uid, "next", base + timedelta(seconds=1)),
        ],
    )
    target = base + timedelta(hours=1)
    start = Position(base - timedelta(seconds=1))

    with caplog.at_level(logging.WARNING, logger="backend.services.curation_service"):
        # A pass reads its feed before it commits, and the feed is what says the forfeit out
        # loud; `complete_through` stands on the same decision and prints nothing itself.
        feed = await curation_service.changes_since(
            uid, uid, start, wiki="internal", max_event_chars=100
        )
        through = await curation_service.complete_through(
            uid, start, target, wiki="internal", max_event_chars=100
        )

    assert [event["content"] for event in feed["history"]] == ["next"], (
        "the pass was handed the group it can carry, and not the 514-character front"
    )
    assert feed["history_has_more"] is True
    assert through.at == base + timedelta(seconds=1) and through.event_id is not None, (
        "the watermark stands on the event it carried, so the forfeited instant is behind it"
    )
    forfeits = [
        r.getMessage() for r in caplog.records if "forfeits unread instant" in r.getMessage()
    ]
    assert len(forfeits) == 1, forfeits
    assert base.isoformat() in forfeits[0] and "514 characters" in forfeits[0]

    remainder = await curation_service.changes_since(uid, uid, through, wiki="internal")
    assert remainder["history"] == [], (
        "the forfeited instant is outside every future feed — that is the cost of the skip"
    )
    assert await curation_service.complete_through(
        uid, through, target, wiki="internal", max_event_chars=100
    ) == Position(at=target)


@pytest.mark.asyncio
async def test_the_feed_a_draining_pass_is_handed_ends_where_its_commit_will_stand(client, pool):
    """The feed and the commit are cut by one budget, in one place.

    A drain pass reads through `/changes` and commits through `complete_through`. If the
    two bounded themselves separately, a pass could be handed two events and commit three,
    and the drain would advance past history no model ever read — a drain that looks like
    it is progressing while it quietly skips its backlog. So the assertion is about the
    boundary, not about the arithmetic: the last event shown IS the event the run stands
    on, and the event that was not shown is exactly what the next read returns.
    """
    _, uid = await _register(client)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    await pool.executemany(
        "INSERT INTO history_events (owner_user_id,created_by,agent_name,event_type,session_id,content,created_at) "
        "VALUES ($1,$1,'test','user_message',$2,$3,$4)",
        [(uid, f"drain-budget-{i}", "x" * 40, base + timedelta(minutes=i)) for i in range(3)],
    )
    start = Position(base - timedelta(seconds=1))
    budget = 90  # two events fit inside it; the third would overflow it
    feed = await curation_service.changes_since(
        uid, uid, start, wiki="internal", max_event_chars=budget
    )
    through = await curation_service.complete_through(
        uid,
        start,
        base + timedelta(hours=1),
        wiki="internal",
        max_event_chars=budget,
    )
    assert feed["counts"]["history"] == 2 and feed["history_has_more"] is True
    assert feed["history"][-1]["created_at"] == curation_service._iso(through.at), (
        "the feed ended somewhere other than where the commit will stand"
    )
    unread = await curation_service.changes_since(
        uid, uid, through, wiki="internal", max_event_chars=budget
    )
    assert [event["content"] for event in unread["history"]] == ["x" * 40]
    # A reader the drain is not — one asking for the feed with no budget in hand — is
    # still served the whole feed, bounded only by the cap it has always been bounded by.
    assert (await curation_service.changes_since(uid, uid, start, wiki="internal"))["counts"][
        "history"
    ] == 3


@pytest.mark.asyncio
async def test_only_a_reader_at_the_drains_own_position_is_sized_by_that_drain(client, pool):
    """The budget belongs to a pass, and only that pass asks for it.

    `/changes` is a human's endpoint as much as the curator's, so sizing every request by
    a curator's wall would truncate a person's own look at their history the moment a drain
    started. The discriminator is the position: a drain pass always reads at the instant its
    pair names, and any other request is served in full. Two curators cannot both answer one
    request either — the wiki and the folder decide which row's wall it is.
    """
    from backend.services import scoped_curation_service

    key, uid = await _register(client)
    standing_at = datetime(2026, 2, 2, tzinfo=UTC)
    # No drain anywhere: nobody is sized, and nothing about the feed changes.
    assert await curation_service.drain_pass_budget(uid, Position(standing_at), "internal") is None
    curator = await agent_service.get_or_create_curator(uid, wiki="internal")
    await pool.execute(
        "UPDATE agents SET drain_through = $2 WHERE id = $1",
        UUID(curator["id"]),
        standing_at,
    )
    row = await agent_service.get_agent_by_id(UUID(curator["id"]))
    budget = await curation_service.drain_pass_budget(uid, Position(standing_at), "internal")
    calibration = scoped_curation_service.curator_calibration
    rate, _source = await calibration.price(await calibration.key_from_configuration(row))
    assert budget == scoped_curation_service.input_budget(
        agent_service.run_wall_seconds(row),
        rate,
        max_chars=scoped_curation_service.max_pass_input_chars(row),
    ), "the feed was sized by something other than the wall this run will be wrapped in"
    # The same instant on the other wiki, and an instant one second off, are both readers
    # this drain is not.
    assert await curation_service.drain_pass_budget(uid, Position(standing_at), "external") is None
    assert (
        await curation_service.drain_pass_budget(
            uid, Position(standing_at + timedelta(seconds=1)), "internal"
        )
        is None
    )
    # And a drain belonging to one folder's curator does not size the workspace-wide feed:
    # the wall that bounds a pass is the wall of the lane being read, not of whichever
    # curator happens to be behind.
    folder = await client.post(
        "/api/v1/me/session-folders", json={"name": "drain-scope"}, headers=_auth(key)
    )
    assert folder.status_code == 200
    folder_id = UUID(folder.json()["id"])
    folder_curator = await agent_service.create_folder_curator(uid, folder_id)
    await pool.execute(
        "UPDATE agents SET drain_through = $2 WHERE id = $1",
        UUID(folder_curator["id"]),
        standing_at,
    )
    assert (
        await curation_service.drain_pass_budget(uid, Position(standing_at), "internal") == budget
    ), "a folder curator's wall sized the workspace-wide feed"
    sized = await curation_service.drain_pass_budget(
        uid, Position(standing_at), "internal", folder_id
    )
    folder_row = await agent_service.get_agent_by_id(UUID(folder_curator["id"]))
    folder_rate, _folder_source = await calibration.price(
        await calibration.key_from_configuration(folder_row)
    )
    assert sized == scoped_curation_service.input_budget(
        agent_service.run_wall_seconds(folder_row),
        folder_rate,
        max_chars=scoped_curation_service.max_pass_input_chars(folder_row),
    ), "the folder's feed was not sized by its own curator's wall"
    re_read_row = await agent_service.get_agent_by_id(UUID(folder_curator["id"]))
    re_read_rate, _re_read_source = await calibration.price(
        await calibration.key_from_configuration(re_read_row)
    )
    assert sized == scoped_curation_service.input_budget(
        agent_service.run_wall_seconds(re_read_row),
        re_read_rate,
        max_chars=scoped_curation_service.max_pass_input_chars(re_read_row),
    )


def _turn_bracket(records, agent_id) -> list[str]:
    """The two lines that bracket one curator turn, in the order they were logged.

    Filtered by logger name and by the bracket's own words, never by position in the
    record list: a passing curator run also logs its catch-up chain's decision, and the
    meter line of the scoped lane starts with `curator pass=`.
    """
    return [
        record.getMessage()
        for record in records
        if record.name == "backend.tasks.agent_schedules"
        and f"curator {agent_id} turn " in record.getMessage()
    ]


@pytest.mark.asyncio
async def test_a_curator_turn_is_bracketed_by_its_lane_at_both_ends(
    client: AsyncClient, sprite_exec, _db_pool, monkeypatch, caplog
):
    """A curator run names its lane when it starts and its wall time when it ends.

    Measured on a copy of production: a `run_curator_now` took 1437.8 s and the worker
    wrote no application line for any of it. The reason is the lane, not a lost record
    — the personal-wiki lane's own body has no INFO record at all, so a 24-minute
    personal backfill and a stalled scoped backfill produced the same empty log. The
    bracket is what separates them, and it is also the line that tells an operator
    which of the two meters they should expect to see next.
    """
    from backend.services import scoped_curation_service, sprite_agent_service
    from backend.tasks import agent_schedules
    from backend.tasks.agent_schedules import _run_curator_now
    from backend.tasks.session_titles import generate_session_title

    monkeypatch.setattr(generate_session_title, "delay", lambda *a, **k: None)
    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    cid = UUID(curator["id"])
    await _push_one(client, key, "conv-bracket", datetime.now(UTC) - timedelta(hours=1))

    with caplog.at_level(logging.INFO, logger="backend.tasks.agent_schedules"):
        await _run_curator_now(cid, metered=False)
        personal = _turn_bracket(caplog.records, cid)

    assert len(personal) == 2, personal
    started, finished = personal
    assert "turn started lane=personal full_history=False metered=False" in started
    assert "turn finished lane=personal wall=" in finished
    assert float(finished.rsplit("wall=", 1)[1].removesuffix("s")) >= 0.0
    # The two shapes the surrounding suite asserts on: `not moved` is the clamp's
    # words at test_curator.py, and `curator pass=` is the scoped meter's prefix.
    assert all("not moved" not in line for line in personal)
    assert all(not line.startswith("curator pass=") for line in personal)

    # The scoped lane: the same bracket, naming the lane that owes a meter line after
    # it. The turn body and the workspace lookup are not this assertion, so both are
    # stubbed; `workspace is not None` — the lane decision — runs for real.
    caplog.clear()
    # The chain stub exists so this test cannot dial a broker: whether the next pass
    # is queued is `_queue_curator_catchup`'s business and is asserted in
    # test_agent_schedule_alerts.py, not here.
    monkeypatch.setattr(agent_schedules.run_curator_now, "apply_async", lambda **kw: None)

    async def scoped_workspace(_agent):
        return {"id": uuid4()}

    monkeypatch.setattr(scoped_curation_service, "workspace_for_agent", scoped_workspace)
    monkeypatch.setattr(sprite_agent_service, "run_scheduled", AsyncMock(return_value=None))

    with caplog.at_level(logging.INFO, logger="backend.tasks.agent_schedules"):
        await _run_curator_now(cid, full_history=True, metered=False)
        scoped = _turn_bracket(caplog.records, cid)

    assert len(scoped) == 2, scoped
    assert "turn started lane=scoped full_history=True metered=False" in scoped[0]
    assert "turn finished lane=scoped wall=" in scoped[1]


# ---------------------------------------------------------------------------
# STAS-456: a personal-lane curator wall that cuts, cuts as a cut - and an
# abandoned turn commits nothing. Both tests patch at the seam the wall wraps
# (the harness stream generator / the turn), NOT at `run_scheduled`, because the
# wall lives inside `run_scheduled`: patching that seam cannot fail a deleted wall.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_personal_wall_cut_arrives_as_a_cut_not_a_cleanup_error(
    client: AsyncClient, sprite_exec, _db_pool, monkeypatch, caplog
):
    """A turn that outlives its wall ends in `RunCeilingExceeded`, not the harness error.

    Measured on the founder copy: a curator run lived 1266 s and died with
    `agent turn failed: aclose(): asynchronous generator is already running`. That was the
    wall's own cleanup talking - the cancellation reached `aclose()` while the generator's
    frame was still running in the un-cancelled in-flight `anext` task, and that RuntimeError
    replaced the cancellation, so `run_chat` laundered it into a harness failure and the wall
    never resolved as a cut. STAS-457 reaps the pull first; STAS-456 then drives the cut
    through the cooperative stop flag (with the outer `wait_for` only as the rescue).

    This test drives a turn that never finishes within a tiny wall and asserts the cut is
    clean: a `RunCeilingExceeded` naming the unread feed, no message containing `aclose`,
    the drain/watermark pair unmoved, and every redis key the run held gone rather than
    left to its TTL.
    """
    from backend.services import agent_service, sprite_agent_service
    from backend.tasks import agent_schedules
    from backend.tasks.agent_schedules import _run_curator_now

    monkeypatch.setattr(agent_schedules.run_curator_now, "apply_async", lambda **kw: None)

    async def _no_chain(*a, **k):
        return None

    monkeypatch.setattr(agent_schedules, "_dispatch_curator_catchup", _no_chain)

    # A turn that reads the harness stream and never finishes: the generator blocks on the
    # box (the exec read never returns), exactly the state the aclose bug caught mid-flight.
    async def blocking_exec_stream(sprite, argv, *, env, cwd=None):
        await asyncio.sleep(10)
        yield {"exit_code": 0}  # unreachable while the wall stands

    from backend.services import sprite_service

    monkeypatch.setattr(sprite_service, "exec_stream", blocking_exec_stream)
    monkeypatch.setattr(sprite_agent_service, "_STOP_POLL_SECONDS", 0.02)
    monkeypatch.setattr(sprite_agent_service, "_WALL_RESCUE_GRACE_SECONDS", 0.5)
    monkeypatch.setattr(agent_service, "run_wall_seconds", lambda _agent: 0.5)

    _key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    cid = UUID(curator["id"])
    await _db_pool.execute(
        "INSERT INTO history_events (owner_user_id,created_by,agent_name,event_type,"
        "session_id,content,created_at) "
        "VALUES ($1,$1,'test','user_message','conv-wallcut','some work',"
        "(now() - interval '1 hour'))",
        uid,
    )

    before = await agent_service.get_agent_by_id(cid)
    before_pair = curation_service.drain_of(before)
    before_curated = before["curated_through"]

    with caplog.at_level(logging.INFO):
        with pytest.raises(sprite_agent_service.RunCeilingExceeded) as exc:
            await _run_curator_now(cid, metered=False)

    message = str(exc.value)
    assert "aclose" not in message, message
    assert "left the feed unread, reading from" in message, message
    assert not any("aclose" in record.getMessage() for record in caplog.records)

    # The second exit: force the rescue. With the cooperative stop disabled, the ONLY
    # thing that ends the turn is the outer `wait_for` cancelling it, which lands in
    # `_stoppable`'s `finally` with the frame still in the un-cancelled in-flight pull -
    # the exact state that used to raise `aclose(): ... already running`. `_release_pending_pull`
    # there reaps the pull before closing, so the ORIGINAL cancellation is what propagates
    # and it still resolves as a clean `RunCeilingExceeded`. Removing that reap turns this
    # same scenario back into the reported harness error.
    async def _no_request_stop(_session_id):
        return False

    monkeypatch.setattr(sprite_agent_service, "request_stop", _no_request_stop)
    caplog.clear()
    with caplog.at_level(logging.INFO):
        with pytest.raises(sprite_agent_service.RunCeilingExceeded) as exc2:
            await _run_curator_now(cid, metered=False)
    assert "aclose" not in str(exc2.value), str(exc2.value)
    assert not any("aclose" in record.getMessage() for record in caplog.records)

    after = await agent_service.get_agent_by_id(cid)
    assert after["last_run_outcome"] == "failed", after["last_run_error"]
    assert "aclose" not in (after["last_run_error"] or "")
    assert curation_service.drain_of(after) == before_pair, "a cut run moved the drain pair"
    assert after["curated_through"] == before_curated, "a cut run advanced the watermark"

    # Every lock/flag the run held in redis is released, not left to expire.
    live = set(sprite_exec.redis.data)
    assert not any(k.startswith("agent-turn") for k in live), live
    assert f"agent-run:{cid}" not in live, live


@pytest.mark.asyncio
async def test_a_stopped_personal_curator_turn_commits_nothing(
    client: AsyncClient, sprite_exec, _db_pool, monkeypatch, caplog
):
    """A turn that comes back stopped advances no drain pair and does not report `ran`.

    `run_chat` maps a stop to `STOPPED_NOTE` and returns normally, so before STAS-456 a
    user pressing Stop on a personal-lane curator run fell through to the drain commit and
    `mark_run_succeeded` on a feed nobody finished reading. The rule now lives where the
    turn returns (in `_run_scheduled_turn`, shared by both dispatchers), so an abandoned
    turn reaches none of `complete_through`'s commit, `_commit_personal_drain`,
    `mark_curated`, or `mark_run_succeeded`.
    """
    from backend.services import sprite_agent_service
    from backend.tasks import agent_schedules
    from backend.tasks.agent_schedules import _run_curator_now

    monkeypatch.setattr(agent_schedules.run_curator_now, "apply_async", lambda **kw: None)

    async def _no_chain(*a, **k):
        return None

    monkeypatch.setattr(agent_schedules, "_dispatch_curator_catchup", _no_chain)

    # The turn comes back with the stopped note - a user Stop, or the wall's cooperative
    # flag; one codepath downstream either way.
    monkeypatch.setattr(
        sprite_agent_service,
        "_scheduled_chat_turn",
        AsyncMock(return_value=sprite_agent_service.STOPPED_NOTE),
    )

    _key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    cid = UUID(curator["id"])
    base = datetime(2026, 1, 1, tzinfo=UTC)
    await _db_pool.executemany(
        "INSERT INTO history_events (owner_user_id,created_by,agent_name,event_type,"
        "session_id,content,created_at) "
        "VALUES ($1,$1,'test','user_message',$2,$3,$4)",
        [(uid, f"stopped-{i}", f"work {i}", base + timedelta(days=i)) for i in range(3)],
    )
    drain_at = base - timedelta(days=1)
    await _db_pool.execute(
        "UPDATE agents SET curated_through = NULL, drain_through = $2 WHERE id = $1",
        cid,
        drain_at,
    )

    with caplog.at_level(logging.INFO, logger="backend.tasks.agent_schedules"):
        with pytest.raises(sprite_agent_service.RunCeilingExceeded) as exc:
            await _run_curator_now(cid, full_history=True, metered=False)

    assert "left the feed unread" in str(exc.value)
    assert "aclose" not in str(exc.value)

    row = await agent_service.get_agent_by_id(cid)
    assert row["last_run_outcome"] == "failed", row["last_run_error"]
    assert row["last_run_outcome"] != "ran"
    # The drain pair is byte-identical to where the dispatch found it: nothing moved.
    assert curation_service.drain_of(row) == (drain_at, {}), curation_service.drain_of(row)
    assert row["curated_through"] is None, row["curated_through"]
    # No pass meter for a pass that never committed.
    assert not any(record.getMessage().startswith("curator pass=") for record in caplog.records), [
        record.getMessage() for record in caplog.records
    ]


@pytest.mark.asyncio
async def test_a_committed_personal_drain_pass_prints_the_meter(
    client: AsyncClient, sprite_exec, _db_pool, monkeypatch, caplog
):
    """AC (a) observability: the personal lane now writes one `curator pass=` per commit.

    `curator pass=` was scoped-only, so a personal-lane run that committed a pass left no
    per-pass line and its progress was readable only from the row - the reason AC (a) was
    unobservable on the copy, whose curator runs on this lane. This is the positive control
    for the meter, and it keeps the line out of `_turn_bracket`'s record filter.
    """
    from backend.tasks import agent_schedules
    from backend.tasks.agent_schedules import _run_curator_now

    monkeypatch.setattr(agent_schedules.run_curator_now, "apply_async", lambda **kw: None)

    async def _no_chain(*a, **k):
        return None

    monkeypatch.setattr(agent_schedules, "_dispatch_curator_catchup", _no_chain)

    _key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    cid = UUID(curator["id"])
    base = datetime(2026, 1, 1, tzinfo=UTC)
    await _db_pool.executemany(
        "INSERT INTO history_events (owner_user_id,created_by,agent_name,event_type,"
        "session_id,content,created_at) "
        "VALUES ($1,$1,'test','user_message',$2,$3,$4)",
        [(uid, f"meter-{i}", f"work {i}", base + timedelta(days=i)) for i in range(3)],
    )
    await _db_pool.execute(
        "UPDATE agents SET curated_through = NULL, drain_through = $2 WHERE id = $1",
        cid,
        base - timedelta(days=1),
    )

    with caplog.at_level(logging.INFO, logger="backend.tasks.agent_schedules"):
        await _run_curator_now(cid, full_history=True, metered=False)
        meters = [
            record.getMessage()
            for record in caplog.records
            if record.getMessage().startswith("curator pass=")
        ]
        bracket = _turn_bracket(caplog.records, cid)

    assert len(meters) == 1, meters
    assert f"agent={cid}" in meters[0]
    assert "lane=personal" in meters[0] and "committed_through=" in meters[0]
    # The meter must never collide with the turn-bracket filter.
    assert all("curator pass=" not in line for line in bracket), bracket

    row = await agent_service.get_agent_by_id(cid)
    assert row["last_run_outcome"] == "ran", row["last_run_error"]
    assert curation_service.drain_of(row) is None  # the drain finished and handed off
