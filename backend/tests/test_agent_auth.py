"""Per-user harness + credential resolution: BYO keys, managed OpenRouter, gate."""

import json
import uuid
from pathlib import Path

import pytest

from backend.config import settings
from backend.services import agent_auth, billing_service, sprite_service
from backend.services import harness as h

# The context window these fixtures state for a box. Deliberately not the number this
# service used to hand every endpoint: a fixture carrying that number would let a
# reintroduced constant pass every test in this file. 32768 derives to the shipped 8192
# ceiling, so stating it moves the window and nothing else.
WINDOW = 32768


@pytest.mark.asyncio
async def test_local_mode_without_local_credential_raises_needs_auth(monkeypatch):
    """Local exec mode with nothing connected must fail loud. The silent
    machine-CLAUDE fallback died mid-stream on boxes without a claude binary
    and masked the missing credential row (STAS-131); the clean contract is
    NeedsAuth → the 402 "connect a local model"."""
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "local")

    async def no_cred(user_id, provider=None):
        assert provider == "local"
        return None

    monkeypatch.setattr(agent_auth, "_get_credential", no_cred)
    with pytest.raises(agent_auth.NeedsAuth):
        await agent_auth.resolve(uuid.uuid4())


@pytest.mark.asyncio
async def test_byo_anthropic_key_runs_claude(monkeypatch):
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "sprites")

    async def cred(_uid):
        return {"provider": "anthropic", "kind": "api_key", "secret": "sk-ant-mine"}

    monkeypatch.setattr(agent_auth, "_get_credential", cred)
    auth = await agent_auth.resolve(uuid.uuid4())
    assert auth.harness is h.CLAUDE
    assert auth.env == {"ANTHROPIC_API_KEY": "sk-ant-mine"} and auth.files == {}


@pytest.mark.asyncio
async def test_byo_openai_key_runs_codex(monkeypatch):
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "sprites")

    async def cred(_uid):
        return {"provider": "openai", "kind": "api_key", "secret": "sk-openai"}

    monkeypatch.setattr(agent_auth, "_get_credential", cred)
    auth = await agent_auth.resolve(uuid.uuid4())
    assert auth.harness is h.CODEX and auth.env == {"OPENAI_API_KEY": "sk-openai"}


@pytest.mark.asyncio
async def test_byo_openrouter_key_runs_opencode(monkeypatch):
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "sprites")

    async def cred(_uid):
        return {"provider": "openrouter", "kind": "api_key", "secret": "sk-or"}

    monkeypatch.setattr(agent_auth, "_get_credential", cred)
    auth = await agent_auth.resolve(uuid.uuid4())
    assert auth.harness is h.OPENCODE and auth.env == {"OPENROUTER_API_KEY": "sk-or"}


@pytest.mark.asyncio
async def test_byo_claude_oauth_writes_credentials_file(monkeypatch):
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "sprites")

    async def cred(_uid):
        return {"provider": "anthropic", "kind": "oauth", "secret": '{"claudeAiOauth":{}}'}

    monkeypatch.setattr(agent_auth, "_get_credential", cred)
    auth = await agent_auth.resolve(uuid.uuid4())
    assert auth.harness is h.CLAUDE
    assert auth.env["CLAUDE_CONFIG_DIR"] == "/home/sprite/.claude"
    assert "/home/sprite/.claude/.credentials.json" in auth.files


@pytest.mark.asyncio
async def test_no_credential_pro_gets_managed_openrouter_glm(monkeypatch):
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "sprites")
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", "sk-managed-or")

    async def no_cred(_uid):
        return None

    async def is_pro(_uid):
        return True

    monkeypatch.setattr(agent_auth, "_get_credential", no_cred)
    monkeypatch.setattr(billing_service, "is_pro", is_pro)
    auth = await agent_auth.resolve(uuid.uuid4())
    assert auth.harness is h.OPENCODE
    assert auth.harness.default_model == "z-ai/glm-5.2"
    assert auth.env == {"OPENROUTER_API_KEY": "sk-managed-or"}
    # The customer-facing no-training guarantee: every managed turn must pin
    # OpenRouter routing to providers that don't retain or train on prompts.
    opencode_config = json.loads(auth.files["/home/sprite/.config/opencode/opencode.json"])
    model_options = opencode_config["provider"]["openrouter"]["models"]["z-ai/glm-5.2"]["options"]
    assert model_options["provider"] == {"data_collection": "deny"}


@pytest.mark.asyncio
async def test_no_credential_free_is_gated(monkeypatch):
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "sprites")

    async def no_cred(_uid):
        return None

    async def not_pro(_uid):
        return False

    monkeypatch.setattr(agent_auth, "_get_credential", no_cred)
    monkeypatch.setattr(billing_service, "is_pro", not_pro)
    with pytest.raises(agent_auth.NeedsAuth):
        await agent_auth.resolve(uuid.uuid4())


@pytest.mark.asyncio
async def test_managed_but_no_openrouter_key(monkeypatch):
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "sprites")
    monkeypatch.setattr(settings, "OPENROUTER_API_KEY", None)

    async def no_cred(_uid):
        return None

    async def is_pro(_uid):
        return True

    monkeypatch.setattr(agent_auth, "_get_credential", no_cred)
    monkeypatch.setattr(billing_service, "is_pro", is_pro)
    with pytest.raises(agent_auth.ProviderNotConfigured):
        await agent_auth.resolve(uuid.uuid4())


def test_openrouter_rejects_oauth():
    import asyncio

    with pytest.raises(ValueError):
        asyncio.get_event_loop().run_until_complete(
            agent_auth.store_credential(uuid.uuid4(), "openrouter", "oauth", "x", name="openrouter")
        )


@pytest.mark.asyncio
async def test_endpoint_kind_rejected_for_non_local_provider():
    with pytest.raises(ValueError):
        await agent_auth.store_credential(
            uuid.uuid4(), "openrouter", "endpoint", "http://x", name="x"
        )


@pytest.mark.asyncio
async def test_local_endpoint_with_key_runs_pi(monkeypatch):
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "sprites")

    async def cred(_uid):
        return {
            "provider": "local",
            "kind": "endpoint",
            "secret": json.dumps(
                {
                    "base_url": "http://tunnel.example/v1",
                    "model": "llama3.1:8b",
                    "api_key": "my-secret-key",
                    "thinking_format": "none",
                    "context_window": WINDOW,
                    "thinking": "off",
                }
            ),
        }

    monkeypatch.setattr(agent_auth, "_get_credential", cred)
    auth = await agent_auth.resolve(uuid.uuid4())
    assert auth.harness is h.PI
    assert auth.env == {
        "PI_OFFLINE": "1",
        "HOME": "/home/sprite",
        "STASH_LOCAL_KEY": "my-secret-key",
    }
    assert auth.endpoint == "http://tunnel.example/v1"
    assert auth.model == "llama3.1:8b"

    models = json.loads(auth.files["/home/sprite/.pi/agent/models.json"])
    local = models["providers"]["local"]
    # The key rides ONLY via env interpolation — never inline in the file.
    assert local["apiKey"] == "$STASH_LOCAL_KEY"
    assert "my-secret-key" not in json.dumps(models)
    assert local["api"] == "openai-completions"
    assert local["baseUrl"] == "http://tunnel.example/v1"
    assert local["compat"] == {"supportsDeveloperRole": False, "supportsReasoningEffort": False}
    # The window is the fixture's own 32768 and the ceiling is derived from it: a box
    # that size leaves the shipped 8192 ceiling intact, so this line states where both
    # numbers come from rather than pinning one pair for every box.
    assert local["models"] == [{"id": "llama3.1:8b", "contextWindow": 32768, "maxTokens": 8192}]


# --- The window is the endpoint's own number, and the ceiling follows it ---
#
# One dial decides what a model box's window is: `pi` reads `contextWindow` as the
# model's size and spends `maxTokens` as the request's output ceiling, which is what
# bounds a turn's reasoning phase. A pair fixed in the code is therefore a wrong
# request on any box that is not that size: an Ollama server configured for 4096
# tokens was handed a giant's window and then asked for output it cannot serve.
# What these assert is the pair `pi` RECEIVES, derived from the window the endpoint's
# owner stated, so a different box yields a different pair and a reintroduced constant
# cannot pass.


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("declared_window", "expected_max_tokens"),
    [
        # The ceiling is min(settings.LOCAL_OUTPUT_CEILING_TOKENS, window - ANSWER_ROOM_TOKENS) at
        # three different shapes of box: one smaller than the ceiling, which gets a
        # ceiling it can actually serve; one larger, which keeps the shipped ceiling
        # untouched; and the smallest window accepted at all, left with exactly one
        # answer room.
        (4096, 3072),
        (150_000, 8192),
        (2048, 1024),
    ],
)
async def test_the_window_an_endpoint_states_becomes_the_pair_its_turn_carries(
    monkeypatch, declared_window, expected_max_tokens
):
    """The provider file names the window its owner stated and a ceiling derived from
    it, instead of one pair for every box that has ever existed."""
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "sprites")
    # Pin the ceiling so the three cases assert the shipped default deterministically,
    # independent of any ambient LOCAL_OUTPUT_CEILING_TOKENS (STAS-570).
    monkeypatch.setattr(settings, "LOCAL_OUTPUT_CEILING_TOKENS", 8192)

    async def cred(_uid, _provider=None):
        return {
            "provider": "local",
            "kind": "endpoint",
            "secret": json.dumps(
                {
                    "base_url": "http://host:11434/v1",
                    "model": "qwen2:7b",
                    "api_key": None,
                    "thinking": "off",
                    "thinking_format": "none",
                    "context_window": declared_window,
                }
            ),
        }

    monkeypatch.setattr(agent_auth, "_get_credential", cred)
    auth = await agent_auth.resolve(uuid.uuid4())
    models = json.loads(auth.files["/home/sprite/.pi/agent/models.json"])

    # Exact equality, because the shape IS the contract: a dropped key, an extra one,
    # or the pair this file used to hardcode is a different request to the box.
    assert models["providers"]["local"]["models"] == [
        {
            "id": "qwen2:7b",
            "contextWindow": declared_window,
            "maxTokens": expected_max_tokens,
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("declared_window", "expected_max_tokens"),
    [
        # A raised ceiling reaches the wire on a box large enough to serve it...
        (150_000, 32768),
        # ...and the window clamp still binds on a small box: min() is unchanged.
        (4096, 3072),
    ],
)
async def test_the_configured_ceiling_changes_the_synthesized_max_tokens(
    monkeypatch, declared_window, expected_max_tokens
):
    """STAS-570: the ceiling is a deployment setting, not a constant — raising it
    reaches the wire, and the window clamp still binds on small boxes."""
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "sprites")
    monkeypatch.setattr(settings, "LOCAL_OUTPUT_CEILING_TOKENS", 32768)

    async def cred(_uid, _provider=None):
        return {
            "provider": "local",
            "kind": "endpoint",
            "secret": json.dumps(
                {
                    "base_url": "http://host:11434/v1",
                    "model": "qwen2:7b",
                    "api_key": None,
                    "thinking": "off",
                    "thinking_format": "none",
                    "context_window": declared_window,
                }
            ),
        }

    monkeypatch.setattr(agent_auth, "_get_credential", cred)
    auth = await agent_auth.resolve(uuid.uuid4())
    models = json.loads(auth.files["/home/sprite/.pi/agent/models.json"])

    # Exact equality, same contract as the derivation test: the raised setting is the
    # value the wire carries, and the clamp arithmetic is untouched.
    assert models["providers"]["local"]["models"] == [
        {
            "id": "qwen2:7b",
            "contextWindow": declared_window,
            "maxTokens": expected_max_tokens,
        }
    ]


@pytest.mark.asyncio
async def test_a_row_that_states_no_window_refuses_the_turn_instead_of_being_told_one(
    monkeypatch,
):
    """A stored doc carrying its level but no window is refused, never handed one.

    Deliberately not the same test as the missing-`thinking` refusal: this fixture HAS
    its level, so the only thing absent is the window, and a reader that reported the
    level's problem instead would certify nothing here. Inventing a window while reading
    is the defect this replaces -- it puts a number nobody stated onto the wire and lets
    a migration that never ran look like a configured box.
    """
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "sprites")

    async def cred(_uid, _provider=None):
        return {
            "provider": "local",
            "kind": "endpoint",
            "secret": json.dumps(
                {
                    "base_url": "http://host:11434/v1",
                    "model": "qwen2:7b",
                    "api_key": None,
                    "thinking": "low",
                }
            ),
        }

    monkeypatch.setattr(agent_auth, "_get_credential", cred)
    with pytest.raises(ValueError, match="missing context_window"):
        await agent_auth.resolve(uuid.uuid4())


# Non-default formatting on purpose: 4-space indent, reordered keys, a
# second model, custom contextWindow/maxTokens — proves the stored override
# is written byte-for-byte, never re-serialized.
OVERRIDE_MODELS_JSON = """{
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

# The same shape as the override above, on a host NO credential row of these fixtures
# stores an address for. Kept separate from OVERRIDE_MODELS_JSON because that constant is
# the host-matches-credential fixture four shipped tests read; this one exists to be the
# file whose host does not, so neither meaning can drift into the other.
OTHER_BOX_MODELS_JSON = """{
    "providers": {
        "local": {
            "api": "openai-completions",
            "baseUrl": "http://proxy.example/v1",
            "apiKey": "$STASH_LOCAL_KEY",
            "models": [{"id": "llama3.1:8b", "maxTokens": 4096, "contextWindow": 32768}]
        }
    }
}
"""


@pytest.mark.asyncio
async def test_local_override_written_verbatim(monkeypatch):
    """A stored models.json override is written into the box home byte-for-byte
    (no re-serialization); endpoint/model still come from the connect doc, and
    the key still rides only via STASH_LOCAL_KEY env interpolation."""
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "sprites")

    async def cred(_uid):
        return {
            "provider": "local",
            "kind": "endpoint",
            "secret": json.dumps(
                {
                    "base_url": "http://tunnel.example/v1",
                    "model": "llama3.1:8b",
                    "api_key": "my-secret-key",
                    "thinking_format": "none",
                    "context_window": WINDOW,
                    "thinking": "off",
                }
            ),
            "models_json": OVERRIDE_MODELS_JSON,
        }

    monkeypatch.setattr(agent_auth, "_get_credential", cred)
    auth = await agent_auth.resolve(uuid.uuid4())
    assert auth.harness is h.PI
    # The exact stored text — 4-space indent and reordered keys survive.
    assert auth.files["/home/sprite/.pi/agent/models.json"] == OVERRIDE_MODELS_JSON
    # Env + endpoint + model stay doc-based; the override's model list does not
    # leak into RunAuth.
    assert auth.env == {
        "PI_OFFLINE": "1",
        "HOME": "/home/sprite",
        "STASH_LOCAL_KEY": "my-secret-key",
    }
    assert auth.endpoint == "http://tunnel.example/v1"
    assert auth.model == "llama3.1:8b"


@pytest.mark.asyncio
async def test_local_override_keyless_no_key_env(monkeypatch):
    """Keyless endpoint + override: no STASH_LOCAL_KEY env (the user's own
    apiKey value in the override rides in the file, exactly as stored)."""
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "sprites")

    async def cred(_uid):
        return {
            "provider": "local",
            "kind": "endpoint",
            "secret": json.dumps(
                {
                    "base_url": "http://host:11434/v1",
                    "model": "qwen2:7b",
                    "thinking_format": "none",
                    "context_window": WINDOW,
                    "thinking": "off",
                }
            ),
            "models_json": OVERRIDE_MODELS_JSON,
        }

    monkeypatch.setattr(agent_auth, "_get_credential", cred)
    auth = await agent_auth.resolve(uuid.uuid4())
    assert "STASH_LOCAL_KEY" not in auth.env
    assert auth.env == {"PI_OFFLINE": "1", "HOME": "/home/sprite"}
    assert auth.files["/home/sprite/.pi/agent/models.json"] == OVERRIDE_MODELS_JSON


@pytest.mark.asyncio
async def test_the_stored_key_refuses_a_models_json_that_names_another_box(monkeypatch):
    """The stored key may ride only to the origin its own row stored.

    A keyed endpoint whose stored provider file dials another host is the exact shape this
    guard exists for: the bytes go to the box verbatim while the key is exported for the
    row's own address, so a file that names a proxy would be handed the account's secret on
    the way to a machine its owner never stored. The refusal is the run refusing, naming
    both addresses and the one fix, never a rewrite of the file and never a keyless run.
    """
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "sprites")

    async def cred(_uid):
        return {
            "provider": "local",
            "kind": "endpoint",
            "secret": json.dumps(
                {
                    "base_url": "http://box-one:11434/v1",
                    "model": "llama3.1:8b",
                    "api_key": "sk-box",
                    "thinking_format": "none",
                    "context_window": WINDOW,
                    "thinking": "off",
                }
            ),
            "models_json": OTHER_BOX_MODELS_JSON,
        }

    monkeypatch.setattr(agent_auth, "_get_credential", cred)
    with pytest.raises(
        agent_auth.ProviderNotConfigured, match="not the configured endpoint"
    ) as refused:
        await agent_auth.resolve(uuid.uuid4())
    assert "proxy.example" in str(refused.value), "the refusal names the file's destination"
    assert "box-one" in str(refused.value), "the refusal names both addresses"


def _one_provider_file(base_url: str | None) -> str:
    """A stored models.json holding exactly one provider; `None` declares no destination."""
    provider = {"apiKey": "$STASH_LOCAL_KEY"}
    if base_url is not None:
        provider["baseUrl"] = base_url
    return json.dumps({"providers": {"local": provider}})


# Each row is (the address the credential row stores, the address the provider file
# declares, whether the key may ride). The two allowed rows that are not byte-identical are
# the load-bearing half: a guard that refuses them breaks a real box, and "case is not
# identity" is only a claim once a case difference is pinned as equal rather than assumed.
_ORIGIN_ROWS = [
    ("http://box:11434/v1", "http://box:11434/v1", True),
    ("HTTP://BOX:11434/v1", "http://box:11434/v1", True),
    ("http://box/v1", "http://box:80/v1", True),
    ("http://box:11434/v1", "http://box:11434/tun/v1", True),
    ("http://box:11434/v1", "http://box:8080/v1", False),
    ("http://box:11434/v1", "https://box:11434/v1", False),
    ("http://box:11434/v1", "http://other:11434/v1", False),
    ("http://box:11434/v1", "not a url", False),
    ("http://box:11434/v1", None, False),
]
_ORIGIN_IDS = [
    "identical-allowed",
    "HTTP_CASE_IS_NOT_IDENTITY-allowed",
    "SCHEME_DEFAULT_PORT_IS_ONE_ORIGIN-allowed",
    "A_PATH_IS_NOT_A_HOST-allowed",
    "PORT_IS_IDENTITY-refused",
    "SCHEME_IS_IDENTITY-refused",
    "ANOTHER_HOST-refused",
    "UNPARSEABLE_IS_UNKNOWN_IS_A_DENY-refused",
    "A_MISSING_DECLARATION_IS_UNKNOWN_IS_A_DENY-refused",
]


@pytest.mark.parametrize(("stored", "declared", "allowed"), _ORIGIN_ROWS, ids=_ORIGIN_IDS)
def test_the_origin_rule_is_case_insensitive_and_port_exact(stored, declared, allowed):
    """One row per edge of the rule, so the rule cannot silently widen or narrow.

    Driven straight at the decider the way `test_local_auth_missing_field_fails_loud` drives
    `_local_auth`, because the thing under test is the origin comparison itself: scheme,
    host and port carry identity, case and path do not, and an address that parses to no
    machine is a refusal rather than a value with a gap in it.
    """
    doc = {
        "base_url": stored,
        "model": "m",
        "thinking_format": "none",
        "context_window": WINDOW,
        "api_key": "sk-box",
        "thinking": "off",
    }
    if allowed:
        agent_auth.require_credential_destination(doc, _one_provider_file(declared))
    else:
        with pytest.raises(agent_auth.ProviderNotConfigured):
            agent_auth.require_credential_destination(doc, _one_provider_file(declared))


def test_a_missing_declaration_refuses_naming_the_provider_and_the_endpoint():
    """The refusal is the user's only instruction, so it carries both halves of the fix.

    The parametrized row proves the deny; this one proves the sentence, because a refusal
    that does not say which provider entry is at fault or which address it should have
    named cannot be acted on - and a message is exactly the part a later edit can quietly
    thin out while every type-only assertion stays green.
    """
    doc = {
        "base_url": "http://box:11434/v1",
        "model": "m",
        "thinking_format": "none",
        "context_window": WINDOW,
        "api_key": "sk-box",
        "thinking": "off",
    }

    with pytest.raises(agent_auth.ProviderNotConfigured) as refused:
        agent_auth.require_credential_destination(doc, _one_provider_file(None))

    assert "'local'" in str(refused.value), "the refusal names the provider entry at fault"
    assert "http://box:11434/v1" in str(refused.value), "the refusal names the stored endpoint"


def test_an_unparseable_credential_address_refuses_the_export():
    """An address that names no machine ends the export instead of reaching the harness.

    `_local_credential_doc` requires the four fields and never parses the address, so today
    this row returns a RunAuth whose provider file points pi at an unusable string. Unknown
    is a refusal here, at the moment the key would have been exported, which is also why no
    provider file and no key env var exist afterwards: there is no RunAuth to carry them.
    """
    cred = {
        "provider": "local",
        "kind": "endpoint",
        "secret": json.dumps(
            {
                "base_url": "my-host:11434/v1",
                "model": "qwen2:7b",
                "api_key": "sk-box",
                "thinking_format": "none",
                "context_window": WINDOW,
                "thinking": "off",
            }
        ),
    }

    auth = None
    with pytest.raises(agent_auth.ProviderNotConfigured) as refused:
        auth = agent_auth._local_auth(cred)

    assert auth is None, "no RunAuth exists, so no provider file and no key env were built"
    assert "my-host:11434/v1" in str(refused.value), (
        "the refusal names the address it could not read"
    )


@pytest.mark.asyncio
async def test_local_endpoint_keyless_has_no_key_env(monkeypatch):
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "sprites")

    async def cred(_uid):
        return {
            "provider": "local",
            "kind": "endpoint",
            "secret": json.dumps(
                {
                    "base_url": "http://host:11434/v1",
                    "model": "qwen2:7b",
                    "thinking_format": "none",
                    "context_window": WINDOW,
                    "thinking": "off",
                }
            ),
        }

    monkeypatch.setattr(agent_auth, "_get_credential", cred)
    auth = await agent_auth.resolve(uuid.uuid4())
    assert auth.harness is h.PI
    assert "STASH_LOCAL_KEY" not in auth.env
    assert auth.env == {"PI_OFFLINE": "1", "HOME": "/home/sprite"}
    models = json.loads(auth.files["/home/sprite/.pi/agent/models.json"])
    # Keyless endpoints get the literal dummy so the file shape is one codepath.
    assert models["providers"]["local"]["apiKey"] == "local"


def test_local_auth_missing_field_fails_loud():
    with pytest.raises(ValueError):
        agent_auth._local_auth(
            {"provider": "local", "kind": "endpoint", "secret": json.dumps({"model": "m"})}
        )
    with pytest.raises(ValueError):
        agent_auth._local_auth(
            {
                "provider": "local",
                "kind": "endpoint",
                "secret": json.dumps({"base_url": "http://x"}),
            }
        )


@pytest.mark.asyncio
async def test_prefer_local_with_local_credential_runs_pi(monkeypatch):
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "sprites")

    async def cred(user_id, provider=None):
        assert provider == "local"
        return {
            "provider": "local",
            "kind": "endpoint",
            "secret": json.dumps(
                {
                    "base_url": "http://x/v1",
                    "model": "m",
                    "thinking_format": "none",
                    "context_window": WINDOW,
                    "thinking": "off",
                }
            ),
        }

    monkeypatch.setattr(agent_auth, "_get_credential", cred)
    auth = await agent_auth.resolve(uuid.uuid4(), "local")
    assert auth.harness is h.PI and auth.model == "m"


@pytest.mark.asyncio
async def test_prefer_local_without_local_credential_fails_loud(monkeypatch):
    """Picking the local model with only OpenRouter connected must NOT silently
    run opencode — fail loud (no cross-provider fallback)."""
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "sprites")

    async def only_openrouter(user_id, provider=None):
        if provider == "local":
            return None
        return {"provider": "openrouter", "kind": "api_key", "secret": "sk-or"}

    monkeypatch.setattr(agent_auth, "_get_credential", only_openrouter)
    with pytest.raises(agent_auth.NeedsAuth):
        await agent_auth.resolve(uuid.uuid4(), "local")


@pytest.mark.asyncio
async def test_prefer_unconnected_model_fails_loud(monkeypatch):
    """An agent that picks Claude when only OpenAI is connected must NOT silently
    run Codex — it fails loud (no-fallback rule)."""
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "sprites")

    async def only_openai(user_id, provider=None):
        if provider == "anthropic":
            return None
        return {"provider": "openai", "kind": "api_key", "secret": "sk-openai"}

    monkeypatch.setattr(agent_auth, "_get_credential", only_openai)
    with pytest.raises(agent_auth.NeedsAuth):
        await agent_auth.resolve(uuid.uuid4(), "anthropic")


@pytest.mark.asyncio
async def test_local_mode_local_credential_runs_pi(monkeypatch):
    """Local exec mode (self-hosters, no sprites): a connected local endpoint
    still runs on this machine's pi — the credential is self-contained — and
    the turn is isolated on the simulated box's home, not the developer's
    machine pi config."""
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "local")
    monkeypatch.setattr(sprite_service, "local_box_home", lambda: Path("/tmp/fake-box-home"))

    async def cred(_uid, _provider=None):
        return {
            "provider": "local",
            "kind": "endpoint",
            "secret": json.dumps(
                {
                    "base_url": "http://127.0.0.1:11434/v1",
                    "model": "llama3.1:8b",
                    "thinking_format": "none",
                    "context_window": WINDOW,
                    "thinking": "off",
                }
            ),
        }

    monkeypatch.setattr(agent_auth, "_get_credential", cred)
    auth = await agent_auth.resolve(uuid.uuid4())
    assert auth.harness is h.PI
    assert auth.endpoint == "http://127.0.0.1:11434/v1"
    assert auth.model == "llama3.1:8b"
    assert auth.env["HOME"] == "/tmp/fake-box-home"
    assert auth.env["PI_OFFLINE"] == "1"
    assert "/tmp/fake-box-home/.pi/agent/models.json" in auth.files


@pytest.mark.asyncio
async def test_local_mode_override_writes_verbatim_to_box_home(monkeypatch):
    """Local exec mode (self-hosters, no sprites) must honor the stored
    override the same way sprites mode does — written verbatim to the
    simulated box home."""
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "local")
    monkeypatch.setattr(sprite_service, "local_box_home", lambda: Path("/tmp/fake-box-home"))

    async def cred(_uid, _provider=None):
        return {
            "provider": "local",
            "kind": "endpoint",
            "secret": json.dumps(
                {
                    "base_url": "http://127.0.0.1:11434/v1",
                    "model": "llama3.1:8b",
                    "thinking_format": "none",
                    "context_window": WINDOW,
                    "thinking": "off",
                }
            ),
            "models_json": OVERRIDE_MODELS_JSON,
        }

    monkeypatch.setattr(agent_auth, "_get_credential", cred)
    auth = await agent_auth.resolve(uuid.uuid4())
    assert auth.files["/tmp/fake-box-home/.pi/agent/models.json"] == OVERRIDE_MODELS_JSON
    assert auth.model == "llama3.1:8b"  # still the connect doc's model


@pytest.mark.asyncio
async def test_local_mode_prefer_local_with_credential_runs_pi(monkeypatch):
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "local")

    async def cred(user_id, provider=None):
        assert provider == "local"
        return {
            "provider": "local",
            "kind": "endpoint",
            "secret": json.dumps(
                {
                    "base_url": "http://x/v1",
                    "model": "m",
                    "thinking_format": "none",
                    "context_window": WINDOW,
                    "thinking": "off",
                }
            ),
        }

    monkeypatch.setattr(agent_auth, "_get_credential", cred)
    auth = await agent_auth.resolve(uuid.uuid4(), "local")
    assert auth.harness is h.PI and auth.model == "m"


@pytest.mark.asyncio
async def test_local_mode_other_pin_keeps_machine_login(monkeypatch):
    """An agent pinned to another provider in local exec mode keeps the
    machine-login default — the local endpoint credential is not a
    cross-provider fallback."""
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "local")

    async def local_only(_uid, _provider=None):
        return {
            "provider": "local",
            "kind": "endpoint",
            "secret": json.dumps(
                {
                    "base_url": "http://x/v1",
                    "model": "m",
                    "thinking_format": "none",
                    "context_window": WINDOW,
                    "thinking": "off",
                }
            ),
        }

    monkeypatch.setattr(agent_auth, "_get_credential", local_only)
    auth = await agent_auth.resolve(uuid.uuid4(), "anthropic")
    assert auth.harness is h.CLAUDE and auth.env == {} and auth.files == {}


@pytest.mark.asyncio
async def test_local_credential_returns_the_stored_doc(monkeypatch):
    """The Settings form reads base URL, model, and the user's own key out of
    this doc — it is the one place the local row's secret is handed back.

    It also names WHICH row that key came from, because two rows can carry one base
    URL and the address cannot say which one the reveal belongs to.
    """
    row_id = uuid.uuid4()

    async def cred(_uid, _provider=None):
        return {
            "id": row_id,
            "provider": "local",
            "kind": "endpoint",
            "secret": json.dumps(
                {
                    "base_url": "http://x/v1",
                    "model": "m",
                    "api_key": "sk-local",
                    "thinking_format": "none",
                    "context_window": WINDOW,
                    "thinking": "off",
                }
            ),
        }

    monkeypatch.setattr(agent_auth, "_get_credential", cred)
    assert await agent_auth.local_credential(uuid.uuid4()) == {
        "base_url": "http://x/v1",
        "model": "m",
        "api_key": "sk-local",
        "thinking_format": "none",
        "context_window": WINDOW,
        "thinking": "off",
        "credential_id": str(row_id),
    }


# --- The stored level reaches pi: the wire consequence, both directions ---
#
# The intake's failure is a turn that burns its whole output on reasoning while the
# screen says nothing was asked for. A test asserting only that a dict grew would
# stay green while pi sent nothing, so these assert what pi RECEIVES: the argv it is
# started with, and the provider file it reads its `reasoning` marker and its budget
# field out of. The negative half is asserted with the same instruments, because a
# knob that could not be turned off would be the same bug wearing a different label.


def _turn_shape(auth) -> tuple:
    """What a turn hands pi, as pi sees it: the argv it is started with, and the
    provider file the turn writes for it. Both are taken from what leaves the
    service — the argv list and the bytes destined for `.pi/agent/models.json` —
    rather than from an intermediate object, so a projection that stops short of the
    child process cannot pass this."""
    argv = h.build_argv(
        h.PI,
        "Say when.",
        session_key="studio",
        resume=False,
        system_prompt="You are a curator.",
        model=auth.model,
        thinking=auth.thinking,
    )
    provider_files = [
        content for path, content in auth.files.items() if path.endswith(".pi/agent/models.json")
    ]
    assert len(provider_files) == 1, f"a pi turn writes exactly one provider file: {auth.files}"
    return argv, json.loads(provider_files[0])


@pytest.mark.asyncio
async def test_a_chosen_level_reaches_pi_as_a_level_and_a_bounded_budget(monkeypatch):
    """`low` on the stored doc becomes `--thinking low` on argv AND a reasoning marker
    plus a thinking-token budget in the provider file.

    Both halves are needed and neither implies the other: pi-ai sends a budget only
    when the model is marked as reasoning and the compat names the field, and it only
    reserves a thinking phase at all when a level was named. Measured on the founder's
    endpoint, the budget is what turns 'reasoning consumed every output token' into an
    answer — with it, ten counted turns gave zero empty answers; without it, four of
    the ten, each one `stopReason: length` at exactly that ceiling. The run is
    STAS-428's task document `step0-measurement`, Run B: the founder's endpoint,
    ten counted turns per arm, tools off, a 1280-token ceiling. Run E of the same
    record answers all ten in both arms at the 8192 ceiling Stash ships today and
    leaves the level-named arm the slower one, so those rates belong to that
    ceiling and that shape; what this test pins is the mechanism, that a named
    level puts a bounded thinking budget on the wire.
    """

    async def cred(_uid, _provider=None):
        return {
            "provider": "local",
            "kind": "endpoint",
            "secret": json.dumps(
                {
                    "base_url": "http://host:11434/v1",
                    "model": "qwen2:7b",
                    "api_key": "sk-local",
                    "thinking_format": "none",
                    "context_window": WINDOW,
                    "thinking": "low",
                }
            ),
        }

    monkeypatch.setattr(agent_auth, "_get_credential", cred)
    auth = await agent_auth.resolve(uuid.uuid4())
    argv, doc = _turn_shape(auth)

    assert argv[argv.index("--thinking") + 1] == "low"
    assert doc["providers"]["local"]["models"][0]["reasoning"] is True
    # The field pi puts the number under is the vLLM one; the founder's box is vLLM,
    # and the sibling spellings (`thinking_budget`, `thinking_budget_tokens`) are
    # Qwen-SGLang and llama.cpp, which would be ignored here.
    assert doc["providers"]["local"]["compat"]["supportsThinkingTokenBudget"] is True


@pytest.mark.asyncio
async def test_off_leaves_the_provider_file_exactly_as_it_was_for_a_none_box(monkeypatch):
    """`off` on a box whose owner stated no format is not a new behaviour to verify, it
    is the OLD one, and it is the level every box the founder already connected was given.
    So the provider-file assertion is equality with the literal shapes this card inherited
    — the exact provider keys — not merely 'no budget field'.

    The argv half of the old promise did NOT survive STAS-551's measurement: pi's own
    default is `medium`, and a turn that names no level was captured sending
    `enable_thinking: true` for a model that declares reasoning — silence is not "no
    thinking", it is the box's template deciding. `--thinking off` is what puts
    `enable_thinking: false` on the wire, so the level is named at every level, `off`
    included. For a box that declares no reasoning the named `off` is wire-neutral: the
    file below carries no thinking key for pi to act on.

    That is also why the level is not smuggled into the model shorthand: pi parses the
    LAST colon of `provider/id:level`, and a vLLM model id may itself contain one.
    """

    async def cred(_uid, _provider=None):
        return {
            "provider": "local",
            "kind": "endpoint",
            "secret": json.dumps(
                {
                    "base_url": "http://host:11434/v1",
                    "model": "qwen2:7b",
                    "api_key": "sk-local",
                    "thinking_format": "none",
                    "context_window": WINDOW,
                    "thinking": "off",
                }
            ),
        }

    monkeypatch.setattr(agent_auth, "_get_credential", cred)
    auth = await agent_auth.resolve(uuid.uuid4())
    argv, doc = _turn_shape(auth)

    assert argv[argv.index("--thinking") + 1] == "off"
    assert not any("qwen2:7b:" in arg for arg in argv)  # no level hidden in the shorthand
    provider = doc["providers"]["local"]
    # Absent, not `false`: the file an `off` box gets is the file this card
    # inherited, key for key, and a marker written as False would be a new field
    # for pi to interpret rather than the absence of one.
    assert "reasoning" not in provider["models"][0]
    # The key set itself, not only the absent flags: which bytes a turn writes for an
    # unbounded box is the promise, and a thinking field added back here would ride the
    # wire for someone who never asked for a bound.
    assert set(provider["models"][0]) == {"id", "contextWindow", "maxTokens"}
    assert "supportsThinkingTokenBudget" not in provider["compat"]
    assert "thinkingFormat" not in provider["compat"]
    assert provider["compat"] == {"supportsDeveloperRole": False, "supportsReasoningEffort": False}


@pytest.mark.asyncio
async def test_a_qwen_box_gets_the_stop_declaration_and_the_budget_stays_level_gated(
    monkeypatch,
):
    """A box whose owner stated the qwen format carries the stop-thinking declaration in
    its provider file at EVERY level, because the declaration says the box CAN be told
    to stop — which is true whether the level asked is `off` or above it.

    The spelling is pi's `qwen-chat-template`, not plain `qwen`: measured 2026-12-12
    (STAS-551) off the wire against the founder's own vLLM box, the chat-template
    shape is the one that zeroes reasoning (`chat_template_kwargs
    {enable_thinking: false}` -> reasoning_tokens 0), while the top-level
    `enable_thinking` shape pi's plain `qwen` spelling sends is ignored there.

    What stays level-gated is the BUDGET: `supportsThinkingTokenBudget` is the key
    that lets pi name a thinking budget for a level above `off`, and `off` asks for
    no budget, so at `off` the budget key is absent exactly as it is on a none box.
    """

    async def cred(_uid, _provider=None):
        return {
            "provider": "local",
            "kind": "endpoint",
            "secret": json.dumps(
                {
                    "base_url": "http://host:8000/v1",
                    "model": "qwen",
                    "api_key": None,
                    "thinking_format": "qwen",
                    "context_window": WINDOW,
                    "thinking": "off",
                }
            ),
        }

    monkeypatch.setattr(agent_auth, "_get_credential", cred)
    auth = await agent_auth.resolve(uuid.uuid4())
    argv, doc = _turn_shape(auth)

    assert argv[argv.index("--thinking") + 1] == "off"
    provider = doc["providers"]["local"]
    assert provider["models"][0]["reasoning"] is True
    assert provider["compat"]["thinkingFormat"] == "qwen-chat-template"
    # The budget key is the level-gated half: absent at `off`.
    assert "supportsThinkingTokenBudget" not in provider["compat"]

    # Above `off` the same declaration rides, and the budget key joins it.
    async def cred_low(_uid, _provider=None):
        return {
            "provider": "local",
            "kind": "endpoint",
            "secret": json.dumps(
                {
                    "base_url": "http://host:8000/v1",
                    "model": "qwen",
                    "api_key": None,
                    "thinking_format": "qwen",
                    "context_window": WINDOW,
                    "thinking": "low",
                }
            ),
        }

    monkeypatch.setattr(agent_auth, "_get_credential", cred_low)
    auth = await agent_auth.resolve(uuid.uuid4())
    argv, doc = _turn_shape(auth)

    assert argv[argv.index("--thinking") + 1] == "low"
    provider = doc["providers"]["local"]
    assert provider["models"][0]["reasoning"] is True
    assert provider["compat"]["thinkingFormat"] == "qwen-chat-template"
    assert provider["compat"]["supportsThinkingTokenBudget"] is True


@pytest.mark.asyncio
async def test_a_row_written_before_the_level_existed_refuses_the_turn_instead_of_reasoning(
    monkeypatch,
):
    """A stored doc with no `thinking` key is refused, not read as `off`.

    The refusal is the point. `off` is NOT 'the model does not think' — measured on
    the founder's endpoint, a turn that asked for no level put no thinking field
    on the wire at all and still spent its whole output on reasoning:
    `finish_reason=length, output=2048, reasoning=2048` at a 2048-token ceiling,
    because the serving engine's chat template decides (STAS-428's
    `step0-measurement`, section 4). STAS-455's `review-measures-r1` reproduces the
    same thesis at the shipped 8192 ceiling, where its control runs measured
    reasoning equal to output with zero answer bytes. The 2170 this docstring used
    to quote was Run B's median reasoning BYTES at a 1280-token ceiling, not a
    token count, so nobody should re-import it from history as one. A row that
    lost its level would therefore resume thinking while the screen reported a bound,
    which is the failure this card exists to end. And a silent default here would also
    hide a migration that never ran, so the message names it.
    """

    async def cred(_uid, _provider=None):
        return {
            "provider": "local",
            "kind": "endpoint",
            "secret": json.dumps({"base_url": "http://legacy:11434/v1", "model": "legacy:1b"}),
        }

    monkeypatch.setattr(agent_auth, "_get_credential", cred)
    with pytest.raises(ValueError, match="missing thinking"):
        await agent_auth.resolve(uuid.uuid4())


@pytest.mark.asyncio
async def test_a_row_written_before_the_format_existed_refuses_the_turn_instead_of_guessing(
    monkeypatch,
):
    """A stored doc with no `thinking_format` key is refused, not read as `none`.

    The format is the owner's stated fact about how this box's off-switch is expressed
    on the wire, and `none` is an assertion ("this box has no knob"), not an absence.
    A row that predates the key means migration 0281 did not run, and guessing `none`
    there would re-create the exact silence this card exists to end: a qwen box whose
    owner DID state the format would render as a knob-less box, `off` would ship no
    stop declaration, and the screen would show a control the wire never carries. The
    message names the migration, the same way the level and window refusals do.
    """

    async def cred(_uid, _provider=None):
        return {
            "provider": "local",
            "kind": "endpoint",
            "secret": json.dumps(
                {
                    "base_url": "http://legacy:11434/v1",
                    "model": "legacy:1b",
                    "thinking": "off",
                    "context_window": WINDOW,
                }
            ),
        }

    monkeypatch.setattr(agent_auth, "_get_credential", cred)
    with pytest.raises(ValueError, match="missing thinking_format"):
        await agent_auth.resolve(uuid.uuid4())


@pytest.mark.asyncio
async def test_a_level_paired_with_a_verbatim_override_is_refused_at_the_turn(monkeypatch):
    """The stored models.json wins over the level, so a box carrying both would show a
    level it never sends. The turn refuses rather than running the lie — the same rule
    `model_override` follows, enforced where the two are actually read together.
    """

    async def cred(_uid, provider=None):
        # The override is a column on the endpoint's own row, not another provider:
        # one box, one row, and the verbatim file is that row's second document.
        return {
            "provider": "local",
            "kind": "endpoint",
            "models_json": '{"providers": {"stash-local": {"baseUrl": "http://host:11434/v1"}}}',
            "secret": json.dumps(
                {
                    "base_url": "http://host:11434/v1",
                    "model": "qwen2:7b",
                    "api_key": "sk-local",
                    "thinking_format": "none",
                    "context_window": WINDOW,
                    "thinking": "high",
                }
            ),
        }

    monkeypatch.setattr(agent_auth, "_get_credential", cred)
    with pytest.raises(ValueError, match="thinking level cannot be applied"):
        await agent_auth.resolve(uuid.uuid4())


@pytest.mark.asyncio
async def test_a_format_paired_with_a_verbatim_override_is_refused_at_the_turn(monkeypatch):
    """The stored models.json wins over the format, so a box carrying both would show a
    stop-thinking control it never sends. The format renders into the synthesized bytes
    at EVERY level — `model.reasoning` plus the compat thinking-format key — so unlike
    the level at `off` there is no pair worth tolerating, and the turn refuses rather
    than running the lie. The same rule `model_override` follows, enforced where the two
    are actually read together.
    """

    async def cred(_uid, provider=None):
        return {
            "provider": "local",
            "kind": "endpoint",
            "models_json": '{"providers": {"stash-local": {"baseUrl": "http://host:8000/v1"}}}',
            "secret": json.dumps(
                {
                    "base_url": "http://host:8000/v1",
                    "model": "qwen",
                    "api_key": None,
                    "thinking_format": "qwen",
                    "context_window": WINDOW,
                    "thinking": "off",
                }
            ),
        }

    monkeypatch.setattr(agent_auth, "_get_credential", cred)
    with pytest.raises(ValueError, match="thinking format cannot be applied"):
        await agent_auth.resolve(uuid.uuid4())


@pytest.mark.parametrize(
    ("thinking", "thinking_format", "expected"),
    [
        # The one pair that names a wire shape: qwen plus off, the intake's measurement.
        ("off", "qwen", {"chat_template_kwargs": {"enable_thinking": False}}),
        # Above `off` the pi lane's budget arithmetic is pi's to do; a second copy of
        # those numbers here would be invented constants.
        ("low", "qwen", {}),
        ("high", "qwen", {}),
        # A none box: the owner has said there is no knob, and merging anything would
        # be this product claiming a control the owner denied.
        ("off", "none", {}),
        ("low", "none", {}),
    ],
    ids=["qwen-off", "qwen-low", "qwen-high", "none-off", "none-low"],
)
def test_provider_kwargs_is_the_curator_lanes_decision_for_one_doc(
    thinking, thinking_format, expected
):
    """The fragment the curator lane merges is decided from the stored doc alone, and
    only the qwen-plus-off pair names one. This is the service-side half of the two
    renderers: the pi lane renders the same fact into the provider file, the curator
    lane into the request body, and neither renderer invents a fact the doc does not
    carry."""
    doc = {
        "base_url": "http://host:8000/v1",
        "model": "qwen",
        "api_key": None,
        "thinking": thinking,
        "thinking_format": thinking_format,
        "context_window": WINDOW,
    }
    assert agent_auth.provider_kwargs_for(doc) == expected


@pytest.mark.asyncio
async def test_local_credential_none_when_absent(monkeypatch):
    async def no_cred(_uid, _provider=None):
        return None

    monkeypatch.setattr(agent_auth, "_get_credential", no_cred)
    assert await agent_auth.local_credential(uuid.uuid4()) is None


@pytest.mark.asyncio
async def test_local_credential_rejects_a_non_endpoint_row(monkeypatch):
    """A local row that is not an endpoint doc means the store is corrupt —
    say so instead of returning a half-parsed doc."""

    async def wrong_kind(_uid, _provider=None):
        return {"provider": "local", "kind": "api_key", "secret": "sk-surprise"}

    monkeypatch.setattr(agent_auth, "_get_credential", wrong_kind)
    with pytest.raises(ValueError):
        await agent_auth.local_credential(uuid.uuid4())
