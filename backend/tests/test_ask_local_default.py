"""Ask-the-stash answers on the provider THIS ACCOUNT chose, not on the deployment's.

The ask lane is the one cloud-only path that sends a customer's own question and their
own material out to a provider, which is why the account's default endpoint has to move it
(operator ruling R2, the fifth of the five surfaces). What must not move is the shape of
the answer: the tools, the tool results, and the streaming deltas a browser is already
rendering. So the pair asserted here is a text delta that arrives from the account's own
box over a real socket, with the same tool declarations in the request body, against an
Anthropic client that raises the moment anything tries to build it.

The other half is what an account that marked NOTHING still sees: the streaming loop, the
per-token deltas, and the key sentence, word for word (ruling R4, and AC10's "which
provider answered is visible"). The gate is asserted at the route too, because a flagged
account on a deployment with no key used to be told to go set one -- a request refused
over a credential it had deliberately switched off using. The box these tests dial is a
real HTTP server, imported from `test_llm_provider` under the name `serve_box` so a test
parameter can name the fixture without shadowing it.
"""

import json
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from httpx import AsyncClient

from backend.config import settings
from backend.database import get_pool
from backend.services import agent_auth, llm, prompts, tool_loop

from .test_curator import _auth, _register
from .test_llm_provider import BOX_MODEL, _called, _stopped
from .test_llm_provider import local_box as serve_box  # noqa: F401

WINDOW = 32768
BOX_KEY = "box-key"
PLATFORM_KEY = "sk-ant-platform-key"
# The sentence an unflagged keyless account is answered with today, and after this card.
KEY_SENTENCE = "Ask-the-stash needs ANTHROPIC_API_KEY set on the backend. Drop a key into backend/.env and restart."
ASK_GATE_REFUSAL = "Ask-the-scope is not configured (ANTHROPIC_API_KEY unset)."


@pytest.fixture(autouse=True)
def _fernet(monkeypatch):
    """A connected endpoint is stored encrypted; the test stack ships no key of its own."""
    monkeypatch.setattr(settings, "INTEGRATIONS_ENCRYPTION_KEY", Fernet.generate_key().decode())


def _never_anthropic():
    raise AssertionError("an account that named its own box must never build the cloud client")


async def _box_is_off(base_url, api_key):
    return {"ok": False, "http_status": None, "error_detail": "connection refused"}


async def _own_box(user_id, base_url):
    return await agent_auth.store_credential(
        user_id,
        "local",
        "endpoint",
        agent_auth.local_endpoint_secret(
            base_url, BOX_MODEL, WINDOW, BOX_KEY, thinking_format="none"
        ),
        name="own-box",
    )


async def _ask(**kwargs) -> list[dict]:
    return [event async for event in tool_loop.stream_tool_loop(**kwargs)]


async def _one_session(owner, prompt_text: str) -> None:
    """One session with one user prompt in it -- the material the demo copy is written from.

    The memory-demo lane only calls the provider when the scope has a session to summarize,
    so a test that wants to see WHICH provider answered has to give it one.
    """
    pool = get_pool()
    await pool.execute(
        "INSERT INTO sessions (id, owner_user_id, session_id, agent_name, created_by, last_event_at) "
        "VALUES (gen_random_uuid(), $1, 'sess-demo-1', 'fusion', $2, now())",
        owner,
        owner,
    )
    await pool.execute(
        "INSERT INTO history_events "
        "(id, owner_user_id, created_by, agent_name, event_type, session_id, content) "
        "VALUES (gen_random_uuid(), $1, $2, 'fusion', 'user_message', 'sess-demo-1', $3)",
        owner,
        owner,
        prompt_text,
    )


def _text(events: list[dict]) -> str:
    return "".join(e["delta"] for e in events if e["type"] == "text")


# --- the flagged account: its box answers, and the key is never reached ---


@pytest.mark.asyncio
async def test_a_flagged_account_asks_its_own_box_and_never_the_backend_key(
    client: AsyncClient,
    _db_pool,
    serve_box,  # noqa: F811
    monkeypatch,  # noqa: F811
):
    """R2's fifth surface: the answer arrives over a socket to the account's own box.

    The platform's key is set, as it is on the hosted deployment, and the Anthropic
    client constructor raises on being called, so "never the cloud" is asserted at the
    call that would have been made rather than in prose.
    """
    box = serve_box(answers=[_stopped("Answered from your own machine.")])
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", PLATFORM_KEY)
    monkeypatch.setattr(tool_loop, "_get_client", _never_anthropic)
    _key, uid = await _register(client)
    await agent_auth.set_default_local_credential(uid, await _own_box(uid, box.base_url))

    events = await _ask(
        tier=llm.ModelTier.QUALITY,
        system="You answer briefly.",
        prompt="What did we decide about the gateway?",
        owner_user_id=uid,
        user_id=uid,
        tool_set=("list_skills",),
        max_turns=3,
    )

    assert _text(events) == "Answered from your own machine."
    assert events[-1] == {"type": "end"}

    # The box was dialed with the question and with the tools it may call: an answer off
    # this account's own machine grounds itself on the same evidence as one off the
    # platform's provider. The key it was dialed with is the box's own.
    assert len(box.requests) == 1
    sent = box.requests[0]["body"]
    assert "What did we decide about the gateway?" in json.dumps(sent)
    assert [tool["function"]["name"] for tool in sent["tools"]] == ["list_skills"]
    assert box.requests[0]["authorization"] == f"Bearer {BOX_KEY}"


@pytest.mark.asyncio
async def test_the_tools_run_under_a_box_answered_round_too(
    client: AsyncClient,
    _db_pool,
    serve_box,  # noqa: F811
    monkeypatch,  # noqa: F811
):
    """The tool half is shared, not reimplemented for the box.

    The box asks for a real read-only tool, the tool runs against this account's scope,
    and its result is what the second round is built from. A transport that only learned
    to answer plain text would silently turn ask-the-stash into a chat with no memory.
    """
    box = serve_box(
        answers=[_called([("call-1", "list_skills", {})]), _stopped("Two skills, then.")],
    )
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", PLATFORM_KEY)
    monkeypatch.setattr(tool_loop, "_get_client", _never_anthropic)
    _key, uid = await _register(client)
    await agent_auth.set_default_local_credential(uid, await _own_box(uid, box.base_url))

    events = await _ask(
        tier=llm.ModelTier.QUALITY,
        system="You answer briefly.",
        prompt="What skills do I have?",
        owner_user_id=uid,
        user_id=uid,
        tool_set=("list_skills",),
        max_turns=3,
    )

    assert [e["type"] for e in events[:3]] == ["tool", "tool_result", "text"]
    assert events[0] == {"type": "tool", "id": "call-1", "name": "list_skills", "args": {}}
    assert events[1] == {"type": "tool_result", "id": "call-1", "name": "list_skills", "ok": True}
    # The follow-up round keeps the streaming loop's own rule: text after a tool call is
    # a fresh thought, so it opens on a paragraph break rather than jamming onto the
    # tool's line. The same rule on both transports is what "one loop" has to mean.
    assert _text(events) == "\n\nTwo skills, then."

    # The tool's answer travelled back to the same box, in the form that box speaks.
    second = box.requests[1]["body"]["messages"]
    assert [m["role"] for m in second] == ["system", "user", "assistant", "tool"]
    assert second[-1]["tool_call_id"] == "call-1"


@pytest.mark.asyncio
async def test_a_flagged_box_that_is_off_refuses_ask_in_its_own_words(
    client: AsyncClient, _db_pool, monkeypatch
):
    """R1 on the ask lane: the box's transport words, then the stream ends.

    No answer is fetched from the backend's key instead, and no partial answer is
    invented: the refusal is the whole response, which is what a caller reading the
    stream can act on.
    """
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", PLATFORM_KEY)
    monkeypatch.setattr(tool_loop, "_get_client", _never_anthropic)
    monkeypatch.setattr(agent_auth, "probe_local_endpoint", _box_is_off)
    _key, uid = await _register(client)
    box_id = await _own_box(uid, "http://off-box.lan:11434/v1")
    await agent_auth.set_default_local_credential(uid, box_id)

    events = await _ask(
        tier=llm.ModelTier.QUALITY,
        system="You answer briefly.",
        prompt="What did we decide?",
        owner_user_id=uid,
        user_id=uid,
        tool_set=("list_skills",),
        max_turns=3,
    )

    assert events[-1] == {"type": "end"}
    refusal = _text(events)
    assert "http://off-box.lan:11434/v1" in refusal
    assert "is not answering" in refusal
    assert "connection refused" in refusal
    assert KEY_SENTENCE not in refusal


# --- the account that marked nothing: the loop it has always had ---


class _FakeStream:
    """The SDK's streaming helper, minimal: two text deltas and an end_turn message."""

    def __init__(self, deltas):
        self.deltas = list(deltas)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self.deltas:
            raise StopAsyncIteration
        return SimpleNamespace(type="text", text=self.deltas.pop(0))

    async def get_final_message(self):
        return SimpleNamespace(stop_reason="end_turn", content=[])


class _FakeMessages:
    def __init__(self):
        self.stream_calls: list[dict] = []

    def stream(self, **kwargs):
        self.stream_calls.append(kwargs)
        return _FakeStream(["Hel", "lo there"])


class _FakeClient:
    def __init__(self):
        self.messages = _FakeMessages()


@pytest.mark.asyncio
async def test_an_unflagged_account_keeps_streaming_its_answer_in_deltas(
    client: AsyncClient, _db_pool, monkeypatch
):
    """R4: the key still answers, and it still streams.

    The deltas arrive separately rather than as one block, which is the claim this pins:
    routing the ask lane through the account's provider must not have quietly replaced a
    streamed answer with a whole-round one for the accounts that opted into nothing.
    """
    fake = _FakeClient()
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", PLATFORM_KEY)
    monkeypatch.setattr(tool_loop, "_get_client", lambda: fake)
    monkeypatch.setattr(tool_loop, "_model_for", lambda tier: "test-model")
    _key, uid = await _register(client)

    events = await _ask(
        tier=llm.ModelTier.QUALITY,
        system="You answer briefly.",
        prompt="Hello?",
        owner_user_id=uid,
        user_id=uid,
        tool_set=("list_skills",),
        max_turns=3,
    )

    assert [e["delta"] for e in events if e["type"] == "text"] == ["Hel", "lo there"]
    assert events[-1] == {"type": "end"}
    assert len(fake.messages.stream_calls) == 1


@pytest.mark.asyncio
async def test_an_unflagged_keyless_account_still_reads_the_key_sentence(
    client: AsyncClient, _db_pool, monkeypatch
):
    """AC10's second half: the sentence that names the missing key is untouched.

    It is the right sentence for THAT account -- it has no box of its own to ask -- and
    replacing it with a local-endpoint refusal would send someone to connect a server
    they were never asked to run.
    """
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "")
    monkeypatch.setattr(tool_loop, "_get_client", _never_anthropic)
    _key, uid = await _register(client)

    events = await _ask(
        tier=llm.ModelTier.QUALITY,
        system="You answer briefly.",
        prompt="Hello?",
        owner_user_id=uid,
        user_id=uid,
        tool_set=("list_skills",),
        max_turns=3,
    )

    assert events == [
        {"type": "text", "delta": KEY_SENTENCE},
        {"type": "end"},
    ]


# --- the gate, at the route: an account is not asked for a key it switched off ---


@pytest.mark.asyncio
async def test_the_route_does_not_ask_a_flagged_account_for_a_key_it_does_not_use(
    client: AsyncClient,
    _db_pool,
    serve_box,  # noqa: F811
    monkeypatch,  # noqa: F811
):
    """A flagged account with no backend key used to be told to go set one.

    The request now reaches the box it named, and the answer it streams is the box's.
    """
    box = serve_box(answers=[_stopped("From the account's own box.")])
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "")
    monkeypatch.setattr(tool_loop, "_get_client", _never_anthropic)
    key, uid = await _register(client)
    await agent_auth.set_default_local_credential(uid, await _own_box(uid, box.base_url))

    answered = await client.post(
        "/api/v1/me/ask",
        json={"messages": [{"role": "user", "content": "What did we decide?"}]},
        headers=_auth(key),
    )

    assert answered.status_code == 200, answered.text
    assert "From the account's own box." in answered.text
    assert len(box.requests) == 1
    # The ask tool set travels to the box, not only to the cloud provider.
    assert {tool["function"]["name"] for tool in box.requests[0]["body"]["tools"]} == set(
        prompts.ASK_TOOL_SET
    )


@pytest.mark.asyncio
async def test_the_route_still_refuses_an_unflagged_keyless_account_as_it_does_today(
    client: AsyncClient, _db_pool, monkeypatch
):
    """R4 at the HTTP edge: same status, same words, same reason named."""
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "")
    key, _uid = await _register(client)

    refused = await client.post(
        "/api/v1/me/ask",
        json={"messages": [{"role": "user", "content": "What did we decide?"}]},
        headers=_auth(key),
    )

    assert refused.status_code == 503, refused.text
    assert refused.json()["detail"] == ASK_GATE_REFUSAL


# --- the memory-demo lane: the same choice, on the one screen that sends session text ---

# A fenced answer, because a model that wraps its JSON still means JSON, and the lane has
# to read it the way `llm.complete_json` always read it.
_DEMO_JSON = (
    "```json\n"
    '{"topic": "the lockfile drift", "before_steps": ["Paste the whole transcript again"], '
    '"after_step": "Pick it up on the lockfile drift."}\n'
    "```"
)
SESSION_PROMPT = "Help me finish the lockfile drift fix"


@pytest.mark.asyncio
async def test_the_memory_demo_is_written_by_the_box_that_answers_the_account(
    client: AsyncClient,
    _db_pool,
    serve_box,  # noqa: F811
    monkeypatch,  # noqa: F811
):
    """Ruling 10: the onboarding demo sends this account's own prompts out, so its own box
    reads them. The platform's key is set and the Anthropic client raises on being built.
    """
    box = serve_box(answers=[_stopped(_DEMO_JSON)])
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", PLATFORM_KEY)
    monkeypatch.setattr(tool_loop, "_get_client", _never_anthropic)
    monkeypatch.setattr(llm, "_get_client", _never_anthropic)
    key, uid = await _register(client)
    await _one_session(uid, SESSION_PROMPT)
    await agent_auth.set_default_local_credential(uid, await _own_box(uid, box.base_url))

    demo = await client.post("/api/v1/me/memory-demo", headers=_auth(key))

    assert demo.status_code == 200, demo.text
    body = demo.json()
    assert body["real"] is True
    assert body["topic"] == "the lockfile drift"
    assert body["after_step"] == "Pick it up on the lockfile drift."
    # The account's own prompts went to the account's own box, and nowhere else.
    assert len(box.requests) == 1
    assert SESSION_PROMPT in json.dumps(box.requests[0]["body"])


@pytest.mark.asyncio
async def test_the_memory_demo_of_an_unflagged_keyless_account_falls_back_as_it_does_today(
    client: AsyncClient, _db_pool, monkeypatch
):
    """Nothing was opted into and nothing is configured: the canned copy answers, seeded
    with the real session title, exactly as when the lane could only reach Anthropic.
    """
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "")
    monkeypatch.setattr(llm, "_get_client", _never_anthropic)
    key, uid = await _register(client)
    await _one_session(uid, SESSION_PROMPT)

    demo = await client.post("/api/v1/me/memory-demo", headers=_auth(key))

    assert demo.status_code == 200, demo.text
    body = demo.json()
    assert body["real"] is False
    assert body["topic"] == SESSION_PROMPT
