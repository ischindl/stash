"""One stored choice: "my own box answers for this account".

`users.default_local_credential_id` is both the opt-in and the pointer. While it is set,
no lane this card owns names a cloud provider for that account, and a box that does not
answer makes those lanes REFUSE (operator ruling R1) -- never run on the backend's key
instead. While it is NULL, every lane takes the path it takes today (ruling R4), which is
what the last tests here pin rather than assert in prose.

The curator lane is the consumer these cases are shaped around: it is the lane that runs
unattended, once per tick, on a backend that holds its own Anthropic key. Measured on the
live deployment before this card, an account with two live boxes and six curators pinning
`model_provider = local` had its curator runs answered by the backend's key anyway, and
the box a run dialed was decided by `ORDER BY created_at, id` -- so a model id served only
by the newer box was sent to the older one.

The probe seam is `agent_auth.probe_local_endpoint`, and the cloud seam is
`llm._get_client`: both are the real network edge of their provider, so a test that says
"no cloud request" here says it about the call that would have been made.
"""

import logging
import socket
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest
from cryptography.fernet import Fernet
from httpx import AsyncClient

from backend.config import settings
from backend.database import get_pool
from backend.services import (
    agent_auth,
    agent_service,
    billing_service,
    curation_service,
    llm,
    memory_service,
    sprite_agent_service,
    sprite_service,
)
from backend.services import harness as harness_mod
from backend.services import scoped_curation_service as curation
from backend.tasks import agent_schedules
from backend.tasks.agent_schedules import run_curator_now

from .conftest import FakeRedis
from .test_curator import _auth, _register
from .test_developer_platform import _developer

QWEN_BOX = "http://qwen-box.lan:8000/v1"
DEEPSEEK_BOX = "http://deepseek-box.lan:8000/v1"
WINDOW = 32768


@pytest.fixture(autouse=True)
def _fernet(monkeypatch):
    """Credential storage is Fernet-encrypted; CI has no INTEGRATIONS_ENCRYPTION_KEY."""
    monkeypatch.setattr(settings, "INTEGRATIONS_ENCRYPTION_KEY", Fernet.generate_key().decode())


def _never_anthropic():
    raise AssertionError("an account that named its own box must never build the cloud client")


async def _box_answers(base_url, api_key):
    """Every box in this file answers, unless a test replaces the seam to say otherwise."""
    return {"ok": True, "http_status": 200, "models": ["qwen", "deepseek-v4"]}


async def _box_is_off(base_url, api_key):
    return {"ok": False, "http_status": None, "error_detail": "connection refused"}


async def _two_boxes(user_id) -> tuple[object, object]:
    """Two boxes, oldest-first: the qwen box connected first, as on the live account."""
    qwen = await agent_auth.store_credential(
        user_id,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(QWEN_BOX, "qwen", WINDOW, thinking_format="none"),
        name="qwen-box",
    )
    deepseek = await agent_auth.store_credential(
        user_id,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(
            DEEPSEEK_BOX, "deepseek-v4", WINDOW, thinking_format="none"
        ),
        name="deepseek-box",
    )
    return qwen, deepseek


def _closed_box() -> str:
    """A base URL on a port nothing answers on: the box that is switched off."""
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return f"http://127.0.0.1:{port}/v1"


# --- the writer, its readers, and the refusal that guards the pointer (AC2, AC12) ---


@pytest.mark.asyncio
async def test_setting_and_clearing_the_default_reports_the_stored_value(
    client: AsyncClient, _db_pool
):
    """One route, one field, both directions: the answer is what was stored."""
    key, uid = await _register(client)
    qwen, deepseek = await _two_boxes(uid)

    marked = await client.put(
        "/api/v1/me/agent-credentials/default",
        json={"credential_id": str(deepseek)},
        headers=_auth(key),
    )
    assert marked.json() == {"ok": True, "default_credential_id": str(deepseek)}
    assert await agent_auth.default_credential_id(uid) == deepseek
    # The payload that drives Settings reports the pointer, because two rows can carry
    # one base URL and the address cannot say which one is the default.
    listed = (await client.get("/api/v1/me/agent-credentials", headers=_auth(key))).json()
    assert listed["default_credential_id"] == str(deepseek)

    cleared = await client.put(
        "/api/v1/me/agent-credentials/default",
        json={"credential_id": None},
        headers=_auth(key),
    )
    assert cleared.json() == {"ok": True, "default_credential_id": None}
    assert await agent_auth.default_credential_id(uid) is None
    assert qwen != deepseek


@pytest.mark.asyncio
async def test_an_id_that_names_no_box_is_refused(client: AsyncClient, _db_pool):
    """A foreign row and a key provider's row both answer 404: neither names a box.

    The key provider's case is the one a boolean flag would have accepted -- a box
    pointer that points at an Anthropic key is not a contradiction the type prevents.
    """
    key, uid = await _register(client)
    _qwen, _deepseek = await _two_boxes(uid)
    anthropic = await agent_auth.store_credential(
        uid, "anthropic", "api_key", "sk-ant-other", name="anthropic"
    )
    other_user_key, other_uid = await _register(client)
    other_box, _ = await _two_boxes(other_uid)

    for body in (anthropic, other_box):
        refused = await client.put(
            "/api/v1/me/agent-credentials/default",
            json={"credential_id": str(body)},
            headers=_auth(key) if body == other_box else _auth(key),
        )
        assert refused.status_code == 404, refused.text
    assert await agent_auth.default_credential_id(uid) is None
    assert other_user_key


@pytest.mark.asyncio
async def test_disconnecting_the_default_box_is_refused_until_it_is_cleared(
    client: AsyncClient, _db_pool
):
    """Ruling 9: the pointer is not silently dropped, twice over.

    The route answers 409 in the shape `pinConflict()` already parses, and one call
    after the account clears the mark the box is gone. The database-level half of the
    same rule -- a foreign key with no `ON DELETE SET NULL` -- is pinned in
    `test_migration_default_local_endpoint.py`.
    """
    key, uid = await _register(client)
    _qwen, deepseek = await _two_boxes(uid)
    await client.put(
        "/api/v1/me/agent-credentials/default",
        json={"credential_id": str(deepseek)},
        headers=_auth(key),
    )

    refused = await client.delete(
        f"/api/v1/me/agent-credentials/endpoints/{deepseek}", headers=_auth(key)
    )
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["agents"] == []
    assert await agent_auth.default_credential_id(uid) == deepseek

    await client.put(
        "/api/v1/me/agent-credentials/default",
        json={"credential_id": None},
        headers=_auth(key),
    )
    accepted = await client.delete(
        f"/api/v1/me/agent-credentials/endpoints/{deepseek}", headers=_auth(key)
    )
    assert accepted.status_code == 200, accepted.text


# --- the curator lane: the flag turns the platform's provider off (AC3) ---


@pytest.mark.asyncio
async def test_a_flagged_curators_lane_dials_its_box_and_never_the_key(
    client: AsyncClient, _db_pool, monkeypatch
):
    """The production shape: backend key set, box connected, account flagged.

    Before this card the key won for everyone, so a curator with a live box of its own
    still spent the platform's tokens. With the flag set the box answers, and the
    Anthropic client is never even constructed.
    """
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-platform-key")
    monkeypatch.setattr(agent_auth, "probe_local_endpoint", _box_answers)
    monkeypatch.setattr(llm, "_get_client", _never_anthropic)
    _key, uid = await _register(client)
    _qwen, deepseek = await _two_boxes(uid)
    await agent_auth.set_default_local_credential(uid, deepseek)

    route = await curation.require_route(uid, None)

    assert route.route_class == "local"
    assert route.costs_platform_tokens is False
    assert route.base_url == DEEPSEEK_BOX


@pytest.mark.asyncio
async def test_a_pinned_model_id_is_sent_to_the_box_that_serves_it(
    client: AsyncClient, _db_pool, monkeypatch
):
    """`model_id` is only meaningful against a box, and the flag is what names it.

    Today a row naming `deepseek-v4` with no box pin resolves the OLDEST box by
    `ORDER BY created_at, id`, which serves `qwen`: the run asks a server for a model it
    does not have. Naming the newer box as the default, or pinning it on the row, both
    send the request to the box that serves the model.
    """
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-platform-key")
    monkeypatch.setattr(agent_auth, "probe_local_endpoint", _box_answers)
    monkeypatch.setattr(llm, "_get_client", _never_anthropic)
    _key, uid = await _register(client)
    _qwen, deepseek = await _two_boxes(uid)
    agent = {"curator_wiki": "internal", "model_id": "deepseek-v4", "credential_id": deepseek}

    await agent_auth.set_default_local_credential(uid, deepseek)
    pinned = await curation.require_route(uid, agent)
    assert pinned.base_url == DEEPSEEK_BOX
    assert pinned.model == "deepseek-v4"

    # The default alone answers too, with no row pin at all: the account's box is the
    # newer one, so creation order would have dialed the other.
    await agent_auth.set_default_local_credential(uid, deepseek)
    by_default = await curation.require_route(uid, {"curator_wiki": "internal"})
    assert by_default.base_url == DEEPSEEK_BOX


@pytest.mark.asyncio
async def test_a_dead_flagged_box_refuses_the_curator_lane_naming_the_box(
    client: AsyncClient, _db_pool, monkeypatch
):
    """AC4, scoped half: the refusal names the box and the transport's words.

    A cloud credential exists for the account and the platform's key is set; neither may
    be reached. This is the run the beat would otherwise dispatch onto a powered-off
    endpoint once per tick, forever.
    """
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-platform-key")
    monkeypatch.setattr(llm, "_get_client", _never_anthropic)
    _key, uid = await _register(client)
    await agent_auth.store_credential(uid, "anthropic", "api_key", "sk-ant-byo", name="anthropic")
    dead = _closed_box()
    box_id = await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(dead, "qwen", WINDOW, thinking_format="none"),
        name="dead-box",
    )
    await agent_auth.set_default_local_credential(uid, box_id)

    with pytest.raises(agent_auth.ProviderNotConfigured) as refused:
        await curation.require_route(uid, None)

    said = str(refused.value)
    assert dead in said
    assert "ANTHROPIC_API_KEY" not in said


@pytest.mark.asyncio
async def test_a_dead_flagged_box_refuses_the_harness_lane_too(
    client: AsyncClient, _db_pool, monkeypatch
):
    """AC4, harness half (ruling R1): the oldest-credential rule may not rescue the run.

    The account holds an OLDER cloud credential, so today's `ORDER BY created_at, id`
    would happily hand this turn to Anthropic. After the flag it raises, naming the box.
    """
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "local")
    _key, uid = await _register(client)
    cloud = await agent_auth.store_credential(
        uid, "anthropic", "api_key", "sk-ant-byo", name="anthropic"
    )
    await _db_pool.execute(
        "UPDATE user_agent_credentials SET created_at = created_at - interval '30 days' "
        "WHERE id = $1",
        cloud,
    )
    dead = _closed_box()
    box_id = await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(dead, "qwen", WINDOW, thinking_format="none"),
        name="dead-box",
    )
    await agent_auth.set_default_local_credential(uid, box_id)

    with pytest.raises(agent_auth.ProviderNotConfigured) as refused:
        await agent_auth.resolve(uid, None)

    said = str(refused.value)
    assert dead in said
    assert "ANTHROPIC_API_KEY" not in said


@pytest.mark.asyncio
async def test_the_other_live_box_is_not_used_when_the_flagged_one_is_down(
    client: AsyncClient, _db_pool, monkeypatch
):
    """No fallback to a second box either: the flag names one machine, not "some local box"."""
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "local")
    monkeypatch.setattr(llm, "_get_client", _never_anthropic)
    _key, uid = await _register(client)
    _qwen, deepseek = await _two_boxes(uid)
    await agent_auth.set_default_local_credential(uid, deepseek)
    monkeypatch.setattr(agent_auth, "probe_local_endpoint", _box_is_off)

    with pytest.raises(agent_auth.ProviderNotConfigured) as refused:
        await agent_auth.resolve(uid, None)
    assert DEEPSEEK_BOX in str(refused.value)


# --- what a flagged account may never reach (AC5, AC6) ---


@pytest.mark.asyncio
async def test_a_flagged_account_pinning_a_cloud_provider_is_refused_both_ways_out(
    client: AsyncClient, _db_pool, monkeypatch
):
    """An agent row pinning `anthropic` on a flagged account is refused, not run on cloud."""
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "local")
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-platform-key")
    monkeypatch.setattr(agent_auth, "probe_local_endpoint", _box_answers)
    _key, uid = await _register(client)
    box, _ = await _two_boxes(uid)
    await agent_auth.set_default_local_credential(uid, box)
    await agent_auth.store_credential(uid, "anthropic", "api_key", "sk-ant-byo", name="anthropic")

    with pytest.raises(agent_auth.ProviderNotConfigured) as refused:
        await agent_auth.resolve(uid, "anthropic")

    said = str(refused.value)
    assert "anthropic" in said
    assert "Unpin" in said and "default" in said


@pytest.mark.asyncio
async def test_the_managed_lane_is_unreachable_for_a_flagged_account(
    client: AsyncClient, _db_pool, monkeypatch
):
    """Pro, no BYO key, OpenRouter configured: still the box, never the managed lane."""
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "local")
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", "sk-or-platform-key")
    monkeypatch.setattr(billing_service, "is_pro", lambda _uid: _yes())
    monkeypatch.setattr(agent_auth, "probe_local_endpoint", _box_answers)
    _key, uid = await _register(client)
    box, _ = await _two_boxes(uid)
    await agent_auth.set_default_local_credential(uid, box)

    auth = await agent_auth.resolve(uid, None)

    assert auth.endpoint == QWEN_BOX
    assert agent_auth.costs_platform_tokens(auth) is False


async def _yes():
    return True


@pytest.mark.asyncio
async def test_sprite_execution_refuses_a_flagged_account_naming_the_conflict(
    client: AsyncClient, _db_pool, monkeypatch
):
    """AC6, at the seam the repo already drives every sprite branch through.

    No compose file in this tree sets `AGENT_EXEC_MODE` and `config.py` defaults it to
    `local`, so this monkeypatched resolution seam is the proof; a LAN-only box is
    unreachable from Fly and the account cannot change the deployment.
    """
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "sprites")
    _key, uid = await _register(client)
    box, _ = await _two_boxes(uid)
    await agent_auth.set_default_local_credential(uid, box)

    with pytest.raises(agent_auth.ProviderNotConfigured) as refused:
        await agent_auth.resolve(uid, None)

    said = str(refused.value)
    assert "AGENT_EXEC_MODE=local" in said
    assert "default model endpoint" in said


@pytest.mark.asyncio
async def test_a_pinned_box_is_probed_for_a_flagged_account_only(
    client: AsyncClient, _db_pool, monkeypatch
):
    """The new probe is the price of the flag, and only flagged accounts pay it.

    An unflagged account's `_pinned_auth` gains no network knock, so nothing about its
    resolution gets slower or newly fragile (ruling R4).
    """
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "local")
    knocks: list[str] = []

    async def counting_probe(base_url, api_key):
        knocks.append(base_url)
        return await _box_answers(base_url, api_key)

    monkeypatch.setattr(agent_auth, "probe_local_endpoint", counting_probe)
    _key, uid = await _register(client)
    qwen, _deepseek = await _two_boxes(uid)

    await agent_auth.resolve(uid, None, credential_id=qwen)
    assert knocks == [], knocks

    await agent_auth.set_default_local_credential(uid, qwen)
    await agent_auth.resolve(uid, None, credential_id=qwen)
    assert knocks == [QWEN_BOX], knocks


# --- the flagged turn itself, in the exec mode every shipped stack runs (AC5) ---


@pytest.mark.asyncio
async def test_a_flagged_turn_boots_pi_on_the_box_it_named_at_the_box_home(
    client: AsyncClient, _db_pool, monkeypatch
):
    """The harness half of the flag, in the exec mode every shipped stack actually runs.

    `AGENT_EXEC_MODE` defaults to `local` and no compose file in this tree sets it, so
    this - not the sprite branch - is the path a flagged account's turn takes on a
    self-hosted or founder install. Two things have to hold at once: the box the account
    named answers rather than the row created first, and the turn stays isolated on the
    simulated box's HOME exactly as an unflagged local turn does. The flag changes which
    credential answers, never how the turn is sandboxed.
    """
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "local")
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-platform-key")
    monkeypatch.setattr(agent_auth, "probe_local_endpoint", _box_answers)
    monkeypatch.setattr(sprite_service, "local_box_home", lambda: Path("/tmp/fake-box-home"))
    monkeypatch.setattr(llm, "_get_client", _never_anthropic)
    _key, uid = await _register(client)
    _qwen, deepseek = await _two_boxes(uid)
    await agent_auth.set_default_local_credential(uid, deepseek)

    auth = await agent_auth.resolve(uid, None)

    assert auth.harness is harness_mod.PI
    assert auth.endpoint == DEEPSEEK_BOX, "the box the account named, not the oldest row"
    assert auth.model == "deepseek-v4"
    assert auth.env["HOME"] == "/tmp/fake-box-home"
    assert agent_auth.costs_platform_tokens(auth) is False


# --- the flag is absent: today's resolution on every path (AC4.3, AC13) ---


@pytest.mark.asyncio
async def test_an_unflagged_account_still_gets_the_platform_key_and_the_oldest_box(
    client: AsyncClient, _db_pool, monkeypatch
):
    """Both halves of the untouched state, in one case.

    With the backend key set, the key answers and the box is never even knocked on.
    Without it, the OLDEST box answers -- which is how `deepseek-v4` could never be
    selected before this card, and still cannot be for an account that marked nothing.
    """
    knocks: list[str] = []

    async def counting_probe(base_url, api_key):
        knocks.append(base_url)
        return await _box_answers(base_url, api_key)

    monkeypatch.setattr(agent_auth, "probe_local_endpoint", counting_probe)
    monkeypatch.setattr(llm, "_get_client", _never_anthropic)
    _key, uid = await _register(client)
    qwen, _deepseek = await _two_boxes(uid)

    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-platform-key")
    hosted = await curation.require_route(uid, None)
    assert hosted.route_class == "anthropic"
    assert hosted.costs_platform_tokens is True
    assert knocks == [], "the key answered; the box was never consulted"

    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", None)
    self_host = await curation.require_route(uid, None)
    assert self_host.route_class == "local"
    assert self_host.base_url == QWEN_BOX
    assert await agent_auth.default_credential_id(uid) is None


@pytest.mark.asyncio
async def test_an_unflagged_harness_turn_still_dials_the_oldest_credential(
    client: AsyncClient, _db_pool, monkeypatch
):
    """The creation-order rule stays for accounts that opted into nothing.

    Sprites exec mode here, because in local exec mode a connected box runs the turn on
    this machine (that is what local exec mode means), and this case is about which
    CREDENTIAL the resolver picks when nothing is flagged.
    """
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "sprites")
    monkeypatch.setattr(llm, "_get_client", _never_anthropic)
    _key, uid = await _register(client)
    await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(QWEN_BOX, "qwen", WINDOW, thinking_format="none"),
        name="qwen-box",
    )
    anthropic = await agent_auth.store_credential(
        uid, "anthropic", "api_key", "sk-ant-byo", name="anthropic"
    )
    await _db_pool.execute(
        "UPDATE user_agent_credentials SET created_at = created_at - interval '30 days' "
        "WHERE id = $1",
        anthropic,
    )

    auth = await agent_auth.resolve(uid, None)

    assert auth.endpoint is None  # the cloud credential, as today
    assert agent_auth.costs_platform_tokens(auth) is True


@pytest.mark.asyncio
async def test_a_cross_account_lane_refuses_a_flagged_account_and_pays_nothing(
    client: AsyncClient, _db_pool, monkeypatch
):
    """Ruling 13: the External-wiki curator of a flagged account refuses by name.

    Its inputs come from other accounts, so neither the platform's key (which would make
    the flag's claim false) nor the account's own box (which would ship other people's
    content to one private machine) is an answer. No provider is resolved and no probe is
    paid, and the same curator unflagged resolves exactly as it does today.
    """
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-platform-key")
    knocks: list[str] = []

    async def counting_probe(base_url, api_key):
        knocks.append(base_url)
        return await _box_answers(base_url, api_key)

    monkeypatch.setattr(agent_auth, "probe_local_endpoint", counting_probe)
    monkeypatch.setattr(llm, "_get_client", _never_anthropic)
    _key, uid = await _register(client)
    qwen, _deepseek = await _two_boxes(uid)
    await agent_service.get_or_create_curator(uid)
    agent = await agent_service.get_or_create_curator(uid, wiki="external")
    await agent_service.get_or_create_curator(uid)

    await agent_auth.set_default_local_credential(uid, qwen)
    with pytest.raises(agent_auth.ProviderNotConfigured) as refused:
        await curation.require_run_auth(
            {**agent, "curator_wiki": "external"}, workspace={"id": None}
        )
    said = str(refused.value)
    assert "External-wiki" in said
    assert "default model endpoint" in said
    # The refusal now names the lever the operator could set instead of clearing the mark.
    assert "SCOPED_MODEL_ENDPOINT" in said
    assert knocks == []

    # Unflagged: the scoped lane resolves the deployment's provider, untouched.
    await agent_auth.set_default_local_credential(uid, None)
    metered = await curation.require_run_auth(
        {**agent, "curator_wiki": "external"}, workspace={"id": None}
    )
    assert metered is True
    assert UUID(str(agent["user_id"])) == uid


def _counting_probe(monkeypatch, knocks: list[str]):
    """Record every box the run knocked on, so "no provider was resolved" is a count."""

    async def probe(base_url, api_key):
        knocks.append(base_url)
        return await _box_answers(base_url, api_key)

    monkeypatch.setattr(agent_auth, "probe_local_endpoint", probe)
    monkeypatch.setattr(llm, "_get_client", _never_anthropic)


@pytest.mark.asyncio
async def test_the_scoped_run_body_refuses_a_flagged_account_before_it_resolves_anything(
    client: AsyncClient, _db_pool, monkeypatch
):
    """The guard sits in the run, not only in the beat that dispatches it.

    Ruling 13 was stated once, in `require_run_auth`, which is the nightly beat's question.
    The manual "Run now" routes answer a credential question of their own and hand the task
    over without asking it, so a flagged account pressing the button reached this run and
    shipped its end users' material to its own box anyway. The routes are exercised at
    their own seams below; this is the one seam EVERY dispatcher reaches, measured with the
    route layer gone: the refusal arrives before a provider is resolved, so no box is
    knocked on and no cloud client is built.
    """
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-platform-key")
    knocks: list[str] = []
    _counting_probe(monkeypatch, knocks)
    _key, uid = await _register(client)
    qwen, _deepseek = await _two_boxes(uid)
    agent = await agent_service.get_or_create_curator(uid, wiki="external")
    await agent_auth.set_default_local_credential(uid, qwen)

    with pytest.raises(agent_auth.ProviderNotConfigured) as refused:
        await curation.run(
            agent,
            {"scope_user_id": uid},
            "20261120120000",
            curation_service.position_of(agent),
        )

    said = str(refused.value)
    assert "External-wiki" in said
    assert "default model endpoint" in said
    assert "SCOPED_MODEL_ENDPOINT" in said
    assert knocks == []


@pytest.mark.asyncio
async def test_the_external_run_now_route_answers_a_flagged_account_with_its_own_503(
    client: AsyncClient, _db_pool, monkeypatch
):
    """The button is refused at the button, not at the worker.

    A refusal raised inside the run protects the content but reports a run that was never
    going to happen, so this route answers 503 with the lane and both ways out and resolves
    no provider to do it. Clearing the default returns the call to what it does today: the
    same task the nightly schedule dispatches, accepted.
    """
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-platform-key")
    knocks: list[str] = []
    _counting_probe(monkeypatch, knocks)
    api_key, _body, workspace = await _developer(client)
    uid = UUID(str(workspace["scope_user_id"]))
    qwen, _deepseek = await _two_boxes(uid)
    scope = {**_auth(api_key), "X-Stash-Scope": workspace["scope_user_id"]}

    await agent_auth.set_default_local_credential(uid, qwen)
    for path in ("/api/v1/me/developer/curator/run", "/api/v1/me/developer/curator/backfill"):
        refused = await client.post(path, headers=scope)
        assert refused.status_code == 503, path
        assert "External-wiki" in refused.json()["detail"], path
    assert knocks == []

    started: list = []
    monkeypatch.setattr(run_curator_now, "delay", lambda agent_id, **kw: started.append(agent_id))
    await agent_auth.set_default_local_credential(uid, None)
    accepted = await client.post("/api/v1/me/developer/curator/run", headers=scope)

    assert accepted.status_code == 202, accepted.text
    curator = await agent_service.get_or_create_curator(uid, wiki="external")
    assert started == [curator["id"]]


@pytest.mark.asyncio
async def test_the_memory_run_now_route_refuses_a_scoped_curator_and_a_personal_one_does_not(
    client: AsyncClient, _db_pool, monkeypatch
):
    """The same button means two different lanes, and the guard tells them apart.

    Under an activated workspace this curator reads every end user's material, so a flagged
    account is refused here exactly as the External-wiki lane is. The workspace call has to
    arrive on the workspace's own full-access machine key: a human key rebuilds that human's
    personal memory, which the route 403s when it is asked for a workspace, and a read-only
    key cannot ask for a run at all. For an account with no
    workspace at all the same call is the personal Memory lane, which is what the flag was
    made FOR: it dials the box its account chose and nothing refuses it.
    """
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-platform-key")
    knocks: list[str] = []
    _counting_probe(monkeypatch, knocks)
    api_key, _body, workspace = await _developer(client)
    uid = UUID(str(workspace["scope_user_id"]))
    minted = await client.post(
        "/api/v1/me/developer/keys",
        json={"name": "run-now", "access": "full"},
        headers={**_auth(api_key), "X-Stash-Scope": workspace["scope_user_id"]},
    )
    assert minted.status_code == 200, minted.text
    machine = minted.json()["api_key"]
    qwen, _deepseek = await _two_boxes(uid)
    await agent_auth.set_default_local_credential(uid, qwen)

    refused = await client.post("/api/v1/me/memory/recompute", headers=_auth(machine))

    assert refused.status_code == 503, refused.text
    assert "Memory curator" in refused.json()["detail"]
    assert knocks == []

    # Unflagged, the guard steps aside and the route's own question answers: this workspace
    # has pushed nothing, so the route says so: it is not the guard speaking anymore.
    await agent_auth.set_default_local_credential(uid, None)
    empty = await client.post("/api/v1/me/memory/recompute", headers=_auth(machine))
    assert empty.status_code == 409, empty.text

    # A personal lane: same flag, no workspace, so no cross-account material to protect.
    _key, personal = await _register(client)
    box, _second = await _two_boxes(personal)
    await agent_auth.set_default_local_credential(personal, box)
    started: list = []
    monkeypatch.setattr(run_curator_now, "delay", lambda agent_id, **kw: started.append(agent_id))
    await client.post(
        "/api/v1/me/pages/new", json={"name": "N", "content": "x"}, headers=_auth(_key)
    )

    mine = await client.post("/api/v1/me/memory/recompute", headers=_auth(_key))

    assert mine.status_code == 202, mine.text
    curator = await agent_service.get_or_create_curator(personal)
    assert started == [curator["id"]]


# --- the deployment-named endpoint (STAS-538): the operator's answer outranks the mark ---

DEPLOY_BOX = "http://deploy-box.lan:8000/v1"
DEPLOY_MODEL = "qwen3-coder"


def _deployment_profile(
    monkeypatch, *, endpoint=DEPLOY_BOX, model=DEPLOY_MODEL, key="sk-deploy-key"
):
    """The deployment half of the shape: the operator named a box for scoped lanes."""
    monkeypatch.setattr(settings, "SCOPED_MODEL_ENDPOINT", endpoint)
    monkeypatch.setattr(settings, "SCOPED_MODEL_ID", model)
    monkeypatch.setattr(settings, "SCOPED_MODEL_API_KEY", key)


@pytest.mark.asyncio
async def test_a_deployment_endpoint_wins_over_a_flagged_account_default(
    client: AsyncClient, _db_pool, monkeypatch
):
    """The operator ruling: the mark stays, and the deployment's box answers anyway.

    The account is flagged exactly as the founder stack is, the cloud key is set, and
    both of the account's boxes are connected. The scoped route still answers at the
    deployment's address, unmetered, and not one of the account's addresses is knocked.
    """
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-platform-key")
    _deployment_profile(monkeypatch)
    knocks: list[str] = []

    async def counting_probe(base_url, api_key):
        knocks.append(base_url)
        return await _box_answers(base_url, api_key)

    monkeypatch.setattr(agent_auth, "probe_local_endpoint", counting_probe)
    monkeypatch.setattr(llm, "_get_client", _never_anthropic)
    _key, uid = await _register(client)
    _qwen, deepseek = await _two_boxes(uid)
    marked = await agent_auth.set_default_local_credential(uid, deepseek)

    route = await curation.require_route(uid, None)

    assert route.route_class == "local"
    assert route.costs_platform_tokens is False
    assert route.base_url == DEPLOY_BOX
    assert route.model == DEPLOY_MODEL
    assert knocks == [DEPLOY_BOX]
    # The ruling keeps the mark: nothing here clears it.
    assert await agent_auth.default_credential_id(uid) == marked == deepseek
    # And the guard yields: the deployment's decision stands in for the mark's refusal.
    await curation.require_cross_account_lane(
        {"user_id": uid, "curator_wiki": "external"}, workspace={"id": None}
    )


@pytest.mark.asyncio
async def test_an_unanswered_deployment_endpoint_refuses_and_dials_nothing_else(
    client: AsyncClient, _db_pool, monkeypatch
):
    """A named box that is off is a refusal, never a fallback (requirement 3).

    The cloud key is set and the account's box is connected -- both are the answers a
    silent chain would have taken. Neither is: the run refuses naming the deployment
    address, and the knock count is exactly one.
    """
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-platform-key")
    dead = "http://deploy-box-off.lan:9/v1"
    _deployment_profile(monkeypatch, endpoint=dead, key=None)
    knocks: list[str] = []

    async def refusing_probe(base_url, api_key):
        knocks.append(base_url)
        return {"ok": False, "http_status": None, "error_detail": "connection refused"}

    monkeypatch.setattr(agent_auth, "probe_local_endpoint", refusing_probe)
    monkeypatch.setattr(llm, "_get_client", _never_anthropic)
    _key, uid = await _register(client)
    _qwen, deepseek = await _two_boxes(uid)
    await agent_auth.set_default_local_credential(uid, deepseek)
    await agent_auth.store_credential(uid, "anthropic", "api_key", "sk-ant-byo", name="anthropic")

    with pytest.raises(agent_auth.ProviderNotConfigured) as refused:
        await curation.require_route(uid, None)

    said = str(refused.value)
    assert dead in said
    assert "is not answering: " in said
    assert knocks == [dead]


@pytest.mark.asyncio
async def test_the_deployment_endpoint_overrides_the_rows_pin(
    client: AsyncClient, _db_pool, monkeypatch
):
    """A row pinning a box still dials the deployment's address for a scoped lane.

    The pin names which box the ACCOUNT would dial; the deployment's endpoint is a
    level above the account, so the pinned box is never knocked for the scoped run.
    """
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-platform-key")
    _deployment_profile(monkeypatch)
    knocks: list[str] = []

    async def counting_probe(base_url, api_key):
        knocks.append(base_url)
        return await _box_answers(base_url, api_key)

    monkeypatch.setattr(agent_auth, "probe_local_endpoint", counting_probe)
    monkeypatch.setattr(llm, "_get_client", _never_anthropic)
    _key, uid = await _register(client)
    _qwen, deepseek = await _two_boxes(uid)
    await agent_auth.set_default_local_credential(uid, deepseek)
    agent = {"curator_wiki": "internal", "model_id": "deepseek-v4", "credential_id": deepseek}

    route = await curation.require_route(uid, agent)

    assert route.base_url == DEPLOY_BOX
    assert route.model == DEPLOY_MODEL
    assert knocks == [DEPLOY_BOX]


@pytest.mark.asyncio
async def test_describe_scoped_lane_agrees_with_require_route(
    client: AsyncClient, _db_pool, monkeypatch
):
    """The describer and the resolver name the same provider in every shape.

    The four shapes are the four origins: the deployment's endpoint, a marked account
    the guard refuses, the deployment's cloud key, and the account's oldest box. Where
    the resolver raises (the marked shape, refused by the guard rather than the route),
    the describer refuses in the same sentence; where it answers, the describer's
    origin and endpoint are the route's.
    """
    monkeypatch.setattr(agent_auth, "probe_local_endpoint", _box_answers)
    monkeypatch.setattr(llm, "_get_client", _never_anthropic)
    _key, uid = await _register(client)
    qwen, deepseek = await _two_boxes(uid)

    # 1. deployment endpoint set: it answers even for the marked account.
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-platform-key")
    _deployment_profile(monkeypatch)
    await agent_auth.set_default_local_credential(uid, deepseek)
    described = await agent_auth.describe_scoped_lane(uid)
    assert described["origin"] == "deployment_endpoint"
    assert described["endpoint"] == DEPLOY_BOX
    route = await curation.require_route(uid, None)
    assert route.base_url == DEPLOY_BOX
    assert route.route_class == "local"

    # 2. marked, no endpoint: the guard refuses, and the describer refuses with it.
    monkeypatch.setattr(settings, "SCOPED_MODEL_ENDPOINT", None)
    monkeypatch.setattr(settings, "SCOPED_MODEL_ID", None)
    described = await agent_auth.describe_scoped_lane(uid)
    assert described["origin"] == "refused"
    assert "SCOPED_MODEL_ENDPOINT" in described["detail"]
    with pytest.raises(agent_auth.ProviderNotConfigured):
        await curation.require_run_auth(
            {"user_id": uid, "curator_wiki": "external"}, workspace={"id": None}
        )

    # 3. unmarked with the cloud key: the hosted shape, metered on the platform's key.
    await agent_auth.set_default_local_credential(uid, None)
    described = await agent_auth.describe_scoped_lane(uid)
    assert described["origin"] == "deployment_cloud_key"
    route = await curation.require_route(uid, None)
    assert route.route_class == "anthropic"
    assert route.costs_platform_tokens is True

    # 4. unmarked, no key: the account's oldest connected box answers.
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", None)
    described = await agent_auth.describe_scoped_lane(uid)
    assert described["origin"] == "account_endpoint"
    assert described["endpoint"] == QWEN_BOX
    route = await curation.require_route(uid, None)
    assert route.route_class == "local"
    assert route.base_url == QWEN_BOX


# --- the scheduled run dials the box its lane names (STAS-552) ---


def _beat_profile(monkeypatch):
    """The founder stack's shape and the beat's seams: local exec, the platform key
    held as the fallback answer a silent switch would have taken, and the run
    lock's Redis faked because CI provisions none."""
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "local")
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-platform-key")
    monkeypatch.setattr(sprite_service, "local_box_home", lambda: Path("/tmp/fake-box-home"))
    monkeypatch.setattr(sprite_agent_service, "_get_redis", lambda: FakeRedis())


async def _pinned_scheduled_curator(user_id, credential_id, model_id) -> dict:
    """A curator on the beat right now, pinned to one box, with work to read.

    `workspace_for_agent` answers None for this row (the account holds no workspace
    row with an External wiki), so the scheduled gate resolves it through the
    non-scoped branch under test -- the same branch the intake's folder-shaped wiki
    lanes take, because a folder curator carries `curator_folder_id`.
    """
    agent = await agent_service.get_or_create_curator(user_id)
    await get_pool().execute(
        "UPDATE agents SET schedule_cron = '* * * * *', last_run_at = $2, "
        "model_provider = 'local', model_id = $3, credential_id = $4 WHERE id = $1",
        agent["id"],
        datetime.now(UTC) - timedelta(minutes=5),
        model_id,
        credential_id,
    )
    await memory_service.push_event(
        user_id, "test", "user_message", "hello", user_id, f"sess-{uuid.uuid4()}"
    )
    return agent


@pytest.mark.asyncio
async def test_a_scheduled_run_dials_the_pinned_box_not_the_account_default(
    client: AsyncClient, _db_pool, monkeypatch, caplog: pytest.LogCaptureFixture
):
    """Acceptance criteria 1 and 2 in one measurement: two created endpoints, the
    lane pinned to the second, and the scheduled run dials the pinned one.

    The account marked the qwen box as its default -- the live account's shape, and
    exactly the box a silent switch to the account default would dial. The dial
    line the gate logs must name the pinned box's endpoint, and the account default
    must never be knocked on.
    """
    _beat_profile(monkeypatch)
    knocks: list[str] = []
    _counting_probe(monkeypatch, knocks)
    _key, uid = await _register(client)
    qwen, deepseek = await _two_boxes(uid)
    await agent_auth.set_default_local_credential(uid, qwen)
    dispatched: list = []
    monkeypatch.setattr(
        agent_schedules.run_scheduled_agent,
        "delay",
        lambda *args, **kwargs: dispatched.append(args),
    )
    agent = await _pinned_scheduled_curator(uid, deepseek, "deepseek-v4")

    with caplog.at_level(logging.INFO, logger="backend.services.scoped_curation_service"):
        assert await agent_schedules._run_due() == 1

    assert len(dispatched) == 1
    assert dispatched[0][0] == str(agent["id"])
    assert knocks == [DEEPSEEK_BOX], "the pinned box answers; the account default is never knocked"
    dial_lines = [r.getMessage() for r in caplog.records if "dials" in r.getMessage()]
    assert any(DEEPSEEK_BOX in m and str(agent["id"]) in m for m in dial_lines), dial_lines


@pytest.mark.asyncio
async def test_a_broken_pin_costs_one_lane_not_the_sweep(
    client: AsyncClient, _db_pool, monkeypatch, caplog: pytest.LogCaptureFixture
):
    """A pin that no longer resolves refuses its own lane, and the sweep moves on.

    The translated refusal is `ProviderNotConfigured`, the type the beat already
    catches per lane inside the per-agent flow: this lane files
    `skipped_no_credential` with a WARNING naming the lane and the credential, and
    a second due lane whose row names no credential still dispatches in the same
    tick. This test fails if anyone lets the resolver's `RuntimeError` escape the
    gate, because the `_run_due` loop catches only `TurnInProgress`.
    """
    _beat_profile(monkeypatch)
    knocks: list[str] = []
    _counting_probe(monkeypatch, knocks)
    _key, uid = await _register(client)
    qwen, deepseek = await _two_boxes(uid)
    await agent_auth.set_default_local_credential(uid, qwen)
    broken = await _pinned_scheduled_curator(uid, deepseek, "deepseek-v4")
    # The pinned credential stops being an endpoint: the row now carries a
    # broken reference. (Deleting it is refused by agents_credential_id_fkey,
    # so the wrong-kind form of the same broken pin is what this measures.)
    await get_pool().execute(
        "UPDATE user_agent_credentials SET kind = 'api_key' WHERE id = $1", deepseek
    )

    # A second due lane on another account whose row names no credential resolves
    # normally, through the same beat. Its box carries its own URL so a knock on
    # it can never be confused with the broken lane's boxes.
    healthy_box = "http://healthy-box.lan:8000/v1"
    _key2, uid2 = await _register(client)
    box2 = await agent_auth.store_credential(
        uid2,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(healthy_box, "qwen", WINDOW, thinking_format="none"),
        name="healthy-box",
    )
    await agent_auth.set_default_local_credential(uid2, box2)
    healthy = await _pinned_scheduled_curator(uid2, None, None)

    dispatched: list = []
    monkeypatch.setattr(
        agent_schedules.run_scheduled_agent,
        "delay",
        lambda *args, **kwargs: dispatched.append(args),
    )

    with caplog.at_level(logging.WARNING, logger="backend.tasks.agent_schedules"):
        assert await agent_schedules._run_due() == 1

    row = await get_pool().fetchrow(
        "SELECT last_run_outcome FROM agents WHERE id = $1", broken["id"]
    )
    assert row["last_run_outcome"] == "skipped_no_credential"
    said = [
        r.getMessage()
        for r in caplog.records
        if r.name == "backend.tasks.agent_schedules" and r.levelno >= logging.WARNING
    ]
    assert any(str(broken["id"]) in m and str(deepseek) in m for m in said), said
    # Neither of the broken lane's boxes is dialled: the broken pin is refused in
    # the lane's own name, never resolved elsewhere. The healthy lane's own box is.
    assert QWEN_BOX not in knocks
    assert DEEPSEEK_BOX not in knocks
    assert healthy_box in knocks
    assert dispatched == [(str(healthy["id"]), dispatched[0][1])]
