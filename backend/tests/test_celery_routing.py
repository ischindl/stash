"""Separate source syncs from expensive work: anything that can hold a worker slot for
minutes routes to "heavy", so the beat sweeps and cheap tasks on "default"
never queue behind it. The X token keep-fresh cadence is the sharpest thing
this protects: its 45-min refresh_margin only rotates tokens pre-expiry if
the keep-fresh tick actually runs ~every 30 minutes, and a starved queue
silently reverts X to post-expiry reactive refresh."""

import re
from pathlib import Path

from backend.celery_app import celery
from backend.exports.pdf import export_pdf
from backend.exports.pptx import export_pptx
from backend.integrations.google.exporters.slides import export_to_google_slides
from backend.tasks.agent_schedules import run_curator_now, run_curator_part, run_scheduled_agent
from backend.tasks.clips import process_url_imports
from backend.tasks.drive_extraction import extract_drive_document
from backend.tasks.extraction import extract_file_text
from backend.tasks.sources import sync_source
from backend.tasks.viz import precompute

REPO_ROOT = Path(__file__).resolve().parents[2]

HEAVY_TASKS = {
    extract_file_text.name,
    extract_drive_document.name,
    process_url_imports.name,
    export_pdf.name,
    export_pptx.name,
    export_to_google_slides.name,
    run_scheduled_agent.name,
    run_curator_now.name,
    run_curator_part.name,
}

# The curator family owns `heavy` alone. Viz cache warm-up runs on its own pool,
# which is VIZ_TASKS below.
VIZ_TASKS = {precompute.name}


def test_heavy_tasks_route_off_the_default_queue():
    # Route keys are matched by name at dispatch time, so importing the real
    # task objects above also pins the names against typos and renames.
    routes = celery.conf.task_routes
    assert set(routes) == HEAVY_TASKS | VIZ_TASKS | {sync_source.name}
    assert routes[sync_source.name] == {"queue": "sync"}
    for task_name in VIZ_TASKS:
        assert routes[task_name] == {"queue": "viz"}
    for task_name in HEAVY_TASKS:
        assert routes[task_name] == {"queue": "heavy"}


def test_no_beat_task_shares_the_curator_lane():
    # Stated as the invariant, not inherited from a task list: a beat dispatch
    # must never queue behind a curator run, because a scheduled turn is the
    # product and a cache warm-up is a latency nicety. The expensive one still
    # runs every 300 s, just on its own lane, so this is not a request to stop
    # warming the viz caches.
    beat_tasks = {entry["task"] for entry in celery.conf.beat_schedule.values()}
    assert beat_tasks & HEAVY_TASKS == set()
    assert beat_tasks & VIZ_TASKS == {precompute.name}
    # The same invariant read off the routing rather than off the task list
    # above: dropping a name from HEAVY_TASKS empties the assertion over the
    # sets and says nothing about where a dispatch actually lands.
    routed_to_heavy = {n for n, r in celery.conf.task_routes.items() if r.get("queue") == "heavy"}
    assert beat_tasks & routed_to_heavy == set()


def test_bare_worker_consumes_declared_queues():
    # A worker started without -Q consumes exactly the queues declared in
    # task_queues. If "heavy" is missing here, a worker whose command
    # predates the split strands every routed task the moment routing ships.
    # A queue declared here and consumed by no launcher is not broken, it is
    # silent, and only the deployment knows which of the two it is.
    assert {q.name for q in celery.conf.task_queues} == {"default", "heavy", "sync", "viz"}


QUEUE_FLAG = re.compile(r'-Q"?,?\s+"?([A-Za-z0-9,_-]+)')


def _consumed_queues(path: Path) -> set[str]:
    """Every queue named by a `-Q` flag in a launcher, commas split."""
    found: set[str] = set()
    for match in QUEUE_FLAG.finditer(path.read_text()):
        found.update(match.group(1).split(","))
    return found


def test_every_declared_queue_is_consumed_by_a_launcher():
    """Routing to a queue nobody boots a consumer for is the silent half of this
    contract: the task is accepted, published, and never executed.

    Both repo launchers must cover the declared set. The hosted Render worker
    service has no blueprint in this repo (render.yaml says so), so it is an
    operator read, named in the card's report and not provable here.
    """
    declared = {q.name for q in celery.conf.task_queues}
    assert _consumed_queues(REPO_ROOT / "start.sh") == declared
    assert _consumed_queues(REPO_ROOT / "docker-compose.prod.yml") == declared
