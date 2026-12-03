"""An agent turn exec'd locally must be able to reach the API it curates through.

Two things have to hold in every local-exec deployment:

  - the image carries the CLI (a sprites box gets it from the seed; a
    containerized deployment has nothing seeding it), and
  - STASH_URL names an address the harness process can actually connect to.

The second is a shipped address rather than an invented one: `localhost` is the
backend only when the turn and the API share a machine, so a worker container
that dials `localhost` dials itself, reads its own feed, spends its turn and
writes nothing. Nothing in `backend/` supplies an address for that knob — the
handover refuses a turn whose address is absent or unreachable, and the shipped
compose file names the address in every lane that can exec a turn.
"""

import re
import socket
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

import pytest

from backend import config
from backend.config import settings
from backend.services import sprite_service

DOCKERFILE = Path(__file__).resolve().parents[1] / "Dockerfile"
CONFIG_SOURCE = Path(__file__).resolve().parents[1] / "config.py"
PROD_COMPOSE = Path(__file__).resolve().parents[2] / "docker-compose.prod.yml"

BACKEND_ADDRESS = "http://backend:3456"


def test_backend_image_ships_the_stash_cli():
    # Local exec mode runs the harness as a subprocess of THIS image; if the
    # CLI install step disappears, curator turns fail with "stash: command
    # not found" and only on containerized deployments.
    text = DOCKERFILE.read_text()
    assert "COPY cli/" in text
    assert "pip install --no-cache-dir ." in text


# --- AC2: the setting carries no address of its own -------------------------


def test_local_stash_api_url_has_no_default(monkeypatch):
    # An address invented at import time is how a worker ends up dialing
    # itself: it reads its own feed, spends a turn and writes nothing, and the
    # curator row looks merely idle. Absence is answered by the only reader
    # (`sprite_service.local_agent_env`), which refuses the turn naming the
    # setting, so the parse returns exactly what the environment names.
    monkeypatch.delenv("LOCAL_STASH_API_URL", raising=False)
    assert config.parse_local_stash_api_url() is None

    monkeypatch.setenv("LOCAL_STASH_API_URL", BACKEND_ADDRESS)
    assert config.parse_local_stash_api_url() == BACKEND_ADDRESS


def test_settings_declaration_names_no_address():
    # The parse rule is only half the contract: `Settings` is evaluated at import,
    # so a declaration that re-added `f"http://localhost:{PORT}"` beside a correct
    # helper would keep every runtime test green and put the defect straight back.
    # Read the shipped source the way the compose contract reads its file.
    declaration = [
        line
        for line in CONFIG_SOURCE.read_text().splitlines()
        if line.strip().startswith("LOCAL_STASH_API_URL: ")
    ]

    assert len(declaration) == 1, f"config.py must declare the knob exactly once, saw {declaration}"
    assert "parse_local_stash_api_url()" in declaration[0], (
        "the declaration must take the address from the parse helper, got:"
        f" {declaration[0].strip()}"
    )
    assert "localhost" not in declaration[0] and "os.getenv(" not in declaration[0], (
        f"the declaration must invent no address: {declaration[0].strip()}"
    )


class _KeyMint:
    """Stands in for the machine-key mint and counts how often it was reached.

    A refusal must happen BEFORE the key is minted: a key handed to a turn that
    can never reach the API is a credential written to the row for nothing.
    """

    def __init__(self):
        self.calls: list[str] = []

    async def create(self, user_id, *, name, key_type):
        self.calls.append(name)
        return "sk-test"


def _local_mode(monkeypatch, address: str | None, mint: _KeyMint) -> None:
    monkeypatch.setattr(settings, "AGENT_EXEC_MODE", "local")
    monkeypatch.setattr(settings, "LOCAL_STASH_API_URL", address)
    monkeypatch.setattr("backend.auth.create_api_key", mint.create)


def _refused_port_url() -> str:
    """A port that was bound and released, so connecting is refused outright."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return f"http://127.0.0.1:{port}"


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        status = 200 if self.path == "/health" else 404
        body = b'{"status":"ok"}' if status == 200 else b'{"detail":"Not Found"}'
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        """Silence the per-request stderr the default handler writes."""


class _LocalApi(ThreadingHTTPServer):
    """This API's own shape on a loopback port: /health answers, anything else 404s."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _HealthHandler)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


@pytest.fixture
def local_api() -> Iterator[Callable[[], _LocalApi]]:
    servers: list[_LocalApi] = []

    def start() -> _LocalApi:
        server = _LocalApi()
        servers.append(server)
        return server

    yield start

    for server in servers:
        server.shutdown()
        server.server_close()


async def test_turn_refuses_when_no_address_is_set(monkeypatch):
    mint = _KeyMint()
    _local_mode(monkeypatch, None, mint)

    with pytest.raises(RuntimeError, match="LOCAL_STASH_API_URL"):
        await sprite_service.local_agent_env(uuid4())

    assert mint.calls == [], "a turn that cannot reach the API must not mint a key"


async def test_turn_refuses_when_the_address_refuses_connection(monkeypatch):
    url = _refused_port_url()
    mint = _KeyMint()
    _local_mode(monkeypatch, url, mint)

    with pytest.raises(RuntimeError) as raised:
        await sprite_service.local_agent_env(uuid4())

    message = str(raised.value)
    assert "LOCAL_STASH_API_URL" in message
    assert url in message, "the message must name the address that was tried"
    assert mint.calls == [], "the probe must come before the key is minted"


async def test_turn_hands_the_url_when_the_api_answers(monkeypatch, local_api):
    api = local_api()
    mint = _KeyMint()
    _local_mode(monkeypatch, api.base_url, mint)

    env = await sprite_service.local_agent_env(uuid4())

    assert env == {"STASH_API_KEY": "sk-test", "STASH_URL": api.base_url}
    assert mint.calls == ["local sprite"]


async def test_turn_refuses_when_a_live_address_answers_the_wrong_service(monkeypatch, local_api):
    # A URL aimed at the wrong service — the frontend port, a path prefix —
    # answers with something and is still the same defect: the CLI inside the
    # turn cannot read a feed from a 404, and a zero-write lane reads as idle.
    api = local_api()
    mint = _KeyMint()
    _local_mode(monkeypatch, f"{api.base_url}/api/v1/pages", mint)

    with pytest.raises(RuntimeError) as raised:
        await sprite_service.local_agent_env(uuid4())

    assert "404" in str(raised.value), "the message must carry what the address answered"
    assert mint.calls == []


async def test_local_agent_env_uses_the_configured_url(monkeypatch):
    """The address handed to the harness is exactly the one the setting names."""

    async def fake_create_api_key(user_id, *, name, key_type):
        return "sk-test"

    async def reachable(base_url):
        return True, "HTTP 200"

    monkeypatch.setattr("backend.auth.create_api_key", fake_create_api_key)
    # The dial itself is pinned against real sockets by the arms above; this one
    # pins the shape handed for the address a compose lane ships.
    monkeypatch.setattr(sprite_service, "_local_stash_api_is_reachable", reachable)
    monkeypatch.setattr(settings, "LOCAL_STASH_API_URL", BACKEND_ADDRESS)

    env = await sprite_service.local_agent_env(uuid4())

    assert env == {"STASH_API_KEY": "sk-test", "STASH_URL": BACKEND_ADDRESS}


# --- AC4: the shipped compose file names that address per exec'ing lane -----

# A service key is exactly two spaces of indent under the `services:` mapping;
# nested properties are indented deeper and never match.
SERVICE_KEY = re.compile(r"^  ([^\s#][^:]*):")


def service_blocks(path: Path) -> dict[str, list[str]]:
    """Each service key mapped to its body lines, read as plain text."""
    lines = path.read_text().splitlines()
    if "services:" not in lines:
        return {}
    blocks: dict[str, list[str]] = {}
    body: list[str] | None = None
    for line in lines[lines.index("services:") + 1 :]:
        if line.strip() and not line.startswith(" "):
            break  # left the services: mapping (e.g. `volumes:`)
        key = SERVICE_KEY.match(line)
        if key:
            body = []
            blocks[key.group(1)] = body
            continue
        if body is not None:
            body.append(line)
    return blocks


def celery_services(blocks: dict[str, list[str]]) -> set[str]:
    """The lanes that run a celery WORKER — derived from what they run.

    The set is read from the shipped `command:` lines rather than named by hand
    so the contract cannot pass vacuously: `beat` runs `celery ... beat` and is
    correctly absent because it enqueues turns and execs none of its own.
    """
    return {
        name
        for name, body in blocks.items()
        if any("command:" in line and '"celery"' in line and '"worker"' in line for line in body)
    }


def address_lines(body: list[str]) -> list[str]:
    return [line for line in body if "LOCAL_STASH_API_URL:" in line]


def test_every_celery_lane_names_the_backend_address():
    # A worker that dials itself writes nothing, and the curator row cannot
    # tell that from an idle lane. Every lane that runs a celery worker must
    # therefore name the backend service address in the shipped file.
    blocks = service_blocks(PROD_COMPOSE)
    lanes = celery_services(blocks)

    assert lanes == {"worker", "heavy-worker", "sync-worker", "viz-worker"}, (
        f"the detector found {sorted(lanes)}; the contract covers exactly the celery"
        " worker lanes and beat must not be one of them"
    )

    for lane in sorted(lanes):
        lines = address_lines(blocks[lane])
        assert len(lines) == 1, f"{lane}: must name LOCAL_STASH_API_URL exactly once"
        assert BACKEND_ADDRESS in lines[0], (
            f"{lane}: must set LOCAL_STASH_API_URL to {BACKEND_ADDRESS}, got {lines[0].strip()}"
        )
        assert "${" not in lines[0], f"{lane}: must name the address literally, not interpolated"
        assert "http://localhost" not in lines[0], (
            f"{lane}: a localhost address is a worker dialing itself"
        )


def test_backend_service_names_the_backend_address():
    # A chat-channel agent turn execs inside the backend process (`run_chat` is
    # called from the Telegram and Slack handlers), so that lane execs a turn too
    # and needs the same address once the code stops guessing one.
    blocks = service_blocks(PROD_COMPOSE)
    lines = address_lines(blocks["backend"])

    assert len(lines) == 1, (
        "backend: must name LOCAL_STASH_API_URL: a turn exec'd there dials the API"
        " and the code no longer supplies an address of its own"
    )
    assert BACKEND_ADDRESS in lines[0]


def test_beat_is_not_given_the_address():
    # beat enqueues turns and execs none, so it has no address to name. The
    # assertion keeps the AC4 detector honest about the lane it excludes.
    blocks = service_blocks(PROD_COMPOSE)

    assert "beat" not in celery_services(blocks)
    assert address_lines(blocks["beat"]) == []
