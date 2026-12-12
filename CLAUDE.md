Write extremely easy to consume code. Optimize for readability: skimmable, no cleverness, early returns.

> This file is the single source of truth for agent rules in this repo. `AGENTS.md` is a symlink to this file so Codex, OpenCode, and any other AGENTS.md-style tool get the same instructions as Claude Code. Edit this file; never edit AGENTS.md directly.

### Write simple code
We are a startup. Therefore, code simplicity is our most important concern. Please NEVER
 - Add backwards compatibility support of any kind. This includes compatibility shims, aliases, legacy format support, and fallback code paths.
 - Attempt to preserve backwards compatibility when making an edit.
 - Use fallbacks of ANY kind, ANYWHERE, under ANY circumstance. There are no exceptions. This includes UX-saving fallbacks when a primary path fails, default values papered over a missing input (`x or DEFAULT`, `x or stored_value()`), `try/except` that swallows an error and continues, and "if the real source is empty, use this other source" chains. When a required input is absent or a path fails, FAIL LOUD (raise/exit with a clear message) — never silently substitute. A single source of truth with one codepath, always.
 - Support old formats. If a format changes, change it everywhere in one shot.

**Data migrations are allowed** (updated 2026-07: we have real users now). When a schema or format changes, you may — and should — write a one-time migration that carries existing user data forward to the new format, so nobody loses data. This is not a license for backwards compatibility: migrate the data forward in one shot, then delete the old path. The end state is still a single format and one codepath — the migration is just how you get there without stranding what users already have. Everything else above stands: no compatibility shims, no fallbacks, no dual code paths.

Here are some common code patterns that we need you to avoid:
 - Excessive try/catch: only use try/catch when there's a reasonable expectation that the code within might fail during normal usage. Every try/catch that we add adds another codepath that we need to maintain (the catch) and balloons complexity. In general, we follow the concept of "parse, don't validate" from TDD whenever possible. That is, we validate inputs at module boundaries, and within a module, we don't randomly add try/catch everywhere.

 - Unhelpful comments that reiterate what the code does: The point of a comment is to explain information that is not obvious from reading the code. A good rule of thumb: if your comment is an action (eg: sets the diff viewer open state), it is probably a bad comment. If it is a description (eg: the diff viewer state must be synced to our ui interaction server) it is likely a good comment.

### Be self-sufficient
If you are about to ask the user to do something for you, think about whether you can do it yourself.

- **Never ask the user to check logs.** Check them yourself — via running the server with captured output, MCPs for hosted servers, or ngrok inspector (`localhost:4040`).
- **Never speculate about env vars, API keys, or config.** If you need to know whether something is set, check it yourself (e.g. `env | grep`, read `.env`, etc.). Just do it. Do not guess or assume. Do not ask the user. Check it yourself.
- **Never ask the user to test UI**. Use `agent-browser` as the default tool for manual E2E/QA browser checks: click through the changed workflow, inspect the page state, capture screenshots when useful, and check logs yourself. Use existing Playwright tests for scripted regression coverage when the repo already has them or when adding a durable test is part of the task.
- **Never ask permission to kill/restart local processes.** If you need to restart uvicorn, ngrok, or any dev server to make progress, just do it. But scope kills to this worktree: several worktrees run the same stack on this machine, so kill by specific PID or port (`kill <pid>`, `pkill -f "next dev -p 3457"`) — never by bare command pattern (`pkill -f "next dev"`, `pkill -f uvicorn`), which takes down other worktrees' servers.
- **Never retry an `fn extension` call that died with a TaskStore boot timeout.** The sentence `fn extension TaskStore boot timed out after 30000ms` reports how long one boot in this extension host has been running, not how expensive the query was: measured retries re-paid the whole schema work (applySchema read 21651 ms, then 21653 ms) while the reported elapsed grew from 30132 ms to 66144 ms against the same 30000 ms budget. The same verb usually exists on the `fn` CLI, which boots a fresh store and answers in about 2 seconds over the same database, so check `fn task --help` for it (retry, log, move, deps all answer there) instead of burning a second 30 s attempt. Engine defect tracked in RunFusion: RUFU-988 (comment) and RUFU-1398.


### The trunk is only a base while it carries upstream (`origin/main`)

`origin` in this repository is **upstream's** project, not ours (ours is `fork`), so local
`main` is a safe base exactly as long as it already contains `origin/main`. One command answers
that, and its FALSE answer blocks work rather than advising about it:

```
python -m backend.scripts.upstream_gate check        # TRUE/FALSE + both shas + merge base + ahead/behind
python -m backend.scripts.upstream_gate absorb       # merge upstream into main, or refuse loudly
```

The truth is `git merge-base --is-ancestor origin/main <ref>`, always re-fetched — never
`.git/FETCH_HEAD`, which can be days old. `absorb` merges in a scratch worktree and publishes by
compare-and-swap; on conflicts it prints the paths and changes nothing, because picking a side in
someone else's conflict is not this job's to do. Cut lanes from local `main` only. Once the
operator installs it (`python backend/scripts/install_hooks.py`) a `reference-transaction` hook
refuses any advance of `refs/heads/main` that fails the predicate, and refuses a new `fusion/*`
lane only when `main` already carries `origin/main` while that lane's base does not. While `main`
itself is unabsorbed the lane verdict is reported rather than refused: that hook has no
`--no-verify`, and the lane whose job is to clear the debt is cut from exactly that base, so the
hard gate is the trunk ref alone. The same hook holds a second predicate over the same write: the
candidate's `backend/migrations/versions/` must read as exactly one head with no revision id
claimed twice (`backend/scripts/trunk_graph_gate.py`), and it reads the candidate as **text**
because alembic executes the body of every migration file it is asked about. Neither predicate has
a bypass, so the way through either one is `python backend/scripts/install_hooks.py --uninstall`
and the pressure is relieved by renumbering a lane's migration onto the trunk's head. The daily
cadence and the job's forbidden actions are in `docs/upstream-absorb-procedure.md`.

### PR creation is operator-gated (operator directive 2026-08-30)
No agent may open a GitHub PR without the operator's explicit knowledge. Work that
is done merges to local main and stops there: write a PR proposal into the task log,
never run `gh pr create`, unless the operator ordered it for that named task. Closing
or commenting on existing PRs is likewise only on operator order.

### PR hygiene

PR screenshots are optional (requirement waived 2026-08-10). Include them when they genuinely help review; skip the live-stack dance when they don't.
Never commit screenshots, recordings, or other assets that exist only to support a PR description or review thread. Keep those files outside the repo or delete them before staging, then attach/upload them directly to the PR instead.

### Landing hygiene

Trunk is `refs/heads/main`. Name it as that ref and quote it with the SHA read from the ref
itself at that moment — `git rev-parse refs/heads/main` — never as a checkout's `HEAD`, which
can sit detached behind the ref it is named for while the ref moves on without it.

**Pre-landing gate.** Run this block before any landing and before any measurement taken from
a tree. STOP on any mismatch: a tree that fails the gate yields no measurement and no report.

```bash
TREE="${TRUNK_TREE:?the checkout you intend to land from or measure in}"
git rev-parse --verify refs/heads/main  # must print a SHA
git -C "$TREE" rev-parse --abbrev-ref HEAD  # must print main
git -C "$TREE" rev-list --left-right --count refs/heads/main...HEAD  # must print two tab-separated zeros
git -C "$TREE" status --porcelain  # must print NOTHING; any line is a STOP
test -z "$(git -C "$TREE" status --porcelain)"  # failing exit code for a set -e runner
```

The block tests the listing rather than `write-tree` on purpose: unstaged and untracked drift
leaves `write-tree` equal to `HEAD^{tree}`, so an empty listing is what carries cleanliness.

The second predicate is the load-bearing one. A checkout that is not on `main` is a mirror of
trunk, not a source of truth about it, and the count line prints two zeros even for a detached
checkout that holds no branch at all.

- One mechanism moves local trunk for an agent: prove the candidate tip descends from the
  current ref — `git merge-base --is-ancestor refs/heads/main <tip>` exits 0 only when the
  candidate already contains current trunk, which is the direction a forward landing needs.
  Git tests the FIRST operand as the ancestor, so the reversed order proves the opposite:
  that the tip is already inside trunk — where a stale tree sits, and the read that licenses
  moving trunk backwards. Then advance the ref by a compare-and-swap write of `refs/heads/main`
  carrying the expected old value and a reflog reason — the move the engine records as
  `fusion landing: STAS-<id>` is that CAS write alone; the engine has a
  second path below that leaves no such row. Read `git rev-parse refs/heads/main`
  immediately before and immediately after the write; those two SHAs are the proof of a
  landing. A directory's `HEAD` says nothing about a ref.
- The engine's merger advances local trunk by two write paths running concurrently in one
  build, and each path leaves its own record. A compare-and-swap write leaves the reflog row
  `fusion landing: STAS-<id>`, with or without a trailing SHA. The fast-forward merge run in
  the checkout that holds `refs/heads/main` leaves `merge <sha>: Fast-forward` and no card id
  — `merge` has no argument that records a reason. A fast-forward
  landing writes no `fusion landing:` record.
- Which record is the valid proof depends on the path, and the path-independent proof is the
  ref values: `git rev-parse refs/heads/main` immediately before and immediately after the
  move; containment `git merge-base --is-ancestor refs/heads/fusion/<id> refs/heads/main`
  rc=0 for an FF or merge-commit lane, or patch-id equality for a squash or rebase lane (a
  squash finalization deletes the lane ref, so containment cannot run there); and adjacency
  to the owning card's `AI merge: landed <sha>, finalizing task row` entry in
  `.fusion/tasks/STAS-<n>/agent-log.jsonl`, measured +7 s to +38 s after the reflog row on
  both landing paths, the marked `fusion landing:` CAS write and the unmarked fast-forward
  alike, because that proof is path-independent. Time it only on `type:"status"` AND
  `agent:"merger"` rows: the `type:"text"` merger rows crowded around a landing are reflowed
  review markdown, some sitting before the reflog row entirely, and timing those manufactured
  the false lower bound retired here. Read the reflog epoch with `--date=unix`, because the
  epoch in raw `.git/logs/refs/heads/main` is already UTC, the trailing `+0100` is display
  only, and subtracting it inflates every delta by 3600 s. Round a window outward and never
  onto a measured extreme: that epoch is floored to a whole second, so each delta is an
  upper estimate by up to 1 s. This window belongs to `finalizing task row` alone and states
  nothing about the sibling `advanced main` and done rows. An ASCII `task -> done` probe
  matches no merger telemetry row: the log writes that arrow as U+2192 and carries U+2014 in
  the same file, so an ASCII read measures a phantom absence.
  A missing marker on an FF landing is not a failed landing. Commit author and committer
  attribute nobody: this machine holds exactly one git identity, human and engine writes
  alike.
- Never advance the trunk ref from a linked worktree by an unguarded write: no `git branch -f`,
  no message-less `update-ref`, no fetch refspec into the trunk branch, no
  `--ignore-other-worktrees` — and never at all while some worktree holds the trunk branch
  checked out, because card work never happens in the trunk checkout and a held ref belongs to
  that tree. When the ref is held, the write is an operator leg: hand over the exact command
  with its expected-old value.
- Fast-forwarding a checked-out tree is retired as the landing mechanism for agents in this
  repository's local trunk; the engine repository has its own rail and keeps it. The retired
  recipe was a `git merge --ff-only` run by an agent in a trunk tree, and it had somewhere to
  land only while some checkout actually held `refs/heads/main`. Against a detached checkout
  it advances `HEAD` and moves no ref, so it exits 0 and leaves the work unreferenced. The
  loud variant — a branch not at the tip — fails; the quiet variant does the damage. That
  retirement is the agent's contract, not a description of the machine: the engine's own
  fast-forward landing moves a held trunk inside the owning checkout, ref, index and files
  as one unit, refusing a dirty tree — and, as stated above, it leaves no marker.
- Whether the engine's two paths should be unified on one landing write with one marker
  format, or the landing oracle should be redefined as the commit subject for both paths, is
  the operator's open decision. STAS-451 recorded the question here and chose neither.
- Verify every tree the landing touches, on both sides. Where a worktree does hold trunk,
  `status --porcelain` must print nothing on BOTH sides of the move, and clean is two facts, not one: the listing is
  empty AND its `write-tree` equals `HEAD^{tree}`. Read the output — a successful exit code
  proves neither. A landing that reports success while a side is dirty is a failure.
- A landing is the ref move plus the commits it brings — never a hand-picked file copy from
  another worktree, never a bare `commit -a`.
- A trunk checkout dirty with edits you did not make is a STOP-and-report condition: do not
  `commit -a`, `stash`, `reset --hard`, or `clean` them away. First prove per path that the
  content is byte-identical to a previous trunk tip recorded in the trunk's own reflog — zero
  unique content — and only then restore those paths to the current commit with an explicit `--source=HEAD`.
  The flag-less `restore --staged --worktree` names no source, so the command line never says which
  content it restores; `--source=HEAD` does. On git 2.55.0 the flag-less form was measured to exit 0
  and leave index and work tree at HEAD's content — empty `status --porcelain`, on the phantom and
  on a HEAD/index/work-tree three-way split alike — and no other git was measured here, so the
  source is named, not assumed. Nothing lands into a mirror any more, so a mirror's drift is
  stale-mirror noise to be checked out again, never a revert waiting to be committed — which is
  precisely why the gate's tree predicate is mandatory.

STAS-244 wrote this rule while a checkout really did hold `main`, where a message-less ref
write left that tree behind its own ref and the difference read as a huge staged revert of work
that had already landed. That diagnosis and every clause above stand; only the primitive
changed, because the primitive it named no longer has a tree to move.

A landing also ends a lane: the engine's finalization deletes the ref of the lane it landed, so a
lane ref that has vanished is not automatically a sweep's doing. Before a sweep deletes any lane of
its own, it evaluates the measured conjunction in `docs/fusion-lane-sweep-predicate.md` — `done`,
`mergeDetails.mergeConfirmed`, a `commitSha` contained in trunk or the declared no-op landing, and an
empty `git diff --quiet main...lane` — with patch-id reported as evidence and never as a substitute
for the `done` conjunct. Bundle and tag the lane first, so the verdict stays reversible either way.

<!-- stash-context -->
## Stash

This repo uses [Stash](https://joinstash.ai) for your agent Sessions and Files.
Your coding agent has the `stash` CLI on its PATH. Run `stash --help` to see commands.

### What a Skill is

<!-- stash:skill-model -->
A Skill is a *special folder* — one containing a SKILL.md — holding related artifacts
(pages, files, tables) that shares like any folder and gains a public URL when
published. Use one when you're publishing a *collection* of related things together — a
project writeup with its supporting files, a research thread with its sources, a session
transcript frozen as a page plus the files it produced.

A Skill is **not** a wrapper to slap on every single file you happen to share. One-item Skills
clutter Discover and defeat the model. Pick the right tool:

- Share a single file or a folder/project → `stash upload <path> --json`, hand over `app_url` (no Skill).
- Publishing a curated bundle → `stash upload <path> --skill "<title>" --json`.
- Creating a fresh skill → `stash skills create "<name>" --description "<what it holds>" --public --json`.
- Share a coding session → `stash share` (this one), or `stash share --session "<title>"` for another.

Run `stash prompts agent-guidance` to reprint this rule mid-session.

Common reads:
- `stash search "<query>" --json` — full-text search across files, sessions, and connected sources
- `stash vfs "ls /"` — browse your Stash as a filesystem: files, sessions, tables, skills, sources
- `stash vfs "cat '/files/<page>.md'"` — read any page, file, transcript, or source doc
- `stash sessions agents` — who's been active

Browsing and reading your Stash content (files, pages, sessions, tables, skills, connected sources) is
done through the VFS — `stash vfs "<bash>"` (ls/cat/find/grep/tree) — not dedicated read subcommands.

### LLM configuration (server-side)

All LLM calls happen server-side; the plugin never calls Anthropic — it only
uploads transcripts. Ask-the-stash runs a direct Anthropic tool-use loop
(`backend/services/tool_loop.py` — the SDK subprocess runner was deliberately
abandoned; rationale in that file's docstring), and the cloud agent runs
harness CLIs on Fly Sprites.

Two model tiers, configured in `backend/.env`:
- `ANTHROPIC_API_KEY` — required for ask-the-stash.
- `ANTHROPIC_MODEL` — quality tier (default `claude-sonnet-4-6`). Used by
  ask-the-stash.
- `ANTHROPIC_FAST_MODEL` — fast tier (default `claude-haiku-4-5`).

**Embeddings: prod uses OpenAI.** Hosted prod (joinstash.ai) embeds with
OpenAI `text-embedding-3-small` truncated to 384 dims (matching the
`vector(384)` columns), selected because `OPENAI_API_KEY` is set in the Render
environment. The provider is resolved by auto-detection in
`backend/services/embeddings/` (openai → huggingface → local, in that order —
a self-hosting affordance, deliberately added in 96ee3b6f); do not add
`HF_TOKEN` or change embedding env vars in prod without understanding this
chain, and never infer the prod provider from the code alone — it is a
deployment fact (verified via prod worker logs, 2026-08-05).

## Project layout

- `backend/` — FastAPI app (Python 3.12), runs on port `3456`. Migrations via Alembic.
- `frontend/` — Next.js app (the product UI), runs on port `3457`.
- `www/` — Next.js landing page, runs on port `3100`.

## Commands

### Developing the stash CLI
By default `stash` is the released PyPI build (`uv tool` install, self-updating). To develop against this checkout's code instead:
1. Once per checkout: `uv venv -p 3.12 && uv pip install -e .`
2. Per terminal: `source .venv/bin/activate` — your prompt shows `(.venv)` and `stash` now runs this checkout's working tree. New terminals default back to the released CLI.

A verdict belongs to the tree that owns the interpreter, so verify in the tree you changed, in that
tree's own environment. Prove it before trusting it: `head -1 .venv/bin/stash` must name this tree's
interpreter, and `.venv/bin/python -c "import cli, stashai; print(cli.__file__, stashai.__file__)"`
must print paths under it. `stash` on `PATH` is a PyPI release that judges no working tree, and a
`.venv` borrowed from another checkout - including this repo's primary one - judges that checkout.
The full rule, including the pin re-check after a top-up install:
[docs/testing.md](docs/testing.md#which-environment-a-verdict-belongs-to).

### Backend
- Install deps: `uv pip install -r backend/requirements.txt -r backend/requirements-dev.txt`
- Migrate DB: `alembic upgrade head`
- Run server: `uvicorn backend.main:app --host 0.0.0.0 --port 3456 --proxy-headers --forwarded-allow-ips '*'`
- Seed dev data: `python -m backend.scripts.seed_dev` — a demo user + one fake connected source per provider (bypasses OAuth), so the integrations UI, source sharing, and the VFS `/sources` tree are demoable locally. Prints an API key; set it with `localStorage.setItem('stash_token', '<key>')` in the browser console. Refuses to run under Auth0.
- Tests: `pytest`
- Lint (matches CI exactly): `ruff check backend/ cli/ && ruff format --check backend/ cli/`
  - Fix formatting with `ruff format backend/ cli/`. There is no black; ruff is the only linter *and* formatter.

### Frontend (`frontend/`)
- Install: `cd frontend && npm ci`
- Dev: `cd frontend && npm run dev` (port 3457)
- Build: `cd frontend && npm run build`
- Tests: `cd frontend && npm test` (vitest)
- Lint: `cd frontend && npm run lint`
- There is no E2E suite (no playwright config or specs exist); frontend tests are vitest only.

### Landing page (`www/`)
- Install: `cd www && npm ci`
- Dev: `cd www && npm run dev` (port 3100)
- Build: `cd www && npm run build`
- Lint: `cd www && npm run lint`

### Local stack
- One-shot start (db + redis + backend + celery + frontend): `./start.sh`
- App ports are fixed and exclusive per machine: backend 3456, frontend 3457. OAuth redirect URIs are registered against 3456, so there is no way to run the stack on other ports. If a port is taken, `start.sh` fails and prints the holding process: one local stack at a time — kill the holder only if it's yours or a zombie, otherwise wait. Tests, lint, and most dev work don't need the live stack.
- There is no dev docker compose. `./start.sh` is the only local dev path; `docker-compose.prod.yml` is for self-hosters only.

### Deployment (hosted prod — joinstash.ai)
**Merging to `main` deploys to production. There is no separate release step for the hosted app.**

- Hosted prod runs on **Render** (team `Stash`, region oregon), building directly from this repo's Dockerfiles. Every service has `autoDeploy: yes` on `branch: main`, so a commit to `main` triggers a build + deploy within a couple of minutes. Confirm/inspect via the Render MCP (`list_services`, `list_deploys`, `list_logs`) — do not infer deploy state from repo files.
- Services (all `Fergana-Labs/stash`, branch `main`): `stash_backend` (slug `moltchat`, → api.joinstash.ai, `backend/Dockerfile`), `stash_app_frontend`, `stash-celery-worker`, `stash-celery-beat`. `aspose-pptx` is the one service defined in `render.yaml`; the rest are configured in the Render dashboard, so the repo holds no blueprint for them.
- **Migrations run automatically at backend boot** (`backend/database.py` runs `alembic upgrade head`), so a merged migration applies to the prod DB on the next deploy — no manual `alembic` step.
- Prod DB is **Neon** (`stash-prod`, id `little-scene-08473932`), not Render Postgres. Query read-only via the Neon MCP.
- `docker-compose.prod.yml` and the **GHCR images are for self-hosters only** — they are NOT how joinstash.ai deploys. Editing them does not affect prod.
- `publish.yml` (on push to `main`) publishes the **`stashai` CLI to PyPI** on a version bump and builds GHCR release images — this is CLI/self-host distribution, separate from the Render app deploy.

### Publishing and the founder stack (our own deployment)
**Nothing auto-deploys our stack; after any merge to `main`, run `scripts/publish-trunk.sh`.**

- The sentence above describes hosted prod on Render only. Our founder stack moves when a human runs the runbook in `docs/trunk-publish-and-deploy.md`, and `pushAfterMerge` is off, so an unpushed `main` stays on this machine.
- The fork (`ischindl/stash`) is a mirror and a pull-request source, never a line of its own. The script fast-forwards `refs/heads/main` and `refs/heads/deploy/main` by literal refspec, never upstream, never tags, never a force.
- `refs/heads/deploy/main` names the commit whose **image pair** is live on that stack. It moves only to a `main` commit built from a detached worktree, proven against a copy of the founder database, and verified live (`X-Stash-Cli-Latest` equals the version at that ref). Both tags in `docker-compose.founder.yml` name that one commit; `backend/tests/test_founder_deploy_pin.py` reddens the suite when they do not.
- Pull requests stay operator-gated (see the clause above). Never push to `origin`.

# 12-rule template

These rules apply to every task in this project unless explicitly overridden.
Bias: caution over speed on non-trivial work. Use judgment on trivial tasks.

## Rule 1 — Think Before Coding
State assumptions explicitly. If uncertain, ask rather than guess.
Present multiple interpretations when ambiguity exists.
Push back when a simpler approach exists.
Stop when confused. Name what's unclear.

## Rule 2 — Simplicity First
Minimum code that solves the problem. Nothing speculative.
No features beyond what was asked. No abstractions for single-use code.
Test: would a senior engineer say this is overcomplicated? If yes, simplify.

## Rule 3 — Surgical Changes
Touch only what you must. Clean up only your own mess.
Don't "improve" adjacent code, comments, or formatting.
Don't refactor what isn't broken. Match existing style.

## Rule 4 — Goal-Driven Execution
Define success criteria. Loop until verified.
Don't follow steps. Define success and iterate.
Strong success criteria let you loop independently.

## Rule 5 — Use the model only for judgment calls
Use me for: classification, drafting, summarization, extraction.
Do NOT use me for: routing, retries, deterministic transforms.
If code can answer, code answers.

## Rule 6 — Token budgets are not advisory
Per-task: 4,000 tokens. Per-session: 30,000 tokens.
If approaching budget, summarize and start fresh.
Surface the breach. Do not silently overrun.

## Rule 7 — Surface conflicts, don't average them
If two patterns contradict, pick one (more recent / more tested).
Explain why. Flag the other for cleanup.
Don't blend conflicting patterns.

## Rule 8 — Read before you write
Before adding code, read exports, immediate callers, shared utilities.
"Looks orthogonal" is dangerous. If unsure why code is structured a way, ask.

## Rule 9 — Tests verify intent, not just behavior
Tests must encode WHY behavior matters, not just WHAT it does.
A test that can't fail when business logic changes is wrong.

## Rule 10 — Checkpoint after every significant step
Summarize what was done, what's verified, what's left.
Don't continue from a state you can't describe back.
If you lose track, stop and restate.

## Rule 11 — Match the codebase's conventions, even if you disagree
Conformance > taste inside the codebase.
If you genuinely think a convention is harmful, surface it. Don't fork silently.

## Rule 12 — Fail loud
"Completed" is wrong if anything was skipped silently.
"Tests pass" is wrong if any were skipped.
Default to surfacing uncertainty, not hiding it.
