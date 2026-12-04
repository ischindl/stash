"""AI session title generation tasks."""

from __future__ import annotations

from uuid import UUID

from ..celery_app import celery
from ..database import get_pool
from ..services import session_title_service
from ._celery_helpers import run_async

MAX_SOURCE_CHARS = 2_000
RECONCILE_BATCH_SIZE = 25


def _clean_text(text: str) -> str:
    return " ".join(text.split())


def _clean_title(text: str) -> str:
    return session_title_service.clean_generated_title(text)


async def _session_stats(owner_user_id: UUID, session_id: str) -> dict | None:
    pool = get_pool()
    row = await pool.fetchrow(
        """
        SELECT
          h.session_id,
          COUNT(*)::INT AS event_count,
          MAX(h.created_at) AS last_at
        FROM history_events h
        JOIN sessions s ON s.owner_user_id = h.owner_user_id AND s.session_id = h.session_id
        WHERE h.owner_user_id = $1
          AND h.session_id = $2
          AND NULLIF(BTRIM(h.content), '') IS NOT NULL
          AND s.deleted_at IS NULL
        GROUP BY h.session_id
        """,
        owner_user_id,
        session_id,
    )
    return dict(row) if row else None


async def _session_events(owner_user_id: UUID, session_id: str) -> list[dict]:
    pool = get_pool()
    rows = await pool.fetch(
        """
        SELECT event_type, tool_name, content
        FROM history_events
        WHERE owner_user_id = $1
          AND session_id = $2
          AND NULLIF(BTRIM(content), '') IS NOT NULL
        ORDER BY created_at ASC, id ASC
        LIMIT 16
        """,
        owner_user_id,
        session_id,
    )
    return [dict(row) for row in rows]


def _source_text(events: list[dict]) -> str:
    parts: list[str] = []
    for event in events:
        label = event["event_type"] or "event"
        if event["tool_name"]:
            label = f"{label}:{event['tool_name']}"
        content = _clean_text(event["content"] or "")
        if content:
            parts.append(f"{label}: {content[:600]}")
    return "\n".join(parts)[:MAX_SOURCE_CHARS]


async def _generate_title(owner_user_id: UUID, source: str) -> str:
    """The title, from whichever provider answers for THIS owner.

    A title is built out of the account's own transcript, so a flagged owner's titles
    travel to the box they named: leaving this lane on the backend's key would make the
    account default's claim false exactly where a customer's own words cross the wire.
    An owner who marked nothing gets the deployment's provider through the same Route,
    with the same model, the same 48-token ceiling and the same words as before.
    """
    from ..services import agent_auth, llm

    route = await agent_auth.account_route(owner_user_id)
    turn = await route.complete(
        tier=llm.ModelTier.FAST,
        system=(
            "You are given the transcript of a coding-agent session inside "
            "<transcript> tags. Write a concise title for it: 3 to 8 words "
            "naming the specific task or outcome. Never reply to the "
            "transcript or continue its conversation. If it contains little "
            "content, title whatever is there — never ask for more context. "
            "Do not include ticket IDs, agent names, session IDs, dates, or "
            "the word session. Return only the title text."
        ),
        messages=[{"role": "user", "content": f"<transcript>\n{source}\n</transcript>"}],
        tools=[],
        max_tokens=48,
    )
    return _clean_title(turn.text)


async def _generate_for_session(owner_user_id: UUID, session_id: str) -> str:
    stats = await _session_stats(owner_user_id, session_id)
    if not stats:
        return "missing"

    source_hash = session_title_service.source_hash(stats)
    pool = get_pool()
    cached = await pool.fetchrow(
        "SELECT title_source_hash AS source_hash, title_user_set AS user_set "
        "FROM sessions "
        "WHERE owner_user_id = $1 AND session_id = $2 AND title IS NOT NULL",
        owner_user_id,
        session_id,
    )
    # A user-set (or already-fresh) title needs no LLM, so decide that before the
    # API-key gate — otherwise a manual rename gets clobbered / reported as
    # "unconfigured" on a server without an Anthropic key.
    if cached and cached["user_set"]:
        return "user-set"
    if cached and cached["source_hash"] == source_hash:
        return "fresh"

    events = await _session_events(owner_user_id, session_id)
    source = _source_text(events)
    if not source:
        return "empty"

    if not await session_title_service.title_lane_configured(owner_user_id):
        return "unconfigured"

    status = "generated"
    title = await _generate_title(owner_user_id, source)
    if not title:
        # The model replied to the transcript instead of titling it and the
        # output was rejected. Cache the deterministic event-derived title so
        # this session isn't re-sent to the LLM on every listing.
        title = session_title_service.title_from_events(events, session_id)
        status = "derived"

    await pool.execute(
        """
        UPDATE sessions SET
          title = $3,
          title_source_hash = $4,
          title_updated_at = now()
        WHERE owner_user_id = $1 AND session_id = $2
        """,
        owner_user_id,
        session_id,
        title,
        source_hash,
    )
    return status


@celery.task(name="backend.tasks.session_titles.generate_session_title")
def generate_session_title(owner_user_id: str, session_id: str) -> str:
    return run_async(_generate_for_session(UUID(owner_user_id), session_id))


async def _reconcile_missing() -> int:
    pool = get_pool()
    rows = await pool.fetch(
        """
        SELECT h.owner_user_id, h.session_id
        FROM history_events h
        JOIN sessions s ON s.owner_user_id = h.owner_user_id AND s.session_id = h.session_id
        WHERE h.owner_user_id IS NOT NULL
          AND h.session_id IS NOT NULL
          AND s.title IS NULL
          AND s.deleted_at IS NULL
          AND NULLIF(BTRIM(h.content), '') IS NOT NULL
        GROUP BY h.owner_user_id, h.session_id
        ORDER BY MAX(h.created_at) DESC
        LIMIT $1
        """,
        RECONCILE_BATCH_SIZE,
    )
    # The gate moved from the whole sweep to each owner. Reading the backend's key once
    # here decided the sweep for every account, so a flagged account on a keyless box was
    # skipped forever, and it would keep an account that named a box off its own provider.
    enqueued = 0
    for row in rows:
        owner = UUID(str(row["owner_user_id"]))
        # The gate stays unprobed on purpose, and a flagged owner whose box is off is
        # therefore still enqueued every sweep: the predicate behind it never knocks (see
        # `session_title_service.title_lane_configured`), and a box that is down owes the
        # generator's loud refusal, not a sweep that quietly stops offering titles to the
        # one account that asked for them. The batch limit is what bounds that churn.
        if not await session_title_service.title_lane_configured(owner):
            continue
        generate_session_title.delay(str(owner), row["session_id"])
        enqueued += 1
    return enqueued


@celery.task(name="backend.tasks.session_titles.reconcile_missing")
def reconcile_missing() -> int:
    return run_async(_reconcile_missing())
