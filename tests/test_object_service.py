"""Direct tests for `ObjectStore` against a fake MinIO client.

Every other object test injects a *fake store*, so the store's own logic — the
part that talks to `minio.Minio` and decides what a failure means — was never
exercised. That is exactly where `remove_object` reported `removed: 1` for a key
that did not exist.
"""
from __future__ import annotations

import pytest
from minio.error import S3Error

from rag_store.object.service import (BucketNotFound, ObjectNotFound, ObjectStore,
                                     ObjectTooLarge)


def s3_error(code: str) -> S3Error:
    """`S3Error`'s first parameter is the HTTP response, then the code."""
    return S3Error(None, code, f"{code} happened", "resource", "request", "host")


class FakeMinio:
    """The handful of `Minio` methods the store calls, with S3's semantics."""

    def __init__(self, objects: dict[str, bytes] | None = None,
                 buckets: set[str] | None = None) -> None:
        self.objects = dict(objects or {})
        self.buckets = set(buckets if buckets is not None else {"test-documents"})
        self.removed: list[tuple[str, str]] = []

    # `ObjectStore.client()` returns this, so the names must match minio's.
    def stat_object(self, bucket: str, key: str):
        if bucket not in self.buckets:
            raise s3_error("NoSuchBucket")
        if key not in self.objects:
            raise s3_error("NoSuchKey")
        return type("Stat", (), {
            "size": len(self.objects[key]), "etag": "etag",
            "content_type": "text/plain", "last_modified": None})()

    def remove_object(self, bucket: str, key: str) -> None:
        # S3 semantics: deleting a missing key succeeds silently.
        self.removed.append((bucket, key))
        self.objects.pop(key, None)

    def get_object(self, bucket: str, key: str):
        if key not in self.objects:
            raise s3_error("NoSuchKey")
        data = self.objects[key]

        class Response:
            def read(self_inner) -> bytes:
                return data

            def close(self_inner) -> None:
                pass

            def release_conn(self_inner) -> None:
                pass

        return Response()

    def list_objects(self, bucket: str, prefix: str = "", recursive: bool = True):
        return [type("E", (), {"object_name": k})() for k in sorted(self.objects)
                if k.startswith(prefix)]


def store_with(fake: FakeMinio) -> ObjectStore:
    store = ObjectStore()
    store.client = lambda **_: fake          # type: ignore[method-assign]
    store.settings = type("S", (), {"minio_bucket": "test-documents"})()
    return store


# --------------------------------------------------------- remove_object
def test_removing_a_missing_key_reports_zero_and_does_not_touch_minio() -> None:
    fake = FakeMinio(objects={"documents/a.md": b"x"})
    store = store_with(fake)

    result = store.remove_object("documents/typo.md")

    assert result == {"bucket": "test-documents", "removed": 0, "keys": []}
    # Nothing was sent: a delete for a key known to be absent is a wasted write.
    assert fake.removed == []


def test_removing_an_existing_key_reports_one() -> None:
    fake = FakeMinio(objects={"documents/a.md": b"x"})
    store = store_with(fake)

    result = store.remove_object("documents/a.md")

    assert result == {"bucket": "test-documents", "removed": 1, "keys": ["documents/a.md"]}
    assert fake.removed == [("test-documents", "documents/a.md")]


def test_removing_from_a_missing_bucket_is_a_404_not_a_success() -> None:
    fake = FakeMinio(buckets=set())
    store = store_with(fake)

    with pytest.raises(BucketNotFound):
        store.remove_object("documents/a.md")


# ------------------------------------------------------------- read path
def test_reading_a_missing_key_raises_object_not_found() -> None:
    """It answered 502 `upstream_error`, which blames the backend for a typo."""
    store = store_with(FakeMinio())

    with pytest.raises(ObjectNotFound):
        store.get_object("documents/typo.md")


def test_reading_above_the_inline_limit_raises_too_large_with_the_presign_hint() -> None:
    store = store_with(FakeMinio(objects={"big.bin": b"x" * 100}))

    with pytest.raises(ObjectTooLarge) as caught:
        store.get_object("big.bin", max_bytes=10)

    assert caught.value.size == 100
    assert caught.value.max_bytes == 10


# ----------------------------------------------------------- key handling
def test_a_multibyte_key_under_the_byte_limit_reaches_minio_intact() -> None:
    """The byte limit must not corrupt or reject a legitimate Chinese key."""
    fake = FakeMinio(objects={"documents/报告.md": b"ok"})
    store = store_with(fake)

    payload = store.get_object("documents/报告.md")

    assert payload["key"] == "documents/报告.md"
