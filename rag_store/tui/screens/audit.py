"""The audit page: what happened, who did it, how long it took.

Reads `GET /v1/audit`, which requires `rag:admin`. A read-only token gets a 403
and this page says so plainly instead of showing an empty table that looks like
"no activity".
"""
from __future__ import annotations

from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, DataTable, Input, Select, Static

from rag_store.tui.client import GatewayError

STATUS_CHOICES = [("全部", ""), ("ok", "ok"), ("error", "error"),
                  ("denied", "denied"), ("crash", "crash")]
SERVER_CHOICES = [("全部", ""), ("vector", "vector"), ("object", "object"),
                  ("graph", "graph"), ("gateway", "gateway")]


class AuditPage(Vertical):
    """Filters on top, the trail below."""

    def compose(self) -> ComposeResult:
        with Horizontal(id="audit-toolbar"):
            yield Select(STATUS_CHOICES, id="audit-status", allow_blank=False)
            yield Select(SERVER_CHOICES, id="audit-server", allow_blank=False)
            yield Input(placeholder="工具名，如 object_put", id="audit-tool")
            yield Input(placeholder="条数（≤1000）", id="audit-limit", value="100",
                        type="integer")
            yield Button("查询", id="audit-refresh")
        yield Static("", id="audit-summary", classes="page-sub")
        with VerticalScroll(id="audit-body"):
            yield DataTable(id="audit-entries", cursor_type="row")

    def on_mount(self) -> None:
        table = self.query_one("#audit-entries", DataTable)
        table.add_columns("时间", "server", "工具", "状态", "耗时", "client", "错误")
        self.query_one("#audit-status", Select).value = ""
        self.query_one("#audit-server", Select).value = ""

    def action_refresh(self) -> None:
        self.load_entries()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "audit-refresh":
            self.action_refresh()

    def on_input_submitted(self, _event: Input.Submitted) -> None:
        self.action_refresh()

    @work(exclusive=True)
    async def load_entries(self) -> None:
        client = getattr(self.app, "client", None)
        if client is None:
            return
        summary = self.query_one("#audit-summary", Static)
        table = self.query_one("#audit-entries", DataTable)
        raw_limit = self.query_one("#audit-limit", Input).value.strip()
        limit = int(raw_limit) if raw_limit.isdigit() else 100
        try:
            payload = await client.audit(
                limit=min(limit, 1000),
                status=str(self.query_one("#audit-status", Select).value or ""),
                server=str(self.query_one("#audit-server", Select).value or ""),
                tool=self.query_one("#audit-tool", Input).value.strip())
        except GatewayError as exc:
            if exc.kind == "forbidden":
                summary.update("✗ 需要 rag:admin scope 才能查看审计")
            else:
                summary.update(f"✗ {exc.message}")
            table.clear()
            return
        entries = payload.get("entries") or []
        failures = sum(1 for e in entries if e.get("status") != "ok")
        summary.update(f"{len(entries)} 条记录，其中 {failures} 条失败")
        table.clear()
        for entry in entries:
            table.add_row(
                (entry.get("created_at") or "")[:19].replace("T", " "),
                entry.get("server") or "",
                entry.get("tool") or "",
                entry.get("status") or "",
                f"{entry.get('latency_ms') or 0}ms",
                entry.get("client_id") or "",
                (entry.get("error") or "").replace("\n", " ")[:80],
                key=str(entry.get("id")))
