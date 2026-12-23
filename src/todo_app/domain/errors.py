"""Domain errors.

One hierarchy, rooted at ``DomainError``, so callers can catch "anything the
domain rejected" in one place. Each error has a stable ``code``; the API maps
codes to HTTP statuses (see ``entrypoints/api/errors.py``), so the domain never
knows about HTTP.
"""

from datetime import datetime
from typing import ClassVar
from uuid import UUID


class DomainError(Exception):
    """Base class for errors the domain raises on purpose.

    ``retryable`` and ``retry_at`` tell a background job what to do when this
    error ends an attempt (``services/jobs.py``, ``classify_failure``): most
    domain errors are deterministic, so the default is not to retry.
    """

    code: ClassVar[str] = "domain_error"
    retryable: ClassVar[bool] = False

    @property
    def retry_at(self) -> datetime | None:
        """The earliest time a retry makes sense; ``None`` means "use backoff"."""
        return None


# --- Not found ---------------------------------------------------------------


class NotFoundError(DomainError):
    """A resource doesn't exist, or belongs to another owner."""

    code: ClassVar[str] = "not_found"
    resource: ClassVar[str] = "resource"

    def __init__(self, resource_id: UUID) -> None:
        super().__init__(f"{self.resource} {resource_id} not found")
        self.resource_id = resource_id


class TaskNotFoundError(NotFoundError):
    code: ClassVar[str] = "task_not_found"
    resource: ClassVar[str] = "task"


class JobNotFoundError(NotFoundError):
    code: ClassVar[str] = "job_not_found"
    resource: ClassVar[str] = "job"


class DocumentNotFoundError(NotFoundError):
    code: ClassVar[str] = "document_not_found"
    resource: ClassVar[str] = "document"


class SourceNotFoundError(NotFoundError):
    code: ClassVar[str] = "source_not_found"
    resource: ClassVar[str] = "source"


# --- Conflicts -----------------------------------------------------------------


class VersionConflictError(DomainError):
    """The client updated a stale version of a task (optimistic locking)."""

    code: ClassVar[str] = "version_conflict"

    def __init__(self, task_id: UUID, expected: int) -> None:
        super().__init__(f"task {task_id} is no longer at version {expected}")
        self.task_id = task_id
        self.expected = expected


class IdempotencyKeyReusedError(DomainError):
    """The same Idempotency-Key was sent with a different request body."""

    code: ClassVar[str] = "idempotency_key_reused"

    def __init__(self, key: str) -> None:
        super().__init__(
            f"Idempotency-Key {key!r} was already used for a different request"
        )
        self.key = key


class SourceAlreadyExistsError(DomainError):
    code: ClassVar[str] = "source_already_exists"

    def __init__(self, repo: str) -> None:
        super().__init__(f"{repo} is already registered")
        self.repo = repo


class SyncAlreadyActiveError(DomainError):
    code: ClassVar[str] = "sync_already_active"

    def __init__(self, source_id: UUID) -> None:
        super().__init__(f"a sync for source {source_id} is already pending or running")
        self.source_id = source_id


class ParseAlreadyActiveError(DomainError):
    code: ClassVar[str] = "parse_already_active"

    def __init__(self, document_id: UUID) -> None:
        super().__init__(f"document {document_id} already has a parse job in progress")
        self.document_id = document_id


# --- Bad input -------------------------------------------------------------------


class InvalidInputError(DomainError):
    code: ClassVar[str] = "invalid_input"


class InvalidCursorError(InvalidInputError):
    code: ClassVar[str] = "invalid_cursor"


class DocumentTooLargeError(DomainError):
    code: ClassVar[str] = "document_too_large"

    def __init__(self, limit_bytes: int) -> None:
        super().__init__(f"documents are limited to {limit_bytes} bytes")
        self.limit_bytes = limit_bytes


class DocumentTooManyPagesError(DomainError):
    """Found by the worker, not the API: counting pages needs a PDF library."""

    code: ClassVar[str] = "document_too_many_pages"

    def __init__(self, pages: int, limit: int) -> None:
        super().__init__(f"the document has {pages} pages; the limit is {limit}")
        self.pages = pages
        self.limit = limit


class UnsupportedDocumentError(DomainError):
    code: ClassVar[str] = "unsupported_document"


class DocumentParseError(DomainError):
    """The parser rejected the document. Deterministic: retrying won't help."""

    code: ClassVar[str] = "document_parse_failed"


class StoredFileMissingError(DomainError):
    """A document's stored bytes are gone. Retrying won't bring them back."""

    code: ClassVar[str] = "document_file_missing"

    def __init__(self, key: str) -> None:
        super().__init__(f"stored file {key!r} not found")
        self.key = key


# --- Dependencies ----------------------------------------------------------------


class DependencyUnavailableError(DomainError):
    """A dependency (database, broker) is down or saturated. Safe to retry later."""

    code: ClassVar[str] = "dependency_unavailable"
    retryable: ClassVar[bool] = True


class UpstreamError(DomainError):
    """An external API (GitHub) failed. ``retryable`` says whether to try again."""

    code: ClassVar[str] = "upstream_error"
    retryable: ClassVar[bool] = True


class UpstreamRejectedError(UpstreamError):
    """The external API refused the request (bad credentials, forbidden)."""

    code: ClassVar[str] = "upstream_rejected"
    retryable: ClassVar[bool] = False


class UpstreamNotFoundError(UpstreamRejectedError):
    code: ClassVar[str] = "upstream_not_found"


class RateLimitedError(UpstreamError):
    code: ClassVar[str] = "upstream_rate_limited"

    def __init__(self, message: str, *, reset_at: datetime) -> None:
        super().__init__(message)
        self.reset_at = reset_at

    @property
    def retry_at(self) -> datetime | None:
        return self.reset_at
