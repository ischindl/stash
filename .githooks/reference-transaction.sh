#!/usr/bin/env bash
# Two predicates gate a write to `refs/heads/main`: the trunk may only advance to a commit that
# is built on upstream's trunk, and it may only advance to a commit whose migration graph has
# exactly one head.
#
# Installed by `backend/scripts/install_hooks.py`, which links this file into the repository's
# shared hook directory. Every checkout on this machine runs the same hook, and that is the
# point: `refs/heads/main` is one ref shared by all of them, so a gate some checkouts obey is
# a convention again.
#
# The second predicate, in one paragraph. `backend/scripts/trunk_graph_gate.py` unpacks the
# candidate with `git archive` and reads its `backend/migrations/versions/` as text, applying the
# rules in `backend/migrations/check_heads.py` taken from THIS checkout — never from the
# candidate, whose code is never executed. Alembic imports every version file as a module, so
# asking it for a candidate's heads would run the candidate's code inside a hook that has no
# `--no-verify`; that is why the head is parsed and not computed. It judges only a write to
# $TRUNK, and only in a checkout holding `alembic.ini`, which is every real checkout of this
# repository — booting it reads that file — and no synthetic one. What it refuses is what CI
# refuses: one revision id claimed by two files, a graph without exactly one head, and every
# booking rule of `shipped_revisions.json`. It belongs here because CI runs those same rules on
# `push: branches: [main]`, which is after this write, and on `pull_request`, which this
# repository's operator gates; a lane is therefore green right up to the moment it lands, while
# the boot turns duplicate ids into a broken production boot.
#
# Both predicates refuse on every path a trunk write can arrive on, an operator's hand-run
# `git merge --ff-only` in the checkout holding the branch included, because a gate that honours
# only some paths is a convention again. The one way through is to uninstall it —
# `python backend/scripts/install_hooks.py --uninstall` — a deliberate, visible, reversible act
# by a person. `--no-verify` does not exist for a reference-transaction hook. The pressure this
# gate creates is relieved by renumbering a lane's migration onto the trunk's head, not by
# routing around it.
#
# What it refuses. A trunk that would move to a commit not carrying `origin/main` — the
# engine's squash-merge advance, the absorb job's publish, a hand-run `git merge`, a
# `git update-ref`, a `git push .` into this repository. A lane under `refs/heads/fusion/`
# *created* on a base that is behind the trunk this repository already has — the engine's
# `git worktree add`, which is where a lane's base is chosen. A deleted trunk, which would
# strand every lane based on it.
#
# What it reports instead of refusing, on purpose: a new lane whose base is behind upstream
# *while the trunk is behind upstream too*. Nobody can cut an anchored lane in that state, and
# the lane whose whole job is to clear the upstream debt is cut from exactly that base, so a
# refusal there would lock the repair out of the machine that needs it. reference-transaction
# hooks have no `--no-verify`, so a refusal there is not a deterrent but a wall. The hard gate
# is therefore the trunk ref alone: while `main` cannot advance, no lane can land on it, and
# the unanchored base is named on stderr where the engine's own log will show it.
#
# What it does not refuse at all: writes to an existing lane (commits, rebases, resets). While
# the trunk is unabsorbed every lane is unanchored, so refusing those would freeze the lanes
# already in flight instead of refusing a new mistake. The mistake is visible where the base is
# chosen and where it reaches the trunk, and those are the two writes this gate covers.
#
# It never fetches. A hook that touches the network can hang a merge with no way to cancel it,
# so it judges `refs/remotes/origin/main` exactly as this repository already holds it. `absorb`
# and `check` are the commands that fetch, and both run before a trunk write is reached.
set -uo pipefail

TRUNK=refs/heads/main
GATE=backend/scripts/upstream_gate.py
GRAPH=backend/scripts/trunk_graph_gate.py
ZERO=0000000000000000000000000000000000000000

# git calls this hook up to three times per transaction — `preparing` before anything is
# written, `prepared` once the transaction is staged, `committed` afterwards. Refusing at
# any of them fails the command, and refusing at `preparing` is the one that leaves no
# trace; `aborted` means git already gave up, so there is nothing left to judge.
phase=${1:-}
case $phase in
  preparing | prepared | committed) ;;
  *) exit 0 ;;
esac

# `git worktree add` runs this hook with the new worktree as the working directory, so the
# repository root has to come from git rather than from wherever the caller stood.
root=$(git rev-parse --show-toplevel 2>/dev/null) || {
  echo "upstream-gate: refused a ref write; this hook cannot find a repository root, and an unknown base is not a pass." >&2
  exit 1
}

refuse() { # $1 = ref being written, $2 = the commit it would name, $3 = the gate's own words
  local short
  short=$(git rev-parse --short "$2" 2>/dev/null || printf '%s' "$2")
  {
    echo "upstream-gate: refused to write $1 at $short."
    printf '%s\n' "$3"
    echo "Fix: python -m backend.scripts.upstream_gate absorb"
    echo "Conflicts are resolved in a lane of their own with a reviewer; this gate never picks a side."
  } >&2
  exit 1
}

# The graph refusal is its own because the fix is its own: `refuse` above points at `absorb`,
# and a reader told to absorb upstream when their migration number is taken would be sent to
# the wrong command by the one message that has to be right.
refuse_graph() { # $1 = ref being written, $2 = the commit it would name, $3 = the gate's own words
  local short
  short=$(git rev-parse --short "$2" 2>/dev/null || printf '%s' "$2")
  {
    echo "graph-gate: refused to write $1 at $short."
    printf '%s\n' "$3"
    echo "Fix: renumber this lane's migration onto the trunk's current head — one revision id per"
    echo "file, exactly one head, and shipped_revisions.json booking that head. Then re-check:"
    echo "python backend/migrations/check_heads.py"
    echo "The only way past this gate is to uninstall it: python backend/scripts/install_hooks.py --uninstall"
  } >&2
  exit 1
}

while read -r old new ref; do
  case $ref in
    "$TRUNK") kind=trunk ;;
    refs/heads/fusion/*) kind=lane ;;
    *) continue ;; # HEAD, AUTO_MERGE, refs/stash and every other ref this gate knows nothing about
  esac

  if [ "$new" = "$ZERO" ]; then
    if [ "$kind" = trunk ]; then
      echo "upstream-gate: refused to delete $TRUNK. Every lane on this machine is based on it." >&2
      exit 1
    fi
    continue
  fi

  # A lane is judged where it is born: `old` is all zeros only for a creation, so a commit or
  # a rebase on a lane that already exists is left alone.
  if [ "$kind" = lane ] && [ "$old" != "$ZERO" ]; then
    continue
  fi

  if verdict=$(python3 "$root/$GATE" check --no-fetch "$new" 2>&1); then
    if [ "$kind" = trunk ]; then
      # The rules are read from the checkout that owns the shared hook directory: `.git/hooks/`
      # is inside the common dir, so its parent is the durable checkout and every worktree asks
      # that same one. Never the candidate — the code under judgement does not get to say what
      # is legal. An unresolvable rule source is a refusal, because a gate that silently loses
      # its rules passes everything it was installed to stop.
      common=$(git rev-parse --git-common-dir 2>/dev/null) || common=
      trusted=$(cd "$common/.." && pwd -P 2>/dev/null) || trusted=
      if [ -z "$trusted" ] || [ "$trusted" = / ]; then
        echo "graph-gate: refused to write $ref. This hook cannot find the checkout whose rules it trusts, and an unknown rule source is not a pass." >&2
        exit 1
      fi

      # A checkout holding no `alembic.ini` has no migration chain to break, and the only
      # checkouts shaped that way are the synthetic repositories of
      # `backend/tests/test_upstream_gate.py`: the real one cannot lose the file, since booting
      # it reads it. Applicability is answered from the repository's shape, never from a
      # command-line switch, because a bypass handed to the caller is the bypass this hook has
      # to make impossible.
      if [ -f "$trusted/alembic.ini" ]; then
        if [ ! -f "$trusted/$GRAPH" ]; then
          refuse_graph "$ref" "$new" "$trusted/$GRAPH is not installed there. Reinstall it from the trunk: python backend/scripts/install_hooks.py"
        fi
        if ! graph=$(python3 "$trusted/$GRAPH" "$new" 2>&1); then
          refuse_graph "$ref" "$new" "$graph"
        fi
      fi
    fi
    continue
  fi

  if [ "$kind" = trunk ]; then
    refuse "$ref" "$new" "$verdict"
  fi

  # The lane's base is behind upstream. Is that this lane's mistake, or the trunk's? Asked the
  # only way it can be answered here: does the trunk this repository already holds carry upstream?
  # If it does, this base was chosen below the trunk, and that is the fork-in-the-making this gate
  # exists for. If it does not, nobody can cut an anchored lane right now, so the lane is created
  # and the verdict is reported instead.
  if trunk=$(python3 "$root/$GATE" check --no-fetch "$TRUNK" 2>&1); then
    refuse "$ref" "$new" "$verdict
$TRUNK carries upstream, so this base was chosen below it."
  fi

  # Reported once, at `committed`, because git runs this hook three times per transaction and a
  # warning repeated three times per lane is the chatter that gets a gate uninstalled. It is a
  # warning and not a refusal for the reason stated at the top of this file: the trunk is in the
  # same state, so this base is the debt, not a mistake, and the lane that clears the debt has to
  # be cut from it.
  if [ "$phase" = committed ]; then
    {
      echo "upstream-gate: warning, creating $ref at $(git rev-parse --short "$new" 2>/dev/null || printf '%s' "$new") although its base is not built on origin/main."
      printf '%s\n' "$verdict"
      echo "$TRUNK is in the same state, so no lane can be anchored before the trunk is:"
      printf '%s\n' "$trunk"
      echo "This lane cannot reach $TRUNK until upstream is absorbed: python -m backend.scripts.upstream_gate absorb"
    } >&2
  fi
done

exit 0
