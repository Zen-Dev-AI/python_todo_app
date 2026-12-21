"""Celery: the app object, task names, and the job publisher.

The API publishes by task *name* (``send_task``), so it never imports the
worker's task modules, and with them Docling and torch.
"""

from functools import partial

import anyio
from celery import Celery
from kombu.exceptions import KombuError, OperationalError

from todo_app.config import Settings
from todo_app.domain.errors import DependencyUnavailableError
from todo_app.domain.models import ImportJob, JobKind

PARSE_DOCUMENT = "todo.parse_document"
SYNC_SOURCE = "todo.sync_source"
SWEEP_JOBS = "todo.sweep_jobs"
ENQUEUE_DUE_SYNCS = "todo.enqueue_due_syncs"

PARSE_QUEUE = "parse"
SYNC_QUEUE = "sync"

_TASK_FOR_KIND = {
    JobKind.DOCUMENT_PARSE: PARSE_DOCUMENT,
    JobKind.GITHUB_SYNC: SYNC_SOURCE,
}
QUEUE_FOR_KIND = {
    JobKind.DOCUMENT_PARSE: PARSE_QUEUE,
    JobKind.GITHUB_SYNC: SYNC_QUEUE,
}


def create_celery(settings: Settings) -> Celery:
    """A Celery app configured for at-least-once delivery. See docs/design.md §6."""
    app = Celery("todo_app", broker=settings.redis_url)
    app.conf.update(
        # Results live in Postgres (the job table), not in Celery.
        task_ignore_result=True,
        result_backend=None,
        # At-least-once: acknowledge after the task finishes, and requeue the
        # message when the worker process dies mid-task.
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        # Fetch one message at a time: long parse jobs shouldn't be hoarded by
        # one busy worker while another sits idle.
        worker_prefetch_multiplier=1,
        # Redis redelivers an unacknowledged message after this long. It must
        # be longer than every task's hard time_limit (Settings enforces it):
        # then a redelivered message proves its previous holder is gone, which
        # is what lets a redelivery take over a "running" job (jobs.claim).
        broker_transport_options={
            "visibility_timeout": settings.broker_visibility_timeout_s
        },
        broker_connection_retry_on_startup=True,
        # When the broker connection drops, let running tasks finish (Celery 6
        # will cancel them by default). Their ack is lost either way, but the
        # job's outcome is written to Postgres, which is what counts; a
        # redelivered copy finds the job finished and does nothing.
        worker_cancel_long_running_tasks_on_connection_loss=False,
        broker_connection_timeout=settings.broker_publish_timeout_s,
        task_default_queue=SYNC_QUEUE,
        task_routes={
            PARSE_DOCUMENT: {"queue": PARSE_QUEUE},
            SYNC_SOURCE: {"queue": SYNC_QUEUE},
            SWEEP_JOBS: {"queue": SYNC_QUEUE},
            ENQUEUE_DUE_SYNCS: {"queue": SYNC_QUEUE},
        },
        task_serializer="json",
        accept_content=["json"],
        timezone="UTC",
        enable_utc=True,
        # We configure logging ourselves (structlog, JSON).
        worker_hijack_root_logger=False,
        worker_redirect_stdouts=False,
        beat_schedule={
            "sweep-jobs": {"task": SWEEP_JOBS, "schedule": 30.0},
            "enqueue-due-syncs": {"task": ENQUEUE_DUE_SYNCS, "schedule": 60.0},
        },
    )
    return app


class CeleryJobPublisher:
    """Publishes jobs. ``send_task`` blocks on network I/O, so it runs in a thread."""

    def __init__(self, app: Celery, *, timeout_s: float) -> None:
        self._app = app
        self._timeout_s = timeout_s

    async def publish(self, job: ImportJob) -> None:
        send = partial(
            self._app.send_task,
            _TASK_FOR_KIND[job.kind],
            args=[str(job.id)],
            retry=True,
            retry_policy={
                "max_retries": 2,
                "interval_start": 0,
                "interval_step": 0.2,
                "interval_max": 0.5,
            },
        )
        try:
            # fail_after bounds how long the caller waits. The thread itself
            # can't be cancelled, but abandon_on_cancel lets us stop waiting.
            with anyio.fail_after(self._timeout_s):
                await anyio.to_thread.run_sync(send, abandon_on_cancel=True)
        except (TimeoutError, KombuError, OperationalError, OSError) as exc:
            raise DependencyUnavailableError(f"broker unavailable: {exc!r}") from exc

    async def queue_depth(self, kind: JobKind) -> int:
        def depth() -> int:
            # A passive declare asks the broker about an existing queue without
            # creating it; on Redis, message_count is LLEN of the queue's list.
            with self._app.connection_for_read() as conn:
                result = conn.default_channel.queue_declare(
                    queue=QUEUE_FOR_KIND[kind], passive=True
                )
            return int(result.message_count)

        try:
            with anyio.fail_after(self._timeout_s):
                return await anyio.to_thread.run_sync(depth, abandon_on_cancel=True)
        except (TimeoutError, KombuError, OperationalError, OSError) as exc:
            raise DependencyUnavailableError(f"broker unavailable: {exc!r}") from exc
