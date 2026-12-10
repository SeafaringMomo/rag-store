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
OBJECT_KEY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,1023}$")
DOCUMENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
VECTOR_ENCODINGS = ("f32_base64", "f32_list")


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


def object_key(value: str) -> str:
    key = (value or "").strip()
    if not key or not OBJECT_KEY_PATTERN.match(key):
        raise ValidationFailure("object key has invalid characters")
    if any(part in (".", "..") for part in key.split("/")):
        raise ValidationFailure("object key must not contain '.' or '..' path segments")
    return key


def object_prefix(value: str) -> str:
    prefix = (value or "").strip().lstrip("/")
    if not prefix:
        raise ValidationFailure("prefix must not be empty")
    if not OBJECT_KEY_PATTERN.match(prefix.rstrip("/")):
        raise ValidationFailure("prefix has invalid characters")
    return prefix


def bounded_top_k(value: int, maximum: int = 50) -> int:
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
