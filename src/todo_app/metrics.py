"""Custom metrics, on top of the HTTP and DB metrics instrumentation gives us.

Uses only the OpenTelemetry *API*: without an SDK configured (tests, telemetry
off), every instrument is a no-op, so code can record unconditionally.
"""

import redis
from opentelemetry import metrics

from todo_app.adapters.queue import PARSE_QUEUE, SYNC_QUEUE
from todo_app.domain.models import JobKind
from todo_app.services.ports import UnitOfWorkFactory

_meter = metrics.get_meter("todo_app")

job_duration = _meter.create_histogram(
    "todo.job.duration",
    unit="s",
    description="Time a worker spent on one job attempt",
    explicit_bucket_boundaries_advisory=[0.1, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300],
)
jobs_finished = _meter.create_counter(
    "todo.job.attempts", description="Job attempts by kind and outcome"
)
jobs_by_status = _meter.create_gauge(
    "todo.jobs",
    description="Jobs in the database by kind and status (active and dead only)",
)
queue_depth = _meter.create_gauge(
    "todo.queue.depth", description="Messages waiting in each Celery queue"
)


def record_job(kind: JobKind, outcome: str, seconds: float) -> None:
    attributes = {"kind": kind.value, "outcome": outcome}
    job_duration.record(seconds, attributes)
    jobs_finished.add(1, attributes)


async def observe_jobs(uow_factory: UnitOfWorkFactory) -> None:
    async with uow_factory() as uow:
        counts = await uow.jobs.count_by_status()
    for (kind, status), count in counts.items():
        jobs_by_status.set(count, {"kind": kind.value, "status": status.value})


def observe_queues(redis_url: str) -> None:
    """Celery's Redis transport keeps each queue as a Redis list named after it."""
    client = redis.Redis.from_url(redis_url, socket_timeout=2, socket_connect_timeout=2)
    try:
        for queue in (PARSE_QUEUE, SYNC_QUEUE):
            queue_depth.set(int(client.llen(queue)), {"queue": queue})  # type: ignore[arg-type]
    finally:
        client.close()
