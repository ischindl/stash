# Running Stash

This guide covers the open-source code in this repository: session collection,
persistent knowledge, skills, and the CLI.

## Connect your coding agent to hosted Stash

With [uv](https://docs.astral.sh/uv/) installed, run these commands in an
interactive terminal:

```bash
uv tool install stashai
stash signin
```

`stash signin` authenticates in your browser, then guides you through session
recording, which coding agents to record, and adding Stash instructions to your
current folder. It also offers to import historical conversations in the
background. If you accept, follow progress with `stash import-history --status`.

Recording is on during setup; pause it with `stash stop`. Re-run the wizard with
`stash setup`, or run `stash connect` from another project folder to add Stash
instructions and enable session uploads there. A Git repository is not required.

If you need to install uv as well, the installer handles that and launches signin:

```bash
bash -c "$(curl -fsSL https://joinstash.ai/install)"
```

Ask your coding agent whether it can access Stash, or browse from the CLI:

```bash
stash vfs ls /
stash vfs "rg \"database migration\" /"
```

Run `stash --help` or `stash <command> --help` for command documentation.

## Run from source locally

Install Git, uv, Node.js 20.9 or newer, and Docker with its daemon running.
Ports 3456 and 3457 must be available.

```bash
git clone https://github.com/Fergana-Labs/stash.git
cd stash
uv venv -p 3.12
source .venv/bin/activate
uv pip install -r backend/requirements.txt -r backend/requirements-dev.txt
npm --prefix frontend ci
./start.sh
```

For this setup, leave `DATABASE_URL` and `REDIS_URL` unset in your shell and
repo-root `.env`. The startup script provisions a local Postgres database and
Redis instance, starts the backend and workers, and serves the frontend.
Database migrations run when the backend starts. The script also generates a
durable integration-encryption key in `.env`.

Open <http://localhost:3457/login>. Check the backend from another terminal:

```bash
curl --fail http://localhost:3456/health
```

To connect the released CLI to this local server:

```bash
uv tool install stashai
stash signin --api http://localhost:3456
```

For editable CLI development, run `uv pip install -e .` in the activated virtual
environment. See [Contributing](../CONTRIBUTING.md) for tests and contribution
guidance. Optional provider keys and integration settings are documented in
[.env.example](../.env.example).

## Self-host on a domain

Use a server with Git and Docker Compose, a domain pointing at that server, and
ports 80 and 443 available. The deployment uses prebuilt GHCR images pinned in
[docker-compose.prod.yml](../docker-compose.prod.yml). For older frontend images, see the
[libvips license texts, source, and rebuild instructions](licenses/sharp-libvips.md).

```bash
git clone https://github.com/Fergana-Labs/stash.git
cd stash
cp .env.example .env
```

Before starting:

- Set `POSTGRES_USER`, `POSTGRES_PASSWORD`, and `POSTGRES_DB` in `.env`; replace
  the example database password.
- Set `PUBLIC_URL` and `CORS_ORIGINS` to your frontend origin, such as
  `https://app.example.com`.
- Replace `app.example.com` in [Caddyfile](../Caddyfile) with your domain.
- Configure any optional model providers, file storage, or OAuth integrations
  you intend to use, following `.env.example`.
- Give the curators a model to run on, or they never run: set
  `ANTHROPIC_API_KEY` here, or connect a local model endpoint in Settings after
  your first login. Either one is enough for every curator lane, and the two
  scoped lanes are no exception — the workspace curator, which reads this
  workspace's own memory, and the shared-wiki curator, which reads material mixed
  from every end user and is therefore never handed to a shell-equipped worker.
  With no key set, both resolve the endpoint you connected and complete on it,
  exactly as the project curators do, and they spend none of the monthly allowance
  doing it: what the platform does not pay for is not metered. A key that IS set is
  the provider instead, and a connected endpoint is then never consulted, so a run
  never changes provider halfway through and with it the machine that holds your
  customers' material -- for an account that has marked no default box of its own
  (see the "default model endpoint" bullet below) and for a deployment that names
  `SCOPED_MODEL_ENDPOINT` (see the bullet after it), which are the cases where this
  order is not the whole story. With neither, every scheduled curator skips
  every tick — the backend logs `no runnable model` at WARNING and each curator
  row reads `No model connected` until a model exists.
- An agent or curator turn that runs its shell on your machine dials your own API at
  `LOCAL_STASH_API_URL`, and that setting deliberately has no default: `localhost` is the
  backend only when the turn and the API share one machine, so an address the code invented
  at import time is how a worker container ends up dialing itself — it reads its own feed,
  spends the pass, and writes nothing. The shipped `docker-compose.prod.yml` names
  `http://backend:3456` for every container that can exec a turn (`worker`, `heavy-worker`,
  `sync-worker`, and `backend` itself, where a Telegram or Slack agent turn runs), so a
  compose install needs nothing extra; a backend started outside compose exports the value
  itself, and a dev laptop's own value is `http://localhost:3456`. A lane whose address is
  missing, refused, or answered by some other service now fails its run and its curator row
  names this setting and what it observed, instead of reading like a lane that had nothing
  to curate.
- A local model endpoint asks how large that server's context window is, and stores it
  with the box. Nothing infers the size from a model name and nothing scrapes it off the
  endpoint: the number is the operator's to state, because it is a fact about the other
  machine's own configuration. Upgrading stamps every existing local endpoint row from what
  that row already declared — migration `0275` reads a stored `models.json` override's own
  `contextWindow` where there is one, and stamps the window this build used to claim about
  every box where there is none — so an endpoint that worked before the upgrade is told the
  same size it was told before it. A row whose override cannot be read, or whose window sits
  below the 2048-token floor the service enforces, refuses `alembic upgrade head` naming that
  row's id instead of being clamped to a guess: fix the file or the number and run the upgrade
  again.
- An account can mark one of its connected local endpoints as its **default model
  endpoint** (Settings, Cloud agent model, "Make default box"; the API is
  `PUT /api/v1/me/agent-credentials/default`, and the mark is reported back as
  `default_credential_id`). The mark is one stored pointer on the user row, and while
  it is set it does not merely prefer that box, it switches the platform's provider off
  for that account: its folder and project curator lanes - including those of a scoped
  developer workspace it owns - its agent turns, ask-the-stash, its session titles and
  its memory-demo copy are all completed by that box, and none of them falls
  back to `ANTHROPIC_API_KEY` when the box is not answering. A box that is off is a
  refusal that names the box and the transport's own reason, on every one of those
  lanes, and the curator's tick logs that sentence rather than blaming a key. The box
  cannot be disconnected while it is marked, by the route or by the database. A
  session title asks the same question the same way, so an untitled session of a
  flagged owner keeps its deterministic title while the box is off: the reconcile
  sweep still offers that session, the generator answers with the box's own refusal,
  and no title is ever completed by a cloud provider.
  What the mark does NOT move, and no flag moves it either:
  - Embeddings stay on the deployment's provider chain (OpenAI, then HuggingFace, then
    local, picked at first use by which keys the process holds): the embedder is one
    object built from the process's environment, not a choice a request can make, and
    every vector lands in a `vector(384)` column that accounts share - two providers'
    vectors would have to be comparable inside one column, and they are not. The
    residual is named plainly: on a deployment that holds an `OPENAI_API_KEY` (hosted
    prod does), a flagged account's own content is still embedded through OpenAI even
    though nothing else about that account reaches a cloud provider. Moving it is a
    schema change plus re-embedding every vector in the eight-plus tables that carry
    one, not a flag read.
  - A turn this deployment execs on a cloud computer (`AGENT_EXEC_MODE`, a deployment
    fact no account can change) refuses a marked default outright: a sprite dials the
    stored address and cannot reach a LAN-only box. Run the stack with
    `AGENT_EXEC_MODE=local`, or clear the mark.
  - The two answers that are not one account's to route: the shared-wiki curator's
    external-wiki lane and the workspace Memory lane read material mixed across every
    end user, so they refuse for a flagged account instead of sending other people's
    material to one member's box -- unless the deployment names a box for them with
    `SCOPED_MODEL_ENDPOINT` (the bullet after this list), and the single-sign-on
    business chat has no account behind it at all.
  - Per-token streaming of a tool-using answer stays an Anthropic affordance. A box
    behind the OpenAI wire hands a round back whole, so an account on its own box sees
    each round arrive as one block of text; the tools, their results, and the order they
    arrive in are the same on both.
- The two scoped curator lanes -- the shared-wiki curator's external-wiki lane and
  the workspace Memory lane -- can run on an endpoint THIS DEPLOYMENT names, resolved
  ahead of any account credential: `SCOPED_MODEL_ENDPOINT` (an OpenAI-compatible base
  URL carrying its version path, exactly like a URL connected in Settings),
  `SCOPED_MODEL_ID` (required with it -- which model a server serves is a property of
  that server, and an invented default would be a request it cannot serve), and
  optionally `SCOPED_MODEL_API_KEY` (a keyless box is a box; nothing is substituted
  when it is absent). The trio is all-or-nothing: a half-configured set refuses the
  backend at import. With it set, a scoped run never resolves an account-selected box
  -- the decision whose servers hold cross-account content is the operator's -- and a
  box that is off is a refusal naming the box and the transport's own reason, never a
  fallback to `ANTHROPIC_API_KEY` or to any account credential. A run on the
  deployment's endpoint is not metered against the account's monthly allowance: what
  the platform does not pay for is not metered. The Curators page states which
  provider answers a scoped lane right now and where that answer came from. Unset is a
  mode, not an error: the lanes keep the provider they resolve today, the guard keeps
  refusing a flagged account, and its sentence now names `SCOPED_MODEL_ENDPOINT` as
  the lever. Hosted prod sets none, so hosted behavior is unchanged.
- Leave `STRIPE_SECRET_KEY` unset and this installation evaluates no plan anywhere.
  Billing exists only while that key is set. Without it there is nothing to charge, so
  there is no plan to enforce: no cap on connected accounts, no monthly curator
  allowance, no Pro gate on the curator's catch-up chain, no "upgrade to Pro" sentence,
  and the client is shown neither a plan name nor a run cap. Every account holds the
  unlimited entitlement, which is why running your own curators needs no licence, no
  key, and no Pro grant. The corollary is that `FREE_CURATOR_RUNS_PER_MONTH` and
  `INTERNAL_EMAIL_DOMAINS` are billing knobs: neither one lifts a curator here. The
  allowance refuses nobody whether it reads 10 or 1000, and a domain listed in
  `INTERNAL_EMAIL_DOMAINS` only marks those accounts internal for analytics.
- `FREE_CURATOR_RUNS_PER_MONTH` (default 10) bounds how many runs one curator of
  an account may **work** in a calendar month. It counts the runs that actually
  ran: a tick that stops at a gate — no model connected, nothing new to curate,
  the allowance already spent — consumes its clock slot and spends none of the
  allowance. It sets nothing else, and in particular it does not say how far a
  backlog may be chased: the catch-up chain carries NO bound on the number of
  passes. A bound below what an account adds in a day leaves that account
  permanently behind — the busiest developer wikis take 100-160 passes of a day —
  and a bound derived from a monthly allowance cannot be raised into usefulness
  without becoming a billing change. The chain therefore ends by itself: another
  pass is queued only after one that succeeded, moved a position forward, and left
  input waiting, and every hop re-asks `_chain_permitted`, which is the entitlement.
  Those chase passes are not billed: the chain dispatches with
  `metered=False`, so its passes never raise the month's run count the beat and
  the credit gate look at.
  Metering that chain waits for the first paid tier. Only a lane the platform pays
  tokens for is metered at all: a curator dialling the local endpoint you connected
  runs unmetered, so its allowance is never spent and, with nothing charged, no
  consumption numeral is shown for it. A count the pre-fix code recorded anyway is
  not a metering verdict: migration 0273 lowers the rows past the allowance to the
  runs the month can prove, and the rest roll off when the calendar month turns.
  The rest of this bullet describes an installation that can charge. Where
  `STRIPE_SECRET_KEY` is set, an account past its allowance stops non-Pro curators dead
  mid-backlog: every later tick logs `curator monthly allowance spent` at WARNING, the
  row reads `skipped_credits`, the stale-watermark watchdog names it — runs spent, the
  allowance, and the events still pending — and Settings → Curators states it on the
  row ("N of 10 free runs used this month") instead of reporting a healthy schedule
  that quietly produced nothing; an account with no allowance (Pro, internal, or
  enterprise) is shown no numeral at all. When the allowance is spent *and* no model
  is runnable, the reason reported is the missing model, because that is the one an
  operator can act on. A lane frozen there never drains on its
  own; on an installation that bills, the levers are the allowance, a Pro grant, or
  moving the curator onto the customer's own endpoint, which takes it out of metering.
  On a box with no `STRIPE_SECRET_KEY` none of those three applies and none is needed:
  the allowance never refuses anything, so nothing is ever stamped `skipped_credits` and
  no curator is frozen there. What is left to steer is each curator's own run ceiling.
  Nothing puts a number on how many chase passes a day runs, so what bounds one is the
  endpoint itself: `CURATOR_DRAIN_MAX_CONCURRENT_TURNS` for the parts of a history drain
  and `_MAX_CONCURRENT_SCOPES` inside a single pass. Every chase pass is a real model call
  on your own spend, which is why the watchdog, not a counter, is what reports a lane that
  still fell behind.
- `AGENT_TURN_TIMEOUT_SECONDS` (default 600) is the *default* run ceiling: how
  many seconds one curator run may take before it is cut off and its lane freed.
  A ceiling is a property of a curator, not of the process — Settings → Curators
  gives each one its own "Run ceiling" in seconds, which is what a lane running
  on a slow local model endpoint needs, and clearing it returns that curator to
  this setting. What one pass of that run is handed to read is sized from the wall that number
  resolves to — not the raw ceiling — priced in model turns: the turns the wall can still afford once
  the checkpoint commit has taken its own reserve, times characters-per-measured-turn, floored at the
  loader's 1,024-character smallest batch. Because the
  wall is the ceiling capped by the worker's own task ceiling, no slice is ever sized beyond what the
  worker can let it walk. A ceiling whose wall cannot pay for both the cheapest pass and its own
  commit fails the run loudly and names both prices, rather than draining nothing forever — and the
  number to dial is a CEILING, which is the reserve higher than the wall it becomes: the 1,024-character
  floor costs 334.3 s of wall and the commit wants 30 s of its own, so the wall must reach 364.3 s and
  the ceiling about 394 s at the shipped price. A curator's own number
  bounds both its run and — for any run that is not a drain part — the lock that
  keeps a second run of that curator from starting while the first is still
  going, so the two can never disagree: a lock keyed shorter than the wall would
  expire mid-run and hand the next dispatch a half-finished run. A drain part
  narrows that lock rather than shortening it: the part holds a key of its own
  (`agent-run:<id>:part:<part_id>`) at the same TTL, so several parts of one
  curator run together while an un-parted run still excludes all of them, and what
  bounds how many are live is the endpoint setting below, not this ceiling. Saving a ceiling
  at or above the worker's own task ceiling is refused where it is written — the
  worker would kill such a run before it could record the failure or refund the
  curator credit it had already spent.
- What that ceiling can buy is capped by the worker, and the cap is measured rather than derived:
  with the shipped worker ceilings (`task_soft_time_limit=1500`, `task_time_limit=1800`) the wall
  tops out at 1,470 s, and the highest ceiling the product will actually accept is **1,499** — a
  ceiling of 1,500 or more is refused where it is written, because the worker would kill such a run
  before it could record the failure or refund its credit. The measured pair on the founder's
  personal lane is therefore ceiling 1,499 → wall **1,469 s**, which leaves the wiki-writing phase
  1,427 s against the more than 887 s it was measured needing before any of this was written down.
  What the same wall grants is a separate question and it is answered by the rate in the lane's
  window, not by the ceiling: at the 0,3195 s per character migration 0277 purges (the dearest
  mixed-unit row, wiki writer's seconds included) it bought **3,658 characters**, while at any of
  the lane's own honest readings (0,0585–0,1107 s per character) the wall asks for more than a pass
  may carry and the grant is the declared ceiling, **8,192** — the one case where the clamp logs,
  because there the ceiling bound the pass and the wall did not. The write share comes off the wall
  before either number: `_personal_price_of` prices 1,199 s of the 1,469 and leaves the writer its
  measured 270 s. The read phase is not what needs the room: the same lane's
  digest phases answered in 33 to 57 s while their feeds were priced at up to 1,278 s. Nor is the
  ceiling what makes today's feed readable at all: its leading instant is 4,000 characters, over the
  3,658-character grant the poisoned rate was handing the lane — though no longer over an honest
  one, which is exactly why purging that row moves which instants get skipped — so the skip below
  is what that feed meets either way.
- A personal pass can now be handed a window that opens *after* its watermark, and the material it
  leaves behind is printed. When the leading timestamp group of a feed is by itself bigger than the
  grant the pass' wall pays for — the founder lane was being handed 4,000 characters against a
  grant of 1,784 — that one group is skipped, at most one group per pass, the feed command starts
  just past it, and the commit stands on the last event the pass was actually shown. The forfeit is
  a WARNING, `curation: curator <id> forfeits unread instant <iso> (<n> events, <c> characters):
  it is over the <grant>-character budget one pass can carry, and the watermark will pass it
  unread`, printed once per pass from the read side, so counting those lines counts lost instants;
  a skipped instant is behind the watermark and will never be curated, which is why the line is a
  WARNING and not a debug note. A feed whose leading instant *and* the one behind it are both over
  the grant hands nothing and forfeits nothing, and says `has no passable part` instead — that lane
  is stuck rather than losing history, and the remedy is the ceiling above or a retention decision,
  not a bigger skip. What each phase cost is now one grep too: `curation phase=<phase> agent=…
  session=… seconds=… prompt_chars=… persona_chars=… feed_chars=…` per phase, and
  `curation: personal window agent=… key=… rate=… source=… wall=…s priced_share=…s grant=…
  characters=… events=… until=…` once per personal pass before it reads a character.
- `CURATOR_DRAIN_MAX_CONCURRENT_TURNS` (default 3) is the drain fan-out's one bound: how many of
  one curator's drain turns may be live at ONE endpoint at once — part turns and the compose pass
  together — counted in a Redis claim set keyed by that endpoint, or by the harness's name when the
  platform funds it, so a second worker pointed at the same box cannot widen it. The value is a
  measurement: three rounds on one local endpoint (`model=qwen`, 512 max tokens,
  `thinking_token_budget=2048`) on 2026-11-15 gave 4,8 tok/s aggregate at N=1 with a per-turn wall
  of 107,6 s, and 13,5 tok/s at N=3 with walls of 107,3 / 108,7 / 113,5 s — the latency of one turn
  all but unchanged. The N=6 round of the same session read 52,8 tok/s with walls of 35 to 58 s, and
  it ran on a freer box: it is named here as contaminated, not as an argument for 6. A part the full
  gauge refuses spends no turn and no credit, prints `guard=endpoint_pressure` carrying the gauge
  size and the limit, and hands its slot claim straight back, so the next dispatch takes it the
  moment room frees. What the bound does not do is widen a part's allowance: each part is handed the
  same grant an un-parted run is — the wall less the commit's own 30 s reserve, per turn, neither
  divided nor reused — so a fan-out spends more of the month's turns, never a larger slice per turn.
  The worker pool is a second and often lower supply, reported rather than reconciled: the heavy lane
  runs `--concurrency=2` per replica, so parts can stand ready while the pool works two.
- `CURATOR_DRAIN_PART_HOURS` (default 24) is the other knob and it is a granularity, not a
  measurement: how wide a window one part reads, so a smaller number means more parts and more
  compose work rather than a faster endpoint. Windows also never drift off that granularity: a
  window is opened only once its close has been reached, so every seam stays `from + part_hours`
  from the instant the drain was seeded, and the head of a plan waits for its seam rather than
  opening a window of the leftover minutes. A clamped window is what the live proof caught killing
  a run: the next pass opens from that mid-second seam and part ids name seconds, so it reaches
  for an id the neighbouring slot already spent. Neither knob makes a big backfill quick, and the
  arithmetic is worth stating instead of smoothing: the owner backlog measured from 2026-09-02 to
  2026-11-15 is 4 191 130 events across 549 421 829 characters, about 140M tokens, which at an
  optimistic 50 tok/s aggregate is roughly 32 days of wall. The fan-out trades 162 days for days,
  not for minutes. The one clamped window this lane does allow is a descent's final cell, which
  runs short to the floor instead of re-anchoring the grid, and it cannot repeat the failure above:
  its id names its own close and the floor beneath it is terminal, so no neighbouring slot is
  waiting to spend that second.
- That same number is also the threshold at which a **personal** lane enters drain mode on its
  own. A lane whose oldest un-curated feed event is at or below `now - CURATOR_DRAIN_PART_HOURS`
  is seeded a forward drain at its next dispatch — any dispatch, including the beat's own tick —
  and spends its passes as parts from then on. The question is asked of un-curated material only:
  "is anything older than one window" is true forever, because every curated row stays older than
  one window, so a lane that has curated for years would otherwise be re-judged on ground it has
  already read. The drain is rooted AT that lane's watermark, never at the beginning of the corpus:
  the whole-corpus seed is the developer backfill's, and rooting a lane's own drain at its
  watermark is what keeps it from re-reading — and re-writing — years the wiki already holds.
  A lane that is less than one window behind keeps the plain one-pass watermark path, and says so
  in one INFO line naming the instant it measured and the threshold it failed, so a lane that
  stayed put reads as a decision rather than as a stall. Entering drain mode this way changes no
  rule: `_chain_permitted`'s cost refusal still stops the chain, the seeding tick itself charges
  exactly one run, and the passes the chain then queues are the same unmetered chase passes the
  un-parted path queues — real model calls billed on the operator's own endpoint and key,
  bounded by that endpoint's concurrency rather than by a per-day count.
- The scoped (developer-platform) lane reads its backlog from the newest end backwards, so a
  fresh upload is not queued behind the past. Its run works one **head cell** first — the fresh
  ground above the seam it captured when the run opened — and then descends through cells of
  `CURATOR_DRAIN_PART_HOURS`, publishing each window the moment it finishes it. The bound this
  buys is one dispatch and not one night: a document falls inside the head cell of the next run
  and is read by it, while the committed pass that follows that head is the run's next
  successful pass — so a descent's first run may publish nothing at all and be healthy.
  `drain_through` on such a lane is derived (`max(published, the surviving windows' through)`),
  seeded at the live `curated_through` and never at the seam, because a seam is a guess at the
  newest end and a watermark may only name ground a committed pass read. What a run prints per
  committed window:

  ```bash
  curator descent pass=3 agent=<id> slot=20261114T000000 window=2026-11-14T00:00:00+00:00..2026-11-15T00:00:00+00:00 edge=descent remaining_below=2026-07-15T10:38:03.493000+00:00
  ```

  `edge=` names which end of the descent the pass worked (`head` for the fresh cell above the
  seam, `descent` for a backlog cell), and an extra `empty=1` marks a window published without a
  model turn because the loader's own UNION answered no row inside it.

  `remaining_below=` is the one field an operator acts on: it is the oldest instant this descent
  still owes, so the question to ask of a lane that has run for a week is how far that number has
  fallen per run, and a lane whose `remaining_below=` does not move across two dispatches is not
  descending — read its `guard=` token instead of its calendar. When it reaches the floor the
  descent retires itself, hands the published edge to the watermark, and the lane is incremental
  again with no operator step. Neither the retirement nor the nightly dispatch is decided by how
  many rows exist: reading input publishes it without making it ineligible, so both ask only what
  the lane still OWES — a window still open, a cell below the frontier nobody has cut, or input
  newer than the plan's top. That is what keeps the descent from spending `FREE_CURATOR_RUNS_PER_MONTH`
  on history it has already curated; a lane that has published everything and has no fresh input
  takes the free `skipped_no_changes` tick, and hands its watermark over on the next run that has
  anything to read. To watch one lane: `docker logs <heavy-worker> | grep 'curator
  descent'`, and `grep 'curator descent' | tail -1` for what it still owes.
- Operational alerts stay off unless you finish them: set both `ALERT_SLACK_*`
  variables in `.env` and install the Stash Slack bot into that workspace, so
  the team has a `slack_bot_installs` row and its bot is in the alert channel.
  Two variables with no installed bot raise on every delivery attempt and page
  you nothing. Either way each worker lane names its mode at startup — WARNING
  when this installation sends no operational alerts — and `docker logs
  <worker-lane> | grep 'operational alerts'` shows it.
- Every decision a curator dispatch makes about a turn is one line on the worker
  lane that made it, and each begins `agent schedule:`. A turn names the lane it took
  (`lane=scoped` or `lane=personal`) when it starts and the wall seconds it took when
  it ends. A personal run that commits no pass (a cut, or a turn stopped before it
  finished) still leaves only those two lines as evidence it happened; a personal run that
  commits a drain pass also writes a `curator pass=` line (see below), so a drain that is
  making progress is now visible on the log and not only in the row. Drain parts speak on lines of
  their own instead — `drain part=<id> agent=<id> committed_through=... characters=... wall=...s` for
  a part that committed, with `drain coordinator` and `drain compose` naming the cut and the fold —
  and a part run prints neither `turn started` nor `turn finished`, because those two lines are the
  un-parted run's bracket and a part must not be counted inside it. A pass that spends no turn names the guard
  that refused it with a `guard=` token (`curator_off`, `not_pro`, `no_pending_input`,
  and for a drain part `endpoint_pressure` beside `claim_held`,
  `lane_lock_held`, `needs_auth`, `user_gone` and `slot_absent_or_done`), and a part the run wall cuts
  prints `part_cut_requeue` (its slot claim handed back, the cut counted, the same part re-dispatched
  unmetered) or `part_cut_ceiling` (the counted ceiling reached, so a part that cannot fit its wall
  stops repeating and the slot waits for a real dispatch), and a catch-up chain that stops mid-backlog names the condition
  that ended it (`outcome_not_ran`, `no_progress`) — the cost decision is the one guard
  that answers in both places, on the line that also carries `metered=`, `is_pro=` and
  the verdict. A stop that ends a chain is also written to the row: `chain_stop_guard`
  carries the token and `chain_stop_at` the instant, written by one place
  (`record_chain_stop`) and cleared when the next pass actually starts — so a chained
  lane keeps showing the guard that stopped it until a pass moves — and Settings →
  Curators states the guard on the row that stopped it. Which lane a pass runs on is never a guard: what a chained pass costs is
  the question, and a lane with no workspace simply answers it as an unmetered one. So
  a decline, a chain that finished, and a crash are three different lines. The one
  command that reads them:

  ```bash
  docker compose -f docker-compose.prod.yml logs heavy-worker | grep 'agent schedule:'
  ```

  All five celery programs — `worker`, `heavy-worker`, `sync-worker`, `viz-worker`,
  `beat` — install the same stderr handler the API process installs, at boot, through
  one function in `backend/logging_config.py`, so a record from a worker prints the
  same way one from the API process does and names the module that emitted it:
  `2026-11-15 09:00:00,000 INFO backend.tasks.agent_schedules: agent schedule: …`.
  All five also run with `--loglevel=info`, so an empty window in that log is neither a
  level problem nor a lost record: it means the run never reached a line worth
  printing. Both curator lanes write one `curator pass=` meter line per committed pass,
  which is the line to watch while a backlog drains. A scoped lane that is descending prints its
  window fields on a separate `curator descent` line beside that one (its fields are window edges
  and a debt, not a boundary — see the descent above), and the `curator pass=` line keeps its own
  meaning for both lanes. The scoped line carries the granted
  `budget=`, the calibrated seconds-per-character, and what the pass's own characters
  actually cost (`seconds_per_character=`), so calibration drift reads off the worker log
  without dialing the model. The personal lane prints three lines, and only one of
  them is its calibration row's twin:

  * `agent schedule: personal curator <id> committed through=… characters=… budget=…
    priced_seconds=…` is the committed pass, and its `characters=` and `priced_seconds=` ARE
    the characters and the seconds the calibration row filed — the same measurement, printed
    and filed by one call, so a row can be checked against the log without a database query.
    `priced_seconds=` is deliberately NOT the bracket line's `wall=` (`agent schedule:
    curator <id> turn finished lane=personal wall=…`): the wall is the whole run, wiki writer
    included, and the grant prices only the phase that consumed it. The unit of a personal row
    — committed or cut — is the read phase's seconds over the characters that read bought,
    which `docs/testing.md` states in full.
  * a pass the wall cut commits nothing, so it prints no `characters=` at all: from inside
    its own failure branch it files the GRANT over the seconds its own reading phase spent
    — a price of the read, which can raise a later grant to the 8 192-character ceiling
    and cannot shorten the writer that filled the wall (shielded on the manual path,
    because that branch re-raises).
  * `curator pass=1 agent=… committed_through=… lane=personal` is the DRAIN-rate line, and
    it counts nothing by design: a drain pass is sized by `drain_budget_of`, reports only,
    and never carried a character count. It carries no `budget=` or
    `seconds_per_character=` because the function that prints it knows only the boundary it
    advanced to and the lane it stands on.

  A personal turn a human stopped files no row at all: `RunCeilingExceeded` now says who cut
  the run, and the seconds of a feed somebody abandoned are not what a character costs. That
  run still reports `failed`, still alerts, and teaches the price nothing.

* **Draining one lane now, and what the row's number is allowed to promise.** Settings →
  Curators puts a **Drain now** control on every curator row — workspace, shared-wiki, and
  every project lane alike. One press is one dispatch of the existing task
  (`run_curator_now(full_history=True)`), refused in a fixed order before anything is
  dispatched: an unknown or foreign lane (404), a lane that cannot run (402/503 with the
  guard's own sentence), a spent allowance (402), and a caught-up lane (409 quoting the
  row's own unread number — a full-history press on an empty feed would re-read the whole
  corpus from the beginning). What the press starts is the SAME chain the daily cron
  starts: the cron only STARTS a chain, and a press does not replace it or run beside it
  with a scheduler of its own — the passes that follow re-dispatch themselves (the
  catch-up chain's `countdown=15` hop, or the part coordinator on a planned drain) until
  a guard ends it. A switched-off lane still runs the one pass, and on the chain shapes
  its next hop then stops at `guard=curator_off` — now readable on the row, not only in
  the log.
  The backlog line beside the button carries a projection: `about N min of reading
  projected (not a finish time)`. It is priced over the row's own unread range through
  the grant's own authority (`input_budget`), windowed to 72 hours, and it is display
  state nothing in the chain reads — the lane is still receiving events while it is
  read, so the number is what the backlog costs, never when the lane will be caught up.
  A lane that cannot price itself (no run wall that can buy a pass) says so and keeps
  its count; a row whose wiki names no feed is skipped by name rather than rendered
  blank.

* What every run COST, read from the database rather than from the log. The lines above say
  what a pass is doing while it happens, and they only exist for a pass that got somewhere: a
  run cut by its own wall prints no `characters=`, a lane whose allowance is spent prints a
  warning every tick that the next tick overwrites, and none of it survives log rotation.
  `agent_run_accounts` is the durable half of the same story — one append-only row per run
  resolution, so "what did our wall cuts cost this week" is a query rather than a grep over
  whatever window of the heavy worker's log is still on disk:

  ```bash
  docker compose exec backend python -m backend.scripts.agent_run_cost --weeks 8
  ```

  One line per week, lane and outcome, with `--lane` and `--outcome` to narrow it. Every
  figure prints as `value/N`, where `N` counts the rows that contributed nothing to it: a
  total shown as `-/12` is twelve runs whose cost was never recorded, not twelve free runs.
  Read the `N` before the number. Two facts the table keeps deliberately apart:

  * **The token columns are NULL on every row written today.** Nothing in the product reads a
    provider's usage yet: the personal and part lanes reach the model through the harness,
    which drops the usage block, and the direct `llm.Turn` path carries no token field. An
    endpoint's token bill is therefore not answerable from here, and `input_tokens IS NULL`
    means "no capture seam exists", not "the endpoint is broken". Wall seconds and character
    counts carry the wall-cut question in the meantime, which is the one being asked.
  * **A row with `estimated=true` is an admission, not a measurement.** Migration 0278 carried
    the existing `agents.last_run_*` outcomes in this way, and so does the stranded-run sweep:
    neither was alive to hold a clock, so every measurement on those rows is NULL rather than
    invented. The script groups them apart, and a measured line never absorbs them.

  A declined tick is in here too. A dispatch that finds the lane busy writes nothing to the
  agent row — the run still in flight owns that row and resolves it — but it files its own
  meter row, because the table counts dispatches while the agent row can only hold the newest
  one. That is why a week of nightly overlaps finally reads as a count instead of as nine
  identical warnings in a log nobody opens.

* **Close the fusion task sessions a list names — and only those quiet past the window.** Fusion's
  engine writes `fusion-task-*` sessions but never pushes the `session_end` the server closes on,
  so long-finished tasks read as still running. The repair is a script, not a migration: it closes
  a session only when **both** guards hold — its id is named on the `--task-ids-file` list (bare
  Fusion task ids, one per line) **and** `last_event_at` is older than `--settle-hours` (default
  24). The second guard is the one the operator's 2026-12-06 decision bought: the same id space
  holds the `fusion-Fusion-*` chats, and a chat that went quiet in August is not a finished chat,
  so no id list can reach those families and a timing window alone never closes anything.

  ```bash
  # plan first — prints every close it would land and writes nothing:
  docker compose exec backend python -m backend.scripts.close_fusion_sessions \
    --task-ids-file /tmp/stas550-quiet-task-ids.txt
  # then the write itself, one `upsert_session` close per row, finished_at = last_event_at:
  docker compose exec backend python -m backend.scripts.close_fusion_sessions \
    --task-ids-file /tmp/stas550-quiet-task-ids.txt --apply
  ```

  An apply is data repair on real rows, not a product change: no `session_end` event is written,
  nothing is deleted, and a second run reports `already-closed` on every line and closes 0. The id
  list comes from Fusion and is never generated by the product; a listed id with no session row
  fails the whole run before the first write, and every refusal prints one named reason
  (`deleted`, `already-closed`, `no-last-event-at`, `not-quiet`).

* **Re-run the transcript-copy purge, and release the pseudo project end users.** Two more
  operator passes, both re-runnable and idempotent, both hanging off the same incident: Fusion's
  capture re-sends the whole transcript every tick, so `history_events` holds several copies of
  every event until the engine side stops (RUFU-1361), and the same pusher bound its project key
  (`fusion-proj_<hash>`) as an External Multiplayer end user, handing each project the shared-wiki
  gate its developer never granted.

  ```bash
  # the purge door: prints rows before/after/deleted, the survivor mismatch (must be 0),
  # and the relation size before and after. `--dry-run` counts without deleting.
  docker compose exec backend python -m backend.scripts.purge_transcript_copies
  # the end-user release: plan first, then the write
  docker compose exec backend python -m backend.scripts.unbind_pseudo_project_end_users
  docker compose exec backend python -m backend.scripts.unbind_pseudo_project_end_users --apply
  ```

  The purge door delegates: it resolves the purge migration (`purge_replayed_transcript_copies`,
  STAS-545) by slug and calls the migration's own `purge_copies()`/`survivor_mismatch()`, so the
  DELETE exists once. While that migration is not in the graph the door refuses and names it
  rather than doing nothing; the copies keep arriving until RUFU-1361 lands, which is why the
  door exists at all. It commits per bucket, so a run is interruptible and resumable, and it
  never runs `VACUUM` or `REINDEX` — both are printed as the operator's decision, because
  VACUUM's parallel workers died on the founder container's 64 MB `/dev/shm` in the measured
  attempt. The unbind pass refuses the whole run when any targeted row still carries a `files`
  or `user_sources` binding (that would leave a half-released identity whose private curator
  scope still opens), releases the sessions and the `share_wiki` gate in one transaction, and
  deletes nothing — no row, no folder, no page. The plan's `wiki_folder_id = NULL` is not
  shipped: the column is `NOT NULL` with a foreign key since 0189 and no pending migration
  relaxes it, so the pointer stays and is inert after release; nulling it is a schema change and
  an operator decision for a later card.

```bash
docker compose -f docker-compose.prod.yml config --quiet
docker compose -f docker-compose.prod.yml pull
docker compose -f docker-compose.prod.yml up -d
```

Caddy provisions HTTPS. Open `https://app.example.com/login` using your domain,
then check the backend and connect your CLI:

```bash
curl --fail https://app.example.com/health
uv tool install stashai
stash signin --api https://app.example.com
```

Compose generates and persists the integration-encryption key when
`INTEGRATIONS_ENCRYPTION_KEY` is unset. Set it explicitly if you manage secrets
outside Compose. Inspect startup failures with
`docker compose -f docker-compose.prod.yml logs backend frontend`.

To upgrade, back up your database, review the incoming changes, then run:

```bash
git pull --ff-only
docker compose -f docker-compose.prod.yml pull
docker compose -f docker-compose.prod.yml up -d
```

The localhost Compose override currently references a `collab` service without
an image or build definition and fails configuration validation. Use the local
source setup above for running on localhost.
