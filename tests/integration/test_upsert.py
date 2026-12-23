"""Upserting more tasks than fit in one Postgres statement."""

from dataclasses import replace
from datetime import UTC, datetime

import pytest

from todo_app.adapters.db.session import SqlUnitOfWorkFactory
from todo_app.domain.models import Task, TaskSource, new_id
from todo_app.services.ports import TaskFilter, UpsertStats

pytestmark = pytest.mark.anyio

# 12 columns each: 72,000 parameters, past Postgres's 65,535 per statement.
COUNT = 6_000


def make_tasks() -> list[Task]:
    now = datetime(2026, 12, 1, tzinfo=UTC)
    return [
        Task(
            owner_id="alice",
            title=f"Issue {n}",
            source=TaskSource.GITHUB,
            external_key=f"github:acme/api:{n}",
            created_at=now,
            updated_at=now,
        )
        for n in range(COUNT)
    ]


async def test_a_large_upsert_is_split_and_counted_as_one(
    uow_factory: SqlUnitOfWorkFactory,
) -> None:
    tasks = make_tasks()
    async with uow_factory() as uow:
        assert await uow.tasks.upsert_external(tasks) == UpsertStats(COUNT, 0, 0)
        await uow.commit()

    # Changed, unchanged and new rows, spread over the whole list.
    again = [
        replace(t, title="Edited") if n % 3 == 0 else t for n, t in enumerate(tasks)
    ]
    new = replace(tasks[0], id=new_id(), external_key="github:acme/api:new")
    async with uow_factory() as uow:
        stats = await uow.tasks.upsert_external([*again, new])
        await uow.commit()
    assert stats == UpsertStats(created=1, updated=2_000, unchanged=4_000)


async def test_a_large_upsert_is_all_or_nothing(
    uow_factory: SqlUnitOfWorkFactory,
) -> None:
    async with uow_factory() as uow:
        await uow.tasks.upsert_external(make_tasks())  # no commit
    async with uow_factory() as uow:
        assert await uow.tasks.page("alice", TaskFilter(), limit=1, after=None) == []
