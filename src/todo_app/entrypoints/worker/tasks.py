"""Celery tasks: thin, synchronous shims around the async services.

Each task receives only a job ID. Everything else is read from Postgres, so a
redelivered or duplicated message is harmless: the claim (queued → running)
lets exactly one worker run it.
"""

from datetime import timedelta
from typing import Any
from uuid import UUID

import structlog
from celery import Task, signals
from celery.exceptions import SoftTimeLimitExceeded

from todo_app import metrics, telemetry
from todo_app.adapters.queue import (
    ENQUEUE_DUE_SYNCS,
    PARSE_DOCUMENT,
    SWEEP_JOBS,
    SYNC_SOURCE,
    create_celery,
)
from todo_app.config import get_settings
from todo_app.entrypoints.worker.runtime import runtime, shutdown
from todo_app.logs import configure_logging
from todo_app.services import documents, jobs, sources

settings = get_settings()
app = create_celery(settings)
log = structlog.stdlib.get_logger(__name__)


# --- Process lifecycle -------------------------------------------------------------


@signals.setup_logging.connect
def _setup_logging(**_: Any) -> None:
    # Connecting to this signal stops Celery from configuring logging itself.
    configure_logging(
        level=settings.log_level,
        json=settings.log_json,
        extra_handlers=telemetry.log_handlers(),
    )


@signals.worker_process_init.connect
def _process_init(**_: Any) -> None:
    # Runs in each forked child. OpenTelemetry's exporters use background
    # threads, which don't survive fork(), so set it up here, after the fork.
    telemetry.setup(settings, service_name=settings.service_name)
    telemetry.instrument_celery()
    configure_logging(
        level=settings.log_level,
        json=settings.log_json,
        extra_handlers=telemetry.log_handlers(),
    )
    rt = runtime()
    if settings.worker_preload_parser:
        rt.preload_parser()


@signals.beat_init.connect
def _beat_init(**_: Any) -> None:
    telemetry.setup(settings, service_name=settings.service_name)
    telemetry.instrument_celery()


@signals.worker_process_shutdown.connect
def _process_shutdown(**_: Any) -> None:
    shutdown()
    telemetry.shutdown()


@signals.task_prerun.connect
def _bind_task(
    task_id: str | None = None, task: Any = None, args: Any = None, **_: Any
) -> None:
    structlog.contextvars.clear_contextvars()
    job_id = args[0] if args else None
    structlog.contextvars.bind_contextvars(
        task_id=task_id, task=getattr(task, "name", None), job_id=job_id
    )


@signals.task_postrun.connect
def _unbind_task(**_: Any) -> None:
    structlog.contextvars.clear_contextvars()


# --- Tasks -----------------------------------------------------------------------


# The job body's own deadline sits this far under the task's soft time limit.
# The deadline is an asyncio timeout, raised inside the coroutine, so the
# attempt is recorded as a timeout. Celery's soft limit is a signal: if it
# lands while the event loop waits on I/O, it escapes the loop and the job is
# left to its lease. It stays as the backstop for code that ignores the
# deadline, such as Docling parsing (CPU-bound: the signal interrupts that).
DEADLINE_MARGIN_S = 5


def _policy(kind: str, *, soft_limit_s: int, hard_limit_s: int) -> jobs.AttemptPolicy:
    return jobs.AttemptPolicy(
        # A lease longer than the hard limit: a live worker never loses it.
        lease=timedelta(seconds=hard_limit_s + 60),
        time_limit_s=soft_limit_s - DEADLINE_MARGIN_S,
        prefix=kind,
        timeout_types=(SoftTimeLimitExceeded, TimeoutError),
        record=metrics.record_job,
    )


def _redelivered(task: Task) -> bool:
    """Did the broker give this message back after its worker process died?"""
    info = task.request.delivery_info or {}
    return bool(info.get("redelivered"))


@app.task(
    bind=True,
    name=PARSE_DOCUMENT,
    soft_time_limit=settings.parse_soft_time_limit_s,
    time_limit=settings.parse_time_limit_s,
)
def parse_document(self: Task, job_id: str) -> None:
    rt = runtime()
    res = rt.resources
    rt.run(
        documents.parse_document(
            res.uow_factory,
            res.storage,
            rt.parser,
            res.extractor,
            UUID(job_id),
            policy=_policy(
                "parse",
                soft_limit_s=rt.settings.parse_soft_time_limit_s,
                hard_limit_s=rt.settings.parse_time_limit_s,
            ),
            redelivered=_redelivered(self),
        )
    )


@app.task(
    bind=True,
    name=SYNC_SOURCE,
    soft_time_limit=settings.sync_soft_time_limit_s,
    time_limit=settings.sync_time_limit_s,
)
def sync_source(self: Task, job_id: str) -> None:
    rt = runtime()
    res = rt.resources
    rt.run(
        sources.run_sync(
            res.uow_factory,
            res.issues,
            UUID(job_id),
            policy=_policy(
                "sync",
                soft_limit_s=rt.settings.sync_soft_time_limit_s,
                hard_limit_s=rt.settings.sync_time_limit_s,
            ),
            redelivered=_redelivered(self),
        )
    )


@app.task(name=SWEEP_JOBS, soft_time_limit=25, time_limit=30)
def sweep_jobs() -> None:
    rt = runtime()
    res = rt.resources
    rt.run(
        jobs.sweep(
            res.uow_factory,
            res.publisher,
            requeue_after=timedelta(seconds=rt.settings.job_requeue_after_s),
        )
    )
    rt.run(metrics.observe_jobs(res.uow_factory))
    metrics.observe_queues(rt.settings.redis_url)


@app.task(name=ENQUEUE_DUE_SYNCS, soft_time_limit=50, time_limit=55)
def enqueue_due_syncs() -> None:
    rt = runtime()
    res = rt.resources
    rt.run(
        sources.enqueue_due_syncs(
            res.uow_factory,
            res.publisher,
            interval=timedelta(minutes=rt.settings.sync_interval_minutes),
            max_attempts=rt.settings.job_max_attempts,
            grace=timedelta(seconds=rt.settings.job_publish_grace_s),
        )
    )
