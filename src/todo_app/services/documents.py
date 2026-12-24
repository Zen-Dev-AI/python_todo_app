"""Document import: upload, then (in a worker) parse, extract and save tasks.

The worker runs a parse job through ``jobs.run_attempt``, which claims it and
records the outcome; ``parse_document`` supplies the body:

1. Load the document row and its stored bytes.
2. ``extract_tasks`` (sync, CPU): Docling → Markdown → action items → tasks.
   It blocks the event loop on purpose: a worker process runs one job at a
   time, and Celery's soft time limit (a signal) can only interrupt Python
   code that is running, which this is.
3. Upsert the tasks; ``run_attempt`` marks the job succeeded in the same
   transaction.
"""

import hashlib
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, time, timedelta
from pathlib import PurePath
from uuid import UUID

import anyio
import structlog

from todo_app.domain.errors import (
    DocumentNotFoundError,
    DocumentTooLargeError,
    DomainError,
    ParseAlreadyActiveError,
    UnsupportedDocumentError,
)
from todo_app.domain.models import (
    Document,
    DocumentType,
    ImportJob,
    JobKind,
    JobStatus,
    Task,
    TaskSource,
    new_id,
    utcnow,
)
from todo_app.services import jobs
from todo_app.services.ports import (
    ActionItemExtractor,
    DocumentParser,
    FileStorage,
    JobPublisher,
    UnitOfWork,
    UnitOfWorkFactory,
)

log = structlog.stdlib.get_logger(__name__)

_BY_EXTENSION = {
    ".pdf": DocumentType.PDF,
    ".docx": DocumentType.DOCX,
    ".md": DocumentType.MARKDOWN,
    ".markdown": DocumentType.MARKDOWN,
}
HEAD_BYTES = 512
DISCARD_TIMEOUT_S = 5


def sniff(filename: str, head: bytes) -> DocumentType:
    """The document's type, from its extension *and* its first bytes.

    Trusting only the client's ``Content-Type`` or extension would let anything
    reach the parser.
    """
    expected = _BY_EXTENSION.get(PurePath(filename).suffix.lower())
    if expected is None:
        raise UnsupportedDocumentError(
            f"{filename!r}: only {', '.join(sorted(_BY_EXTENSION))} files are supported"
        )
    match expected:
        case DocumentType.PDF if head.startswith(b"%PDF-"):
            return expected
        case DocumentType.DOCX if head.startswith(b"PK\x03\x04"):  # a ZIP archive
            return expected
        case DocumentType.MARKDOWN if head and b"\x00" not in head:
            return expected
        case _:
            raise UnsupportedDocumentError(
                f"{filename!r} doesn't look like {expected.name}"
            )


@dataclass(frozen=True, slots=True)
class Submission:
    document: Document
    job: ImportJob | None
    created: bool  # a new document
    # An existing document whose last parse was dead (or that had none): this
    # upload started a new parse job for it.
    reparsed: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class UploadLimits:
    max_bytes: int
    max_attempts: int
    publish_grace: timedelta


async def submit_document(
    uow_factory: UnitOfWorkFactory,
    storage: FileStorage,
    publisher: JobPublisher,
    *,
    owner_id: str,
    filename: str,
    chunks: AsyncIterator[bytes],
    limits: UploadLimits,
) -> Submission:
    """Store an upload and queue a parse job. The same file twice is parsed once."""
    tmp_key = f"tmp/{new_id()}"
    hasher = hashlib.sha256()
    size = 0
    head = bytearray()

    async def counted() -> AsyncIterator[bytes]:
        # An async generator wrapping another: hashes, measures and enforces
        # the size limit while the bytes stream to storage, so the whole file
        # is never held in memory.
        nonlocal size
        async for chunk in chunks:
            size += len(chunk)
            if size > limits.max_bytes:
                raise DocumentTooLargeError(limits.max_bytes)
            hasher.update(chunk)
            if len(head) < HEAD_BYTES:
                head.extend(chunk[: HEAD_BYTES - len(head)])
            yield chunk

    await storage.save(tmp_key, counted())  # leaves nothing behind if it fails
    try:
        content_type = sniff(filename, bytes(head))
    except UnsupportedDocumentError:
        await _discard(storage, tmp_key)
        raise

    sha256 = hasher.hexdigest()
    document_id = new_id()
    document = Document(
        id=document_id,
        owner_id=owner_id,
        filename=PurePath(filename).name[:255],
        content_type=content_type,
        size_bytes=size,
        sha256=sha256,
        storage_key=f"documents/{document_id}",
    )
    job = ImportJob(
        owner_id=owner_id,
        kind=JobKind.DOCUMENT_PARSE,
        document_id=document.id,
        max_attempts=limits.max_attempts,
        # If the publish below fails, the sweeper picks the job up after this.
        available_at=utcnow() + limits.publish_grace,
    )

    try:
        await storage.move(tmp_key, document.storage_key)
    except BaseException:  # not Exception: also clean up on cancellation
        # Both: a move may have copied the file before it failed.
        await _discard(storage, tmp_key, document.storage_key)
        raise
    submission = await _record(uow_factory, storage, document, job)

    if not submission.created and not submission.reparsed:  # drop the copy
        await storage.delete(document.storage_key)
        log.info("document_deduplicated", document_id=str(submission.document.id))
        return submission
    assert submission.job is not None
    await jobs.publish(uow_factory, publisher, submission.job)
    ids = {
        "document_id": str(submission.document.id),
        "job_id": str(submission.job.id),
    }
    if submission.reparsed:
        log.info("document_reparsed", **ids)
    else:
        log.info("document_submitted", **ids, size=size)
    return submission


async def _record(
    uow_factory: UnitOfWorkFactory,
    storage: FileStorage,
    document: Document,
    job: ImportJob,
) -> Submission:
    """The upload's transaction: save the document and its job, or find the
    document this file already has. If it fails before the commit, the file at
    ``document.storage_key`` is deleted.
    """
    commit_started = False  # of a transaction that inserts a row for our file
    try:
        async with uow_factory() as uow:
            if await uow.documents.add(document):
                await uow.jobs.add(job)
                commit_started = True
                await uow.commit()
                return Submission(document, job, created=True)
            existing = await uow.documents.get_by_hash(
                document.owner_id, document.sha256
            )
            assert existing is not None
            latest = await uow.jobs.latest_for_document(existing.id)
            if latest is None or latest.status is JobStatus.DEAD:
                return await _reparse(
                    uow, storage, existing, upload_key=document.storage_key, job=job
                )
            return Submission(existing, latest, created=False)
    except BaseException:  # not Exception: also clean up on cancellation
        if commit_started:
            # Postgres may have committed even though we got an error (the
            # connection dropped before the reply), so a row may point to the
            # file. Keep it: a stray file only wastes space, while a document
            # without its file can't be parsed.
            log.warning("upload_kept_after_failed_commit", key=document.storage_key)
        else:
            # No row has this key, so nobody can need the file. Only this
            # upload's own key: never the existing document's.
            await _discard(storage, document.storage_key)
        raise


async def _discard(storage: FileStorage, *keys: str) -> None:
    """Delete files after a failure, without hiding that failure behind a new one.

    Shielded, so a cancelled request cleans up too, and brief, because in an
    outage this fails as well and the client is waiting.
    """
    with anyio.move_on_after(DISCARD_TIMEOUT_S, shield=True) as scope:
        for key in keys:
            try:
                await storage.delete(key)
            except DomainError as exc:
                log.warning("upload_cleanup_failed", key=key, error=str(exc))
    if scope.cancelled_caught:
        log.warning("upload_cleanup_timed_out", keys=keys)


async def _reparse(
    uow: UnitOfWork,
    storage: FileStorage,
    existing: Document,
    *,
    upload_key: str,
    job: ImportJob,
) -> Submission:
    """The same file again, and its last parse is dead: parse it again.

    The rule: uploading a document whose latest parse job is ``dead`` (or
    missing) starts a new parse job; while one is pending, queued, running or
    succeeded, the upload just returns it. The fresh upload's bytes replace
    the stored file (identical, same SHA-256), which also repairs a document
    whose file was lost.
    """
    reparse = replace(job, document_id=existing.id)
    # Restore the file before the job can be claimed. The transaction is open
    # meanwhile; the storage's own deadline bounds that. If anything here fails,
    # the caller discards ``upload_key``.
    await storage.move(upload_key, existing.storage_key)
    try:
        await uow.jobs.add(reparse)
    except ParseAlreadyActiveError:
        # A concurrent upload of the same file won: return its job.
        latest = await uow.jobs.latest_for_document(existing.id)
        return Submission(existing, latest, created=False)
    await uow.commit()
    return Submission(existing, reparse, created=False, reparsed=True)


async def get_document(
    uow: UnitOfWork, owner_id: str, document_id: UUID
) -> tuple[Document, ImportJob | None]:
    async with uow:
        document = await uow.documents.get(owner_id, document_id)
        if document is None:
            raise DocumentNotFoundError(document_id)
        job = await uow.jobs.latest_for_document(document_id)
    return document, job


# --- Worker side -----------------------------------------------------------------


async def parse_document(
    uow_factory: UnitOfWorkFactory,
    storage: FileStorage,
    parser: DocumentParser,
    extractor: ActionItemExtractor,
    job_id: UUID,
    *,
    policy: jobs.AttemptPolicy,
    redelivered: bool = False,
) -> jobs.AttemptResult | None:
    async def body(job: ImportJob) -> jobs.Completion:
        assert job.document_id is not None
        async with uow_factory() as uow:
            document = await uow.documents.get(job.owner_id, job.document_id)
        if document is None:  # deleted since: not retryable
            raise DocumentNotFoundError(job.document_id)
        data = await storage.read(document.storage_key)  # StoredFileMissingError
        tasks = extract_tasks(document, job.id, data, parser, extractor)

        async def complete(uow: UnitOfWork) -> dict[str, int]:
            stats = await uow.tasks.upsert_external(tasks)
            return {
                "items": len(tasks),
                "created": stats.created,
                "updated": stats.updated,
            }

        return complete

    return await jobs.run_attempt(
        uow_factory, job_id, body, policy=policy, redelivered=redelivered
    )


def extract_tasks(
    document: Document,
    job_id: UUID,
    data: bytes,
    parser: DocumentParser,
    extractor: ActionItemExtractor,
) -> list[Task]:
    """Synchronous and CPU-bound: Markdown, then action items, then tasks."""
    markdown = parser.to_markdown(document.filename, data)
    items = extractor.extract(markdown, reference=document.created_at)
    return [
        Task(
            owner_id=document.owner_id,
            title=item.title,
            description=_describe(item.assignee, document.filename, item.line),
            # A due date becomes 17:00 UTC that day: the end of a working day.
            due_at=datetime.combine(item.due, time(17), UTC) if item.due else None,
            source=TaskSource.DOCUMENT,
            external_key=f"document:{document.sha256}:{index}",
            import_job_id=job_id,
        )
        for index, item in enumerate(items)
    ]


def _describe(assignee: str | None, filename: str, line: int) -> str:
    parts = [f"From {filename}, line {line}."]
    if assignee:
        parts.insert(0, f"Assignee: {assignee}.")
    return " ".join(parts)
