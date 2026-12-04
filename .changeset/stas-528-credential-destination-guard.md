"stash": patch
---

A model key that Stash stores now rides only to the machine its owner stored it with.

**What users get:** one rule, applied at the one moment the secret leaves the process. When a
turn is prepared for a local model endpoint, the address written into the harness's provider
file is compared with the address stored on that endpoint's own credential row: scheme, host
and port, each parsed, with the scheme's default port filled in. An `https` box and an `http`
box are therefore two destinations even at one host and one port, and `box:11434` and
`box:8080` are two destinations; a case difference is not one, because parsing lowercases the
scheme and the host, so `HTTP://Box:11434` and `http://box:11434` are the same place to dial. A
path difference inside one origin (`/v1` versus `/tunnel/v1`) is not a different destination. An
address that parses to no scheme, no host, or a scheme other than http or https names no
machine at all: it is unknown, and unknown is a refusal that says so
("model endpoint ... names no address to send to") rather than a substitute address, a keyless
run, or a rewritten file. Where the endpoint does resolve but does not answer, that is still the
existing probe's sentence, not this guard's.

**What a tunnel user does instead:** an endpoint row that stores a LAN address while its stored
`models.json` names a tunnel host in front of that same box is now refused when a key is
present, and the refusal names both addresses and the one fix. Put the address you actually
dial on the endpoint itself (reconnect the box at its tunnel URL, so the tunnel URL is what the
credential row stores), or keep the stored file pointed at the box's own address. A keyless
endpoint is unaffected: with no Stash secret in play, a stored file is still written verbatim
exactly as before.

**What was removed:** two behaviours that used to be possible. A keyed endpoint whose stored
provider file named a different origin used to start anyway, with the key exported to the
harness to be sent there; that combination now ends the run with `ProviderNotConfigured` naming
both addresses, which is the class every run lane already reads as "this lane cannot run"
(`sprite_agent_service`, `agent_schedules`, `agent_chat`, `developer`, `files_tree`). And a
stored row whose address parses to no machine used to be written into the provider file and left
for `pi` to fail on; the key is now refused before any file or environment variable exists.
Nothing else moved: `_local_auth` keeps its two `ValueError` refusals for an override that
cannot honour a model or a thinking level, `save_local_models_json` keeps its documented role as
the module-boundary shape check, and `probe_local_endpoint` keeps its signature, its
`follow_redirects=False` and its contract of never reading or writing a stored credential. The
guard is one function called from one place (`require_credential_destination`, called inside
`_local_auth` after the provider file is chosen and before the run is built), so the synthesized
file and a verbatim stored file pass through the same test.

**What this change does not reach, stated as a limit:** an endpoint with no key whose stored file
names another host still sends prompts there, because there is no secret to withhold - that path
is unchanged and is not made safe by this card. And a provider key or OAuth document handed to a
harness (`_byo_auth`) is written into that harness's own home and dialled by that harness against
its own provider; Stash names no address on that path, so this rule does not control it.

**Two mitigations retired, not deferred.** A commit line in this repo's history promises four
security mitigations; measurement says two of them were never built and will not be.

- A "default the gateway endpoint to `localhost:8080`, cloud URL applied by the installer"
  default is retired as never built. On `refs/heads/main`: `git grep -n "8080"` matches two
  files, one a test fixture URL (`http://box-four.lan:8080/v1`) and one a `uv.lock` hash; the
  `settings_audit` table that message names as recording the installer's choice matches nothing
  at all (`rc=1`); and `docker-compose.prod.yml` names `postgres`, `redis`, `backend`, `worker`,
  `heavy-worker`, `sync-worker`, `viz-worker`, `beat`, `frontend` and `caddy`, so there is no
  model-gateway service and no installer to apply a default in. `local_endpoint_doc` says its
  own piece: a value with no honest source is refused rather than defaulted.
- A "drop stored credentials for any host that is not the configured endpoint" sweep is retired
  as never built, and its predicate is not expressible in this schema. `0131_agent_credentials`
  created `user_agent_credentials` as `user_id, provider, kind, secret_enc, created_at`, and no
  revision since added a host, `base_url` or endpoint column (a grep for `add_column` naming any
  of the three across `backend/migrations/versions/` prints nothing): the address lives inside
  the Fernet-encrypted `secret_enc` document, so no SQL can compare it to a stored preference.
  This card adds no migration and deletes no credential: `python3 -m backend.migrations.check_heads`
  reports `migration graph ok: single head 0278` on this lane, unchanged from the base, and
  `0279` is another lane's booked id.
- The remaining two claims are reconciled as follows: "an unresolvable endpoint is unknown" was
  already the rule where an endpoint is dialed (the probe that refuses a box which is not
  answering) and is now implemented at the export seam as well; "send no credential to any other
  host, case included" is implemented here, and the completion seam is pinned by a test that
  drives two real sockets and asserts the second one sees neither a request nor a model listing.

**The number in that commit message is not reproduced here.** Its claim of 13 999 curator calls
and 2 786 failures against a default gateway URL exists in no source reachable from this
checkout. The census ran on the base: `git grep -c "8080"`-style greps aside, `grep -rlF` for
either figure over `refs/heads/main` prints nothing, and the only objects in the repository
holding them are the commit messages themselves (three commits carry that message, reachable
today from `refs/tags/preserve/fusion-stas-511-tip`, from `refs/heads/fusion/stas-511` and from
`refs/heads/stas-511-local-default`). Anyone re-running that grep on this lane will also match
this file and the `CHANGELOG.md` bullet, because this paragraph is the first text in the tree
that repeats the figures. Neither `backend/.env` nor `.env` is configured in this checkout, so
the production database is unreachable from here by any path, and the table that
would have to hold such a count, `agent_run_accounts` (`0278`), records which dispatch resolved,
on which lane, with which outcome, and carries no destination, host or URL column at all. The
guard stands on the codepath it closes and on its tests, not on that figure.
