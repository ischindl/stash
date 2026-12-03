"""A hook dispatch must not be able to read the home directory of whoever ran the suite.

``cli/tests/test_user_config_isolation.py`` guards the sibling sink of the same
boundary — the CLI-side ``cli.config.USER_CONFIG_FILE`` — for the same reason: a
home-derived binding a fixture forgets stays the machine's, and the suite then
writes or reads the developer's real state. The sink guarded here is the plugin's
config root, ``~/.stash/config.json``, which every shipped hook asks first
(``if not is_configured():``). It is a privacy boundary, not a preference: that one
file carries the api_key and the endpoint, so a suite that inherits it does not
merely record a stray status row — it authenticates an upload of a fabricated
session to whoever's account the machine holds, and leaves the attempt in the
upload-health record ``stash status`` reads. The suite's verdict then depends on
whether the runner is signed in, which is why CI (a clean ubuntu-latest box) never
saw the one failure this file pins.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from typer.testing import CliRunner

import stashai.plugin.agent_config as agent_config
import stashai.plugin.hooks as plugin_hooks
import stashai.plugin.scope as plugin_scope
from cli.main import app
from cli.tests.conftest import _fresh_hook_modules, _remap_plugin_data_dirs

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURES = REPO_ROOT / "plugins" / "tests" / "fixtures"

# The RFC 2606 TLD that never resolves, so a hook that gets further than the test
# intends can never reach a real service. Same sentinel isolated_hook_dispatch uses.
SENTINEL_BASE_URL = "http://stash-tests.invalid"

runner = CliRunner()


def _make_poisoned_home(root: Path) -> Path:
    """Build a home directory that reads as a signed-in Stash machine.

    ``api_key`` alone is not enough: ``agent_config.is_configured`` requires the
    username too, so a half-configured file would short-circuit the hook and the
    guard below would pass for the wrong reason.
    """
    config_file = root / ".stash" / "config.json"
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text(
        json.dumps(
            {
                "api_key": "stolen-by-a-test-key",
                "username": "alice-laptop",
                "base_url": SENTINEL_BASE_URL,
            }
        )
    )
    return config_file


def test_the_hook_fixture_owns_the_config_root_it_binds(monkeypatch, tmp_path: Path) -> None:
    """``_remap_plugin_data_dirs`` binds the data dir AND the config root, on any machine.

    These are path facts about the fixture, not behaviour, and they fail on every
    machine before the conftest fakes home — which is what makes this guard
    deterministic instead of another verdict that depends on who ran it. The
    ambient variables are asserted too: ``cli/config.py`` lets ``STASH_URL`` and
    ``STASH_API_KEY`` stand in for a config file, so an inherited one would put a
    real endpoint behind a test that believes it has none.
    """
    monkeypatch.setenv("STASH_URL", SENTINEL_BASE_URL)
    monkeypatch.setenv("STASH_API_KEY", "ambient-key")
    monkeypatch.setenv("STASH_SCOPE", "ambient-scope")
    monkeypatch.setenv("STASH_CODEX_DATA", str(tmp_path / "ambient-codex-data"))

    data_dirs = _remap_plugin_data_dirs(monkeypatch, tmp_path, existing=("codex",))

    assert Path.home().is_relative_to(tmp_path), "the fixture left HOME pointing at the real home"
    assert not (Path.home() / ".stash" / "config.json").exists(), (
        "the config root the fixture binds must be one it wrote nothing into"
    )
    assert agent_config.cli_config() == {}, "the handler's call-time resolver still sees a config"
    # Both plugins modules fix the same path at import time, so patching Path.home
    # cannot reach them and a half-seamed boundary reads as configured.
    assert plugin_hooks._CONFIG_FILE.is_relative_to(tmp_path)
    assert plugin_scope._CONFIG_FILE.is_relative_to(tmp_path)
    assert data_dirs["codex"].is_relative_to(tmp_path)

    for var in ("STASH_URL", "STASH_API_KEY", "STASH_SCOPE", "STASH_CODEX_DATA"):
        assert var not in os.environ, f"{var} survived the fixture and can name a real endpoint"


def test_a_configured_machine_cannot_leak_into_a_hook_dispatch(monkeypatch, tmp_path: Path) -> None:
    """The symptom, manufactured instead of inherited: a machine that looks configured.

    Hand-running the shipped test against the real ``~/.stash/config.json`` would
    show the same red, and would also POST a fabricated event to the developer's
    endpoint with their key. This builds the same condition against the
    non-resolving sentinel host, so the reproduction is red or green on any laptop
    and can never reach an account.

    The poison is installed first and proved to read as configured, so the fixture
    is what has to overwrite it — a fixture that fakes nothing would leave the
    hook uploading, and this fails at the status-file assertion the shipped test
    stands on. Both sink directories are the test's own; ``guard_hook_main`` only
    records into a directory that already exists, so creating it is what keeps the
    last line an assertion rather than a vacuity.
    """
    poison_home = tmp_path / "configured-machine"
    poison_config = _make_poisoned_home(poison_home)
    monkeypatch.setenv("HOME", str(poison_home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: poison_home))
    for binding in (plugin_hooks, plugin_scope):
        monkeypatch.setattr(binding, "_CONFIG_FILE", poison_config)

    assert agent_config.is_configured("codex_cli"), (
        "the guard only proves anything if the manufactured machine really looks signed in"
    )

    data_dirs = _remap_plugin_data_dirs(monkeypatch, tmp_path, existing=("codex",))
    monkeypatch.setenv("STASH_CODEX_DATA", str(data_dirs["codex"]))
    _fresh_hook_modules()
    fixture = (FIXTURES / "codex" / "stop.json").read_text()

    try:
        result = runner.invoke(app, ["hook", "run", "codex", "on_stop"], input=fixture)
    finally:
        _fresh_hook_modules()

    assert result.exit_code == 0
    assert not (data_dirs["codex"] / "upload_status.json").exists(), (
        "a hook that should have short-circuited uploaded with the machine's credential instead"
    )
