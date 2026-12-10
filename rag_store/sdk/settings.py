"""Gateway settings, independent of the `simplerag` application package.

`rag_store` is deployed separately from the web workbench: it reads its own
environment and never imports application code. This module used to read
endpoint overrides out of the workbench's SQLite settings table; a container
must not depend on another application's database, so configuration now comes
from the environment alone (`.env` in a checkout, the container environment in
production).

Env naming
----------
Canonical names are `RAG_STORE_*` for gateway knobs and the backend's own names
(`MILVUS_*`, `MINIO_*`, `NEO4J_*`) for endpoints. The pre-rename `MCP_*` names
are still read as a fallback for one release, so an existing `.env` keeps
working; new deployments should use the canonical names.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv


def _env(*names: str, default: str = "") -> str:
    """First non-empty value among `names`, read in order.

    The rename from `MCP_*` to `RAG_STORE_*` cannot break a deployment in one
    step, so callers pass the new name first and the old one second.
    """
    for name in names:
        value = os.getenv(name)
        if value is not None and value.strip() != "":
            return value
    return default


def _bool(name: str, default: bool = False, *aliases: str) -> bool:
    return _env(name, *aliases, default=str(default)).lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int, *aliases: str) -> int:
    try:
        return int(_env(name, *aliases, default=str(default)))
    except ValueError:
        return default


# The directory that holds `.env` and the default `data/`. A container sets
# `RAG_STORE_HOME`, so this no longer guesses from the working directory: a
# service must behave the same regardless of where it was started.
PACKAGE_ROOT = Path(__file__).resolve().parents[2]


def _home() -> Path:
    """`RAG_STORE_HOME` when set, else the directory containing `pyproject.toml`.

    The old behaviour walked the cwd and the package ancestor looking for a
    checkout. That made the audit/OAuth databases land in different places
    depending on how the process was launched, which is unacceptable once the
    files live on a mounted volume.
    """
    explicit = _env("RAG_STORE_HOME", "RAG_MCP_HOME").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    if (PACKAGE_ROOT / "pyproject.toml").is_file():
        return PACKAGE_ROOT
    return Path.cwd()


PROJECT_ROOT = _home()
load_dotenv(_env("RAG_STORE_ENV_FILE", "RAG_MCP_ENV_FILE") or (PROJECT_ROOT / ".env"))


def _project_path(name: str, default: str, *aliases: str) -> Path:
    raw = Path(_env(name, *aliases, default=default)).expanduser()
    return raw if raw.is_absolute() else (PROJECT_ROOT / raw).resolve()


# Backend identifiers, used by the health report and the REST surface.
BACKEND_VECTOR = "vector"
BACKEND_OBJECT = "object"
BACKEND_GRAPH = "graph"


@dataclass(frozen=True)
class McpSettings:
    # ------------------------------------------------------------- gateway
    gateway_host: str = _env("RAG_STORE_GATEWAY_HOST", "MCP_GATEWAY_HOST",
                             default="127.0.0.1")
    gateway_port: int = _int("RAG_STORE_GATEWAY_PORT", 8765, "MCP_GATEWAY_PORT")
    public_url: str = _env("RAG_STORE_PUBLIC_URL", "MCP_PUBLIC_URL")
    auth_mode: str = _env("RAG_STORE_AUTH_MODE", "MCP_AUTH_MODE", default="dev")
    dev_token: str = _env("RAG_STORE_DEV_TOKEN", "MCP_DEV_TOKEN", default="dev-token")
    dev_scopes: str = _env("RAG_STORE_DEV_SCOPES", "MCP_DEV_SCOPES",
                           default="rag:read,rag:write,rag:admin")
    admin_password: str = _env("RAG_STORE_ADMIN_PASSWORD", "MCP_ADMIN_PASSWORD")
    access_token_ttl: int = _int("RAG_STORE_TOKEN_TTL", 3600, "MCP_TOKEN_TTL")
    refresh_token_ttl: int = _int("RAG_STORE_REFRESH_TTL", 30 * 24 * 3600,
                                  "MCP_REFRESH_TTL")
    max_body_bytes: int = _int("RAG_STORE_MAX_BODY_MB", 8, "MCP_MAX_BODY_MB") * 1024 * 1024
    max_inline_object_bytes: int = (_int("RAG_STORE_MAX_INLINE_KB", 1024,
                                         "MCP_MAX_INLINE_KB") * 1024)
    presign_ttl: int = _int("RAG_STORE_PRESIGN_TTL", 900, "MCP_PRESIGN_TTL")
    service_version: str = _env("RAG_STORE_SERVICE_VERSION", "MCP_SERVICE_VERSION",
                                default="0.2.0")
    # REST is the primary protocol and is on by default. MCP is a thin adapter
    # kept for MCP-native clients (Claude Desktop, MCP Inspector); it is off
    # unless asked for, so a plain gateway does not pay for session managers.
    rest_enabled: bool = _bool("RAG_STORE_REST_ENABLED", True, "MCP_REST_ENABLED")
    mcp_enabled: bool = _bool("RAG_STORE_MCP_ENABLED", False, "MCP_MCP_ENABLED")
    # Binding a non-loopback interface is allowed only when explicitly opted in:
    # the gateway terminates bearer tokens and an unencrypted consent form, so
    # container deployments must put TLS in front. See `gateway.main` for the
    # enforcement, which also requires oauth + an admin password.
    allow_public_bind: bool = _bool("RAG_STORE_ALLOW_PUBLIC_BIND", False)
    # ----------------------------------------------------------------- data
    audit_database: Path = field(
        default_factory=lambda: _project_path("RAG_STORE_AUDIT_DATABASE",
                                              "data/audit.sqlite3",
                                              "MCP_AUDIT_DATABASE"))
    # ------------------------------------------------------------- storage
    milvus_uri: str = os.getenv("MILVUS_URI", "")
    milvus_token: str = os.getenv("MILVUS_TOKEN", "")
    milvus_database: str = os.getenv("MILVUS_DATABASE", "")
    milvus_collection: str = os.getenv("MILVUS_COLLECTION", "tmp_documents")
    minio_endpoint: str = os.getenv("MINIO_ENDPOINT", "")
    minio_access_key: str = os.getenv("MINIO_ACCESS_KEY", "minioadmin")
    minio_secret_key: str = os.getenv("MINIO_SECRET_KEY", "minioadmin")
    minio_bucket: str = os.getenv("MINIO_BUCKET", "test-documents")
    minio_secure: bool = _bool("MINIO_SECURE", False)
    # --------------------------------------------------------------- graph
    neo4j_uri: str = os.getenv("NEO4J_URI", "")
    neo4j_user: str = os.getenv("NEO4J_USER", "neo4j")
    neo4j_password: str = os.getenv("NEO4J_PASSWORD", "")
    neo4j_database: str = os.getenv("NEO4J_DATABASE", "neo4j")
    # Node label shared with the query side (LightRAG). Empty means "base",
    # which is LightRAG's default and must match or the gateway writes to a
    # label the app never reads.
    # `NEO4J_WORKSPACE` is what LightRAG itself reads; `KB_NEO4J_WORKSPACE` is
    # the name in the deployment template. Both are accepted, LightRAG's wins.
    neo4j_workspace: str = _env("NEO4J_WORKSPACE", "KB_NEO4J_WORKSPACE",
                                default="")
    neo4j_batch_size: int = _int("NEO4J_BATCH_SIZE", 1000,
                                 "RAG_STORE_NEO4J_BATCH_SIZE")

    @property
    def dev_scope_list(self) -> list[str]:
        return [s.strip() for s in self.dev_scopes.split(",") if s.strip()]

    @property
    def base_url(self) -> str:
        return self.public_url.rstrip("/") or f"http://{self.gateway_host}:{self.gateway_port}"

    @property
    def rest_base_url(self) -> str:
        return f"{self.base_url}/v1"

    @property
    def graph_workspace(self) -> str:
        return (self.neo4j_workspace or "").strip() or "base"


def load_settings() -> McpSettings:
    return McpSettings()


def _split_endpoint(value: str, default_port: int) -> tuple[str, int]:
    raw = (value or "").strip()
    if not raw:
        return "", default_port
    if "://" not in raw:
        raw = f"//{raw}"
    parsed = urlparse(raw)
    try:
        port = parsed.port or default_port
    except ValueError:
        port = default_port
    return parsed.hostname or "", port


class StorageEndpoints:
    """Effective Milvus / MinIO endpoints, from the environment only.

    The workbench used to store endpoint overrides in its own SQLite database
    and this class read them. That coupling is gone: the gateway is an
    independent service, and a container must not depend on another
    application's database file.
    """

    def __init__(self, settings: McpSettings | None = None):
        self.settings = settings or load_settings()

    def milvus(self) -> tuple[str, int]:
        return _split_endpoint(self.settings.milvus_uri, 19530)

    def minio(self) -> tuple[str, int]:
        return _split_endpoint(self.settings.minio_endpoint, 9000)

    def milvus_uri(self) -> str:
        host, port = self.milvus()
        return f"http://{host}:{port}"

    def minio_endpoint(self) -> str:
        host, port = self.minio()
        return f"{host}:{port}"

    def milvus_database(self) -> str:
        raw = (self.settings.milvus_database or "").strip()
        cleaned = "".join(c if c.isalnum() or c == "_" else "_" for c in raw)
        return cleaned
