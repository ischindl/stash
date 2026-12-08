"""Close the fusion task sessions a list names — and only those quiet past the window.

    python -m backend.scripts.close_fusion_sessions --task-ids-file /tmp/ids.txt
    python -m backend.scripts.close_fusion_sessions --task-ids-file /tmp/ids.txt --apply

The Fusion engine writes `fusion-task-<id>` sessions but only ever pushes
`task_completion` / `task_failure`, never the `session_end` the server closes on
(`session_service.CLOSE_EVENT_TYPE`), so long-finished tasks read as still
running. This repairs that data — it is not product code, and nothing here runs
automatically: an operator runs it against a list Fusion itself supplies.

A session closes only when BOTH guards hold, neither inferred from the other:

1. **Named.** Its `session_id` equals `TASK_SESSION_PREFIX + <line>` for a bare
   task id on `--task-ids-file`. Exact equality, never a family pattern: the
   same id space holds `fusion-Fusion-<project>` chats and `fusion-mem:*`
   sessions, and a chat that went quiet since August is not a finished chat —
   a timing window alone would close `fusion-Fusion-c5a69b9f0d`, so no line can
   ever reach those families by construction.
2. **Quiet.** `last_event_at` is older than `--settle-hours` (default 24) before
   the cutoff computed once at start.

The close stamps `finished_at = last_event_at` — the row's own last word, never
`now()` — through the one existing write site, `session_service.upsert_session`.
No `session_end` event is written: the close is a row, not a story for the
curator feed. Without `--apply` the run prints its whole plan and writes
nothing. Every refusal prints one named reason (`deleted`, `already-closed`,
`no-last-event-at`, `not-quiet`); a listed id with no row fails the whole run
before the first write, because a list is an instruction, not a suggestion.
"""

from __future__ import annotations

import argparse
import asyncio
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from backend import database
from backend.services import session_service

# The engine's id shape, concatenated and never pattern-matched: the closest a
# list line can come to the chat families is forming `fusion-task-Fusion-...`,
# which is not a row, and a missing id fails the run rather than closing anything.
TASK_SESSION_PREFIX = "fusion-task-"
DEFAULT_SETTLE_HOURS = 24
_TASK_ID = re.compile(r"[A-Za-z0-9._-]+")


def session_id_for(task_id: str) -> str:
    """Validate one bare Fusion task id and return the session id it forms.

    Two spellings of one id are the guess this card exists to refuse: a line
    already carrying the prefix is refused by name instead of being accepted,
    because prefix-detecting a caller's id form is exactly the inference the
    two-guard rule rules out.
    """
    if task_id.startswith(TASK_SESSION_PREFIX):
        raise ValueError(
            f"task id {task_id!r} already carries the {TASK_SESSION_PREFIX!r} prefix; "
            "the file holds bare Fusion task ids, e.g. STAS-505"
        )
    if not _TASK_ID.fullmatch(task_id):
        raise ValueError(
            f"illegal task id line {task_id!r}; a line must be a bare Fusion task id "
            "matching [A-Za-z0-9._-] with no prefix"
        )
    return TASK_SESSION_PREFIX + task_id


def read_task_ids(path: Path) -> list[str]:
    """Read the list into formed session ids, de-duplicated, first-seen order kept.

    A missing path raises FileNotFoundError from `read_text()` — no exists()
    check, no empty-list fallback. An empty result is refused: an empty list is
    not an instruction to close nothing.
    """
    session_ids: list[str] = []
    seen: set[str] = set()
    for raw in path.read_text().splitlines():
        if raw == "":
            continue  # blank lines carry no id
        session_id = session_id_for(raw)
        if session_id not in seen:
            seen.add(session_id)
            session_ids.append(session_id)
    if not session_ids:
        raise ValueError(
            f"no task ids in {path}: an empty list is not an instruction to close nothing"
        )
    return session_ids


def verdict(row: dict, *, cutoff: datetime) -> tuple[str, str]:
    """Pure: one word and the field that proved it, in the fixed precedence.

    Reads exactly `deleted_at`, `finished_at` and `last_event_at` and no other
    key, so a synthesized dict carrying those three is a complete input. No
    clock, no pool, no default that papers over a missing value. For
    `no-last-event-at` the second element is empty: there is no field value to
    print, and inventing one would be the guess this script exists to refuse.
    """
    if row["deleted_at"] is not None:
        return ("deleted", f"deleted_at={row['deleted_at']}")
    if row["finished_at"] is not None:
        return ("already-closed", f"finished_at={row['finished_at']}")
    if row["last_event_at"] is None:
        return ("no-last-event-at", "")
    if row["last_event_at"] >= cutoff:
        return ("not-quiet", f"last_event_at={row['last_event_at']}")
    return ("close", "")


async def fetch_rows(pool, session_ids: list[str]) -> dict[str, list[dict]]:
    """One statement, grouped by session id.

    The read lives in this script because the verdict needs `deleted_at`, which
    `session_service._SELECT_COLS` does not carry; the write stays in the
    service. No `deleted_at IS NULL` filter: a deleted row is reported with its
    reason, never counted as missing.
    """
    rows = await pool.fetch(
        "SELECT id, owner_user_id, session_id, finished_at, last_event_at, deleted_at "
        "FROM sessions WHERE session_id = ANY($1::text[])",
        session_ids,
    )
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        grouped.setdefault(row["session_id"], []).append(dict(row))
    return grouped


async def close_fusion_sessions(
    *, pool, session_ids: list[str], cutoff: datetime, apply: bool
) -> int:
    """Print the plan, then (only with `apply`) close through the one write site.

    The list is resolved and validated completely before the first write: a
    listed id with no row prints every missing id and exits 1 with nothing
    landed. The raise lives here, inside the coroutine, so a test awaiting this
    function observes the real exit code without a second pool.
    """
    rows_by_id = await fetch_rows(pool, session_ids)

    missing = [sid for sid in session_ids if sid not in rows_by_id]
    if missing:
        for session_id in missing:
            print(f"missing {session_id[len(TASK_SESSION_PREFIX) :]}", flush=True)
        print(f"error missing_task_ids={len(missing)}", flush=True)
        raise SystemExit(1)

    print(f"listed={len(session_ids)} unique={len(session_ids)}", flush=True)
    closable = skipped = closed = 0
    for session_id in session_ids:
        for row in rows_by_id[session_id]:
            reason, detail = verdict(row, cutoff=cutoff)
            proof = f" {detail}" if detail else ""
            if reason == "close":
                closable += 1
                # The plan prints every close it would land; only --apply writes.
                print(
                    f"close {session_id} finished_at={row['last_event_at'].isoformat()}",
                    flush=True,
                )
                if apply:
                    await session_service.upsert_session(
                        row["owner_user_id"],
                        row["session_id"],
                        finished_at=row["last_event_at"],
                    )
                    closed += 1
            else:
                skipped += 1
                print(f"skip {session_id} {reason}{proof}", flush=True)
    print(
        f"summary apply={str(apply).lower()} closable={closable} skipped={skipped} closed={closed}",
        flush=True,
    )
    return closed


def _settle_hours(value: str) -> int:
    hours = int(value)
    if hours < 1:
        raise argparse.ArgumentTypeError("--settle-hours must be at least 1")
    return hours


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--task-ids-file",
        type=Path,
        required=True,
        help="file of bare Fusion task ids, one per line, supplied by Fusion",
    )
    parser.add_argument("--settle-hours", type=_settle_hours, default=DEFAULT_SETTLE_HOURS)
    parser.add_argument(
        "--apply", action="store_true", help="write the closes; default prints the plan only"
    )
    return parser


async def _run(session_ids: list[str], cutoff: datetime, apply: bool) -> int:
    await database.init_pool()
    try:
        return await close_fusion_sessions(
            pool=database.get_pool(), session_ids=session_ids, cutoff=cutoff, apply=apply
        )
    finally:
        await database.close_db()


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    session_ids = read_task_ids(args.task_ids_file)
    cutoff = datetime.now(UTC) - timedelta(hours=args.settle_hours)
    # The cutoff is computed once here and passed down: the decision function
    # never reads a clock it did not receive.
    print(
        f"settle_hours={args.settle_hours} cutoff={cutoff.isoformat()} "
        f"apply={str(args.apply).lower()}",
        flush=True,
    )
    # A missing-id SystemExit(1) raised inside the coroutine propagates through
    # the finally in _run; main adds no exit logic of its own.
    asyncio.run(_run(session_ids, cutoff, args.apply))


if __name__ == "__main__":
    main()
