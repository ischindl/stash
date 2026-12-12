"""Workspace-scoped local model credentials: the console's Local model section.

What matters here:
- Only an operator of the workspace (X-Stash-Scope membership) can attach a
  local endpoint credential, and it lands on the workspace's login-less scope
  account — never on the caller's personal scope, which a bare headerless
  call must not reach.
- Validation and doc shape are the personal local flow's one shared helper:
  same 400s, same stored doc, same probe-before-store + append-a-named-box +
  disconnect-by-id contract, so the resolver needs no change to run the
  workspace's agents (the developer-wiki curator) on PI against the endpoint.
- A non-activated scope 400s "activate first" — there is no silent write.
"""

import json
from uuid import UUID

import pytest
from cryptography.fernet import Fernet
from httpx import AsyncClient

from backend.config import settings
from backend.services import agent_auth, sprite_service, workspace_service
from backend.services import harness as h

from .conftest import unique_name
from .test_developer_platform import _developer
from .test_permissions import _auth, _register

# The window the boxes here state. A workspace connect requires it exactly as the personal
# connect does -- the two share one validator -- and 32768 keeps the shipped 8192 ceiling so
# stating it changes the window and nothing else.
WINDOW = 32768


@pytest.fixture(autouse=True)
def _fernet(monkeypatch):
    """Credential storage is Fernet-encrypted; CI has no INTEGRATIONS_ENCRYPTION_KEY."""
    monkeypatch.setattr(settings, "INTEGRATIONS_ENCRYPTION_KEY", Fernet.generate_key().decode())


@pytest.fixture
def _stub_probe(monkeypatch):
    """The console connect dials the box before storing it; these tests name a
    host that does not exist (my-host), so the dial is answered with a healthy
    endpoint. Probe behaviour itself is test_agent_credentials.py's subject."""

    async def probe(base_url, api_key):
        return {"ok": True, "http_status": 200, "models": ["stub-model"]}

    monkeypatch.setattr(agent_auth, "probe_local_endpoint", probe)


def _scope_headers(api_key: str, scope_user_id: str) -> dict:
    return {**_auth(api_key), "X-Stash-Scope": scope_user_id}


async def _stored_doc(scope_user_id: str) -> dict | None:
    """The scope account's stored local credential doc (decrypted), or None."""
    cred = await agent_auth._get_credential(UUID(scope_user_id), "local")
    return json.loads(cred["secret"]) if cred is not None else None


async def _connect(
    client: AsyncClient,
    api_key: str,
    scope: str,
    model: str,
    base_url: str = "http://my-host:11434/v1",
    api_key_secret: str | None = None,
    context_window: int = WINDOW,
):
    return await client.post(
        "/api/v1/me/developer/agent-credentials",
        json={
            "base_url": base_url,
            "model": model,
            "thinking_format": "none",
            "context_window": context_window,
            "api_key": api_key_secret,
        },
        headers=_scope_headers(api_key, scope),
    )


# --- The happy path: connect / list / stored shape ---


@pytest.mark.asyncio
async def test_list_before_connect_is_empty(client: AsyncClient):
    api_key, _, workspace = await _developer(client)
    r = await client.get(
        "/api/v1/me/developer/agent-credentials",
        headers=_scope_headers(api_key, workspace["scope_user_id"]),
    )
    assert r.status_code == 200, r.text
    assert r.json() == {"connected": [], "endpoints": []}


@pytest.mark.asyncio
async def test_connect_keyless_stores_endpoint_doc(client: AsyncClient, _stub_probe):
    api_key, _, workspace = await _developer(client)
    scope = workspace["scope_user_id"]
    r = await _connect(client, api_key, scope, "llama3.1:8b")
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "id": r.json()["id"], "connected": ["local"]}
    assert UUID(r.json()["id"])

    r = await client.get(
        "/api/v1/me/developer/agent-credentials", headers=_scope_headers(api_key, scope)
    )
    body = r.json()
    assert body["connected"] == ["local"]
    # The listing names the box and carries no secret.
    assert [(e["name"], e["base_url"], e["models"]) for e in body["endpoints"]] == [
        ("my-host", "http://my-host:11434/v1", ["stub-model"])
    ]
    assert "api_key" not in str(body["endpoints"])
    # The stored doc is exactly the personal flow's shape — no key when keyless.
    assert await _stored_doc(scope) == {
        "base_url": "http://my-host:11434/v1",
        "model": "llama3.1:8b",
        "api_key": None,
        "thinking_format": "none",
        "context_window": 32768,
        "thinking": "off",
    }


@pytest.mark.asyncio
async def test_connect_with_key_round_trips(client: AsyncClient, _stub_probe):
    api_key, _, workspace = await _developer(client)
    scope = workspace["scope_user_id"]
    r = await _connect(client, api_key, scope, "qwen2:7b", api_key_secret="ws-local-secret")
    assert r.status_code == 200, r.text
    doc = await _stored_doc(scope)
    assert doc == {
        "base_url": "http://my-host:11434/v1",
        "model": "qwen2:7b",
        "api_key": "ws-local-secret",
        "thinking_format": "none",
        "context_window": 32768,
        "thinking": "off",
    }


# --- Validation: the personal flow's 400s, shared helper ---


@pytest.mark.asyncio
async def test_connect_rejects_bad_base_url(client: AsyncClient):
    api_key, _, workspace = await _developer(client)
    scope = workspace["scope_user_id"]
    for bad_url in ("myhost:11434/v1", "ftp://h/v1"):
        r = await _connect(client, api_key, scope, "m", base_url=bad_url)
        assert r.status_code == 400, f"{bad_url!r} should be rejected: {r.text}"
        assert r.json()["detail"].startswith("base_url must be an absolute http(s) URL")
    # Rejection stores nothing.
    assert await _stored_doc(scope) is None


@pytest.mark.asyncio
async def test_connect_requires_model(client: AsyncClient):
    api_key, _, workspace = await _developer(client)
    scope = workspace["scope_user_id"]
    r = await _connect(client, api_key, scope, "")
    assert r.status_code == 400
    assert r.json()["detail"] == "model is required for the local endpoint"
    assert await _stored_doc(scope) is None


# --- Disconnect + append ---


@pytest.mark.asyncio
async def test_disconnect_removes_credential(client: AsyncClient, _stub_probe):
    api_key, _, workspace = await _developer(client)
    scope = workspace["scope_user_id"]
    connected = await _connect(client, api_key, scope, "llama3.1:8b")
    assert connected.status_code == 200
    # The provider-name route no longer deletes a box — it refuses and points.
    refused = await client.delete(
        "/api/v1/me/developer/agent-credentials/local", headers=_scope_headers(api_key, scope)
    )
    assert refused.status_code == 400
    assert "endpoints/{credential_id}" in refused.json()["detail"]
    r = await client.delete(
        f"/api/v1/me/developer/agent-credentials/endpoints/{connected.json()['id']}",
        headers=_scope_headers(api_key, scope),
    )
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "connected": []}
    assert await _stored_doc(scope) is None


@pytest.mark.asyncio
async def test_second_connect_appends_a_second_row(client: AsyncClient, _stub_probe, pool):
    """Two consoles connects are two boxes; the default (what a bare resolve
    picks) stays the oldest one."""
    api_key, _, workspace = await _developer(client)
    scope = workspace["scope_user_id"]
    assert (await _connect(client, api_key, scope, "model-a")).status_code == 200
    r = await _connect(client, api_key, scope, "model-b", base_url="http://other:11434/v1")
    assert r.status_code == 200, r.text
    assert await _stored_doc(scope) is not None
    assert (await _stored_doc(scope))["model"] == "model-a"  # oldest = default
    row = await pool.fetchrow(
        "SELECT count(*) AS n FROM user_agent_credentials "
        "WHERE user_id = $1 AND provider = 'local'",
        UUID(scope),
    )
    assert row["n"] == 2


# --- Separation: personal and workspace scopes never mix ---


@pytest.mark.asyncio
async def test_personal_and_workspace_credentials_stay_separate(client: AsyncClient, _stub_probe):
    personal_key, personal_body = await _register(client)
    api_key, _, workspace = await _developer(client)
    scope = workspace["scope_user_id"]

    # The developer connects a personal endpoint; the workspace scope sees none.
    r = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": "http://personal-host:11434/v1",
            "model": "personal-model",
            "thinking_format": "none",
            "context_window": WINDOW,
        },
        headers=_auth(personal_key),
    )
    assert r.status_code == 200, r.text
    assert (
        await client.get(
            "/api/v1/me/developer/agent-credentials", headers=_scope_headers(api_key, scope)
        )
    ).json() == {"connected": [], "endpoints": []}
    assert await _stored_doc(scope) is None

    # The workspace connect leaves the personal endpoint untouched — and the
    # personal GET returns that same stored doc (the local doc is the one
    # credential the API hands back).
    r = await _connect(client, api_key, scope, "ws-model")
    assert r.status_code == 200, r.text
    personal_doc = json.loads(
        (await agent_auth._get_credential(UUID(personal_body["id"]), "local"))["secret"]
    )
    assert personal_doc == {
        "base_url": "http://personal-host:11434/v1",
        "model": "personal-model",
        "api_key": None,
        "thinking_format": "none",
        "context_window": 32768,
        "thinking": "off",
    }
    personal_body_json = (
        await client.get("/api/v1/me/agent-credentials", headers=_auth(personal_key))
    ).json()
    assert personal_body_json["connected"] == ["local"]
    # The payload's local doc is the stored secret plus the id of the row it came from:
    # the screen reveals the key of a row, never of an address two rows can share.
    assert personal_body_json["local"] == {
        **personal_doc,
        "credential_id": personal_body_json["endpoints"][0]["id"],
    }
    assert [e["base_url"] for e in personal_body_json["endpoints"]] == [
        "http://personal-host:11434/v1"
    ]
    assert (await _stored_doc(scope))["model"] == "ws-model"


# --- Gates: membership, activation, no silent personal write ---


@pytest.mark.asyncio
async def test_stranger_cannot_touch_workspace_credentials(client: AsyncClient):
    api_key, _, workspace = await _developer(client)
    scope = workspace["scope_user_id"]
    stranger_key, _ = await _register(client)
    headers = {**_auth(stranger_key), "X-Stash-Scope": scope}

    r = await client.get("/api/v1/me/developer/agent-credentials", headers=headers)
    assert r.status_code == 403
    r = await _connect(client, stranger_key, scope, "m")
    assert r.status_code == 403
    r = await client.delete("/api/v1/me/developer/agent-credentials/local", headers=headers)
    assert r.status_code == 403
    # Nothing leaked or was written.
    assert await _stored_doc(scope) is None


@pytest.mark.asyncio
async def test_inactive_scope_and_bare_personal_call_activate_first(client: AsyncClient):
    api_key, user_body, _ = await _developer(client)
    # A real workspace the developer created but never activated.
    workspace = await workspace_service.create_workspace(
        unique_name("inactive-ws"), None, created_by=UUID(user_body["id"])
    )
    scope = str(workspace["scope_user_id"])
    headers = _scope_headers(api_key, scope)

    r = await client.get("/api/v1/me/developer/agent-credentials", headers=headers)
    assert r.status_code == 400
    assert "activate first" in r.json()["detail"]
    r = await _connect(client, api_key, scope, "m")
    assert r.status_code == 400
    assert "activate first" in r.json()["detail"]
    assert await _stored_doc(scope) is None

    # No X-Stash-Scope at all: personal scope is not a developer workspace —
    # a 400, never a silent personal write.
    r = await client.get("/api/v1/me/developer/agent-credentials", headers=_auth(api_key))
    assert r.status_code == 400
    assert "activate first" in r.json()["detail"]
    r = await client.post(
        "/api/v1/me/developer/agent-credentials",
        json={
            "base_url": "http://my-host:11434/v1",
            "model": "m",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
        headers=_auth(api_key),
    )
    assert r.status_code == 400
    personal = await agent_auth._get_credential(UUID(user_body["id"]), "local")
    assert personal is None


# --- The outcome: the workspace's agents resolve to PI on the endpoint ---


@pytest.mark.asyncio
async def test_workspace_credential_resolves_to_pi(client: AsyncClient, _stub_probe):
    api_key, _, workspace = await _developer(client)
    scope = UUID(workspace["scope_user_id"])

    # Before-state: a scope account with no credential fails loud — the
    # silent machine-login default was the STAS-131 bug.
    with pytest.raises(agent_auth.NeedsAuth):
        await agent_auth.resolve(scope)

    r = await _connect(client, api_key, str(scope), "llama3.1:8b")
    assert r.status_code == 200, r.text

    # Same resolve, no resolver change: PI on the workspace's endpoint, with
    # the pi models.json carrying the endpoint for the turn.
    auth = await agent_auth.resolve(scope)
    assert auth.harness is h.PI
    assert auth.endpoint == "http://my-host:11434/v1"
    assert auth.model == "llama3.1:8b"
    home = str(sprite_service.local_box_home())
    models = json.loads(auth.files[f"{home}/.pi/agent/models.json"])
    local = models["providers"]["local"]
    assert local["baseUrl"] == "http://my-host:11434/v1"
    assert local["api"] == "openai-completions"
    # The workspace box's own window, stated by the connect that created it, with the
    # ceiling derived from it: the number is the row's, not this build's.
    assert local["models"] == [{"id": "llama3.1:8b", "contextWindow": 32768, "maxTokens": 8192}]
