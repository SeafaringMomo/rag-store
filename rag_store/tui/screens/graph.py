"""The graph page: search entities, inspect one, walk its neighbours.

Read-only by design — the graph belongs to the LightRAG engine, and a gateway
write would leave the engine's own state disagreeing with the store
(`docs/TUI-DESIGN.md` §7.6). `entity_id` is Unicode; nothing here may assume
ASCII, because Chinese entity names are the normal case.
"""
from __future__ import annotations

from typing import Any

from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, DataTable, Input, Static

from rag_store.tui.client import GatewayError

DEPTH_CHOICES = (1, 2, 3)


class GraphPage(Vertical):
    """Search on top, entity list and neighbour tree below."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        # See ObjectPage: Textual passes `id`/`classes` in when mounting.
        super().__init__(*args, **kwargs)
        self.selected: str | None = None
        self.cursor: str | None = None

    def compose(self) -> ComposeResult:
        with Horizontal(id="graph-toolbar"):
            yield Input(placeholder="搜索实体（支持中文）", id="graph-query")
            yield Button("搜索", id="graph-search")
            yield Button("列出全部", id="graph-list")
            yield Button("加载更多", id="graph-more", disabled=True)
        yield Static("", id="graph-status", classes="page-sub")
        with Horizontal(id="graph-main"):
            with VerticalScroll(id="graph-left"):
                yield DataTable(id="entities", cursor_type="row")
            with Vertical(id="graph-right"):
                yield Static("选择左侧实体", id="node-detail", classes="page-sub")
                with Horizontal(id="graph-actions"):
                    yield Button("邻居", id="graph-neighbors")
                    yield Button("子图 d=1", id="graph-sub1")
                    yield Button("子图 d=2", id="graph-sub2")
                with VerticalScroll(id="neighbors-body"):
                    yield DataTable(id="neighbors", cursor_type="row")

    def on_mount(self) -> None:
        entities = self.query_one("#entities", DataTable)
        entities.add_columns("实体", "类型", "描述")
        neighbors = self.query_one("#neighbors", DataTable)
        neighbors.add_columns("方向", "实体", "描述")

    # ------------------------------------------------------------ loading
    def action_refresh(self) -> None:
        query = self.query_one("#graph-query", Input).value.strip()
        if query:
            self.search(query)
        else:
            self.list_nodes()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        handlers = {
            "graph-search": self.trigger_search,
            "graph-list": self.trigger_list,
            "graph-more": self.trigger_more,
            "graph-neighbors": self.trigger_neighbors,
            "graph-sub1": lambda: self.trigger_subgraph(1),
            "graph-sub2": lambda: self.trigger_subgraph(2),
        }
        handler = handlers.get(event.button.id or "")
        if handler:
            handler()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "graph-query":
            self.trigger_search()

    def trigger_search(self) -> None:
        query = self.query_one("#graph-query", Input).value.strip()
        if not query:
            self.app.notify("填写搜索词", severity="warning")
            return
        self.search(query)

    def trigger_list(self) -> None:
        self.list_nodes(reset=True)

    def trigger_more(self) -> None:
        if self.cursor:
            self.list_nodes(reset=False)

    @work(exclusive=True)
    async def search(self, query: str) -> None:
        client = getattr(self.app, "client", None)
        if client is None:
            return
        status = self.query_one("#graph-status", Static)
        table = self.query_one("#entities", DataTable)
        try:
            payload = await client.graph_search(query)
        except GatewayError as exc:
            status.update(f"✗ {exc.message}")
            return
        hits = payload.get("hits") or []
        status.update(f"“{query}”：{payload.get('total', len(hits))} 个结果")
        table.clear()
        for hit in hits:
            table.add_row(hit.get("entity_id") or "", hit.get("entity_type") or "",
                          (hit.get("description") or "").replace("\n", " ")[:80],
                          key=hit.get("entity_id") or "")
        self.query_one("#graph-more", Button).disabled = True
        self.cursor = None

    @work(exclusive=True)
    async def list_nodes(self, reset: bool = True) -> None:
        client = getattr(self.app, "client", None)
        if client is None:
            return
        status = self.query_one("#graph-status", Static)
        table = self.query_one("#entities", DataTable)
        try:
            payload = await client.graph_nodes(cursor="" if reset else (self.cursor or ""))
        except GatewayError as exc:
            status.update(f"✗ {exc.message}")
            return
        nodes = payload.get("nodes") or []
        self.cursor = payload.get("next_cursor")
        if reset:
            table.clear()
        for node in nodes:
            table.add_row(node.get("entity_id") or "", node.get("entity_type") or "",
                          (node.get("description") or "").replace("\n", " ")[:80],
                          key=node.get("entity_id") or "")
        status.update(f"workspace {payload.get('workspace') or '—'}："
                      f"已显示 {table.row_count}"
                      + ("（还有更多）" if payload.get("truncated") else ""))
        self.query_one("#graph-more", Button).disabled = not self.cursor

    # ------------------------------------------------------------ entities
    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if event.data_table.id != "entities":
            return
        self.selected = str(event.row_key.value)
        self.show_node(self.selected)

    @work(exclusive=True)
    async def show_node(self, entity_id: str) -> None:
        client = self.app.client  # type: ignore[attr-defined]
        detail = self.query_one("#node-detail", Static)
        try:
            node = await client.graph_node(entity_id)
        except GatewayError as exc:
            detail.update(f"✗ {exc.message}")
            return
        labels = ", ".join(node.get("labels") or [])
        detail.update(
            f"{node.get('entity_id')}\n"
            f"类型 {node.get('entity_type') or '—'}   标签 {labels or '—'}\n"
            f"{node.get('description') or '（无描述）'}")

    def trigger_neighbors(self) -> None:
        if not self.selected:
            self.app.notify("先选择一个实体", severity="warning")
            return
        self.load_neighbors(self.selected)

    @work(exclusive=True)
    async def load_neighbors(self, entity_id: str) -> None:
        client = self.app.client  # type: ignore[attr-defined]
        table = self.query_one("#neighbors", DataTable)
        try:
            payload = await client.graph_neighbors(entity_id)
        except GatewayError as exc:
            self.app.notify(exc.message, severity="error")
            return
        table.clear()
        for item in payload.get("neighbors") or []:
            edge = item.get("edge") or {}
            arrow = "→" if item.get("direction") == "out" else "←"
            table.add_row(arrow, item.get("neighbor") or "",
                          (edge.get("description") or "").replace("\n", " ")[:80])

    def trigger_subgraph(self, depth: int) -> None:
        if not self.selected:
            self.app.notify("先选择一个实体", severity="warning")
            return
        self.load_subgraph(self.selected, depth)

    @work(exclusive=True)
    async def load_subgraph(self, entity_id: str, depth: int) -> None:
        client = self.app.client  # type: ignore[attr-defined]
        table = self.query_one("#neighbors", DataTable)
        try:
            payload = await client.graph_subgraph(entity_id, depth=depth)
        except GatewayError as exc:
            self.app.notify(exc.message, severity="error")
            return
        table.clear()
        edges = payload.get("edges") or []
        status = self.query_one("#graph-status", Static)
        status.update(f"子图 d={depth}：{len(payload.get('nodes') or [])} 节点，"
                      f"{len(edges)} 关系"
                      + ("（已截断）" if payload.get("truncated") else ""))
        for edge in edges:
            table.add_row("→", f"{edge.get('source')} ⇒ {edge.get('target')}",
                          (edge.get("description") or "").replace("\n", " ")[:80])
