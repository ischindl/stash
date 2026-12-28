"""Resolve which harness + credentials a user's cloud agent runs on.

The rule (mirrors Fleet's resolveUserKey, adapted to per-user sprites):

  1. Bring-your-own: the user connected Claude Code or Codex (API key or
     OAuth) → run THAT harness with THEIR credential. Backend holds nothing.
  2. Managed: no BYO credential but Pro → opencode on OpenRouter (GLM 5.2),
     billed to us. No Anthropic key involved.
  3. Neither: raise NeedsAuth — connect a key or upgrade.

Local exec mode: a connected local endpoint runs the machine's own pi (no
injection); none connected raises NeedsAuth; a connected endpoint under a
foreign pin keeps the machine's own harness login (no injection).

Credential injection differs by kind:
  - api_key → an env var the CLI reads (ANTHROPIC_API_KEY / OPENAI_API_KEY).
  - oauth   → a credential FILE the CLI reads, written to the box before the
     turn (Claude: ~/.claude/.credentials.json + CLAUDE_CONFIG_DIR; Codex:
     ~/.codex/auth.json). The OAuth acquisition flow is a separate follow-up;
     this module already injects a stored OAuth token if one exists.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from urllib.parse import urlparse
from uuid import UUID

import httpx

from ..config import settings
from ..database import get_pool
from ..integrations.storage import _decrypt, _encrypt
from . import billing_service, llm, model_provider, sprite_service
from . import harness as harness_mod


class NeedsAuth(Exception):
    """The user has no connected agent credential and isn't on a managed tier.

    Every raise site names its own cause and remedy: this exception is caught in one
    place (`agent_schedules._dispatch_due_agent`), which logs what it caught, so a
    bare raise prints nothing and the beat blames the wrong setting (STAS-511 D10).
    """


class ProviderNotConfigured(Exception):
    """A provider this run would dial is not configured, or is refused for this
    account. The message always names the cause and what to do about it, for the
    same reason :class:`NeedsAuth` does."""


class DefaultEndpointInUse(Exception):
    """Refused to disconnect the local endpoint an account names as its default.

    Silently clearing that pointer is the quiet switch back to the cloud this account
    opted out of, so the disconnect is refused instead. The route renders it as the
    same 409 shape an agent pin is refused with."""


# provider a user connects → the harness it drives.
_PROVIDER_HARNESS = {
    "anthropic": harness_mod.CLAUDE,  # Claude Code
    "openai": harness_mod.CODEX,  # Codex
    "openrouter": harness_mod.OPENCODE,  # opencode on the user's OpenRouter key
    "local": harness_mod.PI,  # pi on the user's own OpenAI-compatible endpoint
}
# OpenRouter and local have no OAuth — API key only (local's key is optional).
_API_KEY_ONLY = {"openrouter", "local"}

# The managed agent: opencode driving OpenRouter's GLM 5.2, on our key.
MANAGED_HARNESS = harness_mod.OPENCODE

# OpenRouter load-balances GLM across many third-party hosts, each with its own
# data policy. data_collection "deny" makes OpenRouter route only to providers
# that neither retain nor train on prompts — the basis of the no-training
# guarantee we give customers, so it must ride on every managed turn.
_OPENCODE_PRIVACY_CONFIG = json.dumps(
    {
        "provider": {
            "openrouter": {
                "models": {
                    MANAGED_HARNESS.default_model: {
                        "options": {"provider": {"data_collection": "deny"}}
                    }
                }
            }
        }
    }
)


@dataclass
class RunAuth:
    harness: harness_mod.Harness
    env: dict[str, str] = field(default_factory=dict)
    # Files to write on the box before the turn: {path: contents}. For OAuth.
    files: dict[str, str] = field(default_factory=dict)
    # Local model only: the OpenAI-compatible base URL the harness dials and
    # the model id within it (both set only for the LOCAL provider's PI run).
    endpoint: str | None = None
    model: str | None = None
    # The reasoning level stored for that endpoint, carried through so the turn
    # can ask for it. Only the local lane has one; the other harnesses take
    # their thinking from their own provider, never from this field.
    thinking: str | None = None
    # The thinking format stored for that endpoint: which wire knob the box's
    # off-switch is expressed in. Only the local lane has one, beside the level.
    thinking_format: str | None = None


def costs_platform_tokens(auth: RunAuth) -> bool:
    """Does a turn running on this auth cost the platform anything it bills for?

    One question, one place, so no call site re-derives the answer from a
    provider name, a base URL, or the exec mode. Spelled positively because
    every caller wants the positive form: a metered curator run is one that
    costs the platform tokens.

    The answer rests on a bijection rather than on new state. `endpoint` is
    written by `_local_auth` and by no other constructor, and `_local_auth` is
    reached only from a credential of kind `endpoint` — `_byo_auth` for the
    `local` provider, or `_pinned_auth`, which refuses any credential that is
    not an endpoint row, so a pinned lane is always a local lane. A run with
    `endpoint is None` therefore dials a harness the platform funds, and a run
    with an endpoint dials the customer's own OpenAI-compatible server: the
    platform's cost there is the turn machinery, not the tokens, and the
    curator allowance exists to ration tokens.

    The one lane that looks like a counterexample is not: in local exec mode a
    connected endpoint under a foreign pin resolves to `CLAUDE` with no endpoint
    (`resolve`), because the turn rides the machine's own provider login rather
    than the customer's endpoint doc. That answer is metered here and is metered
    today, so the definition changes no behaviour on it.
    """
    return auth.endpoint is None


# What a user typed into the base URL field, refused. The test-connection route
# answers with this same string so the form cannot learn two different messages
# for one mistake.
LOCAL_BASE_URL_HINT = (
    "base_url must be an absolute http(s) URL your cloud computer can reach "
    "(e.g. http://your-host:11434/v1)"
)

# Same reason as the base-URL hint above: the route that sets the level and the
# form that calls it must not learn two different messages for one mistake.
LOCAL_THINKING_HINT = "thinking must be one of: " + ", ".join(model_provider.THINKING_LEVELS)

# Same reason again: the connect form, the format setter's route and the reader's
# refusal must all speak with one voice about the format.
LOCAL_THINKING_FORMAT_HINT = "thinking_format must be one of: " + ", ".join(
    model_provider.THINKING_FORMATS
)

# How big a box's window is, and how much of it a turn may spend.
#
# `pi` reads `contextWindow` as the model's size and spends `maxTokens` as the request's
# output ceiling, which is what bounds a turn's reasoning phase. The window therefore has
# one source: the number the endpoint's owner states, stored on that endpoint's row. The
# ceiling is derived from it instead of being a second constant that can disagree with
# the first. Each figure names where it came from, because a bare number in a comment
# about measurements is a claim nobody owns:
#   settings.LOCAL_OUTPUT_CEILING_TOKENS -- deployment-configurable (STAS-570): the
#     ceiling a local turn may spend. The default is the 8192 Stash shipped; raising
#     it is per-deployment operator config via env, never by editing code. The
#     operator raised the founder box's value 2026-12-28 per STAS-569: part turns
#     died with finish_reason=length, output=1 / reasoning=8191/8192, and that box
#     now serves Mistral, where the Qwen `enable_thinking` knob is structurally
#     unavailable (HTTP 400 "chat_template is not supported for Mistral tokenizers")
#     — so the ceiling is the lever. The history stays on record beside it: raising
#     the ceiling was once refused by an empty feasible set (STAS-455 /
#     `step2-ceiling-decision`, which measured that deployment's wall-feasible
#     maximum below the smallest ceiling it considered workable); the 2026-12-28
#     operator decision supersedes that record for the founder deployment via env,
#     not by editing code. Those are that record's figures, cited by card and
#     document key, not this card's.
#   ANSWER_ROOM_TOKENS -- the output a reasoning phase is not allowed to take. The same
#     figure is pi's own `MIN_ANSWER_TOKENS` in the arithmetic STAS-455 /
#     `step2-ceiling-decision` cites: corroboration by key, not a measurement taken here.
#   MIN_CONTEXT_WINDOW_TOKENS -- arithmetic rather than a figure: two answer rooms, so
#     the derived ceiling can never fall below one answer room.
ANSWER_ROOM_TOKENS = 1024
MIN_CONTEXT_WINDOW_TOKENS = 2 * ANSWER_ROOM_TOKENS

# Same reason as the two hints above: the routes that store a window and the form that
# calls them must not learn two different messages for one mistake. The floor is named
# through the constant so the words and the check cannot drift apart.
LOCAL_CONTEXT_WINDOW_HINT = (
    "context_window must be a whole number of tokens your model server was configured "
    f"for, at least {MIN_CONTEXT_WINDOW_TOKENS} (e.g. 32768)"
)

# The local endpoint probe: one GET of the endpoint's own model listing proves
# the server answers and, with a key attached, that the key is accepted. Both
# probes — the sprite's turn-time preflight and the Settings pre-save test —
# share this URL shape and this time budget.
LOCAL_PROBE_SUFFIX = "/models"
LOCAL_PROBE_TIMEOUT_S = 5.0


def local_probe_url(base_url: str) -> str:
    """The model listing for a base URL (http://host:11434/v1 → …/v1/models)."""
    return base_url.rstrip("/") + LOCAL_PROBE_SUFFIX


def local_endpoint_doc(
    base_url: str,
    model: str,
    context_window: int,
    api_key: str | None = None,
    thinking: str = model_provider.THINKING_OFF,
    *,
    thinking_format: str,
) -> dict:
    """The validated local endpoint form as a doc: the base URL the box dials,
    the model id on it, an optional key, the reasoning level to ask it for, and
    the format that box's off-switch is expressed in.

    One validation surface for every place that takes these values — the
    personal connect, the workspace connect, and the pre-save test — so all of
    them refuse bad input with the same words, and every doc that can exist carries
    all six keys: base URL, model, window, key, level, format. There is no doc shape without
    `thinking`, without `context_window`, or without `thinking_format`: the reader refuses
    one, so a writer that could produce any of them is a bug, not a legacy path.

    `context_window` is required and has no default, because it is a property of the box
    that only its owner knows: a default here would be the invented number this setting
    replaced, arriving on the wire as a request the server cannot serve. The floor is
    checked HERE and nowhere else, so a sub-floor pair can never be stored and the reader
    needs no second arithmetic gate to fall out of agreement with.

    `thinking_format` is required and has no default for the same reason `context_window`
    has none: it is a fact about the box that only its owner knows, stated at connect and
    never detected. `none` is the owner's assertion that this box exposes no knob this
    product can drive - not an absence, not a default, and not a fallback.

    `thinking` defaults to `off` only for the places that create an endpoint
    without being asked for a level (connect, and the pre-save test, which dials
    the box and changes nothing). It is never a repair applied while reading a
    stored doc — see `_local_credential_doc`.

    Raises ValueError with a user-facing detail on bad input; the endpoints map
    it to a 400.
    """
    base_url = base_url.strip()
    model = model.strip()
    parsed = urlparse(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(LOCAL_BASE_URL_HINT)
    if not model:
        raise ValueError("model is required for the local endpoint")
    # `bool` is an `int` in Python, so it is refused by name instead of being stored as
    # a window of one token.
    if (
        isinstance(context_window, bool)
        or not isinstance(context_window, int)
        or context_window < MIN_CONTEXT_WINDOW_TOKENS
    ):
        raise ValueError(LOCAL_CONTEXT_WINDOW_HINT)
    if thinking not in model_provider.THINKING_LEVELS:
        raise ValueError(LOCAL_THINKING_HINT)
    if thinking_format not in model_provider.THINKING_FORMATS:
        raise ValueError(LOCAL_THINKING_FORMAT_HINT)
    return {
        "base_url": base_url,
        "model": model,
        "context_window": context_window,
        "api_key": (api_key or "").strip() or None,  # keyless endpoints are common
        "thinking": thinking,
        "thinking_format": thinking_format,
    }


def local_endpoint_secret(
    base_url: str,
    model: str,
    context_window: int,
    api_key: str | None = None,
    thinking: str = model_provider.THINKING_OFF,
    *,
    thinking_format: str,
) -> str:
    """The stored doc for a local endpoint credential — an endpoint, not a bare
    key. Shared by the personal and the workspace connect endpoints so both
    validate and store one shape.
    """
    return json.dumps(
        local_endpoint_doc(
            base_url, model, context_window, api_key, thinking, thinking_format=thinking_format
        )
    )


def endpoint_name(base_url: str) -> str:
    """The name an endpoint gets when its owner did not name it himself.

    The host of the box is the part of ``http://box-one:11434/v1`` a person uses
    to say which machine he means, so it is what the Settings list shows him for
    an unnamed endpoint. Derived from the base URL on connect and never
    maintained as a second copy afterwards.
    """
    host = urlparse(base_url).hostname
    if not host:
        raise ValueError(LOCAL_BASE_URL_HINT)
    return host


def _probe_models(body: str) -> list[str] | None:
    """The model ids of an OpenAI-shaped /models body, or None when the body is
    not that shape — a proxy's HTML landing page answers 200 and must not be
    reported as a working endpoint."""
    try:
        payload = json.loads(body)
    except ValueError:
        return None
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        return None
    return [m["id"] for m in data if isinstance(m, dict) and isinstance(m.get("id"), str)]


def _probe_snippet(text: str, limit: int) -> str:
    """The provider's answer, whitespace-collapsed and capped, so a proxy's full
    HTML page never lands in the Settings form."""
    return " ".join(text.split())[:limit] or "(empty body)"


async def probe_local_endpoint(base_url: str, api_key: str | None) -> dict:
    """Dial the user's endpoint from the backend and report what it answered.

    The same request the sprite's turn-time preflight makes, with the candidate
    key attached — which is why it exists: the preflight can only prove reachability
    after a sprite exists, one turn too late. The endpoint's own words are returned
    because they are the only part that names the failure (LiteLLM says
    token_not_found_in_db where the HTTP layer says merely 401).

    Never reads or writes a stored credential: it tests exactly what it is given.
    """
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        async with httpx.AsyncClient(timeout=LOCAL_PROBE_TIMEOUT_S, follow_redirects=False) as http:
            response = await http.get(local_probe_url(base_url), headers=headers)
    except httpx.TimeoutException:
        return {
            "ok": False,
            "http_status": None,
            "error_detail": f"timed out after {LOCAL_PROBE_TIMEOUT_S:g}s",
        }
    except httpx.HTTPError as e:
        return {
            "ok": False,
            "http_status": None,
            "error_detail": f"connection failed: {e}",
        }

    status = response.status_code
    body = response.text
    if 300 <= status < 400:
        return {
            "ok": False,
            "http_status": status,
            "error_detail": f"redirected to {response.headers.get('location', '?')} — a "
            "model endpoint must answer directly",
        }
    if 200 <= status < 300:
        models = _probe_models(body)
        if models is not None:
            return {"ok": True, "http_status": status, "models": models}
        return {
            "ok": False,
            "http_status": status,
            "error_detail": 'expected an OpenAI model list ({"data": [...]}), got: '
            + _probe_snippet(body, 400),
        }
    return {"ok": False, "http_status": status, "error_detail": _probe_snippet(body, 500)}


async def _get_credential(user_id: UUID, provider: str | None = None) -> dict | None:
    """The user's connected credential. With `provider`, only that one (so an
    agent's model override selects a specific connected harness).

    The id travels because it is what an agent pins: a turn that resolved a
    credential has to be able to say which row it used. Several rows can now
    answer one provider — every local box the user connected — so the OLDEST is
    the default: the single row a one-endpoint account already had, which is why
    today's behaviour is unchanged for him. `id` breaks a created_at tie so the
    answer never depends on the storage order.
    """
    row = await get_pool().fetchrow(
        "SELECT id, provider, name, kind, secret_enc, models_json_enc FROM user_agent_credentials "
        "WHERE user_id = $1 AND ($2::text IS NULL OR provider = $2) "
        "ORDER BY created_at, id LIMIT 1",
        user_id,
        provider,
    )
    return _credential(row)


async def _get_credential_by_id(user_id: UUID, credential_id: UUID) -> dict | None:
    """One credential by id, scoped to its owner: a pin naming somebody else's
    endpoint reads as not-found, never as a credential to borrow."""
    row = await get_pool().fetchrow(
        "SELECT id, provider, name, kind, secret_enc, models_json_enc FROM user_agent_credentials "
        "WHERE id = $1 AND user_id = $2",
        credential_id,
        user_id,
    )
    return _credential(row)


def _credential(row) -> dict | None:
    if row is None:
        return None
    return {
        "id": row["id"],
        "provider": row["provider"],
        "name": row["name"],
        "kind": row["kind"],
        "secret": _decrypt(row["secret_enc"]),
        # NULL until the user stores their own pi models.json in Settings.
        "models_json": _decrypt(row["models_json_enc"]),
    }


async def store_credential(user_id: UUID, provider: str, kind: str, secret: str, name: str) -> UUID:
    """Connect a credential and return the row id an agent can pin.

    A local endpoint is a BOX, so connecting one APPENDS: the founder runs
    several at once, and overwriting the previous one — which is what the old
    (user_id, provider) key made connect do — threw away his other machines. The
    key providers keep connect's exact old semantics, a reconnect overwriting,
    through the partial unique index that covers only them.
    """
    if provider not in _PROVIDER_HARNESS:
        raise ValueError(f"unknown provider: {provider}")
    if kind not in ("api_key", "oauth", "endpoint"):
        raise ValueError(f"unknown credential kind: {kind}")
    if kind == "oauth" and provider in _API_KEY_ONLY:
        raise ValueError(f"{provider} does not support OAuth")
    # An endpoint credential is the local model's base URL + model doc — nothing
    # else has that shape.
    if kind == "endpoint" and provider != "local":
        raise ValueError(f"{provider} does not support endpoint credentials")
    if kind == "endpoint":
        return await get_pool().fetchval(
            "INSERT INTO user_agent_credentials (user_id, provider, kind, secret_enc, name) "
            "VALUES ($1, $2, $3, $4, $5) RETURNING id",
            user_id,
            provider,
            kind,
            _encrypt(secret),
            name,
        )
    return await get_pool().fetchval(
        "INSERT INTO user_agent_credentials (user_id, provider, kind, secret_enc, name) "
        "VALUES ($1, $2, $3, $4, $5) "
        "ON CONFLICT (user_id, provider) WHERE provider <> 'local' DO UPDATE "
        "SET kind = EXCLUDED.kind, secret_enc = EXCLUDED.secret_enc, created_at = now() "
        "RETURNING id",
        user_id,
        provider,
        kind,
        _encrypt(secret),
        name,
    )


async def list_connected(user_id: UUID) -> list[str]:
    """Which providers this user has something connected.

    DISTINCT because a local endpoint is now one row per box: several boxes are
    still one connected provider, and 'local' repeated three times is a lie about
    what the user has.
    """
    rows = await get_pool().fetch(
        "SELECT DISTINCT provider FROM user_agent_credentials WHERE user_id = $1", user_id
    )
    return [r["provider"] for r in rows]


async def local_credential(user_id: UUID) -> dict | None:
    """The stored local endpoint doc of the box a run resolves to by default, or
    None when none is connected.

    The one credential the API hands back: the doc is the user's own endpoint
    config — base URL, model id, and the key to their own server — which the
    Settings form needs to show the key it holds and to prefill a reconnect.
    Another provider's secret never travels this path.

    It reads through the account's default pointer rather than creation order, so the
    key the Settings screen reveals is the key the next turn dials. Two boxes can
    carry one address, so "the oldest" and "the default" are different rows -- which is
    why the answer carries the row's own `credential_id`: a key revealed to the screen
    is attributed to the row it came from, never to an address two rows may share.
    """
    cred = await _default_credential(user_id)
    if cred is None:
        cred = await _get_credential(user_id, "local")
    if cred is None:
        return None
    if cred["kind"] != "endpoint":
        raise ValueError(f"local credential has unexpected kind: {cred['kind']}")
    return {**_local_credential_doc(cred), "credential_id": str(cred["id"])}


async def local_endpoint_for_id(user_id: UUID, credential_id: UUID) -> dict:
    """The stored endpoint doc of exactly one pinned endpoint.

    The read behind a scoped run whose agent row names a box: the caller gets
    the same doc :func:`local_credential` returns, without the storage-order
    guess. The failures are RuntimeError, as in :func:`_pinned_auth` — the row
    was saved with this id, so a pin that no longer resolves is a broken
    reference to repair, not a connect prompt to answer."""
    cred = await _get_credential_by_id(user_id, credential_id)
    if cred is None:
        raise RuntimeError(f"agent credential_id {credential_id} is not a credential of this user")
    if cred["kind"] != "endpoint":
        raise RuntimeError(
            f"agent credential_id {credential_id} is a {cred['provider']} key, not a local endpoint"
        )
    return _local_credential_doc(cred)


async def delete_credential(user_id: UUID, provider: str) -> None:
    """Disconnect a key provider. 'local' is refused rather than guessed: with
    several endpoints connected, a provider name no longer names one row to
    remove, and silently picking the oldest would delete a box he did not point
    at. Disconnect an endpoint by id with :func:`delete_endpoint`.
    """
    if provider == "local":
        raise ValueError("a local endpoint is disconnected by id, not by provider name")
    await get_pool().execute(
        "DELETE FROM user_agent_credentials WHERE user_id = $1 AND provider = $2",
        user_id,
        provider,
    )


async def default_credential_id(user_id: UUID) -> UUID | None:
    """The raw pointer: the endpoint row this account named as its default, or None.

    The ONLY reader of `users.default_local_credential_id` outside this module, and
    the one place the answer is never re-derived from credential creation order. NULL
    is a real answer — it means the account marked nothing and keeps today's
    resolution on every lane.
    """
    value = await get_pool().fetchval(
        "SELECT default_local_credential_id FROM users WHERE id = $1", user_id
    )
    return None if value is None else UUID(str(value))


async def _default_credential(user_id: UUID) -> dict | None:
    """The credential ROW the default pointer names, or None when none is marked.

    The row rather than the doc, because the harness lane needs the row's
    `models_json` override too; :func:`default_local_endpoint` is the doc form the
    completion lanes call. A pointer that no longer resolves is a broken reference,
    refused with its own id rather than answered by some other box.
    """
    credential_id = await default_credential_id(user_id)
    if credential_id is None:
        return None
    cred = await _get_credential_by_id(user_id, credential_id)
    if cred is None:
        raise RuntimeError(
            f"default_local_credential_id {credential_id} names no credential of this user"
        )
    if cred["kind"] != "endpoint":
        raise RuntimeError(
            f"default_local_credential_id {credential_id} is a {cred['provider']} key, "
            "not a local endpoint"
        )
    return cred


async def default_local_endpoint(user_id: UUID) -> dict | None:
    """The stored endpoint doc of the box this account named, or None for no default."""
    credential_id = await default_credential_id(user_id)
    if credential_id is None:
        return None
    return await local_endpoint_for_id(user_id, credential_id)


async def set_default_local_credential(user_id: UUID, credential_id: UUID | None) -> UUID | None:
    """Mark one local endpoint as this account's default, or clear the mark.

    The one writer, so the validation is in one place: a non-null id must resolve to
    a local endpoint row of this user, by the checks
    :func:`local_endpoint_for_id` already performs, or the write is refused. Setting
    and clearing share this codepath because they are one choice with two values.

    Raises LookupError for an id that is not this user's local endpoint — a key
    provider's row included, since it names no box to dial.
    """
    if credential_id is None:
        await get_pool().execute(
            "UPDATE users SET default_local_credential_id = NULL WHERE id = $1", user_id
        )
        return None
    row = await get_pool().fetchrow(
        "SELECT id FROM user_agent_credentials "
        "WHERE id = $1 AND user_id = $2 AND provider = 'local' AND kind = 'endpoint'",
        credential_id,
        user_id,
    )
    if row is None:
        raise LookupError("no such local endpoint")
    await get_pool().execute(
        "UPDATE users SET default_local_credential_id = $2 WHERE id = $1", user_id, credential_id
    )
    return credential_id


async def require_answered_box(base_url: str, api_key: str | None) -> None:
    """One knock on a named address, refused in that box's own transport words.

    Every lane that dials an address the code was handed rather than a credential row
    arrives here: an account's default box and the endpoint this deployment names both
    knock at this door, so their sentences cannot drift apart.
    """
    probe = await probe_local_endpoint(base_url, api_key)
    if not probe["ok"]:
        raise ProviderNotConfigured(
            f"Local model endpoint {base_url} is not answering: {probe['error_detail']}"
        )


async def require_answered_endpoint(doc: dict) -> dict:
    """Knock once on a box this account named, and refuse in its own transport words.

    One wording shared by the scoped completion lane and the harness lane so the two
    cannot drift apart: a flagged account whose box is off gets the same sentence from
    either, and gets a refusal rather than a run on the backend's key (operator ruling
    R1). Nothing here tries a second provider, and no cloud request is made.
    """
    await require_answered_box(doc["base_url"], doc["api_key"])
    return doc


async def account_route(
    user_id: UUID,
    credential_id: UUID | None = None,
    model_id: str | None = None,
) -> llm.Route:
    """The one provider this account's backend-side run completes on.

    An account that named a box never reaches the backend's key: the named box (or,
    when the agent row pins one, the pinned box — still a box, never a cloud provider)
    answers, and a box that does not answer is a refusal. An account that named
    nothing keeps the hosted product's precedence exactly as it was: the backend's
    key, then the box its row pins, then the oldest box, then a refusal naming both
    remedies.

    Nothing here tries one provider and then the other: a run that silently changed
    providers would also silently change whose servers hold the customers'
    transcripts, which is the one thing this path exists to control. What an agent row
    may say is WHICH box (`credential_id`) and which model on it — never a base URL or
    a key, which stay whatever the connect stored.
    """
    if await default_credential_id(user_id) is not None:
        doc = await _flagged_doc(user_id, credential_id)
        await require_answered_endpoint(doc)
        return llm.local_route(
            doc["base_url"], model_id or doc["model"], doc["api_key"], provider_kwargs_for(doc)
        )
    if settings.ANTHROPIC_API_KEY:
        return llm.anthropic_route()
    if credential_id is not None:
        doc = await local_endpoint_for_id(user_id, credential_id)
    else:
        doc = await local_credential(user_id)
    if doc is None:
        raise ProviderNotConfigured(
            "Scoped curation requires the backend ANTHROPIC_API_KEY, a connected local "
            "model endpoint, or SCOPED_MODEL_ENDPOINT set to the endpoint this deployment "
            "answers scoped lanes on"
        )
    await require_answered_endpoint(doc)
    return llm.local_route(
        doc["base_url"], model_id or doc["model"], doc["api_key"], provider_kwargs_for(doc)
    )


async def scoped_deployment_route() -> llm.Route | None:
    """The box this deployment named for cross-account lanes, probed once per run.

    Set means that address answers every scoped run here and no account's box is
    consulted for one. Unset means the deployment has made no such decision and the
    caller falls through to the provider it resolves today. A named box that is not
    answering raises rather than returning None: the operator's answer to "whose
    servers hold other people's content" cannot be replaced by whichever provider
    happens to be reachable (ruling R1's shape, applied one level up).
    """
    endpoint = settings.SCOPED_MODEL_ENDPOINT
    if endpoint is None:
        return None
    await require_answered_box(endpoint, settings.SCOPED_MODEL_API_KEY)
    # The deployment's named box has no credential doc: its owner stated no thinking
    # format, so there is no stored fact to render and the fragment is the empty one.
    # This is not a fallback for a missing doc — a deployment endpoint simply is not a
    # stored endpoint, and inventing a format for it would be detecting a knob nobody stated.
    return llm.local_route(endpoint, settings.SCOPED_MODEL_ID, settings.SCOPED_MODEL_API_KEY, {})


async def describe_scoped_lane(user_id: UUID) -> dict:
    """Who answers a cross-account scoped lane on this deployment right now, and why.

    Never probes and never resolves a route: this is the decision read off the
    configuration, for a surface that has to say it without dialing anyone. An endpoint
    reported as answering is not a promise that it answers. The run still knocks, and
    `test_describe_scoped_lane_agrees_with_require_route` is what keeps the two from
    disagreeing about who is next in line.

    Mirrors the real precedence exactly: the deployment's endpoint, then the account's
    mark (a refusal, in the guard's own sentence), then the deployment's cloud key, then
    the account's oldest connected box, then a refusal naming every remedy.
    """
    endpoint = settings.SCOPED_MODEL_ENDPOINT
    if endpoint is not None:
        return {
            "origin": "deployment_endpoint",
            "endpoint": endpoint,
            "model_id": settings.SCOPED_MODEL_ID,
            "detail": (
                "This deployment answers scoped curator lanes on its named endpoint "
                f"{endpoint} (model {settings.SCOPED_MODEL_ID})."
            ),
            "inherit_label": f"Default (the endpoint this deployment names: {endpoint})",
        }
    if await default_credential_id(user_id) is not None:
        # The guard's own sentence, imported where it lives so the two surfaces cannot
        # carry two copies of it. The import is function-local: scoped_curation_service
        # imports this module at module level, so a top-level import here would cycle.
        from . import scoped_curation_service

        return {
            "origin": "refused",
            "endpoint": None,
            "model_id": None,
            "detail": scoped_curation_service.cross_account_refusal("A scoped curator lane"),
            "inherit_label": (
                "Default (refused: this account's default model endpoint cannot answer "
                "cross-account content)"
            ),
        }
    if settings.ANTHROPIC_API_KEY:
        return {
            "origin": "deployment_cloud_key",
            "endpoint": None,
            "model_id": None,
            "detail": "This deployment answers scoped curator lanes on its own backend key.",
            "inherit_label": "Default (the backend's key)",
        }
    doc = await local_credential(user_id)
    if doc is not None:
        return {
            "origin": "account_endpoint",
            "endpoint": doc["base_url"],
            "model_id": doc["model"],
            "detail": (
                "Scoped curator lanes run on this account's oldest connected endpoint, "
                f"{doc['base_url']}."
            ),
            "inherit_label": "Default (this account's oldest connected endpoint)",
        }
    return {
        "origin": "refused",
        "endpoint": None,
        "model_id": None,
        "detail": (
            "Scoped curation requires the backend ANTHROPIC_API_KEY, a connected local "
            "model endpoint, or SCOPED_MODEL_ENDPOINT set to the endpoint this deployment "
            "answers scoped lanes on"
        ),
        "inherit_label": "Default (no provider configured)",
    }


async def _flagged_doc(user_id: UUID, credential_id: UUID | None) -> dict:
    """The doc of the box a flagged account dials: the pinned one if it names one,
    else the default it marked. Both are endpoints, so no cloud path opens here."""
    if credential_id is not None:
        return await local_endpoint_for_id(user_id, credential_id)
    return await default_local_endpoint(user_id)


async def delete_endpoint(user_id: UUID, credential_id: UUID) -> None:
    """Disconnect exactly one local endpoint.

    Scoped to 'local' on purpose: an id is also how a key provider's row is
    addressable, and a route that disconnects boxes must not be able to take an
    Anthropic key with it.

    Refused while the account names this box as its default: the pointer has nowhere
    honest to go (the database refuses the DELETE too, by an FK with no
    `ON DELETE SET NULL`), and clearing it here would be the quiet switch back to the
    cloud the account turned off.
    """
    if await default_credential_id(user_id) == credential_id:
        raise DefaultEndpointInUse(
            f"endpoint {credential_id} is this account's default model endpoint; "
            "clear the default before disconnecting it"
        )
    await get_pool().execute(
        "DELETE FROM user_agent_credentials WHERE id = $1 AND user_id = $2 AND provider = 'local'",
        credential_id,
        user_id,
    )


async def list_local_endpoints(user_id: UUID) -> list[dict]:
    """Every local model endpoint this user has connected, oldest first.

    What the Settings list needs to name and choose a box: id, name, base URL,
    and the model ids read LIVE from the box itself. A box that is not
    answering still appears — with models: [] and a probe_error naming why —
    so a rebooting machine reads as down, not as deleted, and one silent box
    never blanks the others' listings. Every box is knocked on at the same
    instant, so the listing costs the slowest box, never the sum. The key
    never travels this path: it stays inside the encrypted doc and only ever
    knocks on its own box.
    """
    rows = await get_pool().fetch(
        "SELECT id, name, secret_enc FROM user_agent_credentials "
        "WHERE user_id = $1 AND provider = 'local' ORDER BY created_at, id",
        user_id,
    )
    docs = [_local_credential_doc({"secret": _decrypt(row["secret_enc"])}) for row in rows]
    probes = await asyncio.gather(
        *(probe_local_endpoint(doc["base_url"], doc["api_key"]) for doc in docs)
    )
    entries = []
    for row, doc, probe in zip(rows, docs, probes):
        entry = {
            "id": row["id"],
            "name": row["name"],
            "base_url": doc["base_url"],
            # The stored level, so the Settings row can show and change the box it
            # is describing. What the endpoint thinks is a property of the box, so
            # it belongs on the row that names the box — not on the agent that runs
            # on it, and not on the model id, which is an opaque string here.
            "thinking": doc["thinking"],
            # The format its owner stated: how this box's off-switch is expressed on
            # the wire. Reported on the row that names the box for the same reason the
            # level is — a control the Settings row shows must be a control the row's
            # own doc carries.
            "thinking_format": doc["thinking_format"],
            # The window its owner stated, reported on the row that names the box: it is
            # the number that box's next turn is built from, and the only one he can fix.
            "context_window": doc["context_window"],
            "models": [],
        }
        if probe["ok"]:
            entry["models"] = probe["models"]
        else:
            entry["probe_error"] = probe["error_detail"]
        entries.append(entry)
    return entries


async def get_local_endpoint(user_id: UUID, credential_id: UUID) -> dict | None:
    """One endpoint in the same shape as :func:`list_local_endpoints`, or None
    when it is not this user's local endpoint at all."""
    row = await get_pool().fetchrow(
        "SELECT id, name, secret_enc FROM user_agent_credentials "
        "WHERE id = $1 AND user_id = $2 AND provider = 'local'",
        credential_id,
        user_id,
    )
    if row is None:
        return None
    return _endpoint_summary(row["id"], row["name"], row["secret_enc"])


def _endpoint_summary(credential_id: UUID, name: str, secret_enc) -> dict:
    doc = _local_credential_doc({"secret": _decrypt(secret_enc)})
    return {
        "id": credential_id,
        "name": name,
        "base_url": doc["base_url"],
        "thinking": doc["thinking"],
        "thinking_format": doc["thinking_format"],
        "context_window": doc["context_window"],
        "models": doc.get("models") or [doc["model"]],
    }


async def probe_stored_endpoint(user_id: UUID, credential_id: UUID) -> dict | None:
    """Re-dial one STORED box with the key stored for it, and report exactly what
    :func:`probe_local_endpoint` saw — or None when the id is not this user's
    local endpoint at all.

    This is the by-id sibling of :func:`list_local_endpoints`: the list knocks on
    every box at once so a page load is as fresh as the slowest box, while this
    re-checks one box on demand. The dial belongs here because the stored key
    never travels to the browser — a client that probed a keyed box itself would
    dial it keyless and report a healthy endpoint as an auth failure.

    Scoped to 'local' exactly as :func:`delete_endpoint` scopes it: an id is also
    how a key provider's row is addressable, and a route that dials boxes must
    not be able to reach an Anthropic key. Nothing is written, and no part of the
    secret rides back out in the answer.
    """
    row = await get_pool().fetchrow(
        "SELECT secret_enc FROM user_agent_credentials "
        "WHERE id = $1 AND user_id = $2 AND provider = 'local'",
        credential_id,
        user_id,
    )
    if row is None:
        return None
    doc = json.loads(_decrypt(row["secret_enc"]))
    return await probe_local_endpoint(doc["base_url"], doc["api_key"])


async def resolve(
    user_id: UUID,
    prefer_provider: str | None = None,
    credential_id: UUID | None = None,
    model_id: str | None = None,
) -> RunAuth:
    """The harness + credential injection for this user's next turn.

    `prefer_provider` is an agent's model override: if the user has that
    provider's credential, run it; a managed OpenRouter preference on Pro uses
    the managed GLM. Falls back to the user's default resolution otherwise.
    `model_id` picks a model *within* the local provider's endpoint (the
    connect doc carries the default); naming one for any other provider fails
    loud — non-local credentials are a key, not an endpoint with a model list.
    `credential_id` names WHICH local endpoint to dial. Without it, 'local' means the
    oldest one connected — unless the account marked a default, which then names the
    box for every turn it takes; with it, exactly that box, and nothing else about
    resolution changes.

    The pin arrives here as one value because a run has one endpoint, not one
    endpoint per phase: a two-phase curator's digest and writer turns both dial
    the box its row names, and only `model_id` differs between them. That is why
    an agent carries a credential id and no per-phase endpoint field.

    In local exec mode a connected local endpoint still resolves to pi: its
    credential is self-contained (base URL + model), so no sprite is needed —
    and the turn runs against the simulated box's home, isolated from the
    developer's own pi config.
    """
    if credential_id is not None:
        return await _pinned_auth(user_id, credential_id, prefer_provider, model_id)

    # An account that marked a default answers here, ahead of the exec-mode branch,
    # the preferred-provider branch, and the oldest-credential fallback below: the
    # flag turns the cloud default off for that account, so creation order can never
    # rescue one of its turns into a cloud credential, and `_managed` is unreachable
    # from it (operator rulings R1, R5).
    if await default_credential_id(user_id) is not None:
        return await _default_auth(user_id, prefer_provider, model_id)

    # Local mode: a connected local endpoint runs on the machine's own pi —
    # its credential is self-contained. With nothing connected, fail loud
    # (STAS-131) instead of riding the machine's unauthenticated login; a
    # connected local endpoint under a foreign pin keeps that machine login.
    if settings.AGENT_EXEC_MODE == "local":
        local_cred = await _get_credential(user_id, "local")
        if local_cred is None:
            # The old silent CLAUDE fallback crashed on boxes without the
            # binary and masked the missing credential row (STAS-131).
            raise NeedsAuth(
                "this deployment execs agent turns locally (AGENT_EXEC_MODE=local), which needs "
                "a connected local model endpoint: connect one under Settings, Cloud agent model"
            )
        if prefer_provider in (None, "local"):
            return _local_auth(
                local_cred, home=str(sprite_service.local_box_home()), model_override=model_id
            )
        if model_id:
            raise ValueError("model_id only applies to the local provider")
        return RunAuth(harness=harness_mod.CLAUDE)

    if prefer_provider:
        cred = await _get_credential(user_id, prefer_provider)
        if cred is not None:
            return _byo_auth(cred, model_id=model_id)
        # Preferred managed OpenRouter with no BYO key → managed GLM (Pro gate).
        if prefer_provider == "openrouter":
            return await _managed(user_id)
        # The agent explicitly picked a model the user hasn't connected — fail
        # loud rather than silently running a different harness.
        raise NeedsAuth(
            f"this agent pins the {prefer_provider} provider, which this account has not "
            "connected: connect that credential or change the agent's model provider"
        )

    cred = await _get_credential(user_id)
    if cred is not None:
        return _byo_auth(cred, model_id=model_id)
    return await _managed(user_id)


async def _default_auth(
    user_id: UUID, prefer_provider: str | None, model_id: str | None
) -> RunAuth:
    """Every turn of an account that marked a default: that box, or a refusal.

    Three ways out of here and none of them is a cloud provider (ruling R1): the box
    answers, or the account is told which conflict stands and how to lift it. The probe
    is paid before the turn is accepted, exactly as the scoped lane pays it, so a beat
    never dispatches a run onto a powered-off endpoint.
    """
    cred = await _default_credential(user_id)
    # A sprite dials the stored base_url, so a LAN-only box is unreachable from Fly,
    # and AGENT_EXEC_MODE is a deployment fact the account cannot change. Refusing the
    # dispatch is the only honest answer: accepting one would put this account's turn on
    # a machine that cannot reach its box (ruling 7).
    if settings.AGENT_EXEC_MODE != "local":
        raise ProviderNotConfigured(
            f"this account defaults to its own local model endpoint, but this deployment "
            f"execs agent turns on sprites (AGENT_EXEC_MODE={settings.AGENT_EXEC_MODE}) and "
            "a sprite cannot reach a LAN-only address: run this stack with "
            "AGENT_EXEC_MODE=local, or clear the account's default model endpoint"
        )
    if prefer_provider not in (None, "local"):
        raise ProviderNotConfigured(
            f"this agent pins the {prefer_provider} provider, but its account defaults to a "
            "local model endpoint, which switches the cloud providers off for that account. "
            "Unpin this agent's model provider, or clear the account's default model endpoint"
        )
    await require_answered_endpoint(_local_credential_doc(cred))
    return _local_auth(cred, home=str(sprite_service.local_box_home()), model_override=model_id)


async def _pinned_auth(
    user_id: UUID, credential_id: UUID, prefer_provider: str | None, model_id: str | None
) -> RunAuth:
    """Run on exactly one local endpoint, the one the agent's row names.

    Which box is answered by the id alone — never by the model id, never by
    storage order — so a curator pinned to a newer machine cannot have its
    digest summarised on an older one. The failures are RuntimeError rather than
    NeedsAuth because nothing here is a user action waiting to happen: the row
    was saved, so a pin that no longer resolves is a broken reference to fix.
    """
    cred = await _get_credential_by_id(user_id, credential_id)
    if cred is None:
        raise RuntimeError(f"agent credential_id {credential_id} is not a credential of this user")
    if cred["kind"] != "endpoint":
        raise RuntimeError(
            f"agent credential_id {credential_id} is a {cred['provider']} key, not a local endpoint"
        )
    if prefer_provider not in (None, "local"):
        raise ValueError(f"credential_id pins a local endpoint; it cannot run as {prefer_provider}")
    if await default_credential_id(user_id) is not None:
        # The account switched its cloud providers off, so a run about to dial a box
        # proves that box answers first (ruling R1). An account with no default pays no
        # new probe: nothing about its resolution changed.
        await require_answered_endpoint(_local_credential_doc(cred))
    home = (
        str(sprite_service.local_box_home())
        if settings.AGENT_EXEC_MODE == "local"
        else _SPRITE_HOME
    )
    return _local_auth(cred, home=home, model_override=model_id)


async def _managed(user_id: UUID) -> RunAuth:
    """The managed agent: opencode on OpenRouter GLM, Pro only."""
    if not await billing_service.is_pro(user_id):
        raise NeedsAuth(
            "no agent credential is connected for this account and it is not on a managed "
            "tier: connect a model credential or upgrade"
        )
    key = settings.OPENROUTER_API_KEY
    if not key:
        # Names the setting it needs, because on an installation with no billing this
        # is the only refusal left, and "not configured" is not something an operator
        # can act on from a log line or an agent row.
        raise ProviderNotConfigured(
            "The managed model lane requires the backend OPENROUTER_API_KEY"
        )
    return RunAuth(
        harness=MANAGED_HARNESS,
        env={model_provider.OPENROUTER.env_var: key},
        files={f"{_SPRITE_HOME}/.config/opencode/opencode.json": _OPENCODE_PRIVACY_CONFIG},
    )


def _byo_auth(cred: dict, model_id: str | None = None) -> RunAuth:
    if cred["provider"] == "local":
        return _local_auth(cred, model_override=model_id)
    if model_id:
        raise ValueError("model_id only applies to the local provider")
    harness = _PROVIDER_HARNESS[cred["provider"]]
    if cred["kind"] == "api_key":
        return RunAuth(harness=harness, env={harness.provider.env_var: cred["secret"]})

    # OAuth: the CLI reads a credential file, not an env var.
    if harness is harness_mod.CLAUDE:
        config_dir = f"{_SPRITE_HOME}/.claude"
        return RunAuth(
            harness=harness,
            env={"CLAUDE_CONFIG_DIR": config_dir},
            files={f"{config_dir}/.credentials.json": cred["secret"]},
        )
    # Codex ChatGPT sign-in → ~/.codex/auth.json.
    return RunAuth(
        harness=harness,
        env={},
        files={f"{_SPRITE_HOME}/.codex/auth.json": _codex_auth_json(cred["secret"])},
    )


_SPRITE_HOME = "/home/sprite"


def _local_credential_doc(cred: dict) -> dict:
    """The stored local endpoint doc, refused unless it is the one current shape.

    Every key is required and none of them is ever invented here. A doc that predates
    `thinking` is carried forward by migration 0272, one that predates
    `context_window` by migration 0275, and one that predates
    `thinking_format` by migration 0281, so a doc missing any of them means that migration
    did not run. — running a turn whose reasoning level nobody named is the failure this
    setting exists to end, running one whose window nobody stated puts a made-up size
    on the wire and asks the box for output it cannot serve, and running one whose format
    nobody stated leaves `off` unexpressible on a box that has a knob. These refusals are
    what stop a half-migrated database running on numbers nobody chose.
    """
    doc = json.loads(cred["secret"])
    base_url = doc.get("base_url")
    model = doc.get("model")
    if not base_url or not model:
        raise ValueError("local credential is missing base_url or model")
    if "thinking" not in doc:
        raise ValueError("local credential is missing thinking (migration 0272 not applied?)")
    if doc["thinking"] not in model_provider.THINKING_LEVELS:
        raise ValueError(f"local credential thinking is not a level: {doc['thinking']!r}")
    # The window's refusal sits AFTER the level's on purpose: a doc missing both is a
    # pre-0272 row, and the test that means "the level was never stored" would otherwise
    # report the window for the wrong reason. Presence and integer-ness are checked here,
    # never the floor -- the floor belongs to `local_endpoint_doc`, and a sub-floor pair
    # can never have been stored. `bool` is an `int` in Python, so it is refused by name.
    if "context_window" not in doc:
        raise ValueError(
            f"local credential is missing context_window (migration 0275 not applied?); "
            f"{LOCAL_CONTEXT_WINDOW_HINT}"
        )
    if isinstance(doc["context_window"], bool) or not isinstance(doc["context_window"], int):
        raise ValueError(LOCAL_CONTEXT_WINDOW_HINT)
    # The format's refusal sits AFTER the window's for the same ordering reason: a doc
    # missing both window and format is a pre-0275 row, and the test that means "the
    # window was never stored" must report the window. No `doc.get("thinking_format", ...)`
    # anywhere: absence is a refusal naming the migration, never a repaired default.
    if "thinking_format" not in doc:
        raise ValueError(
            f"local credential is missing thinking_format (migration 0281 not applied?); "
            f"{LOCAL_THINKING_FORMAT_HINT}"
        )
    if doc["thinking_format"] not in model_provider.THINKING_FORMATS:
        raise ValueError(
            f"local credential thinking_format is not a format: {doc['thinking_format']!r}"
        )
    return doc


def _synthesized_models_json(
    base_url: str,
    model: str,
    context_window: int,
    key_ref: str,
    thinking: str,
    thinking_format: str,
) -> str:
    """The default pi provider config for a connected local endpoint — the
    single synthesis path, used by every turn and by the Settings reader when
    the user has not stored their own models.json.

    The two numbers come from the endpoint's own record: `context_window` is the size its
    owner stated for that box, and `maxTokens` is derived from it — the configured ceiling
    where the window leaves room for it, less the answer room where it does not (see
    settings.LOCAL_OUTPUT_CEILING_TOKENS and ANSWER_ROOM_TOKENS). Neither is a property of
    the model id or of this file any more.

    `thinking_format` decides whether this box gets a stop-thinking declaration at all,
    and the format keys are level-independent: a box that can be told to stop thinking
    can be told at every level, so they ride at `off` exactly as they ride above it.
    Only the BUDGET key is level-gated. For format `qwen` the model declares `reasoning`
    and `compat` carries pi's `qwen-chat-template` spelling at every level — the wire
    shape behind that spelling is `chat_template_kwargs {enable_thinking: ...}`, measured
    2026-12-12 (STAS-551) to be the only shape that zeroes reasoning on the founder's
    vLLM box; the top-level `enable_thinking` shape pi's plain `qwen` spelling sends is
    ignored there. For format `none` — the owner's assertion that this box exposes no
    knob — the file is identical in shape to the one Stash shipped before the level
    existed: no `reasoning` on the model, no thinking flag in `compat`, key for key.

    Above `off`, the budget key is what makes the level reach the wire at all, both
    measured off the wire rather than read off pi's schema: `pi` only computes a
    thinking budget for a model that declares `reasoning`, and it only names the
    request field when `compat` says this server takes one. `reasoning_effort`
    stays switched off by omission — no combination tried put it on the wire, and
    a vLLM box rejects it.
    """
    model_entry: dict = {
        "id": model,
        "contextWindow": context_window,
        # Derived, never a second constant: the ceiling a box is asked for can never
        # exceed what its own stated window leaves after the answer room.
        "maxTokens": min(settings.LOCAL_OUTPUT_CEILING_TOKENS, context_window - ANSWER_ROOM_TOKENS),
    }
    compat: dict = {
        # Ollama-style servers reject OpenAI's developer role and
        # reasoning_effort; these flags keep pi off both.
        "supportsDeveloperRole": False,
        "supportsReasoningEffort": False,
    }
    if thinking_format == model_provider.THINKING_FORMAT_QWEN:
        # Level-independent: the declaration says this box CAN be told to stop,
        # which is true at every level. pi's qwen-chat-template branch turns it into
        # chat_template_kwargs {enable_thinking: <the level asked>}, false at `off`.
        model_entry["reasoning"] = True
        compat["thinkingFormat"] = model_provider.PI_QWEN_COMPAT_THINKING_FORMAT
    if thinking != model_provider.THINKING_OFF:
        model_entry["reasoning"] = True
        compat["supportsThinkingTokenBudget"] = True
    return json.dumps(
        {
            "providers": {
                "local": {
                    "baseUrl": base_url,
                    "api": "openai-completions",
                    "apiKey": key_ref,
                    "compat": compat,
                    "models": [model_entry],
                }
            }
        },
        indent=2,
    )


def provider_kwargs_for(doc: dict) -> dict:
    """The chat-completions body fragment the curator lane merges for this doc.

    The single decision function for the non-pi lane: `qwen` plus `off` returns
    `{"chat_template_kwargs": {"enable_thinking": False}}` — the wire shape measured
    2026-12-12 (STAS-551, founder box) to zero the reasoning that otherwise ate the
    whole output budget (intake A/B: 427-600 reasoning tokens of 600 with zero useful
    tokens, versus reasoning_tokens 0 and 277-326 useful tokens with the fragment).
    Every other (format, level) pair returns `{}`: above `off` the pi lane's budget
    arithmetic is pi's to do, and a second copy of those numbers here would be invented
    constants; for a `none` box the owner has said there is no knob, and merging anything
    would be this product claiming a control the owner denied.

    A decided dict, not a string fallback: the two lanes speak two protocols and each
    renders the one stored fact into its own wire shape — two renderers, one source of
    truth. Neither renderer branches on an unknown format value because the validator
    upstream refuses one.
    """
    if (
        doc["thinking_format"] == model_provider.THINKING_FORMAT_QWEN
        and doc["thinking"] == model_provider.THINKING_OFF
    ):
        return {"chat_template_kwargs": {"enable_thinking": False}}
    return {}


def endpoint_origin(url: str) -> tuple[str, str, int]:
    """The (scheme, host, port) a request to `url` reaches, or a refusal.

    Unknown is a refusal and never a substitute: an address with no scheme, no host, or a
    scheme that is not http(s) names no machine, and this answer is the only thing that
    decides whether a stored key may ride. The scheme's default port is filled in so `box`
    and `box:80` are one destination while `box:8080` is another, and scheme case plus host
    case come out equal because parsing lowercases both.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ProviderNotConfigured(f"model endpoint {url!r} names no address to send to")
    default_port = 443 if parsed.scheme == "https" else 80
    return parsed.scheme, parsed.hostname, parsed.port or default_port


def require_credential_destination(doc: dict, models_json: str) -> None:
    """Refuse to hand this credential's key to a host its owner did not name.

    One rule at the one moment it matters: the key of a stored endpoint doc is exported to
    the harness only when every baseUrl in the provider config about to be written reaches
    the origin stored in that same doc. A file naming another origin is refused, not
    rewritten and not run keyless, because silently changing where the key goes is the
    failure this guard exists to end. A keyless endpoint has no Stash secret here to protect
    and is left exactly as shipped. A provider entry naming no baseUrl claims no
    destination, and an unknown destination is a refusal here exactly as an unparseable
    address already is: Settings will store such bytes, because the check that guards the
    store only asks that they parse, but no key rides toward a destination nobody named.
    The providers mapping is indexed, not defended: parse-don't-validate is this file's own
    rule (see `save_local_models_json`), so a stored file shaped wrong is a crash with a
    traceback, never a silent pass.
    """
    if not doc.get("api_key"):
        return
    stored_origin = endpoint_origin(doc["base_url"])
    providers = json.loads(models_json)["providers"]
    for provider_id, provider in providers.items():
        declared = provider.get("baseUrl")
        if declared is None:
            raise ProviderNotConfigured(
                f"the stored models.json provider {provider_id!r} declares no baseUrl, so it "
                f"names no destination; the configured endpoint is {doc['base_url']}, so point "
                "that provider at that address or delete the entry"
            )
        if endpoint_origin(declared) != stored_origin:
            raise ProviderNotConfigured(
                f"the stored models.json sends this endpoint's key to {declared}, which is "
                f"not the configured endpoint {doc['base_url']}; put the address you mean on "
                "the endpoint itself, or point that file back at that box"
            )


def _local_auth(cred: dict, home: str = _SPRITE_HOME, model_override: str | None = None) -> RunAuth:
    """Local model: the credential is a JSON doc describing the user's own
    OpenAI-compatible endpoint (base_url, model, optional api_key). pi reads a
    provider config file; the key, when set, rides only in the STASH_LOCAL_KEY
    env var that the file's $STASH_LOCAL_KEY interpolation expands.

    The key is never in argv, and a keyless endpoint gets a literal dummy so
    the file shape stays one codepath.

    `home` is the box's home dir: the real /home/sprite on a sprites box, or
    the simulated box home in local exec mode. pi resolves its config from
    $HOME, so the HOME override keeps a locally exec'd turn on the box config
    that carries this endpoint — never the developer's machine config.

    When the user stored their own models.json in Settings, its bytes are
    written VERBATIM (no parse, no re-serialize) — the stored text is the
    single source of truth. Endpoint, model, and the key env always come from
    the connect doc. A per-agent `model_override` cannot be honored against a
    verbatim stored file, so pairing the two fails loud rather than running a
    model neither source named. A thinking level above `off` cannot be honored
    against one either, for the same reason and refused the same way: the level
    rides in two of those bytes (`model.reasoning` and the compat flag that names
    the budget field), and a hand-written file that does not carry them would let
    the Settings screen say `low` while the request carries no budget at all.
    A `qwen`-format box with a stored override is refused the same way at every
    level: the format rides in those same bytes (`model.reasoning` plus the compat
    thinking-format key), and Settings must not be able to claim a stop-thinking
    control the wire never carries.
    """
    doc = _local_credential_doc(cred)
    base_url = doc["base_url"]
    model = model_override or doc["model"]
    thinking = doc["thinking"]
    thinking_format = doc["thinking_format"]
    env = {"PI_OFFLINE": "1", "HOME": home}  # no pi startup network calls
    api_key = doc.get("api_key")
    if api_key:
        env[model_provider.LOCAL.env_var] = api_key
        key_ref = "$STASH_LOCAL_KEY"
    else:
        key_ref = "local"
    override = cred.get("models_json")
    if override is not None and model_override:
        raise ValueError(
            "agent model_id cannot be applied while a stored models.json override is set"
        )
    if override is not None and thinking != model_provider.THINKING_OFF:
        raise ValueError(
            "the thinking level cannot be applied while a stored models.json override is "
            "set — put reasoning and the thinking-budget compat flag in that file, or reset "
            "the override to use the Settings level"
        )
    if override is not None and thinking_format == model_provider.THINKING_FORMAT_QWEN:
        raise ValueError(
            "the thinking format cannot be applied while a stored models.json override is "
            "set — put reasoning and the compat thinking-format key in that file, or reset "
            "the override to use the Settings format"
        )
    models_json = (
        override
        if override is not None
        else _synthesized_models_json(
            base_url, model, doc["context_window"], key_ref, thinking, thinking_format
        )
    )
    require_credential_destination(doc, models_json)
    return RunAuth(
        harness=harness_mod.PI,
        env=env,
        files={f"{home}/.pi/agent/models.json": models_json},
        endpoint=base_url,
        model=model,
        thinking=thinking,
        thinking_format=thinking_format,
    )


async def _default_or_oldest_local_credential(user_id: UUID) -> dict | None:
    """The local credential the models.json controls describe: the account's default
    box when it marked one, the oldest box otherwise.

    These controls read and write the config file a turn actually boots pi with, so
    they follow the box that turn dials — the same reason :func:`local_credential`
    does. Answering for a different box than the one the user selected would edit one
    machine's config while the screen shows another's.
    """
    cred = await _default_credential(user_id)
    if cred is not None:
        return cred
    return await _get_credential(user_id, "local")


async def get_local_models_json(user_id: UUID) -> dict:
    """The effective models.json for the user's local endpoint: the stored
    override when present, else the synthesized default for the connected
    endpoint. Returns {models_json: str, stored: bool}.

    The synthesized branch renders the same stored keys a turn renders — including
    the thinking format — so the file Settings shows and the file a turn boots are
    the same bytes, for every level and not just above `off`. The stored-override
    branch is unchanged (the override still wins), which is exactly why the override
    refusals in `_local_auth` govern: the reader must not be able to show a control
    the wire never carries.
    """
    cred = await _default_or_oldest_local_credential(user_id)
    if cred is None:
        raise LookupError("local endpoint is not connected")
    doc = _local_credential_doc(cred)
    key_ref = "$STASH_LOCAL_KEY" if doc.get("api_key") else "local"
    stored = cred.get("models_json")
    return {
        "models_json": (
            stored
            if stored is not None
            else _synthesized_models_json(
                doc["base_url"],
                doc["model"],
                doc["context_window"],
                key_ref,
                doc["thinking"],
                doc["thinking_format"],
            )
        ),
        "stored": stored is not None,
    }


async def save_local_models_json(user_id: UUID, models_json: str) -> None:
    """Store the user's models.json VERBATIM (the raw text, never re-serialized).

    Validation is parse-don't-validate: the JSON must parse to an object with a
    top-level "providers" object, or the save fails loud. pi itself is the
    rest of the validator — no field patching or normalization here.

    The write names the row by id — the same default endpoint this reader just
    resolved — because a `provider = 'local'` predicate would now stamp the one
    box's models.json onto every box the user connected.
    """
    cred = await _default_or_oldest_local_credential(user_id)
    if cred is None:
        raise LookupError("local endpoint is not connected")
    try:
        parsed = json.loads(models_json)
    except json.JSONDecodeError as e:
        raise ValueError(f"models.json is not valid JSON: {e}") from None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("providers"), dict):
        raise ValueError('models.json must be a JSON object with a top-level "providers" object')
    await get_pool().execute(
        "UPDATE user_agent_credentials SET models_json_enc = $1 WHERE id = $2",
        _encrypt(models_json),
        cred["id"],
    )


async def reset_local_models_json(user_id: UUID) -> None:
    """Delete the stored override; the synthesized default returns."""
    cred = await _default_or_oldest_local_credential(user_id)
    if cred is None:
        raise LookupError("local endpoint is not connected")
    await get_pool().execute(
        "UPDATE user_agent_credentials SET models_json_enc = NULL WHERE id = $1",
        cred["id"],
    )


async def set_endpoint_thinking(user_id: UUID, credential_id: UUID, thinking: str) -> dict:
    """Change one connected endpoint's reasoning level, and nothing else about it.

    The doc is rewritten through `local_endpoint_doc` so the level is validated by
    the same function that validates an endpoint on connect — one set of words for
    one mistake — and the address, model, and key are copied out of the stored doc
    rather than accepted from the caller: this route sets one field and must not be
    able to move the box it is describing.

    A level above `off` is refused while a verbatim models.json override is stored,
    because those bytes are what the turn actually writes and the level rides in two
    of their keys. Refusing here rather than at the next turn is the difference
    between telling the user his control did not take effect and letting a curator
    run for 45 s on a level the Settings screen claims is set.

    Raises LookupError for an id that is not this user's local endpoint (a key
    provider's row included) and ValueError for a level that is not one.
    """
    cred = await _get_credential_by_id(user_id, credential_id)
    if cred is None or cred["provider"] != model_provider.LOCAL.id:
        raise LookupError("no such local endpoint")
    doc = _local_credential_doc(cred)
    if thinking != model_provider.THINKING_OFF and cred.get("models_json") is not None:
        raise ValueError(
            "the thinking level cannot be set while a stored models.json override is set "
            "— put reasoning and the thinking-budget compat flag in that file, or reset "
            "the override first"
        )
    new_doc = local_endpoint_doc(
        doc["base_url"],
        doc["model"],
        doc["context_window"],
        doc.get("api_key"),
        thinking,
        thinking_format=doc["thinking_format"],
    )
    await get_pool().execute(
        "UPDATE user_agent_credentials SET secret_enc = $1 WHERE id = $2",
        _encrypt(json.dumps(new_doc)),
        cred["id"],
    )
    return new_doc


async def set_endpoint_thinking_format(
    user_id: UUID, credential_id: UUID, thinking_format: str
) -> dict:
    """Change one connected endpoint's thinking format, and nothing else about it.

    The format is the owner's stated fact about how this box's off-switch is expressed
    on the wire, so it is correctable after connect like the level and the window: the
    doc is rewritten through `local_endpoint_doc` so the value meets the same validator an
    endpoint meets on connect, and the address, model, key, level and window are copied
    out of the stored doc instead of accepted from the caller — the control that says how
    a box is told to stop must not be able to move which box the user is talking about.

    Refused while a verbatim models.json override is stored, unconditionally: the format
    renders into the synthesized bytes at every level (`model.reasoning` plus the compat
    thinking-format key), so a format stored beside an override would be a control the
    wire never carries. Resetting the override, or putting those keys into that file, is
    the way out.

    Raises LookupError for an id that is not this user's local endpoint (a key provider's
    row included) and ValueError for a format the validator refuses.
    """
    cred = await _get_credential_by_id(user_id, credential_id)
    if cred is None or cred["provider"] != model_provider.LOCAL.id:
        raise LookupError("no such local endpoint")
    doc = _local_credential_doc(cred)
    if cred.get("models_json") is not None:
        raise ValueError(
            "the thinking format cannot be set while a stored models.json override is set "
            "— put reasoning and the compat thinking-format key in that file, or reset "
            "the override to use the Settings format"
        )
    new_doc = local_endpoint_doc(
        doc["base_url"],
        doc["model"],
        doc["context_window"],
        doc.get("api_key"),
        doc["thinking"],
        thinking_format=thinking_format,
    )
    await get_pool().execute(
        "UPDATE user_agent_credentials SET secret_enc = $1 WHERE id = $2",
        _encrypt(json.dumps(new_doc)),
        cred["id"],
    )
    return new_doc


async def set_endpoint_context_window(
    user_id: UUID, credential_id: UUID, context_window: int
) -> dict:
    """Change one connected endpoint's context window, and nothing else about it.

    The window is the number that decides what a turn asks this box for, so it has to be
    correctable after connect: its owner fixes it here rather than editing a file, and the
    row that names the box is the place it lives. Like the level's setter, this one
    rewrites the doc through `local_endpoint_doc` so the value meets the same validator an
    endpoint meets on connect, and it copies the address, model, key and level out of the
    stored doc instead of accepting them — the control that resizes a box must not be able
    to move which box the user is talking about.

    Refused while a verbatim models.json override is stored, for the reason the level
    control gives: those bytes are what a turn writes and they ignore the synthesized
    file, so a window stored beside an override would be a number the wire never carries.
    Resetting the override, or putting the window into that file, is the way out.

    Raises LookupError for an id that is not this user's local endpoint (a key provider's
    row included) and ValueError for a window the validator refuses.
    """
    cred = await _get_credential_by_id(user_id, credential_id)
    if cred is None or cred["provider"] != model_provider.LOCAL.id:
        raise LookupError("no such local endpoint")
    doc = _local_credential_doc(cred)
    if cred.get("models_json") is not None:
        raise ValueError(
            "the context window cannot be set while a stored models.json override is set "
            "— put contextWindow in that file, or reset the override to use the "
            "Settings window"
        )
    new_doc = local_endpoint_doc(
        doc["base_url"],
        doc["model"],
        context_window,
        doc.get("api_key"),
        doc["thinking"],
        thinking_format=doc["thinking_format"],
    )
    await get_pool().execute(
        "UPDATE user_agent_credentials SET secret_enc = $1 WHERE id = $2",
        _encrypt(json.dumps(new_doc)),
        cred["id"],
    )
    return new_doc


def _codex_auth_json(secret: str) -> str:
    """A full auth.json (already has `tokens`) is written verbatim; a bare token
    set is wrapped into one, mirroring the Codex CLI's own file."""
    from datetime import UTC, datetime

    parsed = json.loads(secret)
    if "tokens" in parsed:
        return secret
    return json.dumps(
        {"OPENAI_API_KEY": None, "tokens": parsed, "last_refresh": datetime.now(UTC).isoformat()}
    )
