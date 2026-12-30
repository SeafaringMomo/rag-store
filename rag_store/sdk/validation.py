"""Semantic and output-schema validation shared by every MCP service.

The SDK already enforces the *type* contract generated from each tool's
annotation. This module adds what types cannot express — naming rules, bounds,
allowlists, encodings — and validates tool *outputs* so a regression in a
service surfaces as a counted `schema_violation` instead of silently shipping a
malformed payload to the caller.
"""
from __future__ import annotations

import base64
import binascii
import re
from typing import Any, Sequence, TypeVar

import numpy as np
from pydantic import BaseModel, ValidationError

from rag_store.sdk import metrics

TModel = TypeVar("TModel", bound=BaseModel)

# Milvus accepts letters, digits, underscores; keep it strict so a typo cannot
# create a second collection next to the intended one.
COLLECTION_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,254}$")
DOCUMENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
OBJECT_KEY_MAX_LENGTH = 1024
# S3/MinIO cap a single path segment at 255 *bytes*. The gateway used to count
# characters, so 300 Chinese characters (900 bytes) passed here and then failed
# inside MinIO with a message that echoed the whole key.
OBJECT_KEY_MAX_BYTES = 1024
OBJECT_KEY_SEGMENT_MAX_BYTES = 255
VECTOR_ENCODINGS = ("f32_base64", "f32_list")

# What an object key may not carry, whatever else it says. S3 itself stores any
# UTF-8 key, so a real file name ("报告 (v2).pdf") must survive; the rules below
# are the ones that stop a key from being ambiguous or dangerous rather than
# merely unusual. Control characters are rejected because they are invisible in
# a log line and a console listing.
_OBJECT_KEY_FORBIDDEN = frozenset(chr(code) for code in range(0x20)) | {"\x7f"}
_OBJECT_KEY_REASONS = ("key must not be empty",
                       "key must not exceed 1024 bytes",
                       "key must not start with '/'",
                       "key must not contain '.' or '..' path segments",
                       "key must not contain control characters",
                       "each key path segment must not exceed 255 bytes")



class ValidationFailure(ValueError):
    """A caller-supplied argument violates a semantic rule."""


def collection_name(value: str) -> str:
    name = (value or "").strip()
    if not COLLECTION_PATTERN.match(name):
        raise ValidationFailure(
            "collection must start with a letter or underscore and contain only "
            "letters, digits and underscores")
    return name


def document_id(value: str) -> str:
    text = (value or "").strip()
    if not DOCUMENT_ID_PATTERN.match(text):
        raise ValidationFailure("document_id must be 1-128 chars of letters, digits, '-' or '_'")
    return text


def _object_key_problem(key: str) -> str:
    """The first rule `key` breaks, or an empty string when it is acceptable.

    Separate from `object_key` so a prefix can be checked with the same rules:
    the two must not drift, and a prefix is a key without the trailing leaf.
    """
    if not key:
        return _OBJECT_KEY_REASONS[0]
    # Byte length, not character count: MinIO's limits are on bytes, so a
    # multibyte name must be measured the way the backend measures it.
    if len(key.encode("utf-8")) > OBJECT_KEY_MAX_BYTES:
        return _OBJECT_KEY_REASONS[1]
    if key.startswith("/"):
        return _OBJECT_KEY_REASONS[2]
    if any(part in (".", "..") for part in key.split("/")):
        return _OBJECT_KEY_REASONS[3]
    if any(ch in _OBJECT_KEY_FORBIDDEN for ch in key):
        return _OBJECT_KEY_REASONS[4]
    if any(len(part.encode("utf-8")) > OBJECT_KEY_SEGMENT_MAX_BYTES
           for part in key.split("/")):
        return _OBJECT_KEY_REASONS[5]
    return ""


def object_key(value: str) -> str:
    """An object key: any UTF-8 text S3 would accept, minus the unsafe shapes.

    Deliberately *not* a `[A-Za-z0-9._/-]` allowlist. That rejected every real
    file name outside ASCII — a Chinese document name could not be stored at
    all — while stopping nothing S3 does not already normalise. The ASCII rule
    stays on `collection` (Milvus has no such latitude); the object store is
    S3's, so it follows S3's contract.
    """
    key = value or ""
    problem = _object_key_problem(key)
    if problem:
        raise ValidationFailure(problem)
    return key


def object_prefix(value: str) -> str:
    prefix = (value or "").lstrip("/")
    if not prefix:
        raise ValidationFailure("prefix must not be empty")
    # A trailing '/' is the normal way to scope a listing to one directory; the
    # rules apply to the part before it.
    problem = _object_key_problem(prefix.rstrip("/"))
    if problem:
        raise ValidationFailure(f"prefix: {problem}")
    return prefix


#: Upper bound for `top_k`. 200 covers LightRAG's `TOP_K=40`/`chunk_top_k` and
#: leaves room for callers that raise it; the old 50 rejected anything above the
#: default with a bare 422 and no way to configure it. The gate is a setting so
#: a deployment can raise it (RAG_STORE_MAX_TOP_K) without a code change.
DEFAULT_MAX_TOP_K = 200


def bounded_top_k(value: int, maximum: int = DEFAULT_MAX_TOP_K) -> int:
    if value < 1 or value > maximum:
        raise ValidationFailure(f"top_k must be between 1 and {maximum}")
    return value


def bounded_limit(value: int, maximum: int = 1000) -> int:
    """Page size for a listing; 1..maximum, so one call cannot ask for all rows."""
    if value < 1 or value > maximum:
        raise ValidationFailure(f"limit must be between 1 and {maximum}")
    return value


def bounded_ttl(value: int, minimum: int = 60, maximum: int = 7 * 24 * 3600) -> int:
    """Presigned-URL lifetime; the floor prevents a URL that is already expired."""
    if value < minimum or value > maximum:
        raise ValidationFailure(
            f"expires_in must be between {minimum} and {maximum} seconds")
    return value


def bounded_depth(value: int, maximum: int = 3) -> int:
    """Traversal depth. Bounded because variable-length Cypher grows fast."""
    if value < 1 or value > maximum:
        raise ValidationFailure(f"depth must be between 1 and {maximum}")
    return value


# Entity ids are bound as Cypher *parameters*, so they never need character
# escaping for safety. The rule here is hygiene plus the length the store's
# index expects: no control characters, no backticks (which would be confusing
# next to label quoting), and not only whitespace. Unicode is allowed because
# LightRAG entities are frequently Chinese names.
_ENTITY_FORBIDDEN = re.compile(r"[\x00-\x1f\x7f`]")


def entity_id(value: str) -> str:
    text = (value or "").strip()
    if not text:
        raise ValidationFailure("entity_id must not be empty")
    if len(text) > 255:
        raise ValidationFailure("entity_id exceeds 255 characters")
    if _ENTITY_FORBIDDEN.search(text):
        raise ValidationFailure("entity_id must not contain control characters or backticks")
    return text


def source_id(value: str) -> str:
    """A `source_id` as used by `DELETE /v1/graph/source/{source_id}`.

    LightRAG derives `source_id` from document names, so it may contain `/`
    (and is URL-decoded out of the path): the same characters an entity id may
    carry are allowed, with the same length bound. Control characters are still
    refused — they are invisible in an audit line.
    """
    text = (value or "").strip()
    if not text:
        raise ValidationFailure("source_id must not be empty")
    if len(text) > 255:
        raise ValidationFailure("source_id exceeds 255 characters")
    if _ENTITY_FORBIDDEN.search(text):
        raise ValidationFailure("source_id must not contain control characters or backticks")
    return text


def non_empty_text(value: str, field: str, maximum: int) -> str:
    text = (value or "").strip()
    if not text:
        raise ValidationFailure(f"{field} must not be empty")
    if len(text) > maximum:
        raise ValidationFailure(f"{field} exceeds {maximum} characters")
    return text


# --------------------------------------------------------------- vectors
def decode_vectors(vectors_b64: Sequence[str], dimension: int | None = None,
                   *, field: str = "vectors") -> list[list[float]]:
    """Decode little-endian float32 blobs into Milvus-ready float lists.

    Base64 rather than decimal JSON: a 1024-dimension vector is ~5.5 KB instead
    of ~8 KB of text, which keeps batches inside the transport body limit.
    """
    if not vectors_b64:
        raise ValidationFailure(f"{field} must not be empty")
    decoded: list[list[float]] = []
    expected = dimension
    for index, blob in enumerate(vectors_b64):
        try:
            raw = base64.b64decode(blob, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValidationFailure(f"{field}[{index}] is not valid base64") from exc
        if len(raw) % 4:
            raise ValidationFailure(f"{field}[{index}] length is not a multiple of 4 bytes")
        array = np.frombuffer(raw, dtype="<f4")
        if array.size == 0:
            raise ValidationFailure(f"{field}[{index}] is empty")
        if expected is None:
            expected = int(array.size)
        elif int(array.size) != expected:
            raise ValidationFailure(
                f"{field}[{index}] has dimension {array.size}, expected {expected}")
        if not np.all(np.isfinite(array)):
            raise ValidationFailure(f"{field}[{index}] contains non-finite values")
        decoded.append(array.astype("float32").tolist())
    return decoded


def decode_query_vector(payload: str, encoding: str = "f32_base64") -> list[float]:
    if encoding == "f32_base64":
        return decode_vectors([payload], field="query_vector")[0]
    if encoding == "f32_list":
        raise ValidationFailure("f32_list is not accepted for query_vector; use f32_base64")
    raise ValidationFailure(f"unsupported encoding {encoding!r}")


def encode_vector(vector: Sequence[float]) -> str:
    return base64.b64encode(np.asarray(vector, dtype="<f4").tobytes()).decode("ascii")


# --------------------------------------------------------------- outputs
def validate_output(model: type[TModel], payload: Any, *, server: str,
                    tool: str) -> TModel:
    """Coerce a handler's return value into its declared contract."""
    try:
        return model.model_validate(payload)
    except ValidationError as exc:
        metrics.SCHEMA_VIOLATIONS.labels(server=server, tool=tool).inc()
        raise ValidationFailure(
            f"tool {tool} produced an invalid result: {exc.errors()[:3]}") from exc
