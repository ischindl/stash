"""The purge door's contract: it delegates, it refuses when the definition is
missing, and it refuses when the invariant is unmet.

The door (`backend/scripts/purge_transcript_copies.py`) owns no SQL beyond two
`count(*)` reads and one `ANALYZE`: the DELETE lives in migration
`purge_replayed_transcript_copies` (STAS-545) and the door calls the module's
own `purge_copies()` / `survivor_mismatch()`. These tests drive `purge_pass`
with a stub module, so they are green whether or not STAS-545 has landed, and
they never skip.
"""

from __future__ import annotations

import pytest

from backend.scripts.purge_transcript_copies import (
    PURGE_SLUG,
    inspect_pass,
    purge_pass,
    resolve_purge_module,
)


class _Result:
    def __init__(self, value):
        self._value = value

    def scalar_one(self):
        return self._value


class RecordingConn:
    """A connection that logs every statement it is handed.

    The no-DELETE assertion is made on executed statements, not on source
    text: Decision 2 is the intent, and a string search over the script would
    not catch a statement assembled at runtime.
    """

    def __init__(self, counts: list[int]):
        self._counts = list(counts)
        self.statements: list[str] = []

    def execute(self, stmt):
        sql = stmt.text if hasattr(stmt, "text") else str(stmt)
        self.statements.append(sql)
        if "count(*)" in sql:
            return _Result(self._counts.pop(0))
        return _Result(None)


class StubModule:
    """The migration module's shape: the two functions and the bucket constant."""

    BUCKETS = 16

    def __init__(self, mismatch: int = 0):
        self.mismatch = mismatch
        self.buckets_seen: list[int] = []

    def purge_copies(self, conn, buckets):
        self.buckets_seen.append(buckets)

    def survivor_mismatch(self, conn):
        return self.mismatch


def test_purge_pass_delegates_and_reports_the_count_difference():
    """The returned 'deleted' is the difference of the door's two `count(*)`
    reads, not a driver-reported rowcount: 0280's own record has a live run
    reporting 0 deleted for every bucket while the table fell from 5 034 033
    rows to 1 091 032."""
    conn = RecordingConn(counts=[5_034_033, 1_091_032])
    stub = StubModule()

    result = purge_pass(conn, buckets=3, purge_module=stub)

    assert stub.buckets_seen == [3], "the bucket count must reach the module as given"
    assert result == {
        "rows_before": 5_034_033,
        "rows_after": 1_091_032,
        "deleted": 5_034_033 - 1_091_032,
        "survivor_mismatch": 0,
    }


def test_purge_pass_issues_no_delete_of_its_own():
    """A recording connection must show `count` and `ANALYZE` only, and no
    statement containing DELETE: the DELETE lives in the migration module, and
    a second copy in the door is a second codepath that drifts."""
    conn = RecordingConn(counts=[10, 8])
    stub = StubModule()

    purge_pass(conn, buckets=2, purge_module=stub)

    assert any("count(*)" in sql for sql in conn.statements)
    assert any("ANALYZE history_events" in sql for sql in conn.statements)
    offenders = [sql for sql in conn.statements if "DELETE" in sql.upper()]
    assert offenders == [], f"the door issued its own DELETE: {offenders}"


def test_purge_pass_raises_when_the_survivor_invariant_is_unmet():
    conn = RecordingConn(counts=[10, 9])
    stub = StubModule(mismatch=7)

    with pytest.raises(RuntimeError) as excinfo:
        purge_pass(conn, buckets=2, purge_module=stub)

    assert "7" in str(excinfo.value), "the message must name the residual count"


def test_resolve_purge_module_refuses_an_unlanded_definition():
    """A slug no node carries must raise and name both the slug and STAS-545:
    that refusal is what makes an unlanded 0280 visible instead of a silent
    no-op. The slug probed here is one the graph can never carry, so the test
    stays true whether or not STAS-545 has landed."""
    missing_slug = "no_such_purge_definition_xyz"

    with pytest.raises(LookupError) as excinfo:
        resolve_purge_module(slug=missing_slug)

    message = str(excinfo.value)
    assert missing_slug in message
    assert "STAS-545" in message
    assert PURGE_SLUG in message


def test_inspect_pass_reports_without_deleting():
    """`--dry-run`'s reading: the row count and the mismatch, and no purge
    call at all."""
    conn = RecordingConn(counts=[42])
    stub = StubModule(mismatch=5)

    result = inspect_pass(conn, purge_module=stub)

    assert result == {"rows": 42, "survivor_mismatch": 5}
    assert stub.buckets_seen == [], "dry-run must not reach the purge"
    assert not any("DELETE" in sql.upper() for sql in conn.statements)
