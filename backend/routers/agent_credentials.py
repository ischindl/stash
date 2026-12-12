"""Connect / list / disconnect the model credential the cloud agent runs on.

A user pastes an API key for Claude (anthropic), Codex (openai), or
OpenRouter, or connects their own OpenAI-compatible local model (base URL +
model, key optional), and the agent runs their harness with it. OAuth connect
flows are separate.
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..auth import get_current_user
from ..services import agent_auth, agent_oauth, agent_service, model_provider

router = APIRouter(prefix="/api/v1/me/agent-credentials", tags=["agent-credentials"])

_PROVIDERS = {"anthropic", "openai", "openrouter", "local"}


class ConnectRequest(BaseModel):
    provider: str
    api_key: str | None = None  # required for the three key providers; optional for local
    # Local only, and required for local: the window the box was configured with. The
    # validator gives it no default, because a key provider's connect never reads it and a
    # local connect without it is refused with the validator's own words.
    context_window: int | None = None
    # Local only, and required for local like the window above: the format the box's
    # owner states for how its off-switch is expressed on the wire. The validator gives
    # it no default either — a format is a fact about the box, detected from nothing.
    thinking_format: str | None = None
    base_url: str | None = (
        None  # local only: OpenAI-compatible endpoint your cloud computer can reach
    )
    model: str | None = None  # local only: the model id on that endpoint


class OAuthStartRequest(BaseModel):
    provider: str  # 'anthropic' (Claude) or 'openai' (Codex)


class OAuthFinishRequest(BaseModel):
    provider: str
    code: str  # the code (or code#state, or full redirect URL) the user pasted
    state: str


class ModelsJsonRequest(BaseModel):
    models_json: str  # the user's pi models.json, stored verbatim


class ThinkingRequest(BaseModel):
    thinking: str  # one of the levels the reader reports; the server re-validates it


class ThinkingFormatRequest(BaseModel):
    # One field, re-validated server-side by the same validator connect uses: the
    # format this box's owner states for how its off-switch is expressed on the wire.
    thinking_format: str


class ContextWindowRequest(BaseModel):
    # One field, re-validated server-side by the validator connect uses.
    context_window: int


class DefaultEndpointRequest(BaseModel):
    # One field, and null is a legal value: setting and clearing are one codepath.
    credential_id: UUID | None


class LocalTestRequest(BaseModel):
    base_url: str
    model: str
    # Required like `model` is, and for the same reason: this route validates the doc it is
    # about to dial, so it needs the number the form is claiming. Omitting a required field
    # already answers 422 here today.
    context_window: int
    # Required exactly like `context_window`: the pre-save probe validates the same doc
    # that will be stored, so the form must claim the format too. The probe never dials
    # with it — it is validated and no further.
    thinking_format: str
    api_key: str | None = None


@router.get("")
async def list_credentials(current_user: dict = Depends(get_current_user)):
    """Which providers this user has connected, the endpoint entries for the
    Settings list (id, name, base URL, stored thinking level and context window, models
    probed live —
    never a key), and the user's own local endpoint doc for the Settings form to
    show and prefill. The key providers' secrets are never returned.

    `thinking_levels` is the set this deployment's harness accepts, reported rather
    than duplicated in the browser: a level `pi` does not know would be refused at
    the next turn, one session after the user chose it, so only the server that
    builds the argv gets to say what may be chosen. `thinking_formats` is reported
    the same way: the format enum this deployment's validator accepts.
    """
    default_id = await agent_auth.default_credential_id(current_user["id"])
    return {
        "connected": await agent_auth.list_connected(current_user["id"]),
        "endpoints": await agent_auth.list_local_endpoints(current_user["id"]),
        "local": await agent_auth.local_credential(current_user["id"]),
        # The row the account marked as its default, reported rather than derived in the
        # browser: connect appends, so two rows can carry one base URL and the address
        # cannot identify the default.
        "default_credential_id": str(default_id) if default_id is not None else None,
        "thinking_levels": list(model_provider.THINKING_LEVELS),
        "thinking_formats": list(model_provider.THINKING_FORMATS),
    }


@router.post("")
async def connect(req: ConnectRequest, current_user: dict = Depends(get_current_user)):
    if req.provider not in _PROVIDERS:
        raise HTTPException(status_code=400, detail=f"unknown provider: {req.provider}")
    if req.provider == "local":
        # The credential is an endpoint, not a key: an absolute http(s) base URL
        # the sprite dials at turn time plus a model id. Connecting APPENDS a
        # box — but only a live one: the probe runs before anything is stored,
        # so a typo'd URL never enters the list the user trusts.
        try:
            doc = agent_auth.local_endpoint_doc(
                req.base_url or "",
                req.model or "",
                req.context_window,
                req.api_key,
                thinking_format=req.thinking_format,
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        probe = await agent_auth.probe_local_endpoint(doc["base_url"], doc["api_key"])
        if not probe["ok"]:
            raise HTTPException(
                status_code=400, detail=f"endpoint probe failed: {probe['error_detail']}"
            )
        credential_id = await agent_auth.store_credential(
            current_user["id"],
            "local",
            "endpoint",
            agent_auth.local_endpoint_secret(
                doc["base_url"],
                doc["model"],
                doc["context_window"],
                doc["api_key"],
                thinking_format=doc["thinking_format"],
            ),
            name=agent_auth.endpoint_name(doc["base_url"]),
        )
        return {
            "ok": True,
            "id": str(credential_id),
            "connected": await agent_auth.list_connected(current_user["id"]),
        }
    if not req.api_key or not req.api_key.strip():
        raise HTTPException(status_code=400, detail="api_key is required")
    await agent_auth.store_credential(
        current_user["id"], req.provider, "api_key", req.api_key.strip(), name=req.provider
    )
    return {"ok": True, "connected": await agent_auth.list_connected(current_user["id"])}


@router.post("/local/test")
async def test_local_endpoint(
    req: LocalTestRequest, current_user: dict = Depends(get_current_user)
):
    """Dial the endpoint from here and hand back what it answered, so a key can be
    verified before it is stored — the turn-time preflight on the user's cloud
    computer can only prove reachability, one turn too late. Tests exactly the
    values sent: this route never reads or writes a stored credential.

    Dialing a user-supplied URL from the server is a deliberate, bounded SSRF
    trade-off. It is bounded rather than filtered because the primary use case is
    a self-hosted or tunnelled endpoint — the help text's own example is
    http://your-host:11434/v1 — so an IP/hostname blocklist would break the
    feature. The bounds: absolute http(s) only (same check as connect), no
    redirect following, one request under the probe's 5s cap, a capped error
    body, and an authenticated caller who can only reach what their own agent
    would dial anyway.
    """
    try:
        doc = agent_auth.local_endpoint_doc(
            req.base_url,
            req.model,
            req.context_window,
            req.api_key,
            thinking_format=req.thinking_format,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return await agent_auth.probe_local_endpoint(doc["base_url"], doc["api_key"])


@router.post("/oauth/start")
async def oauth_start(req: OAuthStartRequest, current_user: dict = Depends(get_current_user)):
    """Begin a Claude/Codex OAuth connect. The frontend opens authorize_url in a
    popup; the user approves and pastes the code the provider displays."""
    return agent_oauth.start(current_user["id"], req.provider)


@router.post("/oauth/finish")
async def oauth_finish(req: OAuthFinishRequest, current_user: dict = Depends(get_current_user)):
    """Exchange the pasted code and store the OAuth credential."""
    await agent_oauth.finish(current_user["id"], req.provider, req.code, req.state)
    return {"ok": True, "connected": await agent_auth.list_connected(current_user["id"])}


@router.get("/local/models-json")
async def get_local_models_json(current_user: dict = Depends(get_current_user)):
    """The effective pi models.json for the connected local endpoint: the
    user's stored override, or the synthesized default for the connect doc."""
    try:
        return await agent_auth.get_local_models_json(current_user["id"])
    except LookupError:
        raise HTTPException(status_code=404, detail="local endpoint is not connected")


@router.put("/local/models-json")
async def put_local_models_json(
    req: ModelsJsonRequest, current_user: dict = Depends(get_current_user)
):
    """Store the user's models.json verbatim. Validation is parse-don't-
    validate (parses to an object with a top-level "providers" object), a loud
    400 otherwise — pi is the rest of the validator."""
    try:
        await agent_auth.save_local_models_json(current_user["id"], req.models_json)
    except LookupError:
        raise HTTPException(status_code=404, detail="local endpoint is not connected")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "stored": True}


@router.delete("/local/models-json")
async def delete_local_models_json(current_user: dict = Depends(get_current_user)):
    """Delete the stored override; the synthesized default returns."""
    try:
        await agent_auth.reset_local_models_json(current_user["id"])
    except LookupError:
        raise HTTPException(status_code=404, detail="local endpoint is not connected")
    return {"ok": True, "stored": False}


@router.post("/endpoints/{credential_id}/test")
async def test_stored_endpoint(credential_id: UUID, current_user: dict = Depends(get_current_user)):
    """Re-dial exactly one stored endpoint, with the key stored for it, so a saved
    box can be re-checked on demand instead of waiting for the next full list load
    (which dials every box and costs the slowest one).

    The answer is `POST /local/test`'s body contract unchanged — HTTP 200 even
    when `ok` is false, the box's own words in `error_detail` — because one
    client-side verdict classifier must serve both surfaces. The stored key is
    used server-side, which is the whole point: it never travels to the browser,
    so a browser-side re-probe would dial a keyed box keyless and call a healthy
    endpoint an auth failure. Nothing is written and no part of the secret is
    returned.

    An id addresses this user's local endpoints only: a foreign id or a key
    provider's row reads as 404, never as a credential to dial. Dialing is the
    same deliberate, bounded SSRF trade-off `POST /local/test` documents, and
    bounded the same way — absolute http(s) only (it is what connect stored), no
    redirect following, one request under the probe's timeout, a capped error
    body, and an authenticated caller dialling the box their own agent would dial
    at turn time anyway.
    """
    probe = await agent_auth.probe_stored_endpoint(current_user["id"], credential_id)
    if probe is None:
        raise HTTPException(status_code=404, detail="no such local endpoint")
    return probe


@router.put("/endpoints/{credential_id}/thinking")
async def put_endpoint_thinking(
    credential_id: UUID,
    req: ThinkingRequest,
    current_user: dict = Depends(get_current_user),
):
    """Set the reasoning level of exactly one stored endpoint; the next turn on that
    box asks for it and no other box is touched.

    The body carries one field. The address, model and key are not accepted here —
    they are copied from the stored doc inside `set_endpoint_thinking` — so the
    control that changes how much a box thinks cannot be used to move which box the
    user is talking about, and cannot be used to write a level the harness would
    refuse.

    A level above `off` is refused (400) while a verbatim models.json override is
    stored for that endpoint: those bytes, not the level, are what the turn writes,
    so accepting the pair would let the screen claim a level the request never
    carries. Resetting the override, or putting the two keys the level needs into
    that file, is the way out, and the detail says so.

    An id addresses this user's local endpoints only: a foreign id or a key
    provider's row reads as 404, never as a credential to edit.
    """
    try:
        doc = await agent_auth.set_endpoint_thinking(
            current_user["id"], credential_id, req.thinking
        )
    except LookupError:
        raise HTTPException(status_code=404, detail="no such local endpoint")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "thinking": doc["thinking"]}


@router.put("/endpoints/{credential_id}/thinking-format")
async def put_endpoint_thinking_format(
    credential_id: UUID,
    req: ThinkingFormatRequest,
    current_user: dict = Depends(get_current_user),
):
    """Set the thinking format of exactly one stored endpoint; the next turn on that
    box renders its provider doc from it and no other box is touched.

    The body carries one field. The address, model, key, level and window are not
    accepted here — they are copied from the stored doc inside
    `set_endpoint_thinking_format` — so the control that says HOW a box is told to
    stop cannot be used to move which box the user is talking about, and cannot
    store a format the connect validator would refuse.

    Refused (400) while a verbatim models.json override is stored for that endpoint:
    the format renders into the synthesized bytes at every level, so accepting the
    pair would let the Settings row claim a stop-thinking control the wire never
    carries. Resetting the override, or putting those keys into that file, is the way
    out, and the detail says so.

    An id addresses this user's local endpoints only: a foreign id or a key
    provider's row reads as 404, never as a credential to edit.
    """
    try:
        doc = await agent_auth.set_endpoint_thinking_format(
            current_user["id"], credential_id, req.thinking_format
        )
    except LookupError:
        raise HTTPException(status_code=404, detail="no such local endpoint")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "thinking_format": doc["thinking_format"]}


@router.put("/endpoints/{credential_id}/context-window")
async def put_endpoint_context_window(
    credential_id: UUID,
    req: ContextWindowRequest,
    current_user: dict = Depends(get_current_user),
):
    """Set the context window of exactly one stored endpoint; the next turn on that box
    is sized from it and no other box is touched.

    The body carries one field. The address, model, key and level are not accepted here
    — they are copied from the stored doc inside `set_endpoint_context_window` — so the
    control that resizes a box cannot be used to point the user's traffic at a different
    server, and cannot store a size that the connect validator would refuse.

    Refused (400) while a verbatim models.json override is stored for that endpoint: those
    bytes, not the window, are what a turn writes, so accepting the pair would let the
    Settings row report a size the request never carries. Resetting the override, or
    putting contextWindow into that file, is the way out, and the detail says so.

    An id addresses this user's local endpoints only: a foreign id or a key provider's
    row reads as 404, never as a credential to edit.
    """
    try:
        doc = await agent_auth.set_endpoint_context_window(
            current_user["id"], credential_id, req.context_window
        )
    except LookupError:
        raise HTTPException(status_code=404, detail="no such local endpoint")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "context_window": doc["context_window"]}


@router.put("/default")
async def put_default_local_endpoint(
    req: DefaultEndpointRequest, current_user: dict = Depends(get_current_user)
):
    """Mark one local endpoint as this account's default model endpoint, or clear the
    mark with a null id.

    Setting it switches the platform's provider off for this account: its curators,
    turns, ask answers and titles stop naming a cloud provider and dial this box, and a
    box that is not answering makes those lanes refuse by name rather than fall back.
    Clearing it returns the account to the resolution it has today.

    An id addresses this user's local endpoints only: a foreign id or a key provider's
    row reads as 404, never as a default to store. The answer reports the stored value.
    """
    try:
        stored = await agent_auth.set_default_local_credential(
            current_user["id"], req.credential_id
        )
    except LookupError:
        raise HTTPException(status_code=404, detail="no such local endpoint")
    return {"ok": True, "default_credential_id": str(stored) if stored is not None else None}


@router.delete("/endpoints/{credential_id}")
async def disconnect_endpoint(credential_id: UUID, current_user: dict = Depends(get_current_user)):
    """Disconnect exactly one local endpoint. Refused (409, listing the agents)
    while any of the user's agents pins it — deleting the box under a running
    curator would strand that agent mid-map. Refused the same way while the account
    names it as its default model endpoint: clearing that mark silently is the switch
    back to the cloud the account turned off, so the user clears it himself first.
    """
    try:
        refs = await agent_service.disconnect_local_endpoint(current_user["id"], credential_id)
    except agent_auth.DefaultEndpointInUse as e:
        raise HTTPException(
            status_code=409,
            detail={"message": str(e), "agents": []},
        )
    if refs:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "agents still pin this endpoint — re-pin or unpin them first",
                "agents": refs,
            },
        )
    return {"ok": True, "connected": await agent_auth.list_connected(current_user["id"])}


@router.delete("/{provider}")
async def disconnect(provider: str, current_user: dict = Depends(get_current_user)):
    if provider == "local":
        raise HTTPException(
            status_code=400,
            detail="a local endpoint is disconnected by id: DELETE "
            "/api/v1/me/agent-credentials/endpoints/{credential_id}",
        )
    await agent_auth.delete_credential(current_user["id"], provider)
    return {"ok": True, "connected": await agent_auth.list_connected(current_user["id"])}
