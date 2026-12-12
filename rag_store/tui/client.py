"""The TUI's only HTTP egress.

Every screen calls this and nothing else: keeping `httpx` in one module is what
makes the error contract in `docs/TUI-DESIGN.md` §6 enforceable, and what lets
the tests drive the whole UI through `httpx.MockTransport` without a gateway.

The TUI speaks `/v1` like any other client. It never imports
`rag_store.vector`/`object`/`graph` — doing so would bypass the gateway's auth,
its scope check and its audit trail.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

# Per-operation timeouts, from `docs/TUI-DESIGN.md` §9. A cold Milvus can take
# tens of seconds to answer, so the health probe gets its own short budget while
# uploads get a long one.
TIMEOUT_PROBE = 5.0
TIMEOUT_READ = 10.0
TIMEOUT_SEARCH = 30.0
TIMEOUT_WRITE = 300.0


class GatewayError(Exception):
    """A failure that carries what the UI needs to show.

    `kind` is the discriminator the screens switch on; `status` and `error` come
    straight from the gateway's `ErrorBody`, so a screen never parses a message
    to decide what happened.
    """

    def __init__(self, kind: str, message: str, *, status: int = 0,
                 error: str = "", detail: Any = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.status = status
        self.error = error
        self.detail = detail

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.message


def _redact(text: str, token: str) -> str:
    """Never let a token reach a log line or an error banner."""
    if token and token in text:
        return text.replace(token, "***")
    return text


@dataclass
class Health:
    """`/v1/health`, plus the `auth_mode`/`protocols` `/healthz` adds."""

    status: str = "error"
    gateway: str = "rag-store"
    version: str = ""
    auth_mode: str = ""
    rest_base: str = ""
    vector: dict[str, Any] = field(default_factory=dict)
    object: dict[str, Any] = field(default_factory=dict)
    graph: dict[str, Any] = field(default_factory=dict)
    protocols: dict[str, Any] = field(default_factory=dict)

    @property
    def connected(self) -> bool:
        return self.status == "connected"

    @property
    def bucket_ready(self) -> bool:
        return bool(self.object.get("bucket_ready"))

    def backends(self) -> list[tuple[str, dict[str, Any]]]:
        return [("vector", self.vector), ("object", self.object), ("graph", self.graph)]


@dataclass
class Connection:
    url: str
    token: str = ""

    def __post_init__(self) -> None:
        self.url = (self.url or "").strip().rstrip("/")
        if self.url and not self.url.startswith(("http://", "https://")):
            self.url = f"http://{self.url}"

    @classmethod
    def from_env(cls, url: str = "", token: str = "") -> "Connection":
        """`--flag` wins over the environment; the environment wins over blank.

        Deliberately not reading `RAG_STORE_GATEWAY_HOST`/`PORT`: those are the
        gateway's *bind* settings. In a container they say `0.0.0.0`, which is
        not a usable connect address.
        """
        return cls(url=url or os.getenv("RAG_STORE_TUI_URL", ""),
                   token=token or os.getenv("RAG_STORE_TUI_TOKEN", ""))

    @property
    def api(self) -> str:
        return f"{self.url}/v1"


class StoreClient:
    """Async `/v1` client. One instance per app, closed on shutdown."""

    def __init__(self, connection: Connection,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.connection = connection
        self._http = httpx.AsyncClient(
            base_url=connection.api,
            headers={"Authorization": f"Bearer {connection.token}"}
            if connection.token else {},
            transport=transport,
            follow_redirects=True)

    async def __aenter__(self) -> "StoreClient":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    async def close(self) -> None:
        await self._http.aclose()

    # ------------------------------------------------------------- core
    async def _request(self, method: str, path: str, *, timeout: float,
                       **kwargs: Any) -> Any:
        """One place for the error contract: map every failure onto GatewayError.

        A screen switches on `exc.kind`; it never inspects a status code or
        parses a message.
        """
        try:
            response = await self._http.request(method, path, timeout=timeout, **kwargs)
        except httpx.TimeoutException as exc:
            raise GatewayError("timeout", f"请求超时：{method} {path}") from exc
        except httpx.ConnectError as exc:
            raise GatewayError("offline",
                               f"无法连接 {self.connection.url}") from exc
        except httpx.HTTPError as exc:
            raise GatewayError("offline", _redact(str(exc), self.connection.token)) from exc

        if response.status_code >= 400:
            raise self._error_from(response)
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise GatewayError("bad_response",
                               f"响应不是 JSON：{response.status_code}") from exc

    def _error_from(self, response: httpx.Response) -> GatewayError:
        status = response.status_code
        try:
            body = response.json()
        except ValueError:
            body = {}
        error = str(body.get("error") or "")
        message = str(body.get("message") or response.reason_phrase or "")
        detail = body.get("detail")

        if status == 401:
            kind = "unauthorized"
        elif status == 403:
            kind = "forbidden"
        elif status == 404:
            kind = "not_found"
        elif status == 413:
            kind = "too_large"
        elif status == 422:
            kind = "invalid"
        elif status >= 500:
            kind = "upstream"
        else:
            kind = "http"
        return GatewayError(kind, _redact(message, self.connection.token),
                            status=status, error=error, detail=detail)

    # --------------------------------------------------------- endpoints
    async def healthz(self) -> dict[str, Any]:
        """Unauthenticated liveness: proves the address is right before the token."""
        try:
            response = await self._http.get(f"{self.connection.url}/healthz",
                                            timeout=TIMEOUT_PROBE)
        except httpx.TimeoutException as exc:
            raise GatewayError("timeout", "连接超时") from exc
        except httpx.HTTPError as exc:
            raise GatewayError("offline",
                               f"无法连接 {self.connection.url}") from exc
        if response.status_code >= 400:
            raise GatewayError("offline", f"/healthz 返回 {response.status_code}")
        return response.json()

    async def health(self) -> Health:
        payload = await self._request("GET", "/health", timeout=TIMEOUT_PROBE) or {}
        healthz = {}
        try:
            healthz = await self.healthz()
        except GatewayError:
            # `/v1/health` succeeded, so the gateway is reachable; a failed
            # `/healthz` is a metadata gap, not a reason to fail the page.
            pass
        protocols = healthz.get("protocols") or {}
        return Health(
            status=str(payload.get("status") or "error"),
            gateway=str(payload.get("gateway") or "rag-store"),
            version=str(payload.get("version") or healthz.get("version") or ""),
            auth_mode=str(payload.get("auth_mode") or healthz.get("auth_mode") or ""),
            rest_base=str(payload.get("rest_base") or ""),
            vector=payload.get("vector") or {},
            object=payload.get("object") or {},
            graph=payload.get("graph") or {},
            protocols=protocols)

    # ------------------------------------------------------------- vector
    async def collections(self) -> dict[str, Any]:
        return await self._request("GET", "/vector/collections", timeout=TIMEOUT_READ) or {}

    async def collection(self, name: str) -> dict[str, Any]:
        return await self._request(
            "GET", f"/vector/collections/{quote(name, safe='')}", timeout=TIMEOUT_READ) or {}

    async def ensure_collection(self, name: str, dimension: int) -> dict[str, Any]:
        return await self._request(
            "POST", "/vector/collections", timeout=TIMEOUT_WRITE,
            json={"collection": name, "dimension": dimension}) or {}

    async def drop_collection(self, name: str) -> dict[str, Any]:
        return await self._request(
            "DELETE", f"/vector/collections/{quote(name, safe='')}",
            timeout=TIMEOUT_WRITE) or {}

    async def chunks(self, collection: str, document_id: str) -> dict[str, Any]:
        return await self._request(
            "GET", f"/vector/collections/{quote(collection, safe='')}"
                   f"/documents/{quote(document_id, safe='')}/chunks",
            timeout=TIMEOUT_READ) or {}

    async def delete_chunks(self, collection: str, document_id: str) -> dict[str, Any]:
        return await self._request(
            "DELETE", f"/vector/collections/{quote(collection, safe='')}"
                      f"/documents/{quote(document_id, safe='')}",
            timeout=TIMEOUT_WRITE) or {}

    async def search_chunks(self, collection: str, vector: str,
                            top_k: int = 10) -> dict[str, Any]:
        return await self._request(
            "POST", "/vector/chunks/search", timeout=TIMEOUT_SEARCH,
            json={"collection": collection, "query_vector": vector, "top_k": top_k}) or {}

    # ------------------------------------------------------------- object
    async def objects(self, prefix: str = "", bucket: str | None = None,
                      limit: int = 1000) -> dict[str, Any]:
        params: dict[str, Any] = {"prefix": prefix, "limit": limit}
        if bucket:
            params["bucket"] = bucket
        return await self._request("GET", "/objects", timeout=TIMEOUT_READ,
                                   params=params) or {}

    async def stat_object(self, key: str, bucket: str | None = None) -> dict[str, Any]:
        return await self._request("HEAD", f"/objects/{quote(key, safe='/')}",
                                   timeout=TIMEOUT_READ,
                                   params=_bucket(bucket)) or {}

    async def get_object(self, key: str, bucket: str | None = None) -> dict[str, Any]:
        """Whole object as base64. A 413 surfaces as `kind == "too_large"`."""
        return await self._request("GET", f"/objects/{quote(key, safe='/')}",
                                   timeout=TIMEOUT_READ,
                                   params=_bucket(bucket)) or {}

    async def put_object(self, key: str, data: bytes, content_type: str,
                         bucket: str | None = None) -> dict[str, Any]:
        import base64

        return await self._request(
            "PUT", f"/objects/{quote(key, safe='/')}", timeout=TIMEOUT_WRITE,
            params=_bucket(bucket),
            json={"data": base64.b64encode(data).decode("ascii"),
                  "content_type": content_type}) or {}

    async def delete_object(self, key: str, bucket: str | None = None) -> dict[str, Any]:
        return await self._request("DELETE", f"/objects/{quote(key, safe='/')}",
                                   timeout=TIMEOUT_WRITE, params=_bucket(bucket)) or {}

    async def delete_prefix(self, prefix: str, bucket: str | None = None,
                            limit: int = 5000) -> dict[str, Any]:
        params: dict[str, Any] = {"prefix": prefix, "limit": limit}
        if bucket:
            params["bucket"] = bucket
        return await self._request("DELETE", "/objects", timeout=TIMEOUT_WRITE,
                                   params=params) or {}

    async def presign(self, key: str, method: str = "GET",
                      bucket: str | None = None,
                      expires_in: int | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"method": method}
        if expires_in is not None:
            body["expires_in"] = expires_in
        return await self._request(
            "POST", f"/objects/{quote(key, safe='/')}/presign", timeout=TIMEOUT_READ,
            params=_bucket(bucket), json=body) or {}

    async def ensure_bucket(self, bucket: str) -> dict[str, Any]:
        return await self._request("POST", "/objects/buckets", timeout=TIMEOUT_WRITE,
                                   json={"bucket": bucket}) or {}

    async def download(self, url: str, destination: Path) -> int:
        """Stream a presigned URL straight to disk — the point of presigning."""
        written = 0
        try:
            async with self._http.stream("GET", url, timeout=TIMEOUT_WRITE) as response:
                if response.status_code >= 400:
                    raise GatewayError("upstream",
                                       f"下载失败：HTTP {response.status_code}")
                with destination.open("wb") as handle:
                    async for chunk in response.aiter_bytes():
                        handle.write(chunk)
                        written += len(chunk)
        except httpx.HTTPError as exc:
            raise GatewayError("offline", f"下载失败：{exc}") from exc
        return written

    async def upload(self, url: str, payload: bytes, content_type: str) -> None:
        """PUT to a presigned URL: the bytes go to MinIO, not through the gateway."""
        try:
            response = await self._http.put(url, content=payload,
                                            headers={"Content-Type": content_type},
                                            timeout=TIMEOUT_WRITE)
        except httpx.HTTPError as exc:
            raise GatewayError("offline", f"上传失败：{exc}") from exc
        if response.status_code >= 400:
            raise GatewayError("upstream", f"上传失败：HTTP {response.status_code}")

    # -------------------------------------------------------------- graph
    async def graph_search(self, query: str, limit: int = 20) -> dict[str, Any]:
        return await self._request("GET", "/graph/search", timeout=TIMEOUT_READ,
                                   params={"q": query, "limit": limit}) or {}

    async def graph_nodes(self, *, entity_type: str = "", limit: int = 100,
                          cursor: str = "") -> dict[str, Any]:
        params: dict[str, Any] = {"limit": limit}
        if entity_type:
            params["entity_type"] = entity_type
        if cursor:
            params["cursor"] = cursor
        return await self._request("GET", "/graph/nodes", timeout=TIMEOUT_READ,
                                   params=params) or {}

    async def graph_node(self, entity_id: str) -> dict[str, Any]:
        return await self._request(
            "GET", f"/graph/nodes/{quote(entity_id, safe='')}",
            timeout=TIMEOUT_READ) or {}

    async def graph_neighbors(self, entity_id: str, limit: int = 100) -> dict[str, Any]:
        return await self._request(
            "GET", f"/graph/nodes/{quote(entity_id, safe='')}/neighbors",
            timeout=TIMEOUT_READ, params={"limit": limit}) or {}

    async def graph_subgraph(self, entity_id: str, depth: int = 1,
                             limit: int = 200) -> dict[str, Any]:
        return await self._request(
            "GET", f"/graph/nodes/{quote(entity_id, safe='')}/subgraph",
            timeout=TIMEOUT_SEARCH, params={"depth": depth, "limit": limit}) or {}

    # -------------------------------------------------------------- users
    async def users(self) -> dict[str, Any]:
        return await self._request("GET", "/users", timeout=TIMEOUT_READ) or {}

    async def put_user(self, body: dict[str, Any]) -> dict[str, Any]:
        return await self._request("POST", "/users", timeout=TIMEOUT_WRITE,
                                   json=body) or {}

    async def delete_user(self, subject: str) -> dict[str, Any]:
        return await self._request(
            "DELETE", f"/users/{quote(subject, safe='')}",
            timeout=TIMEOUT_WRITE) or {}

    async def grants(self, subject: str) -> dict[str, Any]:
        return await self._request(
            "GET", f"/users/{quote(subject, safe='')}/grants",
            timeout=TIMEOUT_READ) or {}

    async def put_grant(self, subject: str, resource: str, name: str,
                        *, write: bool = False) -> dict[str, Any]:
        return await self._request(
            "PUT", f"/users/{quote(subject, safe='')}/grants",
            timeout=TIMEOUT_WRITE,
            json={"resource": resource, "name": name, "write": write}) or {}

    async def delete_grant(self, subject: str, resource: str,
                           name: str) -> dict[str, Any]:
        return await self._request(
            "DELETE", f"/users/{quote(subject, safe='')}/grants/{resource}",
            timeout=TIMEOUT_WRITE, params={"name": name}) or {}

    # ----------------------------------------------------- oauth clients
    async def clients(self) -> dict[str, Any]:
        return await self._request("GET", "/oauth/clients",
                                   timeout=TIMEOUT_READ) or {}

    async def put_client(self, body: dict[str, Any]) -> dict[str, Any]:
        return await self._request("PUT", "/oauth/clients",
                                   timeout=TIMEOUT_WRITE, json=body) or {}

    async def delete_client(self, client_id: str) -> dict[str, Any]:
        return await self._request(
            "DELETE", f"/oauth/clients/{quote(client_id, safe='')}",
            timeout=TIMEOUT_WRITE) or {}

    async def quota(self, subject: str) -> dict[str, Any]:
        return await self._request(
            "GET", f"/users/{quote(subject, safe='')}/quota",
            timeout=TIMEOUT_READ) or {}

    async def put_quota(self, subject: str, window_secs: int,
                        max_calls: int) -> dict[str, Any]:
        return await self._request(
            "PUT", f"/users/{quote(subject, safe='')}/quota",
            timeout=TIMEOUT_WRITE,
            json={"window_secs": window_secs, "max_calls": max_calls}) or {}

    # -------------------------------------------------------------- audit
    async def audit(self, *, limit: int = 100, status: str = "",
                    tool: str = "", server: str = "") -> dict[str, Any]:
        params: dict[str, Any] = {"limit": limit}
        for name, value in (("status", status), ("tool", tool), ("server", server)):
            if value:
                params[name] = value
        return await self._request("GET", "/audit", timeout=TIMEOUT_READ,
                                   params=params) or {}


def _bucket(bucket: str | None) -> dict[str, str]:
    return {"bucket": bucket} if bucket else {}


def scopes_from_health(health: Health) -> str:
    """What the status bar shows.

    `/v1` does not report the caller's scopes — only that the token worked. So
    this returns the auth mode, which is what an operator actually needs to know
    (dev = all scopes; oauth = whatever was granted).
    """
    return health.auth_mode or "unknown"
