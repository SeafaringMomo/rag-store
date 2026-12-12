"""SQLite persistence for the gateway's OAuth 2.1 authorization server.

Only hashes of tokens are stored: the bearer value is handed to the client once
and can never be recovered from the database. Authorization codes and pending
authorizations are single-use and expire.

The gateway keeps its own database, separate from the workbench ledger and the
audit trail, so token retention can be managed without touching either.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from mcp.server.auth.provider import AccessToken, AuthorizationCode, RefreshToken
from mcp.shared.auth import OAuthClientInformationFull

_SCHEMA = """
CREATE TABLE IF NOT EXISTS oauth_clients (
    client_id TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_pending (
    request_id TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_codes (
    code TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    payload TEXT NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_access_tokens (
    token_hash TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    subject TEXT NOT NULL DEFAULT '',
    scopes TEXT NOT NULL,
    resource TEXT NOT NULL DEFAULT '',
    expires_at REAL,
    created_at TEXT NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS oauth_refresh_tokens (
    token_hash TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    subject TEXT NOT NULL DEFAULT '',
    scopes TEXT NOT NULL,
    resource TEXT NOT NULL DEFAULT '',
    expires_at REAL,
    created_at TEXT NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_access_client ON oauth_access_tokens(client_id);
CREATE INDEX IF NOT EXISTS idx_refresh_client ON oauth_refresh_tokens(client_id);
"""


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_secret(nbytes: int = 32) -> str:
    """URL-safe random string with ~256 bits of entropy."""
    return secrets.token_urlsafe(nbytes)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class OAuthStore:
    def __init__(self, database: Path):
        self.database = Path(database)
        self._ready = False

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        self.database.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.database, timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            if not self._ready:
                conn.executescript(_SCHEMA)
                self._ready = True
            yield conn
            conn.commit()
        finally:
            conn.close()

    # ------------------------------------------------------------ clients
    def put_client(self, client: OAuthClientInformationFull) -> None:
        with self.connection() as conn:
            conn.execute(
                "INSERT INTO oauth_clients(client_id,payload,created_at) VALUES(?,?,?) "
                "ON CONFLICT(client_id) DO UPDATE SET payload=excluded.payload",
                (client.client_id, client.model_dump_json(), _now_iso()))

    def list_clients(self) -> list[OAuthClientInformationFull]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT payload FROM oauth_clients ORDER BY client_id").fetchall()
        return [OAuthClientInformationFull.model_validate_json(r["payload"])
                for r in rows]

    def delete_client(self, client_id: str) -> bool:
        with self.connection() as conn:
            cursor = conn.execute("DELETE FROM oauth_clients WHERE client_id=?",
                                  (client_id,))
        return cursor.rowcount > 0

    def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with self.connection() as conn:
            row = conn.execute("SELECT payload FROM oauth_clients WHERE client_id=?",
                               (client_id,)).fetchone()
        if not row:
            return None
        return OAuthClientInformationFull.model_validate_json(row["payload"])

    # ------------------------------------------------- pending authorizations
    def put_pending(self, request_id: str, client_id: str, payload: dict,
                    ttl: int = 600) -> None:
        with self.connection() as conn:
            conn.execute(
                "INSERT INTO oauth_pending(request_id,client_id,payload,expires_at) "
                "VALUES(?,?,?,?)",
                (request_id, client_id, json.dumps(payload), time.time() + ttl))

    def take_pending(self, request_id: str) -> dict | None:
        """Read and delete: a consent page can be submitted only once."""
        now = time.time()
        with self.connection() as conn:
            row = conn.execute(
                "SELECT client_id,payload,expires_at FROM oauth_pending WHERE request_id=?",
                (request_id,)).fetchone()
            conn.execute("DELETE FROM oauth_pending WHERE request_id=?", (request_id,))
            conn.execute("DELETE FROM oauth_pending WHERE expires_at < ?", (now,))
        if not row or row["expires_at"] < now:
            return None
        return {"client_id": row["client_id"], "params": json.loads(row["payload"])}

    def peek_pending(self, request_id: str) -> dict | None:
        """Read without consuming: the consent page is re-rendered on reload.

        `take_pending` stays the only consuming read, so rendering the form and
        submitting it cannot invalidate each other.
        """
        now = time.time()
        with self.connection() as conn:
            row = conn.execute(
                "SELECT client_id,payload,expires_at FROM oauth_pending WHERE request_id=?",
                (request_id,)).fetchone()
        if not row or row["expires_at"] < now:
            return None
        return {"client_id": row["client_id"], "params": json.loads(row["payload"])}

    # -------------------------------------------------------------- codes
    def put_code(self, code: AuthorizationCode) -> None:
        with self.connection() as conn:
            conn.execute(
                "INSERT INTO oauth_codes(code,client_id,payload,expires_at) VALUES(?,?,?,?)",
                (code.code, code.client_id, code.model_dump_json(), code.expires_at))

    def take_code(self, code: str) -> AuthorizationCode | None:
        """Read and delete: an authorization code must be redeemed at most once."""
        with self.connection() as conn:
            row = conn.execute(
                "SELECT payload, expires_at FROM oauth_codes WHERE code=?", (code,)).fetchone()
            conn.execute("DELETE FROM oauth_codes WHERE code=?", (code,))
            conn.execute("DELETE FROM oauth_codes WHERE expires_at < ?", (time.time(),))
        if not row:
            return None
        return AuthorizationCode.model_validate_json(row["payload"])

    def peek_code(self, code: str) -> AuthorizationCode | None:
        """Read without consuming: PKCE is verified before the code is spent.

        The token endpoint loads the code, checks the verifier, and only then
        exchanges it; consuming on load would burn the code on a bad verifier and
        turn a retryable client error into an unrecoverable one.
        """
        with self.connection() as conn:
            row = conn.execute(
                "SELECT payload, expires_at FROM oauth_codes WHERE code=?", (code,)).fetchone()
        if not row or row["expires_at"] < time.time():
            return None
        return AuthorizationCode.model_validate_json(row["payload"])

    def delete_code(self, code: str) -> None:
        with self.connection() as conn:
            conn.execute("DELETE FROM oauth_codes WHERE code=?", (code,))

    # ------------------------------------------------------------- tokens
    def put_token(self, table: str, token: str, *, client_id: str, subject: str,
                  scopes: list[str], resource: str, expires_at: float | None) -> None:
        with self.connection() as conn:
            conn.execute(
                f"INSERT INTO {table}(token_hash,client_id,subject,scopes,resource,"
                "expires_at,created_at) VALUES(?,?,?,?,?,?,?)",
                (token_hash(token), client_id, subject, " ".join(scopes), resource,
                 expires_at, _now_iso()))

    def load_token(self, table: str, token: str) -> dict | None:
        with self.connection() as conn:
            row = conn.execute(
                f"SELECT * FROM {table} WHERE token_hash=?", (token_hash(token),)).fetchone()
        if not row or row["revoked"]:
            return None
        if row["expires_at"] and row["expires_at"] < time.time():
            return None
        return dict(row)

    def revoke(self, token: str) -> None:
        hashed = token_hash(token)
        with self.connection() as conn:
            for table in ("oauth_access_tokens", "oauth_refresh_tokens"):
                conn.execute(f"UPDATE {table} SET revoked=1 WHERE token_hash=?", (hashed,))

    def revoke_client_tokens(self, client_id: str) -> int:
        with self.connection() as conn:
            updated = 0
            for table in ("oauth_access_tokens", "oauth_refresh_tokens"):
                cursor = conn.execute(
                    f"UPDATE {table} SET revoked=1 WHERE client_id=? AND revoked=0",
                    (client_id,))
                updated += cursor.rowcount
        return updated

    # ------------------------------------------------------------ helpers
    def stats(self) -> dict[str, Any]:
        with self.connection() as conn:
            def count(table: str, where: str = "") -> int:
                sql = f"SELECT COUNT(*) FROM {table}" + (f" WHERE {where}" if where else "")
                return int(conn.execute(sql).fetchone()[0])
            return {
                "clients": count("oauth_clients"),
                "active_access_tokens": count("oauth_access_tokens", "revoked=0"),
                "active_refresh_tokens": count("oauth_refresh_tokens", "revoked=0"),
                "pending_authorizations": count("oauth_pending"),
            }


def access_token_from_row(row: dict) -> AccessToken:
    return AccessToken(
        token="", client_id=row["client_id"], scopes=row["scopes"].split() if row["scopes"] else [],
        expires_at=int(row["expires_at"]) if row["expires_at"] else None,
        resource=row["resource"] or None, subject=row["subject"] or None)


def refresh_token_from_row(row: dict) -> RefreshToken:
    return RefreshToken(
        token="", client_id=row["client_id"], scopes=row["scopes"].split() if row["scopes"] else [],
        expires_at=int(row["expires_at"]) if row["expires_at"] else None,
        resource=row["resource"] or None, subject=row["subject"] or None)
