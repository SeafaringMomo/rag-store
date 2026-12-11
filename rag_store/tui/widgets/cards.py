"""Reusable widgets. Kept small: each is a rendering of one data shape."""
from __future__ import annotations

import json
from typing import Any

from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import Static

# Fields worth showing per backend, in the order an operator scans them.
# Anything not listed still appears in the "more" block rather than being
# silently dropped — an unknown backend shape must not look healthy.
_FIELDS: dict[str, list[tuple[str, str]]] = {
    "vector": [("uri", "URI"), ("database", "数据库"), ("collections", "集合")],
    "object": [("endpoint", "Endpoint"), ("bucket", "Bucket"), ("bucket_ready", "Bucket 就绪")],
    "graph": [("uri", "URI"), ("database", "数据库"), ("workspace", "Workspace"),
              ("node_count", "节点"), ("edge_count", "关系")],
}


def _fmt(value: Any) -> str:
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, list):
        return f"{len(value)} 个" if value else "—"
    if value is None or value == "":
        return "—"
    return str(value)


class BackendCard(Vertical):
    """One backend's health, coloured by whether it is connected."""

    def __init__(self, name: str, payload: dict[str, Any], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.backend = name
        self.payload = payload or {}

    @property
    def healthy(self) -> bool:
        return self.payload.get("status") == "connected"

    def compose(self) -> ComposeResult:
        title = {"vector": "Milvus / 向量", "object": "MinIO / 对象",
                 "graph": "Neo4j / 图谱"}.get(self.backend, self.backend)
        yield Static(title, classes="card-title")
        mark = "✓ connected" if self.healthy else "✗ " + str(
            self.payload.get("status") or "error")
        yield Static(mark, classes="card-status")

        shown = set()
        for key, label in _FIELDS.get(self.backend, []):
            if key in self.payload:
                shown.add(key)
                yield Static(f"{label}：{_fmt(self.payload[key])}", classes="card-line")

        # Counts some backends report without listing them.
        for key, label in (("names", "集合"), ("buckets", "Buckets")):
            if key in self.payload:
                shown.add(key)
                yield Static(f"{label}：{_fmt(self.payload[key])}", classes="card-line")

        if self.backend == "object" and not self.payload.get("bucket_ready", True):
            # The single most likely cause of a wall of 404s: writes will fail
            # until someone runs bucket_ensure. Make it impossible to miss.
            yield Static("⚠ bucket 不存在，写操作会返回 404", classes="card-warn")

        error = self.payload.get("error")
        if error:
            yield Static(f"错误：{str(error)[:200]}", classes="card-error")

        rest = {k: v for k, v in self.payload.items()
                if k not in shown and k not in {"status", "error"}}
        if rest:
            yield Static(json.dumps(rest, ensure_ascii=False, default=str)[:300],
                         classes="card-raw")

    def on_mount(self) -> None:
        self.add_class("card-ok" if self.healthy else "card-bad")
