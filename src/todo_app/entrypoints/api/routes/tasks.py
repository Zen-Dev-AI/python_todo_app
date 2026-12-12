"""Task routes: thin. Parse input, call a service, shape the output."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, Query, Response, status
from fastapi.responses import JSONResponse

from todo_app.domain.models import TaskSource, TaskStatus
from todo_app.entrypoints.api.deps import IdempotencyKey, OwnerId, Uow, parse_if_match
from todo_app.entrypoints.api.schemas import (
    Page,
    TaskCreate,
    TaskOut,
    TaskUpdate,
    decode_cursor,
    encode_cursor,
)
from todo_app.services import tasks as service
from todo_app.services.ports import TaskFilter

router = APIRouter(prefix="/v1/tasks", tags=["tasks"])


def _etag(version: int) -> dict[str, str]:
    return {"ETag": f'"{version}"'}


@router.post("", status_code=status.HTTP_201_CREATED, response_model=TaskOut)
async def create_task(
    body: TaskCreate, owner_id: OwnerId, uow: Uow, idempotency_key: IdempotencyKey
) -> JSONResponse:
    result = await service.create_task(
        uow,
        owner_id,
        service.NewTask(**body.model_dump()),
        idempotency_key=idempotency_key,
        render=lambda task: TaskOut.of(task).model_dump(mode="json"),
    )
    if result.replayed is not None:
        version = result.replayed.body.get("version", 1)
        return JSONResponse(
            result.replayed.body,
            status_code=result.replayed.status_code,
            headers={**_etag(int(str(version))), "Idempotent-Replayed": "true"},
        )
    return JSONResponse(
        TaskOut.of(result.value).model_dump(mode="json"),
        status_code=status.HTTP_201_CREATED,
        headers=_etag(result.value.version),
    )


@router.get("")
async def list_tasks(
    owner_id: OwnerId,
    uow: Uow,
    status_: Annotated[TaskStatus | None, Query(alias="status")] = None,
    source: TaskSource | None = None,
    due_before: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: str | None = None,
) -> Page[TaskOut]:
    page = await service.list_tasks(
        uow,
        owner_id,
        TaskFilter(status=status_, source=source, due_before=due_before),
        limit=limit,
        after=decode_cursor(cursor),
    )
    return Page(
        items=[TaskOut.of(t) for t in page.items],
        next_cursor=encode_cursor(page.next_after),
    )


@router.get("/{task_id}")
async def get_task(
    task_id: UUID, owner_id: OwnerId, uow: Uow, response: Response
) -> TaskOut:
    task = await service.get_task(uow, owner_id, task_id)
    response.headers.update(_etag(task.version))
    return TaskOut.of(task)


@router.patch("/{task_id}")
async def update_task(
    task_id: UUID,
    body: TaskUpdate,
    owner_id: OwnerId,
    uow: Uow,
    response: Response,
    if_match: Annotated[str | None, Header()] = None,
) -> TaskOut:
    task = await service.update_task(
        uow,
        owner_id,
        task_id,
        body.model_dump(exclude_unset=True),
        expected_version=parse_if_match(if_match),
    )
    response.headers.update(_etag(task.version))
    return TaskOut.of(task)


@router.delete("/{task_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_task(task_id: UUID, owner_id: OwnerId, uow: Uow) -> None:
    await service.delete_task(uow, owner_id, task_id)
