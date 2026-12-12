"""Connect / list / disconnect the cloud agent's model credential.

The local credential is an endpoint: a base URL + model doc (never an sk-
key) that the resolver sees as kind "endpoint". Connecting one now PROBES it
first and APPENDS a named row, so a second box joins the list instead of
replacing the first — and a box is disconnected by id, never by the provider
name that no longer names a single row. The append/id/delete-guard behaviour
itself is pinned in test_agent_endpoints.py; here the probe is stood in for a
healthy box (the `_stub_probe` fixture) wherever the test's subject is what got
stored, and dialled for real against a loopback server in the probe section.
"""

import json
import socket
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import UUID

import pytest
from cryptography.fernet import Fernet
from httpx import AsyncClient

from backend.config import settings
from backend.services import agent_auth

from .conftest import unique_name

# The window the fixtures here state for a box, and the default the connect helper sends.
# Deliberately not the number this service used to write into every synthesized
# models.json: a fixture carrying the old constant would let it come back unnoticed. 32768
# derives to the shipped 8192 ceiling, so stating it moves the window and no other number.
WINDOW = 32768


@pytest.fixture(autouse=True)
def _fernet(monkeypatch):
    """Credential storage is Fernet-encrypted; CI has no INTEGRATIONS_ENCRYPTION_KEY."""
    monkeypatch.setattr(settings, "INTEGRATIONS_ENCRYPTION_KEY", Fernet.generate_key().decode())


@pytest.fixture
def _stub_probe(monkeypatch):
    """Connect probes the box before storing it; tests about what got STORED
    name boxes that do not exist (tunnel.example), so the dial is answered with
    a healthy endpoint. The probe section at the bottom dials for real."""

    async def probe(base_url, api_key):
        return {"ok": True, "http_status": 200, "models": ["stub-model"]}

    monkeypatch.setattr(agent_auth, "probe_local_endpoint", probe)


async def _register(client: AsyncClient) -> str:
    r = await client.post(
        "/api/v1/users/register",
        json={"name": unique_name("cred"), "password": "securepassword1"},
    )
    return r.json()["api_key"]


def _auth(k: str) -> dict:
    return {"Authorization": f"Bearer {k}"}


async def _stored_secret(client: AsyncClient, key: str, provider: str) -> str:
    """The credential secret the connect endpoint persisted for this provider
    (a JSON doc for local, the bare key for the key providers)."""
    user_id = (await client.get("/api/v1/users/me", headers=_auth(key))).json()["id"]
    cred = await agent_auth._get_credential(UUID(user_id), provider)
    assert cred is not None
    return cred["secret"]


@pytest.mark.asyncio
async def test_connect_local_without_key(client: AsyncClient, _stub_probe):
    key = await _register(client)
    r = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": "http://my-host:11434/v1",
            "model": "llama3.1:8b",
            "thinking_format": "none",
            "context_window": WINDOW,
        },
        headers=_auth(key),
    )
    assert r.status_code == 200, r.text
    assert "local" in r.json()["connected"]
    # The connect answers with the row it wrote: an id is how the box is
    # addressed from here on (list, pin, disconnect).
    assert UUID(r.json()["id"])
    doc = json.loads(await _stored_secret(client, key, "local"))
    assert doc == {
        "base_url": "http://my-host:11434/v1",
        "model": "llama3.1:8b",
        "api_key": None,
        # The window the form stated is stored as stated: this is the number that box's next
        # turn is sized from, and nothing else in Stash picks it.
        "thinking_format": "none",
        "context_window": WINDOW,
        # Connecting names a box, not how much it thinks: the stored level is the
        # one that describes today's behaviour, and only the level control moves it.
        "thinking": "off",
    }


@pytest.mark.asyncio
async def test_connect_local_with_key_stores_it(client: AsyncClient, _stub_probe):
    key = await _register(client)
    r = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": "https://tunnel.example/v1",
            "model": "qwen2:7b",
            "thinking_format": "none",
            "context_window": WINDOW,
            "api_key": "my-local-secret",
        },
        headers=_auth(key),
    )
    assert r.status_code == 200, r.text
    doc = json.loads(await _stored_secret(client, key, "local"))
    assert doc["api_key"] == "my-local-secret"


@pytest.mark.asyncio
async def test_connect_local_rejects_relative_or_bad_scheme_url(client: AsyncClient):
    key = await _register(client)
    for bad_url in ("my-host:11434/v1", "ftp://host/v1", "://nope", ""):
        r = await client.post(
            "/api/v1/me/agent-credentials",
            json={"provider": "local", "base_url": bad_url, "model": "m"},
            headers=_auth(key),
        )
        assert r.status_code == 400, f"{bad_url!r} should be rejected: {r.text}"
        assert "base_url" in r.json()["detail"]


@pytest.mark.asyncio
async def test_connect_local_refuses_a_box_whose_window_was_never_stated(client: AsyncClient):
    """AC4: a connect body cannot leave the window out and let a number be picked later. It
    answers 400 with the validator's own hint -- the sentence that says where to find the
    number -- and stores nothing, so no row exists whose next turn would be sized by whatever
    this build happens to ship."""
    key = await _register(client)
    r = await client.post(
        "/api/v1/me/agent-credentials",
        json={"provider": "local", "base_url": "http://host:11434/v1", "model": "qwen2:7b"},
        headers=_auth(key),
    )
    assert r.status_code == 400, r.text
    assert r.json()["detail"] == agent_auth.LOCAL_CONTEXT_WINDOW_HINT
    stored = await client.get(LIST_URL, headers=_auth(key))
    assert stored.json()["local"] is None
    assert stored.json()["connected"] == []


@pytest.mark.asyncio
async def test_connect_local_refuses_a_window_below_the_floor(client: AsyncClient):
    """A window smaller than one conversation is a mistyped field rather than a small box,
    and the connect route refuses it with the service's own words."""
    key = await _register(client)
    r = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": "http://host:11434/v1",
            "model": "qwen2:7b",
            "thinking_format": "none",
            "context_window": 512,
        },
        headers=_auth(key),
    )
    assert r.status_code == 400, r.text
    assert r.json()["detail"] == agent_auth.LOCAL_CONTEXT_WINDOW_HINT
    stored = await client.get(LIST_URL, headers=_auth(key))
    assert stored.json()["local"] is None


@pytest.mark.asyncio
async def test_connect_local_refuses_a_format_the_validator_does_not_know(client: AsyncClient):
    """STAS-551: the format is the owner's stated fact, validated by the one enum the
    renderers branch on. A connect body claiming a format the harness does not know is
    refused with the validator's own hint and stores nothing — accepting it would store
    a control that fails only when a turn renders the provider doc, one session after
    the click, with Settings still showing the format as chosen."""
    key = await _register(client)
    r = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": "http://host:11434/v1",
            "model": "qwen2:7b",
            "thinking_format": "ultra",
            "context_window": WINDOW,
        },
        headers=_auth(key),
    )
    assert r.status_code == 400, r.text
    assert r.json()["detail"] == agent_auth.LOCAL_THINKING_FORMAT_HINT
    stored = await client.get(LIST_URL, headers=_auth(key))
    assert stored.json()["local"] is None


@pytest.mark.asyncio
async def test_local_test_refuses_a_body_that_states_no_window(client: AsyncClient):
    """The pre-save test dials with the number the form claimed, so the field is required the
    way `model` already is. The address below is a closed port: had the route dialed, it would
    have answered 200 with a connection failure -- so a 422 here also proves nothing was
    dialed on the strength of a window nobody named."""
    key = await _register(client)
    r = await client.post(
        TEST_URL,
        json={"base_url": _refused_base_url(), "model": "mock-model-1"},
        headers=_auth(key),
    )
    assert r.status_code == 422, r.text


@pytest.mark.asyncio
async def test_connect_local_requires_model(client: AsyncClient):
    key = await _register(client)
    r = await client.post(
        "/api/v1/me/agent-credentials",
        json={"provider": "local", "base_url": "http://host:11434/v1", "model": "  "},
        headers=_auth(key),
    )
    assert r.status_code == 400
    assert "model" in r.json()["detail"]


@pytest.mark.asyncio
async def test_connect_anthropic_key_regression(client: AsyncClient):
    key = await _register(client)
    r = await client.post(
        "/api/v1/me/agent-credentials",
        json={"provider": "anthropic", "api_key": "sk-ant-mine"},
        headers=_auth(key),
    )
    assert r.status_code == 200, r.text
    assert "anthropic" in r.json()["connected"]
    # Key providers store the bare key, not a doc.
    assert await _stored_secret(client, key, "anthropic") == "sk-ant-mine"


@pytest.mark.asyncio
async def test_connect_anthropic_without_key_rejected(client: AsyncClient):
    key = await _register(client)
    r = await client.post(
        "/api/v1/me/agent-credentials", json={"provider": "anthropic"}, headers=_auth(key)
    )
    assert r.status_code == 400
    assert r.json()["detail"] == "api_key is required"


@pytest.mark.asyncio
async def test_connect_unknown_provider_rejected(client: AsyncClient):
    key = await _register(client)
    r = await client.post(
        "/api/v1/me/agent-credentials",
        json={"provider": "bogus", "api_key": "x"},
        headers=_auth(key),
    )
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_oauth_start_local_rejected(client: AsyncClient):
    key = await _register(client)
    r = await client.post(
        "/api/v1/me/agent-credentials/oauth/start",
        json={"provider": "local"},
        headers=_auth(key),
    )
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_disconnect_local_by_provider_name_is_refused(client: AsyncClient, _stub_probe):
    """Several boxes can share the name 'local', so the name route no longer
    deletes one: it refuses loudly and points at the id route, and the
    connected box survives the attempt. (Deleting by id: test_agent_endpoints.)"""
    key = await _register(client)
    await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": "http://host:11434/v1",
            "model": "m",
            "thinking_format": "none",
            "context_window": WINDOW,
        },
        headers=_auth(key),
    )
    r = await client.delete("/api/v1/me/agent-credentials/local", headers=_auth(key))
    assert r.status_code == 400
    assert "agent-credentials/endpoints/{credential_id}" in r.json()["detail"]
    body = (await client.get("/api/v1/me/agent-credentials", headers=_auth(key))).json()
    assert body["connected"] == ["local"]
    assert [e["base_url"] for e in body["endpoints"]] == ["http://host:11434/v1"]


@pytest.mark.asyncio
async def test_disconnect_key_provider_by_name_still_works(client: AsyncClient):
    """The unchanged half of the route: a key provider is one row per
    provider, so its name still names exactly the row to remove."""
    key = await _register(client)
    await client.post(
        "/api/v1/me/agent-credentials",
        json={"provider": "anthropic", "api_key": "sk-ant-mine"},
        headers=_auth(key),
    )
    r = await client.delete("/api/v1/me/agent-credentials/anthropic", headers=_auth(key))
    assert r.status_code == 200
    assert r.json()["connected"] == []


async def _connect_local(
    client: AsyncClient,
    key: str,
    base_url: str = "http://tunnel.example/v1",
    model: str = "llama3.1:8b",
    api_key: str | None = None,
    context_window: int = WINDOW,
) -> None:
    r = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": base_url,
            "model": model,
            "thinking_format": "none",
            "context_window": context_window,
            "api_key": api_key,
        },
        headers=_auth(key),
    )
    assert r.status_code == 200, r.text


MODELS_JSON_URL = "/api/v1/me/agent-credentials/local/models-json"

# 4-space indent + reordered keys + a second model: non-default formatting so
# the round-trip proves the stored text is kept byte-for-byte (no re-serialize).
CUSTOM_MODELS_JSON = """{
    "providers": {
        "local": {
            "api": "openai-completions",
            "baseUrl": "http://tunnel.example/v1",
            "apiKey": "$STASH_LOCAL_KEY",
            "models": [
                {"id": "llama3.1:8b", "maxTokens": 4096, "contextWindow": 32768},
                {"id": "qwen2:7b", "maxTokens": 8192, "contextWindow": 65536}
            ],
            "compat": {"supportsDeveloperRole": false, "supportsReasoningEffort": false}
        }
    }
}
"""


@pytest.mark.asyncio
async def test_get_local_models_json_default(client: AsyncClient, _stub_probe):
    key = await _register(client)
    await _connect_local(client, key, "http://tunnel.example/v1", "llama3.1:8b", "my-secret-key")
    r = await client.get(MODELS_JSON_URL, headers=_auth(key))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stored"] is False
    local = json.loads(body["models_json"])["providers"]["local"]
    assert local["baseUrl"] == "http://tunnel.example/v1"
    assert local["api"] == "openai-completions"
    assert local["apiKey"] == "$STASH_LOCAL_KEY"
    assert local["compat"] == {"supportsDeveloperRole": False, "supportsReasoningEffort": False}
    # The window is the one connect was told and the ceiling is derived from it: a box that size
    # leaves the shipped ceiling intact, which is the pair this line documents now.
    assert local["models"] == [{"id": "llama3.1:8b", "contextWindow": 32768, "maxTokens": 8192}]


@pytest.mark.asyncio
async def test_get_local_models_json_default_keyless(client: AsyncClient, _stub_probe):
    key = await _register(client)
    await _connect_local(client, key, "http://host:11434/v1", "qwen2:7b", None)
    r = await client.get(MODELS_JSON_URL, headers=_auth(key))
    assert r.status_code == 200, r.text
    assert r.json()["stored"] is False
    local = json.loads(r.json()["models_json"])["providers"]["local"]
    assert local["apiKey"] == "local"  # keyless endpoints get the literal dummy


@pytest.mark.asyncio
async def test_get_local_models_json_matches_synthesized_turn_file(
    client: AsyncClient, _stub_probe
):
    """Proof of a single synthesis path: the GET'd default and the file the
    turn actually writes are produced by the same helper — byte-identical."""
    key = await _register(client)
    await _connect_local(client, key, "http://tunnel.example/v1", "llama3.1:8b", "my-secret-key")
    user_id = (await client.get("/api/v1/users/me", headers=_auth(key))).json()["id"]
    cred = await agent_auth._get_credential(UUID(user_id), "local")
    turn_file = agent_auth._local_auth(cred).files["/home/sprite/.pi/agent/models.json"]
    r = await client.get(MODELS_JSON_URL, headers=_auth(key))
    assert r.json()["models_json"] == turn_file


@pytest.mark.asyncio
async def test_get_local_models_json_404_not_connected(client: AsyncClient):
    key = await _register(client)
    r = await client.get(MODELS_JSON_URL, headers=_auth(key))
    assert r.status_code == 404
    assert r.json()["detail"] == "local endpoint is not connected"


@pytest.mark.asyncio
async def test_put_local_models_json_roundtrip_verbatim(client: AsyncClient, _stub_probe):
    key = await _register(client)
    await _connect_local(client, key)
    r = await client.put(
        MODELS_JSON_URL, json={"models_json": CUSTOM_MODELS_JSON}, headers=_auth(key)
    )
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "stored": True}
    g = await client.get(MODELS_JSON_URL, headers=_auth(key))
    assert g.json() == {"models_json": CUSTOM_MODELS_JSON, "stored": True}


@pytest.mark.asyncio
async def test_put_rejects_unparseable(client: AsyncClient, _stub_probe):
    key = await _register(client)
    await _connect_local(client, key)
    r = await client.put(MODELS_JSON_URL, json={"models_json": "{"}, headers=_auth(key))
    assert r.status_code == 400
    assert "not valid JSON" in r.json()["detail"]
    # The failed save leaves the previous (absent) value untouched.
    g = await client.get(MODELS_JSON_URL, headers=_auth(key))
    assert g.json()["stored"] is False


@pytest.mark.asyncio
async def test_put_requires_providers_object(client: AsyncClient, _stub_probe):
    key = await _register(client)
    await _connect_local(client, key)
    for bad in ('{"foo": 1}', "[1, 2]", '{"providers": []}'):  # noqa: S108
        r = await client.put(MODELS_JSON_URL, json={"models_json": bad}, headers=_auth(key))
        assert r.status_code == 400, f"{bad!r} should be rejected: {r.text}"
        assert "providers" in r.json()["detail"]


@pytest.mark.asyncio
async def test_put_404_not_connected(client: AsyncClient):
    key = await _register(client)
    r = await client.put(
        MODELS_JSON_URL, json={"models_json": '{"providers": {}}'}, headers=_auth(key)
    )
    assert r.status_code == 404
    assert r.json()["detail"] == "local endpoint is not connected"


@pytest.mark.asyncio
async def test_put_replaces_previous_override(client: AsyncClient, _stub_probe):
    key = await _register(client)
    await _connect_local(client, key)
    override_a = '{"providers": {"a": {"models": []}}}'
    override_b = '{"providers": {"b": {"models": []}}}'
    assert (
        await client.put(MODELS_JSON_URL, json={"models_json": override_a}, headers=_auth(key))
    ).status_code == 200
    assert (
        await client.put(MODELS_JSON_URL, json={"models_json": override_b}, headers=_auth(key))
    ).status_code == 200
    g = await client.get(MODELS_JSON_URL, headers=_auth(key))
    assert g.json() == {"models_json": override_b, "stored": True}


@pytest.mark.asyncio
async def test_reset_returns_to_synthesized_default(client: AsyncClient, _stub_probe):
    key = await _register(client)
    await _connect_local(client, key, "http://tunnel.example/v1", "llama3.1:8b", "my-secret-key")
    await client.put(MODELS_JSON_URL, json={"models_json": CUSTOM_MODELS_JSON}, headers=_auth(key))
    r = await client.delete(MODELS_JSON_URL, headers=_auth(key))
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "stored": False}
    g = await client.get(MODELS_JSON_URL, headers=_auth(key))
    assert g.json()["stored"] is False
    local = json.loads(g.json()["models_json"])["providers"]["local"]
    assert local["apiKey"] == "$STASH_LOCAL_KEY"
    # The window is the one connect was told and the ceiling is derived from it: a box that size
    # leaves the shipped ceiling intact, which is the pair this line documents now.
    assert local["models"] == [{"id": "llama3.1:8b", "contextWindow": 32768, "maxTokens": 8192}]


@pytest.mark.asyncio
async def test_reset_404_not_connected(client: AsyncClient):
    key = await _register(client)
    r = await client.delete(MODELS_JSON_URL, headers=_auth(key))
    assert r.status_code == 404
    assert r.json()["detail"] == "local endpoint is not connected"


@pytest.mark.asyncio
async def test_disconnect_clears_override(client: AsyncClient, _stub_probe):
    """Disconnecting an endpoint deletes its row — override with it — so a
    later GET is 404, not a stale override. The box goes by id."""
    key = await _register(client)
    await _connect_local(client, key)
    await client.put(MODELS_JSON_URL, json={"models_json": CUSTOM_MODELS_JSON}, headers=_auth(key))
    listed = await client.get(LIST_URL, headers=_auth(key))
    (endpoint_id,) = [e["id"] for e in listed.json()["endpoints"]]
    d = await client.delete(
        f"/api/v1/me/agent-credentials/endpoints/{endpoint_id}", headers=_auth(key)
    )
    assert d.status_code == 200
    g = await client.get(MODELS_JSON_URL, headers=_auth(key))
    assert g.status_code == 404


@pytest.mark.asyncio
async def test_reconnect_preserves_override(client: AsyncClient, _stub_probe):
    """The override rides the DEFAULT (oldest) local row, which the GET reads:
    connecting another box does not disturb the user's models.json."""
    key = await _register(client)
    await _connect_local(client, key, "http://tunnel.example/v1", "llama3.1:8b", "my-secret-key")
    await client.put(MODELS_JSON_URL, json={"models_json": CUSTOM_MODELS_JSON}, headers=_auth(key))
    await _connect_local(client, key, "http://other.example/v1", "qwen2:7b", None)
    g = await client.get(MODELS_JSON_URL, headers=_auth(key))
    assert g.json() == {"models_json": CUSTOM_MODELS_JSON, "stored": True}
    # The second connect appended rather than replaced, and the default
    # (oldest) box is still the one the override rides.
    listed = await client.get(LIST_URL, headers=_auth(key))
    assert [e["base_url"] for e in listed.json()["endpoints"]] == [
        "http://tunnel.example/v1",
        "http://other.example/v1",
    ]


# ── The list endpoint also carries the local doc ────────────────────────────
# Reconnecting must not ask the user to retype a base URL and model id, and the
# connected row must be able to show the user their own key. The local doc is
# the ONLY credential the API ever returns: it is the user's own endpoint
# config, while the key providers' secrets stay opaque. The listing of every
# box lives beside it under "endpoints" — entries without any key at all
# (their live-probe shape is test_agent_endpoints.py's subject).

LIST_URL = "/api/v1/me/agent-credentials"


@pytest.mark.asyncio
async def test_list_returns_local_doc_including_its_key(client: AsyncClient, _stub_probe):
    key = await _register(client)
    await _connect_local(client, key, "http://tunnel.example/v1", "llama3.1:8b", "sk-local-abcdef")
    r = await client.get(LIST_URL, headers=_auth(key))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["connected"] == ["local"]
    # The doc names the row it came from: connect appends, so two boxes can carry one
    # base URL, and a key shown on screen is attributed to a row and never to an address.
    assert body["local"] == {
        "credential_id": body["endpoints"][0]["id"],
        "base_url": "http://tunnel.example/v1",
        "model": "llama3.1:8b",
        "api_key": "sk-local-abcdef",
        "thinking_format": "none",
        "context_window": 32768,
        "thinking": "off",
    }


@pytest.mark.asyncio
async def test_list_returns_local_doc_keyless(client: AsyncClient, _stub_probe):
    key = await _register(client)
    await _connect_local(client, key, "http://tunnel.example/v1", "llama3.1:8b")
    r = await client.get(LIST_URL, headers=_auth(key))
    body = r.json()
    assert body["local"] == {
        "credential_id": body["endpoints"][0]["id"],
        "base_url": "http://tunnel.example/v1",
        "model": "llama3.1:8b",
        "api_key": None,
        "thinking_format": "none",
        "context_window": 32768,
        "thinking": "off",
    }


@pytest.mark.asyncio
async def test_list_local_is_null_when_nothing_connected(client: AsyncClient):
    key = await _register(client)
    r = await client.get(LIST_URL, headers=_auth(key))
    # The payload is one screen's worth of data: what is connected, the user's own
    # box, and the levels this deployment's harness accepts — reported by the server
    # so the browser never has to know which levels pi knows.
    assert r.json() == {
        "connected": [],
        "endpoints": [],
        "local": None,
        # Reported, not derived in the browser: no mark means the account kept the
        # resolution it had before the setting existed.
        "default_credential_id": None,
        "thinking_levels": ["off", "minimal", "low", "medium", "high", "xhigh", "max"],
        # The format enum this deployment's validator accepts, reported the same way:
        # a format the server would refuse is one the browser must never offer.
        "thinking_formats": ["none", "qwen"],
    }


@pytest.mark.asyncio
async def test_list_keeps_key_provider_secrets_out_of_the_response(
    client: AsyncClient, _stub_probe
):
    """The local key is the user's own endpoint config and may come back; a
    Claude/OpenRouter key must never appear anywhere in the payload."""
    key = await _register(client)
    await client.post(
        LIST_URL, json={"provider": "anthropic", "api_key": "sk-ant-leaked"}, headers=_auth(key)
    )
    await client.post(
        LIST_URL, json={"provider": "openrouter", "api_key": "sk-or-leaked"}, headers=_auth(key)
    )
    await _connect_local(client, key, "http://tunnel.example/v1", "llama3.1:8b", "sk-local-abcdef")
    r = await client.get(LIST_URL, headers=_auth(key))
    assert "sk-ant-leaked" not in r.text
    assert "sk-or-leaked" not in r.text
    assert r.json()["local"]["api_key"] == "sk-local-abcdef"


# ── Test connection: the backend dials the endpoint on demand ───────────────
# The sprite-side preflight only proves reachability, one turn too late. These
# tests run the probe against a real local HTTP server so each response shape —
# and the request the probe itself sends — is observed, not mocked.

TEST_URL = "/api/v1/me/agent-credentials/local/test"


class _ProbeHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        server: _ProbeEndpoint = self.server
        server.requests.append((self.path, self.headers.get("Authorization")))
        if server.mode == "unauthorized":
            self._respond(
                401,
                b'{"error": {"message": "token_not_found_in_db: no token with that hash"}}',
                "application/json",
            )
        elif server.mode == "redirect":
            self.send_response(302)
            self.send_header("Location", "https://login.example/oidc")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif server.mode == "bad_shape":
            self._respond(200, b"<html><body>proxy says hi</body></html>", "text/html")
        else:
            if server.mode == "slow":
                time.sleep(2)
            self._respond(
                200,
                b'{"object": "list", "data": [{"id": "mock-model-1"}, {"id": "mock-model-2"}]}',
                "application/json",
            )

    def _respond(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        """Silence the per-request stderr the default handler writes."""


class _ProbeEndpoint(ThreadingHTTPServer):
    """A stand-in OpenAI-compatible provider on a free loopback port."""

    mode: str
    requests: list[tuple[str, str | None]]

    def __init__(self, mode: str):
        super().__init__(("127.0.0.1", 0), _ProbeHandler)
        self.mode = mode
        self.requests = []
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/v1"


@pytest.fixture
def probe_endpoints() -> Iterator[Callable[[str], _ProbeEndpoint]]:
    servers: list[_ProbeEndpoint] = []

    def start(mode: str) -> _ProbeEndpoint:
        server = _ProbeEndpoint(mode)
        servers.append(server)
        return server

    yield start

    for server in servers:
        server.shutdown()
        server.server_close()


def _refused_base_url() -> str:
    """A port that was bound and released, so connecting is refused outright."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return f"http://127.0.0.1:{port}/v1"


@pytest.mark.asyncio
async def test_local_test_lists_models_and_sends_the_key(
    client: AsyncClient, probe_endpoints: Callable[[str], _ProbeEndpoint]
):
    endpoint = probe_endpoints("ok")
    key = await _register(client)
    r = await client.post(
        TEST_URL,
        json={
            "base_url": endpoint.base_url,
            "model": "mock-model-1",
            "thinking_format": "none",
            "context_window": WINDOW,
            "api_key": "sk-local",
        },
        headers=_auth(key),
    )
    assert r.status_code == 200, r.text
    assert r.json() == {
        "ok": True,
        "http_status": 200,
        "models": ["mock-model-1", "mock-model-2"],
    }
    # The probe dials the endpoint's own listing with the candidate key attached.
    assert endpoint.requests == [("/v1/models", "Bearer sk-local")]


@pytest.mark.asyncio
async def test_local_test_omits_the_header_when_keyless(
    client: AsyncClient, probe_endpoints: Callable[[str], _ProbeEndpoint]
):
    endpoint = probe_endpoints("ok")
    key = await _register(client)
    r = await client.post(
        TEST_URL,
        json={
            "base_url": endpoint.base_url,
            "model": "mock-model-1",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
        headers=_auth(key),
    )
    assert r.json()["ok"] is True
    assert endpoint.requests == [("/v1/models", None)]


@pytest.mark.asyncio
async def test_local_test_surfaces_the_provider_error_body(
    client: AsyncClient, probe_endpoints: Callable[[str], _ProbeEndpoint]
):
    """The point of the route: a wrong key is reported as the provider said it
    (LiteLLM's token_not_found_in_db), not as a generic failure."""
    endpoint = probe_endpoints("unauthorized")
    key = await _register(client)
    r = await client.post(
        TEST_URL,
        json={
            "base_url": endpoint.base_url,
            "model": "mock-model-1",
            "thinking_format": "none",
            "context_window": WINDOW,
            "api_key": "sk-wrong",
        },
        headers=_auth(key),
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is False
    assert body["http_status"] == 401
    assert "token_not_found_in_db" in body["error_detail"]


@pytest.mark.asyncio
async def test_local_test_flags_a_redirect_instead_of_following_it(
    client: AsyncClient, probe_endpoints: Callable[[str], _ProbeEndpoint]
):
    endpoint = probe_endpoints("redirect")
    key = await _register(client)
    r = await client.post(
        TEST_URL,
        json={
            "base_url": endpoint.base_url,
            "model": "mock-model-1",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
        headers=_auth(key),
    )
    body = r.json()
    assert body["ok"] is False
    assert body["http_status"] == 302
    assert "https://login.example/oidc" in body["error_detail"]


@pytest.mark.asyncio
async def test_local_test_flags_a_success_that_is_not_a_model_list(
    client: AsyncClient, probe_endpoints: Callable[[str], _ProbeEndpoint]
):
    """A 200 from a proxy page is not a working model endpoint."""
    endpoint = probe_endpoints("bad_shape")
    key = await _register(client)
    r = await client.post(
        TEST_URL,
        json={
            "base_url": endpoint.base_url,
            "model": "mock-model-1",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
        headers=_auth(key),
    )
    body = r.json()
    assert body["ok"] is False
    assert body["http_status"] == 200
    assert "models" not in body
    assert "proxy says hi" in body["error_detail"]


@pytest.mark.asyncio
async def test_local_test_reports_connection_refused(client: AsyncClient):
    key = await _register(client)
    r = await client.post(
        TEST_URL,
        json={
            "base_url": _refused_base_url(),
            "model": "mock-model-1",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
        headers=_auth(key),
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is False
    assert body["http_status"] is None
    assert body["error_detail"].startswith("connection failed")


@pytest.mark.asyncio
async def test_local_test_reports_timeout(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    probe_endpoints: Callable[[str], _ProbeEndpoint],
):
    monkeypatch.setattr(agent_auth, "LOCAL_PROBE_TIMEOUT_S", 0.3)
    endpoint = probe_endpoints("slow")
    key = await _register(client)
    r = await client.post(
        TEST_URL,
        json={
            "base_url": endpoint.base_url,
            "model": "mock-model-1",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
        headers=_auth(key),
    )
    body = r.json()
    assert body["ok"] is False
    assert body["http_status"] is None
    assert body["error_detail"] == "timed out after 0.3s"


@pytest.mark.asyncio
async def test_local_test_validates_before_dialing(
    client: AsyncClient, probe_endpoints: Callable[[str], _ProbeEndpoint]
):
    """An unusable base URL is rejected with connect's own message, and nothing
    is dialed — the probe cannot be used to spray a host the form should refuse."""
    endpoint = probe_endpoints("ok")
    key = await _register(client)
    r = await client.post(
        TEST_URL,
        json={
            "base_url": "my-host:11434/v1",
            "model": "mock-model-1",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
        headers=_auth(key),
    )
    assert r.status_code == 400
    assert r.json()["detail"] == agent_auth.LOCAL_BASE_URL_HINT
    assert endpoint.requests == []


@pytest.mark.asyncio
async def test_local_test_requires_model(client: AsyncClient):
    key = await _register(client)
    r = await client.post(
        TEST_URL,
        json={
            "base_url": "http://127.0.0.1:9/v1",
            "model": "  ",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
        headers=_auth(key),
    )
    assert r.status_code == 400
    assert "model" in r.json()["detail"]


@pytest.mark.asyncio
async def test_local_test_requires_auth(client: AsyncClient):
    r = await client.post(
        TEST_URL,
        json={
            "base_url": "http://127.0.0.1:9/v1",
            "model": "m",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
    )
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_local_test_is_a_pure_probe(
    client: AsyncClient, probe_endpoints: Callable[[str], _ProbeEndpoint]
):
    """It tests exactly the values sent: a stored credential is neither read as
    the default nor overwritten by the attempt. Both boxes are dialled for real
    here — this is the probe section, so the stub is not used."""
    endpoint = probe_endpoints("ok")
    stored = probe_endpoints("ok")
    key = await _register(client)
    await _connect_local(client, key, stored.base_url, "stored-model", "stored-key")
    r = await client.post(
        TEST_URL,
        json={
            "base_url": endpoint.base_url,
            "model": "mock-model-1",
            "thinking_format": "none",
            "context_window": WINDOW,
            "api_key": "candidate",
        },
        headers=_auth(key),
    )
    assert r.json()["ok"] is True
    assert json.loads(await _stored_secret(client, key, "local")) == {
        "base_url": stored.base_url,
        "model": "stored-model",
        "api_key": "stored-key",
        "thinking_format": "none",
        "context_window": 32768,
        "thinking": "off",
    }
    # The candidate key knocked on the tested box; the stored box only ever
    # heard from the connect that saved it, never from the test route.
    assert endpoint.requests == [("/v1/models", "Bearer candidate")]


# ── Re-probing ONE stored box by id ──────────────────────────────────────────
#
# A stored row is only as fresh as the last full list load, and the key that
# dials it never travels to the browser, so only the backend can re-knock on
# one box on demand. These tests pin the three things that make that honest:
# the dial carries the STORED key (observed on the loopback server), the answer
# is `/local/test`'s exact body contract (HTTP 200 even on a failed probe, so
# one client-side classifier serves both surfaces), and nothing is written.


def _by_id_url(credential_id) -> str:
    return f"/api/v1/me/agent-credentials/endpoints/{credential_id}/test"


async def _local_endpoint_ids(client: AsyncClient, key: str) -> list[str]:
    """The ids the Settings list shows for this user's boxes, oldest first."""
    r = await client.get("/api/v1/me/agent-credentials", headers=_auth(key))
    assert r.status_code == 200, r.text
    return [entry["id"] for entry in r.json()["endpoints"]]


@pytest.mark.asyncio
async def test_probe_by_id_dials_the_stored_box_with_the_stored_key(
    client: AsyncClient, probe_endpoints: Callable[[str], _ProbeEndpoint]
):
    """The whole reason the route exists: the browser holds no key, so a
    client-side re-probe would dial a keyed box keyless and call a healthy
    endpoint an auth failure. Here the SERVER dials with the stored key."""
    box = probe_endpoints("ok")
    key = await _register(client)
    await _connect_local(client, key, box.base_url, "stored-model", "stored-key")
    [credential_id] = await _local_endpoint_ids(client, key)
    box.requests.clear()

    r = await client.post(_by_id_url(credential_id), headers=_auth(key))

    assert r.status_code == 200, r.text
    assert r.json() == {
        "ok": True,
        "http_status": 200,
        "models": ["mock-model-1", "mock-model-2"],
    }
    assert box.requests == [("/v1/models", "Bearer stored-key")]


@pytest.mark.asyncio
async def test_probe_by_id_reports_a_refused_key_as_the_box_said_it(
    client: AsyncClient, probe_endpoints: Callable[[str], _ProbeEndpoint]
):
    """A stored key can start being refused after it was saved (rotated on the
    box). The route answers 200 with the box's own words, because the verdict is
    read off the body — the same contract `/local/test` answers on."""
    box = probe_endpoints("ok")
    key = await _register(client)
    await _connect_local(client, key, box.base_url, "stored-model", "stored-key")
    [credential_id] = await _local_endpoint_ids(client, key)
    box.mode = "unauthorized"
    box.requests.clear()

    r = await client.post(_by_id_url(credential_id), headers=_auth(key))

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is False
    assert body["http_status"] == 401
    assert "token_not_found_in_db" in body["error_detail"]
    assert box.requests == [("/v1/models", "Bearer stored-key")]


@pytest.mark.asyncio
async def test_probe_by_id_writes_nothing_and_returns_no_key(
    client: AsyncClient, probe_endpoints: Callable[[str], _ProbeEndpoint]
):
    """A re-check is a question, not an edit: the stored doc comes back byte-for
    byte the same, and no part of the key rides along in the answer."""
    box = probe_endpoints("ok")
    key = await _register(client)
    await _connect_local(client, key, box.base_url, "stored-model", "stored-key")
    [credential_id] = await _local_endpoint_ids(client, key)
    before = json.loads(await _stored_secret(client, key, "local"))

    r = await client.post(_by_id_url(credential_id), headers=_auth(key))

    assert r.status_code == 200, r.text
    assert json.loads(await _stored_secret(client, key, "local")) == before
    assert "stored-key" not in r.text


@pytest.mark.asyncio
async def test_probe_by_id_refuses_ids_that_are_not_the_caller_s_box(
    client: AsyncClient, _stub_probe
):
    """Three ids a dial-by-id route must never dial: one that was never issued,
    another user's box, and a key provider's row. All read as 404 — never as a
    credential to knock on."""
    mine = await _register(client)
    theirs = await _register(client)
    await _connect_local(client, mine, "http://box-one.example/v1", "m", "sk-mine")
    [my_id] = await _local_endpoint_ids(client, mine)
    await _connect_local(client, theirs, "http://box-two.example/v1", "m", "sk-theirs")
    [their_id] = await _local_endpoint_ids(client, theirs)
    await client.post(
        "/api/v1/me/agent-credentials",
        json={"provider": "anthropic", "api_key": "sk-ant"},
        headers=_auth(mine),
    )
    user_id = UUID((await client.get("/api/v1/users/me", headers=_auth(mine))).json()["id"])
    key_provider_id = (await agent_auth._get_credential(user_id, "anthropic"))["id"]

    for credential_id in [str(UUID(int=0)), their_id, key_provider_id]:
        assert credential_id != my_id
        r = await client.post(_by_id_url(credential_id), headers=_auth(mine))
        assert r.status_code == 404, credential_id

    # The caller's own box answers the same request: the 404s above are the scope
    # guard doing its job, not a route that was never wired up.
    assert (await client.post(_by_id_url(my_id), headers=_auth(mine))).status_code == 200


@pytest.mark.asyncio
async def test_probe_by_id_requires_auth(client: AsyncClient):
    r = await client.post(_by_id_url(UUID(int=0)))
    assert r.status_code == 401
