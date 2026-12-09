---
"stash": patch
---

The two scoped curator lanes (the shared-wiki curator's external-wiki lane and the
workspace Memory lane) can now run on an endpoint THIS DEPLOYMENT names, resolved ahead
of any account credential.

**What starved:** `scoped_curation_service.require_cross_account_lane` refuses both
scoped lanes for any account with `users.default_local_credential_id` set, because their
inputs come from other accounts and an account default cannot isolate them. On the
founder self-hosted stack that mark is set — the operator ruling of 2026-12-05 keeps it —
so since STAS-511 deployed, the two lanes with the largest backlogs (965364 and 16721
pending events at plan time) skipped every tick with `skipped_no_credential`. There was
no deployment-level model setting to point them at: `backend/config.py` had no local
model endpoint at all, and `agent_auth.account_route` resolved the deployment provider
as `settings.ANTHROPIC_API_KEY` if set, else the account's connected box. The only lever
an operator had was the account mark, and the ruling says that lever stays.

**What is now:** three settings in `backend/config.py`, parsed at import, fail-loud on a
half-configured trio:

- `SCOPED_MODEL_ENDPOINT` — the OpenAI-compatible base URL the deployment answers scoped
  lanes on, carrying its version path exactly like a URL connected in Settings
  (`llm.local_route` appends `/chat/completions`, the probe appends `/models`). Unset is
  a mode, not an error: with no value those lanes resolve the provider exactly as they do
  today, and hosted prod sets none, so hosted behavior is unchanged.
- `SCOPED_MODEL_ID` — required with the endpoint. Which model a server serves is a
  property of that server; a default here would be an invented number arriving as a
  request it cannot serve.
- `SCOPED_MODEL_API_KEY` — optional. A keyless box is a box; nothing is substituted when
  it is absent.

**The precedence, in one place:** `scoped_curation_service.require_route` reads the
deployment endpoint first (`agent_auth.scoped_deployment_route`), before any account
credential — a scoped run never resolves an account-selected box, because the decision
whose servers hold cross-account content is the operator's. The returned route is
`llm.local_route`, so `route_class == "local"` and `costs_platform_tokens is False`: a
run on the operator's own box spends none of the platform's tokens and must not charge
the free curator allowance. `require_cross_account_lane` yields when the deployment names
a box, before the mark is read; otherwise it refuses as before, now with the extracted
`cross_account_refusal` sentence naming `SCOPED_MODEL_ENDPOINT` as one of three ways out.
A configured endpoint that does not answer is a refusal that names it, exactly as the
account default path refuses today: no fallback to `ANTHROPIC_API_KEY`, no fallback to
any account credential, no silent chain (ruling R1's shape, applied one level up). The
knock itself moved into `agent_auth.require_answered_box` so the account box and the
deployment endpoint cannot drift apart in their refusal wording, and
`curator_calibration.key_from_configuration` mirrors the same first branch, or a scoped
run's grant would be priced at `anthropic` while its samples file under `local`.

**The surface:** `GET /api/v1/me/curators` gains a `scoped_lane` block — origin
(`deployment_endpoint`, `deployment_cloud_key`, `account_endpoint`, or `refused`), the
endpoint and model id, an actionable `detail`, and the `inherit_label` sentence the row's
model picker shows. `agent_auth.describe_scoped_lane` is pure and never probes: the page
must not dial a box to render a sentence, and an endpoint reported as answering is not a
promise that it answers — the run still knocks. `test_describe_scoped_lane_agrees_with_require_route`
keeps the describer and the resolver from disagreeing about who is next in line.

**What was rejected:** reading "no `ANTHROPIC_API_KEY`" as "this deployment is single
tenant, so any account box is the deployment box". That infers a trust decision from an
absent key. On a self-hosted stack the account default box can still be a third machine
the workers merely reach. The operator names the endpoint, or the lane does not run.

**Out of scope, by design:** clearing, migrating or overriding
`users.default_local_credential_id`; giving `agent_auth.resolve` (harness, title, ask
lanes) the deployment branch — those lanes carry one account's own content, which its own
mark legitimately governs; the `POST /me/memory/recompute` metering drift (pre-existing
since STAS-511); folder-scoped curators, which keep dialing their row's credential. No
migration, no new column, no new credential row. Rollback is the env: delete
`SCOPED_MODEL_ENDPOINT` and the tree behaves as before this card.

**The operator leg, stated plainly:** setting the trio in the founder stack's `.env` (one
`env_file` covers backend, worker and beat) and restarting those containers is a deploy
action, and the founder value of `SCOPED_MODEL_ID` must be read from a `GET /v1/models`
on the box, never guessed. That half is operator-gated and was not performed by this
card.