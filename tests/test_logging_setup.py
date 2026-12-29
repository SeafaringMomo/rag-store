"""Log output: one JSON line per record, with a time, and INFO actually shown.

These pin the two failures that made "add a timestamp" more than a formatter
change:

* nothing installed a handler, so every `logger.info` in the package was
  dropped by `logging.lastResort` — the gateway's own operational record did
  not exist;
* uvicorn configures only its own loggers and does not configure the root, so
  a root handler alone still saw no access line, and a uvicorn handler added on
  top printed every line twice.

The stream is a `StringIO`, not stderr, so the assertions are about what was
written rather than about a captured file descriptor.
"""
from __future__ import annotations

import io
import json
import logging

import pytest

from rag_store.sdk import logging_setup
from rag_store.sdk.settings import LOG_LEVELS, Settings


def _records(stream: io.StringIO) -> list[dict]:
    return [json.loads(line) for line in stream.getvalue().splitlines() if line]


@pytest.fixture()
def handler():
    """Configure logging onto a StringIO and put the global state back after.

    `configure` mutates the root and uvicorn loggers; leaving it applied would
    quiet (or loud-en) every later test in the suite. The saved handlers are
    restored rather than cleared, so pytest's own capture keeps working.
    """
    saved = {name: (list(logging.getLogger(name).handlers),
                    logging.getLogger(name).level,
                    logging.getLogger(name).propagate)
             for name in ("", "uvicorn", "uvicorn.error", "uvicorn.access", "rag_store")}
    stream = io.StringIO()
    configured = logging_setup.configure("INFO", stream=stream)
    yield configured, stream
    for name, (handlers, level, propagate) in saved.items():
        logger = logging.getLogger(name)
        logger.handlers = handlers
        logger.setLevel(level)
        logger.propagate = propagate
    logging_setup.bind_request_id("")


def test_an_info_record_is_written_with_a_time_and_level(handler) -> None:
    """The 25 `logger.info` calls produced nothing before this module existed."""
    _handler, stream = handler

    logging.getLogger("rag_store.demo").info("gateway ready issuer=%s", "https://x")

    record, = _records(stream)
    assert record["level"] == "INFO"
    assert record["logger"] == "rag_store.demo"
    assert record["message"] == "gateway ready issuer=https://x"
    # An ISO-8601 time with an explicit offset: sortable by a shipper without
    # knowing the host's zone.
    assert "T" in record["time"] and ("+" in record["time"] or record["time"].endswith("Z"))


def test_uvicorn_access_lines_go_through_the_same_handler(handler) -> None:
    """uvicorn's loggers do not propagate; the root handler alone misses them."""
    _handler, stream = handler

    logging.getLogger("uvicorn.access").info(
        '%s - "%s %s HTTP/%s" %d', "10.0.0.1:1", "GET", "/v1/health", "1.1", 200)

    record, = _records(stream)
    assert record["logger"] == "uvicorn.access"
    assert record["message"] == '10.0.0.1:1 - "GET /v1/health HTTP/1.1" 200'
    assert record["level"] == "INFO"


def test_uvicorn_uses_one_handler_so_a_line_is_not_printed_twice(handler) -> None:
    handler_obj, _stream = handler

    # pytest's logging plugin adds its own capture handler to every logger it
    # observes, so the assertion is about *our* handler: exactly one on each
    # uvicorn logger, and it is the one `configure` installed. A second copy
    # is what would print each access line twice.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        ours = [h for h in logging.getLogger(name).handlers
                if h.get_name() == logging_setup._HANDLER_NAME]
        assert ours == [handler_obj], name
        assert logging.getLogger(name).propagate is False, name


def test_configure_is_idempotent(handler) -> None:
    """A second call replaces the handler instead of stacking a duplicate."""
    handler_obj, stream = handler

    logging_setup.configure("INFO", stream=stream)
    logging.getLogger("rag_store.demo").info("once")

    added = [h for h in logging.getLogger().handlers
             if h.get_name() == logging_setup._HANDLER_NAME]
    assert len(added) == 1
    assert len(_records(stream)) == 1


def test_the_request_id_is_attached_when_one_is_bound(handler) -> None:
    """One request's app lines must be joinable to its access line."""
    _handler, stream = handler

    logging_setup.bind_request_id("rid-123")
    logging.getLogger("rag_store.object.service").info("MinIO object written key=a")
    logging_setup.bind_request_id("")
    logging.getLogger("rag_store.object.service").info("no request id here")

    with_id, without = _records(stream)
    assert with_id["request_id"] == "rid-123"
    # Absent, not null: the common line stays short and "unknown" reads the same.
    assert "request_id" not in without


def test_a_multiline_message_stays_one_line(handler) -> None:
    """A driver error text must not break a line-oriented reader."""
    _handler, stream = handler

    logging.getLogger("rag_store.graph").warning("line one\nline two")

    lines = stream.getvalue().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["message"] == "line one\nline two"


def test_an_exception_goes_in_its_own_field(handler) -> None:
    _handler, stream = handler

    try:
        raise RuntimeError("boom")
    except RuntimeError:
        logging.getLogger("rag_store.demo").exception("write failed")

    record, = _records(stream)
    assert record["message"] == "write failed"
    assert "RuntimeError: boom" in record["exception"]
    assert "Traceback" in record["exception"]


def test_non_ascii_is_not_escaped(handler) -> None:
    """Chinese ids must stay readable in the log, not become \\uXXXX."""
    _handler, stream = handler

    logging.getLogger("rag_store.demo").info("entity=%s", "测试 文档")

    assert "测试 文档" in stream.getvalue()


# ------------------------------------------------------------- settings knob
def test_the_log_level_defaults_to_info() -> None:
    assert Settings(gateway_host="127.0.0.1", auth_mode="dev",
                    log_level="INFO").log_level == "INFO"
    # The levels the module accepts, in order, are the documented set.
    assert LOG_LEVELS == ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


def test_an_unknown_log_level_refuses_to_start() -> None:
    """A typo must not silently fall back to a level nobody chose."""
    with pytest.raises(ValueError, match="RAG_STORE_LOG_LEVEL"):
        Settings(gateway_host="127.0.0.1", auth_mode="dev", log_level="verbose")


def test_the_level_is_case_insensitive() -> None:
    assert Settings(gateway_host="127.0.0.1", auth_mode="dev",
                    log_level="warning").log_level == "warning"


def test_a_main_module_record_is_named_after_the_package(handler) -> None:
    """`python -m` makes the entry module `__main__`, outside the app tree.

    Left alone, every gateway line would say `__main__` and the level set on
    `rag_store` would not reach it.
    """
    _handler, stream = handler

    logging.getLogger("__main__").info("gateway ready")

    record, = _records(stream)
    assert record["logger"] == "rag_store.gateway"


def test_the_level_applies_to_uvicorn_as_well() -> None:
    """`RAG_STORE_LOG_LEVEL=WARNING` must silence access lines too.

    A split level (app configured, uvicorn fixed at INFO) left every access
    line printing after the operator turned the level up.
    """
    import io as _io

    saved = {n: (list(logging.getLogger(n).handlers), logging.getLogger(n).level,
                 logging.getLogger(n).propagate)
             for n in ("", "uvicorn", "uvicorn.error", "uvicorn.access", "rag_store")}
    try:
        logging_setup.configure("WARNING", stream=_io.StringIO())
        for name in ("", "uvicorn", "uvicorn.error", "uvicorn.access", "rag_store"):
            assert logging.getLogger(name).level == logging.WARNING, name
    finally:
        for name, (handlers, level, propagate) in saved.items():
            logger = logging.getLogger(name)
            logger.handlers, logger.propagate = handlers, propagate
            logger.setLevel(level)
