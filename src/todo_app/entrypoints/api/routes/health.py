"""Liveness and readiness probes.

- ``/healthz`` (liveness): the process is up. No dependency checks: if Postgres
  is down, restarting the API won't fix it, so liveness must not fail.
- ``/readyz`` (readiness): Postgres and Redis answer. A load balancer stops
  routing to an instance that isn't ready.

File storage (S3) is left out of readiness on purpose. Every instance uses the
same bucket, so an S3 outage would take them all out at once, and with them the
task API, which doesn't need S3. Uploads answer 503 by themselves instead.
"""

import asyncio
from http import HTTPStatus

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text

from todo_app.entrypoints.api.deps import ContainerDep

router = APIRouter(tags=["health"])


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/readyz")
async def readyz(container: ContainerDep) -> JSONResponse:
    async def check_db() -> None:
        async with container.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))

    async def check_redis() -> None:
        await container.redis.ping()

    checks = {"database": check_db, "redis": check_redis}
    results: dict[str, str] = {}

    async def run(name: str) -> None:
        try:
            async with asyncio.timeout(2):
                await checks[name]()
            results[name] = "ok"
        except Exception as exc:
            results[name] = f"error: {type(exc).__name__}"

    # TaskGroup runs both checks concurrently and waits for both.
    async with asyncio.TaskGroup() as tg:
        for name in checks:
            tg.create_task(run(name))

    ready = all(value == "ok" for value in results.values())
    status = HTTPStatus.OK if ready else HTTPStatus.SERVICE_UNAVAILABLE
    return JSONResponse(
        {"status": "ok" if ready else "unavailable", "checks": results}, status
    )
