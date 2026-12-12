"""Celery tasks: thin, synchronous shims around the async services.

Each task receives only a job ID. Everything else is read from Postgres, so a
redelivered or duplicated message is harmless: the claim (queued → running)
lets exactly one worker run it.
"""

import time
from dataclasses import dataclass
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
from todo_app.domain.errors import DocumentParseError, UnsupportedDocumentError
from todo_app.domain.models import JobKind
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


@dataclass(frozen=True, slots=True)
class ParseFailure:
    outcome: str  # for the metrics: "failed" or "timeout"
    code: str
    detail: str
    retryable: bool
    unexpected: bool = False


def _timed_out(exc: BaseException) -> bool:
    """Is a SoftTimeLimitExceeded anywhere in the exception chain?

    Docling catches exceptions inside its pipelines and raises its own
    (``RuntimeError: Pipeline StandardPdfPipeline failed``), so the time limit
    usually arrives wrapped. ``raise X from e`` sets ``__cause__``; raising
    inside an ``except`` block sets ``__context__``. Follow both.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, SoftTimeLimitExceeded):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


def classify_parse_failure(exc: Exception, soft_limit_s: float) -> ParseFailure:
    if _timed_out(exc):
        return ParseFailure(
            outcome="timeout",
            code="parse_timeout",
            detail=f"parsing took longer than {soft_limit_s:g}s",
            retryable=True,
        )
    if isinstance(exc, DocumentParseError | UnsupportedDocumentError):
        # The document itself is bad: trying again gives the same answer.
        return ParseFailure("failed", exc.code, str(exc), retryable=False)
    return ParseFailure(
        "failed",
        "parse_error",
        f"{type(exc).__name__}: {exc}",
        retryable=True,
        unexpected=True,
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
    lease = timedelta(seconds=rt.settings.parse_time_limit_s + 60)
    claimed = rt.run(
        documents.start_parse(
            res.uow_factory,
            res.storage,
            UUID(job_id),
            lease=lease,
            redelivered=_redelivered(self),
        )
    )
    if claimed is None:
        return

    started = time.perf_counter()
    outcome = "succeeded"
    try:
        # Plain synchronous, CPU-bound code: outside the event loop, so the
        # soft time limit (a signal raising SoftTimeLimitExceeded in this
        # thread) interrupts it cleanly.
        tasks = documents.extract_tasks(claimed, rt.parser, res.extractor)
        rt.run(documents.finish_parse(res.uow_factory, claimed, tasks))
    except Exception as exc:
        failure = classify_parse_failure(exc, rt.settings.parse_soft_time_limit_s)
        outcome = failure.outcome
        if failure.unexpected:
            log.exception("parse_failed")
        rt.run(
            jobs.fail(
                res.uow_factory,
                claimed.job,
                error_code=failure.code,
                detail=failure.detail,
                retryable=failure.retryable,
            )
        )
    finally:
        metrics.record_job(
            JobKind.DOCUMENT_PARSE, outcome, time.perf_counter() - started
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
    lease = timedelta(seconds=rt.settings.sync_time_limit_s + 60)
    started = time.perf_counter()
    outcome: str | None = "crashed"
    try:
        outcome = rt.run(
            sources.run_sync(
                res.uow_factory,
                res.issues,
                UUID(job_id),
                lease=lease,
                redelivered=_redelivered(self),
            )
        )
    except Exception:
        # The lease expires and the sweeper retries the job.
        log.exception("sync_crashed")
        raise
    finally:
        if outcome is not None:  # None: not ours to run, nothing to count
            metrics.record_job(
                JobKind.GITHUB_SYNC, outcome, time.perf_counter() - started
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
