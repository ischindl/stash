"""Centralised settings loaded from environment variables.

All configuration that the backend touches must be declared here.
Defaults are chosen for local development with ./start.sh.
"""

import os
from pathlib import Path
from urllib.parse import urlparse, urlsplit

from cryptography.fernet import Fernet
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")

MIN_ADMIN_SECRET_LENGTH = 32


def parse_https_origin(name: str, value: str) -> str:
    parsed = urlparse(value)
    has_path = parsed.path not in ("", "/")
    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or has_path
        or parsed.params
        or parsed.query
        or parsed.fragment
    ):
        raise RuntimeError(f"{name} must be an HTTPS origin without path, query, or fragment")
    return value.rstrip("/")


def parse_https_url(name: str, value: str) -> str:
    parsed = urlparse(value)
    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or parsed.params
        or parsed.query
        or parsed.fragment
    ):
        raise RuntimeError(f"{name} must be an HTTPS URL without params, query, or fragment")
    return value


def parse_public_url(raw: str, managed_auth_enabled: bool) -> str:
    if managed_auth_enabled:
        return parse_https_origin("PUBLIC_URL", raw)
    return raw


def parse_cors_origins(raw: str, managed_auth_enabled: bool = False) -> list[str]:
    origins = [origin.strip() for origin in raw.split(",") if origin.strip()]
    if "*" in origins:
        raise RuntimeError("CORS_ORIGINS cannot include '*' when credentialed CORS is enabled")
    if managed_auth_enabled:
        return [parse_https_origin("CORS_ORIGINS", origin) for origin in origins]
    return origins


def parse_optional_secret(name: str, min_length: int = MIN_ADMIN_SECRET_LENGTH) -> str | None:
    value = os.getenv(name)
    if not value:
        return None
    if len(value) < min_length:
        raise RuntimeError(f"{name} must be at least {min_length} characters")
    return value


def parse_agent_exec_mode() -> str:
    value = os.getenv("AGENT_EXEC_MODE", "local")
    if value not in ("sprites", "local"):
        raise RuntimeError("AGENT_EXEC_MODE must be 'sprites' or 'local'")
    return value


def parse_local_stash_api_url() -> str | None:
    """The address a locally exec'd turn calls our own API at, or None.

    No default: `localhost` is the backend only when the turn and the API share
    one machine, so an address invented at import time is how a worker container
    ends up dialing itself — it reads its own feed, spends a turn and writes
    nothing, and its row cannot tell that from an idle lane. Absence is answered
    by the only reader, `sprite_service.local_agent_env`, which refuses the turn
    naming this setting rather than handing out an address it never checked.
    """
    return os.getenv("LOCAL_STASH_API_URL")


def parse_local_output_ceiling_tokens() -> int:
    """The output ceiling a local-endpoint turn may spend (STAS-570).

    A zero or negative ceiling would silently break every turn, so a bad
    deployment value is refused at import, like every other parse_* validator
    in this file.
    """
    raw = os.getenv("LOCAL_OUTPUT_CEILING_TOKENS", "8192")
    try:
        value = int(raw)
    except ValueError:
        raise RuntimeError("LOCAL_OUTPUT_CEILING_TOKENS must be a whole number of tokens")
    if value <= 0:
        raise RuntimeError("LOCAL_OUTPUT_CEILING_TOKENS must be a positive whole number of tokens")
    return value


def parse_required_when_enabled(name: str, enabled: bool, enabled_name: str) -> str | None:
    value = os.getenv(name)
    if not enabled:
        return value or None
    if not value:
        raise RuntimeError(f"{name} must be set when {enabled_name}=true")
    return value


def parse_integration_encryption_key(enabled: bool) -> str | None:
    raw = os.getenv("INTEGRATIONS_ENCRYPTION_KEY")
    if not raw:
        if enabled:
            raise RuntimeError("INTEGRATIONS_ENCRYPTION_KEY must be set when AUTH0_ENABLED=true")
        return None

    keys = [key.strip() for key in raw.split(",") if key.strip()]
    if not keys:
        if enabled:
            raise RuntimeError("INTEGRATIONS_ENCRYPTION_KEY must be set when AUTH0_ENABLED=true")
        return None

    try:
        for key in keys:
            Fernet(key.encode())
    except ValueError:
        raise RuntimeError("INTEGRATIONS_ENCRYPTION_KEY must be one or more valid Fernet keys")

    return ",".join(keys)


def parse_auth0_domain(enabled: bool) -> str | None:
    value = parse_required_when_enabled("AUTH0_DOMAIN", enabled, "AUTH0_ENABLED")
    if not value or not enabled:
        return value
    if "://" in value or "/" in value or any(ch.isspace() for ch in value):
        raise RuntimeError("AUTH0_DOMAIN must be a hostname without scheme, path, or spaces")
    return value


def parse_s3_setting(name: str, managed_auth_enabled: bool) -> str | None:
    value = os.getenv(name)
    if managed_auth_enabled and not value:
        raise RuntimeError(f"{name} must be set when AUTH0_ENABLED=true")
    return value or None


def parse_s3_endpoint(managed_auth_enabled: bool) -> str | None:
    endpoint = parse_s3_setting("S3_ENDPOINT", managed_auth_enabled)
    if managed_auth_enabled and endpoint:
        return parse_https_origin("S3_ENDPOINT", endpoint)
    return endpoint


def parse_oauth_redirect_uri(name: str, managed_auth_enabled: bool) -> str | None:
    value = os.getenv(name)
    if not value:
        return None
    if managed_auth_enabled:
        return parse_https_url(name, value)
    return value


def parse_scoped_model_endpoint() -> str | None:
    """The box this deployment answers cross-account curator lanes on.

    Unset is a mode, not an error: with no value those lanes resolve the deployment's
    provider exactly as they do today. A value must name a server, so a string with no
    scheme or no host is refused at import.
    """
    raw = (os.getenv("SCOPED_MODEL_ENDPOINT") or "").strip()
    if not raw:
        return None
    if urlsplit(raw).scheme not in ("http", "https") or not urlsplit(raw).netloc:
        raise RuntimeError(
            "SCOPED_MODEL_ENDPOINT must be an http or https URL with a host, naming the "
            "same base URL you would connect in Settings (e.g. http://192.168.12.40:8000/v1)"
        )
    return raw


def parse_scoped_model_value(name: str, endpoint: str | None, *, required: bool) -> str | None:
    """One companion of `SCOPED_MODEL_ENDPOINT`, refused when it names nothing to attach to."""
    value = (os.getenv(name) or "").strip() or None
    if endpoint is None:
        if value is not None:
            raise RuntimeError(f"{name} is set but SCOPED_MODEL_ENDPOINT is not")
        return None
    if required and value is None:
        raise RuntimeError(f"{name} must be set when SCOPED_MODEL_ENDPOINT is set")
    return value


class Settings:
    # --- Server ---
    PORT: int = int(os.getenv("PORT", "3456"))

    # --- Auth0 (managed deployment only) ---
    # When AUTH0_ENABLED=true, password login/register is disabled and the
    # managed auth0 router is mounted at /api/v1/auth0/. Requires the
    # managed/ directory to be present in the deployment.
    AUTH0_ENABLED: bool = os.getenv("AUTH0_ENABLED", "false").lower() == "true"

    # --- Database ---
    DATABASE_URL: str = os.getenv("DATABASE_URL", "postgresql://stash:stash@localhost:5432/stash")
    DB_POOL_MIN: int = int(os.getenv("DB_POOL_MIN", "2"))
    DB_POOL_MAX: int = int(os.getenv("DB_POOL_MAX", "20"))

    # --- URLs & CORS ---
    PUBLIC_URL: str = parse_public_url(
        os.getenv("PUBLIC_URL", "http://localhost:3457"), AUTH0_ENABLED
    )
    CORS_ORIGINS: list[str] = parse_cors_origins(
        os.getenv(
            "CORS_ORIGINS", "http://localhost:3457,http://localhost:3456,http://localhost:3000"
        ),
        AUTH0_ENABLED,
    )

    # --- Embeddings ---
    # Provider: "openai", "huggingface", "local", "none", or "auto" (default).
    # Auto-detect: OPENAI_API_KEY → openai, HF_TOKEN → huggingface, else → local.
    EMBEDDING_PROVIDER: str = os.getenv("EMBEDDING_PROVIDER", "auto")
    OPENAI_API_KEY: str | None = os.getenv("OPENAI_API_KEY")
    EMBEDDING_API_KEY: str | None = os.getenv("EMBEDDING_API_KEY") or os.getenv("OPENAI_API_KEY")
    HF_TOKEN: str | None = os.getenv("HF_TOKEN")
    EMBEDDING_MODEL: str | None = os.getenv("EMBEDDING_MODEL")
    EMBEDDING_DIMS: int = int(os.getenv("EMBEDDING_DIMS", "384"))

    # --- File storage (S3-compatible, e.g. Cloudflare R2) ---
    S3_ENDPOINT: str | None = parse_s3_endpoint(AUTH0_ENABLED)
    S3_BUCKET: str | None = parse_s3_setting("S3_BUCKET", AUTH0_ENABLED)
    S3_ACCESS_KEY: str | None = parse_s3_setting("S3_ACCESS_KEY", AUTH0_ENABLED)
    S3_SECRET_KEY: str | None = parse_s3_setting("S3_SECRET_KEY", AUTH0_ENABLED)
    S3_REGION: str = os.getenv("S3_REGION", "auto")

    AUTH0_DOMAIN: str | None = parse_auth0_domain(AUTH0_ENABLED)
    AUTH0_AUDIENCE: str | None = parse_required_when_enabled(
        "AUTH0_AUDIENCE", AUTH0_ENABLED, "AUTH0_ENABLED"
    )

    # --- Email (Postmark) ---
    POSTMARK_SERVER_TOKEN: str | None = os.getenv("POSTMARK_SERVER_TOKEN")

    # --- Ops alerts ---
    # The installed Slack bot must be a member of this operations channel.
    # Unset (either half) is a mode, not an error: this installation sends no
    # operational alerts — the worker says so once at startup and watchdogs
    # record their decisions without delivering. Configured-but-failed
    # delivery still raises; logs are not delivery.
    ALERT_SLACK_TEAM_ID: str | None = os.getenv("ALERT_SLACK_TEAM_ID")
    ALERT_SLACK_CHANNEL_ID: str | None = os.getenv("ALERT_SLACK_CHANNEL_ID")

    # --- Admin ---
    # Shared secret for /api/v1/admin/* endpoints. The www admin page sends
    # this in X-Admin-Token from server-side fetches; never exposed to the
    # browser. Leave unset to disable admin endpoints entirely.
    ADMIN_PASSWORD: str | None = parse_optional_secret("ADMIN_PASSWORD")

    # --- Security audit ---
    # Key for HMAC-redacting low-entropy identifiers (emails, client IPs) in
    # security_audit_events. Without the key, a log/DB reader cannot recover
    # the original value by hashing guesses offline. Required when managed.
    AUDIT_HASH_KEY: str = (
        parse_required_when_enabled("AUDIT_HASH_KEY", AUTH0_ENABLED, "AUTH0_ENABLED")
        or "stash-local-dev-audit-hash-key"
    )

    # --- Background tasks (Celery + Redis) ---
    REDIS_URL: str = os.getenv("REDIS_URL", "redis://localhost:6379/0")

    # --- Linear ---
    # Issue enrichment reads Linear with each connected user's OAuth token (see
    # backend/integrations/linear/). LINEAR_API_URL is the GraphQL endpoint.
    LINEAR_API_URL: str = os.getenv("LINEAR_API_URL", "https://api.linear.app/graphql")
    LINEAR_OAUTH_CLIENT_ID: str | None = os.getenv("LINEAR_OAUTH_CLIENT_ID")
    LINEAR_OAUTH_CLIENT_SECRET: str | None = os.getenv("LINEAR_OAUTH_CLIENT_SECRET")
    LINEAR_OAUTH_REDIRECT_URI: str | None = parse_oauth_redirect_uri(
        "LINEAR_OAUTH_REDIRECT_URI", AUTH0_ENABLED
    )
    # Verifies inbound Linear webhook signatures (Linear-Signature header).
    LINEAR_WEBHOOK_SECRET: str | None = os.getenv("LINEAR_WEBHOOK_SECRET")

    # --- Integrations (OAuth + per-user token storage) ---
    # Comma-separated Fernet keyring for encrypting access/refresh tokens at
    # rest. The first key encrypts new values; later keys decrypt during
    # rotation.
    # Generate with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    INTEGRATIONS_ENCRYPTION_KEY: str | None = parse_integration_encryption_key(AUTH0_ENABLED)

    GOOGLE_OAUTH_CLIENT_ID: str | None = os.getenv("GOOGLE_OAUTH_CLIENT_ID")
    GOOGLE_OAUTH_CLIENT_SECRET: str | None = os.getenv("GOOGLE_OAUTH_CLIENT_SECRET")
    GOOGLE_OAUTH_REDIRECT_URI: str | None = parse_oauth_redirect_uri(
        "GOOGLE_OAUTH_REDIRECT_URI", AUTH0_ENABLED
    )

    GMAIL_OAUTH_CLIENT_ID: str | None = os.getenv("GMAIL_OAUTH_CLIENT_ID")
    GMAIL_OAUTH_CLIENT_SECRET: str | None = os.getenv("GMAIL_OAUTH_CLIENT_SECRET")
    GMAIL_OAUTH_REDIRECT_URI: str | None = parse_oauth_redirect_uri(
        "GMAIL_OAUTH_REDIRECT_URI", AUTH0_ENABLED
    )

    GITHUB_OAUTH_CLIENT_ID: str | None = os.getenv("GITHUB_OAUTH_CLIENT_ID")
    GITHUB_OAUTH_CLIENT_SECRET: str | None = os.getenv("GITHUB_OAUTH_CLIENT_SECRET")
    GITHUB_OAUTH_REDIRECT_URI: str | None = parse_oauth_redirect_uri(
        "GITHUB_OAUTH_REDIRECT_URI", AUTH0_ENABLED
    )

    NOTION_OAUTH_CLIENT_ID: str | None = os.getenv("NOTION_OAUTH_CLIENT_ID")
    NOTION_OAUTH_CLIENT_SECRET: str | None = os.getenv("NOTION_OAUTH_CLIENT_SECRET")
    NOTION_OAUTH_REDIRECT_URI: str | None = parse_oauth_redirect_uri(
        "NOTION_OAUTH_REDIRECT_URI", AUTH0_ENABLED
    )

    JIRA_OAUTH_CLIENT_ID: str | None = os.getenv("JIRA_OAUTH_CLIENT_ID")
    JIRA_OAUTH_CLIENT_SECRET: str | None = os.getenv("JIRA_OAUTH_CLIENT_SECRET")
    JIRA_OAUTH_REDIRECT_URI: str | None = parse_oauth_redirect_uri(
        "JIRA_OAUTH_REDIRECT_URI", AUTH0_ENABLED
    )

    ASANA_OAUTH_CLIENT_ID: str | None = os.getenv("ASANA_OAUTH_CLIENT_ID")
    ASANA_OAUTH_CLIENT_SECRET: str | None = os.getenv("ASANA_OAUTH_CLIENT_SECRET")
    ASANA_OAUTH_REDIRECT_URI: str | None = parse_oauth_redirect_uri(
        "ASANA_OAUTH_REDIRECT_URI", AUTH0_ENABLED
    )

    GONG_OAUTH_CLIENT_ID: str | None = os.getenv("GONG_OAUTH_CLIENT_ID")
    GONG_OAUTH_CLIENT_SECRET: str | None = os.getenv("GONG_OAUTH_CLIENT_SECRET")
    GONG_OAUTH_REDIRECT_URI: str | None = parse_oauth_redirect_uri(
        "GONG_OAUTH_REDIRECT_URI", AUTH0_ENABLED
    )

    SLACK_OAUTH_CLIENT_ID: str | None = os.getenv("SLACK_OAUTH_CLIENT_ID")
    SLACK_OAUTH_CLIENT_SECRET: str | None = os.getenv("SLACK_OAUTH_CLIENT_SECRET")
    SLACK_OAUTH_REDIRECT_URI: str | None = parse_oauth_redirect_uri(
        "SLACK_OAUTH_REDIRECT_URI", AUTH0_ENABLED
    )
    # Verifies inbound Events API webhook signatures (X-Slack-Signature).
    SLACK_SIGNING_SECRET: str | None = os.getenv("SLACK_SIGNING_SECRET")

    # --- Telegram agent (single platform bot; talk-to-Stash over Telegram) ---
    TELEGRAM_BOT_TOKEN: str | None = os.getenv("TELEGRAM_BOT_TOKEN")
    TELEGRAM_BOT_USERNAME: str | None = os.getenv("TELEGRAM_BOT_USERNAME")
    # Echoed back in X-Telegram-Bot-Api-Secret-Token; verifies inbound webhooks.
    TELEGRAM_WEBHOOK_SECRET: str | None = os.getenv("TELEGRAM_WEBHOOK_SECRET")

    # Granola connects through its official MCP server over OAuth 2.0 with
    # Dynamic Client Registration + PKCE — no pre-shared client_id/secret. We
    # only need the MCP endpoint and the backend callback URL we register as the
    # redirect_uri (must be publicly reachable so Granola can redirect back).
    GRANOLA_MCP_URL: str = os.getenv("GRANOLA_MCP_URL", "https://mcp.granola.ai/mcp")
    GRANOLA_OAUTH_REDIRECT_URI: str | None = parse_oauth_redirect_uri(
        "GRANOLA_OAUTH_REDIRECT_URI", AUTH0_ENABLED
    )

    # Google Drive Picker requires TWO things distinct from the OAuth
    # client: a browser API key (`PICKER_API_KEY`) and the GCP project
    # number (`PICKER_APP_ID`). Both are visible in the Google Cloud
    # Console — the project number is the numeric id shown on the
    # project dashboard. The OAuth client_id is NOT the same thing.
    GOOGLE_PICKER_API_KEY: str | None = os.getenv("GOOGLE_PICKER_API_KEY")
    GOOGLE_PICKER_APP_ID: str | None = os.getenv("GOOGLE_PICKER_APP_ID")

    # --- Billing (Stripe, managed deployment only) ---
    # Leave STRIPE_SECRET_KEY unset to disable billing entirely (self-host
    # default): billing endpoints 404 and the source pay gate is not enforced.
    STRIPE_SECRET_KEY: str | None = os.getenv("STRIPE_SECRET_KEY")
    STRIPE_WEBHOOK_SECRET: str | None = os.getenv("STRIPE_WEBHOOK_SECRET")
    # The recurring Pro prices (price_...): $20/month and $200/year.
    STRIPE_MONTHLY_PRICE_ID: str | None = os.getenv("STRIPE_MONTHLY_PRICE_ID")
    STRIPE_ANNUAL_PRICE_ID: str | None = os.getenv("STRIPE_ANNUAL_PRICE_ID")
    # Internal team domains get Pro for free. Set to "false" to make internal
    # accounts hit the real pay gate — useful for testing the paywall.
    INTERNAL_DOMAINS_FREE_PRO: bool = (
        os.getenv("INTERNAL_DOMAINS_FREE_PRO", "true").lower() == "true"
    )
    # Comma-separated domains granted free Pro (and internal analytics
    # classification). Self-hosters point this at their own domain.
    INTERNAL_EMAIL_DOMAINS: str = os.getenv(
        "INTERNAL_EMAIL_DOMAINS", "ferganalabs.com,joinstash.ai"
    )
    # Comma-separated email domains that keep the Tools + Chat surface (the
    # rail entry and the /agents chat). Default keeps only the deployments
    # that still depend on it; self-hosters add their own domain here.
    TOOLS_AND_CHAT_DOMAINS: str = os.getenv("TOOLS_AND_CHAT_DOMAINS", "heaviai.com,ferganalabs.com")

    # ScrapeCreators (public social-content scraping, product-level key —
    # fetches YouTube transcripts for URL clips; users never bring their own).
    SCRAPECREATORS_API_KEY: str | None = os.getenv("SCRAPECREATORS_API_KEY")

    # twitterapi.io (public X/Twitter read API, product-level key) fetches the
    # tweet and its thread for URL clips of x.com status pages.
    TWITTERAPI_IO_KEY: str | None = os.getenv("TWITTERAPI_IO_KEY")

    # --- LLM (Anthropic) ---
    ANTHROPIC_API_KEY: str | None = os.getenv("ANTHROPIC_API_KEY")
    ANTHROPIC_MODEL: str = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-6")
    ANTHROPIC_FAST_MODEL: str = os.getenv("ANTHROPIC_FAST_MODEL", "claude-haiku-4-5")

    # --- LLM (the box cross-account curator lanes must dial) ---
    # An account's default model endpoint may not answer for content that crosses
    # accounts, so the operator names the box that does. Absence is a mode: with no
    # value those lanes keep the provider they resolve today (hosted prod sets none).
    # The base URL carries its version path, exactly like a URL connected in Settings:
    # `llm.local_route` appends `/chat/completions` and the probe appends `/models`.
    SCOPED_MODEL_ENDPOINT: str | None = parse_scoped_model_endpoint()
    # Required with the endpoint: which model on it is a property of that server, and a
    # default here would be an invented number arriving as a request it cannot serve.
    SCOPED_MODEL_ID: str | None = parse_scoped_model_value(
        "SCOPED_MODEL_ID", SCOPED_MODEL_ENDPOINT, required=True
    )
    # Optional: a keyless box is a box. Nothing is substituted when it is absent.
    SCOPED_MODEL_API_KEY: str | None = parse_scoped_model_value(
        "SCOPED_MODEL_API_KEY", SCOPED_MODEL_ENDPOINT, required=False
    )

    # --- LLM (Gemini) — PDF vision transcription (services/pdf_ocr.py) ---
    GEMINI_API_KEY: str | None = os.getenv("GEMINI_API_KEY")
    GEMINI_EXTRACTION_MODEL: str = os.getenv("GEMINI_EXTRACTION_MODEL", "gemini-3-flash-preview")

    # --- Managed model keys (server-owned, for the cloud agent on paid tiers) ---
    # Each harness's default provider reads its key from here. A run on a paid
    # account is billed to us via these keys; free accounts are gated (until
    # bring-your-own-key ships). OpenRouter is the one-key-many-models option.
    OPENROUTER_API_KEY: str | None = os.getenv("OPENROUTER_API_KEY")
    MANAGED_GEMINI_API_KEY: str | None = os.getenv("MANAGED_GEMINI_API_KEY")

    # Free accounts get this many scheduled sleep-time curator runs per
    # calendar month; the enterprise plan is unlimited.
    FREE_CURATOR_RUNS_PER_MONTH: int = int(os.getenv("FREE_CURATOR_RUNS_PER_MONTH", "10"))
    # Where enterprise-intent signups are sent as sales leads.
    SALES_NOTIFY_EMAIL: str = os.getenv("SALES_NOTIFY_EMAIL", "henry@ferganalabs.com")

    # --- Cloud agent (per-user sprite VM) ---
    # "sprites" runs each user's agent on their Fly Sprite; "local" execs on
    # this machine's own claude install (dev mode — no Sprites credentials).
    AGENT_EXEC_MODE: str = parse_agent_exec_mode()
    SPRITES_TOKEN: str | None = parse_required_when_enabled(
        "SPRITES_TOKEN", AGENT_EXEC_MODE == "sprites", "AGENT_EXEC_MODE=sprites"
    )
    SPRITES_API_URL: str = os.getenv("SPRITES_API_URL", "https://api.sprites.dev")
    # What the sprite's stash CLI calls back to; must be reachable from Fly.
    SPRITES_STASH_API_URL: str | None = parse_required_when_enabled(
        "SPRITES_STASH_API_URL", AGENT_EXEC_MODE == "sprites", "AGENT_EXEC_MODE=sprites"
    )
    # What the `stash` CLI inside a locally exec'd agent turn calls back to.
    # No default by design; `parse_local_stash_api_url` says why.
    LOCAL_STASH_API_URL: str | None = parse_local_stash_api_url()
    AGENT_TURN_TIMEOUT_SECONDS: int = int(os.getenv("AGENT_TURN_TIMEOUT_SECONDS", "600"))
    # STAS-570: the output ceiling a local-endpoint turn may spend, derived per turn as
    # min(this, stated window - ANSWER_ROOM_TOKENS) in agent_auth. The default keeps the
    # shipped 8192; raising it is per-deployment operator config (founder raised it
    # 2026-12-28 per STAS-569: the model burned the whole ceiling as reasoning before
    # emitting an answer).
    LOCAL_OUTPUT_CEILING_TOKENS: int = parse_local_output_ceiling_tokens()
    # How many of ONE curator's drain parts may hold a model turn at once, enforced
    # per endpoint identity rather than per process (STAS-461). Three is measured, not
    # guessed: on the founder box's 2026-11-15 rounds, N=3 served 13,5 tok/s with
    # walls of 107,3 / 108,7 / 113,5 s against 107,6 s alone — the largest fan-out
    # whose latency cost measured as nil. The N=6 round printed 52,8 tok/s, but every
    # wall there fell to 35-58 s, which says that box was freer while it ran: the
    # round is CONTAMINATED and cannot license a default of 6. The gauge counts the
    # live members of one Redis sorted set (`drain-turns:<endpoint identity>`), each
    # member scoring the epoch its claim ages out at, so the TTL scales with N by
    # construction (it is `REAP_STRIKE_AGE_SECONDS`, the same number the lane TTL and
    # the slot's `claim_expires_at` carry) and a full gauge declines a part with
    # `guard=endpoint_pressure` before any turn or credit is spent. Honest limit: the
    # bound counts drain part turns and compose turns on that endpoint, not every
    # turn the platform spends there, and `_MAX_CONCURRENT_SCOPES = 4` is a separate
    # pressure on the same box that this knob does not touch.
    CURATOR_DRAIN_MAX_CONCURRENT_TURNS: int = int(
        os.getenv("CURATOR_DRAIN_MAX_CONCURRENT_TURNS", "3")
    )
    # The GRANULARITY of one drain part, in hours — not a measurement of anything, and
    # not a per-part ETA: it is how wide a window of history one report summarises,
    # chosen so a part is several dispatches wide rather than one (24 on a corpus
    # whose densest day still takes 2-3 dispatches). The cost an operator choosing it
    # needs in seconds-of-wall, not turns: the founder backlog of 549 421 829
    # characters is about 140M tokens, and at an optimistic 50 tok/s aggregate that is
    # about 32 days of wall clock — serial, closer to the 162 days the measured single
    # rate implies. Fan-out is what turns that into days, not hours; a finer
    # granularity buys more parts to run at once and more report pages to compose.
    CURATOR_DRAIN_PART_HOURS: int = int(os.getenv("CURATOR_DRAIN_PART_HOURS", "24"))
    # The most characters one curator pass may be handed, however cheap its measured
    # rate is. Sizing arithmetic, measured (docs/curator-drain-measurement-2026-12-09.md):
    # at the founder box's worst local:internal rate 0.044 s/char a 1410 s wall affords
    # (1410 - 30) / 0.044 = 31,363 characters; at the 2026-12-09 measured price 0.0320 it
    # affords 43,125. So 8192 is the binding term, not the wall: 5.3x headroom. Per-lane
    # overrides live on agents.max_pass_input_chars; this setting is the deployment-wide
    # value that rows with no override of their own resolve to.
    CURATOR_MAX_PASS_INPUT_CHARS: int = int(os.getenv("CURATOR_MAX_PASS_INPUT_CHARS", "8192"))
    # STAS-560: the digest model's report rides verbatim into the write phase's argv
    # (prompts._digest_report). The digest prompt asks for "under 700 words" but nothing
    # enforces it, so the report is bounded here, at the single exit of run_digest_phase.
    # Measured healthy maximum on the founder stack 2026-12-16: 4845 bytes (drain part
    # page), 2587 bytes (personal digest session) — 8192 keeps every observed report
    # intact, and template (~7.9 KB) + extracts + persona stay far under MAX_ARG_STRLEN.
    # The ceiling is enforced in UTF-8 bytes: the kernel's limit counts bytes.
    CURATOR_MAX_EXTRACT_CHARS: int = int(os.getenv("CURATOR_MAX_EXTRACT_CHARS", "8192"))
    # STAS-560: the compose pass assembles every composable drain part report into one
    # argv element. Measured 2026-12-16: test_banks had 1571 composable parts whose
    # reports total 402205 bytes — the assembled message (~460 KB) overruns the kernel's
    # 131072-byte single-argument limit and exec dies with E2BIG. The ceiling bounds one
    # compose pass's folded extract set; the fold loop repeats until the composable
    # prefix is exhausted, pruning only what it folded. 98304 (96 KiB) leaves ~24 KB
    # headroom under 131072 for the render_curator_prompt template (measured 7887 B)
    # and the digest-report wrapper.
    CURATOR_MAX_COMPOSE_EXTRACT_BYTES: int = int(
        os.getenv("CURATOR_MAX_COMPOSE_EXTRACT_BYTES", "98304")
    )


settings = Settings()


def internal_email_domains() -> set[str]:
    """The parsed INTERNAL_EMAIL_DOMAINS list — one config source for the
    billing pro gate and the admin analytics internal filter."""
    return {d.strip().lower() for d in settings.INTERNAL_EMAIL_DOMAINS.split(",") if d.strip()}


def tools_and_chat_domains() -> set[str]:
    """The parsed TOOLS_AND_CHAT_DOMAINS list — /users/me turns it into the
    show_tools_and_chat flag the frontend rail and gates read."""
    return {d.strip().lower() for d in settings.TOOLS_AND_CHAT_DOMAINS.split(",") if d.strip()}
