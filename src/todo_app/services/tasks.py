"""Task use cases: create, read, list, update, delete.

Each function takes a ``UnitOfWork`` (one transaction) and plain arguments, and
returns domain objects. HTTP, JSON and SQL live elsewhere.
"""

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from todo_app.domain.errors import (
    IdempotencyKeyReusedError,
    TaskNotFoundError,
    VersionConflictError,
)
from todo_app.domain.models import Task, TaskSource, TaskStatus
from todo_app.services.ports import StoredResponse, TaskFilter, UnitOfWork


@dataclass(frozen=True, slots=True, kw_only=True)
class NewTask:
    title: str
    description: str | None = None
    status: TaskStatus = TaskStatus.TODO
    due_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Created[T]:
    """A created resource, or the replayed response of an earlier identical request.

    ``class Created[T]`` is Python 3.12+ generic syntax: no ``TypeVar`` needed.
    """

    value: T
    replayed: StoredResponse | None = None


def request_fingerprint(payload: Mapping[str, Any]) -> str:
    """A stable hash of a request body, to detect a reused Idempotency-Key."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


# How long a key replays its first response. After that the key is free, and
# the sweeper deletes the row (jobs.sweep).
IDEMPOTENCY_TTL = timedelta(hours=24)


async def create_task(
    uow: UnitOfWork,
    owner_id: str,
    new: NewTask,
    *,
    idempotency_key: str | None = None,
    render: Callable[[Task], dict[str, object]] | None = None,
) -> Created[Task]:
    """Create a task. With an idempotency key, a retried request is replayed.

    ``render`` turns the task into the response body that is stored for replays;
    the API passes its own serializer so replays are byte-for-byte the same.
    """
    task = Task(
        owner_id=owner_id,
        title=new.title,
        description=new.description,
        status=new.status,
        due_at=new.due_at,
        source=TaskSource.API,
    )
    async with uow:
        if idempotency_key is not None:
            fingerprint = request_fingerprint(
                {
                    "title": new.title,
                    "description": new.description,
                    "status": new.status,
                    "due_at": new.due_at,
                }
            )
            # Reserving the key and creating the task happen in one transaction:
            # either both are saved or neither is. A concurrent request with the
            # same key blocks on the unique index until this one commits.
            stored = await uow.idempotency.reserve(
                owner_id, idempotency_key, fingerprint, ttl=IDEMPOTENCY_TTL
            )
            if stored is not None:
                if stored.request_hash != fingerprint:
                    raise IdempotencyKeyReusedError(idempotency_key)
                return Created(task, replayed=stored)

        await uow.tasks.add(task)
        if idempotency_key is not None and render is not None:
            await uow.idempotency.save_response(
                owner_id, idempotency_key, status_code=201, body=render(task)
            )
        await uow.commit()
    return Created(task)


async def get_task(uow: UnitOfWork, owner_id: str, task_id: UUID) -> Task:
    async with uow:
        task = await uow.tasks.get(owner_id, task_id)
    if task is None:
        raise TaskNotFoundError(task_id)
    return task


@dataclass(frozen=True, slots=True)
class TaskPage:
    items: list[Task]
    next_after: UUID | None


async def list_tasks(
    uow: UnitOfWork,
    owner_id: str,
    filters: TaskFilter,
    *,
    limit: int,
    after: UUID | None = None,
) -> TaskPage:
    async with uow:
        # Fetch one extra row to know whether there is a next page without a
        # separate COUNT query.
        rows = await uow.tasks.page(owner_id, filters, limit=limit + 1, after=after)
    has_more = len(rows) > limit
    items = rows[:limit]
    return TaskPage(items, items[-1].id if has_more else None)


# Fields a client may change with PATCH.
UPDATABLE_FIELDS = frozenset({"title", "description", "status", "due_at"})


async def update_task(
    uow: UnitOfWork,
    owner_id: str,
    task_id: UUID,
    changes: Mapping[str, Any],
    *,
    expected_version: int,
) -> Task:
    """Apply a partial update, if the task is still at ``expected_version``."""
    unknown = changes.keys() - UPDATABLE_FIELDS
    if unknown:
        raise ValueError(f"fields can't be updated: {sorted(unknown)}")

    async with uow:
        current = await uow.tasks.get(owner_id, task_id)
        if current is None:
            raise TaskNotFoundError(task_id)
        if current.version != expected_version:
            raise VersionConflictError(task_id, expected_version)
        updated = current.with_changes(**changes)
        # The read above can race with another writer; the conditional UPDATE
        # (WHERE version = expected) is what actually guarantees no lost update.
        if not await uow.tasks.update(updated, expected_version=expected_version):
            raise VersionConflictError(task_id, expected_version)
        await uow.commit()
    return updated


async def delete_task(uow: UnitOfWork, owner_id: str, task_id: UUID) -> None:
    async with uow:
        if not await uow.tasks.delete(owner_id, task_id):
            raise TaskNotFoundError(task_id)
        await uow.commit()
