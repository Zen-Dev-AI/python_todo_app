"""The task API end to end: HTTP in, real Postgres underneath."""

import asyncio
from http import HTTPStatus

import pytest
from httpx import AsyncClient
from polyfactory.factories.pydantic_factory import ModelFactory

from todo_app.entrypoints.api.schemas import TaskCreate

pytestmark = pytest.mark.anyio


class TaskCreateFactory(ModelFactory[TaskCreate]):
    """polyfactory builds valid TaskCreate bodies from the model's own types."""

    due_at = None


async def create(client: AsyncClient, **body: object) -> dict[str, object]:
    response = await client.post("/v1/tasks", json={"title": "Write tests", **body})
    assert response.status_code == HTTPStatus.CREATED, response.text
    return response.json()


async def test_create_and_get(client: AsyncClient) -> None:
    created = await create(
        client, description="with pytest", due_at="2026-12-20T17:00:00Z"
    )

    response = await client.get(f"/v1/tasks/{created['id']}")

    assert response.status_code == HTTPStatus.OK
    assert response.headers["etag"] == '"1"'
    assert response.json() == created
    assert created["source"] == "api"
    assert created["status"] == "todo"


async def test_factory_bodies_round_trip(client: AsyncClient) -> None:
    for body in TaskCreateFactory.batch(5):
        response = await client.post("/v1/tasks", json=body.model_dump(mode="json"))
        assert response.status_code == HTTPStatus.CREATED, response.text
        assert response.json()["title"] == body.title.strip()


async def test_owner_isolation(client: AsyncClient) -> None:
    created = await create(client)
    response = await client.get(
        f"/v1/tasks/{created['id']}", headers={"X-User-Id": "bob"}
    )
    assert response.status_code == HTTPStatus.NOT_FOUND
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["type"].endswith("/task_not_found")


async def test_missing_user_header_is_rejected(client: AsyncClient) -> None:
    response = await client.get("/v1/tasks", headers={"X-User-Id": ""})
    assert response.status_code == HTTPStatus.UNPROCESSABLE_CONTENT


@pytest.mark.parametrize(
    "body",
    [
        {"title": ""},
        {"title": "   "},
        {"title": "x" * 501},
        {"title": "ok", "status": "blocked"},
        {"title": "ok", "due_at": "2026-12-20T17:00:00"},  # no time zone
        {"title": "ok", "unknown": 1},
    ],
)
async def test_invalid_bodies(client: AsyncClient, body: dict[str, object]) -> None:
    response = await client.post("/v1/tasks", json=body)
    assert response.status_code == HTTPStatus.UNPROCESSABLE_CONTENT
    assert response.json()["errors"]


async def test_list_paginates_newest_first_with_filters(client: AsyncClient) -> None:
    ids = [(await create(client, title=f"task {i}"))["id"] for i in range(5)]
    await create(client, title="done one", status="done")

    seen: list[object] = []
    cursor = None
    while True:
        params = {"limit": 2, "status": "todo"} | ({"cursor": cursor} if cursor else {})
        page = (await client.get("/v1/tasks", params=params)).json()
        seen.extend(item["id"] for item in page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            break

    assert seen == list(reversed(ids))


async def test_bad_cursor(client: AsyncClient) -> None:
    response = await client.get("/v1/tasks", params={"cursor": "!!!"})
    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert response.json()["type"].endswith("/invalid_cursor")


async def test_patch_needs_matching_version(client: AsyncClient) -> None:
    created = await create(client)
    url = f"/v1/tasks/{created['id']}"

    missing = await client.patch(url, json={"status": "done"})
    assert missing.status_code == HTTPStatus.BAD_REQUEST

    ok = await client.patch(url, json={"status": "done"}, headers={"If-Match": '"1"'})
    assert ok.status_code == HTTPStatus.OK
    assert ok.json()["version"] == 2
    assert ok.headers["etag"] == '"2"'

    stale = await client.patch(
        url, json={"title": "again"}, headers={"If-Match": '"1"'}
    )
    assert stale.status_code == HTTPStatus.PRECONDITION_FAILED


async def test_concurrent_patches_one_wins(client: AsyncClient) -> None:
    created = await create(client)
    url = f"/v1/tasks/{created['id']}"

    responses = await asyncio.gather(
        *(
            client.patch(url, json={"title": f"t{i}"}, headers={"If-Match": '"1"'})
            for i in range(5)
        )
    )

    codes = sorted(r.status_code for r in responses)
    assert codes.count(HTTPStatus.OK) == 1
    assert codes.count(HTTPStatus.PRECONDITION_FAILED) == 4


async def test_patch_validation(client: AsyncClient) -> None:
    created = await create(client)
    url = f"/v1/tasks/{created['id']}"
    for body in ({}, {"title": None}, {"status": None}):
        response = await client.patch(url, json=body, headers={"If-Match": '"1"'})
        assert response.status_code == HTTPStatus.UNPROCESSABLE_CONTENT, body


async def test_delete(client: AsyncClient) -> None:
    created = await create(client)
    url = f"/v1/tasks/{created['id']}"
    assert (await client.delete(url)).status_code == HTTPStatus.NO_CONTENT
    assert (await client.delete(url)).status_code == HTTPStatus.NOT_FOUND


async def test_idempotency_key_replays(client: AsyncClient) -> None:
    headers = {"Idempotency-Key": "abc-123"}
    first = await client.post("/v1/tasks", json={"title": "Once"}, headers=headers)
    second = await client.post("/v1/tasks", json={"title": "Once"}, headers=headers)

    assert first.status_code == second.status_code == HTTPStatus.CREATED
    assert second.json() == first.json()
    assert second.headers["idempotent-replayed"] == "true"
    listed = (await client.get("/v1/tasks")).json()["items"]
    assert len(listed) == 1


async def test_idempotency_key_reused_with_other_body(client: AsyncClient) -> None:
    headers = {"Idempotency-Key": "abc-123"}
    await client.post("/v1/tasks", json={"title": "Once"}, headers=headers)
    other = await client.post("/v1/tasks", json={"title": "Different"}, headers=headers)
    assert other.status_code == HTTPStatus.UNPROCESSABLE_CONTENT
    assert other.json()["type"].endswith("/idempotency_key_reused")


async def test_concurrent_requests_with_same_key_create_one_task(
    client: AsyncClient,
) -> None:
    headers = {"Idempotency-Key": "race"}
    responses = await asyncio.gather(
        *(
            client.post("/v1/tasks", json={"title": "Race"}, headers=headers)
            for _ in range(5)
        )
    )
    assert {r.status_code for r in responses} == {HTTPStatus.CREATED}
    assert len({r.json()["id"] for r in responses}) == 1


async def test_health_and_request_id(client: AsyncClient) -> None:
    assert (await client.get("/healthz")).json() == {"status": "ok"}
    ready = await client.get("/readyz")
    assert ready.status_code == HTTPStatus.OK, ready.text
    assert ready.json()["checks"] == {"database": "ok", "redis": "ok"}

    response = await client.get("/v1/tasks", headers={"X-Request-ID": "req-42"})
    assert response.headers["x-request-id"] == "req-42"
