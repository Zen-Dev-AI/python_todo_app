"""Documents, jobs and sources over HTTP."""

from http import HTTPStatus

import pytest
from httpx import AsyncClient

from tests.fakes import FakePublisher

pytestmark = pytest.mark.anyio
NOTES = b"# Notes\n\n- [ ] Send the deck\nTODO: book a room\n"


async def upload(
    client: AsyncClient, data: bytes = NOTES, name: str = "notes.md"
) -> dict:
    response = await client.post(
        "/v1/documents", files={"file": (name, data, "text/markdown")}
    )
    assert response.status_code in {HTTPStatus.ACCEPTED, HTTPStatus.OK}, response.text
    return response.json()


async def test_upload_then_poll_job(
    client: AsyncClient, publisher: FakePublisher
) -> None:
    document = await upload(client)

    assert document["filename"] == "notes.md"
    assert document["content_type"] == "text/markdown"
    job = document["latest_job"]
    assert job["kind"] == "document_parse"
    assert [str(j.id) for j in publisher.published] == [job["id"]]

    assert (await client.get(f"/v1/jobs/{job['id']}")).json()["status"] == "queued"
    fetched = await client.get(f"/v1/documents/{document['id']}")
    assert fetched.json()["latest_job"]["id"] == job["id"]
    listed = (await client.get("/v1/jobs", params={"kind": "document_parse"})).json()
    assert [j["id"] for j in listed["items"]] == [job["id"]]


async def test_duplicate_upload_returns_existing(client: AsyncClient) -> None:
    first = await upload(client)
    response = await client.post("/v1/documents", files={"file": ("copy.md", NOTES)})
    assert response.status_code == HTTPStatus.OK
    assert response.json()["id"] == first["id"]


@pytest.mark.parametrize(
    ("name", "data", "status"),
    [
        ("virus.exe", b"MZ...", HTTPStatus.UNSUPPORTED_MEDIA_TYPE),
        ("fake.pdf", b"not a pdf", HTTPStatus.UNSUPPORTED_MEDIA_TYPE),
        ("big.md", b"x" * (21 * 1024 * 1024), HTTPStatus.REQUEST_ENTITY_TOO_LARGE),
    ],
)
async def test_rejected_uploads(
    client: AsyncClient, name: str, data: bytes, status: HTTPStatus
) -> None:
    response = await client.post("/v1/documents", files={"file": (name, data)})
    assert response.status_code == status
    assert response.headers["content-type"] == "application/problem+json"


async def test_unknown_document_and_job(client: AsyncClient) -> None:
    missing = "019b0000-0000-7000-8000-000000000000"
    assert (
        await client.get(f"/v1/documents/{missing}")
    ).status_code == HTTPStatus.NOT_FOUND
    assert (await client.get(f"/v1/jobs/{missing}")).status_code == HTTPStatus.NOT_FOUND


async def test_broker_down_still_accepts_upload(
    client: AsyncClient, publisher: FakePublisher
) -> None:
    publisher.down = True
    document = await upload(client)
    assert document["latest_job"]["status"] == "pending"


async def test_sources_crud_and_sync(
    client: AsyncClient, publisher: FakePublisher
) -> None:
    created = await client.post(
        "/v1/sources", json={"repo_owner": "acme", "repo_name": "api"}
    )
    assert created.status_code == HTTPStatus.CREATED
    source = created.json()

    duplicate = await client.post(
        "/v1/sources", json={"repo_owner": "acme", "repo_name": "api"}
    )
    assert duplicate.status_code == HTTPStatus.CONFLICT

    invalid = await client.post(
        "/v1/sources", json={"repo_owner": "acme/x", "repo_name": "api"}
    )
    assert invalid.status_code == HTTPStatus.UNPROCESSABLE_CONTENT

    assert [s["id"] for s in (await client.get("/v1/sources")).json()] == [source["id"]]
    assert (await client.get(f"/v1/sources/{source['id']}")).json()[
        "repo_name"
    ] == "api"

    sync = await client.post(f"/v1/sources/{source['id']}/sync")
    assert sync.status_code == HTTPStatus.ACCEPTED
    assert sync.json()["kind"] == "github_sync"
    again = await client.post(f"/v1/sources/{source['id']}/sync")
    assert again.status_code == HTTPStatus.CONFLICT
    assert len(publisher.published) == 1

    assert (
        await client.delete(f"/v1/sources/{source['id']}")
    ).status_code == HTTPStatus.NO_CONTENT
    assert (
        await client.get(f"/v1/sources/{source['id']}")
    ).status_code == HTTPStatus.NOT_FOUND
    assert (
        await client.delete(f"/v1/sources/{source['id']}")
    ).status_code == HTTPStatus.NOT_FOUND
