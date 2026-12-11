"""Wire contracts for the object storage (MinIO) MCP service."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class ObjectHealth(BaseModel):
    status: Literal["connected", "error"]
    endpoint: str = ""
    bucket: str = ""
    bucket_ready: bool = False
    """Whether the configured bucket exists. A health probe never creates it."""
    buckets: list[str] = Field(default_factory=list)
    error: str | None = None


class BucketResult(BaseModel):
    bucket: str
    created: bool = False


class ObjectStat(BaseModel):
    bucket: str
    key: str
    size: int = 0
    etag: str = ""
    content_type: str = ""
    last_modified: str | None = None


class ObjectWritten(BaseModel):
    bucket: str
    key: str
    size: int = 0
    etag: str = ""


class ObjectPayload(BaseModel):
    """Inline object body, base64 encoded (small objects only)."""

    bucket: str
    key: str
    size: int = 0
    content_type: str = ""
    encoding: Literal["base64"] = "base64"
    data: str
    truncated: bool = False


class ObjectEntry(BaseModel):
    key: str
    size: int = 0
    etag: str = ""
    last_modified: str | None = None


class ObjectList(BaseModel):
    bucket: str
    prefix: str = ""
    count: int = 0
    truncated: bool = False
    objects: list[ObjectEntry] = Field(default_factory=list)


class RemoveResult(BaseModel):
    bucket: str
    removed: int = 0
    keys: list[str] = Field(default_factory=list)


class PresignResult(BaseModel):
    bucket: str
    key: str
    url: str
    method: Literal["GET", "PUT"]
    expires_in: int
