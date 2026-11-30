"""What the run lanes cost, per week, in one question rather than a log grep.

    python -m backend.scripts.agent_run_cost --weeks 8

The operator's question this answers is "what did our wall cuts cost this week",
and until `agent_run_accounts` the only answer was a grep over whatever window of
`stash-heavy-worker-1`'s logs had not rotated. This reads the meter instead: one
SELECT, printed as one line per week/lane/outcome.

Read-only and loud about what it does not know. Every column is printed beside the
count of rows that contributed nothing to it, because `sum()` skips NULLs — a week
whose token total prints `-` while `tokens_missing=12` is a week with nothing
captured, not a week that ran for free. The token columns are empty on every row
today: no capture seam fills them, so the honest answer about an endpoint's token
bill is that the product never recorded it.

Nothing here charges, backfills, or repairs. `--lane` and `--outcome` narrow the
same single statement rather than switching to a second query.
"""

import argparse
import asyncio

from backend import database
from backend.services import agent_run_accounts

# Printed in the header's column order, with the count that qualifies each figure.
# A sum and its missing-count are one fact and are printed as one cell: "1234/1"
# means twelve hundred and thirty-four from the rows that answered, and one row that
# did not.
_MEASURED = (
    "wall_seconds",
    "characters_handed",
    "characters_read",
    "input_tokens",
    "output_tokens",
)


def _cell(rows_total: int, total, missing: int) -> str:
    """One figure with its hole beside it, and never a zero standing in for one.

    An all-NULL group sums to NULL, which prints as `-`: the aggregate says what the
    table says, and a reader never has to guess whether a `0` was measured or merely
    unrecorded. A float keeps two decimals for the same reason — a gate skip costs
    0.03 s, and a one-decimal grid prints it as `0.0`, the same glyph the
    table refuses to invent for a run it never measured.
    """
    if total is None and missing == rows_total:
        return f"-/{missing}"
    shown = str(round(total, 2)) if isinstance(total, float) else total
    return f"{shown}/{missing}"


def _rows(entries: list[dict]) -> list[str]:
    lines = []
    for entry in entries:
        cells = " ".join(
            f"{name}={_cell(entry['runs'], entry[name], entry[f'{name}_missing'])}"
            for name in _MEASURED
        )
        lines.append(
            f"{entry['week']:%Y-%m-%d} {entry['lane']:<8} {entry['outcome']:<7} "
            f"estimated={str(entry['estimated']).lower():<5} "
            f"runs={entry['runs']:<4} cut={entry['cut_runs']:<4} "
            f"committed={entry['committed_runs']:<4} {cells}"
        )
    return lines


async def run(args) -> None:
    await database.init_pool()
    try:
        entries = await agent_run_accounts.weekly_cost(weeks=args.weeks)
    finally:
        await database.close_db()

    if args.lane:
        entries = [entry for entry in entries if entry["lane"] == args.lane]
    if args.outcome:
        entries = [entry for entry in entries if entry["outcome"] == args.outcome]

    if not entries:
        print(f"no run accounts in the last {args.weeks} week(s)")
        return

    print(f"run cost, last {args.weeks} week(s); `figure/rows-that-do-not-know-it`")
    print("\n".join(_rows(entries)))
    estimated = sum(entry["runs"] for entry in entries if entry["estimated"])
    if estimated:
        print(
            f"{estimated} row(s) above are estimates: they were carried in by migration "
            "0278 or flipped by the stranded-run sweep, and never held a clock. They are "
            "grouped separately and are never part of a measured line."
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--weeks", type=int, default=8, help="how far back to look")
    parser.add_argument("--lane", choices=("personal", "scoped", "part", "agent"))
    parser.add_argument("--outcome", choices=("ran", "failed", "skipped"))
    args = parser.parse_args()
    if args.weeks < 1:
        parser.error("weeks must be at least 1")
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
