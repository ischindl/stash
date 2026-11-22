# STAS-495 — a curator pass files a calibration sample only after its route has answered a turn

`input_budget(run wall, price of a character)` is only as honest as the rows `price()` reads.
The scoped lane's pass body caught every failure — `except (Exception, asyncio.CancelledError)`
— and filed `wall / grant` for all of them, including the failures that happened before the
pass had any provider turn at all. A pass whose scope query raised, or whose credential was
refused at the first request, spent milliseconds over a whole grant and filed that quotient as
the cost of a character.

**What those rows did to a grant.** The window is `SAMPLE_WINDOW = 12` rows and `price()`
answers its maximum, so a cheap row cannot lower a price the day it is written. Its work is
tomorrow's: it is the row that displaces a dearer sample when the thirteenth arrives. The
founder ledger shows the arithmetic — one real sample at 0,1825 s per character (4 807
characters over 877 seconds) against eleven siblings at 0,0031–0,0146, twelve to fifty-nine
times cheaper than the pass that actually ran. Once the cheap rows outnumber the window the
maximum they leave behind is one of them, the price falls under what the route costs, the next
grant grows, and the lane walks into the 8 192-character ceiling. A curator whose price is
wrong at the tick after the failure does not get fixed by the next tick; it drains in a
straight line toward a ceiling it cannot fit under.

**The gate.** `llm.Route` now carries `turns_answered`, raised by `run_scope` after each
`model_end` — the one point that knows a provider completion arrived — and `scoped_curation_service.run` snapshots that count when a pass enters its body. The failure handler files its
bound only if the count rose over that pass, so the bound is this pass's and never an earlier
pass's, since the run's ledger is cumulative and shared. A failure before the first answered
turn re-raises and files nothing, which is what the personal lane already does with a turn a
human stopped (`RunCeilingExceeded.by_user`, STAS-499): the seconds spent before a price was
ever set are not evidence about what a character costs.

**What still files a row.** A pass that consumed its turns and was then cut by the wall, the
ceiling, or a provider error commits nothing but still teaches, and its `wall / grant` is a
LOWER bound on the price of a character because the slice was never finished. Such a row can
raise the window's maximum when the pass genuinely was slow and can leave it alone; the
calibration witness pins the first case, where 570 seconds over a 4 500-character grant comes
out at 0,12667 against a 0,12 seed and the next grant is smaller. A row can never inflate a
grant on its own — that direction only ever comes from eviction, which is the defect removed
here. `docs/testing.md` carries the rule, and `test_scoped_curation.py` pins all three shapes:
a credential refused before the first answer files nothing, a pass that died before its first
turn files nothing even after a pass that answered turns, and a pass cut after its turns were
spent files its wall over the grant.
