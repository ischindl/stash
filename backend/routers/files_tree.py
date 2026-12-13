"""Files router: scope-owned folders (nested) and pages."""

import asyncio
import json
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse

from ..auth import get_current_user, get_current_user_optional, get_scope
from ..database import get_pool
from ..models import (
    CommentReconcileRequest,
    CommentReplyRequest,
    CommentResolveRequest,
    CommentThread,
    CommentThreadCreateRequest,
    CommentThreadListResponse,
    CopyRequest,
    FolderCreateRequest,
    FolderCuratorCreateRequest,
    FolderCuratorUpdateRequest,
    FolderListResponse,
    FolderResponse,
    FolderUpdateRequest,
    PageCreateRequest,
    PageResponse,
    PageUpdateRequest,
    ScopePageEntry,
    ScopePageListResponse,
    ScopeTreeResponse,
)
from ..services import (
    comment_service,
    curation_service,
    end_user_service,
    files_tree_service,
    page_events,
    permission_service,
    prompts,
    security_audit_service,
    skill_service,
    user_scope_service,
)
from ..services.files_tree_service import (
    DuplicateFolderName,
    DuplicatePageName,
    FolderCycle,
)

router = APIRouter(prefix="/api/v1/me", tags=["files"])
canonical_router = APIRouter(prefix="/api/v1", tags=["files"])


async def _check_scope_access(owner_user_id: UUID, user_id: UUID) -> None:
    """Read gate: the scope owner, or a member of the workspace it belongs to."""
    if not await user_scope_service.can_read(owner_user_id, user_id):
        raise HTTPException(status_code=403, detail="Not the scope owner")


async def _check_scope_write(owner_user_id: UUID, user_id: UUID) -> None:
    """Write gate: owner only."""
    if not await user_scope_service.can_write(owner_user_id, user_id):
        raise HTTPException(
            status_code=403,
            detail="Only the scope owner can edit this scope",
        )


async def _check_scope_owns_folder(owner_user_id: UUID, folder_id: UUID) -> dict:
    folder = await files_tree_service.get_folder(folder_id)
    if not folder or folder["owner_user_id"] != owner_user_id:
        raise HTTPException(status_code=404, detail="Folder not found")
    return folder


async def _check_content_access(
    object_type: str,
    object_id: UUID,
    owner_user_id: UUID,
    user_id: UUID,
    *,
    require: str = "read",
) -> None:
    allowed = await permission_service.check_access(
        object_type,
        object_id,
        user_id,
        owner_user_id=owner_user_id,
        require=require,
    )
    if allowed:
        return
    raise HTTPException(status_code=404, detail=f"{object_type.title()} not found")


# --- Pages: flat listing ---


@router.get("/pages", response_model=ScopePageListResponse)
async def list_scope_pages(
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    owner_user_id = scope_user_id
    await _check_scope_access(owner_user_id, current_user["id"])
    rows = await files_tree_service.list_scope_pages(owner_user_id, current_user["id"])
    return ScopePageListResponse(pages=[ScopePageEntry(**r) for r in rows])


# Heartbeat keeps the SSE connection (and intermediaries) alive between edits.
_PAGE_EVENTS_HEARTBEAT_S = 25


@router.get("/pages/events")
async def page_events_stream(
    request: Request,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    """SSE stream of page-update events for the scope. Open viewers subscribe
    and refetch the affected page so an agent (or another user) editing it shows
    up live."""
    owner_user_id = scope_user_id
    await _check_scope_access(owner_user_id, current_user["id"])

    async def event_stream():
        queue = page_events.subscribe(owner_user_id)
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=_PAGE_EVENTS_HEARTBEAT_S)
                except TimeoutError:
                    yield ": heartbeat\n\n"
                    continue
                yield f"data: {json.dumps(event)}\n\n"
        finally:
            page_events.unsubscribe(owner_user_id, queue)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# --- Tree (nested folders + pages) ---


@router.get("/tree", response_model=ScopeTreeResponse)
async def get_scope_tree(
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    owner_user_id = scope_user_id
    await _check_scope_access(owner_user_id, current_user["id"])
    tree = await files_tree_service.list_scope_tree(owner_user_id, current_user["id"])
    await security_audit_service.record_entries_listed(
        target_type="tree",
        actor_user_id=current_user["id"],
        owner_user_id=owner_user_id,
        metadata={"result_count": len(tree["folders"]) + len(tree["pages"])},
    )
    return ScopeTreeResponse(**tree)


@router.get("/memory-folder", response_model=FolderResponse)
async def get_memory_folder(
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    """The scope's reserved Memory folder (created on first access)."""
    folder = await files_tree_service.get_or_create_memory_folder(scope_user_id, current_user["id"])
    await security_audit_service.record_entries_listed(
        target_type="memory_folder",
        actor_user_id=current_user["id"],
        owner_user_id=scope_user_id,
    )
    return FolderResponse(**folder)


@router.get("/memory-tree", response_model=ScopeTreeResponse)
async def get_memory_tree(
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    """The Memory wiki as a nested file-system tree (folders + pages), rooted
    at the scope's Memory folder. Drives the wiki browser page and `stash
    memory ls`/`write`."""
    tree = await files_tree_service.memory_tree(scope_user_id, current_user["id"])
    await security_audit_service.record_entries_listed(
        target_type="memory_tree",
        actor_user_id=current_user["id"],
        owner_user_id=scope_user_id,
        metadata={"result_count": len(tree["folders"]) + len(tree["pages"])},
    )
    return ScopeTreeResponse(**tree)


@router.get("/memory-graph")
async def get_memory_graph(
    scope_user_id: UUID = Depends(get_scope),
):
    """The Memory wiki as a graph — pages in the Memory subtree plus the
    links between them. Drives the dashboard's context-graph visual."""
    return await files_tree_service.memory_wiki_graph(scope_user_id)


@router.get("/local-curator-prompt")
async def get_local_curator_prompt(
    current_user: dict = Depends(get_current_user),
):
    """The prompt Stash Desktop's local curator runs headlessly on user
    machines. Fetched fresh before every run, so editing the prompt server-side
    retunes the whole fleet without a desktop-app release."""
    return {"prompt": prompts.LOCAL_CURATOR_PROMPT}


@router.get("/changes")
async def get_changes(
    since: str | None = None,
    since_event: str | None = Query(
        None,
        description="The event half of the read position: resume from just after this event "
        "at `since`, which is how a lane parked inside a saturated instant names where the "
        "last run stopped. Requires `since`; without it there is no window to sit inside.",
    ),
    until: str | None = Query(
        None,
        description="The closing edge of a read window, ISO like `since`: the feed and "
        "`event_backlog` then read only rows created AT OR BEFORE it — the reading of one "
        "part of a history drain, unable to earn a boundary outside its window. Requires "
        "`since`: a closed top with no bottom is not a window. Must be after `since`.",
    ),
    wiki: str = Query(
        curation_service.WIKI_INTERNAL,
        description="Which curator wiki the feed is scoped for: 'internal' (the owner's own "
        "memory) or 'external' (the developer workspace's shared anonymized wiki, whose feed "
        "is restricted to sessions of users who share).",
    ),
    folder: UUID | None = Query(
        None,
        description="Restrict the feed to one session folder — its sessions' events and its "
        "own pages, nothing else. The work set of a folder-scoped curator.",
    ),
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    """The incremental change feed the Memory curator reads: history, changed
    pages (excl. Memory), new files, changed Drive-folder documents, and the
    user's connected sources as pointers (the agent pulls source specifics with
    `stash search`) — the curator never sees its own output.

    `wiki` decides how far the history events are scoped: the external wiki only
    ever receives events from sessions whose end user shares, enforced in SQL.

    `folder` narrows the whole feed to one project folder: only that folder's
    sessions' events and its own pages, and the source-doc/saved/source-pointer
    halves drop out entirely. The scoping is in SQL, so a folder curator is
    never even shown material from outside its folder.

    `since` and `since_event` together are the read position, and both the feed
    and `event_backlog` are read from that one position — a feed that moved the
    cursor and a backlog that did not would report two different truths about the
    same lane.

    `event_backlog` is how much of this wiki's feed is still unread from `since`,
    counted as distinct events over exactly the rows this feed may read — so it
    reaches 0 exactly when the feed comes back empty. It counts history events
    only, not changed pages, new files, source documents, or saves.

    This endpoint is deliberately caller-relative rather than pinned to a row's
    stored pair: `drain_pass_budget` recognises a drain pass by comparing the request's
    position to that pair, so a route that shifted `since` onto the live position would
    both stop recognising that pass and report a backlog for rows the caller was never
    shown. The readout routes answer from the live position; this one answers from
    yours."""
    from datetime import datetime

    if wiki not in curation_service.WIKI_VALUES:
        raise HTTPException(
            status_code=400,
            detail=f"unknown wiki {wiki!r}; expected {' or '.join(curation_service.WIKI_VALUES)}",
        )

    if folder is not None:
        owns = await get_pool().fetchval(
            "SELECT 1 FROM session_folders WHERE id = $1 AND owner_user_id = $2",
            folder,
            scope_user_id,
        )
        if owns is None:
            raise HTTPException(status_code=404, detail="folder not found")

    since_dt = datetime.fromisoformat(since) if since else None
    if since_event and since_dt is None:
        raise HTTPException(
            status_code=400,
            detail="since_event names a position inside an instant: it needs `since` with it",
        )
    if until and since_dt is None:
        raise HTTPException(
            status_code=400,
            detail="until names the closing edge of a window: it needs `since` with it",
        )
    until_dt = None
    if until:
        try:
            until_dt = datetime.fromisoformat(until)
        except ValueError:
            raise HTTPException(status_code=400, detail="until must be an ISO timestamp")
        if since_dt is not None and until_dt <= since_dt:
            raise HTTPException(
                status_code=400,
                detail="until must be after since: a window that closes at or before it "
                "opened admits no time to read",
            )
    try:
        event_id = UUID(since_event) if since_event else None
    except ValueError:
        raise HTTPException(status_code=400, detail="since_event must be an event uuid")

    position = curation_service.Position(since_dt, event_id)
    # A drain pass is the only reader that arrives at its own stored position, and it is
    # handed only what one pass of its wall can carry — the same budget its commit is cut
    # by, so the last event shown is the last event the run may record. Any other reader
    # (`since` naming anything else) is served the whole feed as it always was.
    feed = await curation_service.changes_since(
        scope_user_id,
        current_user["id"],
        position,
        wiki,
        folder,
        until_dt,
        max_event_chars=await curation_service.drain_pass_budget(
            scope_user_id, position, wiki, folder, until_dt
        ),
    )
    feed["event_backlog"] = await curation_service.curator_event_backlog(
        scope_user_id, wiki, position, folder, until_dt
    )
    return feed


@router.post("/memory/recompute", status_code=202)
async def recompute_memory(
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    """Run the Memory curator now instead of waiting for the daily tick — the
    onboarding flow: connect sources, upload documents, watch the wiki build.
    Enforces the same free-tier sleep-time allowance as the scheduler."""
    from ..config import settings
    from ..services import agent_auth, agent_service, scoped_curation_service
    from ..tasks.agent_schedules import run_curator_now

    # A workspace's curator runs on the workspace's own credentials and
    # schedule; a member's recompute button must not silently rebuild their
    # personal memory instead.
    if scope_user_id != current_user["id"]:
        raise HTTPException(
            status_code=403,
            detail="Workspace memory recomputes on the workspace's own schedule.",
        )
    user_id = current_user["id"]
    curator = await agent_service.get_or_create_curator(user_id)
    # Ruling 13 first, before anything is asked of a provider: this curator is scoped
    # exactly when `workspace_for_agent` says so, and a scoped run reads every end user's
    # material in the workspace. An account that made a local model its default moved its
    # inference onto its own box, so the run is refused here, with this route's own 503
    # naming the lane and both ways out, rather than accepted and refused later by the
    # run body. A personal Memory curator (no activated workspace) is not that lane and
    # answers on the box its account chose, unchanged.
    try:
        await scoped_curation_service.require_cross_account_lane(curator)
    except agent_auth.ProviderNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    # The same question the run itself asks, asked the same way: this gate refuses only
    # when `_pending_input` would also decline. Counting from the watermark instead 409d
    # the one lane that had work — a curator mid-history-drain keeps its whole unread
    # backlog behind the watermark by design, so the button said "nothing new" at a lane
    # starving for exactly the material the drain is reading.
    if not await curation_service.has_changes_since(
        user_id, user_id, curation_service.readout_position_of(curator), curator["curator_wiki"]
    ):
        raise HTTPException(status_code=409, detail="Nothing new to curate since the last run.")
    # Resolve the credential BEFORE the allowance gate: the gate may only bind a
    # run the platform pays tokens for, so the metering answer has to exist first.
    # The observable consequence is which 402 a user with both problems gets — the
    # connect-a-model sentence rather than the allowance one, at the same status
    # code. That is the actionable message, and neither refusal charges.
    # This call keeps naming the agent's pin and model: a manual run dials exactly
    # the endpoint the curator's row names (unlike the beat, which passes neither).
    try:
        auth = await agent_auth.resolve(
            user_id,
            curator["model_provider"],
            model_id=curator.get("model_id"),
            credential_id=curator.get("credential_id"),
        )
    except agent_auth.NeedsAuth:
        raise HTTPException(
            status_code=402,
            detail="Connect a Claude, Codex, or OpenRouter key, or a local model, in settings, "
            "or upgrade to Pro to run the Memory curator.",
        )
    except agent_auth.ProviderNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    metered = agent_auth.costs_platform_tokens(auth)
    if metered and agent_service.free_allowance_spent(curator):
        from ..services import billing_service

        if not await billing_service.is_pro(user_id):
            raise HTTPException(
                status_code=402,
                detail=f"Free accounts get {settings.FREE_CURATOR_RUNS_PER_MONTH} sleep-time "
                "curator runs per month; Pro is unlimited.",
            )
    # A curator on the customer's own endpoint is dispatched unmetered, so a manual
    # run there spends no allowance either — the same predicate the beat consults.
    run_curator_now.delay(curator["id"], metered=metered)
    return {"status": "started", "agent_id": curator["id"]}


# --- Curators (list, folder-scoped create/update/retire) ---


@router.get("/curators")
async def list_scope_curators(
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    """Every curator of this scope — the provisioned pair plus folder-scoped
    ones — with what an operator steers them by: schedule, model pick, current
    watermark, last outcome, next run, the guard that last stopped the row's
    catch-up chain, and (on every row whose wiki names a real feed) how much of
    the feed is still unread plus what draining it is projected to cost. A row
    whose wiki names no feed says so with `backlog_unmeasurable` rather than
    rendering an absent count as zero."""
    from ..config import settings
    from ..services import agent_auth, agent_service, billing_service

    await _check_scope_access(scope_user_id, current_user["id"])
    curators = await agent_service.list_curators(scope_user_id)
    # The allowance itself, so no client has to copy a numeral out of config to
    # state a cap. NULL means this account has no cap at all — `is_pro` covers
    # paid Pro, internal, and enterprise (see `billing_service.is_pro`, and
    # `plan_label` for why a granted account is never rendered as a paid one) —
    # so a client renders a denominator only when one is present and never shows
    # a numeral to an account that has none.
    # `month_run_count` on each row is PER CURATOR ROW, not an account total;
    # `config` describes the allowance as an account-level entitlement, and this
    # route does not silently widen that meaning into an aggregate. Its value is
    # the runs that worked in the current calendar month (`month_runs_used`, the
    # reading the gate itself uses), never the raw column, whose number belongs to
    # the month its own anchor names.
    free_runs_per_month = (
        None
        if await billing_service.is_pro(scope_user_id)
        else settings.FREE_CURATOR_RUNS_PER_MONTH
    )
    folder_ids = [UUID(str(c["curator_folder_id"])) for c in curators if c["curator_folder_id"]]
    folders: dict[str, tuple[str, str | None]] = {}
    if folder_ids:
        rows = await get_pool().fetch(
            "SELECT id, name, wiki_folder_id FROM session_folders WHERE id = ANY($1::uuid[])",
            folder_ids,
        )
        folders = {
            str(r["id"]): (r["name"], str(r["wiki_folder_id"]) if r["wiki_folder_id"] else None)
            for r in rows
        }
    out = []
    for c in curators:
        entry = {**c, "next_run_at": agent_service.next_run_at(c)}
        if c["curator_folder_id"]:
            folder_id = str(c["curator_folder_id"])
            name, wiki_folder_id = folders.get(folder_id, (None, None))
            entry["folder_name"] = name
            entry["wiki_folder_id"] = wiki_folder_id
        out.append(entry)

    # The drain control lives on every row, so every row whose wiki names a real feed
    # carries the readout beside it — a workspace or External owner is no longer handed
    # a button with no number next to it. A row whose wiki names no feed is skipped BY
    # NAME, not by catching the ValueError `_feed_conditions` raises for it: such a row
    # gets neither `event_backlog` nor `drain_estimate` plus a `backlog_unmeasurable`
    # reason, so the client says "nothing counted for this row" instead of "counted, and
    # found nothing" — an uncounted feed printed as zero events is the misreading this
    # whole card is about. The readouts are issued concurrently (one drain estimate is
    # ~290 ms of DB work at founder scale, and the External lane has no watermark at all,
    # so a serial per-row walk would multiply the worst read on the board by every
    # member's curator in a shared account).
    async def fill_readout(entry: dict, row: dict) -> None:
        if row["curator_wiki"] not in curation_service.WIKI_VALUES:
            entry["backlog_unmeasurable"] = (
                f"wiki {row['curator_wiki']!r} names no feed; nothing was counted for this row"
            )
            return
        entry["event_backlog"] = await curation_service.curator_readout(
            scope_user_id,
            row,
            folder_id=UUID(str(row["curator_folder_id"])) if row["curator_folder_id"] else None,
        )

    async with asyncio.TaskGroup() as group:
        for entry, row in zip(out, curators, strict=True):
            group.create_task(fill_readout(entry, row))
    # Which provider answers a scoped lane right now, and where that answer came from,
    # keyed on the same scope the rows above belong to: the sentence describes the lanes
    # it is rendered beside, so it reads the scope's account, never the viewer's.
    return {
        "curators": out,
        "free_runs_per_month": free_runs_per_month,
        "scoped_lane": await agent_auth.describe_scoped_lane(scope_user_id),
    }


@router.post("/curators", status_code=201)
async def create_scope_folder_curator(
    req: FolderCuratorCreateRequest,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    """Bind a curator to one session folder: it reads that folder's scoped feed
    and writes that folder's wiki. Idempotent — re-posting the same folder
    returns the existing curator. With no model selection it inherits the
    workspace curator's resolution (the default curator model); an explicit
    `model_provider` is restricted to `local` while folder curation is
    dogfooded against a self-hosted endpoint, `model_id` picks which model on
    it, and `credential_id` pins which connected endpoint to dial.
    `digest_provider`/`digest_model_id` optionally split the run: a second
    model reads the raw feed first, the curator writes from its report."""
    from ..services import agent_service

    await _check_scope_access(scope_user_id, current_user["id"])
    curator = await agent_service.create_folder_curator(
        scope_user_id,
        req.folder_id,
        req.model_provider,
        req.model_id,
        req.credential_id,
        req.digest_provider,
        req.digest_model_id,
    )
    return {"curator": curator}


@router.patch("/curators/{agent_id}")
async def update_scope_curator(
    agent_id: UUID,
    req: FolderCuratorUpdateRequest,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    """Retune one of this scope's curators: its model pick, provider, digest
    model, schedule cadence, or run ceiling. Only fields present in the body
    change."""
    from ..services import agent_service

    curator = await agent_service.get_curator_by_id(agent_id)
    if curator is None or UUID(str(curator["user_id"])) != scope_user_id:
        raise HTTPException(status_code=404, detail="curator not found")
    fields = {
        name: getattr(req, name)
        for name in (
            "model_provider",
            "model_id",
            "credential_id",
            "schedule_cron",
            "digest_provider",
            "digest_model_id",
            "turn_timeout_seconds",
        )
        if name in req.model_fields_set
    }
    return {"curator": await agent_service.update_curator(agent_id, **fields)}


@router.delete("/curators/{agent_id}")
async def delete_scope_curator(
    agent_id: UUID,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    """Retire a folder curator. The provisioned workspace pair is permanent —
    disable one by clearing its schedule through PATCH instead."""
    from ..services import agent_service

    curator = await agent_service.get_curator_by_id(agent_id)
    if curator is None or UUID(str(curator["user_id"])) != scope_user_id:
        raise HTTPException(status_code=404, detail="curator not found")
    if not curator["curator_folder_id"]:
        raise HTTPException(
            status_code=400,
            detail="workspace curators are permanent; clear their schedule to idle them",
        )
    await agent_service.delete_curator(agent_id)
    return {"ok": True}


@router.post("/curators/{agent_id}/drain", status_code=202)
async def drain_scope_curator(
    agent_id: UUID,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    """Ask this one curator to drain its whole history, now, on every hop.

    One dispatch of the existing task: `run_curator_now(full_history=True)`. The
    chain it starts is the one the daily cron starts — `_queue_curator_catchup`
    re-dispatches with `countdown=15` and no cap on the number of passes — so this
    route adds no scheduler, no beat entry, and no second chain.

    Refusals, in order, each before anything is dispatched:

    1. Unknown or foreign lane -> 404. The same ownership shape the PATCH and
       DELETE neighbours use. Unlike `delete_scope_curator`, a workspace curator is
       NOT refused here: the control is on every row, and a scoped or External lane
       is a legitimate drain target.
    2. Unrunnable lane -> 402 / 503 with the guard's own sentence. `require_run_auth`
       calls `require_cross_account_lane` internally, so a flagged account's scoped
       lane is refused HERE instead of dispatching a task that dies on the same
       guard inside the worker. A lane with two problems gets the runnability
       sentence before the allowance one, and neither refusal charges.
    3. Allowance spent -> 402, the same sentence `recompute_memory` uses. A press
       costs exactly one charged pass: the passes the chain adds after it dispatch
       with `metered=False, platform_initiated=True`, which `_chain_permitted` rations.
    4. Nothing left to read -> 409 quoting the row's own number. The `draining`
       conjunct is load-bearing: the danger this gate closes is a press that seeds a
       fresh full-history drain at `DRAIN_BEGINNING` over an empty feed (the run
       skips `_plan_backlog_drain` precisely for `full_history`, so a caught-up lane
       re-reads its whole corpus). A lane with a drain already open CANNOT be
       re-seeded — that dispatch resumes the pair it finds, whose own INFO line says
       so — so refusing it would strand a lane mid-descent. The number quoted is the
       folder-aware readout's `distinct_events`, never `has_changes_since` at the
       watermark: the comment on `recompute_memory`'s gate records exactly that
       wrong-lane 409 bug, and the refused number must be the number the row shows.
       Deliberate limit: `_pending_input` (the chain's own finish question) asks a
       cheaper question with different session/window rules, so a press can in
       principle be refused by this count while a run would then stop immediately at
       `guard=no_pending_input`. The UI does not merge the two numbers either.

    What one press sets in motion differs by shape, and the operator reads the answer
    off the row: a personal lane (every folder curator, since `workspace_for_agent`
    refuses to scope one) enters the planned-drain branch and is driven onward by the
    part coordinator with `metered=False` parts and no cron; a personal lane resuming
    an un-parted pair, and every scoped lane, are driven onward by the catch-up
    chain's `countdown=15` re-dispatch, which is where the guard tokens get recorded.
    An idle (`schedule_cron IS NULL`) curator still runs this one pass — the
    off-guard is keyed on the trigger, not on the schedule — and on the chain shapes
    its next hop then stops at `guard=curator_off`, now visible on the row rather
    than only in the log.
    """
    from ..config import settings
    from ..services import (
        agent_auth,
        agent_service,
        billing_service,
        curation_service,
        scoped_curation_service,
    )
    from ..tasks.agent_schedules import run_curator_now

    curator = await agent_service.get_curator_by_id(agent_id)
    if curator is None or UUID(str(curator["user_id"])) != scope_user_id:
        raise HTTPException(status_code=404, detail="curator not found")
    try:
        metered = await scoped_curation_service.require_run_auth(curator)
    except agent_auth.NeedsAuth:
        raise HTTPException(
            status_code=402,
            detail="Connect a Claude, Codex, or OpenRouter key, or a local model, in settings, "
            "or upgrade to Pro to run the curator.",
        ) from None
    except agent_auth.ProviderNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if metered and agent_service.free_allowance_spent(curator):
        if not await billing_service.is_pro(scope_user_id):
            raise HTTPException(
                status_code=402,
                detail=f"Free accounts get {settings.FREE_CURATOR_RUNS_PER_MONTH} sleep-time "
                "curator runs per month; Pro is unlimited.",
            )
    readout = await curation_service.curator_readout(
        scope_user_id,
        curator,
        folder_id=UUID(str(curator["curator_folder_id"])) if curator["curator_folder_id"] else None,
    )
    if readout["distinct_events"] == 0 and not readout["draining"]:
        raise HTTPException(
            status_code=409,
            detail=f"Nothing left to drain: this curator has {readout['distinct_events']} unread "
            "events and no history drain open. A full-history press on a caught-up lane "
            "would re-read the whole corpus from the beginning.",
        )
    run_curator_now.delay(curator["id"], full_history=True, metered=metered)
    return {"status": "draining", "agent_id": str(curator["id"])}


# --- Folders ---


@router.get("/folders", response_model=FolderListResponse)
async def list_folders(
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    owner_user_id = scope_user_id
    await _check_scope_access(owner_user_id, current_user["id"])
    folders = await files_tree_service.list_folders(owner_user_id, current_user["id"])
    return FolderListResponse(folders=[FolderResponse(**f) for f in folders])


@router.post("/folders", response_model=FolderResponse, status_code=201)
async def create_folder(
    req: FolderCreateRequest,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    owner_user_id = scope_user_id
    if req.parent_folder_id is None:
        await _check_scope_write(owner_user_id, current_user["id"])
    else:
        await _check_scope_owns_folder(owner_user_id, req.parent_folder_id)
        await _check_content_access(
            "folder",
            req.parent_folder_id,
            owner_user_id,
            current_user["id"],
            require="write",
        )
    try:
        folder = await files_tree_service.create_folder(
            owner_user_id,
            req.name,
            current_user["id"],
            parent_folder_id=req.parent_folder_id,
        )
    except DuplicateFolderName as e:
        raise HTTPException(status_code=409, detail=str(e))
    return FolderResponse(**folder)


@router.get("/folders/{folder_id}", response_model=FolderResponse)
async def get_folder(
    folder_id: UUID,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    owner_user_id = scope_user_id
    folder = await _check_scope_owns_folder(owner_user_id, folder_id)
    await _check_content_access("folder", folder_id, owner_user_id, current_user["id"])
    return FolderResponse(**folder)


@router.get("/folders/{folder_id}/contents")
async def get_folder_contents(
    folder_id: UUID,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    """Immediate children of a folder — subfolders, pages, files — plus
    the breadcrumb chain from scope root down to this folder. Powers
    the unified Files tree (sidebar lazy-expand + folder detail page)."""
    owner_user_id = scope_user_id
    folder = await _check_scope_owns_folder(owner_user_id, folder_id)
    await _check_content_access("folder", folder_id, owner_user_id, current_user["id"])
    pool = get_pool()

    # Breadcrumb ancestry via recursive CTE
    ancestry_rows = await pool.fetch(
        """
        WITH RECURSIVE chain AS (
          SELECT id, name, parent_folder_id, is_skill, 0 AS depth
          FROM folders WHERE id = $1
          UNION ALL
          SELECT f.id, f.name, f.parent_folder_id, f.is_skill, c.depth + 1
          FROM folders f JOIN chain c ON c.parent_folder_id = f.id
        )
        SELECT id, name, is_skill FROM chain ORDER BY depth DESC
        """,
        folder_id,
    )
    breadcrumbs = [
        {"id": str(r["id"]), "name": r["name"], "is_skill": bool(r["is_skill"])}
        for r in ancestry_rows
    ]

    readable_folder = permission_service.readable_content_condition("folder", "f", 3)
    readable_page = permission_service.readable_content_condition("page", "p", 3)
    readable_file = permission_service.readable_content_condition("file", "fi", 3)
    readable_table = permission_service.readable_content_condition("table", "t", 3)
    subfolders = await pool.fetch(
        "SELECT id, name, created_at, is_protected, "
        "       ("
        "         SELECT COUNT(*) FROM pages p WHERE p.folder_id = f.id "
        "         AND p.owner_user_id = $2 "
        "         AND p.deleted_at IS NULL "
        f"         AND {readable_page}"
        "       ) AS page_count, "
        "       ("
        "         SELECT COUNT(*) FROM files fi WHERE fi.folder_id = f.id "
        "         AND fi.owner_user_id = $2 "
        "         AND fi.deleted_at IS NULL "
        f"         AND {readable_file}"
        "       ) AS file_count "
        "FROM folders f WHERE f.parent_folder_id = $1 AND f.owner_user_id = $2 "
        f"AND {readable_folder} "
        f"AND {skill_service.not_skill_folder_pred('f')} "
        "ORDER BY name",
        folder_id,
        owner_user_id,
        current_user["id"],
    )
    pages = await pool.fetch(
        "SELECT id, name, content_type, created_at FROM pages p WHERE p.folder_id = $1 "
        "AND p.owner_user_id = $2 "
        "AND p.deleted_at IS NULL "
        f"AND {readable_page} "
        "ORDER BY name",
        folder_id,
        owner_user_id,
        current_user["id"],
    )
    files = await pool.fetch(
        "SELECT id, name, size_bytes, content_type, created_at, linked_table_id "
        "FROM files fi WHERE fi.folder_id = $1 AND fi.owner_user_id = $2 "
        "AND fi.deleted_at IS NULL "
        f"AND {readable_file} "
        "ORDER BY created_at DESC",
        folder_id,
        owner_user_id,
        current_user["id"],
    )
    tables = await pool.fetch(
        "SELECT id, name, created_at, "
        "(SELECT COUNT(*) FROM table_rows tr WHERE tr.table_id = t.id) AS row_count "
        "FROM tables t WHERE t.folder_id = $1 AND t.owner_user_id = $2 "
        f"AND {readable_table} "
        "ORDER BY name",
        folder_id,
        owner_user_id,
        current_user["id"],
    )
    subfolders = [dict(r) for r in subfolders]
    pages = [dict(r) for r in pages]
    files = [dict(r) for r in files]
    tables = [dict(r) for r in tables]

    file_payload = [
        {
            "id": str(f["id"]),
            "name": f["name"],
            "size_bytes": f["size_bytes"],
            "content_type": f["content_type"],
            "url": None,
            "created_at": f["created_at"],
            "linked_table_id": str(f["linked_table_id"]) if f["linked_table_id"] else None,
        }
        for f in files
    ]

    return {
        "folder": {
            "id": str(folder["id"]),
            "name": folder["name"],
            "parent_folder_id": (
                str(folder["parent_folder_id"]) if folder["parent_folder_id"] else None
            ),
            "is_skill": bool(breadcrumbs and breadcrumbs[-1]["is_skill"]),
        },
        "breadcrumbs": breadcrumbs,
        "subfolders": [
            {
                "id": str(r["id"]),
                "name": r["name"],
                "page_count": int(r["page_count"] or 0),
                "file_count": int(r["file_count"] or 0),
                "is_protected": r["is_protected"],
                "created_at": r["created_at"],
            }
            for r in subfolders
        ],
        "pages": [
            {
                "id": str(r["id"]),
                "name": r["name"],
                "content_type": r["content_type"],
                "created_at": r["created_at"],
            }
            for r in pages
        ],
        "files": file_payload,
        "tables": [
            {
                "id": str(r["id"]),
                "name": r["name"],
                "row_count": int(r["row_count"] or 0),
                "created_at": r["created_at"],
            }
            for r in tables
        ],
    }


@router.patch("/folders/{folder_id}", response_model=FolderResponse)
async def update_folder(
    folder_id: UUID,
    req: FolderUpdateRequest,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    owner_user_id = scope_user_id
    await _check_scope_owns_folder(owner_user_id, folder_id)
    await _check_content_access(
        "folder",
        folder_id,
        owner_user_id,
        current_user["id"],
        require="write",
    )
    if req.parent_folder_id is not None and not req.move_to_root:
        await _check_scope_owns_folder(owner_user_id, req.parent_folder_id)
        await _check_content_access(
            "folder",
            req.parent_folder_id,
            owner_user_id,
            current_user["id"],
            require="write",
        )
    try:
        folder = await files_tree_service.update_folder(
            folder_id,
            owner_user_id,
            name=req.name,
            parent_folder_id=req.parent_folder_id,
            move_to_root=req.move_to_root,
        )
    except DuplicateFolderName as e:
        raise HTTPException(status_code=409, detail=str(e))
    except FolderCycle as e:
        raise HTTPException(status_code=400, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not folder:
        raise HTTPException(status_code=404, detail="Folder not found")
    return FolderResponse(**folder)


@router.delete("/folders/{folder_id}", status_code=204)
async def delete_folder(
    folder_id: UUID,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    owner_user_id = scope_user_id
    await _check_scope_owns_folder(owner_user_id, folder_id)
    await _check_content_access(
        "folder",
        folder_id,
        owner_user_id,
        current_user["id"],
        require="write",
    )
    try:
        deleted = await files_tree_service.delete_folder(
            folder_id, owner_user_id, current_user["id"]
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not deleted:
        raise HTTPException(status_code=404, detail="Folder not found")


@router.post("/folders/{folder_id}/copy", response_model=FolderResponse, status_code=201)
async def copy_folder(
    folder_id: UUID,
    req: CopyRequest,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    owner_user_id = scope_user_id
    await _check_scope_owns_folder(owner_user_id, folder_id)
    await _check_content_access("folder", folder_id, owner_user_id, current_user["id"])
    if req.target_folder_id is not None:
        await _check_scope_owns_folder(owner_user_id, req.target_folder_id)
        await _check_content_access(
            "folder", req.target_folder_id, owner_user_id, current_user["id"], require="write"
        )
    else:
        await _check_scope_write(owner_user_id, current_user["id"])
    try:
        folder = await files_tree_service.copy_folder(
            folder_id, owner_user_id, current_user["id"], target_parent_id=req.target_folder_id
        )
    except FolderCycle as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not folder:
        raise HTTPException(status_code=404, detail="Folder not found")
    return FolderResponse(**folder)


# --- Pages ---


@router.post("/pages/new", response_model=PageResponse, status_code=201)
async def create_page(
    req: PageCreateRequest,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    owner_user_id = scope_user_id
    if req.folder_id is None:
        await _check_scope_write(owner_user_id, current_user["id"])
    else:
        await _check_scope_owns_folder(owner_user_id, req.folder_id)
        await _check_content_access(
            "folder",
            req.folder_id,
            owner_user_id,
            current_user["id"],
            require="write",
        )
    end_user = None
    if req.user_id is not None:
        try:
            end_user = await end_user_service.resolve_end_user_for_scope(owner_user_id, req.user_id)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
    page = await files_tree_service.create_page_unique(
        owner_user_id,
        req.name,
        current_user["id"],
        req.folder_id,
        content=req.content,
        content_type=req.content_type,
        content_html=req.content_html,
        html_layout=req.html_layout,
        end_user_id=end_user["id"] if end_user else None,
    )
    # The creator just wrote it; the response must not demote the editor.
    return PageResponse(**{**page, "can_write": True})


@router.post("/pages/{page_id}/copy", response_model=PageResponse, status_code=201)
async def copy_page(
    page_id: UUID,
    req: CopyRequest,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    owner_user_id = scope_user_id
    await _check_content_access("page", page_id, owner_user_id, current_user["id"])
    if req.target_folder_id is not None:
        await _check_scope_owns_folder(owner_user_id, req.target_folder_id)
        await _check_content_access(
            "folder", req.target_folder_id, owner_user_id, current_user["id"], require="write"
        )
    else:
        await _check_scope_write(owner_user_id, current_user["id"])
    page = await files_tree_service.copy_page(
        page_id, owner_user_id, current_user["id"], target_folder_id=req.target_folder_id
    )
    if not page:
        raise HTTPException(status_code=404, detail="Page not found")
    return PageResponse(**{**page, "can_write": True})


@router.get("/pages/semantic-search")
async def semantic_search_pages(
    q: str,
    limit: int = 20,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    owner_user_id = scope_user_id
    await _check_scope_access(owner_user_id, current_user["id"])
    from ..services import embeddings as embedding_service

    if not embedding_service.is_configured():
        raise HTTPException(status_code=503, detail="Embedding service not configured")
    query_embedding = await embedding_service.embed_text(q)
    if query_embedding is None:
        raise HTTPException(status_code=500, detail="Failed to embed query")
    pages = await files_tree_service.search_pages_vector(
        owner_user_id,
        query_embedding,
        limit,
        current_user["id"],
    )
    return {"pages": pages}


@router.get("/pages/search")
async def search_pages(
    q: str = Query(..., min_length=1),
    limit: int = Query(20, ge=1, le=100),
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    owner_user_id = scope_user_id
    await _check_scope_access(owner_user_id, current_user["id"])
    pages = await files_tree_service.search_pages_fts(owner_user_id, q, limit, current_user["id"])
    return {"pages": pages}


@canonical_router.get("/pages/{page_id}", response_model=PageResponse)
async def get_page_by_id(
    page_id: UUID,
    current_user: dict | None = Depends(get_current_user_optional),
):
    """Optional auth: a page with a public link ("anyone with the link") is
    readable while logged out. Any failure is a 404: an unscoped lookup must not
    confirm that a page the caller can't read exists."""
    viewer_id = current_user["id"] if current_user else None
    page = await files_tree_service.get_page_by_id(page_id, viewer_id)
    if not page:
        raise HTTPException(status_code=404, detail="Page not found")
    await security_audit_service.record_content_read(
        target_type="page",
        target_id=str(page_id),
        actor_user_id=viewer_id,
        owner_user_id=page["owner_user_id"],
    )
    can_write = viewer_id is not None and await permission_service.check_access(
        "page", page_id, viewer_id, owner_user_id=page["owner_user_id"], require="write"
    )
    return PageResponse(**page, can_write=can_write)


@router.get("/pages/{page_id}", response_model=PageResponse)
async def get_page(
    page_id: UUID,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    owner_user_id = scope_user_id
    # Scope-bound: get_page filters on owner_user_id == the active scope, so this
    # only ever returns pages in that scope. Cross-scope reads of shared/public
    # pages go through the canonical /api/v1/pages/{id} route (get_page_by_id),
    # which resolves the real owner before enforcing check_access.
    page = await files_tree_service.get_page(page_id, owner_user_id, current_user["id"])
    if not page:
        raise HTTPException(status_code=404, detail="Page not found")
    await security_audit_service.record_content_read(
        target_type="page",
        target_id=str(page_id),
        actor_user_id=current_user["id"],
        owner_user_id=owner_user_id,
    )
    can_write = await permission_service.check_access(
        "page", page_id, current_user["id"], owner_user_id=owner_user_id, require="write"
    )
    return PageResponse(**page, can_write=can_write)


@router.get("/pages/{page_id}/download")
async def download_page(
    page_id: UUID,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    """Raw page body, parallel to /files/{file_id}/download.

    Returns the page's markdown source (or HTML, for html-typed pages) so
    callers can export, diff, or feed it to other tools the same way they
    would a binary file. Permission is the existing page-read check —
    the scope owner plus anyone the page is shared with.
    """
    owner_user_id = scope_user_id
    page = await files_tree_service.get_page(page_id, owner_user_id, current_user["id"])
    if not page:
        raise HTTPException(status_code=404, detail="Page not found")
    await security_audit_service.record_content_read(
        target_type="page",
        target_id=str(page_id),
        actor_user_id=current_user["id"],
        owner_user_id=owner_user_id,
    )
    is_html = (page.get("content_type") or "").lower() == "html"
    body = (page.get("content_html") if is_html else page.get("content_markdown")) or ""
    suffix = ".html" if is_html else ".md"
    media = "text/html; charset=utf-8" if is_html else "text/markdown; charset=utf-8"
    name = page.get("name") or "page"
    filename = name if name.lower().endswith(suffix) else f"{name}{suffix}"
    return Response(
        content=body,
        media_type=media,
        headers={
            "Content-Disposition": f"inline; filename*=UTF-8''{quote(filename)}",
        },
    )


@router.patch("/pages/{page_id}", response_model=PageResponse)
async def update_page(
    page_id: UUID,
    req: PageUpdateRequest,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    owner_user_id = scope_user_id
    await _check_content_access(
        "page",
        page_id,
        owner_user_id,
        current_user["id"],
        require="write",
    )
    if req.folder_id is not None and not req.move_to_root:
        await _check_scope_owns_folder(owner_user_id, req.folder_id)
        await _check_content_access(
            "folder",
            req.folder_id,
            owner_user_id,
            current_user["id"],
            require="write",
        )

    try:
        page = await files_tree_service.update_page(
            page_id,
            owner_user_id,
            current_user["id"],
            name=req.name,
            folder_id=req.folder_id,
            content=req.content,
            content_type=req.content_type,
            content_html=req.content_html,
            html_layout=req.html_layout,
            move_to_root=req.move_to_root,
            expected_content_hash=req.expected_content_hash,
        )
    except DuplicatePageName as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except files_tree_service.ConcurrentEditError:
        raise HTTPException(
            status_code=409,
            detail="This page changed since you loaded it — read it again and apply your edit on top.",
        )
    if not page:
        raise HTTPException(status_code=404, detail="Page not found")
    # Write access was checked above; a save response must not flip the
    # editor read-only by omitting the flag.
    return PageResponse(**{**page, "can_write": True})


@router.delete("/pages/{page_id}", status_code=204)
async def delete_page(
    page_id: UUID,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    owner_user_id = scope_user_id
    await _check_content_access(
        "page",
        page_id,
        owner_user_id,
        current_user["id"],
        require="write",
    )
    try:
        deleted = await files_tree_service.delete_page(page_id, owner_user_id, current_user["id"])
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not deleted:
        raise HTTPException(status_code=404, detail="Page not found")


@router.post("/pages/{page_id}/restore", status_code=204)
async def restore_page(
    page_id: UUID,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    owner_user_id = scope_user_id
    await _check_content_access("page", page_id, owner_user_id, current_user["id"], require="write")
    restored = await files_tree_service.restore_page(page_id, owner_user_id, current_user["id"])
    if not restored:
        raise HTTPException(status_code=404, detail="Page not in trash")


@router.delete("/pages/{page_id}/purge", status_code=204)
async def purge_page(
    page_id: UUID,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    """Permanent delete — only callable on a page already in trash."""
    owner_user_id = scope_user_id
    await _check_content_access("page", page_id, owner_user_id, current_user["id"], require="write")
    purged = await files_tree_service.purge_page(page_id, owner_user_id)
    if not purged:
        raise HTTPException(status_code=404, detail="Page not in trash")
    await security_audit_service.record_content_lifecycle_event(
        operation="purged",
        actor_user_id=current_user["id"],
        owner_user_id=owner_user_id,
        target_type="page",
        target_id=page_id,
    )


# --- Page comments ---


async def _check_page_in_scope(owner_user_id: UUID, page_id: UUID) -> None:
    pool = get_pool()
    found = await pool.fetchval(
        "SELECT 1 FROM pages WHERE id = $1 AND owner_user_id = $2 AND deleted_at IS NULL",
        page_id,
        owner_user_id,
    )
    if not found:
        raise HTTPException(status_code=404, detail="Page not found")


@router.get(
    "/pages/{page_id}/comments/threads",
    response_model=CommentThreadListResponse,
)
async def list_comment_threads(
    page_id: UUID,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    owner_user_id = scope_user_id
    await _check_content_access("page", page_id, owner_user_id, current_user["id"])
    await _check_page_in_scope(owner_user_id, page_id)
    threads = await comment_service.list_threads(page_id)
    return CommentThreadListResponse(threads=[CommentThread(**t) for t in threads])


@router.post(
    "/pages/{page_id}/comments/threads",
    response_model=CommentThread,
    status_code=201,
)
async def create_comment_thread(
    page_id: UUID,
    req: CommentThreadCreateRequest,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    owner_user_id = scope_user_id
    # Commenting needs at least the 'comment' share level (the scope owner
    # always qualifies); a plain read-only share can view but not comment.
    await _check_content_access(
        "page", page_id, owner_user_id, current_user["id"], require="comment"
    )
    await _check_page_in_scope(owner_user_id, page_id)
    thread = await comment_service.create_thread(
        page_id,
        quoted_text=req.quoted_text,
        prefix=req.prefix,
        suffix=req.suffix,
        body=req.body,
        created_by=current_user["id"],
    )
    return CommentThread(**thread)


@router.post(
    "/pages/{page_id}/comments/threads/{thread_id}/messages",
    response_model=CommentThread,
    status_code=201,
)
async def reply_to_thread(
    page_id: UUID,
    thread_id: UUID,
    req: CommentReplyRequest,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    owner_user_id = scope_user_id
    await _check_content_access(
        "page", page_id, owner_user_id, current_user["id"], require="comment"
    )
    await _check_page_in_scope(owner_user_id, page_id)
    thread = await comment_service.add_reply(thread_id, body=req.body, author_id=current_user["id"])
    if thread is None:
        raise HTTPException(status_code=404, detail="Thread not found")
    return CommentThread(**thread)


@router.patch(
    "/pages/{page_id}/comments/threads/{thread_id}",
    response_model=CommentThread,
)
async def update_thread_resolved(
    page_id: UUID,
    thread_id: UUID,
    req: CommentResolveRequest,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    owner_user_id = scope_user_id
    await _check_content_access("page", page_id, owner_user_id, current_user["id"])
    await _check_page_in_scope(owner_user_id, page_id)
    thread = await comment_service.set_resolved(
        thread_id, resolved=req.resolved, user_id=current_user["id"]
    )
    if thread is None:
        raise HTTPException(status_code=404, detail="Thread not found")
    return CommentThread(**thread)


@router.delete(
    "/pages/{page_id}/comments/threads/{thread_id}",
    status_code=204,
)
async def delete_comment_thread(
    page_id: UUID,
    thread_id: UUID,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    """Delete an entire thread. Only the thread creator is allowed."""
    owner_user_id = scope_user_id
    await _check_content_access("page", page_id, owner_user_id, current_user["id"])
    await _check_page_in_scope(owner_user_id, page_id)
    result = await comment_service.delete_thread(thread_id, user_id=current_user["id"])
    if result == "not_found":
        raise HTTPException(status_code=404, detail="Thread not found")
    if result == "forbidden":
        raise HTTPException(status_code=403, detail="Only the thread author can delete it")


@router.delete(
    "/pages/{page_id}/comments/messages/{message_id}",
)
async def delete_comment_message(
    page_id: UUID,
    message_id: UUID,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    """Delete a single message. Author only. If the deleted message was
    the last one in its thread, the thread is auto-deleted and the
    response body's `thread` field is null — the frontend should then
    strip the inline anchor from the page content.
    """
    owner_user_id = scope_user_id
    await _check_content_access("page", page_id, owner_user_id, current_user["id"])
    await _check_page_in_scope(owner_user_id, page_id)
    status, thread = await comment_service.delete_message(message_id, user_id=current_user["id"])
    if status == "not_found":
        raise HTTPException(status_code=404, detail="Message not found")
    if status == "forbidden":
        raise HTTPException(status_code=403, detail="Only the author can delete this message")
    if status == "ok_thread_gone":
        return {"thread": None, "thread_deleted": True}
    return {"thread": CommentThread(**thread), "thread_deleted": False}


@router.post(
    "/pages/{page_id}/comments/reconcile",
    status_code=204,
)
async def reconcile_comment_anchors(
    page_id: UUID,
    req: CommentReconcileRequest,
    current_user: dict = Depends(get_current_user),
    scope_user_id: UUID = Depends(get_scope),
):
    """Mark threads whose inline anchor is missing as orphaned.

    The editor posts the set of `data-comment-id` values that are still
    present in the content right after each save. Threads not in the set
    flip to orphaned = true; threads in the set flip back to false.
    Resolved threads are left alone.
    """
    owner_user_id = scope_user_id
    await _check_scope_write(owner_user_id, current_user["id"])
    await _check_content_access("page", page_id, owner_user_id, current_user["id"], require="write")
    await _check_page_in_scope(owner_user_id, page_id)
    await comment_service.reconcile_orphans(page_id, req.present_ids)
