"""MinIO-backed object store: buckets, objects, listings and presigned URLs.

MCP is JSON-RPC, so large binaries never travel through it. Small artifacts
(conversion JSON/Markdown, single images) are inlined as base64; originals and
ZIP downloads get a presigned URL and the bytes move directly between client and
MinIO.
"""
from __future__ import annotations

import base64
import io
import logging
from datetime import datetime, timedelta

import urllib3
from minio import Minio
from minio.error import S3Error

from rag_store.sdk.settings import Settings, StorageEndpoints, load_settings

logger = logging.getLogger(__name__)


class ObjectStoreError(RuntimeError):
    """A storage failure with a message the caller can act on."""


class ObjectNotFound(ObjectStoreError):
    """The key does not exist in the bucket — a 404, not an upstream failure."""


class BucketNotFound(ObjectStoreError):
    """The bucket does not exist, and a write will not create it — a 404.

    Writes used to call `ensure_bucket`, so a mistyped bucket name silently
    created a new bucket and scattered objects across one nobody listed. A
    bucket is now made only by an explicit `bucket_ensure`; a caller that
    writes to an unknown one is told so.
    """

    def __init__(self, bucket: str):
        super().__init__(f"bucket {bucket!r} does not exist; create it first "
                         "(POST /v1/objects/buckets, or the bucket_ensure tool)")
        self.bucket = bucket


class ObjectTooLarge(ObjectStoreError):
    """The object exists but exceeds the inline ceiling — a 413, not a params error.

    Carries the facts a caller needs to switch to a presigned transfer, so the
    REST layer does not have to parse them back out of the message.
    """

    def __init__(self, key: str, size: int, max_bytes: int):
        super().__init__(
            f"object {key} is {size} bytes, above the {max_bytes}-byte inline limit; "
            "read it with a presigned GET (POST /v1/objects/{key}/presign, "
            "or the presign_get tool over MCP)")
        self.key = key
        self.size = size
        self.max_bytes = max_bytes


def _http_pool(connect: float = 5, read: float = 30, retries: int = 1) -> urllib3.PoolManager:
    return urllib3.PoolManager(
        timeout=urllib3.util.Timeout(connect=connect, read=read),
        retries=urllib3.util.Retry(total=retries, backoff_factor=0.2,
                                   status_forcelist=[500, 502, 503, 504]))


def _translate(key: str, exc: S3Error, action: str,
               bucket: str | None = None) -> ObjectStoreError:
    """Map an S3 failure onto the one the HTTP caller can act on.

    A missing key or bucket is the caller's answer (404), not a broken backend
    (502). Everything else stays an upstream error.
    """
    code = getattr(exc, "code", "")
    if code == "NoSuchBucket" and bucket:
        return BucketNotFound(bucket)
    if code in ("NoSuchKey", "NoSuchObject", "XMinioInvalidObjectName"):
        return ObjectNotFound(f"object {key} does not exist")
    return ObjectStoreError(f"MinIO {action} failed for {key}: {exc}")


def _translate_write(key: str, bucket: str, exc: S3Error) -> ObjectStoreError:
    """The write path's `_translate`: a missing bucket is a 404 too.

    `_require_bucket` already checked, but the bucket can vanish between the
    check and the PUT, and MinIO reports that with its own code.
    """
    if getattr(exc, "code", "") in ("NoSuchBucket",):
        return BucketNotFound(bucket)
    return ObjectStoreError(f"MinIO put failed for {key} in {bucket!r}: {exc}")


class ObjectStore:
    def __init__(self, settings: Settings | None = None,
                 endpoints: StorageEndpoints | None = None):
        self.settings = settings or load_settings()
        self.endpoints = endpoints or StorageEndpoints(self.settings)

    # ------------------------------------------------------------ client
    def client(self, *, probe: bool = False) -> Minio:
        # A bounded pool: MinIO's defaults can retry for minutes when the host is down.
        http_client = _http_pool(connect=3, read=5, retries=0) if probe else None
        kwargs = {"http_client": http_client} if http_client is not None else {}
        return Minio(self.endpoints.minio_endpoint(),
                     access_key=self.settings.minio_access_key,
                     secret_key=self.settings.minio_secret_key,
                     secure=self.settings.minio_secure, **kwargs)

    def ensure_bucket(self, store: Minio | None = None, bucket: str | None = None,
                      probe: bool = False) -> tuple[Minio, bool]:
        """Return a client and the configured bucket, creating the bucket if absent."""
        store = store or self.client(probe=probe)
        name = bucket or self.settings.minio_bucket
        if store.bucket_exists(name):
            return store, False
        store.make_bucket(name)
        logger.info("MinIO bucket created name=%s endpoint=%s", name, self.endpoints.minio_endpoint())
        return store, True

    # ------------------------------------------------------------ write
    def put_object(self, data: bytes, key: str, content_type: str = "application/octet-stream",
                   bucket: str | None = None) -> dict:
        name = bucket or self.settings.minio_bucket
        # Deliberately not `ensure_bucket`: creating a bucket is a separate,
        # explicit act, so a typo in `?bucket=` cannot spawn one.
        store = self.client()
        self._require_bucket(store, name)
        try:
            result = store.put_object(name, key, io.BytesIO(data), length=len(data),
                                      content_type=content_type)
        except S3Error as exc:
            raise _translate_write(key, name, exc) from exc
        logger.info("MinIO object written key=%s bytes=%d", key, len(data))
        return {"bucket": name, "key": key, "size": len(data),
                "etag": getattr(result, "etag", "") or ""}

    def _require_bucket(self, store: Minio, name: str) -> None:
        """Refuse a write into a bucket that does not exist.

        One `bucket_exists` call per write; it is a HEAD on the bucket, cheap
        next to the PUT itself, and it is what turns a silent misplacement
        into a 404.
        """
        try:
            exists = store.bucket_exists(name)
        except S3Error as exc:
            raise ObjectStoreError(f"MinIO bucket check failed for {name!r}: {exc}") from exc
        if not exists:
            raise BucketNotFound(name)

    def remove_object(self, key: str, bucket: str | None = None) -> dict:
        """Delete one key, reporting whether anything was actually there.

        S3 `remove_object` is idempotent and succeeds on a missing key, so the
        old `removed: 1` was a lie for every typo: a caller deleting a
        mis-spelled key saw success and believed the object was gone, or worse,
        believed a *delete* had confirmed the key existed. One extra stat costs
        a round trip and makes the answer true.
        """
        name = bucket or self.settings.minio_bucket
        store = self.client()
        try:
            store.stat_object(name, key)
        except S3Error as exc:
            if getattr(exc, "code", "") in ("NoSuchKey", "NoSuchObject",
                                            "XMinioInvalidObjectName"):
                return {"bucket": name, "removed": 0, "keys": []}
            raise _translate(key, exc, "remove", name) from exc
        try:
            store.remove_object(name, key)
        except S3Error as exc:
            raise _translate(key, exc, "remove", name) from exc
        logger.info("MinIO object removed key=%s", key)
        return {"bucket": name, "removed": 1, "keys": [key]}

    def remove_prefix(self, prefix: str, bucket: str | None = None, limit: int = 1000) -> dict:
        name = bucket or self.settings.minio_bucket
        store = self.client()
        removed: list[str] = []
        try:
            for entry in store.list_objects(name, prefix=prefix, recursive=True):
                if len(removed) >= limit:
                    break
                store.remove_object(name, entry.object_name)
                removed.append(entry.object_name)
        except S3Error as exc:
            raise _translate(prefix, exc, "prefix removal", name) from exc
        logger.info("MinIO prefix removed prefix=%s count=%d", prefix, len(removed))
        return {"bucket": name, "removed": len(removed), "keys": removed}

    # ------------------------------------------------------------- read
    def stat_object(self, key: str, bucket: str | None = None) -> dict:
        name = bucket or self.settings.minio_bucket
        try:
            stat = self.client().stat_object(name, key)
        except S3Error as exc:
            raise _translate(key, exc, "stat", name) from exc
        modified = getattr(stat, "last_modified", None)
        return {"bucket": name, "key": key, "size": int(getattr(stat, "size", 0) or 0),
                "etag": getattr(stat, "etag", "") or "",
                "content_type": getattr(stat, "content_type", "") or "",
                "last_modified": modified.isoformat() if isinstance(modified, datetime) else None}

    def get_object(self, key: str, bucket: str | None = None,
                   max_bytes: int | None = None) -> dict:
        """Read a whole object, enforcing an inline size ceiling."""
        name = bucket or self.settings.minio_bucket
        store = self.client()
        try:
            stat = store.stat_object(name, key)
            size = int(getattr(stat, "size", 0) or 0)
            content_type = getattr(stat, "content_type", "") or ""
            if max_bytes is not None and size > max_bytes:
                raise ObjectTooLarge(key, size, max_bytes)
            try:
                response = store.get_object(name, key)
            except S3Error as exc:
                raise _translate(key, exc, "get", name) from exc
            try:
                payload = response.read()
            finally:
                response.close()
                response.release_conn()
        except S3Error as exc:
            raise _translate(key, exc, "get", name) from exc
        return {"bucket": name, "key": key, "size": len(payload),
                "content_type": content_type, "encoding": "base64",
                "data": base64.b64encode(payload).decode("ascii"), "truncated": False}

    def list_objects(self, prefix: str = "", bucket: str | None = None,
                     limit: int = 1000) -> dict:
        name = bucket or self.settings.minio_bucket
        store = self.client()
        objects = []
        truncated = False
        try:
            for entry in store.list_objects(name, prefix=prefix, recursive=True):
                if len(objects) >= limit:
                    truncated = True
                    break
                modified = getattr(entry, "last_modified", None)
                objects.append({
                    "key": entry.object_name,
                    "size": int(getattr(entry, "size", 0) or 0),
                    "etag": getattr(entry, "etag", "") or "",
                    "last_modified": modified.isoformat() if isinstance(modified, datetime) else None,
                })
        except S3Error as exc:
            raise _translate(prefix, exc, "list", name) from exc
        return {"bucket": name, "prefix": prefix, "count": len(objects),
                "truncated": truncated, "objects": objects}

    def presign(self, key: str, method: str = "GET", bucket: str | None = None,
                expires_in: int | None = None) -> dict:
        name = bucket or self.settings.minio_bucket
        ttl = timedelta(seconds=expires_in or self.settings.presign_ttl)
        store = self.client()
        try:
            if method.upper() == "PUT":
                url = store.presigned_put_object(name, key, expires=ttl)
            else:
                url = store.presigned_get_object(name, key, expires=ttl)
        except S3Error as exc:
            raise _translate(key, exc, "presign", name) from exc
        return {"bucket": name, "key": key, "url": url,
                "method": method.upper(), "expires_in": int(ttl.total_seconds())}

    def health(self) -> dict:
        endpoint = self.endpoints.minio_endpoint()
        bucket = self.settings.minio_bucket
        try:
            # Read-only on purpose: a health probe must not create a bucket.
            # It reports whether the configured one already exists instead.
            store = self.client(probe=True)
            store.bucket_exists(bucket)
            buckets = [b.name for b in store.list_buckets()]
            return {"status": "connected", "endpoint": endpoint, "bucket": bucket,
                    "buckets": buckets, "bucket_ready": bucket in buckets}
        except Exception as exc:
            return {"status": "error", "endpoint": endpoint, "bucket": bucket,
                    "error": str(exc)[:300]}
