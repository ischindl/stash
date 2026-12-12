"""Model providers and the env var each harness CLI reads its key from.

Which provider/harness/credential a given user's turn runs on is decided in
agent_auth.resolve (bring-your-own key/OAuth, else the managed OpenRouter
agent on Pro). This module is just the provider vocabulary those decisions use.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Provider:
    id: str
    env_var: str  # what the harness CLI reads the key from


ANTHROPIC = Provider("anthropic", "ANTHROPIC_API_KEY")
OPENAI = Provider("openai", "OPENAI_API_KEY")
OPENROUTER = Provider("openrouter", "OPENROUTER_API_KEY")
GEMINI = Provider("gemini", "GEMINI_API_KEY")
# The user's own OpenAI-compatible endpoint (Ollama, vLLM, ...), reached by
# the pi harness through a base URL stored as a credential — the key, when
# set, rides in STASH_LOCAL_KEY which pi's models.json $STASH_LOCAL_KEY
# interpolation reads.
LOCAL = Provider("local", "STASH_LOCAL_KEY")

# The reasoning levels a local endpoint can be set to. This is exactly the set
# `pi` 1.5.2 accepts for `--thinking` (its `VALID_THINKING_LEVELS`), measured
# from the installed bundle rather than invented here: a level outside it would
# be rejected by the harness at turn time, one session too late to be useful.
#
# `off` is what a fresh endpoint gets and what every endpoint had before this
# setting existed. It is not a claim that the endpoint will not reason — it is
# "ask for nothing", which is what Stash shipped before: no `--thinking` flag and
# no thinking field on the request. What each endpoint does unasked is its own
# chat template's decision (measured: a vLLM box reasoned 2048 tokens with the
# level at `off`).
THINKING_OFF = "off"
THINKING_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")

# The thinking FORMAT of a local endpoint: which wire knob this box's owner says stops
# it thinking. This is a stored fact about the box, stated by its owner at connect and
# correctable per row afterwards - never detected from a probe and never defaulted.
#
# `none` is NOT an absence, not a default and not a fallback: it is the owner's
# assertion that this box exposes no knob this product can drive. A `none` box keeps
# exactly the bytes it gets today, key for key. `qwen` is the first and only format
# whose off-switch this product can drive, and it exists for one measured reason
# (intake A/B on the founder's Qwen3/vLLM box, re-measured 2026-12-12 in STAS-551:
# same decode speed ~30-40 tok/s, but with the box uncontrolled the whole 600-token
# output budget went to reasoning with zero useful tokens, while
# chat_template_kwargs {enable_thinking: false} returned reasoning_tokens 0 and 277-326
# useful tokens).
#
# The enum value names the box family, not pi's field spelling: pi's own internal
# choice of field names is pi's business and is not the source of truth here. The
# stored key decides only whether we declare the capability at all, and which pi
# compat spelling the renderer writes - measured 2026-12-12 against the pinned pi
# 1.5.2 build and the founder box: vLLM IGNORES a top-level `enable_thinking` (the
# `qwen` spelling, reasoning_tokens 33 vs 0) and honors
# `chat_template_kwargs {enable_thinking: false, preserve_thinking: true}` (the
# `qwen-chat-template` spelling, reasoning_tokens 0 twice).
THINKING_FORMAT_NONE = "none"
THINKING_FORMAT_QWEN = "qwen"
THINKING_FORMATS = (THINKING_FORMAT_NONE, THINKING_FORMAT_QWEN)

# The compat.thinkingFormat value the pi provider doc carries for format `qwen`:
# the spelling of the pinned pi 1.5.2 bundle whose wire shape is
# chat_template_kwargs - the only shape measured to zero the reasoning on the
# founder's vLLM box (see the measured note above).
PI_QWEN_COMPAT_THINKING_FORMAT = "qwen-chat-template"
