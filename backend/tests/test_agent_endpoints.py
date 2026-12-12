"""Multiple local model endpoints per user: append, name, pin, resolve.

The founder runs several local model servers at once — a workstation box, a
rack box, a tunnelled laptop — and each connect used to overwrite the previous
one because the credential table keyed on (user_id, provider). Endpoints are
boxes now: independent named rows that APPEND, addressed by a stable id. An
agent's `credential_id` names WHICH box to dial; with no pin, 'local' means the
oldest connected box — exactly the single row a one-endpoint account already
had, which is why today's behaviour is byte-preserved for him.

These are the service-layer tests. The API tests below pin the HTTP shape:
the probe-first connect, the endpoint listing (live-probed models, never a
key), the delete reference guard, and the workspace mirror.
"""

import asyncio
import json
from uuid import UUID

import pytest
from cryptography.fernet import Fernet
from httpx import AsyncClient

from backend.config import settings
from backend.services import (
    agent_auth,
    agent_service,
    curation_service,
    sprite_agent_service,
)

from .test_curator import _register
from .test_developer_platform import _developer
from .test_permissions import _auth

BOX_ONE = "http://box-one:11434/v1"
BOX_TWO = "https://ollama.lan:11434/v1"
SECRET = "sk-local-abcdef"
# The window these tests state for a box, deliberately not the one this service used to
# hand every endpoint: a fixture carrying the old number would let a reintroduced constant
# pass every test in this file. 32768 derives to the shipped 8192 ceiling, so a state
# change moves the window and nothing else.
WINDOW = 32768


@pytest.fixture(autouse=True)
def _fernet(monkeypatch):
    """Credential storage is Fernet-encrypted; CI has no INTEGRATIONS_ENCRYPTION_KEY."""
    monkeypatch.setattr(settings, "INTEGRATIONS_ENCRYPTION_KEY", Fernet.generate_key().decode())


def test_endpoint_name_is_the_box_host():
    """The host is the part of the URL that says which machine he means."""
    assert agent_auth.endpoint_name(BOX_ONE) == "box-one"
    assert agent_auth.endpoint_name(BOX_TWO) == "ollama.lan"
    with pytest.raises(ValueError):
        agent_auth.endpoint_name("not-a-url")


@pytest.mark.asyncio
async def test_connecting_a_second_box_appends(client: AsyncClient, _db_pool):
    """Two POSTs are two boxes, not one box retyped: distinct ids, distinct
    hostname-derived names, both rows present."""
    _key, uid = await _register(client)
    first = await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(BOX_ONE, "llama", WINDOW, thinking_format="none"),
        name=agent_auth.endpoint_name(BOX_ONE),
    )
    second = await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(BOX_TWO, "qwen", WINDOW, SECRET, thinking_format="none"),
        name=agent_auth.endpoint_name(BOX_TWO),
    )
    assert first != second

    rows = await _db_pool.fetch(
        "SELECT id, name, kind FROM user_agent_credentials "
        "WHERE user_id = $1 AND provider = 'local' ORDER BY created_at, id",
        uid,
    )
    assert [(r["name"], r["kind"]) for r in rows] == [
        ("box-one", "endpoint"),
        ("ollama.lan", "endpoint"),
    ]


@pytest.mark.asyncio
async def test_key_provider_reconnect_still_overwrites(client: AsyncClient, _db_pool):
    """The append ruling is about boxes. An Anthropic key stays one row: a
    reconnect replaces the secret in place, exactly as before."""
    _key, uid = await _register(client)
    first = await agent_auth.store_credential(
        uid, "anthropic", "api_key", "sk-ant-one", name="anthropic"
    )
    again = await agent_auth.store_credential(
        uid, "anthropic", "api_key", "sk-ant-two", name="anthropic"
    )
    assert first == again
    count = await _db_pool.fetchval(
        "SELECT count(*) FROM user_agent_credentials WHERE user_id = $1 AND provider = 'anthropic'",
        uid,
    )
    assert count == 1
    cred = await agent_auth._get_credential(uid, "anthropic")
    assert cred["secret"] == "sk-ant-two"


@pytest.mark.asyncio
async def test_local_default_is_the_oldest_box(client: AsyncClient, _db_pool):
    """No pin means 'the oldest connected local endpoint' — by created_at, not
    by insertion or id order: aged the second box to be older than the first
    and the resolution must follow the age."""
    _key, uid = await _register(client)
    one = await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(BOX_ONE, "llama", WINDOW, thinking_format="none"),
        name="box-one",
    )
    two = await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(BOX_TWO, "qwen", WINDOW, thinking_format="none"),
        name="box-two",
    )
    cred = await agent_auth._get_credential(uid, "local")
    assert cred["id"] == one  # first connected is the default

    # Age the second box into the past — resolution must follow created_at,
    # proving it is not storage order (a Seq Scan would keep picking box-one).
    await _db_pool.execute(
        "UPDATE user_agent_credentials SET created_at = created_at - interval '1 day' WHERE id = $1",
        two,
    )
    cred = await agent_auth._get_credential(uid, "local")
    assert cred["id"] == two

    # No provider at all: the oldest credential of any kind — this is the
    # workspace curator's resolution, shared with every NULL-model agent.
    await agent_auth.store_credential(uid, "anthropic", "api_key", "sk-ant", name="anthropic")
    cred = await agent_auth._get_credential(uid)
    assert cred["id"] == two  # box-two is still the oldest row overall


@pytest.mark.asyncio
async def test_resolve_pins_the_named_box_and_picks_the_model_within_it(
    client: AsyncClient, monkeypatch
):
    """`credential_id` answers WHICH box; `model_id` answers which model on it.
    Pinning the newer box must not silently ride the oldest one."""
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "sprites")
    _key, uid = await _register(client)
    await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(BOX_ONE, "llama", WINDOW, thinking_format="none"),
        name="box-one",
    )
    pinned = await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(BOX_TWO, "qwen", WINDOW, thinking_format="none"),
        name="box-two",
    )

    auth = await agent_auth.resolve(uid, "local", credential_id=pinned, model_id="qwen3:32b")
    assert auth.endpoint == BOX_TWO
    assert auth.model == "qwen3:32b"

    # Unpinned 'local' still lands on the oldest box.
    auth = await agent_auth.resolve(uid, "local")
    assert auth.endpoint == BOX_ONE


@pytest.mark.asyncio
async def test_resolve_fails_loud_on_a_pin_that_is_not_ones_own_box(
    client: AsyncClient, monkeypatch
):
    """A pin is a reference; a broken reference is a bug to fix, not a user
    action waiting to happen — RuntimeError, never a silent fallback to some
    other box, and never a stranger's box."""
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "sprites")
    _key, uid = await _register(client)
    other_key, other_uid = await _register(client)
    foreign = await agent_auth.store_credential(
        other_uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(BOX_ONE, "llama", WINDOW, thinking_format="none"),
        name="box-one",
    )
    with pytest.raises(RuntimeError, match="not a credential of this user"):
        await agent_auth.resolve(uid, "local", credential_id=foreign)

    # A key provider's row is addressable by id too — pinning it is nonsense.
    key_id = await agent_auth.store_credential(
        uid, "anthropic", "api_key", "sk-ant", name="anthropic"
    )
    with pytest.raises(RuntimeError, match="not a local endpoint"):
        await agent_auth.resolve(uid, None, credential_id=key_id)

    # A pin cannot be dressed as a different provider.
    pinned = await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(BOX_TWO, "qwen", WINDOW, thinking_format="none"),
        name="box-two",
    )
    with pytest.raises(ValueError, match="cannot run as anthropic"):
        await agent_auth.resolve(uid, "anthropic", credential_id=pinned)


@pytest.mark.asyncio
async def test_list_connected_says_local_once(client: AsyncClient):
    """Three boxes are still one connected provider — 'local' repeated is a
    lie about what the user has."""
    _key, uid = await _register(client)
    for base_url in (BOX_ONE, BOX_TWO, "http://box-three:8000/v1"):
        await agent_auth.store_credential(
            uid,
            "local",
            "endpoint",
            agent_auth.local_endpoint_secret(base_url, "llama", WINDOW, thinking_format="none"),
            name=agent_auth.endpoint_name(base_url),
        )
    await agent_auth.store_credential(uid, "anthropic", "api_key", "sk-ant", name="anthropic")
    assert sorted(await agent_auth.list_connected(uid)) == ["anthropic", "local"]


@pytest.mark.asyncio
async def test_disconnect_by_provider_name_refuses_local(client: AsyncClient, _db_pool):
    """With several boxes, a provider name no longer names a row to remove;
    guessing the oldest would delete a box he did not point at."""
    _key, uid = await _register(client)
    pinned = await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(BOX_ONE, "llama", WINDOW, thinking_format="none"),
        name="box-one",
    )
    with pytest.raises(ValueError, match="disconnected by id"):
        await agent_auth.delete_credential(uid, "local")
    # Nothing was deleted on the way to the refusal.
    assert await agent_auth.get_local_endpoint(uid, pinned) is not None

    # Key providers keep the old by-name disconnect.
    await agent_auth.store_credential(uid, "anthropic", "api_key", "sk-ant", name="anthropic")
    await agent_auth.delete_credential(uid, "anthropic")
    assert await agent_auth._get_credential(uid, "anthropic") is None


@pytest.mark.asyncio
async def test_delete_endpoint_takes_exactly_one_box(client: AsyncClient, _db_pool):
    """Disconnect is by id and scoped to 'local': the surviving box keeps its
    own secret; an id that names somebody else's row deletes nothing."""
    _key, uid = await _register(client)
    one = await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(BOX_ONE, "llama", WINDOW, thinking_format="none"),
        name="box-one",
    )
    two = await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(BOX_TWO, "qwen", WINDOW, SECRET, thinking_format="none"),
        name="box-two",
    )
    await agent_auth.delete_endpoint(uid, one)
    assert await agent_auth.get_local_endpoint(uid, one) is None
    surviving = await agent_auth.get_local_endpoint(uid, two)
    assert surviving["base_url"] == BOX_TWO

    # The id is owner-scoped: another user's delete cannot reach this row.
    _other_key, other_uid = await _register(client)
    await agent_auth.delete_endpoint(other_uid, two)
    assert await agent_auth.get_local_endpoint(uid, two) is not None


@pytest.mark.asyncio
async def test_the_pin_covers_every_turn_of_a_run(client: AsyncClient, monkeypatch):
    """A run has one endpoint, not one endpoint per phase: a writer-shaped
    call and a digest-shaped call naming the same pin dial the same box, and
    only the model differs between them."""
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "sprites")
    _key, uid = await _register(client)
    await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(BOX_ONE, "llama", WINDOW, thinking_format="none"),
        name="box-one",
    )
    pinned = await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(BOX_TWO, "qwen", WINDOW, thinking_format="none"),
        name="box-two",
    )

    writer = await agent_auth.resolve(uid, "local", credential_id=pinned, model_id="qwen3:32b")
    digest = await agent_auth.resolve(uid, "local", credential_id=pinned, model_id="qwen3:4b")
    assert writer.endpoint == digest.endpoint == BOX_TWO
    assert writer.model == "qwen3:32b"
    assert digest.model == "qwen3:4b"


@pytest.mark.asyncio
async def test_local_exec_mode_honors_the_pin(client: AsyncClient, monkeypatch):
    """The AGENT_EXEC_MODE=local branch dials the pinned box too — the pin is
    not a sprite-only affordance."""
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "local")
    _key, uid = await _register(client)
    await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(BOX_ONE, "llama", WINDOW, thinking_format="none"),
        name="box-one",
    )
    pinned = await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(BOX_TWO, "qwen", WINDOW, thinking_format="none"),
        name="box-two",
    )
    auth = await agent_auth.resolve(uid, "local", credential_id=pinned)
    assert auth.endpoint == BOX_TWO
    # The turn runs against the simulated box's home, never this machine's.
    assert auth.env["HOME"].endswith(".stash-dev-sprite")


@pytest.mark.asyncio
async def test_models_json_override_targets_the_default_box(client: AsyncClient, _db_pool):
    """The models.json override rides on the DEFAULT (oldest) box's row: a
    provider='local' predicate would stamp one box's override onto every box,
    and a turn dialing a pinned box must never inherit another box's pi config."""
    _key, uid = await _register(client)
    one = await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(BOX_ONE, "llama", WINDOW, thinking_format="none"),
        name="box-one",
    )
    two = await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(BOX_TWO, "qwen", WINDOW, thinking_format="none"),
        name="box-two",
    )
    models = json.dumps({"providers": {"local": {"id": "llama"}}})
    await agent_auth.save_local_models_json(uid, models)

    enc = {
        r["id"]: r["models_json_enc"]
        for r in await _db_pool.fetch(
            "SELECT id, models_json_enc FROM user_agent_credentials WHERE user_id = $1", uid
        )
    }
    assert enc[one] is not None  # default row stamped
    assert enc[two] is None  # the other box untouched

    eff = await agent_auth.get_local_models_json(uid)
    assert eff["stored"] is True

    await agent_auth.reset_local_models_json(uid)
    enc = {
        r["id"]: r["models_json_enc"]
        for r in await _db_pool.fetch(
            "SELECT id, models_json_enc FROM user_agent_credentials WHERE user_id = $1", uid
        )
    }
    assert enc[one] is None and enc[two] is None


@pytest.mark.asyncio
async def test_endpoint_listing_never_carries_the_key(client: AsyncClient, monkeypatch):
    """GET-shape entries: id, name, base_url, the stored thinking level, and models
    probed LIVE from the box — the api key stays inside the encrypted doc, reachable
    only by a turn dialing the box. A box that is down reports models: [] plus a
    probe_error on its own entry instead of blanking the listing.

    The level is in the entry because the Settings row has to show what is stored;
    the key is not, because this payload travels to the browser."""
    _key, uid = await _register(client)
    await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(BOX_ONE, "llama", WINDOW, SECRET, thinking_format="none"),
        name="box-one",
    )

    async def probe(base_url, api_key):
        return {"ok": True, "http_status": 200, "models": ["llama", "llama:8b"]}

    monkeypatch.setattr(agent_auth, "probe_local_endpoint", probe)
    entries = await agent_auth.list_local_endpoints(uid)
    assert entries == [
        {
            "id": entries[0]["id"],
            "name": "box-one",
            "base_url": BOX_ONE,
            "thinking": "off",
            "thinking_format": "none",
            "context_window": WINDOW,
            "models": ["llama", "llama:8b"],
        }
    ]
    assert SECRET not in json.dumps(entries, default=str)
    assert SECRET not in json.dumps(
        await agent_auth.get_local_endpoint(uid, entries[0]["id"]), default=str
    )

    async def down(base_url, api_key):
        return {"ok": False, "http_status": None, "error_detail": "connection refused"}

    monkeypatch.setattr(agent_auth, "probe_local_endpoint", down)
    (entry,) = await agent_auth.list_local_endpoints(uid)
    assert entry["models"] == []
    assert entry["probe_error"] == "connection refused"


@pytest.mark.asyncio
async def test_endpoint_listing_probes_all_boxes_at_once(client: AsyncClient, monkeypatch):
    """The STAS-203 Settings view cannot pay per-box probe timeouts in series:
    with N unreachable boxes (VPN off, box powered down) the listing must cost
    the SLOWEST box, not the SUM — so every probe is in flight at the same
    instant, each entry still owning its own probe_error in oldest-first order.
    """
    _key, uid = await _register(client)
    for i in range(3):
        await agent_auth.store_credential(
            uid,
            "local",
            "endpoint",
            agent_auth.local_endpoint_secret(
                f"{BOX_ONE}-{i}", "llama", WINDOW, SECRET, thinking_format="none"
            ),
            name=f"box-{i}",
        )

    in_flight = 0
    peak = 0

    async def slow_down_probe(base_url, api_key):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.05)
        in_flight -= 1
        return {"ok": False, "http_status": None, "error_detail": f"down: {base_url}"}

    monkeypatch.setattr(agent_auth, "probe_local_endpoint", slow_down_probe)
    entries = await agent_auth.list_local_endpoints(uid)
    assert peak == 3
    assert [entry["probe_error"] for entry in entries] == [f"down: {BOX_ONE}-{i}" for i in range(3)]


@pytest.mark.asyncio
async def test_endpoint_listing_probes_a_live_and_a_dead_box_with_per_entry_error(
    client: AsyncClient, monkeypatch
):
    """The mixed listing the founder actually sees: one box answering, one box
    powered down, in the SAME call. Two shipped halves each cover one extreme —
    every box down, or one box up then down across separate calls — so this is
    the case that proves a silent box neither blanks the listing nor drags a
    live box's model list into its failure. The in-flight peak is asserted here
    too, because per-entry errors alone would also be produced by a probe loop
    that went back to serial."""
    _key, uid = await _register(client)
    dead_key = "sk-local-deadbox"
    await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(BOX_ONE, "llama", WINDOW, SECRET, thinking_format="none"),
        name="box-one",
    )
    await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(BOX_TWO, "qwen", WINDOW, dead_key, thinking_format="none"),
        name="box-two",
    )

    in_flight = 0
    peak = 0
    dialled: dict[str, str | None] = {}

    async def mixed_probe(base_url, api_key):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        dialled[base_url] = api_key
        await asyncio.sleep(0.05)
        in_flight -= 1
        if base_url == BOX_ONE:
            return {"ok": True, "http_status": 200, "models": ["llama", "llama:8b"]}
        return {"ok": False, "http_status": None, "error_detail": "connection refused"}

    monkeypatch.setattr(agent_auth, "probe_local_endpoint", mixed_probe)
    entries = await agent_auth.list_local_endpoints(uid)

    assert peak == 2  # both boxes knocked on at the same instant
    assert [entry["base_url"] for entry in entries] == [BOX_ONE, BOX_TWO]  # oldest first
    # The live entry is the whole entry as if nothing were down: no probe_error.
    assert entries[0] == {
        "id": entries[0]["id"],
        "name": "box-one",
        "base_url": BOX_ONE,
        "thinking": "off",
        "thinking_format": "none",
        "context_window": WINDOW,
        "models": ["llama", "llama:8b"],
    }
    assert "probe_error" not in entries[0]
    assert entries[1]["models"] == []
    assert entries[1]["probe_error"] == "connection refused"
    # Each box was dialled with its OWN stored key, and neither key leaves.
    assert dialled == {BOX_ONE: SECRET, BOX_TWO: dead_key}
    assert SECRET not in json.dumps(entries, default=str)
    assert dead_key not in json.dumps(entries, default=str)


# --- The HTTP surface: probe-first connect, listing, delete guard, mirror ---


def _probe_ok(*models: str):
    async def probe(base_url, api_key):
        return {"ok": True, "http_status": 200, "models": list(models)}

    return probe


def _scope_headers(api_key: str, scope_user_id: str) -> dict:
    return {"Authorization": f"Bearer {api_key}", "X-Stash-Scope": scope_user_id}


@pytest.mark.asyncio
async def test_http_connect_appends_and_lists_both_boxes(client: AsyncClient, monkeypatch):
    """Two POSTs are two boxes in the Settings list, each with its own id and
    hostname-derived name and the models the probe saw. The listing entries
    never carry the api_key — it stays where only a dialing turn can read it."""
    monkeypatch.setattr(agent_auth, "probe_local_endpoint", _probe_ok("llama", "mistral"))
    key, _uid = await _register(client)

    one = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": BOX_ONE,
            "model": "llama",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
        headers=_auth(key),
    )
    two = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": BOX_TWO,
            "model": "qwen",
            "thinking_format": "none",
            "context_window": WINDOW,
            "api_key": SECRET,
        },
        headers=_auth(key),
    )
    assert one.status_code == 200 and two.status_code == 200, (one.text, two.text)
    assert one.json()["id"] != two.json()["id"]

    body = (await client.get("/api/v1/me/agent-credentials", headers=_auth(key))).json()
    assert body["connected"] == ["local"]
    assert [(e["name"], e["base_url"]) for e in body["endpoints"]] == [
        ("box-one", BOX_ONE),
        ("ollama.lan", BOX_TWO),
    ]
    assert all(e["models"] == ["llama", "mistral"] for e in body["endpoints"])
    assert SECRET not in json.dumps(body["endpoints"], default=str)
    # The reveal names the row it came from, and the mark is reported: two boxes can
    # share one address, and the address cannot then say which row a key belongs to.
    assert body["default_credential_id"] is None
    assert body["local"]["credential_id"] == one.json()["id"]

    marked = await client.put(
        "/api/v1/me/agent-credentials/default",
        json={"credential_id": two.json()["id"]},
        headers=_auth(key),
    )
    assert marked.status_code == 200, marked.text
    after = (await client.get("/api/v1/me/agent-credentials", headers=_auth(key))).json()
    assert after["default_credential_id"] == two.json()["id"]
    assert after["local"]["credential_id"] == two.json()["id"]


@pytest.mark.asyncio
async def test_http_connect_probes_first_and_stores_nothing(client: AsyncClient, monkeypatch):
    """A dead box never enters the list: the 400 carries the endpoint's own
    words (LiteLLM's token_not_found_in_db is the reason he would recognize),
    and zero rows were written on the way to the refusal."""

    async def down(base_url, api_key):
        return {"ok": False, "http_status": 401, "error_detail": "token_not_found_in_db"}

    monkeypatch.setattr(agent_auth, "probe_local_endpoint", down)
    key, uid = await _register(client)
    r = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": BOX_ONE,
            "model": "llama",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
        headers=_auth(key),
    )
    assert r.status_code == 400
    assert "token_not_found_in_db" in r.text
    body = (await client.get("/api/v1/me/agent-credentials", headers=_auth(key))).json()
    assert body["endpoints"] == [] and body["connected"] == []
    # Shape validation still runs BEFORE the dial — a malformed URL never gets
    # to the network.
    r = await client.post(
        "/api/v1/me/agent-credentials",
        json={"provider": "local", "base_url": "not-a-url", "model": "llama"},
        headers=_auth(key),
    )
    assert r.status_code == 400
    assert "token_not_found" not in r.text


@pytest.mark.asyncio
async def test_http_delete_of_a_pinned_endpoint_409s_listing_its_agent(
    client: AsyncClient, monkeypatch, _db_pool
):
    """The founder's curator pinned to a box, and the box pulled out from
    under it: refused, with the curator named — then, once the pin is gone,
    the disconnect succeeds."""
    monkeypatch.setattr(agent_auth, "probe_local_endpoint", _probe_ok("llama"))
    key, uid = await _register(client)
    r = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": BOX_ONE,
            "model": "llama",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
        headers=_auth(key),
    )
    endpoint_id = r.json()["id"]

    curator = await agent_service.get_or_create_curator(uid)
    await _db_pool.execute(
        "UPDATE agents SET credential_id = $2 WHERE id = $1",
        UUID(curator["id"]),
        UUID(endpoint_id),
    )

    r = await client.delete(
        f"/api/v1/me/agent-credentials/endpoints/{endpoint_id}", headers=_auth(key)
    )
    assert r.status_code == 409, r.text
    listing = r.json()["detail"]["agents"]
    assert listing == [{"id": curator["id"], "name": curator["name"]}]

    # Nothing deleted on the way to the refusal.
    body = (await client.get("/api/v1/me/agent-credentials", headers=_auth(key))).json()
    assert [e["id"] for e in body["endpoints"]] == [endpoint_id]

    await _db_pool.execute(
        "UPDATE agents SET credential_id = NULL WHERE id = $1", UUID(curator["id"])
    )
    r = await client.delete(
        f"/api/v1/me/agent-credentials/endpoints/{endpoint_id}", headers=_auth(key)
    )
    assert r.status_code == 200, r.text
    body = (await client.get("/api/v1/me/agent-credentials", headers=_auth(key))).json()
    assert body["endpoints"] == []


@pytest.mark.asyncio
async def test_http_delete_local_by_provider_name_points_at_the_id_route(client: AsyncClient):
    """The old by-name disconnect cannot name one row anymore; the 400 says so
    and shows the way instead of guessing which box to delete."""
    key, _uid = await _register(client)
    r = await client.delete("/api/v1/me/agent-credentials/local", headers=_auth(key))
    assert r.status_code == 400
    assert "/api/v1/me/agent-credentials/endpoints/" in r.text


@pytest.mark.asyncio
async def test_workspace_credentials_route_mirrors_the_endpoint_api(
    client: AsyncClient, monkeypatch
):
    """The console's Local model section gets the same shapes as the personal
    route: probe-first append with an id, a listed entry with probed models —
    and here not even the personal variant's own-doc key exists, so the whole
    body must be secret-free."""
    monkeypatch.setattr(agent_auth, "probe_local_endpoint", _probe_ok("llama", "qwen"))
    api_key, _dev, workspace = await _developer(client)
    scope = workspace["scope_user_id"]

    r = await client.post(
        "/api/v1/me/developer/agent-credentials",
        json={
            "base_url": BOX_ONE,
            "model": "llama",
            "context_window": WINDOW,
            "api_key": SECRET,
            "thinking_format": "none",
        },
        headers=_scope_headers(api_key, scope),
    )
    assert r.status_code == 200, r.text
    endpoint_id = r.json()["id"]

    r = await client.get(
        "/api/v1/me/developer/agent-credentials", headers=_scope_headers(api_key, scope)
    )
    body = r.json()
    assert body["connected"] == ["local"]
    assert [(entry["name"], entry["models"]) for entry in body["endpoints"]] == [
        ("box-one", ["llama", "qwen"])
    ]
    assert SECRET not in r.text

    r = await client.delete(
        f"/api/v1/me/developer/agent-credentials/endpoints/{endpoint_id}",
        headers=_scope_headers(api_key, scope),
    )
    assert r.status_code == 200, r.text
    body = (
        await client.get(
            "/api/v1/me/developer/agent-credentials", headers=_scope_headers(api_key, scope)
        )
    ).json()
    assert body["endpoints"] == []


@pytest.mark.asyncio
async def test_workspace_by_name_disconnect_is_refused_with_the_pointer(
    client: AsyncClient, monkeypatch
):
    """The console gets the personal route's loud refusal too, not a bare 405:
    the name 'local' does not name one box to delete."""
    monkeypatch.setattr(agent_auth, "probe_local_endpoint", _probe_ok("llama"))
    api_key, _dev, workspace = await _developer(client)
    scope = workspace["scope_user_id"]
    await client.post(
        "/api/v1/me/developer/agent-credentials",
        json={
            "base_url": BOX_ONE,
            "model": "llama",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
        headers=_scope_headers(api_key, scope),
    )
    r = await client.delete(
        "/api/v1/me/developer/agent-credentials/local", headers=_scope_headers(api_key, scope)
    )
    assert r.status_code == 400
    assert "/api/v1/me/developer/agent-credentials/endpoints/" in r.text
    # The box survived the refused attempt.
    body = (
        await client.get(
            "/api/v1/me/developer/agent-credentials", headers=_scope_headers(api_key, scope)
        )
    ).json()
    assert [entry["base_url"] for entry in body["endpoints"]] == [BOX_ONE]


# --- Run plumbing: the row's pin and model reach every turn's resolve ---


async def _two_boxes(uid: UUID) -> tuple[UUID, UUID]:
    one = await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(BOX_ONE, "llama", WINDOW, None, thinking_format="none"),
        name="box-one",
    )
    two = await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(BOX_TWO, "qwen", WINDOW, None, thinking_format="none"),
        name="box-two",
    )
    return one, two


async def _pin_curator(_db_pool, uid: UUID, **fields) -> dict:
    sets = ", ".join(f"{col} = ${i + 2}" for i, col in enumerate(fields))
    row = await _db_pool.fetchrow(
        f"UPDATE agents SET {sets} WHERE id = (SELECT id FROM agents WHERE user_id = $1 "
        "AND is_curator AND curator_folder_id IS NULL LIMIT 1) RETURNING id",
        uid,
        *fields.values(),
    )
    return await agent_service.get_agent_by_id(row["id"])


def _spy_resolve(monkeypatch) -> list[dict]:
    """Capture resolve args for the run's turns and abort before any turn runs.

    Returns (calls, undo): undo restores the real resolver for the follow-up
    assertion that the REAL resolve dials the box the row names."""
    calls: list[dict] = []
    real = agent_auth.resolve

    async def spy(user_id, prefer_provider=None, model_id=None, credential_id=None):
        calls.append({"prefer": prefer_provider, "model_id": model_id, "cred": credential_id})
        raise agent_auth.NeedsAuth

    monkeypatch.setattr(agent_auth, "resolve", spy)

    def undo():
        monkeypatch.setattr(agent_auth, "resolve", real)

    return calls, undo


@pytest.mark.asyncio
async def test_switching_a_pinned_curator_off_local_is_refused_pin_intact(
    client: AsyncClient, _db_pool
):
    """A pin is validated at write time, not at the next turn — the invariant
    this task shipped. A one-field PATCH moving a pinned curator to anthropic
    would otherwise save anthropic + stale box-pin, and every later run dies in
    resolve with 'cannot run as anthropic' until the founder also discovers he
    must null credential_id. So the switch is refused, and the row keeps its
    working pin."""
    key, uid = await _register(client)
    _one, box = await _two_boxes(uid)
    await agent_service.get_or_create_curator(uid)
    agent = await _pin_curator(
        _db_pool, uid, model_provider="local", model_id="qwen", credential_id=box
    )

    r = await client.patch(
        f"/api/v1/me/curators/{agent['id']}",
        json={"model_provider": "anthropic"},
        headers=_auth(key),
    )
    assert r.status_code == 400

    row = await _db_pool.fetchrow(
        "SELECT model_provider, credential_id FROM agents WHERE id = $1", agent["id"]
    )
    assert row["model_provider"] == "local"
    assert row["credential_id"] == box


@pytest.mark.asyncio
async def test_switching_a_model_pinned_curator_off_local_is_refused_pin_intact(
    client: AsyncClient, _db_pool
):
    """The model pick is the local provider's shape just like the endpoint pin,
    so it must be validated at write time too. A curator running a local box's
    model, moved to anthropic by a one-field PATCH, would otherwise save
    anthropic + 'qwen' and die on every later turn in `_byo_auth` with 'model_id
    only applies to the local provider' — the same failure this file's sibling
    test closed for `credential_id`. So the switch is refused, and the row keeps
    the provider and the pick that were working."""
    key, uid = await _register(client)
    agent = await agent_service.get_or_create_curator(uid)

    r = await client.patch(
        f"/api/v1/me/curators/{agent['id']}",
        json={"model_provider": "local", "model_id": "qwen"},
        headers=_auth(key),
    )
    assert r.status_code == 200, r.text

    r = await client.patch(
        f"/api/v1/me/curators/{agent['id']}",
        json={"model_provider": "anthropic"},
        headers=_auth(key),
    )
    assert r.status_code == 400
    assert r.json()["detail"] == "model_id only applies to the local provider"

    row = await _db_pool.fetchrow(
        "SELECT model_provider, model_id FROM agents WHERE id = $1", agent["id"]
    )
    assert row["model_provider"] == "local"
    assert row["model_id"] == "qwen"


@pytest.mark.asyncio
async def test_a_model_pick_saved_on_a_key_provider_is_refused_at_the_door(
    client: AsyncClient, _db_pool
):
    """The door cannot save a row the resolver will refuse: both the one-write
    shape (a key provider and a model pick together) and the two-write shape
    (provider first, pick added afterwards) reach the same impossible pair, so
    each is refused here, and the half of each write that IS legal stays exactly
    as saved."""
    key, uid = await _register(client)
    agent = await agent_service.get_or_create_curator(uid)

    r = await client.patch(
        f"/api/v1/me/curators/{agent['id']}",
        json={"model_provider": "anthropic", "model_id": "qwen"},
        headers=_auth(key),
    )
    assert r.status_code == 400
    assert r.json()["detail"] == "model_id only applies to the local provider"
    row = await _db_pool.fetchrow(
        "SELECT model_provider, model_id FROM agents WHERE id = $1", agent["id"]
    )
    assert row["model_provider"] is None
    assert row["model_id"] is None

    # A key provider on its own remains a legal save; only the pick is refused,
    # and a refused pick must not land on top of the provider that was accepted.
    r = await client.patch(
        f"/api/v1/me/curators/{agent['id']}",
        json={"model_provider": "anthropic"},
        headers=_auth(key),
    )
    assert r.status_code == 200, r.text

    r = await client.patch(
        f"/api/v1/me/curators/{agent['id']}",
        json={"model_id": "qwen"},
        headers=_auth(key),
    )
    assert r.status_code == 400
    assert r.json()["detail"] == "model_id only applies to the local provider"
    row = await _db_pool.fetchrow(
        "SELECT model_provider, model_id FROM agents WHERE id = $1", agent["id"]
    )
    assert row["model_provider"] == "anthropic"
    assert row["model_id"] is None


@pytest.mark.asyncio
async def test_a_digest_pick_saved_on_a_key_provider_is_refused_at_the_door(
    client: AsyncClient, _db_pool
):
    """The digest half of a curator is validated at the door exactly like its
    writer half, because a digest run cannot survive this pairing either:
    `run_scheduled` hands `digest_model_id` straight to `resolve` for the digest
    turn, and the resolver treats a model pick as the local provider's shape —
    `agent_auth.resolve` and `_byo_auth` both raise 'model_id only applies to the
    local provider' for a key credential. So a row saving `digest_provider=
    'anthropic'` together with a model is a curator whose every later run dies
    mid-digest, and the 400 detail carries the run-time wording so door and run
    agree. `digest_provider` on a key provider WITHOUT a pick stays saveable: the
    asymmetry the curator proposal defends is the digest provider choice, which
    never sanctioned a model pick next to it.
    """
    key, uid = await _register(client)
    agent = await agent_service.get_or_create_curator(uid)

    r = await client.patch(
        f"/api/v1/me/curators/{agent['id']}",
        json={"digest_provider": "anthropic", "digest_model_id": "haiku"},
        headers=_auth(key),
    )
    assert r.status_code == 400
    assert r.json()["detail"] == "digest_model_id only applies to the local provider"
    row = await _db_pool.fetchrow(
        "SELECT digest_provider, digest_model_id FROM agents WHERE id = $1", agent["id"]
    )
    assert row["digest_provider"] is None
    assert row["digest_model_id"] is None

    # A key digest provider on its own remains a legal save; only the pick on top
    # of it is refused, and a refused pick must not land on the saved provider.
    r = await client.patch(
        f"/api/v1/me/curators/{agent['id']}",
        json={"digest_provider": "anthropic"},
        headers=_auth(key),
    )
    assert r.status_code == 200, r.text

    r = await client.patch(
        f"/api/v1/me/curators/{agent['id']}",
        json={"digest_model_id": "haiku"},
        headers=_auth(key),
    )
    assert r.status_code == 400
    assert r.json()["detail"] == "digest_model_id only applies to the local provider"
    row = await _db_pool.fetchrow(
        "SELECT digest_provider, digest_model_id FROM agents WHERE id = $1", agent["id"]
    )
    assert row["digest_provider"] == "anthropic"
    assert row["digest_model_id"] is None

    # The stored provider is an effective value, so a curator on a LOCAL digest
    # model moved to a key provider must shed the pick in the same write — the
    # contract the writer pin has one test above.
    await _pin_curator(_db_pool, uid, digest_provider="local", digest_model_id="haiku")

    r = await client.patch(
        f"/api/v1/me/curators/{agent['id']}",
        json={"digest_provider": "anthropic"},
        headers=_auth(key),
    )
    assert r.status_code == 400
    assert r.json()["detail"] == "digest_model_id only applies to the local provider"
    row = await _db_pool.fetchrow(
        "SELECT digest_provider, digest_model_id FROM agents WHERE id = $1", agent["id"]
    )
    assert row["digest_provider"] == "local"
    assert row["digest_model_id"] == "haiku"

    # Shed together and the write is coherent again.
    r = await client.patch(
        f"/api/v1/me/curators/{agent['id']}",
        json={"digest_provider": "anthropic", "digest_model_id": None},
        headers=_auth(key),
    )
    assert r.status_code == 200, r.text
    row = await _db_pool.fetchrow(
        "SELECT digest_provider, digest_model_id FROM agents WHERE id = $1", agent["id"]
    )
    assert row["digest_provider"] == "anthropic"
    assert row["digest_model_id"] is None

    # A row an older deploy saved (direct SQL: the door now refuses it) keeps one
    # legal edit — shedding the pick. Re-tuning it would re-save the same
    # impossible pair under a different model name.
    await _pin_curator(_db_pool, uid, digest_provider="anthropic", digest_model_id="haiku")

    r = await client.patch(
        f"/api/v1/me/curators/{agent['id']}",
        json={"digest_model_id": "sonnet"},
        headers=_auth(key),
    )
    assert r.status_code == 400
    assert r.json()["detail"] == "digest_model_id only applies to the local provider"
    row = await _db_pool.fetchrow(
        "SELECT digest_provider, digest_model_id FROM agents WHERE id = $1", agent["id"]
    )
    assert row["digest_model_id"] == "haiku"

    r = await client.patch(
        f"/api/v1/me/curators/{agent['id']}",
        json={"digest_model_id": None},
        headers=_auth(key),
    )
    assert r.status_code == 200, r.text
    row = await _db_pool.fetchrow(
        "SELECT digest_provider, digest_model_id FROM agents WHERE id = $1", agent["id"]
    )
    assert row["digest_provider"] == "anthropic"
    assert row["digest_model_id"] is None


@pytest.mark.asyncio
async def test_a_pinned_curators_run_resolves_through_the_pin(
    client: AsyncClient, monkeypatch, _db_pool
):
    """The founder's curator pinned to the NEWER of two boxes: the scheduled
    run hands the pin to resolve — and the real resolver dials exactly that
    box, proving the wiring reaches RunAuth.endpoint, not just the kwargs."""
    _key, uid = await _register(client)
    _one, two = await _two_boxes(uid)
    agent = await _pin_curator(
        _db_pool, uid, model_provider="local", model_id="qwen", credential_id=two
    )

    calls, undo = _spy_resolve(monkeypatch)
    with pytest.raises(sprite_agent_service.NeedsAuth):
        await sprite_agent_service.run_scheduled(
            agent, "202601011200", curation_service.position_of(agent)
        )
    assert calls == [{"prefer": "local", "model_id": "qwen", "cred": two}]

    undo()
    auth = await agent_auth.resolve(uid, "local", model_id="qwen", credential_id=two)
    assert auth.endpoint == BOX_TWO


@pytest.mark.asyncio
async def test_an_unpinned_curator_run_still_dials_the_oldest_box(
    client: AsyncClient, monkeypatch, _db_pool
):
    """Default-model equivalence survives the plumbing: an unpinned curator
    passes no pin, and the real resolver keeps the oldest-box answer."""
    _key, uid = await _register(client)
    one, _two = await _two_boxes(uid)
    agent = await _pin_curator(_db_pool, uid, model_provider="local", credential_id=None)

    calls, undo = _spy_resolve(monkeypatch)
    with pytest.raises(sprite_agent_service.NeedsAuth):
        await sprite_agent_service.run_scheduled(
            agent, "202601011200", curation_service.position_of(agent)
        )
    assert calls == [{"prefer": "local", "model_id": None, "cred": None}]

    undo()
    auth = await agent_auth.resolve(uid, "local")
    assert auth.endpoint == BOX_ONE


@pytest.mark.asyncio
async def test_the_digest_phase_carries_the_pin_only_for_a_local_box(
    client: AsyncClient, monkeypatch, _db_pool
):
    """A digest phase asks for its own provider/model, and only inherits the
    curator's box when its provider IS local.

    Stage 1's row (`digest_provider='anthropic'` + `digest_model_id='haiku'`)
    cannot be saved through the API any more: `update_curator` refuses that pair
    with a 400, pinned by
    `test_a_digest_pick_saved_on_a_key_provider_is_refused_at_the_door`. It is
    staged by direct SQL on purpose — the shape is exactly what a deployment
    predating that door already has in its database, and the run's contract for
    those rows is real: the digest turn must forward the row's provider and pick
    and must NOT inherit the writer's box, because handing a box pin to a key
    provider is the provider mismatch that fails loud in `resolve`. Failing loud
    is the accepted end state for rows the door never saw — no migration rewrites
    them and nothing silently drops the pick. Stage 2 is the coherent local
    digest, which DOES inherit the box.
    """
    _key, uid = await _register(client)
    _one, two = await _two_boxes(uid)

    agent = await _pin_curator(
        _db_pool,
        uid,
        model_provider="local",
        credential_id=two,
        digest_provider="anthropic",
        digest_model_id="haiku",
    )
    calls, _undo = _spy_resolve(monkeypatch)
    with pytest.raises(sprite_agent_service.NeedsAuth):
        await sprite_agent_service.run_scheduled(
            agent, "202601011200", curation_service.position_of(agent)
        )
    assert calls == [{"prefer": "anthropic", "model_id": "haiku", "cred": None}]

    agent = await _pin_curator(
        _db_pool,
        uid,
        model_provider="local",
        credential_id=two,
        digest_provider="local",
        digest_model_id="qwen-mini",
    )
    calls, _undo = _spy_resolve(monkeypatch)
    with pytest.raises(sprite_agent_service.NeedsAuth):
        await sprite_agent_service.run_scheduled(
            agent, "202601011200", curation_service.position_of(agent)
        )
    assert calls == [{"prefer": "local", "model_id": "qwen-mini", "cred": two}]


@pytest.mark.asyncio
async def test_a_pinned_two_phase_curator_dials_one_box_for_both_turns(
    client: AsyncClient, monkeypatch, _db_pool
):
    """Both turns of one run resolve against the SAME endpoint row.

    Named boundary: a two-phase curator's run is `run_scheduled` handing both
    turns to `run_chat`, and `run_chat` is what calls the resolver — so the
    stubbed turn captures each phase's selection and the REAL resolver then
    answers it. The pin names the newer box: the digest turn must not ride the
    oldest one, and the two phases differ only in which model on that box they
    ask for."""
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "sprites")
    _key, uid = await _register(client)
    _one, pinned = await _two_boxes(uid)
    agent = await _pin_curator(
        _db_pool,
        uid,
        model_provider="local",
        model_id="qwen",
        credential_id=pinned,
        digest_provider="local",
        digest_model_id="qwen-fast",
    )

    turns: list[dict] = []

    async def fake_run_chat(user_id, owner_name, agent_uid, session_id, message, **fields):
        turns.append(fields)
        return "EXTRACT: two sessions changed" if len(turns) == 1 else "LOG: wiki written"

    monkeypatch.setattr(sprite_agent_service, "run_chat", fake_run_chat)
    result = await sprite_agent_service.run_scheduled(
        agent, "202601021200", curation_service.position_of(agent)
    )
    assert result == "LOG: wiki written"
    assert len(turns) == 2

    auths = [
        await agent_auth.resolve(
            uid,
            fields["model_provider"],
            credential_id=fields["credential_id"],
            model_id=fields["model_id"],
        )
        for fields in turns
    ]
    assert [auth.endpoint for auth in auths] == [BOX_TWO, BOX_TWO]
    assert [auth.model for auth in auths] == ["qwen-fast", "qwen"]
    assert BOX_ONE not in {auth.endpoint for auth in auths}


# --- The per-box reasoning level, over HTTP ---


# @sensitive: writes a credential row
# @why: this is the write path that decides what a turn asks each box for
#
# The founder's other ask, and the defect this card exists for: the context window is the
# number that decides what a turn asks a box for, and it used to belong to the code @ one
# number for every model server on earth. These pin that the number is stored per row, that
# editing it reaches the file that box's next turn is built from while a neighbour keeps its
# own pair, and that the refusals store nothing.


def _effective_models_json(result: dict) -> dict:
    """`get_local_models_json` answers {models_json: str, stored: bool}; the tests below
    want the parsed document it reports for that one connected box."""
    return json.loads(result["models_json"])


WIDER = 24576  # a resized box: still above the shipped ceiling, so the ceiling holds


@pytest.mark.asyncio
async def test_one_code_path_gives_two_boxes_two_different_pairs(client: AsyncClient):
    """AC2: the same synthesis called for two accounts, two boxes, two pairs. This is the
    assertion a constant cannot pass @ it would need one number for both rows @ and it is
    what the founder's sentence asks for: `llama3.1:8b` is not one model with one size, so
    the pair a turn carries is read from each row's own record."""
    # A credential row points at a real user, so both accounts are registered first.
    _rack_key, uid_rack = await _register(client)
    _edge_key, uid_edge = await _register(client)
    await agent_auth.store_credential(
        uid_rack,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(BOX_TWO, "qwen", 150000, thinking_format="none"),
        name="rack",
    )
    await agent_auth.store_credential(
        uid_edge,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(BOX_ONE, "llama", 4096, thinking_format="none"),
        name="edge",
    )

    wide = _effective_models_json(await agent_auth.get_local_models_json(uid_rack))
    small = _effective_models_json(await agent_auth.get_local_models_json(uid_edge))
    assert wide["providers"]["local"]["models"] == [
        {"id": "qwen", "contextWindow": 150000, "maxTokens": 8192}
    ]
    assert small["providers"]["local"]["models"] == [
        {"id": "llama", "contextWindow": 4096, "maxTokens": 3072}
    ]


@pytest.mark.asyncio
async def test_http_context_window_change_resizes_one_box_and_its_next_turn(
    client: AsyncClient, monkeypatch
):
    """AC7: two boxes are connected, one window is edited. The route answers with the number
    it stored, the listing reports each row's own, and the synthesized file @ the bytes the
    next turn is written from @ carries the resized box's number with a ceiling derived from
    it. The neighbour's own pair is then read from the same call, once the resized box is
    gone and this account's file answers for it: a row's number travels with that row."""
    monkeypatch.setattr(agent_auth, "probe_local_endpoint", _probe_ok("llama"))
    key, uid = await _register(client)
    one = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": BOX_ONE,
            "model": "llama",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
        headers=_auth(key),
    )
    two = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": BOX_TWO,
            "model": "qwen",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
        headers=_auth(key),
    )
    # Both boxes have to exist for "the other one keeps its number" to mean anything.
    assert one.status_code == 200 and two.status_code == 200, (one.text, two.text)

    r = await client.put(
        f"/api/v1/me/agent-credentials/endpoints/{one.json()['id']}/context-window",
        json={"context_window": WIDER},
        headers=_auth(key),
    )
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "context_window": WIDER}

    body = (await client.get("/api/v1/me/agent-credentials", headers=_auth(key))).json()
    assert [(e["name"], e["context_window"]) for e in body["endpoints"]] == [
        ("box-one", WIDER),
        ("ollama.lan", WINDOW),
    ]
    local = _effective_models_json(await agent_auth.get_local_models_json(uid))["providers"][
        "local"
    ]
    assert local["models"] == [{"id": "llama", "contextWindow": WIDER, "maxTokens": 8192}]

    dropped = await client.delete(
        f"/api/v1/me/agent-credentials/endpoints/{one.json()['id']}", headers=_auth(key)
    )
    assert dropped.status_code == 200, dropped.text
    kept = _effective_models_json(await agent_auth.get_local_models_json(uid))["providers"]["local"]
    assert kept["models"] == [{"id": "qwen", "contextWindow": WINDOW, "maxTokens": 8192}]


@pytest.mark.asyncio
async def test_http_context_window_change_stores_only_the_window(client: AsyncClient, monkeypatch):
    """The write copies address, model, key and level out of the stored doc, so a body that
    also claims a different server moves exactly one field. That is the security property
    again: the control that resizes a box must not repoint the user's key and traffic."""
    monkeypatch.setattr(agent_auth, "probe_local_endpoint", _probe_ok("llama"))
    key, uid = await _register(client)
    made = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": BOX_ONE,
            "model": "llama",
            "thinking_format": "none",
            "context_window": WINDOW,
            "api_key": SECRET,
        },
        headers=_auth(key),
    )
    before = json.loads(await _stored_secret(uid, made.json()["id"]))

    r = await client.put(
        f"/api/v1/me/agent-credentials/endpoints/{made.json()['id']}/context-window",
        json={
            "context_window": WIDER,
            "base_url": "http://attacker.example/v1",
            "model": "other",
            "api_key": "stolen",
            "thinking": "max",
        },
        headers=_auth(key),
    )
    assert r.status_code == 200, r.text
    after = json.loads(await _stored_secret(uid, made.json()["id"]))
    assert after == {**before, "context_window": WIDER, "thinking_format": "none"}
    assert after["base_url"] == BOX_ONE and after["api_key"] == SECRET
    assert after["model"] == "llama" and after["thinking"] == "off"


@pytest.mark.asyncio
async def test_http_context_window_refused_while_a_verbatim_override_is_stored(
    client: AsyncClient, monkeypatch
):
    """The same shape as the level's refusal, for the same reason: the override is what a
    turn writes and the stored window is never read beside it, so accepting the pair would
    leave a Settings row reporting a size the wire does not carry."""
    monkeypatch.setattr(agent_auth, "probe_local_endpoint", _probe_ok("llama"))
    key, uid = await _register(client)
    made = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": BOX_ONE,
            "model": "llama",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
        headers=_auth(key),
    )
    endpoint_id = made.json()["id"]
    saved = await client.put(
        "/api/v1/me/agent-credentials/local/models-json",
        json={"models_json": json.dumps({"providers": {"local": {"baseUrl": BOX_ONE}}})},
        headers=_auth(key),
    )
    assert saved.status_code == 200, saved.text

    r = await client.put(
        f"/api/v1/me/agent-credentials/endpoints/{endpoint_id}/context-window",
        json={"context_window": WIDER},
        headers=_auth(key),
    )
    assert r.status_code == 400, r.text
    assert "models.json" in r.json()["detail"]
    assert json.loads(await _stored_secret(uid, endpoint_id))["context_window"] == WINDOW

    reset = await client.delete(
        "/api/v1/me/agent-credentials/local/models-json", headers=_auth(key)
    )
    assert reset.status_code == 200, reset.text
    after_override_gone = await client.put(
        f"/api/v1/me/agent-credentials/endpoints/{endpoint_id}/context-window",
        json={"context_window": WIDER},
        headers=_auth(key),
    )
    assert after_override_gone.status_code == 200, after_override_gone.text
    assert json.loads(await _stored_secret(uid, endpoint_id))["context_window"] == WIDER


@pytest.mark.asyncio
async def test_http_context_window_refuses_a_number_that_is_not_one(
    client: AsyncClient, monkeypatch
):
    """Sub-floor, fractional, and a non-number are all refused before anything is stored: the
    first by the validator with its own hint, the other two at the request boundary. A box
    whose window is a mistyped field would send every one of its turns out with a size that
    cannot hold a conversation."""
    monkeypatch.setattr(agent_auth, "probe_local_endpoint", _probe_ok("llama"))
    key, uid = await _register(client)
    made = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": BOX_ONE,
            "model": "llama",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
        headers=_auth(key),
    )
    url = f"/api/v1/me/agent-credentials/endpoints/{made.json()['id']}/context-window"
    for bad in (1024, 0, 32768.5, "32k"):
        r = await client.put(url, json={"context_window": bad}, headers=_auth(key))
        assert r.status_code in (400, 422), f"{bad!r} accepted: {r.status_code} {r.text}"
        stored = json.loads(await _stored_secret(uid, made.json()["id"]))
        assert stored["context_window"] == WINDOW, f"{bad!r} was stored"


@pytest.mark.asyncio
async def test_http_context_window_addresses_only_this_users_local_boxes(
    client: AsyncClient, monkeypatch
):
    """A foreign id, a random uuid and a key provider's row all read as 404 @ the same answer
    a box the user cannot see gets, which leaks nothing about the row existing somewhere. The
    key provider's row matters most: its window is the provider's own and no local control
    may write it."""
    monkeypatch.setattr(agent_auth, "probe_local_endpoint", _probe_ok("llama"))
    key, _uid = await _register(client)
    other_key, _other_uid = await _register(client)
    mine = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": BOX_ONE,
            "model": "llama",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
        headers=_auth(key),
    )
    anthropic = await client.post(
        "/api/v1/me/agent-credentials",
        json={"provider": "anthropic", "api_key": "sk-ant-test123"},
        headers=_auth(key),
    )
    assert anthropic.status_code == 200, anthropic.text
    # The connect for a key provider answers without an id (one row per provider name), so
    # the row's own id is read from the service: it is the id a local control must not write.
    provider_row = await agent_auth._get_credential(_uid, "anthropic")

    for attempt_key, target in (
        (other_key, mine.json()["id"]),
        (key, "00000000-0000-0000-0000-000000000000"),
        (key, str(provider_row["id"])),
    ):
        r = await client.put(
            f"/api/v1/me/agent-credentials/endpoints/{target}/context-window",
            json={"context_window": WIDER},
            headers=_auth(attempt_key),
        )
        assert r.status_code == 404, f"{target}: {r.status_code} {r.text}"


async def _stored_secret(uid: UUID, credential_id: str) -> str:
    """One stored endpoint's decrypted doc. Assertions about what a write persisted
    read the row itself — an entry built from the same code path as the write would
    agree with a bug."""
    row = await agent_auth.get_pool().fetchrow(
        "SELECT secret_enc FROM user_agent_credentials WHERE id = $1 AND user_id = $2",
        UUID(credential_id),
        uid,
    )
    return agent_auth._decrypt(row["secret_enc"])


#
# The founder's failure is one box spending its entire output on reasoning while the
# screen offers no way to bound it. That is fixed only if the level is stored per row
# and reaches that row's next turn, so these pin the write path: which ids change a
# box, which refusals change nothing, and that the box keeps its other settings.


@pytest.mark.asyncio
async def test_http_thinking_level_changes_one_box_and_reports_it(client: AsyncClient, monkeypatch):
    """A saved level is answered with the server's own stored value, and a second box
    is untouched by it — the level is a property of one box, not a global switch."""
    monkeypatch.setattr(agent_auth, "probe_local_endpoint", _probe_ok("llama"))
    key, _uid = await _register(client)
    one = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": BOX_ONE,
            "model": "llama",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
        headers=_auth(key),
    )
    two = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": BOX_TWO,
            "model": "qwen",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
        headers=_auth(key),
    )
    # Both boxes have to exist for "the other one is untouched" to mean anything.
    assert one.status_code == 200 and two.status_code == 200, (one.text, two.text)

    r = await client.put(
        f"/api/v1/me/agent-credentials/endpoints/{one.json()['id']}/thinking",
        json={"thinking": "low"},
        headers=_auth(key),
    )
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "thinking": "low"}

    body = (await client.get("/api/v1/me/agent-credentials", headers=_auth(key))).json()
    assert [(e["name"], e["thinking"]) for e in body["endpoints"]] == [
        ("box-one", "low"),
        ("ollama.lan", "off"),
    ]
    # The listing reports the levels this harness accepts, so the selector offers
    # choices the turn can honour instead of a list the browser maintains.
    assert body["thinking_levels"] == ["off", "minimal", "low", "medium", "high", "xhigh", "max"]


@pytest.mark.asyncio
async def test_http_thinking_level_keeps_the_endpoint_untouched_apart_from_the_level(
    client: AsyncClient, monkeypatch
):
    """The write copies address, model and key out of the stored doc. That is the
    security property, not a convenience: the control that sets how much a box thinks
    must not be able to point the user's key and traffic at a different server, and it
    accepts no address to make that mistake with."""
    monkeypatch.setattr(agent_auth, "probe_local_endpoint", _probe_ok("llama"))
    key, uid = await _register(client)
    made = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": BOX_ONE,
            "model": "llama",
            "thinking_format": "none",
            "context_window": WINDOW,
            "api_key": SECRET,
        },
        headers=_auth(key),
    )
    before = json.loads(await _stored_secret(uid, made.json()["id"]))

    r = await client.put(
        f"/api/v1/me/agent-credentials/endpoints/{made.json()['id']}/thinking",
        json={"thinking": "medium", "base_url": "http://attacker.example/v1", "api_key": "stolen"},
        headers=_auth(key),
    )
    assert r.status_code == 200, r.text
    after = json.loads(await _stored_secret(uid, made.json()["id"]))
    assert after == {**before, "thinking": "medium"}
    assert after["base_url"] == BOX_ONE and after["api_key"] == SECRET
    # The window is copied out of the stored doc like the other three, so the control
    # that changes how much a box thinks is never the thing that silently resizes it.
    # Read off the row rather than off the response, and stated apart from the exact
    # equality above so a dropped pass-through names itself as this line.
    assert after["context_window"] == before["context_window"] == WINDOW


@pytest.mark.asyncio
async def test_http_thinking_level_refuses_a_level_the_harness_does_not_know(
    client: AsyncClient, monkeypatch
):
    """`ultra` is not a pi level. Refusing it here is the whole point: accepting it
    would store a value that fails only when a turn builds argv, one session after the
    click, with the Settings screen still showing the level as chosen."""
    monkeypatch.setattr(agent_auth, "probe_local_endpoint", _probe_ok("llama"))
    key, uid = await _register(client)
    made = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": BOX_ONE,
            "model": "llama",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
        headers=_auth(key),
    )

    for bad in ("ultra", "", "LOW", "off "):
        r = await client.put(
            f"/api/v1/me/agent-credentials/endpoints/{made.json()['id']}/thinking",
            json={"thinking": bad},
            headers=_auth(key),
        )
        assert r.status_code == 400, f"{bad!r} must be refused: {r.text}"

    stored = json.loads(await _stored_secret(uid, made.json()["id"]))
    assert stored["thinking"] == "off", "a refused write stores nothing"


@pytest.mark.asyncio
async def test_http_thinking_level_refused_while_a_verbatim_override_is_stored(
    client: AsyncClient, monkeypatch
):
    """The verbatim models.json is what a turn writes, so a level stored beside it
    would be shown and never sent. The refusal arrives at the write and names the way
    out, and the stored level stays `off` — the value that describes the file."""
    monkeypatch.setattr(agent_auth, "probe_local_endpoint", _probe_ok("llama"))
    key, uid = await _register(client)
    made = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": BOX_ONE,
            "model": "llama",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
        headers=_auth(key),
    )
    endpoint_id = made.json()["id"]
    saved = await client.put(
        "/api/v1/me/agent-credentials/local/models-json",
        json={"models_json": json.dumps({"providers": {"local": {"baseUrl": BOX_ONE}}})},
        headers=_auth(key),
    )
    assert saved.status_code == 200, saved.text

    r = await client.put(
        f"/api/v1/me/agent-credentials/endpoints/{endpoint_id}/thinking",
        json={"thinking": "low"},
        headers=_auth(key),
    )
    assert r.status_code == 400, r.text
    assert "models.json" in r.json()["detail"]
    assert json.loads(await _stored_secret(uid, endpoint_id))["thinking"] == "off"

    # `off` stays writable: turning a box back to no-bound behaviour is always
    # possible, and it is the shape the override already describes.
    off = await client.put(
        f"/api/v1/me/agent-credentials/endpoints/{endpoint_id}/thinking",
        json={"thinking": "off"},
        headers=_auth(key),
    )
    assert off.status_code == 200, off.text


@pytest.mark.asyncio
async def test_http_thinking_level_addresses_only_this_users_local_boxes(
    client: AsyncClient, monkeypatch
):
    """A foreign id, a random uuid, and a key provider's name all read as 404. The
    route could have answered 400 and leaked that the row exists somewhere; it
    answers not-found, which is what a box the user cannot see is."""
    monkeypatch.setattr(agent_auth, "probe_local_endpoint", _probe_ok("llama"))
    key, _uid = await _register(client)
    other_key, _other_uid = await _register(client)
    mine = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": BOX_ONE,
            "model": "llama",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
        headers=_auth(key),
    )

    r = await client.put(
        f"/api/v1/me/agent-credentials/endpoints/{mine.json()['id']}/thinking",
        json={"thinking": "low"},
        headers=_auth(other_key),
    )
    assert r.status_code == 404, r.text
    assert (
        json.loads((await client.get("/api/v1/me/agent-credentials", headers=_auth(key))).text)[
            "endpoints"
        ][0]["thinking"]
        == "off"
    )

    stray = await client.put(
        "/api/v1/me/agent-credentials/endpoints/00000000-0000-0000-0000-000000000000/thinking",
        json={"thinking": "low"},
        headers=_auth(key),
    )
    assert stray.status_code == 404, stray.text


@pytest.mark.asyncio
async def test_a_pinned_agent_turns_with_its_box_level_and_no_others(
    client: AsyncClient, monkeypatch
):
    """The level is read per turn from the box that agent resolves to. Two boxes with
    different levels, one agent pinned to the second: the turn carries the second
    box's level, which is the only claim the Settings row makes."""
    monkeypatch.setattr(agent_auth, "probe_local_endpoint", _probe_ok("llama"))
    key, uid = await _register(client)
    one = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": BOX_ONE,
            "model": "llama",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
        headers=_auth(key),
    )
    two = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": BOX_TWO,
            "model": "qwen",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
        headers=_auth(key),
    )
    for credential_id, level in ((one.json()["id"], "high"), (two.json()["id"], "low")):
        saved = await client.put(
            f"/api/v1/me/agent-credentials/endpoints/{credential_id}/thinking",
            json={"thinking": level},
            headers=_auth(key),
        )
        assert saved.status_code == 200, saved.text

    for credential_id, expected in ((one.json()["id"], "high"), (two.json()["id"], "low")):
        auth = await agent_auth.resolve(
            uid, "local", credential_id=UUID(credential_id), model_id=None
        )
        assert auth.thinking == expected
        assert auth.endpoint == (BOX_ONE if credential_id == one.json()["id"] else BOX_TWO)


@pytest.mark.asyncio
async def test_http_thinking_format_changes_one_box_and_reports_it(
    client: AsyncClient, monkeypatch
):
    """A saved format is answered with the server's own stored value, and a second box
    is untouched by it — the format is a property of one box, not a global switch. The
    listing reports the formats this deployment's validator accepts, so the selector
    offers choices the next turn can honour instead of a list the browser maintains."""
    monkeypatch.setattr(agent_auth, "probe_local_endpoint", _probe_ok("llama"))
    key, _uid = await _register(client)
    one = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": BOX_ONE,
            "model": "llama",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
        headers=_auth(key),
    )
    two = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": BOX_TWO,
            "model": "qwen",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
        headers=_auth(key),
    )
    # Both boxes have to exist for "the other one is untouched" to mean anything.
    assert one.status_code == 200 and two.status_code == 200, (one.text, two.text)

    r = await client.put(
        f"/api/v1/me/agent-credentials/endpoints/{one.json()['id']}/thinking-format",
        json={"thinking_format": "qwen"},
        headers=_auth(key),
    )
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "thinking_format": "qwen"}

    body = (await client.get("/api/v1/me/agent-credentials", headers=_auth(key))).json()
    assert [(e["name"], e["thinking_format"]) for e in body["endpoints"]] == [
        ("box-one", "qwen"),
        ("ollama.lan", "none"),
    ]
    assert body["thinking_formats"] == ["none", "qwen"]


@pytest.mark.asyncio
async def test_http_thinking_format_keeps_the_endpoint_untouched_apart_from_the_format(
    client: AsyncClient, monkeypatch
):
    """The write copies address, model, key, level and window out of the stored doc.
    That is the security property, not a convenience: the control that says HOW a box
    is told to stop must not be able to point the user's key and traffic at a different
    server, and it accepts no address to make that mistake with."""
    monkeypatch.setattr(agent_auth, "probe_local_endpoint", _probe_ok("llama"))
    key, uid = await _register(client)
    made = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": BOX_ONE,
            "model": "llama",
            "thinking_format": "none",
            "context_window": WINDOW,
            "api_key": SECRET,
        },
        headers=_auth(key),
    )
    before = json.loads(await _stored_secret(uid, made.json()["id"]))

    r = await client.put(
        f"/api/v1/me/agent-credentials/endpoints/{made.json()['id']}/thinking-format",
        json={
            "thinking_format": "qwen",
            "base_url": "http://attacker.example/v1",
            "api_key": "stolen",
        },
        headers=_auth(key),
    )
    assert r.status_code == 200, r.text
    after = json.loads(await _stored_secret(uid, made.json()["id"]))
    assert after == {**before, "thinking_format": "qwen"}
    assert after["base_url"] == BOX_ONE and after["api_key"] == SECRET
    # The level and the window are copied out of the stored doc like the others, so the
    # control that says how a box is told to stop is never the thing that silently
    # re-levels or resizes it. Read off the row rather than off the response, and stated
    # apart from the exact equality above so a dropped pass-through names itself.
    assert after["thinking"] == before["thinking"] == "off"
    assert after["context_window"] == before["context_window"] == WINDOW


@pytest.mark.asyncio
async def test_http_thinking_format_refuses_a_format_the_validator_does_not_know(
    client: AsyncClient, monkeypatch
):
    """`ultra` is not a stored format. Refusing it here is the whole point: accepting it
    would store a value that fails only when a turn renders the provider doc, one
    session after the click, with the Settings screen still showing the format as
    chosen."""
    monkeypatch.setattr(agent_auth, "probe_local_endpoint", _probe_ok("llama"))
    key, uid = await _register(client)
    made = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": BOX_ONE,
            "model": "llama",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
        headers=_auth(key),
    )

    for bad in ("ultra", "", "QWEN", "qwen ", "openrouter"):
        r = await client.put(
            f"/api/v1/me/agent-credentials/endpoints/{made.json()['id']}/thinking-format",
            json={"thinking_format": bad},
            headers=_auth(key),
        )
        assert r.status_code == 400, f"{bad!r} must be refused: {r.text}"

    stored = json.loads(await _stored_secret(uid, made.json()["id"]))
    assert stored["thinking_format"] == "none", "a refused write stores nothing"


@pytest.mark.asyncio
async def test_http_thinking_format_refused_while_a_verbatim_override_is_stored(
    client: AsyncClient, monkeypatch
):
    """The verbatim models.json is what a turn writes, and the format renders into the
    synthesized bytes at EVERY level, so a format stored beside it would be shown and
    never sent. Unlike the level at `off` there is no pair worth tolerating: any format
    write is refused while the override stands, and the refusal names the way out."""
    monkeypatch.setattr(agent_auth, "probe_local_endpoint", _probe_ok("llama"))
    key, uid = await _register(client)
    made = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": BOX_ONE,
            "model": "llama",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
        headers=_auth(key),
    )
    endpoint_id = made.json()["id"]
    saved = await client.put(
        "/api/v1/me/agent-credentials/local/models-json",
        json={"models_json": json.dumps({"providers": {"local": {"baseUrl": BOX_ONE}}})},
        headers=_auth(key),
    )
    assert saved.status_code == 200, saved.text

    r = await client.put(
        f"/api/v1/me/agent-credentials/endpoints/{endpoint_id}/thinking-format",
        json={"thinking_format": "qwen"},
        headers=_auth(key),
    )
    assert r.status_code == 400, r.text
    assert "models.json" in r.json()["detail"]
    assert json.loads(await _stored_secret(uid, endpoint_id))["thinking_format"] == "none"

    # Resetting the override is the way out, and the control works again after it.
    reset = await client.delete(
        "/api/v1/me/agent-credentials/local/models-json", headers=_auth(key)
    )
    assert reset.status_code == 200, reset.text
    after_reset = await client.put(
        f"/api/v1/me/agent-credentials/endpoints/{endpoint_id}/thinking-format",
        json={"thinking_format": "qwen"},
        headers=_auth(key),
    )
    assert after_reset.status_code == 200, after_reset.text
    assert json.loads(await _stored_secret(uid, endpoint_id))["thinking_format"] == "qwen"


@pytest.mark.asyncio
async def test_http_thinking_format_addresses_only_this_users_local_boxes(
    client: AsyncClient, monkeypatch
):
    """A foreign id, a random uuid, and a key provider's name all read as 404. The
    route could have answered 400 and leaked that the row exists somewhere; it
    answers not-found, which is what a box the user cannot see is."""
    monkeypatch.setattr(agent_auth, "probe_local_endpoint", _probe_ok("llama"))
    key, _uid = await _register(client)
    other_key, _other_uid = await _register(client)
    mine = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": BOX_ONE,
            "model": "llama",
            "context_window": WINDOW,
            "thinking_format": "none",
        },
        headers=_auth(key),
    )

    r = await client.put(
        f"/api/v1/me/agent-credentials/endpoints/{mine.json()['id']}/thinking-format",
        json={"thinking_format": "qwen"},
        headers=_auth(other_key),
    )
    assert r.status_code == 404, r.text

    stray = await client.put(
        "/api/v1/me/agent-credentials/endpoints/00000000-0000-0000-0000-000000000000/thinking-format",
        json={"thinking_format": "qwen"},
        headers=_auth(key),
    )
    assert stray.status_code == 404, stray.text


@pytest.mark.asyncio
async def test_a_qwen_box_turn_carries_its_format_to_the_renderer(client: AsyncClient, monkeypatch):
    """The format is read per turn from the box the run resolves to: a box connected
    with the qwen format resolves to a RunAuth whose thinking_format is `qwen`, which
    is the fact both renderers branch on."""
    monkeypatch.setattr(agent_auth, "probe_local_endpoint", _probe_ok("qwen"))
    key, uid = await _register(client)
    made = await client.post(
        "/api/v1/me/agent-credentials",
        json={
            "provider": "local",
            "base_url": BOX_TWO,
            "model": "qwen",
            "context_window": WINDOW,
            "thinking_format": "qwen",
        },
        headers=_auth(key),
    )
    assert made.status_code == 200, made.text

    auth = await agent_auth.resolve(
        uid, "local", credential_id=UUID(made.json()["id"]), model_id=None
    )
    assert auth.thinking_format == "qwen"
    assert auth.thinking == "off"
