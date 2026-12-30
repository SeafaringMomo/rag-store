"""Who a caller is, and what they may reach.

Three layers, deliberately separate:

* **identity** — a `subject` naming a person or application, with a role;
* **authorization** — which databases and buckets that subject may touch, and
  whether they may write;
* **presentation** — which response fields and which words they may see.

Keeping them apart matters because they fail differently. A member asking for
an un-granted bucket is a 403 the operator must be able to explain from the
audit trail; a field hidden by a presentation policy is a silent omission on a
200. Collapsing the two into one "permission" concept makes both harder to
reason about, and the second hard to ever widen.

Storage is the gateway's own database: SQLite in the data directory by default,
or the PostgreSQL schema named by `RAG_STORE_DATABASE_URL` when the deployment
runs more than one replica. Nothing here talks to another application's
database.
"""
from __future__ import annotations

import hashlib
import logging
import secrets
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from rag_store.sdk.database import Database, as_database

logger = logging.getLogger(__name__)

# The three things a caller can be granted. MinIO has no database layer — its
# isolation unit is the bucket — so the type names say what each backend
# actually offers rather than pretending they are the same shape.
RESOURCE_MILVUS_DB = "milvus_database"
RESOURCE_NEO4J_DB = "neo4j_database"
RESOURCE_BUCKET = "bucket"
RESOURCES = (RESOURCE_MILVUS_DB, RESOURCE_NEO4J_DB, RESOURCE_BUCKET)

ROLE_ADMIN = "admin"
ROLE_MEMBER = "member"
ROLES = (ROLE_ADMIN, ROLE_MEMBER)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    subject       TEXT PRIMARY KEY,
    display_name  TEXT NOT NULL DEFAULT '',
    role          TEXT NOT NULL,
    password_hash TEXT,
    enabled       INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS grants (
    subject  TEXT NOT NULL,
    resource TEXT NOT NULL,
    name     TEXT NOT NULL,
    write    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (subject, resource, name)
);
CREATE TABLE IF NOT EXISTS quotas (
    subject     TEXT PRIMARY KEY,
    window_secs INTEGER NOT NULL DEFAULT 3600,
    max_calls   INTEGER NOT NULL DEFAULT 200
);
CREATE TABLE IF NOT EXISTS field_policies (
    role    TEXT NOT NULL,
    resource TEXT NOT NULL,
    field   TEXT NOT NULL,
    visible INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (role, resource, field)
);
CREATE TABLE IF NOT EXISTS redaction_terms (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    term     TEXT NOT NULL UNIQUE,
    category TEXT NOT NULL DEFAULT '',
    enabled  INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS usage_windows (
    subject      TEXT NOT NULL,
    window_start INTEGER NOT NULL,
    calls        INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (subject, window_start)
);
CREATE INDEX IF NOT EXISTS idx_usage_start ON usage_windows(window_start);
CREATE INDEX IF NOT EXISTS idx_grants_subject ON grants(subject);
"""


@dataclass(frozen=True)
class User:
    subject: str
    display_name: str
    role: str
    enabled: bool
    password_hash: str | None = field(default=None, repr=False)

    @property
    def is_admin(self) -> bool:
        return self.role == ROLE_ADMIN


@dataclass(frozen=True)
class Grant:
    subject: str
    resource: str
    name: str
    write: bool


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def hash_password(password: str, *, salt: bytes | None = None) -> str:
    """scrypt with a per-password salt, stored as `scrypt$salt$hash` (hex).

    `hashlib.scrypt` is in the standard library and memory-hard; a password
    store on a single-container deployment does not need a new dependency.
    """
    salt = salt or secrets.token_bytes(16)
    derived = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2 ** 14,
                             r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${derived.hex()}"


def verify_password(password: str, stored: str | None) -> bool:
    """Constant-time check. A malformed or empty hash never authenticates."""
    if not stored:
        return False
    try:
        scheme, salt_hex, digest_hex = stored.split("$")
    except ValueError:
        return False
    if scheme != "scrypt":
        return False
    try:
        salt = bytes.fromhex(salt_hex)
    except ValueError:
        return False
    expected = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2 ** 14,
                              r=8, p=1, dklen=32)
    return secrets.compare_digest(expected.hex(), digest_hex)


class AccessStore:
    """Users, grants and quotas, on the gateway's database.

    `database` is a path (SQLite) or a `Database`; the path form is what every
    existing caller and test passes.
    """

    def __init__(self, database: Path | Database) -> None:
        self.database = as_database(database)
        self._ready = False

    @contextmanager
    def connection(self) -> Iterator[Any]:
        with self.database.connection() as conn:
            if not self._ready:
                conn.executescript(self.database.ddl(_SCHEMA))
                self._ready = True
            yield conn

    # -------------------------------------------------------------- users
    def put_user(self, subject: str, *, role: str, display_name: str = "",
                 password: str | None = None, enabled: bool = True) -> User:
        if role not in ROLES:
            raise ValueError(f"role must be one of {ROLES}, not {role!r}")
        existing = self.get_user(subject)
        password_hash = (hash_password(password) if password is not None
                         else (existing.password_hash if existing else None))
        now = _now_iso()
        with self.connection() as conn:
            conn.execute(
                "INSERT INTO users(subject,display_name,role,password_hash,enabled,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(subject) DO UPDATE SET display_name=excluded.display_name,"
                "role=excluded.role, password_hash=excluded.password_hash,"
                "enabled=excluded.enabled, updated_at=excluded.updated_at",
                (subject, display_name, role, password_hash, int(enabled), now, now))
        logger.info("access user written subject=%s role=%s enabled=%s",
                    subject, role, enabled)
        return self.get_user(subject)  # type: ignore[return-value]

    def get_user(self, subject: str) -> User | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM users WHERE subject=?",
                               (subject,)).fetchone()
        if row is None:
            return None
        return User(subject=row["subject"], display_name=row["display_name"],
                    role=row["role"], enabled=bool(row["enabled"]),
                    password_hash=row["password_hash"])

    def list_users(self) -> list[User]:
        with self.connection() as conn:
            rows = conn.execute("SELECT * FROM users ORDER BY subject").fetchall()
        return [User(subject=r["subject"], display_name=r["display_name"],
                     role=r["role"], enabled=bool(r["enabled"]),
                     password_hash=r["password_hash"]) for r in rows]

    def delete_user(self, subject: str) -> bool:
        with self.connection() as conn:
            cursor = conn.execute("DELETE FROM users WHERE subject=?", (subject,))
            conn.execute("DELETE FROM grants WHERE subject=?", (subject,))
            conn.execute("DELETE FROM quotas WHERE subject=?", (subject,))
        return cursor.rowcount > 0

    def authenticate(self, subject: str, password: str) -> User | None:
        user = self.get_user(subject)
        if user is None or not user.enabled:
            return None
        return user if verify_password(password, user.password_hash) else None

    # ------------------------------------------------------------- grants
    def set_grant(self, subject: str, resource: str, name: str,
                  *, write: bool = False) -> None:
        if resource not in RESOURCES:
            raise ValueError(f"resource must be one of {RESOURCES}, not {resource!r}")
        with self.connection() as conn:
            conn.execute(
                "INSERT INTO grants(subject,resource,name,write) VALUES(?,?,?,?) "
                "ON CONFLICT(subject,resource,name) DO UPDATE SET write=excluded.write",
                (subject, resource, name, int(write)))

    def remove_grant(self, subject: str, resource: str, name: str) -> bool:
        with self.connection() as conn:
            cursor = conn.execute(
                "DELETE FROM grants WHERE subject=? AND resource=? AND name=?",
                (subject, resource, name))
        return cursor.rowcount > 0

    def grants(self, subject: str) -> list[Grant]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM grants WHERE subject=? ORDER BY resource,name",
                (subject,)).fetchall()
        return [Grant(subject=r["subject"], resource=r["resource"],
                      name=r["name"], write=bool(r["write"])) for r in rows]

    def granted_names(self, subject: str, resource: str,
                      *, write: bool = False) -> list[str]:
        clause = " AND write=1" if write else ""
        with self.connection() as conn:
            rows = conn.execute(
                f"SELECT name FROM grants WHERE subject=? AND resource=?{clause} "
                "ORDER BY name", (subject, resource)).fetchall()
        return [r["name"] for r in rows]

    def can_access(self, subject: str, resource: str, name: str,
                   *, write: bool = False) -> bool:
        clause = " AND write=1" if write else ""
        with self.connection() as conn:
            row = conn.execute(
                f"SELECT 1 FROM grants WHERE subject=? AND resource=? AND name=?{clause}",
                (subject, resource, name)).fetchone()
        return row is not None

    # ------------------------------------------------------------- quotas
    def set_quota(self, subject: str, *, window_secs: int, max_calls: int) -> None:
        """`max_calls=0` means unlimited."""
        with self.connection() as conn:
            conn.execute(
                "INSERT INTO quotas(subject,window_secs,max_calls) VALUES(?,?,?) "
                "ON CONFLICT(subject) DO UPDATE SET window_secs=excluded.window_secs,"
                "max_calls=excluded.max_calls",
                (subject, max(1, window_secs), max(0, max_calls)))

    def quota(self, subject: str) -> tuple[int, int]:
        """(window_secs, max_calls); the defaults apply when unset."""
        with self.connection() as conn:
            row = conn.execute("SELECT window_secs,max_calls FROM quotas "
                               "WHERE subject=?", (subject,)).fetchone()
        return (row["window_secs"], row["max_calls"]) if row else (3600, 200)

    def has_quota_row(self, subject: str) -> bool:
        """Whether this subject was given an explicit quota.

        Distinguishes "the default applies" from "the operator set one", which
        is what lets an admin be exempt by default without ignoring a quota
        they configured deliberately.
        """
        with self.connection() as conn:
            row = conn.execute("SELECT 1 FROM quotas WHERE subject=?",
                               (subject,)).fetchone()
        return row is not None

    def delete_quota(self, subject: str) -> None:
        with self.connection() as conn:
            conn.execute("DELETE FROM quotas WHERE subject=?", (subject,))
