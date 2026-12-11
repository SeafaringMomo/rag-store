"""The dashboard: is the gateway reachable, and are the three backends up?

This is P0 and the page an operator opens first, so it answers two questions in
one glance: "did my token work" and "which backend is broken".

It is a `Container`, not a `Screen`: pages live inside `TabbedContent`, and a
`Screen` cannot be nested — it is a top-level concept, and mounting one inside a
tab leaves it sized 0x0. Only the login form is a real `Screen`.
"""
from __future__ import annotations

from textual import work
from textual.app import ComposeResult
from textual.containers import Container, Horizontal, VerticalScroll
from textual.widgets import Static

from rag_store.tui.client import GatewayError, Health
from rag_store.tui.widgets.cards import BackendCard


class DashboardPage(Container):
    """Three backend cards, refreshed on demand or every 30 seconds."""

    def compose(self) -> ComposeResult:
        # No page title: the tab already says "仪表盘", and repeating it wasted a row.
        yield Static("连接中…", id="dashboard-status", classes="page-sub")
        with VerticalScroll(id="dashboard-body"):
            yield Horizontal(id="cards")

    def on_mount(self) -> None:
        self.set_interval(30, self.action_refresh)
        # No initial refresh here: the page is mounted before login, when
        # `app.client` is still None. `attach_client` triggers the first load.
        if getattr(self.app, "client", None) is not None:
            self.action_refresh()

    def action_refresh(self) -> None:
        self.load_health()

    @work(exclusive=True)
    async def load_health(self) -> None:
        """`exclusive=True` so a manual refresh during a timer tick wins cleanly."""
        status = self.query_one("#dashboard-status", Static)
        client = getattr(self.app, "client", None)
        if client is None:
            status.update("等待连接…")
            return
        try:
            health = await client.health()
        except GatewayError as exc:
            status.update(f"✗ {exc.message}")
            status.add_class("is-error")
            self.app.set_connection_state("offline", str(exc))  # type: ignore[attr-defined]
            return
        except Exception as exc:  # noqa: BLE001 - surfaced, not swallowed
            status.update(f"✗ {type(exc).__name__}: {exc}")
            status.add_class("is-error")
            return

        status.remove_class("is-error")
        status.update(self._summary(health))
        self._render_cards(health)
        self.app.set_connection_state("connected", "")  # type: ignore[attr-defined]
        self.app.remember_health(health)  # type: ignore[attr-defined]

    @staticmethod
    def _summary(health: Health) -> str:
        parts = [
            health.gateway or "rag-store",
            f"v{health.version}" if health.version else "",
            health.auth_mode or "",
            "✓ 全部连通" if health.connected else "✗ 有后端异常",
        ]
        rest = health.protocols.get("rest")
        mcp = health.protocols.get("mcp")
        parts.append("REST 开" if rest else "REST 关")
        parts.append(f"MCP {len(mcp)} 个挂载" if mcp else "MCP 关")
        return "  ".join(part for part in parts if part)

    def _render_cards(self, health: Health) -> None:
        row = self.query_one("#cards", Horizontal)
        # Rebuild rather than mutate: the set of backends is fixed, but a
        # removed card must not leave stale markup behind after a failure.
        row.remove_children()
        for name, payload in health.backends():
            row.mount(BackendCard(name, payload))
