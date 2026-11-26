---
"stash": patch
---

The address a locally exec'd turn calls our own API at is never guessed, and a wrong
one dies instead of writing nothing.

**What this closes:** on any compose install, a personal-lane curator read its own API
feed from `localhost` — that is, from its own container — so the pass spent itself and
wrote nothing, and its row could not be told apart from a lane with no backlog. On the
founder's own stack this is why `page_edits` stayed at 0 while the history drain moved,
and it is the half of STAS-457's AC4 that no time ceiling could satisfy: the boundary sat
outside that card's files.

**Measured on that stack after AC1 shipped, so the sentence above is not read as a full
explanation:** the address handover works there now. One dispatched personal-lane pass made
204 requests from the worker container's own IP to the backend and every one answered 200 (a
page read such as `GET /api/v1/pages/<id>` returned `200 OK`, zero connection-refused), and it
still wrote nothing, for a cause this changeset does not fix: that row's smallest priced pass
needs 24257.0 s against the 870 s run ceiling, so the pass reads its whole feed and is cut
(`Curator curation exceeded its run time limit of 870s and left the feed unread`). That ceiling
is STAS-513's subject, not this diff's; what this diff owns is the address, and the address
now answers.

**What was already shipped, and is not repeated here:** `96b94c614` put
`LOCAL_STASH_API_URL: http://backend:3456` on the three celery lanes (`worker`,
`heavy-worker`, `sync-worker`) of `docker-compose.prod.yml`. This changeset adds the fourth
lane and removes the fallback that let the mistake happen at all; the three delivered lines
are untouched and `beat` still carries nothing, because it enqueues work and execs no turn.

**Why a default was the defect:** the setting is what `sprite_service.local_agent_env`
hands the harness as `STASH_URL`, so the endpoint a curator dials is never the curator's
choice — it is one backend setting's value. Its fallback was
`http://localhost:$PORT`, which is right only when the turn and the API share a machine.
In a container `localhost` is that container; a worker has no API to answer, so every read
returned connection-refused, no write happened, and nothing in the row said so. A fallback
that names an address nobody configured is the silent path AGENTS.md forbids.

**What changed:** `LOCAL_STASH_API_URL` is `str | None` and takes its value from
`config.parse_local_stash_api_url()`, which returns the environment verbatim. Before
minting the turn's machine key, `local_agent_env` GETs the address's own unauthenticated
`/health` (5 s, no redirect-following) and raises a `RuntimeError` naming the setting, the
value tried, and what was observed when it is unset, refused, redirected, or answered by
another service. `run_chat` leaves before the turn starts, so the message reaches
`agents.last_run_error` through the existing failure path — the only console an unattended
lane has. `docker-compose.prod.yml` now names the same literal on `backend:`, because
`run_chat` also serves the Telegram and Slack handlers inside that process.

**What was deleted rather than kept:** the `test_stash_url_defaults_to_localhost_for_a_laptop_dev_mode`
case, which asserted the localhost fallback was the contract and so protected the defect
rather than a function; its replacement asserts the parse rule returns `None` when the
variable is absent and the value verbatim when present, and a second case pins the
declaration itself so restoring a default reddens the suite. The `## Unreleased` bullet in
`CHANGELOG.md` that read "the localhost default still covers the dev-laptop case" is
corrected in the same commit — it claimed the contract this card removes, and leaving it
would have left a shipped sentence contradicting the diff.

**What cannot be configured away:** a laptop or any single-machine install outside compose
must set `LOCAL_STASH_API_URL` itself (`http://localhost:3456`); `docs/running-stash.md`
says so where the other pre-start values are listed. `.env.example` and `start.sh`
deliberately stay untouched — no default arrives through a sample file or a script.

**How the tests keep it honest:** `backend/tests/test_local_exec_agent_env.py` now holds
both halves. The AC2 arms use real sockets — a bound-and-closed port for the refusal, a
loopback `ThreadingHTTPServer` for the 200, and the same server 404-ing a path the probe
did not ask for — so no mocked transport can hide a probe that never dials. The AC4 test
parses `docker-compose.prod.yml` as text, derives the celery set from each service's
`command:` line instead of naming lanes by hand, requires the set to be exactly the three
shipped lanes excluding `beat`, and asserts one `LOCAL_STASH_API_URL: http://backend:3456`
per celery lane plus one on `backend:`. Its falsifiability was measured, not asserted:
deleting a celery line, repointing one at `localhost`, deleting the `backend:` line,
deleting the refusal, and restoring the config default each reddened exactly the clause
that owns it.
