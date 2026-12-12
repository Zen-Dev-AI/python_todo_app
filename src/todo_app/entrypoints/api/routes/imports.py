"""Documents, jobs and sources: everything that feeds tasks in the background."""

from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request, UploadFile, status
from fastapi.responses import JSONResponse

from todo_app.domain.errors import DocumentTooLargeError, InvalidInputError
from todo_app.domain.models import JobKind, JobStatus
from todo_app.entrypoints.api.deps import ContainerDep, OwnerId, Uow
from todo_app.entrypoints.api.schemas import (
    DocumentOut,
    JobOut,
    Page,
    SourceCreate,
    SourceOut,
    decode_cursor,
    encode_cursor,
)
from todo_app.services import documents, jobs, sources

router = APIRouter(prefix="/v1")
CHUNK = 64 * 1024
MULTIPART_OVERHEAD = 64 * 1024


# --- Documents ---------------------------------------------------------------------


async def _chunks(upload: UploadFile) -> AsyncIterator[bytes]:
    while chunk := await upload.read(CHUNK):
        yield chunk


@router.post(
    "/documents",
    status_code=status.HTTP_202_ACCEPTED,
    tags=["documents"],
    responses={200: {"description": "Already uploaded: the existing document"}},
)
async def upload_document(
    request: Request, file: UploadFile, owner_id: OwnerId, container: ContainerDep
) -> JSONResponse:
    settings = container.settings
    # Reject obviously oversized uploads before reading them. The streaming
    # check in the service is what actually enforces the limit.
    declared = int(request.headers.get("content-length") or 0)
    if declared > settings.max_upload_bytes + MULTIPART_OVERHEAD:
        raise DocumentTooLargeError(settings.max_upload_bytes)
    if not file.filename:
        raise InvalidInputError("the uploaded file needs a filename")

    result = await documents.submit_document(
        container.uow_factory,
        container.storage,
        container.publisher,
        owner_id=owner_id,
        filename=file.filename,
        chunks=_chunks(file),
        limits=documents.UploadLimits(
            max_bytes=settings.max_upload_bytes,
            max_attempts=settings.job_max_attempts,
            publish_grace=timedelta(seconds=settings.job_publish_grace_s),
        ),
    )
    body = DocumentOut.of(result.document, result.job).model_dump(mode="json")
    code = status.HTTP_202_ACCEPTED if result.created else status.HTTP_200_OK
    return JSONResponse(body, status_code=code)


@router.get("/documents/{document_id}", tags=["documents"])
async def get_document(document_id: UUID, owner_id: OwnerId, uow: Uow) -> DocumentOut:
    document, job = await documents.get_document(uow, owner_id, document_id)
    return DocumentOut.of(document, job)


# --- Jobs --------------------------------------------------------------------------


@router.get("/jobs/{job_id}", tags=["jobs"])
async def get_job(job_id: UUID, owner_id: OwnerId, uow: Uow) -> JobOut:
    return JobOut.of(await jobs.get_job(uow, owner_id, job_id))


@router.get("/jobs", tags=["jobs"])
async def list_jobs(
    owner_id: OwnerId,
    uow: Uow,
    status_: Annotated[JobStatus | None, Query(alias="status")] = None,
    kind: JobKind | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: str | None = None,
) -> Page[JobOut]:
    items, after = await jobs.list_jobs(
        uow,
        owner_id,
        status=status_,
        kind=kind,
        limit=limit,
        after=decode_cursor(cursor),
    )
    return Page(items=[JobOut.of(j) for j in items], next_cursor=encode_cursor(after))


# --- Sources -----------------------------------------------------------------------


@router.post("/sources", status_code=status.HTTP_201_CREATED, tags=["sources"])
async def add_source(body: SourceCreate, owner_id: OwnerId, uow: Uow) -> SourceOut:
    return SourceOut.of(
        await sources.add_source(uow, owner_id, body.repo_owner, body.repo_name)
    )


@router.get("/sources", tags=["sources"])
async def list_sources(owner_id: OwnerId, uow: Uow) -> list[SourceOut]:
    return [SourceOut.of(s) for s in await sources.list_sources(uow, owner_id)]


@router.get("/sources/{source_id}", tags=["sources"])
async def get_source(source_id: UUID, owner_id: OwnerId, uow: Uow) -> SourceOut:
    return SourceOut.of(await sources.get_source(uow, owner_id, source_id))


@router.delete(
    "/sources/{source_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["sources"]
)
async def delete_source(source_id: UUID, owner_id: OwnerId, uow: Uow) -> None:
    await sources.delete_source(uow, owner_id, source_id)


@router.post(
    "/sources/{source_id}/sync", status_code=status.HTTP_202_ACCEPTED, tags=["sources"]
)
async def sync_source(
    source_id: UUID, owner_id: OwnerId, container: ContainerDep
) -> JobOut:
    job = await sources.request_sync(
        container.uow_factory,
        container.publisher,
        owner_id,
        source_id,
        max_attempts=container.settings.job_max_attempts,
        grace=timedelta(seconds=container.settings.job_publish_grace_s),
    )
    return JobOut.of(job)
