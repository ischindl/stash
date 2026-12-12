"""Data-level test for the thinking-format backfill (migration `local_endpoint_thinking_format`).

Like `local_endpoint_thinking` and `local_endpoint_context_window`, this migration adds a
required key INSIDE an encrypted document, so a schema-only check cannot see it: no column
changes, and `alembic upgrade head` on an empty database has no row to backfill. Getting it
wrong is not a red test but a founder whose next curator turn dies on "local credential is
missing thinking_format" -- or, worse, one whose row is stamped with a knob his box never
declared, because the honest reading of an override that says something else is a refusal.

What makes this backfill different from the level's is what it reads. The level had one
honest answer for every row (`off`). The format has two shapes of honesty: a row whose
effective models.json declared no thinking knob gets the no-knob stamp, and a row whose
owner had saved a verbatim override declaring one of the qwen compat spellings gets `qwen`,
because his turns were being told to stop thinking all along and the stamp must carry that
fact forward. So the assertions here are built to tell those shapes apart:

    - a row on the synthesized default arrives with the no-knob stamp, because no legacy
      synthesized file carried a thinking-format key -- its owner declared nothing, and
      `none` is the honest reading of nothing, not a missing value to be filled in;
    - the two rows whose saved overrides declare the qwen spellings (`qwen` and
      `qwen-chat-template`, both accepted) arrive with `qwen` -- the stamp proves the read,
      because a backfill stamping the default would have said `none`;
    - an override whose compat object carries no thinkingFormat key is the no-knob shape
      too: the file says nothing about a stop switch, so nothing is claimed for the row;
    - a row that already carries a format keeps its ciphertext byte-for-byte: resetting a
      models.json override after the new code shipped re-synthesizes the doc, and re-stamping
      that row would overwrite a format its owner had already stated;
    - the address, model and key come back equal to what was seeded, a key provider's row is
      untouched, and a database with no local rows is upgraded without the keyring at all;
    - an override declaring a compat spelling outside the qwen set, or no readable compat
      object at all, refuses the upgrade by naming the row instead of inventing a knob for it.

Ciphertext is compared only for *having changed or not*, never asserted equal to a remembered
value: Fernet's IV is random per encryption, so re-encrypting an unchanged doc could not
reproduce the old bytes even when the doc is identical.
"""

import json
import os
import subprocess
import sys
import uuid
from importlib import import_module
from types import SimpleNamespace

import asyncpg
from cryptography.fernet import Fernet

from backend.config import settings
from backend.tests.migration_ids import down_revision_of_slug, module_for_slug

_BASE_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql://stash:stash@localhost:5432/stash_test",
)
_ADMIN_URL = _BASE_URL.rsplit("/", 1)[0] + "/postgres"
_MIG_DB = "stash_mig_format_" + uuid.uuid4().hex[:12]
_MIG_URL = _BASE_URL.rsplit("/", 1)[0] + "/" + _MIG_DB

# The keyring the seeded rows are encrypted under, and therefore the one the backfill needs in
# order to read an endpoint doc -- or an override -- out of them.
_KEY = Fernet.generate_key().decode()
_BOX = Fernet(_KEY.encode())
# The stamp to seed pre-migration rows at: whatever the migration under test is parented on,
# looked up rather than remembered, so a renumber cannot move it here in silence.
_PREVIOUS_REVISION = down_revision_of_slug("local_endpoint_thinking_format")

# The migration module, imported through its slug: a test that typed the revision id would keep
# passing against whatever file the renumber left holding that number.
_MIGRATION = import_module(module_for_slug("local_endpoint_thinking_format"))
# The stamp a row with no declared knob is given, read from the migration rather than repeated
# here -- a literal would let the test and the file drift and both stay green.
_STAMPED_FORMAT = _MIGRATION.BACKFILL_STAMPED_FORMAT

# The world before the format was per-endpoint: five keys, and no format among them.
_LEGACY_DOC = {
    "base_url": "http://box.lan:8000/v1",
    "model": "qwen",
    "api_key": None,
}
# A row whose format was already recorded -- the shape a models.json reset writes once the new
# code is running. The backfill must leave this row's bytes alone.
_FORMAT_SET_DOC = {
    "base_url": "http://box-five.lan:8000/v1",
    "model": "qwen",
    "api_key": None,
    "thinking": "off",
    "context_window": 32768,
    "thinking_format": "qwen",
}
# An override whose compat declares the qwen-chat-template spelling -- the wire shape measured
# 2026-12-12 (STAS-551) to be the one that zeroes reasoning on the founder's vLLM box.
_OVERRIDE_QWEN_CHAT_TEMPLATE = json.dumps(
    {
        "providers": {
            "local": {
                "api": "openai-completions",
                "baseUrl": "http://box-two.lan:8000/v1",
                "compat": {"thinkingFormat": "qwen-chat-template"},
                "models": [{"id": "qwen", "contextWindow": 65536, "maxTokens": 8192}],
            }
        }
    }
)
# The same wire shape under the other accepted spelling.
_OVERRIDE_QWEN = json.dumps(
    {
        "providers": {
            "local": {
                "api": "openai-completions",
                "baseUrl": "http://box-three.lan:8000/v1",
                "compat": {"thinkingFormat": "qwen"},
                "models": [{"id": "qwen", "contextWindow": 32768, "maxTokens": 4096}],
            }
        }
    }
)
# An override whose compat object says nothing about a thinking format: the file declares a
# knob-free box, so the row's honest stamp is the no-knob one.
_OVERRIDE_NO_FORMAT_KEY = json.dumps(
    {
        "providers": {
            "local": {
                "api": "openai-completions",
                "baseUrl": "http://box-four.lan:11434/v1",
                "compat": {"supportsDeveloperRole": False},
                "models": [{"id": "llama", "contextWindow": 8192, "maxTokens": 2048}],
            }
        }
    }
)
# An override declaring a compat spelling outside the qwen set: a control this doc has no
# stored value for. The upgrade must refuse it by name rather than deny or invent it.
_OVERRIDE_OTHER_SPELLING = json.dumps(
    {
        "providers": {
            "local": {
                "compat": {"thinkingFormat": "openrouter"},
                "models": [{"id": "qwen", "contextWindow": 32768, "maxTokens": 4096}],
            }
        }
    }
)
# An override with no readable providers.local object at all: the state the migration must
# refuse rather than paper over.
_OVERRIDE_WITHOUT_LOCAL = json.dumps({"providers": {"other": {}}})

_LEGACY_KEY_SECRET = _BOX.encrypt(b"sk-ant-legacy")


def _encrypt(doc: dict) -> bytes:
    return _BOX.encrypt(json.dumps(doc).encode())


def _alembic_result(target: str) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["DATABASE_URL"] = _MIG_URL
    env["INTEGRATIONS_ENCRYPTION_KEY"] = _KEY
    repo_root = os.path.join(os.path.dirname(__file__), "..", "..")
    return subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", target],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
    )


def _alembic(target: str) -> None:
    """Upgrade the isolated database, and fail with the migration's own words. A migration that
    raises is what a boot-time `alembic upgrade head` would hit too, so the refusal tests get to
    assert on the message rather than on a swallowed exception."""
    result = _alembic_result(target)
    assert result.returncode == 0, (
        f"alembic upgrade {target} failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )


async def _create_db() -> None:
    conn = await asyncpg.connect(_ADMIN_URL)
    await conn.execute(f'DROP DATABASE IF EXISTS "{_MIG_DB}"')
    await conn.execute(f'CREATE DATABASE "{_MIG_DB}"')
    await conn.close()
    conn = await asyncpg.connect(_MIG_URL)
    await conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
    await conn.close()


async def _drop_db() -> None:
    conn = await asyncpg.connect(_ADMIN_URL)
    await conn.execute(
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        "WHERE datname = $1 AND pid <> pg_backend_pid()",
        _MIG_DB,
    )
    await conn.execute(f'DROP DATABASE IF EXISTS "{_MIG_DB}"')
    await conn.close()


async def _seed(rows: list[tuple[str, dict | None, bytes | None]]) -> uuid.UUID:
    """`rows` is (name, doc-or-secret-bytes, models_json_enc) for local endpoint rows, plus one
    key provider's row whose bytes must survive untouched."""
    conn = await asyncpg.connect(_MIG_URL)
    user = await conn.fetchval(
        "INSERT INTO users (name, display_name) VALUES ($1, $1) RETURNING id", "mig-format"
    )
    for name, doc_or_secret, override in rows:
        if name == "anthropic":
            provider, kind, secret = "anthropic", "api_key", doc_or_secret
        else:
            provider, kind, secret = "local", "endpoint", _encrypt(doc_or_secret)
        await conn.execute(
            "INSERT INTO user_agent_credentials "
            "(user_id, provider, kind, secret_enc, name, models_json_enc) "
            "VALUES ($1, $2, $3, $4, $5, $6)",
            user,
            provider,
            kind,
            secret,
            name,
            override,
        )
    await conn.close()
    return user


async def _fetch(user: uuid.UUID) -> dict:
    conn = await asyncpg.connect(_MIG_URL)
    try:
        rows = await conn.fetch(
            "SELECT name, id, secret_enc, models_json_enc FROM user_agent_credentials "
            "WHERE user_id = $1",
            user,
        )
        return {r["name"]: dict(r) for r in rows}
    finally:
        await conn.close()


async def test_each_row_is_stamped_with_the_format_it_already_declared():
    await _create_db()
    try:
        _alembic(_PREVIOUS_REVISION)
        user = await _seed(
            [
                # No override: the synthesized default carried no format key, so the honest
                # stamp is the no-knob one.
                ("box-one", _LEGACY_DOC, None),
                # Override declaring the qwen-chat-template spelling: his box was being told
                # to stop thinking all along.
                (
                    "box-two",
                    _LEGACY_DOC,
                    _BOX.encrypt(_OVERRIDE_QWEN_CHAT_TEMPLATE.encode()),
                ),
                # The same wire shape under the other accepted spelling.
                ("box-three", _LEGACY_DOC, _BOX.encrypt(_OVERRIDE_QWEN.encode())),
                # Override whose compat says nothing about a format: the no-knob shape too.
                (
                    "box-four",
                    _LEGACY_DOC,
                    _BOX.encrypt(_OVERRIDE_NO_FORMAT_KEY.encode()),
                ),
                # A row whose format was already recorded: the skip path.
                ("box-five", _FORMAT_SET_DOC, None),
                ("anthropic", _LEGACY_KEY_SECRET, None),
            ]
        )
        before = await _fetch(user)
        _alembic("head")
        after = await _fetch(user)

        # Every row arrives with the format its own effective file declared -- the no-knob
        # stamp for the rows that declared no knob, `qwen` for the rows whose saved override
        # named the wire shape -- and the values that were already there come back equal,
        # including the key, which this migration has no reason to open and no right to alter.
        for name, seeded, expected_format in (
            ("box-one", _LEGACY_DOC, _STAMPED_FORMAT),
            ("box-two", _LEGACY_DOC, "qwen"),
            ("box-three", _LEGACY_DOC, "qwen"),
            ("box-four", _LEGACY_DOC, _STAMPED_FORMAT),
        ):
            doc = json.loads(_BOX.decrypt(bytes(after[name]["secret_enc"])))
            assert doc == {**seeded, "thinking_format": expected_format}, name

        # The qwen rows are the assertion a shared stamp could not pass: the read happened, and
        # the stamp carries the fact forward instead of denying a control his file declares.
        stamped = {
            name: json.loads(_BOX.decrypt(bytes(after[name]["secret_enc"])))["thinking_format"]
            for name in ("box-one", "box-two", "box-three", "box-four")
        }
        assert stamped == {
            "box-one": _STAMPED_FORMAT,
            "box-two": "qwen",
            "box-three": "qwen",
            "box-four": _STAMPED_FORMAT,
        }, stamped

        # A format somebody already stated is his, not the backfill's to reset -- and the proof
        # is that the row was never rewritten at all, not merely that it came out the same.
        assert json.loads(_BOX.decrypt(bytes(after["box-five"]["secret_enc"]))) == _FORMAT_SET_DOC
        assert bytes(after["box-five"]["secret_enc"]) == bytes(before["box-five"]["secret_enc"])

        # The rows that gained a key were rewritten (a random IV means a re-encryption can never
        # equal the original, so what this proves is that the row was written at all) ...
        assert bytes(after["box-one"]["secret_enc"]) != bytes(before["box-one"]["secret_enc"])
        # ... and the credential that is not an endpoint was not: an API key has no format, and
        # a backfill that rewrote it would be rewriting data it never read.
        assert bytes(after["anthropic"]["secret_enc"]) == bytes(before["anthropic"]["secret_enc"])
        assert bytes(after["anthropic"]["secret_enc"]) == _LEGACY_KEY_SECRET
    finally:
        await _drop_db()


async def test_a_database_with_no_local_endpoint_never_opens_the_keyring():
    """The early return is not a performance note. Every local row is opened with the deployment
    key, so a migration that opened the keyring unconditionally would fail the upgrade of a
    database that has nothing to backfill -- and it would fail it at boot, where the operator can
    do least about it. The seeded row is encrypted under a DIFFERENT key from the one the upgrade
    is given, so a migration that opened the keyring for it, or opened it at all, turns this into
    a failed upgrade."""
    await _create_db()
    try:
        _alembic(_PREVIOUS_REVISION)
        stranger = Fernet(Fernet.generate_key())
        conn = await asyncpg.connect(_MIG_URL)
        try:
            user = await conn.fetchval(
                "INSERT INTO users (name, display_name) VALUES ($1, $1) RETURNING id",
                "mig-nowhere",
            )
            await conn.execute(
                "INSERT INTO user_agent_credentials (user_id, provider, kind, secret_enc, name) "
                "VALUES ($1, 'anthropic', 'api_key', $2, 'anthropic')",
                user,
                stranger.encrypt(b"sk-ant-not-this-migrations-key"),
            )
        finally:
            await conn.close()

        result = _alembic_result("head")
        assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"

        conn = await asyncpg.connect(_MIG_URL)
        try:
            secret = await conn.fetchval(
                "SELECT secret_enc FROM user_agent_credentials WHERE user_id = $1", user
            )
        finally:
            await conn.close()
        # Readable only under the stranger key: the migration neither opened it nor rewrote it.
        assert stranger.decrypt(bytes(secret)) == b"sk-ant-not-this-migrations-key"
    finally:
        await _drop_db()


def test_an_override_declaring_a_foreign_spelling_is_refused_by_name(monkeypatch):
    """The one state a backfill must not guess its way through.

    A compat value outside the qwen set names a wire shape this doc has no stored value for:
    stamping `none` would deny a control his file declares, and there is no third stored value
    to map it to. So the read refuses, naming the row: the upgrade stops and the operator can
    fix the file or reset the override, rather than a knob being invented for him."""
    monkeypatch.setattr(settings, "INTEGRATIONS_ENCRYPTION_KEY", _KEY)
    row_id = uuid.uuid4()
    row = SimpleNamespace(
        id=row_id, models_json_enc=_BOX.encrypt(_OVERRIDE_OTHER_SPELLING.encode())
    )
    doc = {"base_url": "http://box.lan:8000/v1", "model": "qwen", "api_key": None}

    try:
        _MIGRATION._declared_format(row, doc)
    except ValueError as exc:
        assert str(row_id) in str(exc), f"the refusal must name the row: {exc}"
        assert "openrouter" in str(exc), f"the refusal must name the spelling: {exc}"
    else:
        raise AssertionError("a foreign compat spelling was accepted, so a knob was invented")


def test_an_override_with_no_readable_compat_is_refused_by_name(monkeypatch):
    """A file whose `providers.local` cannot be read has said nothing about a stop switch, and
    saying nothing is not the same as declaring the no-knob shape: the no-knob stamp is for a
    file that READS and declares no format key. A file that does not read is a broken file, and
    the upgrade stops and names the row instead of guessing which of its shapes was meant."""
    monkeypatch.setattr(settings, "INTEGRATIONS_ENCRYPTION_KEY", _KEY)
    row_id = uuid.uuid4()
    row = SimpleNamespace(id=row_id, models_json_enc=_BOX.encrypt(_OVERRIDE_WITHOUT_LOCAL.encode()))
    doc = {"base_url": "http://box.lan:8000/v1", "model": "qwen", "api_key": None}

    try:
        _MIGRATION._declared_format(row, doc)
    except ValueError as exc:
        assert str(row_id) in str(exc), f"the refusal must name the row: {exc}"
    else:
        raise AssertionError("an unreadable override was accepted, so a format was invented")
