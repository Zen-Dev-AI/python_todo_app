"""Structured logging with structlog, for our code and every library.

structlog handles our own log calls. Standard-library ``logging`` (used by
Uvicorn, Celery, SQLAlchemy, httpx) is routed through the same processors via
``ProcessorFormatter``, so every line on stdout is one JSON object with the same
keys. Request and job IDs come from ``contextvars`` (see
``structlog.contextvars``), so they appear on every line without being passed
around.
"""

import logging
import sys
from typing import Any

import structlog
from structlog.typing import EventDict, Processor, WrappedLogger


def _add_otel_ids(_: WrappedLogger, __: str, event_dict: EventDict) -> EventDict:
    """Add the current trace and span IDs, so logs link to traces in Grafana."""
    # Imported here so logging works even when OpenTelemetry isn't set up.
    from opentelemetry import trace  # noqa: PLC0415

    ctx = trace.get_current_span().get_span_context()
    if ctx.is_valid:
        event_dict["trace_id"] = format(ctx.trace_id, "032x")
        event_dict["span_id"] = format(ctx.span_id, "016x")
    return event_dict


def configure_logging(
    *,
    level: str = "INFO",
    json: bool = True,
    extra_handlers: list[logging.Handler] | None = None,
) -> None:
    """Configure structlog and the standard library to log the same way.

    Safe to call more than once (Celery calls hooks per process).
    """
    shared: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        _add_otel_ids,
        structlog.processors.StackInfoRenderer(),
    ]

    structlog.configure(
        processors=[
            *shared,
            structlog.stdlib.PositionalArgumentsFormatter(),
            # Hand over to ProcessorFormatter below, which renders.
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    renderer: Processor = (
        structlog.processors.JSONRenderer()
        if json
        else structlog.dev.ConsoleRenderer(colors=sys.stderr.isatty())
    )
    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.format_exc_info,
            renderer,
        ],
    )

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    for extra in extra_handlers or []:
        root.addHandler(extra)
    root.setLevel(level)

    # Uvicorn installs its own handlers; let its records reach the root instead.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        lib_logger = logging.getLogger(name)
        lib_logger.handlers.clear()
        lib_logger.propagate = True
    # Our middleware writes one access log line per request with more context.
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)


# Attributes every LogRecord has. A structlog field with one of these names
# (``filename``, ``module``...) must not overwrite the real attribute.
_RECORD_ATTRS = frozenset(vars(logging.makeLogRecord({}))) | {"message", "asctime"}
# Fields the OpenTelemetry handler already sets from the record itself.
_DROP = frozenset({"event", "level", "logger", "timestamp", "trace_id", "span_id"})
_Scalar = str | int | float | bool


class FlattenStructlogRecords(logging.Filter):
    """Turn a structlog record into a plain one, for handlers that are not ours.

    structlog hands ``ProcessorFormatter`` a record whose ``msg`` is the event
    dict and which carries private ``_logger`` / ``_name`` attributes. Our
    formatter knows that shape; the OpenTelemetry handler does not. It copies
    every record attribute into the log's attributes, warns about the
    ``_logger`` object on *every* line, and sends the dict as the body.

    Since Python 3.12 a filter may return a new ``LogRecord``: the handler it is
    attached to uses that one, while other handlers still get the original.
    """

    def filter(self, record: logging.LogRecord) -> logging.LogRecord | bool:
        if not isinstance(record.msg, dict):
            return True  # a standard-library record: already plain
        fields: dict[str, Any] = dict(record.msg)
        attrs = {k: v for k, v in vars(record).items() if not k.startswith("_")}
        flat = logging.makeLogRecord(attrs)
        flat.msg = str(fields.get("event", ""))
        flat.args = None
        if (exc := fields.pop("exc_info", None)) is not None:
            flat.exc_info = _exc_info(exc)
        for key, value in fields.items():
            if key in _DROP:
                continue
            name = f"{key}_" if key in _RECORD_ATTRS else key
            setattr(flat, name, value if isinstance(value, _Scalar) else str(value))
        return flat


def _exc_info(value: object) -> Any:
    if isinstance(value, BaseException):
        return (type(value), value, value.__traceback__)
    if value is True:
        return sys.exc_info()
    return value if isinstance(value, tuple) else None


def get_logger(name: str | None = None, **initial: Any) -> structlog.stdlib.BoundLogger:
    """Return a structlog logger, optionally with values bound to it."""
    return structlog.stdlib.get_logger(name).bind(**initial)
