"""Per-harness command building + transcript mapping for the cloud agent.

Each coding-agent CLI (Claude Code, Codex, opencode) runs headless on the
user's sprite and streams a JSON transcript. A Harness knows three things:
its argv for a turn, how to map its transcript lines to our event contract
({text, tool, tool_result} + result), and how it resumes a prior session.

Resume differs by harness:
  - Claude Code derives its CLI session id deterministically from ours, so no
    capture is needed — turn 1 passes --session-id, later turns --resume.
  - Codex and opencode mint a native id on turn 1 (thread_id / sessionID) that
    must be fed back later; we capture it from the transcript and store it
    (harness_sessions table).

The orchestration (locks, history, persistence, reseed) lives in
sprite_agent_service and is harness-agnostic; only this file is per-harness.
"""

from __future__ import annotations

import json
import re
import uuid
from collections import deque
from dataclasses import dataclass

from ..database import get_pool
from . import model_provider

# Claude's complaint when --resume points at a transcript this box never had;
# pi's is the "No session found matching '<id>'" line on a dead --session id.
RESUME_MISSING_RE = re.compile(r"no conversation found|no session found matching", re.IGNORECASE)


async def get_native_id(session_id: str, harness_id: str) -> str | None:
    row = await get_pool().fetchrow(
        "SELECT native_id FROM harness_sessions WHERE session_id = $1 AND harness = $2",
        session_id,
        harness_id,
    )
    return row["native_id"] if row else None


async def set_native_id(session_id: str, harness_id: str, native_id: str) -> None:
    await get_pool().execute(
        "INSERT INTO harness_sessions (session_id, harness, native_id) VALUES ($1, $2, $3) "
        "ON CONFLICT (session_id, harness) DO UPDATE SET native_id = EXCLUDED.native_id",
        session_id,
        harness_id,
        native_id,
    )


class TurnState:
    """Per-turn bookkeeping while mapping a harness's transcript."""

    def __init__(self) -> None:
        self.tool_names: dict[str, str] = {}
        self.result_text: str | None = None
        self.error: str | None = None
        self.resume_missing = False
        self.native_id: str | None = None  # captured for resume (codex/opencode)
        # Last plain-text lines (CLI errors land here since Sprites merges
        # stderr into stdout) — surfaced when the CLI dies without a parsed
        # error, so "exited with code 1" carries the actual cause.
        self.unparsed: deque[str] = deque(maxlen=5)


@dataclass(frozen=True)
class Harness:
    id: str
    bin: str
    provider: model_provider.Provider
    # opencode addresses models as provider/model; the others don't need it.
    default_model: str | None = None


CLAUDE = Harness("claude-code", "claude", model_provider.ANTHROPIC)
CODEX = Harness("codex", "codex", model_provider.OPENAI)
# opencode drives OpenRouter's many models; GLM is the default hosted pick.
OPENCODE = Harness("opencode", "opencode", model_provider.OPENROUTER, default_model="z-ai/glm-5.2")
# pi drives the user's own OpenAI-compatible endpoint (the LOCAL provider);
# the model id rides on argv because each endpoint has its own catalog.
PI = Harness("pi", "pi", model_provider.LOCAL)

_BY_ID = {h.id: h for h in (CLAUDE, CODEX, OPENCODE, PI)}


def get(harness_id: str) -> Harness:
    if harness_id not in _BY_ID:
        raise ValueError(f"unknown harness: {harness_id}")
    return _BY_ID[harness_id]


def session_key(harness: Harness, session_id: str, native_id: str | None) -> str | None:
    """The harness's id for this conversation.

    Claude's is a deterministic uuid derived from ours — the SAME id is used to
    create the session (turn 1, --session-id) and to resume it (later turns,
    --resume). Codex/opencode mint their own; we reuse the captured native id
    (None until turn 1 has run)."""
    if harness is CLAUDE:
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"stash-agent:{session_id}"))
    return native_id


# Linux refuses to exec when any single argv/envp string exceeds 32 pages
# (x86-64: 32 * 4096 = 131072 bytes); the breach surfaces from
# create_subprocess_exec as a bare "OSError: [Errno 7] Argument list too long".
# STAS-560 measured it on the founder stack: a ~460 KB compose message riding on
# the `-p` argument. Checking size here — before exec, on every harness — turns
# every future breach into a failure that names its cause instead of the binary.
MAX_ARG_STRLEN = 32 * 4096


def _guard_argv_size(harness: Harness, argv: list[str]) -> list[str]:
    """Refuse an argv element at or over the kernel's single-string limit before exec.

    The oversized element is named by the flag it rides on — the preceding argv
    element when that is a flag, else the positional prompt — so the operator
    reads the cause (harness, flag, byte length) instead of Errno 7. The guard
    checks size only, never content: a legal-size argv builds byte-identical.
    """
    for index, arg in enumerate(argv):
        size = len(arg.encode("utf-8"))
        if size >= MAX_ARG_STRLEN:
            preceding = argv[index - 1] if index > 0 else ""
            flag = preceding if preceding.startswith("-") else "positional prompt"
            raise ValueError(
                f"harness {harness.id}: argv element on {flag} is {size} bytes, at or over "
                f"MAX_ARG_STRLEN ({MAX_ARG_STRLEN} bytes); exec would fail with "
                "E2BIG (Argument list too long)"
            )
    return argv


def build_argv(
    harness: Harness,
    prompt: str,
    *,
    session_key: str | None,
    resume: bool,
    system_prompt: str,
    disallowed_tools: list[str] | None = None,
    model: str | None = None,
    thinking: str | None = None,
) -> list[str]:
    """`session_key` is the id for this conversation (see session_key());
    `resume` says whether to continue an existing session vs create fresh.
    `model` is the LOCAL endpoint's model id (pi only).

    `thinking` is that endpoint's stored reasoning level (pi only) and it is
    required: pi's own default is `medium`, so a turn that named no level would
    silently start a thinking phase nobody chose. The level is ALWAYS named on argv,
    `off` included: measured 2026-12-12 (STAS-551) against the pinned pi 1.5.2 build,
    a pi turn that names no level sends `enable_thinking: true` for a model that
    declares reasoning — silence is not "no thinking", it is the box's template
    deciding — while `--thinking off` is what puts `enable_thinking: false` on the
    wire. For a box that declares no reasoning the named `off` is wire-neutral.
    An unknown level is refused here rather than left for pi to reject mid-turn.
    """
    if harness is CLAUDE:
        # Claude always carries its deterministic id: --session-id creates it on
        # turn 1, --resume continues that exact session on later turns.
        argv = [
            "claude",
            "-p",
            prompt,
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-partial-messages",
            "--resume" if resume else "--session-id",
            session_key,
            "--append-system-prompt",
            system_prompt,
            "--dangerously-skip-permissions",
        ]
        if disallowed_tools:
            argv += ["--disallowedTools", ",".join(disallowed_tools)]
        return _guard_argv_size(harness, argv)

    if harness is CODEX:
        # Codex mints its own thread id and has no persistent system-prompt
        # flag; prepend the prompt and resume only with a captured id.
        full = f"{system_prompt}\n\n{prompt}"
        base = ["codex", "exec"]
        if resume and session_key:
            base += ["resume", session_key]
        return _guard_argv_size(
            harness,
            [
                *base,
                full,
                "--json",
                "--skip-git-repo-check",
                "--dangerously-bypass-approvals-and-sandbox",
            ],
        )

    if harness is OPENCODE:
        full = f"{system_prompt}\n\n{prompt}"
        argv = [
            "opencode",
            "run",
            full,
            "-m",
            f"{harness.provider.id}/{harness.default_model}",
            "--format",
            "json",
            "--dangerously-skip-permissions",
        ]
        if resume and session_key:
            argv += ["-s", session_key]
        return _guard_argv_size(harness, argv)

    if harness is PI:
        # One-shot headless turn against the user's local endpoint. The model
        # is endpoint-specific, so there is no default — fail loud instead.
        if not model:
            raise ValueError("pi requires a model: the local endpoint's model id")
        argv = [
            "pi",
            "--mode",
            "json",
            "--model",
            f"local/{model}",
            "-p",
            prompt,
            "--append-system-prompt",
            system_prompt,
            "--no-extensions",
        ]
        if thinking not in model_provider.THINKING_LEVELS:
            raise ValueError(
                f"pi requires a thinking level: {thinking!r} is not one of "
                + ", ".join(model_provider.THINKING_LEVELS)
            )
        # The level is always named, `off` included (STAS-551 measurement: pi's
        # no-flag default with a declared reasoning capability is thinking ON, and
        # `--thinking off` is what sends enable_thinking false). It rides on the
        # command line, never in the model id: an Ollama-style id is allowed to
        # contain colons, and pi reads its provider config as JSON, so a suffix there
        # would either become part of the model name or kill the file.
        argv += ["--thinking", thinking]
        if resume and session_key:
            argv += ["--session", session_key]
        return _guard_argv_size(harness, argv)

    raise ValueError(f"unhandled harness: {harness.id}")


def map_line(harness: Harness, line: str, state: TurnState) -> list[dict]:
    """One transcript stdout line → zero or more contract events."""
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        # Sprites merges stderr into stdout, so CLI warnings land here. Keep
        # them for exit-code diagnostics, and still catch the resume-missing
        # signal so we can reseed.
        state.unparsed.append(line.strip())
        if RESUME_MISSING_RE.search(line):
            state.resume_missing = True
        return []

    if harness is CLAUDE:
        return _map_claude(obj, state)
    if harness is CODEX:
        return _map_codex(obj, state)
    if harness is OPENCODE:
        return _map_opencode(obj, state)
    if harness is PI:
        return _map_pi(obj, state)
    return []


# --- Claude Code (stream-json) ---------------------------------------------


def _map_claude(obj: dict, state: TurnState) -> list[dict]:
    kind = obj.get("type")
    if kind == "stream_event":
        event = obj.get("event") or {}
        if event.get("type") == "content_block_delta":
            delta = event.get("delta") or {}
            if delta.get("type") == "text_delta" and delta.get("text"):
                return [{"type": "text", "delta": delta["text"]}]
        return []
    if kind == "assistant":
        events = []
        for block in (obj.get("message") or {}).get("content") or []:
            if block.get("type") == "tool_use":
                state.tool_names[block["id"]] = block["name"]
                events.append(
                    {
                        "type": "tool",
                        "id": block["id"],
                        "name": block["name"],
                        "args": block.get("input") or {},
                    }
                )
        return events
    if kind == "user":
        events = []
        for block in (obj.get("message") or {}).get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                tool_id = block.get("tool_use_id") or ""
                events.append(
                    {
                        "type": "tool_result",
                        "id": tool_id,
                        "name": state.tool_names.get(tool_id, ""),
                        "ok": not block.get("is_error", False),
                    }
                )
        return events
    if kind == "result":
        # subtype "success" can still carry is_error (e.g. a rejected key).
        if obj.get("subtype") == "success" and not obj.get("is_error"):
            state.result_text = (obj.get("result") or "").strip()
        else:
            state.error = str(obj.get("result") or obj.get("subtype") or "unknown error")
        return []
    return []


# --- Codex (--json) --------------------------------------------------------


def _map_codex(obj: dict, state: TurnState) -> list[dict]:
    kind = obj.get("type")
    if kind == "thread.started":
        state.native_id = obj.get("thread_id")
        return []
    if kind == "item.completed":
        item = obj.get("item") or {}
        itype = item.get("type")
        if itype in ("assistant_message", "message") and item.get("text"):
            state.result_text = item["text"].strip()
            return [{"type": "text", "delta": item["text"]}]
        if itype == "command_execution" and item.get("command"):
            tool_id = item.get("id") or item["command"]
            return [
                {
                    "type": "tool",
                    "id": tool_id,
                    "name": "Bash",
                    "args": {"command": item["command"]},
                },
                {
                    "type": "tool_result",
                    "id": tool_id,
                    "name": "Bash",
                    "ok": item.get("exit_code", 0) == 0,
                },
            ]
        return []
    if kind == "error":
        state.error = str(obj.get("message") or f"codex error: {json.dumps(obj)[:400]}")
        return []
    return []


# --- opencode (--format json) ----------------------------------------------


def _map_opencode(obj: dict, state: TurnState) -> list[dict]:
    native = obj.get("sessionID") or (obj.get("part") or {}).get("sessionID")
    if native:
        state.native_id = native
    part = obj.get("part") or obj
    ptype = part.get("type")
    if ptype == "text" and part.get("text"):
        state.result_text = part["text"].strip()
        return [{"type": "text", "delta": part["text"]}]
    if ptype == "tool":
        st = part.get("state") or {}
        tool_id = part.get("id") or part.get("tool") or ""
        name = part.get("tool") or "tool"
        events = [{"type": "tool", "id": tool_id, "name": name, "args": st.get("input") or {}}]
        if st.get("status") in ("completed", "error"):
            events.append(
                {
                    "type": "tool_result",
                    "id": tool_id,
                    "name": name,
                    "ok": st.get("status") == "completed",
                }
            )
        return events
    if ptype == "error":
        # When the CLI omits `message`, the raw event is the only diagnostic —
        # dropping it once left four days of failures logged as the literal
        # string "opencode error".
        state.error = str(part.get("message") or f"opencode error: {json.dumps(obj)[:400]}")
        return []
    return []


# --- pi (--mode json) -------------------------------------------------------


_PI_NO_ANSWER = "pi produced no answer content"


def _pi_text(message: dict, block_type: str) -> str:
    """pi's content blocks carry their payload under the block type's own name:
    type 'text' is the answer, type 'thinking' is the model's reasoning."""
    return "".join(
        str(block.get(block_type) or "")
        for block in message.get("content") or []
        if isinstance(block, dict) and block.get("type") == block_type
    )


def _pi_has_tool_call(message: dict) -> bool:
    return any(
        isinstance(block, dict) and block.get("type") == "toolCall"
        for block in message.get("content") or []
    )


def _pi_endpoint_error(message: dict) -> str:
    return str(message.get("errorMessage") or "local model error")


def _pi_no_answer_cause(message: dict) -> str:
    """Why a terminal assistant turn carries neither answer text nor a tool call.

    pi exits 0 on all of these, so this string is the only cause the operator
    will ever read. Two shapes were measured on the founder's endpoint
    (STAS-409). A length stop whose reasoning tokens equal the whole output is
    thinking taking the turn's output, and the counts are the ceiling that was
    reached — 2887 and 1 in the island log, never the 8192 we send as
    max_completion_tokens, which is why the sentence names counts and no limit.
    An empty turn at finish=stop is the other shape and is not a budget: it
    measured 1/10 calls with no flags, 1/10 with reasoning_effort=low and 2/10
    with reasoning at zero bytes, so claiming exhaustion there misdiagnoses.
    Where the event shows no budget evidence at all, report what was observed;
    pi's own endpoint error still names a plain transport failure.
    """
    thinking = _pi_text(message, "thinking").strip()
    stop = str(message.get("stopReason") or "none")
    finish = str(message.get("rawStopReason") or "none")
    usage = message.get("usage") or {}
    output = usage.get("output") or 0
    reasoning = usage.get("reasoning") or 0
    counts = f"output={output}, reasoning={reasoning}"
    truncated = stop == "length" or finish == "length"
    if truncated and reasoning and reasoning >= output:
        return (
            f"{_PI_NO_ANSWER}: reasoning consumed every output token "
            f"(finish_reason={finish}, {counts})"
        )
    if truncated:
        return (
            f"{_PI_NO_ANSWER}: output stopped at its ceiling with no answer "
            f"(finish_reason={finish}, {counts})"
        )
    if thinking:
        return (
            f"{_PI_NO_ANSWER}: reasoning but no answer at turn end "
            f"(stopReason={stop}, finish_reason={finish}, {counts})"
        )
    if message.get("errorMessage"):
        return _pi_endpoint_error(message)
    return f"{_PI_NO_ANSWER} (stopReason={stop}, finish_reason={finish}, {counts})"


def _map_pi(obj: dict, state: TurnState) -> list[dict]:
    kind = obj.get("type")
    if kind == "session":
        # The first line of every turn; the id is stable across resume, so it
        # is the resume key for all later turns.
        state.native_id = obj.get("id") or state.native_id
        return []
    if kind == "message_update":
        event = obj.get("assistantMessageEvent") or {}
        if event.get("type") == "text_delta" and event.get("delta"):
            return [{"type": "text", "delta": event["delta"]}]
        return []
    if kind == "tool_execution_start":
        return [
            {
                "type": "tool",
                "id": obj.get("toolCallId") or "",
                "name": obj.get("toolName") or "",
                "args": obj.get("args") or {},
            }
        ]
    if kind == "tool_execution_end":
        return [
            {
                "type": "tool_result",
                "id": obj.get("toolCallId") or "",
                "name": obj.get("toolName") or "",
                "ok": not obj.get("isError", False),
                "output": str(obj.get("result")),
            }
        ]
    if kind == "message_end":
        message = obj.get("message") or {}
        if message.get("role") != "assistant":
            return []
        text = _pi_text(message, "text")
        if not text.strip() and not _pi_has_tool_call(message):
            # A terminal assistant turn that answered nothing and called no tool
            # did nothing, and pi still exits 0 — naming it here is the only way
            # the turn stops looking like a success.
            state.error = _pi_no_answer_cause(message)
            return []
        if message.get("stopReason") == "error":
            # pi exits 0 on a dead endpoint after its own retries; this (and
            # auto_retry_end below) is the error path — never the exit code.
            state.error = _pi_endpoint_error(message)
            return []
        if text.strip():
            state.result_text = text.strip()
        return []
    if kind == "auto_retry_end":
        if not obj.get("success", True) and state.error is None:
            # The retry summary only carries pi's own transport word for the
            # attempt that failed. The message_end of that attempt already
            # named the cause from its content and usage, and pi repeats the
            # same failure once per attempt — the first named cause wins.
            state.error = str(obj.get("finalError") or "local model endpoint retries exhausted")
        return []
    return []
