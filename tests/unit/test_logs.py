import logging
from typing import Any

import pytest
import structlog

from todo_app.logs import FlattenStructlogRecords, configure_logging


class Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def captured() -> Any:
    plain, flat = Capture(), Capture()
    flat.addFilter(FlattenStructlogRecords())
    configure_logging(level="INFO", json=True, extra_handlers=[plain, flat])
    yield plain, flat
    structlog.contextvars.clear_contextvars()
    configure_logging(level="INFO", json=True)


def test_structlog_record_is_flattened(captured: Any) -> None:
    plain, flat = captured
    structlog.contextvars.bind_contextvars(request_id="r1")

    structlog.stdlib.get_logger("todo_app.test").info(
        "job_failed", job_id="j1", attempts=2, filename="a.pdf", extra={"x": 1}
    )

    (record,) = flat.records
    assert record.getMessage() == "job_failed"
    assert record.job_id == "j1"  # type: ignore[attr-defined]  # set by the filter
    assert record.attempts == 2  # type: ignore[attr-defined]
    assert record.request_id == "r1"  # type: ignore[attr-defined]
    assert record.filename_ == "a.pdf"  # type: ignore[attr-defined]
    assert record.extra == "{'x': 1}"  # type: ignore[attr-defined]  # non-scalars become str
    assert record.filename != "a.pdf"  # the real attribute is untouched
    assert not hasattr(record, "_logger")
    # The other handler still gets structlog's original record.
    (original,) = plain.records
    assert isinstance(original.msg, dict)


def test_exceptions_survive(captured: Any) -> None:
    _, flat = captured
    structlog.stdlib.get_logger().error("parse_failed", exc_info=ValueError("boom"))
    (record,) = flat.records
    assert record.exc_info is not None
    assert record.exc_info[0] is ValueError


def test_stdlib_records_pass_through(captured: Any) -> None:
    _, flat = captured
    logging.getLogger("some.lib").warning("plain %s", "message")
    (record,) = flat.records
    assert record.getMessage() == "plain message"
