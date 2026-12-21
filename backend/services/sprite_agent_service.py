"""The Stash agent, running as a coding-agent CLI on the user's cloud computer.

Replaces the in-process tool loop for web chat and Slack: each turn execs a
harness CLI (Claude Code by default; see harness.py) on the user's sprite and
maps its transcript onto the event contract ({text, tool, tool_result, end}
plus {status, error}) that the web ChatPanel and Slack already consume.

Conversation state:
  - history_events in Postgres is the source of truth (a chat is a Session).
  - The harness's on-box transcript enables resume between turns; if it's gone
    (recreated sprite, restored checkpoint), the turn reseeds a fresh session
    from stored history — the box is cattle, the DB is not.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import json
import logging
import re
import secrets
import time
from collections.abc import AsyncIterator
from uuid import UUID

import redis.asyncio as aioredis

from ..config import settings
from . import (
    agent_auth,
    agent_service,
    mcp_server_service,
    memory_service,
    prompts,
    session_service,
    sprite_service,
)
from . import harness as harness_mod
from .curation_service import CURATOR_SESSION_ID_PREFIX, Position
from .page_actor import AGENT_ID_ENV, AGENT_SESSION_ENV

logger = logging.getLogger(__name__)

# Agent name stamped on chat history events — shows up in Sessions "By agent".
AGENT_NAME = "Stash Agent"

# How much of a failed turn's non-transcript output is kept as evidence. The
# last lines are the ones that name the death; a full npm log is not the record.
_FAILURE_TAIL_CHARS = 400

# Reseeded turns replay at most this many stored turns into the fresh prompt.
_RESEED_MAX_TURNS = 40
_RESEED_MAX_CHARS = 24_000

_redis: aioredis.Redis | None = None


def _get_redis() -> aioredis.Redis:
    global _redis
    if _redis is None:
        _redis = aioredis.from_url(settings.REDIS_URL)
    return _redis


def _sse(event: dict) -> str:
    return f"data: {json.dumps(event)}\n\n"


def _redact(text: str, provider_env: dict[str, str]) -> str:
    """Strip the injected provider key (and sk-ant-shaped tokens) from output —
    a failed command echoes its env prefix.

    Only values of credential-named vars are candidates: pi's env also carries
    flag and path values (PI_OFFLINE=1, HOME) next to the key, and replacing
    those would turn every "1" — or every workspace path under the box's
    home (/home/sprite/work/…) — in the transcript into [redacted]."""
    for name, value in provider_env.items():
        if value and "KEY" in name:
            text = text.replace(value, "[redacted]")
    return re.sub(r"sk-ant-[A-Za-z0-9_-]+", "[redacted]", text)


async def _load_history(
    owner_user_id: UUID, session_id: str, user_id: UUID, limit: int | None = None
) -> list[dict]:
    """Rebuild the [{role, content}] conversation from stored session events."""
    events = await memory_service.read_session_events(owner_user_id, session_id, user_id)
    history: list[dict] = []
    for e in events:
        content = (e.get("content") or "").strip()
        if not content:
            continue
        if e["event_type"] == "user_message":
            history.append({"role": "user", "content": content})
        elif e["event_type"] == "assistant_message":
            history.append({"role": "assistant", "content": content})
    if limit is not None:
        return history[-limit:]
    return history


def _reseed_prompt(history: list[dict], message: str) -> str:
    """The current message prefixed with stored history, for turns where the
    on-box transcript is gone and the session starts fresh."""
    lines = [f"{turn['role']}: {turn['content']}" for turn in history[-_RESEED_MAX_TURNS:]]
    replay = "\n\n".join(lines)[-_RESEED_MAX_CHARS:]
    return (
        "Context: this conversation continues from an earlier session. "
        "Prior turns, oldest first:\n\n"
        f"{replay}\n\n---\n\n{message}"
    )


async def _run_harness(
    harness: harness_mod.Harness,
    sprite: sprite_service.Sprite,
    argv: list[str],
    state: harness_mod.TurnState,
    provider_env: dict[str, str],
) -> AsyncIterator[dict]:
    """Exec one harness turn on the box; yields contract events. Sets
    state.error / state.resume_missing on failure instead of raising, so the
    caller decides between reseed and surfacing the error."""
    stdout_decoder = codecs.getincrementaldecoder("utf-8")("replace")
    stderr_decoder = codecs.getincrementaldecoder("utf-8")("replace")
    buffer = ""
    stderr_tail = ""
    exit_code: int | None = None

    # The open exec stream itself keeps the sprite awake — Sprites only sleeps
    # after activity stops, and a live connection is activity. Only stdout
    # frames are transcript lines: stderr is CLI progress and crash text that
    # can never parse, and concatenating it into the buffer fabricated unparsed
    # transcript lines over the one line carrying the cause. It is kept apart,
    # bounded, for the failure record below.
    async for event in sprite_service.exec_stream(
        sprite, argv, env=provider_env, cwd=sprite_service.SPRITE_WORKDIR
    ):
        if "exit_code" in event:
            exit_code = event["exit_code"]
            break
        if event["stream"] == "stdout":
            buffer += stdout_decoder.decode(event["data"])
            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                if line.strip():
                    for mapped in harness_mod.map_line(harness, line, state):
                        yield _redact_event(mapped, provider_env)
        else:
            stderr_tail = (stderr_tail + stderr_decoder.decode(event["data"]))[
                -_FAILURE_TAIL_CHARS:
            ]
    assert exit_code is not None, "exec stream ended without an exit frame"
    if buffer.strip():
        for mapped in harness_mod.map_line(harness, buffer, state):
            yield _redact_event(mapped, provider_env)

    if exit_code != 0 or state.error is not None:
        # Everything the CLI said that was not a transcript line, newest last:
        # stderr frames (local exec separates them) and unparsed stdout (Sprites
        # merges the two streams, so there the CLI's words land here).
        spoken = " ".join(t for t in [stderr_tail.strip(), *state.unparsed] if t)
        tail = _redact(spoken, provider_env)[-_FAILURE_TAIL_CHARS:]
        if state.error is None:
            # Nothing in the transcript named a cause, so the exit code and the
            # CLI's own words are the whole record (missing binary, auth failure,
            # crash before the first stream line).
            state.error = f"agent exited with code {exit_code}" + (f": {tail}" if tail else "")
        else:
            # The turn already has a named cause, and this is the only moment
            # that knows the code: pi exits 0 on its most common failures, so
            # `exit=0` is what separates "the endpoint died mid-reasoning" from
            # "the client stopped waiting".
            evidence = [state.error, f"exit={exit_code}"] + ([f"stderr: {tail}"] if tail else [])
            state.error = " | ".join(evidence)
    if state.error:
        # Harness-emitted errors can carry raw request/response fragments
        # (the mappers now preserve them) — scrub the injected key like the
        # plain-text tail above.
        state.error = _redact(state.error, provider_env)
    if state.error and harness_mod.RESUME_MISSING_RE.search(state.error):
        state.resume_missing = True


def _redact_event(event: dict, provider_env: dict[str, str]) -> dict:
    if event.get("type") == "text":
        event["delta"] = _redact(event["delta"], provider_env)
    return event


def _tool_event_summary(event: dict) -> tuple[str, dict]:
    """A compact tool_use content + metadata, matching the local plugin's
    format so cloud and local session transcripts render the same way."""
    name = event.get("name") or "tool"
    args = event.get("args") or {}
    if name == "Bash" and args.get("command"):
        command = str(args["command"])[:300]
        return f"Ran: {command}", {"command": command}
    if name in ("Edit", "Write") and args.get("file_path"):
        return f"{'Edited' if name == 'Edit' else 'Created/wrote'} {args['file_path']}", {
            "file_path": args["file_path"]
        }
    if name == "Read" and args.get("file_path"):
        return f"Read {args['file_path']}", {"file_path": args["file_path"]}
    preview = json.dumps(args)[:300]
    return f"{name}: {preview}", {"args_preview": preview}


async def _record_tool_event(
    owner_user_id: UUID,
    user_id: UUID,
    session_id: str,
    event: dict,
    provider_env: dict[str, str],
    agent_name: str,
) -> None:
    """Persist a harness tool call as a history event. Cloud runs have no
    plugin hooks streaming these, so without this the stored session is just
    prompt + final answer — unauditable."""
    content, metadata = _tool_event_summary(event)
    await memory_service.push_event(
        owner_user_id,
        agent_name,
        "tool_use",
        _redact(content, provider_env),
        user_id,
        session_id=session_id,
        tool_name=event.get("name") or "tool",
        metadata=metadata,
    )


# Stored marker for a failed run's closing message — the runs API reads it back
# to flag the run, so the client never string-matches message text itself.
RUN_FAILED_PREFIX = "⚠️ Agent run failed:"


async def _record_run_failure(
    owner_user_id: UUID, user_id: UUID, session_id: str, agent_name: str, error: str
) -> None:
    """Close a failed turn's stored session with the error. Without this a
    crashed run leaves a prompt with no reply — indistinguishable from a run
    that never happened."""
    await memory_service.push_event(
        owner_user_id,
        agent_name,
        "assistant_message",
        f"{RUN_FAILED_PREFIX} {error}",
        user_id,
        session_id=session_id,
    )


async def _turn_events(
    auth: agent_auth.RunAuth,
    sprite: sprite_service.Sprite,
    history: list[dict],
    message: str,
    session_id: str,
    system_prompt: str,
    disallowed_tools: list[str] | None = None,
) -> AsyncIterator[dict]:
    """One full agent turn: resume the harness session, reseeding from stored
    history if the box has lost it. Ends with exactly one end/error event."""
    harness = auth.harness
    provider_env = auth.env
    # OAuth harnesses read a credential file, not an env var — write it first.
    for path, contents in auth.files.items():
        await sprite_service.write_file(sprite, path, contents)

    if harness is harness_mod.PI:
        # Turn-start preflight: the sprite (never the backend) probes the
        # user's endpoint. A dead endpoint must fail here, loudly, instead of
        # letting pi retry internally and report success on an empty turn.
        if not auth.endpoint:
            raise RuntimeError("PI turn resolved without an endpoint credential")
        if not await _endpoint_reachable(sprite, auth.endpoint):
            yield {
                "type": "error",
                "message": (
                    f"Your local model endpoint ({auth.endpoint}) is not reachable from "
                    "your cloud computer. Expose it with a tunnel (cloudflared, ngrok, ssh) "
                    "or run it on a server your cloud computer can reach, then try again."
                ),
            }
            yield {"type": "end", "_result_text": ""}
            return

    native_id = await harness_mod.get_native_id(session_id, harness.id)
    key = harness_mod.session_key(harness, session_id, native_id)
    # Claude resumes when the conversation has prior turns (its id is
    # deterministic); the others resume only once they've minted a native id.
    if harness is harness_mod.CLAUDE:
        resume = any(t["role"] == "assistant" for t in history)
    else:
        resume = native_id is not None

    state = harness_mod.TurnState()
    argv = harness_mod.build_argv(
        harness,
        message,
        session_key=key,
        resume=resume,
        system_prompt=system_prompt,
        disallowed_tools=disallowed_tools,
        model=auth.model,
        thinking=auth.thinking,
    )
    async for event in _run_harness(harness, sprite, argv, state, provider_env):
        yield event

    if state.resume_missing:
        # Cattle rule: the on-box transcript is gone. Recreate the canonical
        # session fresh (Claude: --session-id <same key>) with history seeded
        # into the prompt, so later turns resume it normally again.
        logger.warning(
            "cloud agent: transcript missing for %s — reseeding from history", session_id
        )
        state = harness_mod.TurnState()
        argv = harness_mod.build_argv(
            harness,
            _reseed_prompt(history, message),
            session_key=key,
            resume=False,
            system_prompt=system_prompt,
            disallowed_tools=disallowed_tools,
            model=auth.model,
            thinking=auth.thinking,
        )
        async for event in _run_harness(harness, sprite, argv, state, provider_env):
            yield event

    if state.native_id:
        await harness_mod.set_native_id(session_id, harness.id, state.native_id)

    if state.error is not None:
        yield {"type": "error", "message": state.error}
    yield {"type": "end", "_result_text": state.result_text or ""}


class TurnInProgress(RuntimeError):
    """Another turn is already running in this session."""


class RunCeilingExceeded(RuntimeError):
    """A curator run outlived the wall its own ceiling allows (`run_wall_seconds`).

    The dispatch that owns the run distinguishes this from any other failure, but what
    that distinction preserves differs by lane: the scoped lane checkpoints per pass, so
    a cut run leaves its completed passes durable and a backlog for the next one. The
    personal lane has one turn and no mid-run checkpoint, so a cut run leaves NOTHING
    committed - same wall, same raise, opposite amount kept.

    Both curator lanes raise it — the scoped lane and, since STAS-447, the personal
    lane too. It is the alternative to the worker's `SoftTimeLimitExceeded`, which
    arrives from outside the coroutine and resolves none of this.

    `by_user` is what that dispatch branches on, because the calibration sample a cut
    run files is honest only about a wall cut: a turn a human stopped spent its seconds
    on a feed it abandoned, so its rate is no measurement of what a character costs.
    """

    def __init__(self, *args, by_user: bool):
        super().__init__(*args)
        self.by_user = by_user


async def _endpoint_reachable(sprite: sprite_service.Sprite, base_url: str) -> bool:
    """Sprite-side probe of the user's local endpoint: any HTTP response
    (even 401/404) proves the server is up; connection failure, DNS, and
    timeout (curl exit 6/7/28) mean unreachable.

    The URL and the time budget are agent_auth's, shared with the Settings
    test-connection that dials the same listing from the backend before a sprite
    exists — one probe shape, two transports."""
    _, exit_code = await sprite_service.exec_collect(
        sprite,
        [
            "curl",
            "-s",
            "-o",
            "/dev/null",
            "--max-time",
            f"{agent_auth.LOCAL_PROBE_TIMEOUT_S:g}",
            agent_auth.local_probe_url(base_url),
        ],
        env={},
        timeout_s=20,
        stdout_only=True,
    )
    return exit_code == 0


class TurnStopped(Exception):
    """The user requested this turn stop mid-run."""


# The note recorded (and streamed) when a turn is stopped mid-run.
STOPPED_NOTE = "⏹ Stopped by user."

_STOP_POLL_SECONDS = 2

# The margin kept on the personal-lane wall's outer `wait_for` rescue. The wall's
# normal exit is cooperative: at `wall` the deadline sets the session's stop flag,
# `_stoppable` notices within `_STOP_POLL_SECONDS` and raises `TurnStopped`, which
# unwinds the generator chain in order and kills the harness subprocess on the box.
# The rescue only fires for a turn that ignores the flag (a harness stuck in a
# blocking call), so the margin just has to exceed the cooperative unwind, not the
# turn. It keeps both walls load-bearing (the design's rule) while the cooperative
# exit is the one that normally wins.
_WALL_RESCUE_GRACE_SECONDS = 60


def _stop_key(session_id: str) -> str:
    return f"agent-turn-stop:{session_id}"


async def turn_running(session_id: str) -> bool:
    return await _get_redis().get(f"agent-turn:{session_id}") is not None


async def request_stop(session_id: str) -> bool:
    """Flag the session's running turn to stop. False when no turn is running."""
    r = _get_redis()
    if await r.get(f"agent-turn:{session_id}") is None:
        return False
    await r.set(_stop_key(session_id), "1", ex=settings.AGENT_TURN_TIMEOUT_SECONDS)
    return True


async def _release_pending_pull(next_event: asyncio.Future | None) -> None:
    """Stop a pull that is still inside the generator's frame, and wait for it.

    CPython refuses to close an async generator whose own frame is running: a
    cancellation that lands mid-`anext` and reaches `aclose()` first dies with
    `aclose(): asynchronous generator is already running`, and that `RuntimeError`
    replaces the cancellation mid-unwind. So the frame comes back out first, and
    only then does anything close. A pull that already finished has no frame left
    to release, and awaiting its result here would either return a value nobody
    asked for or re-raise an error the caller is already unwinding.
    """
    if next_event is None or next_event.done():
        return
    next_event.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await next_event


async def _stoppable(events: AsyncIterator[dict], session_id: str) -> AsyncIterator[dict]:
    """Yield turn events until the session's stop flag appears in redis.

    Closing the inner generator kills the harness exec (local mode kills the
    subprocess; Sprites mode closes the exec websocket), so a stop ends the
    run on the box, not just this stream."""
    r = _get_redis()
    key = _stop_key(session_id)
    # A stop requested after the previous turn ended must not kill this one.
    await r.delete(key)
    iterator = aiter(events)
    # Bound before the `try` so the `finally` can release the pull it may find in
    # flight: whoever ends this loop — the stop flag, the wall above `run_chat`, or
    # a consumer that stops iterating — leaves through that one exit.
    next_event: asyncio.Future | None = None
    try:
        while True:
            next_event = asyncio.ensure_future(anext(iterator))
            while not next_event.done():
                await asyncio.wait({next_event}, timeout=_STOP_POLL_SECONDS)
                if not next_event.done() and await r.get(key) is not None:
                    await _release_pending_pull(next_event)
                    raise TurnStopped
            try:
                event = next_event.result()
            except StopAsyncIteration:
                return
            yield event
    finally:
        await _release_pending_pull(next_event)
        await r.delete(key)
        await iterator.aclose()


class _TurnLock:
    """Redis single-flight lock: one holder per key, released only by its owner.

    The caller names the key, which is the whole point — the two locks this
    module hands out serialize different things. See `_turn_lock` and
    `agent_run_lock` for what each one actually prevents."""

    def __init__(self, key: str, ttl_seconds: int) -> None:
        self._key = key
        self._ttl = ttl_seconds
        self._token = secrets.token_hex(16)

    async def acquire(self) -> None:
        """Take the lock, or raise `TurnInProgress` when someone holds it."""
        acquired = await _get_redis().set(self._key, self._token, nx=True, ex=self._ttl)
        if not acquired:
            raise TurnInProgress

    async def release(self) -> None:
        """Give the lock back, but only if it is still ours — a lock whose TTL
        expired mid-run belongs to whoever took it next."""
        r = _get_redis()
        if await r.get(self._key) == self._token.encode():
            await r.delete(self._key)

    async def __aenter__(self) -> None:
        await self.acquire()

    async def __aexit__(self, *exc) -> None:
        await self.release()


def _turn_lock(session_id: str, ttl_seconds: int) -> _TurnLock:
    """One turn per chat session.

    Keyed by session id, so it serializes turns of the *same session*. It is
    not an agent-level lock: a scheduled run's session id carries a per-run
    stamp, so two runs of the same agent never contend on it.

    `ttl_seconds` is stated by the caller rather than defaulted, because the two
    lanes this guards are bounded by different budgets: a chat turn by the turn
    timeout, a scoped curation run by its own. A lock that outlived neither would
    either free a session mid-run or wedged it after the run is gone."""
    return _TurnLock(f"agent-turn:{session_id}", ttl_seconds)


def agent_run_lock(agent_id: UUID | str, ttl_seconds: int, part_id: str | None = None) -> _TurnLock:
    """One run per subject, keyed by agent id — the lock that actually keeps two
    runs of the same curator from overlapping.

    Overlapping runs are what discarded finished curation: each run computes
    its watermark from the snapshot it read at start, so the slower one writes
    an older position than the run that finished first. The watermark now
    refuses to move backwards (agent_service.mark_curated), and this lock keeps
    the overlap from happening at all — it also stops a second paid harness
    turn from stacking onto work already in flight.

    `part_id` makes the subject one PART of a planned drain: the key gains the
    suffix `part:<part_id>` and nothing else changes, so two parts of one curator
    hold their lanes at once while every un-parted subject — the incremental run,
    the compose pass, every test that names `agent-run:<agent_id>` — keeps the
    exact key it names today. That is the whole composition safety: the compose
    pass takes the UN-partitioned key, which no part ever touches, so it is the
    only writer of shared wiki pages at any instant while parts run around it.

    `ttl_seconds` outlives the harness wall-clock limit so a run is never
    unlocked while still executing; a worker killed mid-run releases it on TTL
    instead of wedging the agent forever. The sweep cannot help a part — it
    deletes the agent-wide key only — so a dead part frees its lane by this TTL
    and by its slot's `claim_expires_at`, never by a sweep.
    """
    subject = f"agent-run:{agent_id}" if part_id is None else f"agent-run:{agent_id}:part:{part_id}"
    return _TurnLock(subject, ttl_seconds)


async def drop_agent_run_lock(agent_id: UUID, part_id: str | None = None) -> None:
    """Delete a run lock that no live holder is left to release.

    `_TurnLock.release` returns a lock only to its owner, and only the coroutine
    that took it can ask. A run whose task body was escaped by the worker's own
    timeout machinery — or whose `finally` never got to run — has no holder left
    to ask, and waiting out the TTL would keep the lane reading as "run in
    flight" for another 6600 s after nothing had been running for hours. Both
    callers (the escape guard in `tasks.agent_schedules` and the stranded-run
    sweep) reach this only once the lane itself is resolved as a failure, so
    there is no run left that could own the key.

    `part_id` names which subject the escaped body held: a part's guard drops
    the part's key and nothing else — reaching past it to the agent-wide key
    would unlock a compose pass or an incremental run that is still executing.
    The sweep passes no part, which is the Design's "the sweep cannot help a
    part" made structural.
    """
    subject = f"agent-run:{agent_id}" if part_id is None else f"agent-run:{agent_id}:part:{part_id}"
    await _get_redis().delete(subject)


def _system_prompt(owner_name: str, persona: str | None) -> str:
    base = prompts.render_sprite_system(owner_name)
    return f"{base}\n\n{persona}" if persona else base


def _attribution_env(agent_id: UUID | str, session_id: str) -> dict[str, str]:
    """The two entries that let the harness's `stash` CLI name the run it runs in.

    The CLI echoes them back as the two headers `backend/auth.py` resolves into a
    page-write actor: the session id names the run, and the agent id names the
    `agents` row whose display name the server then reads out of the database --
    the name itself never crosses the wire, because a header value must be
    ASCII-encodable and a display name (an em dash, a Slovak diacritic) is not.
    An unusable id or an empty session is a bug at this call site, so it raises
    here instead of sending a claim the server refuses.
    `sprite_service._LOCAL_ENV_BLOCKED` filters the inherited environment, not
    this dict, so both names reach the child unchanged."""
    try:
        canonical_id = str(UUID(str(agent_id)))
    except ValueError as exc:
        raise ValueError(f"_attribution_env: agent id {agent_id!r} is not a uuid") from exc
    if not session_id:
        raise ValueError("_attribution_env: session_id must be a non-empty string")
    return {AGENT_ID_ENV: canonical_id, AGENT_SESSION_ENV: session_id}


def scheduled_session_prefix(agent: dict) -> str:
    """Prefix of every per-run session id build_scheduled_turn mints for this
    agent — the runs API groups stored history by it."""
    base = CURATOR_SESSION_ID_PREFIX if agent.get("is_curator") else "agent-sched-"
    return f"{base}{agent['id']}-"


# The two-phase run's summary turn writes its own session, named after the run it
# summarizes. One spelling, because the run's close has to name the same id the
# turn minted (scheduled_session_ids) and a test pins the id's column width.
DIGEST_SESSION_SUFFIX = "-digest"


def scheduled_session_ids(agent: dict, run_stamp: str) -> tuple[str, ...]:
    """Every session id one scheduled run of this agent can write, in the order
    its phases happen. The scoped lane mints the run session itself
    (scoped_curation_service.run) under the identical id and the same owner."""
    run_session = f"{scheduled_session_prefix(agent)}{run_stamp}"
    if agent.get("is_curator") and agent.get("digest_provider") is not None:
        return (f"{run_session}{DIGEST_SESSION_SUFFIX}", run_session)
    return (run_session,)


async def read_phase_seconds(agent: dict, run_stamp: str) -> float | None:
    """Seconds the phase that consumed this run's read grant spent, from the events it wrote.

    A personal pass's wall belongs to two model turns and the read grant pays for one of
    them, so the wall is the wrong numerator for the price of a read. The phase's own span
    is already durable: the phase's prompt is its session's first event and its report the
    last, so no plumbing has to reach out of `run_scheduled` to know either end. The first
    id of `scheduled_session_ids` is that phase by this module's own "in the order its
    phases happen" contract — the digest session on a two-phase lane, and on a lane whose
    `digest_provider` is NULL the run session, whose one turn IS the read.

    The run's close is excluded by name. `_close_run_sessions` pushes the close into every
    session the run could have written when the WHOLE run ends, so a digest whose report
    landed at 17:57:01 carries a close at 18:03:19; a span that read that row — or read
    `sessions.finished_at` or `last_event_at`, both written from it — would price the read
    with the writer again, which is the defect this measurement exists to end.

    A phase that never spoke has no span to price: no rows answers None and a single row
    answers 0.0, and neither is a number this function may round into a price.

    `agent_name` is in the predicate because it is what `idx_history_events_agent_session`
    leads with, and every event of a curator's own run carries the agent's name.
    """
    from ..database import get_pool

    row = await get_pool().fetchrow(
        "SELECT max(created_at) - min(created_at) AS span FROM history_events"
        " WHERE owner_user_id = $1 AND agent_name = $2 AND session_id = $3"
        "   AND event_type <> $4",
        UUID(str(agent["user_id"])),
        agent["name"],
        scheduled_session_ids(agent, run_stamp)[0],
        session_service.CLOSE_EVENT_TYPE,
    )
    if row is None or row["span"] is None:
        return None
    return row["span"].total_seconds()


def _feed_window(agent: dict, read_from: Position | None = None) -> tuple[str | None, str | None]:
    """The read position this pass was handed, as the two strings a feed command carries.

    A prompt that rendered the instant alone would hand a mid-tie lane the
    window `created_at > T`, which shows none of the tie tail it never read and
    lets the run report a drained wiki while the backlog still counts it. Both
    halves therefore leave here together, read through the one accessor that
    understands the pair.

    A run reading a history drain arrives here with that pair already in the position
    fields: the dispatcher hands a draining run its drain position in place of the
    watermark, and the drain pair has no event half, so the window is the instant alone.

    `read_from` overrides the row for a pass whose budget started the read somewhere else,
    which is what a skipped instant means: `curator_changes_cmd` is the command the model
    actually runs, so a pass that was told to skip a group it cannot carry but whose
    command still names the row's watermark would re-read that group and spend its wall on
    it. The row is the fallback for every pass that was handed no window (STAS-497).
    """
    from . import curation_service

    position = read_from if read_from is not None else curation_service.position_of(agent)
    return (
        position.at.isoformat() if position.at else None,
        str(position.event_id) if position.event_id else None,
    )


async def build_scheduled_turn(
    agent: dict,
    run_stamp: str,
    extracts: str | None = None,
    until: str | None = None,
    since: Position | None = None,
) -> tuple[str, str]:
    """(session_id, message) for one run of a scheduled agent.

    The reserved Memory curator (is_curator) runs the curation prompt built
    server-side from its watermark; other scheduled agents run schedule_prompt.
    Each run gets its own per-run session id so history (and the CLI transcript
    it replays) can't grow unbounded across a long-lived schedule.

    `extracts` is the digest report of a two-phase curator run: the wiki
    prompt then works from the report instead of telling the model to read
    the raw feed itself.

    `until` is a read window's closing edge (a drain part's `to`) reaching the
    prompt as an explicit argument — not as another mutation of the agent dict:
    the position fields already carry the drain pair by the time the dispatcher
    gets here, and the upper edge is the dispatcher's own fact, so it travels on
    the call, named, all the way into the words and the command.

    `since` is that window's OPENING edge, and it travels for the same reason: a
    personal pass whose budget forfeited an oversized instant reads from behind it,
    and a prompt that ordered the row's watermark would order the model to read the
    very group the budget just wrote off."""
    from . import files_tree_service, prompts, scoped_curation_service

    user_id = UUID(str(agent["user_id"]))
    session_id = f"{scheduled_session_prefix(agent)}{run_stamp}"
    if agent.get("is_curator"):
        since, since_event = _feed_window(agent, since)
        # A developer-platform workspace curates through the backend's scoped
        # path and never reaches a sprite here: a sprite runs with the
        # workspace's own credentials and a shell, so it can read every end
        # user's material in the workspace — the customers who opted out
        # included. The gate is that isolation, which is why it also covers a
        # workspace's own internal curator, not only the cross-user one — and
        # why it stops there: a project curator of the same workspace reads one
        # folder and writes one wiki, so it belongs on the sprite lane below.
        if (
            agent["curator_wiki"] == "external"
            or await scoped_curation_service.workspace_for_agent(agent) is not None
        ):
            raise PermissionError("Developer curators must use scoped backend curation")
        # A folder-bound curator gets neither workspace prompt: its whole world
        # is one project folder — the scoped feed as input, the folder's pages
        # as the artifact.
        if agent.get("curator_folder_id"):
            from ..database import get_pool

            folder = await get_pool().fetchrow(
                "SELECT name, wiki_folder_id FROM session_folders WHERE id = $1",
                UUID(str(agent["curator_folder_id"])),
            )
            if folder is None:
                raise ValueError(f"curator folder {agent['curator_folder_id']} no longer exists")
            if folder["wiki_folder_id"] is None:
                raise ValueError(f"folder {folder['name']!r} has no wiki home yet")
            return session_id, prompts.render_folder_curator_prompt(
                str(agent["curator_folder_id"]),
                str(folder["wiki_folder_id"]),
                folder["name"],
                since,
                extracts,
                since_event,
                until,
            )
        memory = await files_tree_service.get_or_create_memory_folder(user_id, user_id)
        return session_id, prompts.render_curator_prompt(
            memory["id"], since, extracts, since_event, until
        )
    return session_id, agent["schedule_prompt"]


async def build_digest_turn(
    agent: dict,
    run_stamp: str,
    until: str | None = None,
    since: Position | None = None,
) -> tuple[str, str]:
    """Phase one of a two-phase curator run: (session_id, digest prompt).

    The digest model's whole job is to read the delta the curator is about to
    curate and report extracts, so it runs the very feed command the
    single-phase prompt would have run. The session carries the run's
    `agent-curate-` prefix, so the digest transcript stays out of the feed.
    """
    from . import prompts

    if agent.get("curator_wiki") != "internal":
        # The external feed is end-user material: adding a second model to it
        # adds a second processor of customer data, which is not this knob's
        # call to make. Internal wikis (Memory + project folders) are the
        # owner's own material.
        raise ValueError("digest runs cover the internal curators only")
    session_id = f"{scheduled_session_prefix(agent)}{run_stamp}{DIGEST_SESSION_SUFFIX}"
    since, since_event = _feed_window(agent, since)
    folder_id = str(agent["curator_folder_id"]) if agent.get("curator_folder_id") else None
    changes_cmd = prompts.curator_changes_cmd(since, folder_id, since_event, until)
    return session_id, prompts.render_digest_prompt(
        changes_cmd, prompts.curator_window(since, until)
    )


RUN_CLOSE_NOTE = "Session ended. The scheduled run ended."


async def _close_run_sessions(
    owner_user_id: UUID, agent_name: str, session_ids: tuple[str, ...]
) -> None:
    """Push the named close for every session a finished scheduled run could have
    written (evidence E2 of the close rule: this is the place the server observes
    its own run die, so it is the place the close has to be emitted — no one else
    can, and a row left open reads "still running" forever).

    The close travels the ordinary ingestion path (`memory_service.push_event`), so
    `session_service` stays the only writer of `sessions.finished_at`.

    Two obligations:
      - a session the run never created is skipped, never minted: a turn refused
        before its first event has no row, and a close that inserted one would
        invent a transcript that never happened.
      - a failed close is recorded, not raised — including the read that checks
        the row exists, which is a database call too. This runs in a `finally`, so
        an exception here would replace the run's own outcome: a lane whose run
        actually returned would be marked failed, alerted on, and stepped past
        until the next nightly tick. It is why
        `tasks.agent_schedules._resolve_escaped_run` likewise refuses to raise.
    """
    for session_id in session_ids:
        try:
            if await session_service.get_session(owner_user_id, session_id) is None:
                continue
            await memory_service.push_event(
                owner_user_id,
                agent_name,
                session_service.CLOSE_EVENT_TYPE,
                RUN_CLOSE_NOTE,
                owner_user_id,
                session_id=session_id,
            )
        except Exception:
            logger.exception(
                "could not close session %s after its scheduled run; it will read as still running",
                session_id,
            )


_WORKSPACE_UNSET = object()


async def run_scheduled(
    agent: dict,
    run_stamp: str,
    read_position: Position,
    *,
    workspace=_WORKSPACE_UNSET,
    scoped_lock_held: bool = False,
    draining: bool = False,
    until: str | None = None,
    reports: str | None = None,
    since: Position | None = None,
    feed_chars: int | None = None,
) -> str:
    """Run a scheduled agent headless — one turn into a fresh per-run session —
    and return the result text.

    A curator's watermark commit fences on the position this row held when the run
    began, not on whatever the row holds when it finishes — a mid-run rewind or an
    overlapping advance means the stored pair has moved, and a commit that asked the
    database what it holds now would fence on the very value it is about to overwrite.

    A developer-platform workspace's curator never reaches a sprite at all — it
    runs the backend's scoped curation, which is why the workspace is checked
    before credentials, prompts, or the digest phase below.

    A curator with a digest model runs in two phases: the digest model
    reads the raw feed and reports extracts, then the curator's own model
    writes the wiki from the report. The split is what makes a long backlog
    affordable — the expensive model never rereads transcripts. A digest that
    yields nothing fails the run rather than spending the writer on emptiness.

    Whatever the shape of the run — scoped, two-phase, plain sprite, a success, a
    timeout, or a raise — this function is also where the run's sessions close, for
    the reason stated in `_close_run_sessions`.

    `reports` is a drain compose pass's work set: the part reports, already read and
    already in the server's hand. A run given them has no delta to read, so it spends no
    digest phase and writes the wiki straight from the report — which is what keeps a
    compose pass from growing a second writer path with its own rules.
    """
    owner_user_id = UUID(str(agent["user_id"]))
    try:
        return await _run_scheduled_turn(
            agent,
            run_stamp,
            read_position,
            workspace,
            scoped_lock_held,
            draining,
            until,
            reports,
            since=since,
            feed_chars=feed_chars,
        )
    finally:
        await _close_run_sessions(
            owner_user_id, agent["name"], scheduled_session_ids(agent, run_stamp)
        )


def _wall_deadline(
    wall: int, in_flight: dict[str, str | None]
) -> tuple[asyncio.Task, dict[str, bool]]:
    """Arm the cooperative half of a run wall, handing back its task and its flag.

    At `wall` this sets the in-flight session's stop flag — the same path a user's
    Stop takes — so `_stoppable` reaps the in-flight pull and closes the generator in
    order, killing the harness subprocess on the box. The caller owns the rescue (a
    `wait_for` at `wall + _WALL_RESCUE_GRACE_SECONDS`) and must cancel the task. The
    flag says whether the wall fired, which is how a caller tells its own cut from a
    user's Stop when both come back as the same stopped note.
    """
    cut = {"deadline": False}

    async def _fire() -> None:
        await asyncio.sleep(wall)
        cut["deadline"] = True
        active = in_flight["session_id"]
        if active is not None:
            await request_stop(active)

    return asyncio.create_task(_fire()), cut


def _clamp_extract_report(extracts: str, agent_id) -> str:
    """Bound one digest report at the single exit every digest output passes.

    STAS-560: the report rides verbatim into the write phase's argv
    (prompts._digest_report), and the digest prompt's "under 700 words" is a
    request, not a limit. The clamp is a bounded grant in the STAS-556 pattern:
    cut at the last line boundary at or below the ceiling, one loud INFO line
    when the ceiling binds naming the agent, the raw size, the ceiling, and the
    granted size. A report under the ceiling passes through byte-identical.
    """
    ceiling = settings.CURATOR_MAX_EXTRACT_CHARS
    raw = extracts.encode("utf-8")
    if len(raw) <= ceiling:
        return extracts
    cut = raw[:ceiling].decode("utf-8", errors="ignore")
    boundary = cut.rfind("\n")
    if boundary != -1:
        cut = cut[:boundary]
    logger.info(
        "curator extract clamped: agent=%s raw_bytes=%s ceiling=%s granted_bytes=%s",
        agent_id,
        len(raw),
        ceiling,
        len(cut.encode("utf-8")),
    )
    return cut


def digest_turn_model(agent: dict) -> tuple[str | None, str | None, UUID | None]:
    """Return `(provider, model_id, credential_id)` for a digest turn.

    A drain part without a separate digest model still reads into a report, but
    that read is the curator's single-phase model turn. It must therefore use
    the curator's own model and pin; only an explicitly configured digest gets
    the digest fields. A key-provider digest never inherits the local box pin.
    """
    provider = agent.get("digest_provider")
    if provider is None:
        return agent["model_provider"], agent.get("model_id"), agent.get("credential_id")
    return (
        provider,
        agent.get("digest_model_id"),
        agent.get("credential_id") if provider == "local" else None,
    )


async def run_digest_phase(
    agent: dict,
    run_stamp: str,
    owner_name: str,
    until: str | None,
    in_flight: dict[str, str | None],
    *,
    since: Position | None = None,
    feed_chars: int | None = None,
) -> str:
    """One digest model turn, shared by the two-phase personal run and a drain
    part's body verbatim (STAS-461): a part's whole model turn IS the digest
    phase over its own window, so the two callers must not drift into two
    prompts, two credential rules, or two empty-report fates.

    `until` is the part's closed upper edge; the un-parted two-phase run passes
    the window's own edge. `in_flight` is the wall's live-session slot: the session
    is published for the turn's duration and cleared in a `finally`, so whichever
    wall the caller runs can name the session it has to stop.

    A stopped turn comes back as STOPPED_NOTE rather than raising, because the wall
    that set the flag is the one that knows what a cut costs — the personal run
    commits nothing, a part leaves its slot open. An empty report raises: a phase
    that returns nothing has read nothing, and its slot must stay open for the next
    pass rather than be composed as if it had spoken.

    The meter line is emitted whether the turn finished or was cut: the cut IS the
    reading a wall decision turns on, and a phase that raised would otherwise leave no
    record of the seconds it spent."""
    user_id = UUID(str(agent["user_id"]))
    model_provider, model_id, credential_id = digest_turn_model(agent)
    digest_session, digest_prompt = await build_digest_turn(agent, run_stamp, until, since)
    in_flight["session_id"] = digest_session
    started = time.monotonic()
    try:
        extracts = await run_chat(
            user_id,
            owner_name,
            user_id,
            digest_session,
            digest_prompt,
            model_provider=model_provider,
            model_id=model_id,
            credential_id=credential_id,
            persona=agent["system_prompt"],
            agent_name=agent["name"],
            agent_id=agent["id"],
        )
    finally:
        in_flight["session_id"] = None
    _log_phase(
        "digest",
        agent,
        digest_session,
        started,
        digest_prompt,
        agent["system_prompt"],
        feed_chars,
    )
    if extracts == STOPPED_NOTE:
        return extracts
    extracts = _clamp_extract_report(extracts, agent["id"])
    if not extracts.strip():
        raise RuntimeError("digest phase returned no extracts")
    return extracts


async def run_digest_turn_under_wall(
    agent: dict, run_stamp: str, owner_name: str, until: str | None, wall: int
) -> str:
    """One digest turn bounded by `wall` on the pattern STAS-456 set for the personal
    run: the cooperative flag is the exit that normally wins and the `wait_for` at
    `wall + grace` is only the rescue for a harness that ignores the flag.

    A drain part's whole run IS this one turn, so the part's wall is this turn's wall
    (the personal run cannot use this shape — its one wall spans digest *and* wiki
    write, which is what STAS-456 exists to guarantee). Either way a cut raises
    `RunCeilingExceeded`: a turn that never finished reading has nothing an
    `advance_drain` may lawfully commit."""
    in_flight: dict[str, str | None] = {"session_id": None}
    deadline, cut = _wall_deadline(wall, in_flight)
    try:
        report = await asyncio.wait_for(
            run_digest_phase(agent, run_stamp, owner_name, until, in_flight),
            timeout=wall + _WALL_RESCUE_GRACE_SECONDS,
        )
    except TimeoutError as exc:
        # The rescue fired because the cooperative flag was ignored: the wall ended this
        # turn, and nobody else could have.
        raise RunCeilingExceeded(
            f"Digest turn exceeded its wall of {wall}s and left the window unread",
            by_user=False,
        ) from exc
    finally:
        deadline.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await deadline
    if report == STOPPED_NOTE:
        # One codepath answers both a wall's cooperative cut and a user's Stop; the flag
        # `_wall_deadline` exists to hand back is what tells them apart here.
        raise RunCeilingExceeded(
            f"Digest turn was stopped before finishing the window it was reading ({wall}s wall)",
            by_user=not cut["deadline"],
        )
    return report


def _log_phase(
    phase: str,
    agent: dict,
    session_id: str,
    started: float,
    prompt: str,
    persona: str | None,
    feed_chars: int | None,
) -> None:
    """One line per model phase of a curator run: what it cost and what it was handed.

    Priced against the intake that could not ask this question: a lane died at its wall and
    the phase split had to be rebuilt afterwards out of `history_events` rows, whose
    `session_end` row is flushed when the WHOLE turn ends and therefore sits at the same
    instant in both sessions of a run. The stored rows cannot answer "what did the digest
    cost"; this line can, and it is the reading a lever decision is made from.

    Emitted from this module's logger and worded free of `curator <id> turn `, which is
    `test_curator.py::_turn_bracket`'s record filter: the bracket counts the dispatcher's
    two start/finish lines and must keep counting exactly those two.
    """
    logger.info(
        "curation phase=%s agent=%s session=%s seconds=%.1f prompt_chars=%d "
        "persona_chars=%d feed_chars=%s",
        phase,
        agent["id"],
        session_id,
        time.monotonic() - started,
        len(prompt),
        len(persona or ""),
        feed_chars if feed_chars is not None else "none",
    )


async def _run_scheduled_turn(
    agent: dict,
    run_stamp: str,
    read_position: Position,
    workspace=_WORKSPACE_UNSET,
    scoped_lock_held: bool = False,
    draining: bool = False,
    until: str | None = None,
    reports: str | None = None,
    since: Position | None = None,
    feed_chars: int | None = None,
) -> str:
    """The dispatch itself; `run_scheduled` is what closes what this leaves behind.

    `draining` says the run reads a history drain's position rather than the incremental
    feed, which is the dispatcher's fact to know and this lane's fact to pass: a drain
    whose pair is freshly seeded holds no position yet, so nothing in the row says it.

    `until` is a closed read window's upper edge, personal-lane only: it reaches the
    digest and wiki prompt builders as an argument. The scoped lane never receives one —
    planning windows is the personal lane's job and the scoped path is unchanged here.

    The cut-run cause reads the drain pair through `_ceiling_exceeded`, which imports
    `curation_service` itself, so this body no longer needs that import.

    `reports` is a compose pass's assembled part reports: with them in hand the run has
    no delta to read, so no digest phase is spent and the writer works straight from the
    report — one writer turn of one shape, whether its report came from a digest model or
    from the parts of a fanned-out drain.

    `feed_chars` is the characters the priced window handed this pass, for the digest
    phase's meter line. It is None for every caller that has no window — a drain part and
    an unpriced personal run — which is that caller's truth rather than a default.

    `since` is that window's OPENING edge. It belongs beside `until` because a budget that
    forfeited an oversized instant moved it: the read the budget handed this pass begins
    behind the row's watermark, and a prompt naming the watermark instead would send the
    model back for characters no commit can ever record (STAS-497).
    """
    from . import scoped_curation_service, user_service

    user_id = UUID(str(agent["user_id"]))

    if workspace is _WORKSPACE_UNSET:
        workspace = await scoped_curation_service.workspace_for_agent(agent)
    if workspace is not None:
        # Scoped runs use fresh in-process model state. Their per-agent lock
        # already serializes every run; a second session lock is unnecessary.
        # Resolved twice on purpose, from two resolvers that differ by the commit
        # reserve: the wall is `run_wall_seconds`, the number a run may work to,
        # while the fence keeps the full ceiling. A lock keyed on the shorter
        # number would expire while its own run is still writing the wiki and hand
        # the next dispatch a half-finished run — which is the single-flight
        # guarantee migration 0258 exists to hold.
        ceiling = agent_service.turn_ceiling_seconds(agent)
        async with (
            contextlib.nullcontext()
            if scoped_lock_held
            else _TurnLock(f"scoped-curator-{agent['id']}", ceiling)
        ):
            try:
                return await asyncio.wait_for(
                    scoped_curation_service.run(
                        agent, workspace, run_stamp, read_position, draining=draining
                    ),
                    timeout=agent_service.run_wall_seconds(agent),
                )
            except TimeoutError as exc:
                raise RunCeilingExceeded(
                    "Scoped curation exceeded its run time limit", by_user=False
                ) from exc
    user = await user_service.get_user_by_id(user_id)
    if user is None:
        return ""
    owner_name = user["display_name"] or user["name"]

    # A non-curator sprite turn keeps today's behaviour: no wall of its own. A sprite
    # has no drain window either, so it has no closing edge to be told about.
    if not agent["is_curator"]:
        session_id, message = await build_scheduled_turn(agent, run_stamp, None)
        return await _scheduled_chat_turn(agent, user, owner_name, session_id, message)

    # A curator's personal-lane turn runs in two phases - an optional digest read,
    # then the curator's own wiki write - and BOTH are bounded by one wall: `wall` is
    # the whole-run budget (`run_wall_seconds` = min(own, worker) - commit reserve), not
    # a per-phase allowance. Measured on the founder copy 2026-11-16, a wall that wrapped
    # only the curator write let the UNWALLED digest eat 421-835 s before the write was
    # even reached; one curator's digest alone outran the worker's soft limit and died as
    # `SoftTimeLimitExceeded` from outside the coroutine (credit spent, no catch-up
    # queued). `run_wall_seconds` was always the run's whole allowance, so it now wraps
    # the whole run: the digest is inside the wall too.
    #
    # The cut is cooperative, not cancellation-first. At `wall` a deadline sets the
    # in-flight session's stop flag - the same path a user's Stop takes - `_stoppable`
    # reaps the in-flight pull and closes the generator in order, killing the harness
    # subprocess on the box; the outer `wait_for` with a grace margin is only the rescue
    # for a turn that ignores the flag. Both walls stay load-bearing; the cooperative one
    # is the exit that normally wins. Either way an abandoned turn reaches no commit: it
    # raises `RunCeilingExceeded`, which the dispatch reads as a cut, not a break - so
    # neither dispatcher can commit a feed nobody finished reading.
    wall = agent_service.run_wall_seconds(agent)
    in_flight: dict[str, str | None] = {"session_id": None}
    deadline, cut = _wall_deadline(wall, in_flight)

    async def _curator_turn() -> str:
        # A compose pass arrives with its work set already read; a run that has to read
        # it spends the digest phase first. Either way the wiki writer below is one call
        # of one shape, so the two paths cannot drift into two writers.
        extracts = reports
        if extracts is None and agent.get("digest_provider") is not None:
            extracts = await run_digest_phase(
                agent,
                run_stamp,
                owner_name,
                until,
                in_flight,
                since=since,
                feed_chars=feed_chars,
            )
            if extracts == STOPPED_NOTE:
                # The deadline cut the digest; there are no extracts to write a wiki
                # from, and the wall was already spent - do not start the write phase.
                return STOPPED_NOTE

        session_id, message = await build_scheduled_turn(agent, run_stamp, extracts, until, since)
        in_flight["session_id"] = session_id
        started = time.monotonic()
        try:
            written = await _scheduled_chat_turn(agent, user, owner_name, session_id, message)
        finally:
            in_flight["session_id"] = None
        _log_phase(
            "write",
            agent,
            session_id,
            started,
            message,
            agent["system_prompt"],
            len(extracts) if extracts is not None else None,
        )
        return written

    try:
        result = await asyncio.wait_for(_curator_turn(), timeout=wall + _WALL_RESCUE_GRACE_SECONDS)
    except TimeoutError as exc:
        # The rescue: the turn ignored the cooperative flag, so it is cancelled here.
        raise _ceiling_exceeded(wall, agent, draining, read_position, by_user=False) from exc
    finally:
        deadline.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await deadline
    if result == STOPPED_NOTE:
        # The cooperative exit (or a user's Stop - one codepath) came back with the
        # stopped note: this run read a feed it never finished, so it commits nothing.
        raise _ceiling_exceeded(wall, agent, draining, read_position, by_user=not cut["deadline"])
    return result


def _ceiling_exceeded(
    wall: int,
    agent: dict,
    draining: bool,
    read_position: Position,
    *,
    by_user: bool,
) -> RunCeilingExceeded:
    """Build the cause a cut personal-lane curator run leaves in `last_run_error`.

    The row's error is the only witness a cut run leaves, and a cause that does not
    name itself is out of the next pass's reach: so this states the wall it hit (or
    that a user stopped it), the position the run was reading from, and that the feed is
    unread. `read_position` is the watermark this run may WRITE against; while a history
    drain owns the read, the pair it actually READ from is the drain's, and that is the
    unread position worth recording. `draining` is the dispatcher's fact, so the pair can
    be one this row does not carry yet: `full_history` seeds a drain inside the run spec,
    and a seeded drain's resume point is the feed's own start.
    """
    from . import curation_service

    if draining:
        pair = curation_service.drain_of(agent)
        unread_from = (
            f"drain position at={pair[0]} cursor={pair[1]}"
            if pair is not None
            else "drain position at=None cursor={} (freshly seeded: reads from the start)"
        )
    else:
        unread_from = f"watermark position at={read_position.at} event={read_position.event_id}"
    head = (
        "Curator turn was stopped before finishing its feed"
        if by_user
        else f"Curator curation exceeded its run time limit of {wall}s"
    )
    return RunCeilingExceeded(
        f"{head} and left the feed unread, reading from {unread_from}", by_user=by_user
    )


async def _scheduled_chat_turn(
    agent: dict, user: dict, owner_name: str, session_id: str, message: str
) -> str:
    """The personal-lane turn itself, factored out so the wall above can wrap it."""
    user_id = UUID(str(agent["user_id"]))
    return await run_chat(
        user_id,
        owner_name,
        user_id,
        session_id,
        message,
        model_provider=agent["model_provider"],
        model_id=agent.get("model_id"),
        credential_id=agent.get("credential_id"),
        persona=agent["system_prompt"],
        agent_name=agent["name"],
        agent_id=agent["id"],
    )


# Detached turn tasks need a strong reference until they finish — asyncio
# holds only weak refs, and a GC'd task is a silently killed turn.
_detached_turns: set[asyncio.Task] = set()

_TURN_DONE = object()


async def _pump_turn(
    queue: asyncio.Queue,
    owner_user_id: UUID,
    owner_name: str,
    user_id: UUID,
    session_id: str,
    message: str,
    auth: agent_auth.RunAuth,
    persona: str | None,
    agent_name: str,
    agent_id: UUID | None = None,
) -> None:
    """One chat turn, decoupled from its viewer.

    Events go to `queue`, but execution, recording, and the turn lock never
    depend on anyone reading them: the sandboxed turn is the real work and
    must survive a closed tab — the stream is only a live view of it."""

    def put(event: dict) -> None:
        queue.put_nowait(event)

    try:
        async with _turn_lock(session_id, settings.AGENT_TURN_TIMEOUT_SECONDS):
            history = await _load_history(owner_user_id, session_id, user_id)
            await memory_service.push_event(
                owner_user_id, agent_name, "user_message", message, user_id, session_id=session_id
            )
            put({"type": "session", "session_id": session_id})
            put({"type": "status", "stage": "waking"})

            sprite = await sprite_service.acquire(user_id)
            await sprite_service.touch(user_id)
            # Registered MCP servers reach the harness via the workdir's
            # .mcp.json, rewritten every turn so removals propagate too.
            await mcp_server_service.sync_sprite_config(user_id, sprite)

            final = ""
            error: str | None = None
            # Same identity as the non-streaming lane: both build their harness
            # environment out of `auth.env`, so this is the one place it is set.
            auth.env.update(_attribution_env(agent_id, session_id))
            turn = _turn_events(
                auth,
                sprite,
                history,
                message,
                session_id,
                _system_prompt(owner_name, persona),
            )
            try:
                async for event in _stoppable(turn, session_id):
                    if event["type"] == "end":
                        final = event.pop("_result_text")
                    elif event["type"] == "error":
                        error = event["message"]
                    elif event["type"] == "tool":
                        await _record_tool_event(
                            owner_user_id, user_id, session_id, event, auth.env, agent_name
                        )
                    put(event)
            except TurnStopped:
                final = STOPPED_NOTE
                put({"type": "text", "delta": STOPPED_NOTE})
                put({"type": "end"})

            if final:
                await memory_service.push_event(
                    owner_user_id,
                    agent_name,
                    "assistant_message",
                    final,
                    user_id,
                    session_id=session_id,
                )
            elif error:
                await _record_run_failure(owner_user_id, user_id, session_id, agent_name, error)
    except TurnInProgress:
        put({"type": "error", "message": "A turn is already running in this chat."})
        put({"type": "end"})
    except Exception:
        # The client may be long gone, so the log is the only reliable trace.
        logger.exception("cloud agent: turn failed for session %s", session_id)
        try:
            await _record_run_failure(
                owner_user_id, user_id, session_id, agent_name, "The agent turn failed."
            )
        except Exception:
            # Recording is best-effort here — the client must still get its
            # error + end events even if the DB write is what's broken.
            logger.exception("cloud agent: could not record failure for %s", session_id)
        put({"type": "error", "message": "The agent turn failed. Try again."})
        put({"type": "end"})
    finally:
        queue.put_nowait(_TURN_DONE)


async def stream_chat(
    owner_user_id: UUID,
    owner_name: str,
    user_id: UUID,
    session_id: str,
    message: str,
    auth: agent_auth.RunAuth,
    persona: str | None = None,
    agent_name: str = AGENT_NAME,
    agent_id: UUID | None = None,
) -> AsyncIterator[str]:
    """Multi-turn agent chat over a stored session, streamed as SSE.

    `auth` is the harness + credentials resolved (and gated) by the router
    before the stream started, so a 402 is a clean HTTP error, not an SSE one.
    `persona` is the selected agent's extra system prompt.

    The turn itself runs as a detached task (_pump_turn): a dropped stream —
    closed tab, in-app navigation — never cancels it, the reply is still
    recorded into the session, and the turn lock still releases. A returning
    client reloads the stored session and polls the status endpoint."""
    queue: asyncio.Queue = asyncio.Queue()
    turn = asyncio.create_task(
        _pump_turn(
            queue,
            owner_user_id,
            owner_name,
            user_id,
            session_id,
            message,
            auth,
            persona,
            agent_name,
            agent_id,
        )
    )
    _detached_turns.add(turn)
    turn.add_done_callback(_detached_turns.discard)
    while True:
        try:
            event = await asyncio.wait_for(queue.get(), timeout=10)
        except TimeoutError:
            # SSE comment keepalive through provisioning waits and long tool calls.
            yield ": ping\n\n"
            continue
        if event is _TURN_DONE:
            return
        yield _sse(event)


# Slack messages are an untrusted surface: strip the harness's own mutating
# tools so a prompt-injected message can't edit the box or the Stash through
# them. (The stash CLI via Bash remains — hardening tracked as follow-up.)
SLACK_DISALLOWED_TOOLS = ["Write", "Edit", "NotebookEdit", "Bash(rm:*)"]


class NeedsAuth(Exception):
    """Surfaced to a channel (Slack/Telegram) so it can prompt the user to
    connect a key or upgrade, instead of failing silently."""


async def run_chat(
    owner_user_id: UUID,
    owner_name: str,
    user_id: UUID,
    session_id: str,
    message: str,
    channel: str | None = None,
    model_provider: str | None = None,
    model_id: str | None = None,
    credential_id: UUID | None = None,
    persona: str | None = None,
    agent_name: str = AGENT_NAME,
    agent_id: UUID | None = None,
) -> str:
    """Non-streaming turn for Slack/Telegram/scheduled: returns the final answer.
    `channel` ('slack'|'telegram') selects the bound agent's model + persona;
    a scheduled run passes model_provider/persona directly. Either way the
    agent row's own model_id and credential pin decide the box and model — the
    same values reach every turn of the run, never just the first.
    `agent_id` names the `agents` row whose id the harness CLI carries back for
    page attribution; every lane must name one, by channel or directly.
    Raises NeedsAuth for an unconnected free account so the channel can prompt."""
    if channel:
        agent = await agent_service.channel_agent(user_id, channel)
        model_provider = agent["model_provider"]
        model_id = agent["model_id"]
        credential_id = agent["credential_id"]
        persona = agent["system_prompt"]
        agent_name = agent["name"]
        agent_id = agent["id"]
    if agent_id is None:
        raise ValueError(
            "run_chat: this lane named no agent row (no channel, no agent_id), so "
            f"its turn in session {session_id!r} cannot inject an attribution pair; "
            "pass agent_id from the resolved agents row"
        )
    try:
        auth = await agent_auth.resolve(
            user_id, model_provider, model_id=model_id, credential_id=credential_id
        )
    except agent_auth.NeedsAuth:
        raise NeedsAuth
    except agent_auth.ProviderNotConfigured as exc:
        # Carries the cause's own sentence, because a scheduled run's failure lands in
        # `agents.last_run_error` via `mark_run_failed(str(e))` and that row is the only
        # console an operator has for a lane nobody is watching interactively.
        raise RuntimeError(f"The agent cannot run: {exc}") from exc
    # Local exec runs the harness as this machine's own user, so hand the turn
    # its own Stash credentials: without them the `stash` CLI inside it falls
    # back to the developer's ~/.stash, which points at production.
    auth.env.update(await sprite_service.local_agent_env(user_id))
    # The run's own identity travels with it, so a page the harness's CLI writes
    # is credited to this session rather than to the owner whose key it carries.
    auth.env.update(_attribution_env(agent_id, session_id))
    async with _turn_lock(session_id, settings.AGENT_TURN_TIMEOUT_SECONDS):
        history = await _load_history(owner_user_id, session_id, user_id)
        await memory_service.push_event(
            owner_user_id, agent_name, "user_message", message, user_id, session_id=session_id
        )
        sprite = await sprite_service.acquire(user_id)
        await sprite_service.touch(user_id)
        # Registered MCP servers reach the harness via the workdir's
        # .mcp.json, rewritten every turn so removals propagate too.
        await mcp_server_service.sync_sprite_config(user_id, sprite)

        final = ""
        error: str | None = None
        cause: Exception | None = None
        turn = _turn_events(
            auth,
            sprite,
            history,
            message,
            session_id,
            _system_prompt(owner_name, persona),
            # Channel messages are untrusted input; scheduled runs (curator
            # included) execute a trusted prompt and need their full toolset.
            disallowed_tools=SLACK_DISALLOWED_TOOLS if channel else None,
        )
        try:
            async for event in _stoppable(turn, session_id):
                if event["type"] == "end":
                    final = event.pop("_result_text")
                elif event["type"] == "error":
                    error = event["message"]
                elif event["type"] == "tool":
                    await _record_tool_event(
                        owner_user_id, user_id, session_id, event, auth.env, agent_name
                    )
        except TurnStopped:
            final = STOPPED_NOTE
        except Exception as e:
            # Substrate-level failures (exec crash, sprite gone) — record them
            # like harness errors so the stored session isn't a dangling prompt.
            error, cause = str(e), e
        if error:
            await _record_run_failure(owner_user_id, user_id, session_id, agent_name, error)
            raise RuntimeError(f"agent turn failed: {error}") from cause

        if final:
            await memory_service.push_event(
                owner_user_id,
                agent_name,
                "assistant_message",
                final,
                user_id,
                session_id=session_id,
            )
        return final
