"""The CLI suite must not be able to write the machine that ran it.

``cli.config`` binds ``USER_CONFIG_FILE`` from ``Path.home()`` at import time, so a
test reaching one of its write helpers writes whoever's home directory ran the
suite. Headless ``--record`` clears ``recorded_paths`` on purpose and an empty list
means "record everywhere" (cli/config.py, the plugin's scope gate), so this binding
is a privacy boundary, not a preference. Every test in the package inherits the seam
from cli/tests/conftest.py; this file is the guard that fails the moment that seam is
dropped, which is why it stands apart from the file that originally leaked.
"""

import json
import sys
from pathlib import Path

import cli.config as cli_config
from cli.tests.test_setup_headless import (  # noqa: F401  (calls is a fixture)
    _setup,
    _Stdin,
    calls,
)


def test_record_writes_the_seamed_config_and_never_the_real_one(
    calls,  # noqa: F811  (pytest injects the imported fixture by parameter name)
    tmp_path,
    monkeypatch,
):
    """The binding is asserted before the write is driven: a red run of this guard
    must not be the thing that touches the real config. The empty list is asserted
    too, because a merge helper that skipped falsy values would silently turn
    "everywhere" into a folder scope."""
    assert cli_config.USER_CONFIG_FILE.is_relative_to(tmp_path)
    assert cli_config.USER_CONFIG_FILE != Path.home() / ".stash" / "config.json"

    monkeypatch.setattr(sys, "stdin", _Stdin(tty=False))
    _setup(record=True, agents="claude", connect=False, import_history=False)

    assert json.loads(cli_config.USER_CONFIG_FILE.read_text())["recorded_paths"] == []
