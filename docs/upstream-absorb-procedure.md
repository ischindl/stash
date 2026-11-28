# Daily upstream absorb

The procedure the **Upstream Absorber** scheduler agent runs on each heartbeat. It is the
visible half of the anti-fork gate: the rule that our trunk must always carry upstream's
trunk is enforced by `.githooks/reference-transaction.sh`, and this job is what keeps that
rule true instead of merely enforced.

That hook holds two predicates over a write to `refs/heads/main`, and this job's publish is one
such write: the trunk must carry `origin/main`, and the candidate must leave a migration graph
with exactly one head. The second one is described under *The second predicate* below.

Why a daily cadence and not a weekly one: upstream moves about two commits a day, and the
last time this was left alone the gap ran six weeks and reached 28 conflicted paths — measured
2026-11-12 by the job's own refusal list. STAS-427 resolved all 28 on a lane of its own the same day,
and that lane landed on the engine's compare-and-swap path — a reflog row naming a card exists
only for that path
(`72998ad18 refs/heads/main@{2026-11-13 15:11:39 +0100}: fusion landing: STAS-427`). The engine's other
path in operation today is the fast-forward landing in the checkout holding the branch, and a
fast-forward landing writes no `fusion landing:` record — for those moves the proof is the ref values
plus the card's `AI merge: landed <sha>` log entry (`AGENTS.md`, *Landing hygiene*). The predicate was
FALSE again inside twelve hours, because the debt is re-opened by upstream's next commit rather than
by an unlanded lane — `1eca3516c` and `419efb459` cost a fresh lane (STAS-439, 12 conflicted paths)
two days later. Our migration tail had to be renumbered as damage control while it grew (STAS-371,
STAS-374).

## The run

From the repository root:

```
python -m backend.scripts.upstream_gate absorb
```

That one command fetches `origin main`, merges it into `refs/heads/main` inside a scratch
detached worktree, re-runs the predicate and the alembic booking guard there, refreshes the
upstream revision-id bookings, and publishes with a compare-and-swap. It never touches a
checkout it does not own.

## Report what it printed

The verdict line is machine-shaped; quote it rather than paraphrasing it:

```
TRUE  refs/heads/main origin_main=<sha> refs/heads/main=<sha> merge_base=<sha> ahead/behind=<n>/<n>
```

Record, in the board run log and in one `task_log` line on the task named at the bottom of
this file:

- the exit code,
- `origin_main` and the resulting `refs/heads/main` sha,
- for a no-op ("already anchored") say so in those words,
- for a refusal, every conflicted path it printed.

If the job says the trunk is checked out somewhere with uncommitted changes, report that and
stop. It is not your index to clean.

## What this job never does

- It does not resolve a conflict or pick a side in one. A conflict is a lane of its own with a
  reviewer; the refusal message says so. Side-picking is the revert class recorded in project
  memory.
- It does not `reset`, `switch -C`, `checkout -f`, `clean`, or `stash` anything, in any tree.
- It does not push, open a pull request, or install git hooks. Hook activation is one
  deliberate operator command (`python backend/scripts/install_hooks.py`) taken after the
  trunk passes the predicate, because installing it while the trunk fails stops every merge on
  this machine.
- It does not edit `core.hooksPath` or any file under `.git/`.

## The second predicate: the trunk's migration graph

The daily job fetches, merges and publishes; the publish is a compare-and-swap on
`refs/heads/main`, so the installed hook judges it and refuses it on either predicate. The graph
predicate refuses a candidate whose `backend/migrations/versions/` has one revision id claimed by
two files, or a graph with anything other than exactly one head, or any booking violation in
`shipped_revisions.json` — the same rules `backend/migrations/check_heads.py` prints, which CI
also runs, but on `push: branches: [main]`: after the ref moved. It belongs on the write because
the boot applies those migrations on the strength of that ref (`backend/database.py`), and because
a duplicate id is visible only in the tree a merge would produce — the lane is green right up to
landing. Three of those collisions reached trunk (#712/#713, #965/#1040, STAS-371's renumber tail)
and a fourth was repaired on its own lane only after it had been measured (STAS-518); every one of
them was stopped by a sentence in a review rather than by a mechanism.

Two properties worth knowing before you are on the wrong side of it:

- **It parses; it never runs the candidate.** Alembic imports every migration file as a module —
  measured: a version file whose body writes a marker leaves that marker on disk when nothing was
  asked but `ScriptDirectory.from_config(cfg).get_heads()` — so `alembic` is not available to the
  hook at all.
  `backend/scripts/trunk_graph_gate.py` unpacks the candidate with `git archive` and reads
  `revision` and `down_revision` as text, using rules imported from the checkout that owns
  `.git/hooks/`, never from the tree being judged. It is stdlib-only and writes no git objects, so
  the hook stays read-only and offline.
- **It applies to a checkout holding `alembic.ini`, and to nothing else.** Every real checkout of
  this repository holds that file, because booting reads it; a checkout without it has no chain to
  break. There is no flag to switch it off, and `--no-verify` does not exist for a
  reference-transaction hook. The only way through is `python backend/scripts/install_hooks.py
  --uninstall` — deliberate, visible, reversible, and an operator's act, not a lane's.

What to do when it refuses: renumber the lane's migration onto the trunk's current head — one id
per file, one head, `shipped_revisions.json` booking that head — and re-check with
`python backend/migrations/check_heads.py`. This job never renumbers anything itself: it holds no
license to pick a side, and a revision id is a claim about someone else's number.

## While upstream is unabsorbed

The trunk still carried this state when STAS-427 finished its lane work on 2026-11-13, and the
state returns the moment upstream moves ahead and a day is skipped. In it, this job exits 1 every
day and prints its conflict list — 28 paths at that measurement, all 28 resolved on the STAS-427
lane, every side recorded per path in the STAS-427 task document `merge-conflict-ledger`. Upstream
moved twice more while that lane was under review and both moves merged into it with zero
conflicts, and upstream then moved twice again — `1eca3516c` removed the evals product and the
release bump `419efb459` followed it — which re-opened the debt against that lane and took a fresh
lane to clear: STAS-439 resolved 12 conflicted paths (9 content, 3 modify/delete) against
`419efb459`, every side recorded per path in the STAS-439 task document `merge-conflict-ledger`.
So a lane, never the trunk, is where the debt is cleared: an *agent's* trunk write is held up because a
checkout holds `refs/heads/main`, which makes it an operator leg (`AGENTS.md`, *Landing hygiene*),
not because anything is unresolved. That rule gates agents only — it does not freeze trunk: the
engine's own merger advances a held trunk by fast-forwarding the owning checkout, and because a
fast-forward landing writes no `fusion landing:` record, the move named below carries no marker. The
lane waited long enough for the trunk
to move under it: `refs/heads/main` was fast-forwarded to `10e11a922` (STAS-431) at 11:00Z on
2026-11-13 — a lane cut from the still-unanchored trunk, so the trunk's merge base with upstream
did not move and the debt grew by one more commit beside it — and the STAS-427 lane re-merged that
trunk commit conflict-free instead of rebasing. Nothing refused that trunk write, because the hook
below is not installed: with the gate inert, the predicate only speaks when someone runs it. That refusal is the job working, not a broken job: the trunk
is refused rather than quietly forked. Clearing the debt is always a lane of its own with a
reviewer, never a side-pick here (`STAS-373` named the predicate; `STAS-427` and `STAS-439` are the lanes that
cleared it). Pause this agent only on the operator's order.

That lane has to be creatable, which is why the installed hook does not refuse lane creation
while the trunk itself is unanchored. `reference-transaction` refuses every write that would move `refs/heads/main`, and for
a new `refs/heads/fusion/*` branch it refuses only when the trunk already carries `origin/main`
while the new base does not; while the trunk itself is behind, it prints the verdict on stderr and
lets the lane exist. A hook refusal has no `--no-verify`, so refusing the unabsorbed case would
have locked the repair out of the machine that needed it, and it would have prevented no fork —
the trunk cannot advance to an unanchored commit either way.

One consequence of there being no bypass: while the trunk is unanchored the hook stops writes to
`refs/heads/main` in both directions, so an operator's undo of a bad landing — pointing the trunk
back at the commit it held — is refused too, because that commit is unanchored as well. The way
through an undo is `python backend/scripts/install_hooks.py --uninstall`, the ref move, then
install again. Installing is itself refused while the trunk is behind (`--force` overrides), so on
a machine carrying the debt the order is absorb, then install. The same `--uninstall` is the only
way past the graph predicate too, for the same reason and with the same meaning: a gate an
unanchored lane can switch off is not a gate. Uninstalling it is never the fix for a duplicate
revision id — renumbering the lane is.
