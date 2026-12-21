"""Small API pieces: cursors, If-Match parsing, error mapping, settings."""

from http import HTTPStatus
from uuid import UUID

import pytest
from hypothesis import given
from hypothesis import strategies as st

from todo_app.config import Settings
from todo_app.domain import errors
from todo_app.domain.models import new_id
from todo_app.entrypoints.api.deps import parse_if_match
from todo_app.entrypoints.api.errors import status_for
from todo_app.entrypoints.api.schemas import decode_cursor, encode_cursor


@given(st.uuids())
def test_cursor_round_trips(value: UUID) -> None:
    cursor = encode_cursor(value)
    assert cursor is not None
    assert "=" not in cursor  # URL-safe, no padding
    assert decode_cursor(cursor) == value


def test_no_cursor() -> None:
    assert encode_cursor(None) is None
    assert decode_cursor(None) is None
    assert decode_cursor("") is None


@pytest.mark.parametrize("bad", ["***", "abc", "AAAA"])
def test_bad_cursor(bad: str) -> None:
    with pytest.raises(errors.InvalidCursorError):
        decode_cursor(bad)


@pytest.mark.parametrize(("header", "version"), [('"3"', 3), ('W/"12"', 12), ("7", 7)])
def test_if_match(header: str, version: int) -> None:
    assert parse_if_match(header) == version


@pytest.mark.parametrize("header", [None, '"x"', "", '"-1"'])
def test_if_match_invalid(header: str | None) -> None:
    with pytest.raises(errors.InvalidInputError):
        parse_if_match(header)


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (errors.TaskNotFoundError(new_id()), HTTPStatus.NOT_FOUND),
        (errors.VersionConflictError(new_id(), 1), HTTPStatus.PRECONDITION_FAILED),
        (errors.DocumentTooLargeError(10), HTTPStatus.REQUEST_ENTITY_TOO_LARGE),
        (errors.UnsupportedDocumentError("x"), HTTPStatus.UNSUPPORTED_MEDIA_TYPE),
        (errors.InvalidCursorError("x"), HTTPStatus.BAD_REQUEST),
        (errors.SyncAlreadyActiveError(new_id()), HTTPStatus.CONFLICT),
        (errors.DependencyUnavailableError("db"), HTTPStatus.SERVICE_UNAVAILABLE),
        (errors.DomainError("other"), HTTPStatus.BAD_REQUEST),
    ],
)
def test_error_statuses(error: errors.DomainError, status: HTTPStatus) -> None:
    assert status_for(error) == status


def test_uuid7_ids_are_time_ordered() -> None:
    ids = [new_id() for _ in range(100)]
    assert ids == sorted(ids)
    assert all(i.version == 7 for i in ids)


def test_settings_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TODO_DB_POOL_SIZE", "9")
    monkeypatch.setenv("TODO_GITHUB_TOKEN", "secret")
    settings = Settings()
    assert settings.db_pool_size == 9
    assert settings.github_token is not None
    assert "secret" not in repr(settings)  # SecretStr hides it in logs


def test_settings_are_validated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TODO_DB_POOL_SIZE", "0")
    with pytest.raises(ValueError, match="db_pool_size"):
        Settings()


def test_visibility_timeout_outlasts_every_task_time_limit() -> None:
    """The redelivery take-over (jobs.claim) is only safe while this holds."""
    from todo_app.adapters.queue import create_celery
    from todo_app.config import Settings

    settings = Settings()
    app = create_celery(settings)
    visibility = app.conf.broker_transport_options["visibility_timeout"]
    assert visibility > settings.parse_time_limit_s
    assert visibility > settings.sync_time_limit_s


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"parse_time_limit_s": 4000}, "visibility timeout"),
        ({"broker_visibility_timeout_s": 150}, "visibility timeout"),
        ({"sync_soft_time_limit_s": 150}, "below the hard"),
    ],
)
def test_time_limits_must_fit_inside_the_visibility_timeout(
    overrides: dict[str, int], message: str
) -> None:
    from todo_app.adapters.queue import create_celery
    from todo_app.config import Settings

    with pytest.raises(ValueError, match=message):
        Settings.model_validate(overrides)
    app = create_celery(Settings(broker_visibility_timeout_s=1234))
    assert app.conf.broker_transport_options["visibility_timeout"] == 1234
