"""A request the server never answers must read as an error, not a traceback.

Measured 2026-11-30: `GET /api/v1/me/sources/tree` — what bare `stash ls` calls —
answered in 31.5 s / 32.3 s / 43.1 s on a host whose other routes answered in
10-29 ms, against the client's `REQUEST_TIMEOUT_SECONDS` allowance. The released
CLI surfaced that as a raw `httpx.ReadTimeout` traceback exiting 1, which names
neither the operation that stalled, the allowance it missed, nor what to do. The
three properties below are the whole contract: the operation is named, the
allowance is named, and the failure exits as the CLI reports every other failure.
"""

from __future__ import annotations

import httpx
import pytest
import typer

from cli import main
from cli.client import REQUEST_TIMEOUT_SECONDS, StashClient, StashError, StashTimeoutError
from cli.exit_codes import EXIT_INTERNAL_ERROR, TRANSPORT_ERROR_STATUS, classify_error


def _stalled_client(monkeypatch, exc: Exception) -> StashClient:
    """A client whose every request dies the way `exc` says."""
    client = StashClient("http://stash.test", api_key="k")

    def raise_(method, path, **kwargs):
        raise exc

    monkeypatch.setattr(client._http, "request", raise_)
    return client


def test_read_timeout_names_the_operation_and_the_allowance(monkeypatch):
    client = _stalled_client(monkeypatch, httpx.ReadTimeout("The read operation timed out"))

    with pytest.raises(StashTimeoutError) as raised:
        client.sources_tree(depth=2)

    message = str(raised.value)
    assert "GET /api/v1/me/sources/tree?depth=2" in message, message
    assert f"{REQUEST_TIMEOUT_SECONDS:g} s" in message, message
    assert "Traceback" not in message


def test_a_per_route_timeout_is_the_number_reported(monkeypatch):
    """`export_zip` waits 600 s, so a timeout there must say 600 — naming the
    client default instead would point the reader at the wrong ceiling."""
    client = _stalled_client(monkeypatch, httpx.ReadTimeout("slow"))

    with pytest.raises(StashTimeoutError) as raised:
        client.export_zip()

    assert "600 s" in str(raised.value), str(raised.value)
    assert raised.value.timeout_seconds == 600


def test_a_timeout_is_a_failure_the_caller_cannot_fix(monkeypatch):
    """Exit 2, not 1: retrying the same arguments can succeed, so blaming the
    caller's input would send an agent to edit an argument that was never wrong."""
    client = _stalled_client(monkeypatch, httpx.ReadTimeout("slow"))

    with pytest.raises(StashError) as raised:
        client.list_sources()

    assert raised.value.status_code == TRANSPORT_ERROR_STATUS
    assert classify_error(raised.value) == EXIT_INTERNAL_ERROR


def test_bare_ls_reports_the_timeout_and_exits_2(monkeypatch, capsys):
    """The user-visible shape: `stash ls` against a route past its allowance ends
    with the CLI's own error line and the internal-fault code — no traceback."""

    class StalledClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def sources_tree(self, depth=3):
            raise StashTimeoutError("GET /api/v1/me/sources/tree?depth=2", REQUEST_TIMEOUT_SECONDS)

    monkeypatch.setattr(main, "_require_auth", lambda: None)
    monkeypatch.setattr(main, "_client", lambda: StalledClient())
    monkeypatch.setattr("sys.argv", ["stash", "ls"])

    with pytest.raises(typer.Exit) as exited:
        main.ls_cmd()

    captured = capsys.readouterr()
    assert exited.value.exit_code == EXIT_INTERNAL_ERROR
    assert "timed out" in captured.err
    assert "Traceback" not in captured.err
    assert captured.out == ""
