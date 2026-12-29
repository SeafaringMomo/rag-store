"""Gateway settings, independent of the `simplerag` application package.

`rag_store` is deployed separately from the web workbench: it reads its own
environment and never imports application code. This module used to read
endpoint overrides out of the workbench's SQLite settings table; a container
must not depend on another application's database, so configuration now comes
from the environment alone (`.env` in a checkout, the container environment in
production).

Env naming
----------
`RAG_STORE_*` for gateway knobs; the backend's own names (`MILVUS_*`, `MINIO_*`,
`NEO4J_*`) for endpoints. The pre-rename `MCP_*` names are gone: a deployment
still on them gets the documented defaults, which is a visible failure rather
than a silent half-rename.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

#: The auth modes the gateway implements. `dev` accepts one static token;
#: `oauth` runs the authorization-code flow. Anything else is a configuration
#: error, not a third mode.
AUTH_MODES = ("dev", "oauth")
TLS_MODES = ("off", "auto", "manual")
#: Levels the gateway's own logger accepts. `NOTSET` is deliberately absent:
#: it inherits the root level and reads as "whatever happened to be set".
LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


def _env(name: str, default: str = "") -> str:
    """Read `name`, treating an empty or whitespace value as unset.

    An `.env` template copied with `KEY=` left blank must fall back to the
    default, not configure the empty string.
    """
    value = os.getenv(name)
    return default if value is None or value.strip() == "" else value


def _bool(name: str, default: bool = False) -> bool:
    return _env(name, str(default)).lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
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
    explicit = _env("RAG_STORE_HOME").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    if (PACKAGE_ROOT / "pyproject.toml").is_file():
        return PACKAGE_ROOT
    return Path.cwd()


PROJECT_ROOT = _home()
load_dotenv(_env("RAG_STORE_ENV_FILE") or (PROJECT_ROOT / ".env"))


def _project_path(name: str, default: str) -> Path:
    raw = Path(_env(name, default)).expanduser()
    return raw if raw.is_absolute() else (PROJECT_ROOT / raw).resolve()


# Backend identifiers, used by the health report and the REST surface.
BACKEND_VECTOR = "vector"
BACKEND_OBJECT = "object"
BACKEND_GRAPH = "graph"


@dataclass(frozen=True)
class Settings:
    # ------------------------------------------------------------- gateway
    gateway_host: str = _env("RAG_STORE_GATEWAY_HOST", "127.0.0.1")
    gateway_port: int = _int("RAG_STORE_GATEWAY_PORT", 8765)
    public_url: str = _env("RAG_STORE_PUBLIC_URL")
    auth_mode: str = _env("RAG_STORE_AUTH_MODE", "dev")
    dev_token: str = _env("RAG_STORE_DEV_TOKEN", "dev-token")
    dev_scopes: str = _env("RAG_STORE_DEV_SCOPES", "rag:read,rag:write,rag:admin")
    admin_password: str = _env("RAG_STORE_ADMIN_PASSWORD")
    # ---------------------------------------------------------------- tls
    access_token_ttl: int = _int("RAG_STORE_TOKEN_TTL", 3600)
    refresh_token_ttl: int = _int("RAG_STORE_REFRESH_TTL", 30 * 24 * 3600)
    max_body_bytes: int = _int("RAG_STORE_MAX_BODY_MB", 8) * 1024 * 1024
    max_inline_object_bytes: int = _int("RAG_STORE_MAX_INLINE_KB", 1024) * 1024
    # Retrieval width. LightRAG's TOP_K defaults to 40 and callers raise it via
    # chunk_top_k; a fixed 50 rejected those with a 422. Configurable so a
    # deployment can widen it without a code change.
    max_top_k: int = _int("RAG_STORE_MAX_TOP_K", 200)
    presign_ttl: int = _int("RAG_STORE_PRESIGN_TTL", 900)
    service_version: str = _env("RAG_STORE_SERVICE_VERSION", "0.2.0")
    # REST is the primary protocol and is on by default. MCP is a thin adapter
    # kept for MCP-native clients (Claude Desktop, MCP Inspector); it is off
    # unless asked for, so a plain gateway does not pay for session managers.
    rest_enabled: bool = _bool("RAG_STORE_REST_ENABLED", True)
    mcp_enabled: bool = _bool("RAG_STORE_MCP_ENABLED", False)
    # Soft rate limiting lives in SQLite beside the audit trail. Off by default
    # for a single-user deployment, where a quota would be noise.
    rate_limit_enabled: bool = _bool("RAG_STORE_RATE_LIMIT_ENABLED", False)
    # Level for the gateway's own logger (and uvicorn's). The app's `logger.info`
    # lines — "gateway ready", "oauth tokens issued", each write — were emitted
    # but never shown, because nothing configured a handler; they are the
    # operational record an operator actually wants, so INFO is the default
    # rather than WARNING. See `rag_store.sdk.logging_setup`.
    log_level: str = _env("RAG_STORE_LOG_LEVEL", "INFO")
    # Binding a non-loopback interface is allowed only when explicitly opted in:
    # the gateway terminates bearer tokens and an unencrypted consent form, so
    # container deployments must put TLS in front. See `gateway.main` for the
    # enforcement, which also requires oauth + an admin password.
    allow_public_bind: bool = _bool("RAG_STORE_ALLOW_PUBLIC_BIND", False)
    # "off"  — plaintext; a reverse proxy terminates TLS, as before.
    # "auto" — the gateway runs its own private CA and terminates TLS itself.
    # "manual" — the operator supplies cert/key files (e.g. an internal CA's).
    tls_mode: str = _env("RAG_STORE_TLS", "off")
    tls_cert: str = _env("RAG_STORE_TLS_CERT")
    tls_key: str = _env("RAG_STORE_TLS_KEY")
    # Comma-separated extra hostnames/IPs for the certificate's SAN. The host's
    # own addresses are added automatically; this covers a name clients use
    # that the machine does not know about.
    tls_hosts: str = _env("RAG_STORE_TLS_HOSTS")
    # ----------------------------------------------------------------- data
    # Where the gateway's own state lives: the audit trail, users and grants,
    # and the OAuth store. Empty means SQLite at `audit_database`; a libpq URL
    # (`postgresql://...`) puts all three in one PostgreSQL schema, which is
    # what a deployment with more than one replica needs.
    database_url: str = _env("RAG_STORE_DATABASE_URL")
    database_schema: str = _env("RAG_STORE_DB_SCHEMA", "ragstore")
    audit_database: Path = field(
        default_factory=lambda: _project_path("RAG_STORE_AUDIT_DATABASE",
                                              "data/audit.sqlite3"))
    # The private CA's root key lives beside the audit trail: same volume, same
    # backup rule, same "losing it loses every token" property.
    tls_directory: Path = field(
        default_factory=lambda: _project_path("RAG_STORE_TLS_DIRECTORY",
                                              "data/pki"))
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
    # `NEO4J_WORKSPACE` is what LightRAG itself reads; `KB_NEO4J_WORKSPACE` is
    # the name in the deployment template. Both are accepted, LightRAG's wins.
    neo4j_workspace: str = _env("NEO4J_WORKSPACE") or _env("KB_NEO4J_WORKSPACE")
    neo4j_batch_size: int = _int("NEO4J_BATCH_SIZE", 1000)

    @property
    def dev_scope_list(self) -> list[str]:
        return [s.strip() for s in self.dev_scopes.split(",") if s.strip()]

    def database(self, path: Path | str):
        """The backend for one store: PostgreSQL when configured, else SQLite.

        Every store gets its own object, but with a URL they share the pool's
        schema: `audit_database` names the SQLite file only.
        """
        from rag_store.sdk.database import database_for

        return database_for(path, url=self.database_url,
                            schema=self.database_schema)

    @property
    def base_url(self) -> str:
        return self.public_url.rstrip("/") or f"http://{self.gateway_host}:{self.gateway_port}"

    @property
    def rest_base_url(self) -> str:
        return f"{self.base_url}/v1"

    @property
    def tls_host_list(self) -> list[str]:
        return [h.strip() for h in self.tls_hosts.split(",") if h.strip()]

    @property
    def graph_workspace(self) -> str:
        return (self.neo4j_workspace or "").strip() or "base"

    def __post_init__(self) -> None:
        """Reject a mode nobody implements instead of silently running `dev`.

        Every auth decision compares `auth_mode == "oauth"`, so a typo
        (`oatuh`) fell through to the `dev` branch: the gateway would accept a
        static shared token while the operator believed OAuth was on. A wrong
        auth mode is not something to recover from at runtime — nothing about
        the deployment is valid until it is fixed.
        """
        mode = self.auth_mode.strip().lower()
        if mode not in AUTH_MODES:
            raise ValueError(
                f"RAG_STORE_AUTH_MODE={self.auth_mode!r} is not a known mode; "
                f"expected one of: {', '.join(AUTH_MODES)}")

        tls = self.tls_mode.strip().lower()
        if tls not in TLS_MODES:
            raise ValueError(
                f"RAG_STORE_TLS={self.tls_mode!r} is not a known mode; "
                f"expected one of: {', '.join(TLS_MODES)}")
        if tls == "manual" and not (self.tls_cert and self.tls_key):
            raise ValueError(
                "RAG_STORE_TLS=manual requires RAG_STORE_TLS_CERT and RAG_STORE_TLS_KEY")

        level = self.log_level.strip().upper()
        if level not in LOG_LEVELS:
            raise ValueError(
                f"RAG_STORE_LOG_LEVEL={self.log_level!r} is not a known level; "
                f"expected one of: {', '.join(LOG_LEVELS)}")


def load_settings() -> Settings:
    return Settings()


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

    def __init__(self, settings: Settings | None = None):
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
        cleaned = normalize_milvus_database(raw)
        return cleaned


def normalize_milvus_database(name: str) -> str:
    """The database name Milvus itself will be addressed with.

    Milvus only accepts letters, digits and `_`, so a configured
    `apptest-database` is created and queried as `apptest_database`. The
    *authorization* name must match what the backend actually opens, or a grant
    written for the configured spelling can never be satisfied: a member is
    refused a database that the gateway is in fact reading.

    Lives next to `StorageEndpoints.milvus_database` on purpose — the REST
    grant check and the vector client must not normalize differently.
    """
    return "".join(c if c.isalnum() or c == "_" else "_" for c in (name or "").strip())
