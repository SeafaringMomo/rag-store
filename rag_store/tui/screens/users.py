"""The users page: roles, resource grants and quotas.

Admin only — `/v1/users` requires `rag:admin`, and a member who opens this page
sees the 403 rather than an empty table, so the reason is never ambiguous.

Grants are per resource kind, and the three kinds are genuinely different
resources (`milvus_database`, `neo4j_database`, `bucket`), not three names for
one thing. The page keeps them apart for that reason.
"""
from __future__ import annotations

from typing import Any

from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, DataTable, Input, Select, Static

from rag_store.tui.client import GatewayError

RESOURCE_LABELS = [("Milvus database", "milvus_database"),
                   ("Neo4j database", "neo4j_database"),
                   ("MinIO bucket", "bucket")]
ROLE_LABELS = [("普通用户", "member"), ("管理员", "admin")]


class UsersPage(Vertical):
    """User list on the left; grants and quota for the selection on the right."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.selected: str | None = None

    def compose(self) -> ComposeResult:
        with Horizontal(id="users-main"):
            with Vertical(id="users-left"):
                with Horizontal(id="users-toolbar"):
                    yield Button("刷新", id="users-refresh")
                yield DataTable(id="users", cursor_type="row")
            with Vertical(id="users-right"):
                yield Static("选择左侧用户", id="user-detail", classes="page-sub")
                yield Static("新建 / 修改", classes="panel-title")
                with Horizontal(id="user-form"):
                    yield Input(placeholder="subject", id="user-subject")
                    yield Input(placeholder="显示名", id="user-name")
                    yield Select(ROLE_LABELS, id="user-role", allow_blank=False)
                    yield Input(placeholder="密码（留空不改）", id="user-password",
                                password=True)
                with Horizontal(id="user-actions"):
                    yield Button("保存用户", id="user-save", variant="primary")
                    yield Button("删除用户", id="user-delete", variant="error")
                yield Static("授权", classes="panel-title")
                with Horizontal(id="grant-form"):
                    yield Select(RESOURCE_LABELS, id="grant-resource",
                                 allow_blank=False)
                    yield Input(placeholder="database / bucket 名", id="grant-name")
                    yield Select([("只读", "0"), ("读写", "1")], id="grant-write",
                                 allow_blank=False)
                    yield Button("添加授权", id="grant-add")
                with VerticalScroll(id="grants-body"):
                    yield DataTable(id="grants", cursor_type="row")
                yield Static("配额", classes="panel-title")
                with Horizontal(id="quota-form"):
                    yield Input(placeholder="窗口秒数，如 3600", id="quota-window",
                                value="3600", type="integer")
                    yield Input(placeholder="次数上限，0=不限", id="quota-max",
                                value="200", type="integer")
                    yield Button("保存配额", id="quota-save")
                yield Static("OAuth 客户端（仅 oauth 模式）", classes="panel-title")
                with Horizontal(id="client-form"):
                    yield Input(placeholder="client_id", id="client-id")
                    yield Input(placeholder="redirect_uri", id="client-redirect")
                    yield Input(placeholder="scopes，逗号分隔", id="client-scopes",
                                value="rag:read")
                    yield Button("登记客户端", id="client-add")
                    yield Button("删除选中", id="client-delete", variant="error")
                with VerticalScroll(id="clients-body"):
                    yield DataTable(id="clients", cursor_type="row")

    def on_mount(self) -> None:
        users = self.query_one("#users", DataTable)
        users.add_columns("subject", "显示名", "角色", "状态")
        grants = self.query_one("#grants", DataTable)
        grants.add_columns("资源", "名称", "权限")
        clients = self.query_one("#clients", DataTable)
        clients.add_columns("client_id", "redirect_uris", "scopes")
        self.query_one("#user-role", Select).value = "member"
        self.query_one("#grant-resource", Select).value = "bucket"
        self.query_one("#grant-write", Select).value = "0"

    def action_refresh(self) -> None:
        self.load_users()

    # -------------------------------------------------------------- users
    @work(exclusive=True)
    async def load_users(self) -> None:
        client = getattr(self.app, "client", None)
        if client is None:
            return
        table = self.query_one("#users", DataTable)
        try:
            payload = await client.users()
        except GatewayError as exc:
            table.clear()
            self.query_one("#user-detail", Static).update(
                "✗ 需要 rag:admin scope 才能管理用户" if exc.kind == "forbidden"
                else f"✗ {exc.message}")
            return
        table.clear()
        for user in payload.get("users") or []:
            table.add_row(user.get("subject") or "",
                          user.get("display_name") or "",
                          user.get("role") or "",
                          "启用" if user.get("enabled", True) else "停用",
                          key=user.get("subject") or "")
        self.load_clients()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if event.data_table.id != "users":
            return
        self.selected = str(event.row_key.value)
        self.query_one("#user-subject", Input).value = self.selected
        self.show_detail(self.selected)
        self.load_grants(self.selected)

    @work(exclusive=True)
    async def show_detail(self, subject: str) -> None:
        client = self.app.client  # type: ignore[attr-defined]
        detail = self.query_one("#user-detail", Static)
        try:
            payload = await client.users()
            quota = await client.quota(subject)
        except GatewayError as exc:
            detail.update(f"✗ {exc.message}")
            return
        user = next((u for u in payload.get("users") or []
                     if u.get("subject") == subject), None)
        if user is None:
            detail.update(f"{subject}（已不存在）")
            return
        limit = quota.get("max_calls", 0)
        window = quota.get("window_secs", 3600)
        detail.update(
            f"{subject}   角色 {user.get('role')}\n"
            f"配额 {window} 秒内 {'不限' if limit == 0 else str(limit) + ' 次'}"
            f"{'' if quota.get('explicit') else '（默认值）'}")
        self.query_one("#quota-window", Input).value = str(window)
        self.query_one("#quota-max", Input).value = str(limit)

    @work(exclusive=True)
    async def save_user(self) -> None:
        client = self.app.client  # type: ignore[attr-defined]
        subject = self.query_one("#user-subject", Input).value.strip()
        if not subject:
            self.app.notify("填写 subject", severity="warning")
            return
        body: dict[str, Any] = {
            "subject": subject,
            "display_name": self.query_one("#user-name", Input).value.strip(),
            "role": str(self.query_one("#user-role", Select).value or "member"),
            "enabled": True}
        password = self.query_one("#user-password", Input).value
        if password:
            body["password"] = password
        try:
            await client.put_user(body)
        except GatewayError as exc:
            self.app.notify(exc.message, severity="error")
            return
        self.app.notify(f"已保存用户 {subject}")
        self.query_one("#user-password", Input).value = ""
        self.load_users()

    @work(exclusive=True)
    async def delete_user(self) -> None:
        client = self.app.client  # type: ignore[attr-defined]
        subject = self.query_one("#user-subject", Input).value.strip()
        if not subject:
            return
        try:
            await client.delete_user(subject)
        except GatewayError as exc:
            self.app.notify(exc.message, severity="error")
            return
        self.app.notify(f"已删除用户 {subject}")
        self.load_users()

    # ------------------------------------------------------------- grants
    @work(exclusive=True)
    async def load_grants(self, subject: str) -> None:
        client = self.app.client  # type: ignore[attr-defined]
        table = self.query_one("#grants", DataTable)
        try:
            payload = await client.grants(subject)
        except GatewayError as exc:
            self.app.notify(exc.message, severity="error")
            return
        table.clear()
        for grant in payload.get("grants") or []:
            table.add_row(grant.get("resource") or "", grant.get("name") or "",
                          "读写" if grant.get("write") else "只读",
                          key=f"{grant.get('resource')}/{grant.get('name')}")

    @work(exclusive=True)
    async def add_grant(self) -> None:
        client = self.app.client  # type: ignore[attr-defined]
        subject = self.query_one("#user-subject", Input).value.strip()
        name = self.query_one("#grant-name", Input).value.strip()
        if not subject or not name:
            self.app.notify("先选用户并填写资源名", severity="warning")
            return
        try:
            await client.put_grant(
                subject,
                str(self.query_one("#grant-resource", Select).value),
                name, write=str(self.query_one("#grant-write", Select).value) == "1")
        except GatewayError as exc:
            self.app.notify(exc.message, severity="error")
            return
        self.app.notify(f"已授权 {name}")
        self.query_one("#grant-name", Input).value = ""
        self.load_grants(subject)

    # -------------------------------------------------------------- quota
    @work(exclusive=True)
    async def save_quota(self) -> None:
        client = self.app.client  # type: ignore[attr-defined]
        subject = self.query_one("#user-subject", Input).value.strip()
        if not subject:
            self.app.notify("先选用户", severity="warning")
            return
        window = self.query_one("#quota-window", Input).value.strip()
        limit = self.query_one("#quota-max", Input).value.strip()
        if not window.isdigit() or not limit.isdigit():
            self.app.notify("窗口与次数必须是整数", severity="warning")
            return
        try:
            await client.put_quota(subject, int(window), int(limit))
        except GatewayError as exc:
            self.app.notify(exc.message, severity="error")
            return
        self.app.notify(f"已设置 {subject} 的配额")
        self.show_detail(subject)

    # ----------------------------------------------------- oauth clients
    @work(exclusive=True)
    async def load_clients(self) -> None:
        client = getattr(self.app, "client", None)
        if client is None:
            return
        table = self.query_one("#clients", DataTable)
        try:
            payload = await client.clients()
        except GatewayError as exc:
            table.clear()
            # dev mode answers 409, which is expected rather than an error.
            if exc.status == 409:
                table.add_row("—", "dev 模式无 OAuth 客户端", "")
            return
        table.clear()
        for item in payload.get("clients") or []:
            table.add_row(item.get("client_id") or "",
                          ", ".join(item.get("redirect_uris") or []),
                          " ".join(item.get("scopes") or []),
                          key=item.get("client_id") or "")

    @work(exclusive=True)
    async def add_client(self) -> None:
        client = self.app.client  # type: ignore[attr-defined]
        client_id = self.query_one("#client-id", Input).value.strip()
        redirect = self.query_one("#client-redirect", Input).value.strip()
        raw_scopes = self.query_one("#client-scopes", Input).value
        scopes = [s.strip() for s in raw_scopes.split(",") if s.strip()]
        if not client_id or not redirect:
            self.app.notify("client_id 与 redirect_uri 必填", severity="warning")
            return
        try:
            await client.put_client({"client_id": client_id,
                                     "redirect_uris": [redirect],
                                     "scopes": scopes})
        except GatewayError as exc:
            self.app.notify(exc.message, severity="error")
            return
        self.app.notify(f"已登记客户端 {client_id}")
        self.load_clients()

    @work(exclusive=True)
    async def delete_selected_client(self) -> None:
        table = self.query_one("#clients", DataTable)
        if table.cursor_row < 0 or not table.row_count:
            return
        client_id = str(table.coordinate_to_cell_key(
            table.cursor_coordinate).row_key.value)
        try:
            await self.app.client.delete_client(client_id)  # type: ignore[attr-defined]
        except GatewayError as exc:
            self.app.notify(exc.message, severity="error")
            return
        self.app.notify(f"已删除客户端 {client_id}")
        self.load_clients()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        handlers = {"users-refresh": self.action_refresh,
                    "user-save": self.save_user,
                    "user-delete": self.delete_user,
                    "grant-add": self.add_grant,
                    "quota-save": self.save_quota,
                    "client-add": self.add_client,
                    "client-delete": self.delete_selected_client}
        handler = handlers.get(event.button.id or "")
        if handler:
            handler()
