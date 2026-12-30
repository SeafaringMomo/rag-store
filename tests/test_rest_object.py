"""`/v1/objects`: write, read, HEAD, presign, delete, buckets.

The gateway and its three stores are faked in `conftest.py`; what these pin is
the HTTP behaviour, not Milvus or MinIO.
"""
from __future__ import annotations

import base64
import time

import pytest

from tests.conftest import AUTH, rest_app


# ----------------------------------------------------------------- object
def test_object_round_trip(rest_app) -> None:
    client, *_ = rest_app
    body = {"data": base64.b64encode(b"hello").decode(), "content_type": "text/plain"}

    assert client.put("/v1/objects/documents/d1/a.md", headers=AUTH,
                      json=body).status_code == 200
    got = client.get("/v1/objects/documents/d1/a.md", headers=AUTH)
    assert got.status_code == 200
    assert base64.b64decode(got.json()["data"]) == b"hello"

    listed = client.get("/v1/objects", headers=AUTH, params={"prefix": "documents/"})
    assert listed.json()["count"] == 1

    removed = client.delete("/v1/objects/documents/d1/a.md", headers=AUTH)
    assert removed.json()["removed"] == 1


def test_object_path_traversal_is_refused(rest_app) -> None:
    """`..` in a key must never reach the object store."""
    client, *_ = rest_app

    # Percent-encoded so the HTTP client does not collapse it client-side: the
    # server is what must refuse it.
    response = client.put("/v1/objects/documents/%2E%2E/etc/passwd", headers=AUTH,
                          json={"data": base64.b64encode(b"x").decode()})

    assert response.status_code == 422


def test_object_key_accepts_real_file_names(rest_app) -> None:
    """B1: a Chinese / spaced / parenthesised name must be storable.

    The old `[A-Za-z0-9._/-]` allowlist rejected every non-ASCII file name, so
    a Chinese document could not be uploaded at all — the client had to
    base64url the name into an unreadable key. S3 accepts any UTF-8 key, and so
    must the gateway.
    """
    client, _vector, objects, _graph = rest_app

    for key in ("documents/d1/报告.pdf", "documents/d1/my report.pdf",
                "documents/d1/report(v2).pdf", "documents/d1/a#b&c.md"):
        # Quoted the way a real client must quote it: `#` and a space are not
        # legal raw in a path, so the *client* encodes them and the gateway
        # decodes back to the original name. A 200 here is the point of B1.
        from urllib.parse import quote

        response = client.put(f"/v1/objects/{quote(key)}", headers=AUTH,
                              json={"data": base64.b64encode(b"x").decode()})
        assert response.status_code == 200, key
        assert key in objects.objects, key


def test_object_key_still_refuses_traversal_and_leading_slash(rest_app) -> None:
    """Widening the allowlist must not widen the path-traversal guard."""
    from rag_store.sdk import validation

    for key in ("documents/../secret", "a/./b", "/abs/path", "a\x00b", "a\tb"):
        with pytest.raises(validation.ValidationFailure):
            validation.object_key(key)

    with pytest.raises(validation.ValidationFailure):
        validation.object_prefix("")


def test_object_put_honours_the_bucket_parameter(rest_app) -> None:
    """B2: `?bucket=` on PUT used to be silently dropped.

    Every other object route read it, so a client following the convention wrote
    into the default bucket and the response still named the bucket it asked
    for. The write must land where the caller said.
    """
    client, _vector, objects, _graph = rest_app

    response = client.put("/v1/objects/probe/x.txt?bucket=other-bucket", headers=AUTH,
                          json={"data": base64.b64encode(b"hi").decode()})

    assert response.status_code == 200
    assert response.json()["bucket"] == "other-bucket"
    assert objects.last_bucket == "other-bucket"


def test_object_put_into_a_missing_bucket_is_404_and_creates_nothing(rest_app) -> None:
    """A write never creates a bucket.

    Writes used to call `ensure_bucket`, so a mistyped `?bucket=` silently
    created a new bucket and scattered objects into one nobody listed. The
    write must be refused, and the bucket list must be unchanged.
    """
    client, _vector, objects, _graph = rest_app
    before = set(objects.buckets)

    response = client.put("/v1/objects/probe/x.txt?bucket=typo-bucket", headers=AUTH,
                          json={"data": base64.b64encode(b"hi").decode()})

    assert response.status_code == 404
    body = response.json()
    assert body["error"] == "not_found"
    assert "typo-bucket" in body["message"]
    assert "does not exist" in body["message"]
    assert set(objects.buckets) == before
    assert "probe/x.txt" not in objects.objects


def test_object_put_into_an_existing_bucket_still_works(rest_app) -> None:
    """The gate must not break the normal path."""
    client, _vector, objects, _graph = rest_app

    response = client.put("/v1/objects/probe/x.txt?bucket=other-bucket", headers=AUTH,
                          json={"data": base64.b64encode(b"hi").decode()})

    assert response.status_code == 200
    assert response.json()["bucket"] == "other-bucket"
    assert objects.last_bucket == "other-bucket"


def test_object_openapi_documents_the_bucket_parameter(rest_app) -> None:
    """The document and the implementation must agree on `?bucket=`."""
    client, *_ = rest_app

    document = client.get("/v1/openapi.json", headers=AUTH).json()
    for operation in ("put", "get", "head", "delete"):
        params = document["paths"]["/v1/objects/{key}"][operation]["parameters"]
        assert any(p["name"] == "bucket" for p in params), operation
    presign = document["paths"]["/v1/objects/{key}/presign"]["post"]["parameters"]
    assert any(p["name"] == "bucket" for p in presign)


def test_object_get_returns_404_for_a_missing_key(rest_app) -> None:
    """A missing object is the caller's answer, not an upstream failure."""
    from rag_store.object.service import ObjectNotFound

    client, _vector, objects, _graph = rest_app

    def raise_not_found(key, bucket=None, max_bytes=None):
        raise ObjectNotFound(f"object {key} does not exist")

    objects.get_object = raise_not_found
    response = client.get("/v1/objects/documents/d1/missing.md", headers=AUTH)

    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


def test_object_get_returns_413_with_a_presign_hint(rest_app) -> None:
    """B3: "too large" is not a bad parameter, and the caller needs a way out.

    It used to surface as 502 `upstream_error` with an MCP-only hint
    (`presign_get`), leaving a REST client with no discoverable next step.
    """
    from rag_store.object.service import ObjectTooLarge

    client, _vector, objects, _graph = rest_app

    def raise_too_large(key, bucket=None, max_bytes=None):
        raise ObjectTooLarge(key, 2_000_000, 1_000_000)

    objects.get_object = raise_too_large
    response = client.get("/v1/objects/documents/d1/big.pdf", headers=AUTH)

    assert response.status_code == 413
    body = response.json()
    assert body["error"] == "payload_too_large"
    assert body["detail"]["size"] == 2_000_000
    assert body["detail"]["presign_endpoint"] == "/v1/objects/documents/d1/big.pdf/presign"


def test_unknown_v1_path_returns_an_error_body(rest_app) -> None:
    """B8: unknown routes must be JSON, not `text/plain` "Not Found".

    A generated client calls `.json()` on every response; plain text makes it
    raise a parse error instead of reporting a 404.
    """
    client, *_ = rest_app

    response = client.get("/v1/vector/nope", headers=AUTH)

    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["error"] == "not_found"


def test_collection_drop_removes_it_and_404s_when_absent(rest_app) -> None:
    """B7: cleanup without reaching past the gateway for pymilvus."""
    client, vector, *_ = rest_app

    dropped = client.delete("/v1/vector/collections/tmp_documents", headers=AUTH)
    assert dropped.status_code == 200
    assert dropped.json() == {"collection": "tmp_documents", "dropped": True}
    assert vector.dropped == ["tmp_documents"]


def test_collection_drop_returns_404_for_a_missing_collection(rest_app) -> None:
    """A mistyped drop is a 404, matching the document's error table."""
    from rag_store.vector.service import CollectionNotFound

    client, vector, *_ = rest_app

    def raise_not_found(_client, name):
        raise CollectionNotFound(f"collection {name!r} does not exist")

    vector.drop_collection = raise_not_found
    response = client.delete("/v1/vector/collections/typo", headers=AUTH)

    assert response.status_code == 404
    assert response.json()["error"] == "not_found"


# ------------------------------------------------- C1: key limits by bytes
def test_a_key_over_the_segment_byte_limit_is_rejected() -> None:
    """300 Chinese characters is 900 bytes: under 1024 chars, over 255 bytes.

    Counting characters let this through to MinIO, which rejected it with a
    message that echoed the whole key.
    """
    from rag_store.sdk import validation

    with pytest.raises(validation.ValidationFailure) as caught:
        validation.object_key("报" * 300)

    assert "255 bytes" in str(caught.value)


def test_each_key_segment_is_measured_in_bytes() -> None:
    from rag_store.sdk import validation

    assert validation.object_key("a" * 255) == "a" * 255
    assert validation.object_key("报" * 85) == "报" * 85      # 255 bytes exactly
    with pytest.raises(validation.ValidationFailure):
        validation.object_key("报" * 86)                      # 258 bytes


def test_a_short_chinese_key_is_still_accepted() -> None:
    """The byte limit must not become an ASCII-only rule by the back door."""
    from rag_store.sdk import validation

    assert validation.object_key("documents/报告 (v2).pdf") == "documents/报告 (v2).pdf"


# --------------------------------------------------------- C3: removed count
def test_deleting_a_missing_key_reports_zero_removed(rest_app) -> None:
    """`removed: 1` for a typo told the caller an object was gone when none was."""
    client, *_ = rest_app

    response = client.delete("/v1/objects/documents/nope.md", headers=AUTH)

    assert response.status_code == 200
    assert response.json()["removed"] == 0
    assert response.json()["keys"] == []


def test_deleting_an_existing_key_reports_one_removed(rest_app) -> None:
    client, _, objects, _ = rest_app
    client.put("/v1/objects/documents/gone.md", headers=AUTH,
               json={"data": base64.b64encode(b"x").decode()})

    response = client.delete("/v1/objects/documents/gone.md", headers=AUTH)

    assert response.json()["removed"] == 1
    assert response.json()["keys"] == ["documents/gone.md"]


# --------------------------------------------- C4: the buckets namespace
def test_deleting_the_buckets_path_is_refused_not_treated_as_a_key(rest_app) -> None:
    """It answered 200 with `removed: 1`, so a caller believed a bucket was gone."""
    client, _, objects, _ = rest_app

    response = client.delete("/v1/objects/buckets/test-documents", headers=AUTH)

    assert response.status_code == 400
    assert response.json()["error"] == "invalid_request"
    assert "bucket" in response.json()["message"].lower()
    # Nothing was removed, and the reserved key was never touched.
    assert objects.objects == {}


@pytest.mark.parametrize("method", ["GET", "HEAD", "PUT", "DELETE"])
def test_every_object_method_refuses_the_buckets_namespace(rest_app, method) -> None:
    client, *_ = rest_app
    kwargs = {"json": {"data": base64.b64encode(b"x").decode()}} if method == "PUT" else {}

    response = client.request(method, "/v1/objects/buckets/whatever",
                              headers=AUTH, **kwargs)

    # HEAD carries no body by definition, so only its status is assertable.
    assert response.status_code == 400
    if method != "HEAD":
        assert response.json()["error"] == "invalid_request"


# ------------------------------------------- C5: bucket query parameter
def test_ensure_bucket_honours_the_query_parameter(rest_app) -> None:
    """It silently answered for the default bucket instead."""
    client, _, objects, _ = rest_app

    response = client.post("/v1/objects/buckets?bucket=from-query", headers=AUTH, json={})

    assert response.status_code == 200
    assert response.json()["bucket"] == "from-query"


def test_ensure_bucket_rejects_a_query_body_disagreement(rest_app) -> None:
    client, *_ = rest_app

    response = client.post("/v1/objects/buckets?bucket=query-one", headers=AUTH,
                           json={"bucket": "body-one"})

    assert response.status_code == 422
    assert "mismatch" in response.json()["message"]


# ------------------------------------------------ workbench report: A1 (HEAD)
def test_head_returns_the_objects_size_not_the_envelope_length(rest_app) -> None:
    """The reported bug: `Content-Length` came from the JSON envelope.

    Starlette adds HEAD to a GET route automatically, and the GET route was
    declared first, so HEAD was answered by `get_object`: it built the full
    inline payload and the framework measured that. The length therefore grew
    with the *key*, not the object.
    """
    client, _vector, objects, _graph = rest_app
    objects.objects["documents/probe/a.md"] = b"abc"

    response = client.head("/v1/objects/documents/probe/a.md", headers=AUTH)

    assert response.status_code == 200
    assert response.headers["content-length"] == "3"
    assert response.headers["content-type"].startswith("text/plain")


def test_head_does_not_grow_with_the_key_length(rest_app) -> None:
    """Two 3-byte objects whose keys differ in length must report the same size."""
    client, _vector, objects, _graph = rest_app
    short, long = "a.md", "a" * 20 + ".md"
    objects.objects[f"documents/probe/{short}"] = b"abc"
    objects.objects[f"documents/probe/{long}"] = b"abc"

    first = client.head(f"/v1/objects/documents/probe/{short}", headers=AUTH)
    second = client.head(f"/v1/objects/documents/probe/{long}", headers=AUTH)

    assert first.headers["content-length"] == second.headers["content-length"] == "3"


def test_head_works_above_the_inline_limit(rest_app) -> None:
    """The objects GET cannot return are exactly the ones that need HEAD.

    `stat` reads metadata only, so no inline ceiling applies and the answer is
    a 200 with the real size — not the 413 the GET path produced.
    """
    client, _vector, objects, _graph = rest_app
    objects.objects["documents/probe/big.bin"] = b"x" * 2_000_000

    response = client.head("/v1/objects/documents/probe/big.bin", headers=AUTH)

    assert response.status_code == 200
    assert response.headers["content-length"] == "2000000"


def test_head_names_the_object_and_bucket_it_answered_for(rest_app) -> None:
    client, _vector, objects, _graph = rest_app
    objects.objects["documents/probe/a.md"] = b"abc"

    response = client.head("/v1/objects/documents/probe/a.md?bucket=other-bucket",
                           headers=AUTH)

    assert response.headers["x-object-bucket"] == "other-bucket"
    assert response.headers["x-object-key"] == "documents/probe/a.md"


def test_head_of_a_missing_object_is_404(rest_app) -> None:
    client, _vector, objects, _graph = rest_app
    objects.stat_object = lambda key, bucket=None: (_ for _ in ()).throw(
        __import__("rag_store.object.service", fromlist=["ObjectNotFound"])
        .ObjectNotFound(f"object {key} does not exist"))

    response = client.head("/v1/objects/documents/probe/none.md", headers=AUTH)

    assert response.status_code == 404


def test_head_answers_200_with_no_body(rest_app) -> None:
    """A HEAD response must not carry a representation."""
    client, _vector, objects, _graph = rest_app
    objects.objects["documents/probe/a.md"] = b"abc"

    response = client.head("/v1/objects/documents/probe/a.md", headers=AUTH)

    assert response.content == b""



# --------------------------------------------------------------- list limits
def test_object_list_refuses_a_limit_above_the_ceiling(rest_app) -> None:
    """`limit` had no bound on the REST route: 1001 was answered past the
    documented cap and a negative value returned an empty `truncated` page."""
    client, *_ = rest_app

    assert client.get("/v1/objects", headers=AUTH,
                      params={"limit": 1001}).status_code == 422
    assert client.get("/v1/objects", headers=AUTH,
                      params={"limit": 0}).status_code == 422


def test_object_list_at_the_ceiling_is_accepted(rest_app) -> None:
    client, _vector, objects, _graph = rest_app
    objects.objects["documents/a.md"] = b"x"

    response = client.get("/v1/objects", headers=AUTH, params={"limit": 1000})

    assert response.status_code == 200
    assert response.json()["count"] == 1
