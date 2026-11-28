"""The pre-write trunk gate, judged against candidate trees that are provably not this checkout.

`check_heads.py` already says all of this about the migration graph, but CI runs it on
`push: branches: [main]` — after the ref moved — and on `pull_request`, which this repository's
operator gates. A lane whose two migration files are only visible once joined therefore lands
green, and `database.py` runs `alembic upgrade head` at boot. `trunk_graph_gate.py` is the same
rules moved to before the write and run by `.githooks/reference-transaction.sh`, a hook with no
`--no-verify`.

What that claim needs proved is not "the rules work" — `test_migration_chain.py` holds that —
but that judging a *candidate* is safe and honest:

* the candidate is judged and never this working tree, in the head/graph dimension, so a
  difference in content alone cannot fake the proof;
* the candidate's code never runs, because alembic executes version-file bodies and a
  `reference-transaction` hook offers no way out;
* every refusal names its rule, and nothing reaches a traceback.
"""

from __future__ import annotations

import io
import json
import re
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
GATE = REPO_ROOT / "backend" / "scripts" / "trunk_graph_gate.py"
TRUNK = "refs/heads/main"
LANE_PREFIX = "refs/heads/fusion/"
MEASURED_LIVE_LANE = f"{LANE_PREFIX}stas-514"
VERSIONS = "backend/migrations/versions"

# Nothing is booked here on purpose: with no shipped ids, the only rule a synthetic tree can
# trip is the one its test is about. `upstream` is present because a manifest without it is
# itself a refusal — `manifest_collisions` says exactly that — and `captured_at.head` tracks
# each fixture tree's own head for the same reason.
MANIFEST: dict = {
    "note": "Synthetic manifest for the trunk graph gate.",
    "captured_at": {"commit": "0", "date": "2026-01-01", "head": "0001"},
    "revisions": {},
    "stamp_only": {},
    "absorbed": [],
    "upstream": {"0000": "anchor"},
}


def git(*args: str, cwd: Path) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)
    assert result.returncode == 0, f"`git {' '.join(args)}` failed: {result.stderr}"
    return result.stdout


def migration(revision: str, slug: str, down: str, body: str = "") -> str:
    """One migration file: an id, its parent, and the slug its filename promises.

    The slug is load-bearing for these fixtures rather than decoration — `revision_slug`
    indexes `path.stem.split("_", 1)[1]`, so a filename without an underscore would raise
    `IndexError` inside the guard before any rule under test ran.
    """
    return f'"""{slug}"""\n\nrevision = "{revision}"\ndown_revision = {down}\n{body}'


def id_line(revision: str) -> str:
    return f'"{revision}"'


def write(where: Path, files: dict[str, str]) -> None:
    for path, body in sorted(files.items()):
        target = where / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body)


def build_repo(where: Path, files: dict[str, str], message: str = "candidate") -> str:
    """A repository holding `files`, committed; returns the commit it names.

    `files` may be empty when the tree was unpacked from elsewhere — the fixture then only
    needs git to look at what is already on disk.
    """
    where.mkdir(parents=True, exist_ok=True)
    git("init", "-q", "-b", "main", cwd=where)
    git("config", "user.email", "candidate@example.test", cwd=where)
    git("config", "user.name", "Candidate Author", cwd=where)
    commit(where, files, message)
    return git("rev-parse", "HEAD", cwd=where).strip()


def commit(where: Path, files: dict[str, str], message: str) -> str:
    write(where, files)
    git("add", "-A", cwd=where)
    git("commit", "-q", "-m", message, cwd=where)
    return git("rev-parse", "HEAD", cwd=where).strip()


def manifest_at(head: str, **overrides: object) -> str:
    manifest = {**MANIFEST, **overrides}
    manifest["captured_at"] = {**MANIFEST["captured_at"], "head": head}
    return json.dumps(manifest, indent=1) + "\n"


def base_files(head: str = "0001") -> dict[str, str]:
    """A candidate tree with one migration and a manifest describing exactly that tree."""
    return {
        "alembic.ini": "script_location = backend/migrations\n",
        "backend/migrations/__init__.py": "",
        "backend/migrations/shipped_revisions.json": manifest_at(head),
        f"{VERSIONS}/0001_first.py": migration("0001", "first", "None"),
    }


def judge(repo: Path, rev: str) -> subprocess.CompletedProcess:
    """Run the shipped gate the way the hook does: this interpreter, that repository as cwd."""
    return subprocess.run(
        [sys.executable, str(GATE), rev], cwd=repo, capture_output=True, text=True, check=False
    )


def refuse(repo: Path, rev: str) -> str:
    """Judge `rev`, insist it was refused with no traceback, and hand back its stderr."""
    result = judge(repo, rev)
    assert result.returncode != 0, f"{rev} was accepted:\n{result.stdout}"
    assert "Traceback" not in result.stderr, result.stderr
    return result.stderr


# ---------------------------------------------------------------- the rules a candidate must pass


def test_a_candidate_with_one_head_passes_and_names_it(tmp_path: Path) -> None:
    repo = tmp_path / "one-head"
    rev = build_repo(repo, base_files())

    result = judge(repo, rev)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == "candidate migration graph ok: single head 0001\n", result.stdout
    assert result.stderr == "", result.stderr


def test_one_revision_id_claimed_by_two_files_is_refused_naming_both(tmp_path: Path) -> None:
    """The #712/#713 and #965/#1040 shape: two files, one id, and alembic keeps only one.

    Both filenames are named, because the head count alone cannot say what collided; the
    sentence is the one `check_heads` already prints, asserted here rather than reworded.
    """
    files = base_files("0002") | {
        f"{VERSIONS}/0002_one.py": migration("0002", "one", id_line("0001")),
        f"{VERSIONS}/0002_two.py": migration("0002", "two", id_line("0001")),
    }
    repo = tmp_path / "duplicate"
    rev = build_repo(repo, files)

    stderr = refuse(repo, rev)

    assert "revision id 0002 is claimed by 0002_one.py and 0002_two.py" in stderr, stderr
    assert "graph-gate:" in stderr, stderr


def test_a_graph_with_two_heads_is_refused_naming_both(tmp_path: Path) -> None:
    """Two migrations on one parent merge with no git conflict at all, and are two heads."""
    files = base_files("0003") | {
        f"{VERSIONS}/0002_left.py": migration("0002", "left", id_line("0001")),
        f"{VERSIONS}/0003_right.py": migration("0003", "right", id_line("0001")),
    }
    repo = tmp_path / "fork"
    rev = build_repo(repo, files)

    stderr = refuse(repo, rev)

    assert "migration graph has 2 heads (0002, 0003)" in stderr, stderr
    assert "every alembic upgrade will refuse to run." in stderr, stderr


def test_a_merge_node_on_a_tuple_parent_is_one_head_and_passes(tmp_path: Path) -> None:
    """A tuple `down_revision` names several parents, and every one of them counts.

    Read naively — only a quoted scalar — the merge node below would look like an unparented
    `0002` and the tree would be refused for a fork it does not have. Refusing a legal merge
    node in a gate with no `--no-verify` is how a gate gets uninstalled.
    """
    files = base_files("0003") | {
        f"{VERSIONS}/0002_left.py": migration("0002", "left", id_line("0001")),
        f"{VERSIONS}/0003_merged.py": '"""merged"""\n\nrevision = "0003"\n'
        'down_revision = ("0001", "0002")\n',
    }
    repo = tmp_path / "merge-node"
    rev = build_repo(repo, files)

    result = judge(repo, rev)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "single head 0003" in result.stdout, result.stdout


@pytest.mark.parametrize("shape", ["empty", "absent"])
def test_a_tree_without_migration_files_is_refused_by_name(tmp_path: Path, shape: str) -> None:
    """An empty `versions/` is a broken tree, not a tree with nothing to migrate.

    Both shapes matter: a directory that lost its files, and a tree that never had one. Read
    as "no migrations to check", either would sail through and the boot would find no chain.
    """
    files = {key: value for key, value in base_files().items() if f"{VERSIONS}/" not in key}
    if shape == "empty":
        files[f"{VERSIONS}/README"] = "the migrations went missing\n"
    repo = tmp_path / shape
    rev = build_repo(repo, files)

    stderr = refuse(repo, rev)

    assert "holds no migration file" in stderr, stderr
    assert VERSIONS in stderr, stderr


def test_a_candidate_that_deleted_alembic_ini_cannot_escape_the_archive(tmp_path: Path) -> None:
    """Removing `alembic.ini` from the candidate is not a way past this gate.

    The archive names both pathspecs it needs, so a tree missing one fails there by name
    instead of arriving as a tree the gate never looked at. `alembic.ini` in the *trusted*
    checkout is the opposite switch — it is what makes the predicate apply at all — and the
    hook tests in `test_upstream_gate.py` measure that one from both sides.
    """
    files = {key: value for key, value in base_files().items() if key != "alembic.ini"}
    repo = tmp_path / "no-ini"
    rev = build_repo(repo, files)

    stderr = refuse(repo, rev)

    assert "graph-gate:" in stderr, stderr
    assert "alembic.ini" in stderr, stderr


def test_a_file_without_a_revision_line_is_refused_naming_the_file(tmp_path: Path) -> None:
    files = base_files() | {f"{VERSIONS}/0002_no_id.py": '"""no id"""\n'}
    repo = tmp_path / "no-revision-line"
    rev = build_repo(repo, files)

    stderr = refuse(repo, rev)

    assert '0002_no_id.py has no `revision = "..."` line' in stderr, stderr


def test_an_unparseable_down_revision_is_refused_naming_the_file(tmp_path: Path) -> None:
    """`down_revision = parent_of("0001")` is valid python and unreadable to a text guard.

    Reading it as "no parent" would report a head the candidate does not have — the exact
    misjudgement this gate exists to make impossible — so it is refused by filename instead.
    """
    files = base_files() | {
        f"{VERSIONS}/0002_computed.py": '"""computed"""\n\nrevision = "0002"\n'
        'down_revision = parent_of("0001")\n'
    }
    repo = tmp_path / "unparseable"
    rev = build_repo(repo, files)

    stderr = refuse(repo, rev)

    assert "0002_computed.py has an unparseable `down_revision" in stderr, stderr


# --------------------------------------------------------- the candidate is not the working tree


def test_the_candidate_ref_is_judged_and_not_the_working_tree(tmp_path: Path) -> None:
    """The head dimension is the only honest proof that a ref, not a tree, was judged.

    Two trees differing only in a file of identical content would satisfy a weaker claim while
    proving nothing, so this pair differs in *heads*: the working tree holds one head while the
    candidate holds two, and then the mirror, where the working tree holds two while the judged
    ref holds one. A gate reading the working tree gets both wrong.
    """
    repo = tmp_path / "dimensions"
    clean = build_repo(repo, base_files())
    forked = base_files("0003") | {
        f"{VERSIONS}/0002_left.py": migration("0002", "left", id_line("0001")),
        f"{VERSIONS}/0003_right.py": migration("0003", "right", id_line("0001")),
    }
    git("checkout", "-q", "-b", "candidate", cwd=repo)
    candidate = commit(repo, forked, "two heads on the candidate")
    git("checkout", "-q", "main", cwd=repo)

    assert git("status", "--porcelain", cwd=repo).strip() == "", "the tree must be clean"
    assert "0002_left.py" not in git("ls-tree", "-r", "--name-only", "HEAD", cwd=repo)

    refused = refuse(repo, candidate)
    assert "migration graph has 2 heads (0002, 0003)" in refused, refused

    # The mirror: check the candidate out so the working tree genuinely holds two heads, and
    # judge the trunk commit again. A tree-reading gate refuses this; it has to pass.
    git("checkout", "-q", "candidate", cwd=repo)
    assert git("status", "--porcelain", cwd=repo).strip() == ""
    accepted = judge(repo, clean)

    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    assert "single head 0001" in accepted.stdout, accepted.stdout


def test_the_gate_never_runs_the_candidates_code(tmp_path: Path) -> None:
    """A migration body that writes a marker must leave no marker behind.

    Measured rather than assumed: `ScriptDirectory.from_config(cfg).get_heads()` over one
    `versions/0001_probe.py` whose body writes a marker returns `['0001']` *and* leaves that
    marker on disk holding `module body ran` — alembic imports version files. So this fixture
    is deliberately a chain the gate should accept: passing while the marker stays absent is
    the difference between parsing a candidate and executing it.
    """
    marker = tmp_path / "MARKER"
    files = base_files("0002") | {
        f"{VERSIONS}/0002_marker.py": migration(
            "0002", "marker", id_line("0001"), f'open(r"{marker}", "w").write("module body ran")\n'
        )
    }
    repo = tmp_path / "marker"
    rev = build_repo(repo, files)

    result = judge(repo, rev)

    assert result.returncode == 0, result.stdout + result.stderr
    assert not marker.exists(), "the candidate's module body ran"


def test_the_candidate_path_needs_no_third_party_packages() -> None:
    """Importing the gate must not drag alembic into the process.

    The hook calls `python3` from whatever PATH git hands it, so a package this repository
    happens to install is not one the gate may assume. The marker test proves the behaviour;
    this one pins the shape, because the moment `migration_heads()` is reachable from the
    module's own imports, executing candidate code is one refactor away.
    """
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys\n"
            "import backend.scripts.trunk_graph_gate\n"
            "sys.exit(1 if 'alembic' in sys.modules else 0)\n",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert probe.returncode == 0, probe.stdout + probe.stderr


# ------------------------------------------------------------------------ one implementation (AC3)


def test_the_migration_suite_delegates_its_graph_helper() -> None:
    """`test_migration_chain.py` stays the guardian, not a second parser.

    Its own docstring is the rule — the manifest rules "are imported from `check_heads` rather
    than restated" — and a graph helper restated beside them is the same drift, one revision
    away from CI and the pre-write gate disagreeing about what a head is.
    """
    source = Path(__file__).with_name("test_migration_chain.py").read_text()

    assert "check_heads.parsed_graph(VERSIONS)" in source, "_graph() no longer delegates"
    assert "_DOWN" not in source, "the suite keeps its own down_revision regex"
    assert "check_heads.graph_heads(" in source, "the head derivation is restated"


def test_the_suite_and_the_gate_read_the_same_head_on_the_real_tree() -> None:
    """The text rules and alembic answer identically for this repository.

    Alembic is the definition of a head, so it is the comparison — not a hardcoded number that
    goes stale the day a migration lands.
    """
    from backend.migrations import check_heads
    from backend.tests import test_migration_chain as chain

    graph = chain._graph()

    assert graph == check_heads.parsed_graph(check_heads.VERSIONS)
    assert check_heads.graph_heads(graph) == sorted(chain._script().get_heads())


# ---------------------------------------------------------------------------- AC2: the real case


def merged_tree_sha(a: str, b: str) -> str:
    """The tree `a` and `b` would produce, computed without touching a working tree.

    `git merge-tree --write-tree` is the only way to see a joined tree before the join, and the
    joined tree is the only place a duplicate revision id is visible — which is how four of
    these collisions reached trunk. It is called outside the hook and never inside it: a hook
    that writes objects is not the read-only judge its header claims to be.
    """
    result = subprocess.run(
        ["git", "merge-tree", "--write-tree", "--no-messages", a, b],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise pytest.skip.Exception(
            f"`git merge-tree {a} {b}` did not merge cleanly (rc={result.returncode}): "
            f"{result.stdout.strip()[:200]}"
        )
    return result.stdout.strip().splitlines()[0]


def live_lane_tips() -> list[str]:
    listing = git("for-each-ref", "--format=%(refname)", cwd=REPO_ROOT)
    return [line for line in listing.splitlines() if line.startswith(LANE_PREFIX)]


def test_the_joined_tree_of_the_trunk_and_a_live_lane_is_judged_by_name() -> None:
    """The live rung of AC2: judge the tree a real lane would produce, before it lands.

    The measurement says the collision this card was written for already resolved itself —
    `fusion/stas-514` took `0278` and its join with trunk is clean, so the verdict is a pass.
    The assertion is kept anyway: the day this goes red is the day a lane's number became
    trunk's number too, which is the collision class this gate exists to refuse. That is an
    alarm, not a flake, and the head it names is the one booked.
    """
    tips = live_lane_tips()
    if MEASURED_LIVE_LANE not in tips:
        raise pytest.skip.Exception(
            f"{MEASURED_LIVE_LANE} is no longer a live lane ({len(tips)} tips measured); AC2's "
            "live rung has no candidate to join. AC1 above stays the permanent proof, and this "
            "skip names the missing ref instead of passing quietly."
        )

    tree = merged_tree_sha(TRUNK, MEASURED_LIVE_LANE)

    result = judge(REPO_ROOT, tree)

    assert result.returncode == 0, result.stdout + result.stderr
    assert re.search(r"candidate migration graph ok: single head \d{4}", result.stdout), (
        result.stdout
    )


def test_a_collision_reconstructed_from_the_real_blobs_is_refused_and_a_renumber_passes(
    tmp_path: Path,
) -> None:
    """The reconstructable rung of AC2, with the repair asserted in the same breath.

    Built from real content rather than an invented pair: the joined tree of trunk and the lane
    carrying `0278`, plus a second file booking that same id — the #712 class with today's
    numbers. Then the repair the refusal points at: renumber into the free slot above the
    measured head, chained on it, and the same tree passes. A rule nobody can show green again
    is as untested as a rule nobody can show red.
    """
    tips = live_lane_tips()
    if MEASURED_LIVE_LANE not in tips:
        raise pytest.skip.Exception(
            f"{MEASURED_LIVE_LANE} is no longer a live lane, so the real `0278` blobs this "
            "reconstruction reads are gone; AC1 above stays the permanent proof."
        )
    tree = merged_tree_sha(TRUNK, MEASURED_LIVE_LANE)
    booked = json.loads(
        git("show", f"{tree}:backend/migrations/shipped_revisions.json", cwd=REPO_ROOT)
    )
    head = booked["captured_at"]["head"]
    parent = re.search(
        r'^down_revision = "(\d+)"',
        git("show", f"{tree}:{VERSIONS}/0278_agent_run_accounts.py", cwd=REPO_ROOT),
        re.MULTILINE,
    ).group(1)

    joined = tmp_path / "joined"
    joined.mkdir()
    archive = subprocess.run(
        ["git", "archive", tree], cwd=REPO_ROOT, capture_output=True, check=True
    )
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as bundle:
        bundle.extractall(joined, filter="data")

    intruder = f"{VERSIONS}/{head}_second_lane_same_number.py"
    build_repo(joined, {}, "joined trunk and lane")
    commit(
        joined,
        {intruder: migration(head, "second_lane_same_number", id_line(parent))},
        "a second lane books the same id",
    )

    stderr = refuse(joined, "HEAD")
    assert "is claimed by" in stderr, stderr
    assert head in stderr and Path(intruder).name in stderr, stderr

    # The repair, and the census that has to precede it: the slot is only free if no ref
    # holds it, which is the count this card's own collision class failed to take four times.
    free = f"{int(head) + 1:04d}"
    for ref in [TRUNK, *tips]:
        listing = git("ls-tree", "-r", "--name-only", ref, "--", VERSIONS, cwd=REPO_ROOT)
        assert f"/{free}_" not in listing, f"{free} is already booked on {ref}"

    (joined / intruder).unlink()
    commit(
        joined,
        {
            f"{VERSIONS}/{free}_renumbered_lane.py": migration(
                free, "renumbered_lane", id_line(head)
            ),
            "backend/migrations/shipped_revisions.json": manifest_at(
                free, **{key: value for key, value in booked.items() if key != "captured_at"}
            ),
        },
        f"renumbered into the free slot {free}",
    )

    accepted = judge(joined, "HEAD")

    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    assert f"single head {free}" in accepted.stdout, accepted.stdout
