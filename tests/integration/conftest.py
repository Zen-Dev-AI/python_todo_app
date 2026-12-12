"""Integration fixtures: a real Postgres and Redis per test session.

testcontainers starts throwaway Docker containers on random ports, so tests
never touch the Compose database. The schema is created by running the real
Alembic migrations, which tests them too.
"""

from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from asgi_lifespan import LifespanManager
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncEngine
from testcontainers.community.postgres import PostgresContainer
from testcontainers.community.redis import RedisContainer

from tests.fakes import FakePublisher, MemoryStorage
from todo_app.adapters.db.session import (
    SqlUnitOfWorkFactory,
    create_session_factory,
)
from todo_app.adapters.db.session import create_engine as create_async
from todo_app.config import Settings

ROOT = Path(__file__).resolve().parents[2]
TABLES = "tasks, import_jobs, documents, sources, idempotency_keys"


@pytest.fixture(scope="session")
def postgres_url() -> Iterator[str]:
    with PostgresContainer(
        "postgres:18", username="todo", password="todo", dbname="todo", driver="psycopg"
    ) as pg:
        yield pg.get_connection_url()


@pytest.fixture(scope="session")
def redis_url() -> Iterator[str]:
    with RedisContainer("redis:8") as redis:
        host = redis.get_container_host_ip()
        yield f"redis://{host}:{redis.get_exposed_port(6379)}/0"


def alembic_config(url: str) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.attributes["database_url"] = url
    return config


@pytest.fixture(scope="session")
def migrated(postgres_url: str) -> str:
    command.upgrade(alembic_config(postgres_url), "head")
    return postgres_url


@pytest.fixture
def settings(migrated: str, redis_url: str, tmp_path: Path) -> Settings:
    return Settings(
        env="test",
        database_url=migrated,
        redis_url=redis_url,
        storage_dir=tmp_path / "uploads",
        log_json=False,
        otel_enabled=False,
    )


@pytest.fixture
def clean_db(migrated: str) -> None:
    engine = create_engine(migrated)
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {TABLES} CASCADE"))
    engine.dispose()


@pytest.fixture
async def engine(settings: Settings, clean_db: None) -> AsyncIterator[AsyncEngine]:
    engine = create_async(settings)
    yield engine
    await engine.dispose()


@pytest.fixture
def uow_factory(engine: AsyncEngine) -> SqlUnitOfWorkFactory:
    return SqlUnitOfWorkFactory(create_session_factory(engine))


@pytest.fixture
async def app(
    settings: Settings, clean_db: None, publisher: FakePublisher, storage: MemoryStorage
) -> AsyncIterator[FastAPI]:
    from todo_app.entrypoints.api.app import create_app

    app = create_app(settings)
    # LifespanManager runs startup/shutdown, which httpx's ASGITransport
    # doesn't. Then swap in fakes for the broker and file storage.
    async with LifespanManager(app):
        app.state.container.publisher = publisher
        app.state.container.storage = storage
        yield app


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport, base_url="http://test", headers={"X-User-Id": "alice"}
    ) as client:
        yield client
