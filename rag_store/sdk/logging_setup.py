"""One JSON log line per event, for the gateway and for uvicorn.

Why this module exists
----------------------
Nothing configured logging, and uvicorn configures only its own loggers
(`uvicorn`, `uvicorn.error`, `uvicorn.access`; its config has `root: None`).
The consequence was not "logs without timestamps" but **no application logs at
all**: the 25 `logger.info` calls in this package — "gateway ready", the pool
being ready, every OAuth token issued, every vector write — were dropped by
`logging.lastResort`, which discards anything below WARNING. The warnings that
did survive came out as bare text with no level and no time, interleaved with
uvicorn's `INFO: ...` lines.

So the fix is a formatter *and* a handler that actually receives the records.
Both are installed here, once, from `main()`:

* the root logger gets the JSON handler, so every `rag_store.*` record prints;
* uvicorn's own loggers are pointed at the same handler, because uvicorn
  installs its handlers before `main()` runs and sets `propagate: False` — a
  root handler alone would never see an access line.

The output shape
----------------
One object per line, so a log shipper reads it without a parser::

    {"time": "2026-12-29T10:15:03.123+08:00", "level": "INFO",
     "logger": "rag_store.gateway.main", "message": "gateway ready issuer=...",
     "request_id": "..."}

`request_id` appears when a caller scoped one with `bind_request_id` (the REST
route wrapper does, from `x-request-id`), so a request's app lines can be joined
to its access line. Without it the field is absent rather than null: a missing
key and a null both mean "unknown", and omitting it keeps the common line short.

What is deliberately not logged
-------------------------------
The message is the record's, formatted as the call site wrote it. Nothing in
this module adds request bodies, objects or chunk text; the audit trail's rule
(identifiers, never content) holds for logs too.
"""
from __future__ import annotations

import json
import logging
from contextvars import ContextVar
from datetime import datetime, timezone

#: The gateway's own logger tree. Turning this up turns the app's chatter up
#: without touching uvicorn's access lines, which stay at INFO.
APP_LOGGER = "rag_store"

#: Set by the REST route wrapper for the duration of one request.
_request_id: ContextVar[str] = ContextVar("rag_store_request_id", default="")

#: The handler `configure()` installs, so a second call in the same process
#: (tests, a re-imported `__main__`) replaces its predecessor instead of
#: stacking a second copy of every line.
_HANDLER_NAME = "rag_store-json"

#: `python -m rag_store.gateway.main` runs the module as `__main__`, so its
#: `getLogger(__name__)` gets a logger called `__main__` — outside the package
#: tree, which means the level set on `rag_store` does not reach it and every
#: line says `__main__` instead of where it came from. The filter renames it on
#: the record, so the JSON shows the package and one level knob covers it.
_MAIN_MODULE = "__main__"


class _PackageNameFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if record.name == _MAIN_MODULE:
            record.name = f"{APP_LOGGER}.gateway"
        return True


class JsonFormatter(logging.Formatter):
    """A record as one JSON object on one line.

    `format()` returns a single line with no embedded newline: a multi-line
    message (a driver's error text, a stack trace) is folded into the `message`
    field, with exceptions carried separately in `exc_info`. A JSON consumer
    does not need the text to be pretty, and a line-oriented reader would break
    on it.
    """

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            # Local time with an explicit UTC offset: an operator reading the
            # log in a terminal and a shipper storing it in UTC can both order
            # events without guessing the host's zone.
            "time": datetime.fromtimestamp(record.created, tz=timezone.utc)
                              .astimezone().isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        request_id = _request_id.get()
        if request_id:
            payload["request_id"] = request_id
        if record.exc_info:
            # `formatException` already includes the traceback; putting it in
            # its own field keeps `message` greppable.
            payload["exception"] = self.formatException(record.exc_info)
        if record.stack_info:
            payload["stack"] = self.formatStack(record.stack_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def bind_request_id(value: str) -> None:
    """Scope `value` onto every log record made by this task from now on.

    Used by the REST wrapper so one request's application lines carry the same
    `x-request-id` as its access line. An empty value leaves the field out.
    """
    _request_id.set(value or "")


def configure(level: str = "INFO", *, stream=None) -> logging.Handler:
    """Install the JSON handler on the root logger and on uvicorn's.

    Idempotent by handler name: calling it twice leaves one handler, so a test
    that configures logging does not double every line for the next test.

    Returns the handler, so a caller (or a test) can attach its own stream
    without going through `logging.getLogger`.
    """
    formatter = JsonFormatter()
    handler = logging.StreamHandler(stream)
    handler.set_name(_HANDLER_NAME)
    handler.setFormatter(formatter)
    handler.addFilter(_PackageNameFilter())

    # One level for both sides. Splitting them (app at the configured level,
    # uvicorn fixed at INFO) meant `RAG_STORE_LOG_LEVEL=WARNING` silenced the
    # app and left every access line printing — not what "raise the level"
    # means to an operator.
    resolved = getattr(logging, level.upper(), logging.INFO)

    root = logging.getLogger()
    for existing in list(root.handlers):
        if existing.get_name() == _HANDLER_NAME:
            root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(resolved)

    # uvicorn's loggers are configured before `main()` runs and do not
    # propagate, so the root handler never sees them. Re-point them here and
    # clear uvicorn's own handlers: two handlers would print each line twice,
    # once as JSON and once as `INFO: ...`.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers = [handler]
        uvicorn_logger.propagate = False
        uvicorn_logger.setLevel(resolved)

    logging.getLogger(APP_LOGGER).setLevel(resolved)
    return handler
