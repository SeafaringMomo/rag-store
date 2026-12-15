"""The rag-store TUI entry point.

The app owns the client and the last-known health; screens read both. It never
touches a backend directly: doing so would bypass the gateway's auth, scope
check and audit trail.
"""
from __future__ import annotations

import argparse
from typing import Any, Callable

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Center, Vertical
from textual.screen import Screen
from textual.widgets import Button, Footer, Input, Label, Static, TabbedContent, TabPane

from rag_store.tui.client import Connection, GatewayError, Health, StoreClient
from rag_store.tui.screens.audit import AuditPage
from rag_store.tui.screens.dashboard import DashboardPage
from rag_store.tui.screens.graph import GraphPage
from rag_store.tui.screens.objects import ObjectPage
from rag_store.tui.screens.users import UsersPage
from rag_store.tui.screens.vector import VectorPage
from rag_store.tui.widgets.confirm import ConfirmDanger

# Every page implements `action_refresh`, so `r` can mean the same thing
# everywhere without the app knowing which one is showing.
PAGE_TABS = {
    "tab-dashboard": DashboardPage,
    "tab-vector": VectorPage,
    "tab-object": ObjectPage,
    "tab-graph": GraphPage,
    "tab-audit": AuditPage,
    "tab-users": UsersPage,
}


class LoginScreen(Screen):
    """Address and token, with a two-step check so the error names the culprit.

    Reachability (`/healthz`) is checked before the token (`/v1/health`). Telling
    someone "连不上" when the real problem is an expired token (or the reverse)
    is the most common way a tool wastes five minutes.
    """

    BINDINGS = [("escape", "quit_app", "退出")]

    def compose(self) -> ComposeResult:
        with Center():
            with Vertical(id="login-box"):
                yield Label("rag-store TUI", classes="login-title")
                yield Label("网关地址", classes="login-label")
                yield Input(placeholder="http://127.0.0.1:8765", id="url")
                yield Label("访问 token", classes="login-label")
                # The placeholder cannot know the gateway's mode before
                # connecting, so it names both cases: in oauth mode the dev
                # token is rejected, and this field is easy to fill wrongly.
                yield Input(placeholder="dev 模式的 RAG_STORE_DEV_TOKEN，或 OAuth 访问 token",
                            password=True, id="token")
                yield Static("", id="login-status")
                yield Button("连接", id="connect", variant="primary")
        yield Footer()

    def on_mount(self) -> None:
        connection = self.app.connection  # type: ignore[attr-defined]
        if connection.url:
            self.query_one("#url", Input).value = connection.url
        if connection.token:
            self.query_one("#token", Input).value = connection.token
        self.query_one("#url", Input).focus()

    def action_quit_app(self) -> None:
        self.app.exit()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "connect":
            self.attempt_connect()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        # Enter on either field submits: the form has two inputs and no reason
        # to make the user find the other one first.
        self.attempt_connect()

    def attempt_connect(self) -> None:
        url = self.query_one("#url", Input).value.strip()
        token = self.query_one("#token", Input).value.strip()
        status = self.query_one("#login-status", Static)
        if not url:
            status.update("✗ 请填写网关地址")
            return
        self.run_worker(self._connect(Connection(url=url, token=token)))

    async def _connect(self, connection: Connection) -> None:
        status = self.query_one("#login-status", Static)
        button = self.query_one("#connect", Button)
        status.update("检查地址…")
        button.disabled = True
        # Built by the app, not here: the app owns the transport so tests can
        # drive the whole login flow without a live gateway.
        client = self.app.build_client(connection)  # type: ignore[attr-defined]
        try:
            await client.healthz()
            status.update("验证 token…")
            health = await client.health()
        except GatewayError as exc:
            await client.close()
            hint = {
                "offline": "地址不可达，检查 URL 与网关是否在运行",
                "unauthorized": "token 无效或已过期",
                "timeout": "连接超时",
            }.get(exc.kind, exc.message)
            status.update(f"✗ {hint}")
            button.disabled = False
            return
        except Exception as exc:  # noqa: BLE001 - shown, not swallowed
            await client.close()
            status.update(f"✗ {type(exc).__name__}: {exc}")
            button.disabled = False
            return

        button.disabled = False
        await self.app.attach_client(client, health)  # type: ignore[attr-defined]


class StoreTUI(App):
    """The application shell: header state, tabs, status bar, and the client."""

    CSS_PATH = "app.tcss"
    TITLE = "rag-store"

    BINDINGS = [
        Binding("q", "quit_app", "退出"),
        Binding("ctrl+p", "command_palette", "命令面板"),
        Binding("r", "refresh", "刷新"),
    ]

    def __init__(self, connection: Connection,
                 transport: Any | None = None) -> None:
        super().__init__()
        self.connection = connection
        self._transport = transport
        self.client: StoreClient | None = None
        self.health: Health | None = None
        self.connection_state = "disconnected"
        # Tabs whose page has already been loaded once; see `TabActivated`.
        self._loaded_tabs: set[str] = set()

    # ------------------------------------------------------------ compose
    def compose(self) -> ComposeResult:
        yield Static("", id="header-bar")
        with TabbedContent(initial="tab-dashboard"):
            with TabPane("仪表盘", id="tab-dashboard"):
                yield DashboardPage(id="dashboard-page")
            with TabPane("向量", id="tab-vector"):
                yield VectorPage(id="vector-page")
            with TabPane("对象", id="tab-object"):
                yield ObjectPage(id="object-page")
            with TabPane("图谱", id="tab-graph"):
                yield GraphPage(id="graph-page")
            with TabPane("审计", id="tab-audit"):
                yield AuditPage(id="audit-page")
            with TabPane("用户", id="tab-users"):
                yield UsersPage(id="users-page")
        yield Static("", id="status-bar")

    def on_mount(self) -> None:
        self.push_screen(LoginScreen())
        self._render_chrome()

    def on_tabbed_content_tab_activated(
            self, event: TabbedContent.TabActivated) -> None:
        """Load a page the first time its tab is opened."""
        pane_id = event.pane.id or ""
        if getattr(self, "client", None) is None or pane_id in self._loaded_tabs:
            return
        self._loaded_tabs.add(pane_id)
        page = self._active_page()
        if page is not None:
            page.action_refresh()

    # ------------------------------------------------------------- state
    def build_client(self, connection: Connection) -> StoreClient:
        """The one place a client is constructed.

        `self._transport` is set by the tests (`httpx.MockTransport`); leaving it
        None in production is what makes `httpx` use the network.
        """
        return StoreClient(connection, transport=self._transport)

    async def attach_client(self, client: StoreClient, health: Health) -> None:
        """Called by the login screen once the token is proven good."""
        if self.client is not None:
            await self.client.close()
        self.client = client
        self.remember_health(health)
        self.set_connection_state("connected", "")
        if isinstance(self.screen, LoginScreen):
            self.pop_screen()
        # Every page mounted before login, so none of them could load anything.
        # Now that a client exists, load the visible one; the rest load when
        # their tab is first opened.
        active = self._active_pane_id()
        if active:
            self._loaded_tabs.add(active)
        # The bucket selector is fed from health, which only exists now.
        for page in self.query(ObjectPage):
            page.populate_buckets()
        self._refresh_pages()

    def _active_pane_id(self) -> str:
        try:
            return self.query_one(TabbedContent).active
        except Exception:  # noqa: BLE001 - no tabs yet (startup)
            return ""

    def _refresh_pages(self) -> None:
        """Refresh the active page only.

        Loading all five on connect would fire a dozen backend calls at once —
        including two full object listings — for pages the operator may never
        open. Each page loads on its own first refresh.
        """
        page = self._active_page()
        if page is not None:
            page.action_refresh()

    def _active_page(self) -> Any | None:
        """The page widget currently shown in the tab body.

        Mapped explicitly rather than by string-matching the pane id: `#tab-vector`
        and `id="vector-page"` happen to share a word today, but a rename would
        break the refresh key silently.
        """
        try:
            pane_id = self.query_one(TabbedContent).active
        except Exception:  # noqa: BLE001 - no tabs yet (startup)
            return None
        for pane, page_type in PAGE_TABS.items():
            if pane == pane_id:
                return self.query_one(page_type)
        return None

    def remember_health(self, health: Health) -> None:
        self.health = health
        self._render_chrome()

    def set_connection_state(self, state: str, message: str = "") -> None:
        self.connection_state = state
        self._render_chrome(message)

    def _render_chrome(self, message: str = "") -> None:
        connection = self.connection
        if self.client is not None:
            connection = self.client.connection
        state = {"connected": "✓ 已连接", "offline": "✗ 离线",
                 "disconnected": "未连接"}.get(self.connection_state,
                                              self.connection_state)
        bar = self.query_one("#header-bar", Static)
        mode = self.health.auth_mode if self.health else ""
        bits = ["rag-store", connection.url or "(未设置)", mode, state]
        bar.update("  ".join(bit for bit in bits if bit))
        bar.set_class(self.connection_state == "offline", "is-error")

        status = self.query_one("#status-bar", Static)
        if message:
            status.update(message)
            return
        if self.health is None:
            status.update("等待连接")
            return
        marks = []
        for name, payload in self.health.backends():
            mark = "✓" if payload.get("status") == "connected" else "✗"
            marks.append(f"{name} {mark}")
        status.update("  ".join(marks + [f"mode {self.health.auth_mode or '—'}",
                                         "r 刷新"]))
        # A missing bucket is the likeliest cause of a run of 404s; keep it visible.
        status.set_class(not self.health.bucket_ready, "is-warn")

    def confirm_danger(self, message: str, *, expect: str,
                       on_confirm: Callable[[], None]) -> None:
        """Ask for a typed confirmation before an irreversible call."""
        self.push_screen(ConfirmDanger(message, expect, on_confirm))

    # ----------------------------------------------------------- actions
    def action_refresh(self) -> None:
        """Refresh whichever page is showing.

        `self.screen` is the root Screen (pages are nested inside tabs), so
        asking it for `action_refresh` would silently do nothing — the refresh
        key would look dead.
        """
        page = self._active_page()
        if page is not None:
            page.action_refresh()

    async def action_quit_app(self) -> None:
        if self.client is not None:
            await self.client.close()
        self.exit()

    async def on_unmount(self) -> None:
        if self.client is not None:
            await self.client.close()
            self.client = None


def main() -> None:
    """`rag-store-tui` entry point."""
    parser = argparse.ArgumentParser(
        prog="rag-store-tui",
        description="Terminal client for the rag-store gateway (REST /v1).")
    parser.add_argument("--url", default="", help="网关地址，如 http://127.0.0.1:8765")
    parser.add_argument("--token", default="", help="访问 token（也可用 RAG_STORE_TUI_TOKEN）")
    args = parser.parse_args()

    connection = Connection.from_env(url=args.url, token=args.token)
    StoreTUI(connection).run()


if __name__ == "__main__":  # pragma: no cover - module entry
    main()
