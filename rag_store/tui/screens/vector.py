"""The vector page: collections, their fields, and one document's chunks.

Read-only browsing plus the two writes an operator actually needs (create and
drop). Deliberately no semantic search: it needs a query vector, and the TUI has
no embedding model — `docs/TUI-DESIGN.md` §7.4.
"""
from __future__ import annotations

from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, DataTable, Input, Label, Static

from rag_store.tui.client import GatewayError


class VectorPage(Vertical):
    """Master/detail: collections on the left, details and chunks on the right."""

    def compose(self) -> ComposeResult:
        yield Static("集合", classes="panel-title")
        with Horizontal(id="vector-main"):
            with Vertical(id="vector-left"):
                yield Button("刷新", id="vector-refresh")
                yield DataTable(id="collections", cursor_type="row")
            with Vertical(id="vector-right"):
                yield Static("选择左侧集合", id="collection-detail", classes="page-sub")
                with Horizontal(id="vector-actions"):
                    yield Input(placeholder="新集合名称", id="new-collection")
                    yield Input(placeholder="维度，如 1024", id="dimension", type="integer")
                    yield Button("创建集合", id="create-collection")
                    yield Button("删除集合", id="drop-collection", variant="error")
                with Horizontal(id="doc-actions"):
                    yield Input(placeholder="document_id", id="document-id")
                    yield Button("查看片段", id="load-chunks")
                    yield Button("删除片段", id="delete-chunks", variant="warning")
                with VerticalScroll(id="chunks-body"):
                    yield Static("", id="chunks-status", classes="page-sub")
                    yield DataTable(id="chunks", cursor_type="row")

    def on_mount(self) -> None:
        table = self.query_one("#collections", DataTable)
        table.add_columns("集合", "维度", "行数")
        chunks = self.query_one("#chunks", DataTable)
        chunks.add_columns("index", "chunk_id", "内容")
        self.selected: str | None = None
        if getattr(self.app, "client", None) is not None:
            self.action_refresh()

    # ------------------------------------------------------------ loading
    def action_refresh(self) -> None:
        self.load_collections()

    @work(exclusive=True)
    async def load_collections(self) -> None:
        client = getattr(self.app, "client", None)
        if client is None:
            return
        table = self.query_one("#collections", DataTable)
        try:
            listing = await client.collections()
        except GatewayError as exc:
            self.app.notify(exc.message, severity="error")
            return
        names = listing.get("names") or []
        table.clear()
        for name in names:
            # One extra call per collection: the list endpoint does not carry
            # dimension or row count, and showing them saves the operator a
            # second click on every row.
            try:
                info = await client.collection(name)
            except GatewayError:
                table.add_row(name, "—", "—", key=name)
                continue
            table.add_row(name, str(info.get("dimension") or "—"),
                          str(info.get("row_count") or 0), key=name)
        self.app.notify(f"{len(names)} 个集合", timeout=2)

    async def load_detail(self, name: str) -> None:
        """Fill the right pane for one collection."""
        client = self.app.client  # type: ignore[attr-defined]
        detail = self.query_one("#collection-detail", Static)
        self.selected = name
        detail.update(f"{name}  读取中…")
        try:
            info = await client.collection(name)
        except GatewayError as exc:
            detail.update(f"{name}   ✗ {exc.message}")
            return
        detail.update(
            f"{name}\n"
            f"维度 {info.get('dimension') or '—'}   行数 {info.get('row_count') or 0}   "
            f"已加载 {'是' if info.get('loaded') else '否'}\n"
            f"字段 {', '.join(info.get('fields') or []) or '—'}")
        document = self.query_one("#document-id", Input).value.strip()
        if document:
            await self.load_chunks(name, document)

    @work(exclusive=True)
    async def load_chunks(self, collection: str, document_id: str) -> None:
        client = self.app.client  # type: ignore[attr-defined]
        status = self.query_one("#chunks-status", Static)
        table = self.query_one("#chunks", DataTable)
        try:
            payload = await client.chunks(collection, document_id)
        except GatewayError as exc:
            status.update(f"✗ {exc.message}")
            table.clear()
            return
        chunks = payload.get("chunks") or []
        status.update(f"{document_id}：{len(chunks)} 个片段")
        table.clear()
        for chunk in chunks:
            content = str(chunk.get("content") or "").replace("\n", " ")
            table.add_row(str(chunk.get("chunk_index")), str(chunk.get("chunk_id")),
                          content[:120], key=str(chunk.get("chunk_id")))

    # ------------------------------------------------------------ events
    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if event.data_table.id != "collections":
            return
        name = str(event.row_key.value)
        self.run_worker(self.load_detail(name))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "vector-refresh":
            self.action_refresh()
        elif event.button.id == "load-chunks":
            self.trigger_chunks()
        elif event.button.id == "create-collection":
            self.trigger_create()
        elif event.button.id == "drop-collection":
            self.trigger_drop()
        elif event.button.id == "delete-chunks":
            self.trigger_delete_chunks()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "document-id" and self.selected:
            self.trigger_chunks()

    def trigger_chunks(self) -> None:
        document = self.query_one("#document-id", Input).value.strip()
        if not self.selected or not document:
            self.app.notify("先选集合并填写 document_id", severity="warning")
            return
        self.load_chunks(self.selected, document)

    def trigger_create(self) -> None:
        name = self.query_one("#new-collection", Input).value.strip()
        raw = self.query_one("#dimension", Input).value.strip()
        if not name:
            self.app.notify("填写新集合名称", severity="warning")
            return
        if not raw.isdigit():
            self.app.notify("维度必须是正整数", severity="warning")
            return
        self.create_collection(name, int(raw))

    @work(exclusive=True)
    async def create_collection(self, name: str, dimension: int) -> None:
        client = self.app.client  # type: ignore[attr-defined]
        try:
            result = await client.ensure_collection(name, dimension)
        except GatewayError as exc:
            self.app.notify(exc.message, severity="error")
            return
        verb = "已创建" if result.get("created") else "已存在"
        self.app.notify(f"{verb}集合 {name}")
        self.load_collections()

    def trigger_drop(self) -> None:
        if not self.selected:
            self.app.notify("先选择一个集合", severity="warning")
            return
        self.app.confirm_danger(
            f"删除集合 {self.selected} 及其全部向量，不可恢复。",
            expect=self.selected,
            on_confirm=lambda: self.drop_selected())

    def drop_selected(self) -> None:
        if not self.selected:
            return
        self.drop(self.selected)

    @work(exclusive=True)
    async def drop(self, name: str) -> None:
        client = self.app.client  # type: ignore[attr-defined]
        try:
            await client.drop_collection(name)
        except GatewayError as exc:
            self.app.notify(exc.message, severity="error")
            return
        self.app.notify(f"已删除集合 {name}")
        self.load_collections()

    def trigger_delete_chunks(self) -> None:
        document = self.query_one("#document-id", Input).value.strip()
        if not self.selected or not document:
            self.app.notify("先选集合并填写 document_id", severity="warning")
            return
        self.app.confirm_danger(
            f"删除 {self.selected} 中 document {document} 的全部片段。",
            expect=document,
            on_confirm=lambda: self.delete_chunks(self.selected or "", document))

    @work(exclusive=True)
    async def delete_chunks(self, collection: str, document_id: str) -> None:
        client = self.app.client  # type: ignore[attr-defined]
        try:
            await client.delete_chunks(collection, document_id)
        except GatewayError as exc:
            self.app.notify(exc.message, severity="error")
            return
        self.app.notify(f"已删除 {document_id} 的片段")
        self.load_chunks(collection, document_id)
