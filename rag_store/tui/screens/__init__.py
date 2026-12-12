"""TUI pages, one module per page.

These are `Container`s/`Vertical`s mounted inside `TabbedContent`, not `Screen`s:
a Screen cannot be nested, so only the login form is one.
"""
from __future__ import annotations

from rag_store.tui.screens.audit import AuditPage
from rag_store.tui.screens.dashboard import DashboardPage
from rag_store.tui.screens.graph import GraphPage
from rag_store.tui.screens.objects import ObjectPage
from rag_store.tui.screens.users import UsersPage
from rag_store.tui.screens.vector import VectorPage

__all__ = ["AuditPage", "DashboardPage", "GraphPage", "ObjectPage",
           "UsersPage", "VectorPage"]
