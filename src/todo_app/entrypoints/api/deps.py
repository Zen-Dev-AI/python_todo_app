"""FastAPI dependencies.

``Depends`` is FastAPI's dependency injection: a route declares what it needs
as a typed parameter, and FastAPI calls the provider for each request. Wrapping
``Depends`` in ``Annotated`` aliases (``OwnerId``, ``Uow``) keeps the route
signatures short and the types honest.
"""

from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Header, Request
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from todo_app.config import Settings
from todo_app.domain.errors import InvalidInputError
from todo_app.services.ports import (
    FileStorage,
    JobPublisher,
    UnitOfWork,
    UnitOfWorkFactory,
)


@dataclass(slots=True, kw_only=True)
class Container:
    """Long-lived objects built once at startup (see ``app.lifespan``)."""

    settings: Settings
    engine: AsyncEngine
    uow_factory: UnitOfWorkFactory
    publisher: JobPublisher
    storage: FileStorage
    redis: Redis


def get_container(request: Request) -> Container:
    container: Container = request.app.state.container
    return container


def get_uow(container: Annotated[Container, Depends(get_container)]) -> UnitOfWork:
    return container.uow_factory()


def get_owner_id(
    x_user_id: Annotated[
        str,
        Header(
            min_length=1,
            max_length=64,
            pattern=r"^[A-Za-z0-9._@-]+$",
            description="Stand-in for authentication: the caller's user ID.",
        ),
    ],
) -> str:
    return x_user_id


def get_idempotency_key(
    idempotency_key: Annotated[
        str | None, Header(max_length=200, description="Makes a POST safe to retry.")
    ] = None,
) -> str | None:
    return idempotency_key


def parse_if_match(if_match: str | None) -> int:
    """Read a version from ``If-Match: "3"`` (or ``W/"3"``)."""
    if if_match is None:
        raise InvalidInputError("If-Match header with the task's version is required")
    value = if_match.strip().removeprefix("W/").strip('"')
    if not value.isdigit():
        raise InvalidInputError(f"invalid If-Match value {if_match!r}")
    return int(value)


ContainerDep = Annotated[Container, Depends(get_container)]
Uow = Annotated[UnitOfWork, Depends(get_uow)]
OwnerId = Annotated[str, Depends(get_owner_id)]
IdempotencyKey = Annotated[str | None, Depends(get_idempotency_key)]
