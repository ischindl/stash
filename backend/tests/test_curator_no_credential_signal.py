"""A self-hosted stack with no model must not let its curators idle in silence.

The beat already records why a tick stopped (`last_run_outcome =
'skipped_no_credential'` on the agent row), but a designed skip is a *resolved*
outcome, so the stale-curator watchdog deliberately stays quiet and the column
carried the whole story in a place nothing rendered. On a self-host box with no
`ANTHROPIC_API_KEY` and no connected model endpoint that meant the Memory
curator never ran, forever, with nothing in the UI, the log, or the pager to say
so.

These tests pin the loud half of that state on the backend: the beat says the
block out loud at WARNING with both remedies named, and the skip still never
pages — a self-hosting installation has no alert destination to page, which is
exactly why its signal is the log line plus the UI state.

The gate is the real one: nothing patches `agent_auth.resolve`. The scope simply
owns no credential row and the backend holds no key, which is precisely the
installed-and-unconfigured self-host profile this card is about. Patching the
resolver would only prove the branch exists, not that it fires.
"""

import logging
import uuid
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from cryptography.fernet import Fernet
from httpx import AsyncClient

from backend.config import settings
from backend.database import get_pool
from backend.services import (
    agent_auth,
    agent_run_accounts,
    agent_service,
    memory_service,
    sprite_agent_service,
)
from backend.tasks import agent_schedules

from .conftest import FakeRedis
from .test_agent_schedule_alerts import _capture_alerts
from .test_curator import _auth, _register
from .test_developer_platform import _developer


@pytest.fixture(autouse=True)
def _run_lock_broker(monkeypatch: pytest.MonkeyPatch) -> None:
    """An in-memory broker for the beat's per-agent run lock.

    The beat takes `sprite_agent_service.agent_run_lock` before it reaches the
    credential gate, so every test here needs *a* Redis; CI provisions none, and
    the suite's only fake is `FakeRedis`. `sprite_exec` is the fixture upstream
    asks for when it wants that fake, but it also hands the scope a Claude
    credential — the exact state this file is about not having — so the lock is
    faked on its own and the resolver stays untouched.
    """
    monkeypatch.setattr(sprite_agent_service, "_get_redis", lambda: FakeRedis())
    # Two tests here store an endpoint credential, and credential storage is
    # Fernet-encrypted; CI has no INTEGRATIONS_ENCRYPTION_KEY.
    monkeypatch.setattr(settings, "INTEGRATIONS_ENCRYPTION_KEY", Fernet.generate_key().decode())


def _self_host_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stack as installed by someone who changed nothing: no backend key, and
    a scope with zero `user_agent_credentials` rows (the caller registers a fresh
    user), so the real resolver has nothing to hand a run."""
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", None)
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "local")


async def _scheduled_curator_with_work(user_id: uuid.UUID) -> dict:
    """A curator on the beat right now with something to read — the state a
    self-hoster has once they have used the product at all."""
    agent = await agent_service.get_or_create_curator(user_id)
    await _make_due(agent)
    await memory_service.push_event(
        user_id, "test", "user_message", "hello", user_id, f"sess-{uuid.uuid4()}"
    )
    return agent


async def _make_due(agent: dict) -> None:
    """Put the agent one cron tick behind, as it is every day for a scheduled
    curator. The beat consumes the tick up front, so a repeat has to rewind it."""
    await get_pool().execute(
        "UPDATE agents SET schedule_cron = '* * * * *', last_run_at = $2 WHERE id = $1",
        agent["id"],
        datetime.now(UTC) - timedelta(minutes=5),
    )


def _warning_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The beat's own WARNING lines, which are the signal a self-hoster reads."""
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "backend.tasks.agent_schedules" and r.levelno >= logging.WARNING
    ]


async def _outcome(agent_id: uuid.UUID) -> tuple[str | None, str | None]:
    row = await get_pool().fetchrow(
        "SELECT last_run_outcome, last_run_error FROM agents WHERE id = $1", agent_id
    )
    return row["last_run_outcome"], row["last_run_error"]


@pytest.mark.asyncio
async def test_self_host_curator_is_skipped_on_every_tick(
    client: AsyncClient, pool, monkeypatch: pytest.MonkeyPatch
):
    """The permanent skip, measured through the real gate.

    The point is the repetition: the first tick records the block and the next
    day's tick records it again, because nothing about the row gets any better on
    its own. `last_run_error` stays NULL by design — a designed skip is not a
    failed run — which is why the UI has to read the outcome, not the error.
    """
    _self_host_profile(monkeypatch)
    _, user_id = await _register(client)
    agent = await _scheduled_curator_with_work(user_id)

    assert await agent_schedules._run_due() == 0
    assert await _outcome(agent["id"]) == ("skipped_no_credential", None)

    await _make_due(agent)
    assert await agent_schedules._run_due() == 0
    assert await _outcome(agent["id"]) == ("skipped_no_credential", None)

    # The meter carries the same fact the agent row carries, and unlike the row it
    # keeps both ticks: `agents` holds one outcome and the newest skip overwrites the
    # older one, which is exactly why "how many nights did this run all week" was
    # unanswerable before the meter existed. One row per tick, each naming its gate.
    metered = await get_pool().fetch(
        "SELECT lane, reason, estimated FROM agent_run_accounts WHERE agent_id = $1 ORDER BY observed_at",
        agent["id"],
    )
    assert [dict(row) for row in metered] == [
        {"lane": "personal", "reason": "no_credential", "estimated": False},
        {"lane": "personal", "reason": "no_credential", "estimated": False},
    ]


@pytest.mark.asyncio
async def test_no_credential_skip_logs_a_warning_naming_its_real_cause(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    """`docker compose logs` has to explain itself, with the cause the site knew.

    A self-hoster's first stop is the container log, so the beat's own line is
    the one signal guaranteed to reach someone who never opens the Settings
    screen. INFO is buried in a beat that ticks every minute; the block has to
    be a WARNING and it has to name what to connect.

    What it names here is a connected local model endpoint, NOT `ANTHROPIC_API_KEY`.
    This lane is `agent_auth.resolve` under `AGENT_EXEC_MODE=local`, and that path never
    reads the backend's key at all: the sentence this test replaced blamed a key the
    lane could not have used, which is the misattribution ruling 11 removes. The
    two-remedies wording keeps a home where it is true, in the scoped lane's refusal,
    pinned by `test_scoped_lane_refusal_names_both_remedies` below.
    """
    _self_host_profile(monkeypatch)
    _, user_id = await _register(client)
    await _scheduled_curator_with_work(user_id)

    with caplog.at_level(logging.WARNING, logger="backend.tasks.agent_schedules"):
        assert await agent_schedules._run_due() == 0

    said = _warning_lines(caplog)
    assert any("no runnable model" in m and "local model endpoint" in m.lower() for m in said), said
    assert not any("ANTHROPIC_API_KEY" in m for m in said), said


@pytest.mark.asyncio
async def test_scoped_lane_refusal_names_both_remedies(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    """The two-remedies guarantee stays pinned, on the lane that has both remedies.

    A scoped run is the one lane for which the backend's key really is a way out, so
    this is where a stack with neither provider names both. Reached through the beat
    with an UNFLAGGED curator whose workspace carries an External wiki, so it is not
    entangled with the cross-account refusal a flagged account meets instead.
    """
    _self_host_profile(monkeypatch)
    _api_key, _body, workspace = await _developer(client)
    scope_uid = UUID(workspace["scope_user_id"])
    curator = await agent_service.get_or_create_curator(scope_uid, wiki="external")
    await _make_due(curator)

    with caplog.at_level(logging.WARNING, logger="backend.tasks.agent_schedules"):
        assert await agent_schedules._run_due() == 0

    said = _warning_lines(caplog)
    assert any(
        "no runnable model" in m
        and "ANTHROPIC_API_KEY" in m
        and "local model endpoint" in m.lower()
        for m in said
    ), said


@pytest.mark.asyncio
async def test_a_dead_flagged_box_is_blamed_on_the_box(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    """The account switched the cloud off; the log must not blame the cloud for it.

    A flagged account whose box is down is the state ruling R1 is about: the lane
    refuses and names that `base_url`, and the row still reads `skipped_no_credential`
    with a NULL `last_run_error` (ruling 12: a designed skip is not a failed run).
    `ANTHROPIC_API_KEY` is set here on purpose -- it is the answer a fallback would
    have taken, and it appears nowhere in what the beat says.
    """
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-test-key")
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "local")
    _, user_id = await _register(client)
    box = "http://box-down.lan:9/v1"
    credential_id = await agent_auth.store_credential(
        user_id,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(box, "qwen", 32768, thinking_format="none"),
        name="box-down",
    )
    await agent_auth.set_default_local_credential(user_id, credential_id)
    agent = await _scheduled_curator_with_work(user_id)

    with caplog.at_level(logging.WARNING, logger="backend.tasks.agent_schedules"):
        assert await agent_schedules._run_due() == 0

    said = _warning_lines(caplog)
    assert any("no runnable model" in m and box in m for m in said), said
    assert not any("ANTHROPIC_API_KEY" in m for m in said), said
    assert await _outcome(agent["id"]) == ("skipped_no_credential", None)


@pytest.mark.asyncio
async def test_no_credential_skip_still_never_pages(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """The designed-skip doctrine stays intact — this card adds visibility, not
    a pager. Slack alerting cannot even fire on the installation this symptom is
    about, and paging an operator every day for a state the UI now states would
    train them to ignore the pager."""
    _self_host_profile(monkeypatch)
    _, user_id = await _register(client)
    agent = await _scheduled_curator_with_work(user_id)
    assert await agent_schedules._run_due() == 0

    # Stale watermark plus pending work: the exact shape that pages a `failed`
    # or unresolved `started` curator.
    await get_pool().execute(
        "UPDATE agents SET curated_through = $2 WHERE id = $1",
        agent["id"],
        datetime.now(UTC) - timedelta(hours=72),
    )
    sent = _capture_alerts(monkeypatch)

    assert await agent_schedules._alert_stale_curators() == 0
    assert sent == []


@pytest.mark.asyncio
async def test_the_curators_api_already_hands_the_block_to_the_ui(
    client, monkeypatch: pytest.MonkeyPatch
):
    """The Settings row needs no new endpoint and no router change: `GET
    /me/curators` returns the curator row whole, so the recorded block already
    reaches the client — nothing rendered it. This is the premise the frontend
    work stands on, pinned rather than assumed.
    """
    _self_host_profile(monkeypatch)
    key, user_id = await _register(client)
    agent = await _scheduled_curator_with_work(user_id)
    assert await agent_schedules._run_due() == 0

    rows = (await client.get("/api/v1/me/curators", headers=_auth(key))).json()["curators"]
    row = next(r for r in rows if r["id"] == str(agent["id"]))
    assert row["last_run_outcome"] == "skipped_no_credential"
    assert row["last_run_error"] is None


@pytest.mark.asyncio
async def test_a_successful_run_clears_the_blocked_state(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """What the UI relies on to self-clear: the outcome is one column, and the
    next resolved run overwrites the block. A user who connects a model must
    never have to dismiss anything."""
    _self_host_profile(monkeypatch)
    _, user_id = await _register(client)
    agent = await _scheduled_curator_with_work(user_id)
    assert await agent_schedules._run_due() == 0
    assert await _outcome(agent["id"]) == ("skipped_no_credential", None)

    await agent_service.mark_run_succeeded(
        agent["id"],
        cost=agent_run_accounts.RunAccount(lane="personal", wall_seconds=1.0, committed=True),
    )

    assert await _outcome(agent["id"]) == ("ran", None)


# --- The allowance, stated by the API rather than by each surface (STAS-412) ---


@pytest.mark.asyncio
async def test_the_curators_endpoint_states_the_cap_and_the_rows_carry_their_own(
    client: AsyncClient, _db_pool, billing_on
):
    """A surface can only state a limit it was given, and a per-row number can
    only come from a row.

    `free_runs_per_month` is account-level entitlement and so travels on the
    envelope, never invented from a numeral in the client; `month_run_count`
    travels on each curator row and counts that row's worked runs. The two
    coexist without one being averaged into the other: the account's allowance is
    what one curator consumes at a time, so the page has to be able to show a
    different numerator per row against one denominator.

    The denominator only exists where billing is configured, hence `billing_on`:
    the envelope question is an entitlement question, and a box with no Stripe key
    answers every one of them unlimited.
    """
    key, uid = await _register(client)
    internal = await agent_service.get_or_create_curator(uid)
    await agent_service.get_or_create_curator(uid, wiki="team")
    await get_pool().execute(
        "UPDATE agents SET month_run_count = 4, month_run_anchor = date_trunc('month', now())::date "
        "WHERE id = $1",
        internal["id"],
    )

    body = (await client.get("/api/v1/me/curators", headers=_auth(key))).json()
    assert body["free_runs_per_month"] == settings.FREE_CURATOR_RUNS_PER_MONTH

    rows = {row["curator_wiki"]: row for row in body["curators"]}
    assert rows["internal"]["month_run_count"] == 4
    assert rows["team"]["month_run_count"] == 0, "a row's count is its own, not the account's total"


@pytest.mark.asyncio
async def test_a_count_left_from_a_past_month_is_not_reported_as_spent_now(
    client: AsyncClient, _db_pool
):
    """The surface prints the row's number as runs already spent this month, so the
    number it is handed has to be this month's.

    `month_run_count` belongs to the month its own anchor names, and a lane that
    stopped being charged keeps whatever it last recorded forever — paused by its
    owner, or moved onto the customer's own endpoint, which this card takes out of
    metering for good. Echoing that stale number would print last month's work as
    this month's consumption, the same misreading the card exists to remove, so the
    payload carries `month_runs_used`: the reading the allowance gate itself
    consults. The row is not rewritten to make the readout true — the count it
    recorded stays where it was recorded.
    """
    key, uid = await _register(client)
    curator = await agent_service.get_or_create_curator(uid)
    await get_pool().execute(
        "UPDATE agents SET month_run_count = 7, month_run_anchor = "
        "(date_trunc('month', now()) - interval '1 month')::date WHERE id = $1",
        curator["id"],
    )

    body = (await client.get("/api/v1/me/curators", headers=_auth(key))).json()
    row = next(r for r in body["curators"] if r["id"] == curator["id"])
    assert row["month_run_count"] == 0, "a period already spent is not this month's consumption"
    stored = await get_pool().fetchval(
        "SELECT month_run_count FROM agents WHERE id = $1", curator["id"]
    )
    assert stored == 7, "the honest readout reads the period, it does not rewrite history"


@pytest.mark.asyncio
async def test_an_account_with_no_cap_gets_a_null_and_not_a_numeral(
    client: AsyncClient, _db_pool, billing_on
):
    """The null rule, pinned: absent means no cap, and a client must never render
    a denominator it invented for an unlimited account.

    Enterprise is an admin-granted entitlement and `is_pro` covers it along with
    paid Pro and internal emails; the response carries the difference as absence
    so that no account is shown a ceiling it does not have.

    `billing_on` because the enterprise grant is the thing under test: on an
    installation with no Stripe key every account reads uncapped, so without the
    fixture this would pass without ever consulting the grant.
    """
    key, uid = await _register(client)
    await agent_service.get_or_create_curator(uid)
    await get_pool().execute("UPDATE users SET plan = 'enterprise' WHERE id = $1", uid)

    body = (await client.get("/api/v1/me/curators", headers=_auth(key))).json()
    assert body["free_runs_per_month"] is None
    # The per-row counter still travels: an uncapped account still has a number,
    # it just has no ceiling to compare it against.
    assert all("month_run_count" in row for row in body["curators"])


@pytest.mark.asyncio
async def test_the_developer_curator_route_states_the_same_cap(
    client: AsyncClient, _db_pool, billing_on
):
    """The second surface reads the same key off its own envelope.

    The developer page's curator is a workspace-scope row, so the entitlement is
    read for the scope's owner — the same account the beat gates on — and it
    arrives beside the curator row rather than inside it, because it describes the
    account and not the agent.

    `billing_on` for the same reason as its sibling above: the numeral is a plan
    answer, and the plan is only consulted on an installation that can charge.
    """
    from .test_developer_platform import _developer

    api_key, _, workspace = await _developer(client)
    scope = {**_auth(api_key), "X-Stash-Scope": workspace["scope_user_id"]}

    # A workspace's scope user carries the enterprise entitlement, so this surface
    # reads as uncapped — and it reads that way for the same reason the beat gates
    # it that way: the allowance is looked up for the account that owns the curator
    # row, which here is the scope user, not the developer who signed in.
    scope_uid = UUID(workspace["scope_user_id"])
    body = (await client.get("/api/v1/me/developer/curator", headers=scope)).json()
    assert body["free_runs_per_month"] is None
    assert body["curator"]["month_run_count"] == 0

    # The same route on an account the allowance does constrain states the numeral.
    await get_pool().execute("UPDATE users SET plan = 'free' WHERE id = $1", scope_uid)
    capped = (await client.get("/api/v1/me/developer/curator", headers=scope)).json()
    assert capped["free_runs_per_month"] == settings.FREE_CURATOR_RUNS_PER_MONTH


# --- the deployment-named endpoint (STAS-538): the lever the operator names instead ---

DEPLOY_BOX = "http://deploy-box.lan:8000/v1"


def _deployment_endpoint_profile(monkeypatch: pytest.MonkeyPatch, *, answering: bool) -> None:
    """The operator named a box for the scoped lanes; `answering` is the box's mood."""
    monkeypatch.setattr(settings, "SCOPED_MODEL_ENDPOINT", DEPLOY_BOX)
    monkeypatch.setattr(settings, "SCOPED_MODEL_ID", "qwen3-coder")
    monkeypatch.setattr(settings, "SCOPED_MODEL_API_KEY", None)

    async def probe(base_url, api_key):
        if answering:
            return {"ok": True, "http_status": 200, "models": ["qwen3-coder"]}
        return {"ok": False, "http_status": None, "error_detail": "connection refused"}

    monkeypatch.setattr(agent_auth, "probe_local_endpoint", probe)


async def _flagged_scoped_curator(client: AsyncClient) -> tuple[dict, UUID]:
    """The founder shape: a scope account that marked a default endpoint, holding a
    scoped External-wiki curator on the beat right now."""
    _api_key, _body, workspace = await _developer(client)
    scope_uid = UUID(workspace["scope_user_id"])
    credential_id = await agent_auth.store_credential(
        scope_uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(
            "http://acct-box.lan:9/v1", "qwen", 32768, thinking_format="none"
        ),
        name="acct-box",
    )
    await agent_auth.set_default_local_credential(scope_uid, credential_id)
    curator = await agent_service.get_or_create_curator(scope_uid, wiki="external")
    await _make_due(curator)
    # Something to read, or the cost gate stops the tick for a reason unrelated to
    # the provider question this pair of tests asks. The External lane reads
    # end-user material only, so the row hangs off an end-user of the workspace.
    end_user_id = await get_pool().fetchval(
        "INSERT INTO end_users (workspace_id, external_id, name, wiki_folder_id) "
        "VALUES ($1, 'stas538-end-user', 'End User', $2) RETURNING id",
        UUID(workspace["id"]),
        UUID(workspace["external_wiki_folder_id"]),
    )
    await get_pool().execute(
        "INSERT INTO files (owner_user_id,end_user_id,name,content_type,size_bytes,storage_key,"
        "uploaded_by,extracted_text,extraction_status) "
        "VALUES ($1,$2,'Scoped backlog','text/plain',12,'test-stas538-upload',$1,"
        "'END-USER MATERIAL','done')",
        scope_uid,
        end_user_id,
    )
    return curator, scope_uid


@pytest.mark.asyncio
async def test_a_flagged_scoped_lane_dispatches_once_the_deployment_endpoint_answers(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    """The acceptance this card exists for: the mark stays, and the tick dispatches.

    Before STAS-538 the flagged account's scoped lanes skipped every tick behind the
    cross-account guard. With the deployment's endpoint configured and answering, the
    guard yields, the route knocks the deployment box only, and the beat queues the run
    unmetered -- no `skipped_no_credential`, no WARNING.
    """
    _self_host_profile(monkeypatch)
    _deployment_endpoint_profile(monkeypatch, answering=True)
    dispatched: list = []
    monkeypatch.setattr(
        agent_schedules.run_scheduled_agent,
        "delay",
        lambda *args, **kwargs: dispatched.append(args),
    )
    curator, _scope_uid = await _flagged_scoped_curator(client)

    assert await agent_schedules._run_due() == 1
    assert len(dispatched) == 1
    assert dispatched[0][0] == str(curator["id"])
    # The run was queued and stamped started; no skip, no error, no allowance charge.
    assert await _outcome(curator["id"]) == ("started", None)


@pytest.mark.asyncio
async def test_an_unanswered_deployment_endpoint_is_blamed_on_the_box(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    """The guard yields, the route knocks, and the log names the box that is off.

    The cloud key is set on purpose: it is the answer a silent chain would have taken,
    and it appears nowhere in what the beat says. The WARNING names the deployment's
    address, so the failure stays visible rather than going silent.
    """
    _self_host_profile(monkeypatch)
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-test-key")
    _deployment_endpoint_profile(monkeypatch, answering=False)
    curator, _scope_uid = await _flagged_scoped_curator(client)

    with caplog.at_level(logging.WARNING, logger="backend.tasks.agent_schedules"):
        assert await agent_schedules._run_due() == 0

    said = _warning_lines(caplog)
    assert any("no runnable model" in m and DEPLOY_BOX in m for m in said), said
    assert not any("ANTHROPIC_API_KEY" in m for m in said), said
    assert await _outcome(curator["id"]) == ("skipped_no_credential", None)
