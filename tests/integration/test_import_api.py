"""Documents, jobs and sources over HTTP."""

from collections.abc import AsyncIterator
from http import HTTPStatus

import pytest
from httpx import AsyncClient

from tests.fakes import FakePublisher, MemoryStorage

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


async def test_an_oversized_chunked_upload_is_cut_off(
    client: AsyncClient, storage: MemoryStorage
) -> None:
    """No Content-Length: the limit must hold while the body arrives."""
    sent = 0

    async def body() -> AsyncIterator[bytes]:
        nonlocal sent
        yield (
            b"--b0undary\r\n"
            b'Content-Disposition: form-data; name="file"; filename="big.md"\r\n\r\n'
        )
        for _ in range(40 * 16):  # 40 MB in 64 KB chunks: twice the limit
            sent += 65_536
            yield b"x" * 65_536
        yield b"\r\n--b0undary--\r\n"

    response = await client.post(
        "/v1/documents",
        content=body(),
        headers={"content-type": "multipart/form-data; boundary=b0undary"},
    )

    assert response.status_code == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
    assert response.headers["content-type"] == "application/problem+json"
    assert sent < 21 * 1024 * 1024  # stopped near the limit, not at 40 MB
    assert storage.files == {}
