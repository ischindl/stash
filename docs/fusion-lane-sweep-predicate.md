# Deciding whether a `fusion/*` lane may be deleted

The predicate a lane or worktree sweep must evaluate before it deletes anything under
`refs/heads/fusion/` or `.fusion/worktrees/`. STAS-466 measured it across all 46 lane refs on
2026-11-15 and shipped it here because the two obvious shortcuts each destroy something: one makes
the sweep a no-op, the other deletes content or the audit trail a landing depends on.

A lane is deletable only when **all** of these hold, evaluated in this order and never short-circuited
by a hunch about the lane's age:

1. `column == 'done'` — read from the store, not inferred from the last log line.
2. `mergeDetails.mergeConfirmed == true` — also a store read.
3. When `mergeDetails.commitSha` is present, `git merge-base --is-ancestor <commitSha> refs/heads/main`
   exits `0`. When it is absent **only** because finalization recorded the no-op proof (reason
   `no-net-changes`), that substitution applies and the sweep must print that it used it.
4. The lane contributes no content trunk lacks. The screen is `git diff --quiet refs/heads/main...<lane>`,
   which must exit `0`; the substance is `git merge-tree --write-tree refs/heads/main <lane>`, which must
   exit `0` and print a tree equal to `refs/heads/main^{tree}` — the section below spells out both. A lane
   whose contribution is a **deletion** cannot satisfy the screen even when it is fully landed:
   the three-dot diff compares the lane with the merge base, so a path the lane deleted still reads as
   a lane-side change after trunk deleted that same path under its own commit. For those paths the
   content test is `git cat-file -e refs/heads/main:<path>`, that same oracle applied one path at a time,
   and it stays because the deletion blindness is easiest to see per path; it must fail for every path the
   lane removed against the merge base, and when it fails for all of them conjunct 4 holds in substance
   even though the diff exits `1`, and the sweep prints both numbers. STAS-510 measured 399 such files on
   2026-11-26, 396 of them the removal STAS-487 had already landed on its own.
   For a lane that deleted, that exit code is necessary and not sufficient; equality of the oracle's tree
   with `refs/heads/main^{tree}` is the sufficient form of that same question. The content probes decide it,
   and they decide the paths the lane left standing by the same rule. `git diff --diff-filter=d
   --name-only <merge-base> <lane>` lists those paths and `git diff --quiet <lane> refs/heads/main --
   <path>` must exit `0` for each. Where it exits `1` the path is carried only on proof of both halves:
   trunk edited that path itself after the merge base, so `git log --oneline
   <merge-base>..refs/heads/main -- <path>` prints commits, and `git grep -F -n` over trunk's copy still
   finds what the lane introduced there while the text the lane removed is gone from it. A path trunk
   never touched after the merge base, a file the lane added for instance, is lane-side content and the
   sweep keeps the lane: proving only the deletions would read a lane that also adds a novel file as a
   no-op. Re-measured at trunk `4fa3fe0c8` on 2026-11-26 (lane tip `777f1b8b5`, merge base `f8bbd7016`):
   the three-dot exits `1` over 399 paths, 396 of them deletions, and
   `git cat-file -e refs/heads/main:<path>` fails for all 396; of the 3 left standing,
   `docker-compose.founder.yml` and `backend/services/memory_service.py` answer `0` to the two-way diff,
   while `docs/testing.md` answers `1` only because six trunk commits edited it after that merge base,
   and it carries both markers the lane introduced there (`976 of 2000 = 48.8%`,
   `2026-11-12T03:39:50.351Z`) and no longer carries the figure that lane replaced
   (`49.3% over 2,000`, present at the merge base, absent from trunk). Under this condition
   `fusion/stas-510` contributes nothing trunk lacks even at exit `1`; read without it, a lane whose
   whole delivery is a deletion could never satisfy conjunct 4, and no sweep holding this document could
   ever have closed it.
5. `git cherry -v refs/heads/main <lane>` — report the `+` count. Patch-id is **evidence, never a
   conjunct**: this project lands by squash (`mergeStrategy=direct`,
   `directMergeCommitStrategy=always-squash`), so a legitimate landing changes patch-ids by design.

Conjunct 4 is what makes the sweep safe, and conjunct 1 is what keeps the audit trail alive: the tree
decides content, and the card's status decides whether an obligation is still open.

## The substance of conjunct 4, and the three things it does not decide

`git merge-tree --write-tree refs/heads/main <lane>` answers the conjunct in one shot: it merges trunk with
the lane without touching the working tree, prints the resulting tree, and exits `0` on a clean merge. That
printed tree equal to `refs/heads/main^{tree}` is the substance of conjunct 4 — the merge produced nothing
trunk does not already hold. The second operand is named deliberately: trunk's tree, not the lane's merge
base. The same primitive carries a different question in `.changeset/stas-427-absorb-origin-main.md:36`,
where a merge whose committed tree equalled the `merge-tree` of its own parents had nothing picked by hand.

- **A non-zero exit is a conflict, not an identity.** A lane the oracle refuses to merge clean does not
  answer "adds nothing"; it answers "cannot be merged as it stands", and the sweep keeps it. This is the
  honest door for a deletion lane whose paths trunk has since edited: the per-path probe was written
  expecting to carry those lanes, and where trunk has touched them it cannot.
- **Identity does not excuse conjuncts 1 to 3.** It decides content and nothing else. Conjunct 3 still
  demands `commitSha` containment, it has no operand unless finalization recorded the no-op proof reason
  that conjunct 3 names, and the sweep must print that it used that substitution. A lane whose identity
  holds while its own card is still open is delivered work, not deletable work.
- **Identity is neither conditioned nor justified by fast-forwarding.** `git merge-base --is-ancestor`,
  whose one legitimate place in this predicate is conjunct 3's containment test on the finalization commit,
  and `git rev-list --left-right --count` are neither a condition of tree identity nor an argument for it.
  This project lands by squash and finalization deletes the lane's ref after a fast-forward too, so neither
  reachability nor a commit count says whether a lane carries content; this file's closing section already
  records a lane's `left-right` count moving on one trunk with no lane-side action at all.

Measured on 2026-11-28 at trunk `a36a28b5f181f55219a7a0f5e3701f5d2e01c6f4`, whose tree is
`fdec077427713822e5d400ae22a52b6026f3659d`, one no-op lane and one lane carrying content. The two rows
disagree in their verdict by construction, and that disagreement is the point:

- `fusion/stas-510` at tip `777f1b8b5bd317807036c18e257cf7f25b1029cd`: the oracle exits `0` and prints
  `fdec077427713822e5d400ae22a52b6026f3659d`, trunk's own tree — **identity holds**. The screen says the
  opposite: it exits `1` here too, over 399 paths, 396 of them deletions with every probe failing — the
  same figures the block above measured at `4fa3fe0c8`, the quantities being all paths and deleted paths
  respectively. And `git rev-list --left-right --count refs/heads/main...refs/heads/fusion/stas-510`
  prints `16 3`, a non-zero right-hand count sitting on the same row as a full identity. A sweep reading
  the diff and the count calls this a lane with content; the tree says it is a lane that adds nothing.
- `fusion/stas-514` at tip `15d6d395721a8cf5d330691a5b41bd4665483640`: the oracle exits `0` and prints
  `ee15ae03d402550b61a9355d34bf36fa4e8eaecc`, which is not trunk's tree
  `fdec077427713822e5d400ae22a52b6026f3659d` — **identity fails**. The screen exits `1` here as well, over
  5 paths added and 8 modified, so on this row both forms say the lane carries content and the oracle
  simply does not manufacture a false identity.

## Why `commitSha` is the trunk-side commit, and where it is missing

The merger writes the record at `packages/engine/src/merge/merger-ai.ts:3921` as
`commitSha: landedSha`, keeping the lane tip separately in `landedBranchTipSha`, so containment of
`commitSha` in trunk is the right test in this repository — it is not testing whether the lane was
merged, it is testing whether the commit finalization created is reachable from today's trunk. A
no-op finalization at `:4020` writes **no** `commitSha` at all while still stamping
`mergeConfirmed: true`, because the clean-room loop proved the branch has no net diff. That is exactly
the set of lanes where conjunct 3 has no operand, which is why conjunct 4 exists rather than a
substitute invented at sweep time.

## The two rejected variants, each with the row that demonstrates it

- **Over-strict** — "never delete a lane whose `rev-list` right-hand count is non-zero". Measured at
  trunk `982214ee4`, 19 of 46 lanes match that description, including squash-landed and deletable
  ones, so the sweep frees nothing and the disk pressure that motivated it persists.
- **Over-loose** — "deletable whenever `done` and `mergeConfirmed`, or whenever patch-ids match".
  `stas-184` satisfies all three record conjuncts and still held 11 commits trunk did not have; same
  shape for `stas-217`, `stas-232`, `stas-248`. `stas-189` held `mergeConfirmed: true` from a no-op
  proof while carrying 5 commits and a non-empty net diff. Deleting any of those on the strength of
  `done` plus `mergeConfirmed` destroys content. The mirror failure: `stas-117`'s landed commit
  `f346cd00448` was reachable only from `archive/fold-b-cleanup-2026-08-30` and
  `quarantine/stas-137-wrong-trunk-merge`, so `mergeConfirmed: true` does not even imply trunk ever
  contained the commit the record names.

At the census trunk, 5 of 46 lanes were eligible under the declared substitution (`stas-185`, `stas-186`,
`stas-239`, `stas-246`, `stas-252`), 1 conditional, 40 not deletable.

## Three states a sweep must not read as a deletable lane

- **A lane ref can vanish without a sweep.** The engine's own finalization removes the ref of a lane it
  has landed — `fusion/stas-459` was gone as soon as its landing commit `1352e4084` became the trunk
  tip. A census list of lane refs re-read an hour later differs; that is not an anomaly to chase.
- **A card can be complete on disk and invisible to every tool.** `fn_task_show`, `fn_task_list` and
  `fn_task_retry` all resolve through `ACTIVE_TASK_FILTER = deletedAt IS NULL`
  (`packages/core/src/task-store/async/async-persistence.ts:50`), and the reconciler that would
  re-import `.fusion/tasks/<ID>/task.json` refuses at `taskIdExistsAnywhere` because that check counts
  tombstones. Such a card's lane is **not** deletable by a sweep: the ref is then the only holder of
  its commits and no agent can retry or close the card that owns them (measured on `stas-460`, 6
  lane-only commits). The restore lever is the dashboard-API unarchive route, which an operator runs.
- **A lane with no task record at all is not a sweep candidate; it is an escalation.** Conjuncts 1
  through 3 read `column`, `mergeDetails.mergeConfirmed` and `mergeDetails.commitSha` out of
  `task.json`, so when `.fusion/tasks/<ID>/` does not exist the predicate has no operand, and a sweep
  that resolves an unreadable record as `done` deletes content no card can ever re-deliver. Measured
  on 2026-11-16 at trunk `d1a8f75a3`: `fusion/stas-046`, `fusion/stas-126` and `fusion/stas-151` held
  1, 19 and 4 lane-only commits and no task directory. STAS-473's precondition for even discussing
  deletion is a verified bundle stored outside the repository plus an annotated `preserve/<lane>-tip`
  tag, both made before any verdict is written.

## When the question is the board and not the lane: count a card's delivery, not its mentions

A board-truth audit asks the mirror question of a sweep — which open cards does trunk already carry — and the
obvious count answers it wrongly. `git log --grep=STAS-<id> refs/heads/main` matches commit **bodies**, so it
credits a card with commits that merely name it: measured at trunk `4f865da33` on 2026-11-22, `STAS-475` scored
3 mentions and `STAS-492` scored 1, and only one of the 475 hits was its own commit (`96b94c614`) while the 492
hit was `4585c2d24`, STAS-490's delivery, whose body cross-references the drain order that STAS-492 asks about.
Deploy pins are the other inflation source, because a pin body lists what the pin carries. The count that
attributes is anchored to the subject:

```
git log --format='%s' refs/heads/main | grep -cE "^STAS-<id>([ :]|\$)"
```

Read beside `git rev-list --count refs/heads/main..<lane>` and `git diff --quiet refs/heads/main...<lane>`, the
pair separates four states instead of one: delivered and closed; delivered and still open (close it); zero
subject commits (the work never started, do not close it); and ahead > 0 with a subject commit present, which is
a **partial** delivery — the card must stay open, but its stated premises are now false and its next executor
would re-implement what trunk already holds (measured on `STAS-475`: AC1 is `96b94c614`, AC2 to AC4 are nowhere).

The state list above is read on two axes at once, and the three directories `.fusion/tasks/STAS-489/`,
`STAS-490/` and `STAS-491/` are identical on one and split on the other. The first axis is the board: each is
a complete directory with no live row — `fn_task_show` replies `not found` and `fn_task_list` prints no row,
although all three `task.json` files still read `"column":"todo"` — and `STAS-486`, `STAS-496` and
`STAS-498` resolve to `done` in the same read, which is the calibration that proves the absence is real. The
second axis is the shape of the delivery, the only one the state list reads: counted with the subject
expression above at trunk `2c654e3f2`, `STAS-489` scores 0 and is the third state — the work never started —
while `STAS-490` scores 1 (`4585c2d24`) and `STAS-491` scores 2 (`24f33edc6`, `d66b943db`), so both are the
second state, delivered. For those two the `still open` half of that state is carried by the first axis,
which does not hold them: a card with no live row is neither closed nor re-opened by a sweep, so the record
buys only that a later audit does not read their absence as outstanding work. None of the three has a
`fusion/*` lane: the `git for-each-ref` census over `refs/heads/fusion` prints nothing for them, and
`git rev-parse --verify refs/heads/fusion/stas-489` answers `fatal: Needed a single revision`,
so conjunct 4 has no operand and a sweep has nothing to bundle and nothing to delete there.

## Before any deletion, and before any count is written down

Preserve first, then decide: `git bundle create <file> refs/heads/fusion/<lane>` plus an annotated tag
(`git tag archive/fusion-stas-460 refs/heads/fusion/stas-460`) makes either verdict reversible.
A bundle is a file, so its location is part of the act: it lives outside the repository directory (here
under `/home/schindler/evidence/STAS-<id>/`), never as a commit, never as a file inside the tree, and
never as a `.fusion/` file. A thin bundle is only as durable as the repository that holds its
prerequisite — verify with `git bundle verify` and read the reply. Every count quoted from a lane is
void without the trunk SHA it was measured against: trunk moved four times inside a single hour on
2026-11-15 and a lane's `left-right` count changed from `2 6` to `4 6` with no lane-side action at all.
