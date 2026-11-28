"""Judge a candidate commit's migration graph *before* the trunk ref points at it.

Why this exists next to `check_heads.py`: `.github/workflows/test.yml` runs that guard on
`push: branches: [main]`, which is after the ref already moved, and on `pull_request`, which
this repository's operator gates, so a lane rarely runs it. A branch that adds a migration
therefore stays green until it is joined, because two files claiming one revision id are
visible only in the joined tree — and `database.py` runs `alembic upgrade head` at boot, so
the commit that lands is the commit that breaks the deploy. Four times this happened
(#712/#713 both `0125`, #965/#1040 both `0185`, and STAS-371's whole renumbered tail), and
four times a sentence in a review stopped it rather than a mechanism. This is the mechanism:
the same rules, run by `.githooks/reference-transaction.sh` before the write.

Why the candidate is parsed rather than handed to alembic: `ScriptDirectory` loads each
version file as a Python module, so asking alembic for a candidate's heads *executes the
candidate's code*. Measured in a clean directory — one `versions/0001_probe.py` whose module
body writes a marker, plus an `alembic.ini` with `script_location` — `get_heads()` returned
`['0001']` and the marker existed on disk, holding `module body ran`. A
`reference-transaction` hook has no `--no-verify`, so executing candidate code there is
exactly the bypass this card exists to close. Hence: the rules are imported from the
trusted checkout that owns the hook, the candidate contributes only *text* — its `versions/`
directory and its manifest, unpacked by `git archive` with no working tree, no database and
no network — and its head is counted by `check_heads.parsed_graph`, which reads the two
lines alembic itself keys on.

What it refuses, i.e. everything `check_heads` refuses: two files claiming one revision id,
a graph without exactly one head, and every booking rule in `manifest_collisions` (which
internally covers `upstream_rebook_errors`, `stamp_only_node_errors`, `captured_at_errors`
and `new_revision_run_errors`). What it never does: run `check_heads.main()` or
`migration_heads()` (alembic), touch the network, write a file outside its temporary
directory, or judge this checkout's working tree.

Run from inside this repository: `python3 backend/scripts/trunk_graph_gate.py <rev-ish>`.
Needs no third-party package: the candidate path is stdlib-only, because the hook calls
`python3` from whatever PATH git hands it.
"""

from __future__ import annotations

import io
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

PREFIX = "graph-gate:"
MIGRATIONS_PATH = "backend/migrations"
ALEMBIC_INI = "alembic.ini"


class GateError(Exception):
    """A named failure the ref write has to be refused with, rather than guessed past."""


def trusted_rules():
    """The migration rules from the checkout that owns this file, never from a candidate.

    The candidate is only ever read as text, so this import is what keeps one copy of the
    rules: CI (`check_heads.py`), the boot-time guard, and this pre-write gate all evaluate
    the same functions. A missing module here is a broken installation and has to be
    reported as one — a gate that silently cannot load its rules is a convention again.
    """
    checkout = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(checkout))
    try:
        from backend.migrations import check_heads
    except ImportError as e:
        raise GateError(
            f"the migration rules are not importable from {checkout} "
            f"(backend/migrations/check_heads.py): {e}"
        ) from e
    return check_heads


def materialize(rev: str, destination: Path) -> None:
    """Unpack `rev`'s migrations and `alembic.ini` into `destination`, read-only.

    One `git archive` rather than a checkout or a worktree: it costs no branch, no index, and
    no files in anyone's working directory, and it resolves the object database from the
    caller's directory, which during a trunk write is this repository. `alembic.ini` is
    included so the judged tree is the whole candidate even though nothing here consumes it,
    and that same pathspec means a candidate that deleted it fails here instead of passing.

    A non-zero `git archive` is already the answer — an unknown rev or a pathspec the
    candidate does not ship — so it is named and returned, never swallowed.
    """
    command = ["git", "archive", rev, MIGRATIONS_PATH, ALEMBIC_INI]
    try:
        result = subprocess.run(command, capture_output=True, check=False)
    except FileNotFoundError as e:
        raise GateError("`git` is not on PATH, so the candidate cannot be materialized.") from e
    if result.returncode != 0:
        detail = (result.stdout + result.stderr).decode(errors="replace").strip()
        raise GateError(f"`{' '.join(command)}` exited {result.returncode}: {detail}")
    with tarfile.open(fileobj=io.BytesIO(result.stdout)) as archive:
        archive.extractall(destination, filter="data")


def candidate_verdict(root: Path) -> tuple[list[str], list[str]]:
    """The errors in the unpacked candidate, and the heads its text describes.

    Ordered so a duplicate id is named before the head count it also distorts. Anything
    unparseable exits from inside `check_heads` with its own message rather than being
    skipped: `SystemExit` is a `BaseException`, so it walks straight past any ordinary
    handler, which is what makes a broken file a refusal instead of a missing revision.
    """
    rules = trusted_rules()
    migrations = root / MIGRATIONS_PATH
    files_by_id = rules.revision_files(migrations / "versions")
    heads = rules.graph_heads(rules.parsed_graph(migrations / "versions"))
    errors = rules.duplicate_errors(rules.duplicate_revision_ids(files_by_id))
    errors += rules.head_count_errors(heads)
    errors += rules.manifest_collisions(
        files_by_id, heads, manifest_path=migrations / "shipped_revisions.json"
    )
    return errors, heads


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(f"{PREFIX} usage: trunk_graph_gate.py <rev-ish>", file=sys.stderr)
        return 1
    rev = argv[0]
    try:
        with tempfile.TemporaryDirectory(prefix="trunk-graph-gate-") as unpacked:
            root = Path(unpacked)
            materialize(rev, root)
            errors, heads = candidate_verdict(root)
    except GateError as e:
        print(f"{PREFIX} cannot judge {rev}.\n{e}", file=sys.stderr)
        return 1
    if errors:
        print(f"{PREFIX} the migration graph in {rev} is refused.", file=sys.stderr)
        for error in errors:
            print(error, file=sys.stderr)
        return 1
    print(f"candidate migration graph ok: single head {heads[0]}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
