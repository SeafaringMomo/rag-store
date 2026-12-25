"""What a caller may *see*: hidden fields and redacted words.

Presentation, not authorization. Hiding `presign.url` from a member is a policy
decision that a 200 response omits the key — it does not make the object
unreachable, and it must not be mistaken for access control. The one place the
two touch is a presigned URL: handing one to a member would let them read bytes
directly from MinIO and bypass every rule in this module, so presign is gated at
the authorization layer instead (see `rest/__init__.py`).

Two mechanisms, because they answer different questions:

* **field policies** — "members never see `etag`". Structural, cheap, stable.
* **redaction terms** — "replace these words anywhere they appear". Content
  based, applies to free text the gateway cannot enumerate in advance.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from rag_store.gateway.access import AccessStore, ROLE_ADMIN

logger = logging.getLogger(__name__)

REDACTED = "***"

# Fields a member never sees, by resource. Paths use dots for nesting and `[]`
# for "every element of". Admin is exempt (it has no rows, and a policy row for
# admin would be a way to lock the operator out of their own gateway).
DEFAULT_HIDDEN: dict[str, tuple[str, ...]] = {
    # `url` is the important one: it *is* a credential. The presign response is
    # `{bucket, key, url, method, expires_in}` — the URL sits at the top level,
    # so the rule is `url`, not `presign.url`. The old nested path matched
    # nothing and every member received a working direct-download URL.
    "bucket": ("etag", "last_modified", "url"),
    "milvus_database": ("row_count",),
    "neo4j_database": ("description",),
}

# Text fields worth redacting. Keys and identifiers are excluded on purpose:
# rewriting `entity_id` or an object key would make the result unusable.
REDACTABLE_FIELDS = frozenset({
    "description", "error", "content", "title", "text", "message", "detail",
    "keywords", "section",
})


@dataclass(frozen=True)
class PresentationPolicy:
    """Applies hidden fields then redaction, in that order.

    Order matters: hiding a field first means a redaction pass never walks data
    nobody was going to receive.
    """

    role: str
    hidden: dict[str, tuple[str, ...]]
    terms: tuple[str, ...] = ()
    replacement: str = REDACTED

    @property
    def is_admin(self) -> bool:
        return self.role == ROLE_ADMIN

    # ------------------------------------------------------------ fields
    def project(self, payload: Any, resource: str) -> Any:
        """Drop hidden fields from a response body."""
        if self.is_admin:
            return payload
        patterns = self.hidden.get(resource, ())
        if not patterns:
            return payload
        return _apply_hidden(payload, patterns)

    # ---------------------------------------------------------- redaction
    def redact(self, value: Any) -> Any:
        """Replace configured terms in every redactable string, at any depth."""
        if not self.terms:
            return value
        return _redact(value, self._pattern(), self.replacement)

    def _pattern(self) -> re.Pattern[str] | None:
        if not self.terms:
            return None
        # Longest first: if "secret" and "secret-key" are both terms, the
        # longer one must win or the shorter leaves a dangling suffix.
        ordered = sorted((re.escape(t) for t in self.terms), key=len, reverse=True)
        return re.compile("|".join(ordered), re.IGNORECASE)


def _apply_hidden(payload: Any, patterns: Iterable[str]) -> Any:
    for pattern in patterns:
        payload = _drop_path(payload, pattern.split("."))
    return payload


def _drop_path(node: Any, parts: list[str]) -> Any:
    if not parts:
        return node
    if isinstance(node, list):
        # A plain field name may sit inside a list of objects; the rule
        # `etag` has to reach `objects[].etag` without the policy author
        # spelling out `[]` at every level.
        return [_drop_path(item, parts) for item in node]
    if not isinstance(node, dict):
        return node
    head = parts[0]
    if head.endswith("[]"):
        key = head[:-2]
        if key in node and isinstance(node[key], list):
            updated = dict(node)
            updated[key] = [_drop_path(item, parts[1:]) if len(parts) > 1 else item
                            for item in node[key]]
            return updated
        return node
    if len(parts) == 1:
        if head in node:
            return {k: v for k, v in node.items() if k != head}
        # Not present at this level. Recurse anyway: the field may live inside
        # a nested object or a list of them (a rule for `etag` must reach
        # `objects[].etag` without the policy author writing `[]`).
        return {k: (_drop_path(v, parts) if isinstance(v, (dict, list)) else v)
                for k, v in node.items()}
    if head in node:
        updated = dict(node)
        updated[head] = _drop_path(node[head], parts[1:])
        return updated
    return {k: (_drop_path(v, parts) if isinstance(v, (dict, list)) else v)
            for k, v in node.items()}


def _redact(node: Any, pattern: re.Pattern[str] | None,
            replacement: str) -> Any:
    if pattern is None:
        return node
    if isinstance(node, str):
        return pattern.sub(replacement, node)
    if isinstance(node, list):
        return [_redact(item, pattern, replacement) for item in node]
    if isinstance(node, dict):
        out: dict[Any, Any] = {}
        for key, value in node.items():
            # The key itself is an identifier (object key, entity_id): replace
            # it and nothing downstream can find the row any more.
            out[key] = (_redact(value, pattern, replacement)
                        if key in REDACTABLE_FIELDS or isinstance(value, (dict, list))
                        else value)
        return out
    return node


class PolicyStore:
    """Reads field policies and redaction terms; caches until invalidated."""

    def __init__(self, store: AccessStore) -> None:
        self.store = store
        self._terms: tuple[str, ...] | None = None
        self._fields: dict[str, dict[str, tuple[str, ...]]] = {}

    def invalidate(self) -> None:
        self._terms = None
        self._fields.clear()

    def hidden_for(self, role: str) -> dict[str, tuple[str, ...]]:
        if role not in self._fields:
            self._fields[role] = self._load_fields(role)
        return self._fields[role]

    def _load_fields(self, role: str) -> dict[str, tuple[str, ...]]:
        base = {key: list(value) for key, value in DEFAULT_HIDDEN.items()}
        with self.store.connection() as conn:
            rows = conn.execute(
                "SELECT resource,field,visible FROM field_policies WHERE role=?",
                (role,)).fetchall()
        for row in rows:
            fields = base.setdefault(row["resource"], [])
            name = row["field"]
            if row["visible"] and name in fields:
                fields.remove(name)
            elif not row["visible"] and name not in fields:
                fields.append(name)
        return {key: tuple(value) for key, value in base.items()}

    def terms(self) -> tuple[str, ...]:
        if self._terms is None:
            with self.store.connection() as conn:
                rows = conn.execute(
                    "SELECT term FROM redaction_terms WHERE enabled=1 "
                    "ORDER BY length(term) DESC").fetchall()
            self._terms = tuple(r["term"] for r in rows)
        return self._terms

    def policy_for(self, role: str) -> PresentationPolicy:
        return PresentationPolicy(role=role, hidden=self.hidden_for(role),
                                  terms=self.terms())
