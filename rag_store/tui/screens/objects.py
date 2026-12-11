"""The object page: buckets, keys, preview, download and upload.

Large objects never travel through the gateway — a 413 tells us the presign
route, and the bytes go straight between MinIO and this machine
(`docs/TUI-DESIGN.md` §6, §7.5).
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, DataTable, Input, Select, Static

from rag_store.tui.client import GatewayError

# Beyond this, a preview is noise; the operator wants to download it instead.
PREVIEW_LIMIT = 64 * 1024


class ObjectPage(Vertical):
    """Bucket selector, key list, and a preview pane."""

    def __init__(self, *args: Any, download_dir: Path | None = None,
                 **kwargs: Any) -> None:
        # `*args, **kwargs` is not decoration: Textual passes `id`/`classes`
        # when the page is mounted from `compose`, and swallowing them is what
        # broke every test on the first wiring attempt.
        super().__init__(*args, **kwargs)
        self.download_dir = download_dir or Path.cwd()
        self.selected_key: str | None = None
        self.bucket: str | None = None

    def compose(self) -> ComposeResult:
        with Horizontal(id="object-toolbar"):
            yield Select([], id="bucket", prompt="bucket", allow_blank=True)
            yield Input(placeholder="前缀，如 documents/", id="prefix")
            yield Button("刷新", id="object-refresh")
            yield Button("上传", id="object-upload", disabled=True)
        yield Static("", id="object-status", classes="page-sub")
        with Horizontal(id="object-main"):
            with VerticalScroll(id="object-left"):
                yield DataTable(id="objects", cursor_type="row")
            with Vertical(id="object-right"):
                yield Static("选择左侧对象", id="object-detail", classes="page-sub")
                with Horizontal(id="object-actions"):
                    yield Button("预览", id="object-preview")
                    yield Button("下载", id="object-download")
                    yield Button("删除", id="object-delete", variant="error")
                with VerticalScroll(id="preview-body"):
                    yield Static("", id="preview")

    def on_mount(self) -> None:
        table = self.query_one("#objects", DataTable)
        table.add_columns("类型", "键", "大小", "修改时间")
        # Nothing to seed yet: the page mounts before login, when `app.health` is
        # still None. `attach_client` calls `populate_buckets` afterwards.
        if getattr(self.app, "client", None) is not None:
            self.populate_buckets()

    def populate_buckets(self) -> None:
        """Fill the bucket selector from the last-known health."""
        health = getattr(self.app, "health", None)
        if health is None:
            return
        buckets = (health.object.get("buckets") or [])
        if buckets:
            self.set_buckets(buckets, health.object.get("bucket"))

    def action_refresh(self) -> None:
        # The selector may still be empty if health arrived after the first
        # activation; filling it here keeps the page usable without a restart.
        if self.query_one("#bucket", Select).value is Select.NULL:
            self.populate_buckets()
        self.load_objects()

    def set_buckets(self, buckets: list[str], default: str | None) -> None:
        """The bucket list comes from `/v1/health`, never hard-coded."""
        select = self.query_one("#bucket", Select)
        select.set_options((name, name) for name in buckets)
        chosen = default if default in buckets else (buckets[0] if buckets else None)
        if chosen:
            select.value = chosen
            self.bucket = chosen

    # ------------------------------------------------------------ loading
    @work(exclusive=True)
    async def load_objects(self) -> None:
        client = getattr(self.app, "client", None)
        if client is None:
            return
        prefix = self.query_one("#prefix", Input).value.strip()
        status = self.query_one("#object-status", Static)
        table = self.query_one("#objects", DataTable)
        try:
            payload = await client.objects(prefix=prefix, bucket=self.bucket)
        except GatewayError as exc:
            status.update(f"✗ {exc.message}")
            return
        entries = payload.get("objects") or []
        truncated = payload.get("truncated")
        status.update(f"{payload.get('bucket') or '—'}：{len(entries)} 个对象"
                      + ("（已截断，缩小前缀）" if truncated else ""))
        table.clear()
        for entry in entries:
            table.add_row(_icon(entry.get("key") or ""), entry.get("key") or "",
                          _size(entry.get("size") or 0),
                          (entry.get("last_modified") or "")[:19],
                          key=entry.get("key") or "")

    # ------------------------------------------------------------- actions
    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if event.data_table.id != "objects":
            return
        self.selected_key = str(event.row_key.value)
        self.query_one("#object-detail", Static).update(self.selected_key)

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "bucket":
            self.bucket = str(event.value) if event.value else None
            self.load_objects()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        handlers = {
            "object-refresh": self.action_refresh,
            "object-preview": self.trigger_preview,
            "object-download": self.trigger_download,
            "object-delete": self.trigger_delete,
            "object-upload": self.trigger_upload,
        }
        handler = handlers.get(event.button.id or "")
        if handler:
            handler()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "prefix":
            self.action_refresh()

    def _require_key(self) -> str | None:
        if not self.selected_key:
            self.app.notify("先选择一个对象", severity="warning")
        return self.selected_key

    def trigger_preview(self) -> None:
        key = self._require_key()
        if key:
            self.preview(key)

    @work(exclusive=True)
    async def preview(self, key: str) -> None:
        client = self.app.client  # type: ignore[attr-defined]
        pane = self.query_one("#preview", Static)
        pane.update("读取中…")
        try:
            payload = await client.get_object(key, bucket=self.bucket)
        except GatewayError as exc:
            if exc.kind == "too_large":
                # The gateway told us where to go; do not make the operator
                # copy a URL by hand.
                pane.update(f"对象过大（{exc.detail.get('size')} 字节），"
                            "点“下载”走预签名直连。")
                return
            pane.update(f"✗ {exc.message}")
            return
        import base64

        raw = base64.b64decode(payload.get("data") or "")
        pane.update(_render_preview(raw, payload.get("content_type") or ""))

    def trigger_download(self) -> None:
        key = self._require_key()
        if key:
            self.download(key)

    @work(exclusive=True)
    async def download(self, key: str) -> None:
        client = self.app.client  # type: ignore[attr-defined]
        destination = self.download_dir / Path(key).name
        try:
            presigned = await client.presign(key, "GET", bucket=self.bucket)
            written = await client.download(presigned["url"], destination)
        except GatewayError as exc:
            self.app.notify(exc.message, severity="error")
            return
        self.app.notify(f"已下载 {destination}（{_size(written)}）")

    def trigger_delete(self) -> None:
        key = self._require_key()
        if not key:
            return
        self.app.confirm_danger(
            f"删除对象 {key}。",
            expect=key,
            on_confirm=lambda: self.delete(key))

    @work(exclusive=True)
    async def delete(self, key: str) -> None:
        client = self.app.client  # type: ignore[attr-defined]
        try:
            await client.delete_object(key, bucket=self.bucket)
        except GatewayError as exc:
            self.app.notify(exc.message, severity="error")
            return
        self.app.notify(f"已删除 {key}")
        self.load_objects()

    # -------------------------------------------------------------- upload
    def trigger_upload(self) -> None:
        """Upload is only reachable once a bucket exists.

        The gateway no longer creates a bucket from a write, so offering the
        button for a missing bucket would hand the operator a guaranteed 404.
        """
        if not self.bucket:
            self.app.notify("先选择 bucket", severity="warning")
            return
        self.app.notify("用命令面板上传文件：需要输入本地路径", severity="information")

    @work(exclusive=True)
    async def upload(self, local: Path, key: str) -> None:
        client = self.app.client  # type: ignore[attr-defined]
        if not self.bucket:
            self.app.notify("先选择 bucket", severity="warning")
            return
        payload = local.read_bytes()
        try:
            await client.put_object(key, payload, "application/octet-stream",
                                    bucket=self.bucket)
        except GatewayError as exc:
            if exc.kind == "too_large" or len(payload) > 1024 * 1024:
                await self._upload_presigned(client, local, key, payload)
                return
            self.app.notify(exc.message, severity="error")
            return
        self.app.notify(f"已上传 {key}")
        self.load_objects()

    async def _upload_presigned(self, client, local: Path, key: str,
                                payload: bytes) -> None:
        try:
            presigned = await client.presign(key, "PUT", bucket=self.bucket)
            await client.upload(presigned["url"], payload,
                                "application/octet-stream")
        except GatewayError as exc:
            self.app.notify(exc.message, severity="error")
            return
        self.app.notify(f"已上传 {key}（预签名，{_size(len(payload))}）")
        self.load_objects()


def _size(value: int) -> str:
    size = float(value or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def _icon(key: str) -> str:
    lowered = key.lower()
    if lowered.endswith(".pdf"):
        return "📕"
    if lowered.endswith((".md", ".txt", ".jsonl")):
        return "📄"
    if lowered.endswith(".json"):
        return "🧾"
    if lowered.endswith((".png", ".jpg", ".jpeg", ".gif")):
        return "🖼"
    return "📦"


def _render_preview(raw: bytes, content_type: str) -> str:
    """Text and JSON inline; everything else gets a hex head, never a crash."""
    head = raw[:PREVIEW_LIMIT]
    if "json" in content_type:
        import json

        try:
            return json.dumps(json.loads(head.decode("utf-8")),
                              ensure_ascii=False, indent=2)[:PREVIEW_LIMIT]
        except (ValueError, UnicodeDecodeError):
            pass
    if content_type.startswith("text/") or "xml" in content_type or "markdown" in content_type:
        try:
            text = head.decode("utf-8")
        except UnicodeDecodeError:
            pass
        else:
            note = "\n…（已截断）" if len(raw) > PREVIEW_LIMIT else ""
            return text + note
    if content_type.startswith("image/"):
        return f"图片（{content_type}，{_size(len(raw))}），点“下载”查看。"
    # Binary: a hex dump is enough to recognise a file's header.
    return "\n".join(raw[i:i + 16].hex(" ") for i in range(0, min(len(raw), 256), 16))
