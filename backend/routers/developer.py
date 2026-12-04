"""Developer platform: the console API for External Multiplayer.

Self-serve counterpart to the admin workspace endpoints. A developer activates
the platform (creating a one-man, invite-only workspace when they have none),
mints machine keys on the workspace's scope user, and manages the end users
their product's sessions create. User listing and editing are scope-based like
every other surface: the console sends X-Stash-Scope with the workspace's
scope user id.
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..auth import API_KEY_ACCESS_LEVELS, create_api_key, get_current_user, get_scope
from ..config import settings
from ..database import get_pool
from ..services import (
    agent_service,
    billing_service,
    curation_service,
    end_user_service,
    permission_service,
    session_folder_service,
    workspace_service,
)
from .curator_log import curator_runs

router = APIRouter(prefix="/api/v1/me/developer", tags=["developer"])
users_router = APIRouter(prefix="/api/v1/me/users", tags=["developer"])


class ActivateRequest(BaseModel):
    workspace_id: UUID | None = Field(
        None,
        description="Activate on this workspace (must be a member); omit to "
        "create a one-man developer workspace",
    )
    name: str | None = Field(None, max_length=255)


class DeveloperKeyRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    access: str = "read"
    # None = the key never expires. Days rather than a timestamp so the
    # server's clock is the only clock involved.
    expires_in_days: int | None = Field(None, ge=1, le=3650)


class EndUserUpdateRequest(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=255)
    share_wiki: bool | None = None


class CuratorUpdateRequest(BaseModel):
    # Required: a PATCH that omits the field must 422, not silently clear.
    # The empty string is how instructions are cleared on purpose.
    instructions: str = Field(..., max_length=20_000)


class ProjectShareWikiRequest(BaseModel):
    # Required, like the curator instructions: the toggle is never cleared by
    # omission, only set.
    share_wiki: bool


class ProjectAssignRequest(BaseModel):
    # Row ids, not the developer's own session ids: those may contain slashes
    # and are only unique per scope. `assign_sessions` validates the row ids.
    session_row_ids: list[UUID] = Field(..., min_length=1)
    folder_id: UUID


async def _require_member_workspace(workspace_id: UUID, user_id: UUID) -> dict:
    workspace = await workspace_service.get_workspace(workspace_id)
    if workspace is None:
        raise HTTPException(status_code=404, detail="Workspace not found")
    if not await permission_service.is_workspace_member(workspace["scope_user_id"], user_id):
        raise HTTPException(status_code=403, detail="Not a workspace member")
    return workspace


async def _require_active_workspace(scope_user_id: UUID) -> dict:
    workspace = await end_user_service.workspace_for_scope(scope_user_id)
    if workspace is None or workspace["external_wiki_folder_id"] is None:
        raise HTTPException(
            status_code=400,
            detail="scope is not an active developer workspace — activate first",
        )
    return workspace


@router.post("/activate")
async def activate_developer_platform(
    req: ActivateRequest, current_user: dict = Depends(get_current_user)
):
    """Turn on the developer platform. With a workspace_id, activates it for
    that workspace; without one, creates a fresh one-man invite-only
    workspace — the solo-developer path."""
    if req.workspace_id is not None:
        workspace = await _require_member_workspace(req.workspace_id, current_user["id"])
    else:
        name = req.name or f"{current_user['display_name'] or current_user['name']} (Developer)"
        workspace = await workspace_service.create_workspace(
            name, domain=None, created_by=current_user["id"]
        )
    return await end_user_service.activate(workspace["id"], current_user["id"])


@router.post("/keys")
async def mint_developer_key(
    req: DeveloperKeyRequest,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    """Mint a machine key on the developer workspace's scope user — the key a
    product backend (e.g. Heavi) uses for every Stash call. Console sends
    X-Stash-Scope to pick the workspace."""
    if req.access not in API_KEY_ACCESS_LEVELS:
        raise HTTPException(status_code=400, detail=f"unknown access level: {req.access}")
    workspace = await _require_active_workspace(scope_user_id)
    expires_at = (
        datetime.now(UTC) + timedelta(days=req.expires_in_days) if req.expires_in_days else None
    )
    key = await create_api_key(
        scope_user_id, name=req.name, key_type="machine", access=req.access, expires_at=expires_at
    )
    return {
        "workspace_id": str(workspace["id"]),
        "api_key": key,
        "access": req.access,
        "expires_at": expires_at.isoformat() if expires_at else None,
    }


@router.get("/keys")
async def list_developer_keys(scope_user_id: UUID = Depends(get_scope)):
    """The workspace's machine keys — names, access, and usage. Key material
    is never returned; a key is shown once, at mint time."""
    await _require_active_workspace(scope_user_id)
    rows = await get_pool().fetch(
        "SELECT id, name, access, created_at, last_used_at, key_prefix, key_suffix, expires_at "
        "FROM user_api_keys "
        "WHERE user_id = $1 AND key_type = 'machine' AND revoked_at IS NULL "
        "ORDER BY created_at DESC",
        scope_user_id,
    )
    return {"keys": [dict(row) for row in rows]}


@router.delete("/keys/{key_id}")
async def revoke_developer_key(key_id: UUID, scope_user_id: UUID = Depends(get_scope)):
    """Revoke one machine key — takes effect on the key's next request.
    Revocation, not deletion: the row stays for the audit trail."""
    await _require_active_workspace(scope_user_id)
    status = await get_pool().execute(
        "UPDATE user_api_keys SET revoked_at = now() "
        "WHERE id = $1 AND user_id = $2 AND key_type = 'machine' AND revoked_at IS NULL",
        key_id,
        scope_user_id,
    )
    if status.endswith(" 0"):
        raise HTTPException(status_code=404, detail="No such active key on this workspace")
    return {"revoked": True}


@router.get("/wiki-graph")
async def get_developer_wiki_graph(
    scope_user_id: UUID = Depends(get_scope),
):
    """This workspace's shared wiki as a graph — the same shape the personal
    Memory dashboard renders, rooted at the external wiki folder instead of
    the Memory subtree."""
    from ..services import files_tree_service

    workspace = await _require_active_workspace(scope_user_id)
    folder_id = workspace["external_wiki_folder_id"]
    if not folder_id:
        return {"nodes": [], "edges": []}
    return await files_tree_service.wiki_graph(
        await files_tree_service.folder_subtree_ids(folder_id)
    )


@router.get("/sessions")
async def list_developer_sessions(scope_user_id: UUID = Depends(get_scope)):
    """Every session the workspace has recorded, newest first, each labelled
    with its end user. User-less rows are the workspace's own agents — the
    curator's runs, mostly."""
    workspace = await _require_active_workspace(scope_user_id)
    return {"sessions": await end_user_service.workspace_sessions(workspace)}


@router.get("/projects")
async def list_developer_projects(
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    """The workspace's projects (session folders) with each one's shared-memory
    opt-in — the console's routing board."""
    workspace = await _require_active_workspace(scope_user_id)
    folders = await session_folder_service.list_folders(
        workspace["scope_user_id"], current_user["id"]
    )
    return {"projects": folders}


@router.patch("/projects/{folder_id}")
async def update_developer_project(
    folder_id: UUID,
    req: ProjectShareWikiRequest,
    scope_user_id: UUID = Depends(get_scope),
):
    """Opt a project into (or out of) the shared-memory feed, by project id.

    The console's route; `/session-folders/{folder_id}` is the same toggle
    under its storage name. Both call the one service function, so the
    routing rules there — scope-local, Default folder has no toggle — cannot
    drift between the two spellings."""
    await _require_active_workspace(scope_user_id)
    folder = await session_folder_service.set_folder_share_wiki(
        scope_user_id=scope_user_id, folder_id=folder_id, share_wiki=req.share_wiki
    )
    if folder is None:
        raise HTTPException(status_code=404, detail="Project not found in this workspace")
    return folder


@router.patch("/session-folders/{folder_id}")
async def set_project_wiki_routing(
    folder_id: UUID,
    req: ProjectShareWikiRequest,
    scope_user_id: UUID = Depends(get_scope),
):
    """Clear one project's history for the shared wiki, or withdraw that
    clearance.

    Scope-based rather than owner-gated, the same way the per-user `share_wiki`
    toggle below is: this is workspace policy, and the scope dependency has
    already established the caller is a member of the workspace. A project is a
    session folder; the Default folder is not one and has no toggle, so it lands
    in the same 404 as a folder from another workspace."""
    await _require_active_workspace(scope_user_id)
    folder = await session_folder_service.set_folder_share_wiki(
        scope_user_id=scope_user_id, folder_id=folder_id, share_wiki=req.share_wiki
    )
    if folder is None:
        raise HTTPException(status_code=404, detail="Project not found in this workspace")
    return folder


@router.post("/session-folders/assign")
async def assign_sessions_to_project(
    req: ProjectAssignRequest,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    """File sessions under a project from the console.

    This is the generic filing route under the developer prefix, not a second
    lane: the same service call runs the same publishing and per-session write
    checks, so filing still needs whoever runs the workspace — the scope user, or,
    since a workspace's scope user is login-less, the human who created it. A
    plain member gets the same 404 the service's all-or-nothing contract
    reports."""
    await _require_active_workspace(scope_user_id)
    assigned = await session_folder_service.assign_sessions(
        scope_user_id,
        current_user["id"],
        req.session_row_ids,
        req.folder_id,
    )
    if not assigned:
        raise HTTPException(status_code=404, detail="Session or folder not found")
    return {"ok": True, "moved": len(req.session_row_ids)}


@router.get("/files")
async def list_developer_files(scope_user_id: UUID = Depends(get_scope)):
    """The two kinds of files the platform holds: the shared wiki's pages, and
    each user's own material (their wiki's pages plus uploaded files)."""
    workspace = await _require_active_workspace(scope_user_id)
    return await end_user_service.workspace_files(workspace)


@router.get("/curator")
async def get_curator(
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    """Everything about the external curator: when it next runs, the exact
    prompt that run will use, which users feed the shared wiki, and how the
    recent runs went.

    The prompt is rendered from live state rather than stored, so what this
    shows is literally what the next run sends — including the user list and
    each user's wiki opt-out.
    """
    workspace = await _require_active_workspace(scope_user_id)
    curator = await agent_service.get_or_create_curator(scope_user_id, wiki="external")
    # Every user, for the overview columns; the prompt names only those with
    # material since the watermark, which is all a run can write for.
    end_users = await end_user_service.list_end_users(workspace["id"])
    # The position this lane is actually live on, which while a history drain is in
    # flight is the drain's own and not the watermark. The prompt below is rendered from
    # it on purpose: what this page previews must be the window the next run reads, and a
    # draining run reads from its drain pair.
    position = curation_service.readout_position_of(curator)
    since = position.at
    prompt = await end_user_service.external_curator_prompt(workspace, since)

    return {
        "curator": curator,
        "next_run_at": agent_service.next_run_at(curator),
        # The allowance this account is held to, or NULL when it has none: a Pro,
        # internal, or enterprise account (`billing_service.is_pro`) is unlimited,
        # so the client renders a cap only when the value is a number and never a
        # denominator it invented itself. `curator.month_run_count` counts THIS
        # curator's worked runs, not an account total.
        "free_runs_per_month": (
            None
            if await billing_service.is_pro(scope_user_id)
            else settings.FREE_CURATOR_RUNS_PER_MONTH
        ),
        "prompt": prompt,
        # What a backfill would send instead: the same prompt with no
        # watermark, so the run bootstraps from the full history.
        "backfill_prompt": await end_user_service.external_curator_prompt(workspace, None),
        "instructions": curator["system_prompt"],
        # How much of the shared wiki's feed is still unread, counted as distinct
        # events rather than rows: a transcript re-uploaded eight times is one
        # event, so this is the figure a drain estimate can be built from. The
        # raw row count travels with it so the gap explains itself. The figures are
        # measured from `read_from` — the drain's own instant while a backfill runs,
        # the watermark otherwise — and `draining` names which of the two it was,
        # because the number is unreadable beside `curated_through` without it.
        "event_backlog": await curation_service.curator_readout(scope_user_id, curator),
        "feeding": [
            {"id": str(u["id"]), "name": u["name"], "external_id": u["external_id"]}
            for u in end_users
            if u["share_wiki"]
        ],
        "opted_out": [
            {"id": str(u["id"]), "name": u["name"], "external_id": u["external_id"]}
            for u in end_users
            if not u["share_wiki"]
        ],
        "runs": await curator_runs(scope_user_id, curator),
    }


@router.patch("/curator")
async def update_curator(
    req: CuratorUpdateRequest,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    """The one tunable part of the curator: the workspace's own instructions,
    appended to the rendered prompt on every run. The rendered prompt itself is
    built from live state, which is why it isn't editable directly."""
    await _require_active_workspace(scope_user_id)
    if not await permission_service.is_workspace_member(scope_user_id, current_user["id"]):
        raise HTTPException(status_code=403, detail="Not a workspace member")
    curator = await agent_service.get_or_create_curator(scope_user_id, wiki="external")
    updated = await agent_service.set_system_prompt(UUID(curator["id"]), req.instructions)
    return {"instructions": updated["system_prompt"]}


async def _runnable_curator(scope_user_id: UUID, user_id: UUID) -> dict:
    """Authorize a developer's backend curation run."""
    from ..services import agent_auth, scoped_curation_service

    workspace = await _require_active_workspace(scope_user_id)
    if not await permission_service.is_workspace_member(scope_user_id, user_id):
        raise HTTPException(status_code=403, detail="Not a workspace member")
    # The row is read first, because its pins name WHICH box a run dials: gating before
    # reading it could only ever ask the backend's key. Then the two questions this lane
    # has to answer before it dispatches anything: whether the scope account's own
    # default may carry this lane at all (ruling 13: an account that defaulted to its
    # box cannot send other accounts' material to it), and which provider the run
    # completes on. A refusal is this route's own 503 naming the lane and both ways out,
    # not a 202 whose task fails once the worker reaches the same guard in the run body.
    curator = await agent_service.get_or_create_curator(scope_user_id, wiki="external")
    try:
        await scoped_curation_service.require_cross_account_lane(curator, workspace)
        await scoped_curation_service.require_route(scope_user_id, curator)
    except agent_auth.ProviderNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return curator


@router.post("/curator/run", status_code=202)
async def run_curator_now(
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    """Run the external curator now instead of waiting for tonight's tick.

    The same task the nightly schedule dispatches, minus the due-check — the
    developer is the trigger. Without this there is no way to see the wiki
    build: a developer wiring up their integration would have to wait a day to
    learn whether any of it works.
    """
    from ..tasks.agent_schedules import run_curator_now as dispatch

    curator = await _runnable_curator(scope_user_id, current_user["id"])
    dispatch.delay(curator["id"])
    return {"status": "started", "agent_id": curator["id"]}


@router.post("/curator/backfill", status_code=202)
async def backfill_curator(
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    """Re-run the curator over the workspace's full history.

    The run reads with no watermark, so the prompt bootstraps from everything
    ever uploaded instead of the delta since last night. Pages are updated in
    place — the curator merges rather than duplicates — so this is safe after
    changing the instructions or onboarding real traffic. The read has no
    watermark; the stored one is never moved back, by a failed run or a
    successful one: the watermark only ever advances.
    """
    from ..tasks.agent_schedules import run_curator_now as dispatch

    curator = await _runnable_curator(scope_user_id, current_user["id"])
    dispatch.delay(curator["id"], full_history=True)
    return {"status": "started", "agent_id": curator["id"]}


@users_router.get("")
async def list_users(
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    workspace = await _require_active_workspace(scope_user_id)
    return {
        "workspace": workspace,
        "users": await end_user_service.list_end_users(workspace["id"]),
        "stats": await end_user_service.workspace_stats(workspace),
    }


async def _end_user_in_scope(user_id: UUID, scope_user_id: UUID) -> dict:
    end_user = await end_user_service.get_end_user(user_id)
    if end_user is None:
        raise HTTPException(status_code=404, detail="User not found")
    workspace = await workspace_service.get_workspace(end_user["workspace_id"])
    if workspace["scope_user_id"] != scope_user_id:
        raise HTTPException(status_code=403, detail="User is not in this scope")
    return end_user


@users_router.get("/{user_id}")
async def get_user_detail(
    user_id: UUID,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    """One end user's world: their sessions, their files, their wiki setting."""
    return await end_user_service.end_user_detail(await _end_user_in_scope(user_id, scope_user_id))


@users_router.get("/{user_id}/wiki-graph")
async def get_user_wiki_graph(
    user_id: UUID,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    """One user's own wiki as a graph — the same rendering the shared wiki
    gets, rooted at their own wiki folder."""
    from ..services import files_tree_service

    end_user = await _end_user_in_scope(user_id, scope_user_id)
    return await files_tree_service.wiki_graph(
        await files_tree_service.folder_subtree_ids(end_user["wiki_folder_id"])
    )


@users_router.patch("/{user_id}")
async def update_user(
    user_id: UUID,
    req: EndUserUpdateRequest,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    await _end_user_in_scope(user_id, scope_user_id)
    return await end_user_service.update_end_user(user_id, name=req.name, share_wiki=req.share_wiki)
