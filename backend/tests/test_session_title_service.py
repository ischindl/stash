from uuid import UUID

import pytest
from cryptography.fernet import Fernet

from backend.services import session_title_service
from backend.services.session_title_service import (
    clean_generated_title,
    title_from_events,
    title_from_text,
)


def test_title_from_text_uses_first_non_empty_line():
    title = title_from_text(
        "\n\ncan you read this PRD for Stash - does it contradict itself anywhere?\n\nhttps://example.com",
        "session-1",
    )

    assert title == "Read this PRD for Stash - does it contradict itself anywhere"


def test_title_from_events_prefers_user_prompt():
    title = title_from_events(
        [
            {
                "event_type": "assistant_message",
                "content": "I read the PRD and found contradictions.",
            },
            {
                "event_type": "user_message",
                "content": "Find contradictions in the Stash PRD.",
            },
        ],
        "session-1",
    )

    assert title == "Find contradictions in the Stash PRD"


def test_title_from_events_falls_back_to_assistant_message():
    title = title_from_events(
        [
            {
                "event_type": "assistant_message",
                "content": "Implemented auth checks. Updated tests.",
            },
        ],
        "session-1",
    )

    assert title == "Implemented auth checks"


def test_title_from_text_uses_linear_issue_title():
    title = title_from_text(
        """
        You are working on a Linear ticket `FER-19`

        Issue context:
        Identifier: FER-19
        Title: Update the Stash homepage background
        Current status: In Progress
        """,
        "session-1",
    )

    assert title == "Update the Stash homepage background"


def test_title_from_text_falls_back_to_session_id_for_empty_text():
    assert title_from_text("", "session-1") == "session-1"


def test_clean_generated_title_rejects_replies_to_the_transcript():
    # The 2026-05 backfill cached these verbatim as titles; the model was
    # conversing with the transcript instead of naming the task.
    assert clean_generated_title("You're right—I apologize for the confusion") == ""
    assert clean_generated_title("Yes—the proxy won't help here") == ""
    assert clean_generated_title("Your design is solid") == ""
    assert clean_generated_title("Perfect!") == ""


def test_clean_generated_title_rejects_refusals():
    assert clean_generated_title("I need more context to generate a title") == ""
    assert clean_generated_title("I'll help you explore this codebase") == ""
    assert clean_generated_title("I don't have access to your previous sessions") == ""


def test_clean_generated_title_rejects_replies_across_every_punctuation_a_box_uses():
    """The reply guard keys on the WORD, not on which punctuation the author used.

    The separator class used to be spelled per opener, and `sure[,. ]` had no `!`, so
    "Sure! Here is what I found…" passed the guard, was truncated at the bang, and was
    cached forever as the title "Sure". A self-hosted box answers conversationally far
    more than a hosted model and STAS-511 sends titles to the customer's box, so every
    opener is enumerated against every separator it can arrive with — a one-entry hole is
    how this shipped in the first place.
    """
    openers = ("Sure", "Okay", "Yes", "No", "Thanks", "Great question", "Your", "I'll", "I need")
    separators = (",", ".", "!", "—", " ")
    for opener in openers:
        for sep in separators:
            reply = f"{opener}{sep}here is what I found about the deploy script"
            assert clean_generated_title(reply) == "", f"{reply!r} was cached as a title"


def test_clean_generated_title_keeps_titles_that_merely_share_a_prefix_with_a_reply():
    """Widening the separator must not eat real names: each of these starts with a
    rejected word but the next character is a letter, so it is not a reply shape."""
    for title in (
        "Northwind API migration",
        "Nobody owns the cron job",
        "Surefire flake hunt in e2e",
        "Okay-to-ship checklist for the release",
        "Yours-truly header regression",
    ):
        assert clean_generated_title(title) == title


def test_clean_generated_title_keeps_task_shaped_titles():
    assert clean_generated_title("Fix session title generation") == ("Fix session title generation")
    assert clean_generated_title("Investigate stream closed errors") == (
        "Investigate stream closed errors"
    )


def test_clean_generated_title_strips_markdown_heading_prefixes():
    assert clean_generated_title("# Update CLI API Shape for Stash Publishing") == (
        "Update CLI API Shape for Stash Publishing"
    )
    assert clean_generated_title("Title: **Review Stash PRD for Contradictions**") == (
        "Review Stash PRD for Contradictions"
    )


def test_clean_generated_title_keeps_quotes():
    # Stored titles keep their quotes — the VFS sanitizes shell-hostile
    # characters at display time (stashvfs safe_name). Backticks still go:
    # that's markdown cleanup of LLM output, not shell sanitization.
    assert clean_generated_title('Fix the "flaky" auth test') == 'Fix the "flaky" auth test'
    assert (
        clean_generated_title("Debug Bob's `stash vfs` wrapper") == "Debug Bob's stash vfs wrapper"
    )


def test_title_from_text_keeps_quotes():
    title = title_from_text('please fix the "best" deploy script', "session-1")

    assert title == 'Fix the "best" deploy script'


@pytest.mark.asyncio
async def test_titles_for_sessions_prefers_generated_cache(monkeypatch):
    class Pool:
        async def fetch(self, *args):
            return [
                {
                    "session_id": "s1",
                    "title": "Fix Authentication Flow",
                    "source_hash": "stale",
                }
            ]

    monkeypatch.setattr(session_title_service, "get_pool", lambda: Pool())

    titles = await session_title_service.titles_for_sessions(
        UUID("00000000-0000-0000-0000-000000000001"),
        [
            {
                "session_id": "s1",
                "title_source": "can you fix auth?",
                "event_count": 2,
                "last_at": "2026-05-20T00:00:00Z",
            }
        ],
        enqueue_missing=False,
    )

    assert titles == {"s1": "Fix Authentication Flow"}


@pytest.mark.asyncio
async def test_titles_for_sessions_falls_back_while_title_is_missing(monkeypatch):
    class Pool:
        async def fetch(self, *args):
            return []

    monkeypatch.setattr(session_title_service, "get_pool", lambda: Pool())

    titles = await session_title_service.titles_for_sessions(
        UUID("00000000-0000-0000-0000-000000000001"),
        [
            {
                "session_id": "s1",
                "title_source": "can you fix auth?",
                "event_count": 2,
                "last_at": "2026-05-20T00:00:00Z",
            }
        ],
        enqueue_missing=False,
    )

    assert titles == {"s1": "Fix auth"}


# --- whose provider titles a session (STAS-511 ruling 4) -------------------------------

from backend.config import settings  # noqa: E402


@pytest.fixture(autouse=True)
def _fernet(monkeypatch):
    """Registering a user provisions its curators, and credential storage is
    Fernet-encrypted; CI has no INTEGRATIONS_ENCRYPTION_KEY."""
    monkeypatch.setattr(settings, "INTEGRATIONS_ENCRYPTION_KEY", Fernet.generate_key().decode())


from backend.services import (  # noqa: E402
    agent_auth,
    llm,
    memory_service,  # noqa: E402
)
from backend.tasks import session_titles  # noqa: E402

from .test_curator import _register  # noqa: E402


class _RecordingRoute:
    """The account provider, asked once: what it was handed and what it answered."""

    costs_platform_tokens = False
    route_class = "local"
    turns_answered = 1

    def __init__(self, answer: str):
        self.answer = answer
        self.calls: list[dict] = []

    async def complete(self, **kwargs):
        self.calls.append(kwargs)
        return llm.Turn(stop_reason="end_turn", text=self.answer)


def _never_anthropic():
    raise AssertionError("a flagged owner's transcript must never reach the cloud client")


async def _session_with_a_prompt(pool, owner_id) -> str:
    session_id = f"sess-{owner_id.hex[:8]}"
    await memory_service.push_event(
        owner_id, "test", "user_message", "Fix the flaky deploy script", owner_id, session_id
    )
    return session_id


@pytest.mark.asyncio
async def test_a_flagged_owner_is_titled_by_its_own_box(client, pool, monkeypatch):
    """The title lane follows the account, even where the deployment holds a key.

    A title is written out of the account's own transcript, so this is the lane where
    "no cloud provider" is least negotiable: with the backend key set and the box
    marked, the box is asked and the Anthropic client is never constructed.
    """
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-ant-platform-key")
    monkeypatch.setattr(settings, "INTEGRATIONS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(llm, "_get_client", _never_anthropic)
    _key, uid = await _register(client)
    box_id = await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(
            "http://box.lan:8000/v1", "qwen", 32768, thinking_format="none"
        ),
        name="box",
    )
    await agent_auth.set_default_local_credential(uid, box_id)
    session_id = await _session_with_a_prompt(pool, uid)

    asked: list = []
    route = _RecordingRoute("Flaky deploy script")

    async def account_route(user_id, credential_id=None, model_id=None):
        asked.append(user_id)
        return route

    monkeypatch.setattr(agent_auth, "account_route", account_route)

    status = await session_titles._generate_for_session(uid, session_id)

    assert status == "generated"
    assert asked == [uid], "the title asks for THIS owner's provider"
    assert route.calls[0]["max_tokens"] == 48
    stored = await pool.fetchval("SELECT title FROM sessions WHERE session_id = $1", session_id)
    assert stored == "Flaky deploy script"


@pytest.mark.asyncio
async def test_a_box_that_replies_instead_of_titling_leaves_the_deterministic_title(
    client, pool, monkeypatch
):
    """The existing guard holds on the new path: a reply is not a title.

    A conversational local box answers "Sure! Here is what I found..." more often than
    a hosted model does, and `clean_generated_title` is what stops that becoming the
    session's name forever. The deterministic first-prompt title stays, cached.
    """
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", None)
    monkeypatch.setattr(llm, "_get_client", _never_anthropic)
    _key, uid = await _register(client)
    box_id = await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(
            "http://box.lan:8000/v1", "qwen", 32768, thinking_format="none"
        ),
        name="box",
    )
    await agent_auth.set_default_local_credential(uid, box_id)
    session_id = await _session_with_a_prompt(pool, uid)

    async def account_route(user_id, credential_id=None, model_id=None):
        return _RecordingRoute("Sure! Here is what I found about the deploy script.")

    monkeypatch.setattr(agent_auth, "account_route", account_route)

    status = await session_titles._generate_for_session(uid, session_id)

    assert status == "derived"
    stored = await pool.fetchval("SELECT title FROM sessions WHERE session_id = $1", session_id)
    assert stored == "Fix the flaky deploy script"


@pytest.mark.asyncio
async def test_an_unflagged_owner_on_a_keyless_box_is_still_unconfigured(client, pool, monkeypatch):
    """The untouched state: no key, no marked box, so nothing is generated and nothing
    is enqueued -- the same silence an installation that configured nothing gets today.
    """
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", None)
    _key, uid = await _register(client)
    await agent_auth.store_credential(
        uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(
            "http://box.lan:8000/v1", "qwen", 32768, thinking_format="none"
        ),
        name="box",
    )
    session_id = await _session_with_a_prompt(pool, uid)

    enqueued: list = []
    monkeypatch.setattr(
        session_titles.generate_session_title, "delay", lambda *a, **k: enqueued.append(a)
    )

    assert await session_titles._generate_for_session(uid, session_id) == "unconfigured"
    assert await session_title_service.title_lane_configured(uid) is False
    await session_title_service._enqueue_title_generation(uid, [session_id])
    assert enqueued == []
    assert await session_titles._reconcile_missing() == 0


@pytest.mark.asyncio
async def test_the_reconcile_sweep_follows_the_flag_and_never_the_key_alone(
    client, pool, monkeypatch
):
    """The sweep used to decide for every account from one setting.

    On a keyless deployment it therefore skipped a flagged account forever, and on a
    hosted one it would enqueue a flagged account's transcript for the cloud to title.
    The gate is per owner now, which is the only shape that can be right for both.
    """
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", None)
    monkeypatch.setattr(settings, "INTEGRATIONS_ENCRYPTION_KEY", Fernet.generate_key().decode())
    _key, flagged_uid = await _register(client)
    _key, plain_uid = await _register(client)
    box_id = await agent_auth.store_credential(
        flagged_uid,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(
            "http://box.lan:8000/v1", "qwen", 32768, thinking_format="none"
        ),
        name="box",
    )
    await agent_auth.set_default_local_credential(flagged_uid, box_id)
    flagged_session = await _session_with_a_prompt(pool, flagged_uid)
    plain_session = await _session_with_a_prompt(pool, plain_uid)

    enqueued: list[tuple[str, str]] = []
    monkeypatch.setattr(
        session_titles.generate_session_title,
        "delay",
        lambda owner, session_id, *a, **k: enqueued.append((owner, session_id)),
    )

    assert await session_titles._reconcile_missing() == 1
    assert enqueued == [(str(flagged_uid), flagged_session)], (
        f"{plain_session=} stays unenqueued: it marked nothing on a box with no key"
    )
