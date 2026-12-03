"""Celery application.

One process model:
  - `backend` (uvicorn)         — HTTP API, dispatches tasks via `.delay()`.
  - `worker`  (celery worker)   — executes cheap, bounded tasks (`-Q default`).
  - `heavy worker`              — executes the long-running task families
                                  (`-Q heavy`), see `task_routes`.
  - `viz worker`                — executes the cache warm-up that beat
                                  fires every 300 s (`-Q viz`), so it never
                                  waits for a curator run or makes room for
                                  one.
  - `beat`    (celery beat)     — fires the periodic tasks in `beat_schedule`.

Each task module is added to `include` when it lands. Adding a module to
`include` makes Celery import it on worker startup, which is what triggers
task registration. Importer/exporter tasks live alongside their providers,
not in a central tasks/ directory.

Beat must run as exactly one instance — multiple beat processes will fire
the same scheduled task multiple times.
"""

from celery import Celery
from celery.schedules import crontab
from celery.signals import setup_logging
from kombu import Queue

from .config import settings
from .logging_config import configure_logging


@setup_logging.connect
def _configure_celery_logging(*_: object, **kwargs: object) -> None:
    """Own this process\'s logging, so a worker prints application records the way
    the API process does.

    Celery sends `setup_logging` BEFORE it configures anything, and installs a root
    handler of its own only when no receiver answers
    (`Logging.setup_logging_subsystem`, `if not receivers:`). A receiver therefore
    takes over the process\'s logging completely, which is the point: without one,
    whether a curator\'s guard line is readable in a worker is a property of
    celery\'s boot defaults, and a worker\'s silence would be indistinguishable from
    a silent run. The level arrives through the signal, so `--loglevel` keeps
    working and is not overridden by a hardcoded one.

    Accepted side effect: celery\'s `Worker.on_start` calls `redirect_stdouts` only
    when celery installed the logging itself, so a library `print()` now reaches the
    container\'s stdout directly instead of being re-logged through
    `celery.redirected` at `worker_redirect_stdouts_level`. Both sinks are the
    container\'s log, so both stay visible.
    """
    # Direct index on purpose: celery always passes an int here, and a missing one is
    # a bug worth a traceback rather than a silently wrong level.
    configure_logging(kwargs["loglevel"])


celery = Celery(
    "stash",
    broker=settings.REDIS_URL,
    backend=settings.REDIS_URL,
    include=[
        "backend.tasks.extraction",
        "backend.tasks.clips",
        "backend.tasks.drive_extraction",
        "backend.tasks.embeddings",
        "backend.tasks.enrichment",
        "backend.tasks.link_check",
        "backend.tasks.linear_tickets",
        "backend.tasks.session_titles",
        "backend.tasks.viz",
        "backend.tasks.demo_janitor",
        "backend.tasks.cli_auth",
        "backend.tasks.sources",
        "backend.tasks.agent_schedules",
        "backend.integrations.google.exporters.slides",
        "backend.exports.pdf",
        "backend.exports.pptx",
    ],
)

celery.conf.update(
    task_default_queue="default",
    # Four pools: beat sweeps and cheap tasks on default; slow extraction, exports
    # and agent runs on heavy; source crawls on sync, so extraction retries cannot
    # block syncing; viz cache warm-up on viz.
    task_queues=(
        Queue("default"),
        Queue("heavy"),
        Queue("sync"),
        Queue("viz"),
    ),
    task_routes={
        "backend.tasks.extraction.extract_file_text": {"queue": "heavy"},
        "backend.tasks.drive_extraction.extract_drive_document": {"queue": "heavy"},
        "backend.tasks.clips.process_url_imports": {"queue": "heavy"},
        "backend.tasks.sources.sync_source": {"queue": "sync"},
        "backend.exports.pdf.export_pdf": {"queue": "heavy"},
        "backend.exports.pptx.export_pptx": {"queue": "heavy"},
        "backend.exports.gslides.export_to_google_slides": {"queue": "heavy"},
        "backend.tasks.agent_schedules.run_scheduled_agent": {"queue": "heavy"},
        "backend.tasks.agent_schedules.run_curator_now": {"queue": "heavy"},
        # Parts are curator runs of one window each; they belong on the same lane
        # their parent drain runs on (STAS-461).
        "backend.tasks.agent_schedules.run_curator_part": {"queue": "heavy"},
        # Viz warms caches the request path can recompute itself; it must never
        # hold a slot the curator family runs on.
        "backend.tasks.viz.precompute": {"queue": "viz"},
    },
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    # With `task_acks_late`, the ack only comes when the task finishes, and Redis
    # hides an in-flight message from every other worker for just
    # `visibility_timeout` — its 3600 s default. Once that window lapses the
    # broker re-queues the message of a task that is still alive, and the copy
    # lands on a second worker mid-run. The window therefore has to outlive the
    # longest run a task may legally take, which is the largest per-task
    # `time_limit` the task registry carries: the global `task_time_limit` below
    # bounds only the tasks whose decorator declares none. Upstream's retirement of
    # the evals surface took the 15 decorators that declared their own ceilings with
    # it, so the registry maximum today is that global 1800 s. The window is kept
    # deliberately wider than the current maximum. The pin test
    # `tests/test_celery_visibility_timeout.py` reads that maximum from the registry,
    # so a decorator that outlives this window reddens the build.
    # Accepted trade-off: a task whose worker died now requeues after 2 h instead
    # of 1 h. That is deliberate — these are paid, non-idempotent harness turns,
    # so a duplicate run is worse than a slow retry, and the contended-dispatch
    # guard in `agent_schedules` is the safety net whichever way the broker
    # delivers. Founder fingerprint: schedule 9f0cab42, 2026-10-01 — a requeue at
    # the 60-minute mark landed inside a 5400 s run.
    broker_transport_options={"visibility_timeout": 7200},
    # CPython never returns freed heap to the OS, so a child's RSS only
    # ratchets upward. Recycle any child above ~800MB after it finishes its
    # current task, keeping 2 children + parent under Render's 2GB limit
    # (the box was getting OOM-killed instead, losing in-flight tasks).
    worker_max_memory_per_child=800_000,  # KB
    # Long-running tasks (Playwright renders, zip downloads) shouldn't be
    # cancelled by a soft timeout mid-render. Hard cap at 30 min.
    task_time_limit=1800,
    task_soft_time_limit=1500,
    # Redis is the result backend — GC old results so memory doesn't grow.
    result_expires=86400,
    timezone="UTC",
    enable_utc=True,
    beat_schedule={
        "embedding-reconcile": {
            "task": "backend.tasks.embeddings.reconcile",
            "schedule": 60.0,
        },
        "enrichment-reconcile": {
            "task": "backend.tasks.enrichment.reconcile",
            # Faster than the embedding sweep: a freshly saved bookmark should
            # gain its summary and topics while the user is still looking at it.
            "schedule": 20.0,
        },
        "link-check-reconcile": {
            "task": "backend.tasks.link_check.reconcile",
            # Link rot is slow; a sweep every 30 min drains a large
            # library over days without hammering anyone's origin.
            "schedule": 1800.0,
        },
        "viz-precompute": {
            "task": "backend.tasks.viz.precompute",
            "schedule": 300.0,
        },
        "extraction-enqueue-pending": {
            "task": "backend.tasks.extraction.enqueue_pending",
            "schedule": 60.0,
        },
        "clips-enqueue-pending-url-imports": {
            "task": "backend.tasks.clips.enqueue_pending_url_imports",
            # The import dispatcher is windowed (see tasks/clips.py); a fast
            # sweep is what keeps the window topped up during bulk imports.
            "schedule": 60.0,
        },
        "drive-extraction-enqueue-pending": {
            "task": "backend.tasks.drive_extraction.enqueue_pending",
            "schedule": 60.0,
        },
        "session-title-reconcile": {
            "task": "backend.tasks.session_titles.reconcile_missing",
            "schedule": 60.0,
        },
        "linear-ticket-reconcile": {
            "task": "backend.tasks.linear_tickets.reconcile",
            "schedule": 300.0,
        },
        "github-pr-linear-ticket-reconcile": {
            "task": "backend.tasks.linear_tickets.reconcile_github_prs",
            "schedule": 300.0,
        },
        "demo-janitor-purge-orphans": {
            "task": "backend.tasks.demo_janitor.purge_orphans",
            "schedule": 3600.0,
        },
        "agent-schedules-run-due": {
            "task": "backend.tasks.agent_schedules.run_due",
            "schedule": 60.0,
        },
        "reap-stranded-agent-runs": {
            "task": "backend.tasks.agent_schedules.reap_stranded_runs",
            # The backstop for a run whose worker died without resolving its lane
            # (hard timeout, OOM recycle, SIGKILL): nothing in that process can
            # run, so only a sweep can free the lane. Five minutes on the default
            # queue is the latency floor between a kill and a dispatchable lane —
            # the sweep is one indexed UPDATE, so the cadence costs nothing, and
            # a slower one would mean every stranded lane waits that much longer
            # to be freed.
            "schedule": 300.0,
        },
        "agent-schedules-alert-stale-curators": {
            "task": "backend.tasks.agent_schedules.alert_stale_curators",
            # A crontab, not an interval: interval timers restart from zero on
            # every deploy, and we deploy often enough that a daily interval
            # might never fire. 15:30 UTC is right after the nightly curator
            # window (08:00–11:59 UTC), so a bad night alerts the same morning.
            "schedule": crontab(hour=15, minute=30),
        },
        "sources-alert-stalled": {
            "task": "backend.tasks.sources.alert_stalled_syncs",
            "schedule": 300.0,
        },
        "sources-reconcile-due": {
            "task": "backend.tasks.sources.reconcile_due",
            "schedule": 120.0,
        },
        "sources-reconcile-github-sync-all": {
            "task": "backend.tasks.sources.reconcile_github_sync_all",
            "schedule": 3600.0,
        },
        "cli-auth-cleanup-expired": {
            "task": "backend.tasks.cli_auth.cleanup_expired_sessions",
            "schedule": 300.0,
        },
    },
)


def worker_turn_ceiling_seconds() -> int:
    """Highest per-agent turn ceiling worth offering: the earliest ceiling the
    worker would enforce on that run. A ceiling at or above it can never be
    reached, and a run the worker kills never runs the chore that marks it failed
    and refunds it, so the curator credit it spent stays spent and its lane stays
    'started'. Read from the conf rather than restated, so moving either ceiling
    moves what a curator may be given."""
    return min(celery.conf.task_soft_time_limit, celery.conf.task_time_limit)
