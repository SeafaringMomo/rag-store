"""Tests for the page bodies that arrived with P1–P5.

Every test drives a real `StoreTUI` against a fake gateway, so a page that
forgets to call the client, or calls the wrong path, fails here.
"""
from __future__ import annotations

import asyncio
import base64

import pytest

from tests.tui_fakes import FakeGateway, error_body, make_client
from tests.test_tui_app import connect, wait_for

pytestmark = pytest.mark.asyncio


def app_for(fake: FakeGateway, **kwargs):
    from rag_store.tui.app import StoreTUI
    from rag_store.tui.client import Connection

    return StoreTUI(Connection(url="http://127.0.0.1:8765", token="t0ken"),
                    transport=fake.transport, **kwargs)


async def open_tab(pilot, tab_id: str):
    """Switch tabs the way a user does, then return the visible page.

    Setting `TabbedContent.active` directly skips the `TabActivated` message, so
    a page that only loads on activation would look fine here and be blank in
    the real app. Setting the active tab and pumping the message queue is the
    closest the test can get without keypresses, and it does deliver the event.
    """
    from textual.widgets import Select, TabbedContent

    tabs = pilot.app.query_one(TabbedContent)
    tabs.active = tab_id
    await pilot.pause()
    await pilot.pause()
    return pilot.app._active_page()


# ------------------------------------------------------------------- vector
async def test_vector_page_lists_collections_with_their_dimension() -> None:
    """The list endpoint carries names only; a page showing dimension must ask."""
    fake = FakeGateway()
    fake.route("GET /vector/collections", 200,
               {"names": ["docs", "notes"], "database": "default"})
    fake.route("GET /vector/collections/docs", 200,
               {"collection": "docs", "dimension": 1024, "row_count": 42,
                "loaded": True, "fields": ["chunk_id", "vector"]})
    fake.route("GET /vector/collections/notes", 200,
               {"collection": "notes", "dimension": 768, "row_count": 7,
                "loaded": True, "fields": ["chunk_id"]})

    app = app_for(fake)
    async with app.run_test() as pilot:
        await connect(pilot)
        page = await open_tab(pilot, "tab-vector")
        table = page.query_one("#collections")
        assert await wait_for(pilot, lambda: table.row_count == 2)
        rows = [tuple(table.get_row_at(i)) for i in range(table.row_count)]

    assert rows[0][0] == "docs"
    assert "1024" in "".join(str(cell) for cell in rows[0])


async def test_vector_page_reports_a_failing_collection_instead_of_crashing() -> None:
    """One bad collection must not blank the whole list."""
    fake = FakeGateway()
    fake.route("GET /vector/collections", 200, {"names": ["ok", "broken"]})
    fake.route("GET /vector/collections/ok", 200,
               {"collection": "ok", "dimension": 8, "row_count": 1})
    fake.route("GET /vector/collections/broken", 404,
               error_body("not_found", "collection 'broken' does not exist"))

    app = app_for(fake)
    async with app.run_test() as pilot:
        await connect(pilot)
        page = await open_tab(pilot, "tab-vector")
        table = page.query_one("#collections")
        assert await wait_for(pilot, lambda: table.row_count == 2)
        rows = [tuple(table.get_row_at(i)) for i in range(table.row_count)]

    assert [row[0] for row in rows] == ["ok", "broken"]
    # The broken one is marked, not silently rendered as if it were healthy.
    assert "—" in rows[1]


async def test_vector_page_loads_chunks_for_a_document() -> None:
    fake = FakeGateway()
    fake.route("GET /vector/collections", 200, {"names": ["docs"]})
    fake.route("GET /vector/collections/docs", 200,
               {"collection": "docs", "dimension": 4, "row_count": 2})
    fake.route("GET /vector/collections/docs/documents/d1/chunks", 200,
               {"collection": "docs", "document_id": "d1", "chunks": [
                   {"chunk_id": "c1", "chunk_index": 0, "content": "第一段"},
                   {"chunk_id": "c2", "chunk_index": 1, "content": "第二段"}]})

    app = app_for(fake)
    async with app.run_test() as pilot:
        await connect(pilot)
        page = await open_tab(pilot, "tab-vector")
        page.selected = "docs"
        page.query_one("#document-id").value = "d1"
        page.trigger_chunks()
        chunks = page.query_one("#chunks")
        assert await wait_for(pilot, lambda: chunks.row_count == 2)
        status = page.query_one("#chunks-status").content
        first = tuple(chunks.get_row_at(0))

    assert "2 个片段" in str(status)
    assert first[0] == "0" and "第一段" in first[2]


async def test_dropping_a_collection_needs_the_typed_confirmation() -> None:
    """A dropped collection takes every vector with it; a stray click must not do it."""
    fake = FakeGateway()
    fake.route("GET /vector/collections", 200, {"names": ["docs"]})
    fake.route("GET /vector/collections/docs", 200,
               {"collection": "docs", "dimension": 4, "row_count": 1})
    fake.route("DELETE /vector/collections/docs", 200,
               {"collection": "docs", "dropped": True})

    app = app_for(fake)
    async with app.run_test() as pilot:
        await connect(pilot)
        page = await open_tab(pilot, "tab-vector")
        page.selected = "docs"
        page.trigger_drop()
        await pilot.pause()
        # Escaping the dialog must send no DELETE at all.
        await pilot.press("escape")
        await pilot.pause()
        calls_after_escape = [c for c in fake.calls if c[0] == "DELETE"]
        assert calls_after_escape == []

        page.trigger_drop()
        await pilot.pause()
        for char in "docs":
            await pilot.press(char)
        await pilot.pause()
        await pilot.press("enter")
        assert await wait_for(
            pilot, lambda: any(c[0] == "DELETE" for c in fake.calls))


async def test_the_confirm_button_stays_disabled_until_the_name_is_typed() -> None:
    from rag_store.tui.widgets.confirm import ConfirmDanger

    app = app_for(FakeGateway())
    async with app.run_test() as pilot:
        await connect(pilot)
        app.push_screen(ConfirmDanger("删除 docs", "docs"))
        await pilot.pause()
        ok = pilot.app.screen.query_one("#confirm-ok")
        assert ok.disabled is True
        await pilot.press("d")
        await pilot.pause()
        assert pilot.app.screen.query_one("#confirm-ok").disabled is True
        for char in "ocs":
            await pilot.press(char)
        await pilot.pause()
        assert pilot.app.screen.query_one("#confirm-ok").disabled is False


# ------------------------------------------------------------------- object
async def test_object_page_takes_its_bucket_list_from_health() -> None:
    """Hard-coding a bucket name would break the moment the deployment renames it."""
    fake = FakeGateway()
    health = dict(FakeGateway().routes["GET /health"][1])
    health["object"] = {**health["object"], "buckets": ["alpha", "beta"],
                        "bucket": "beta"}
    fake.route("GET /health", 200, health)
    fake.route("GET /objects", 200,
               {"bucket": "beta", "objects": [
                   {"key": "documents/d1/a.md", "size": 2048,
                    "last_modified": "2026-12-11T07:00:00"}], "truncated": False})

    app = app_for(fake)
    async with app.run_test() as pilot:
        await connect(pilot)
        page = await open_tab(pilot, "tab-object")
        select = page.query_one("#bucket")
        table = page.query_one("#objects")
        assert await wait_for(pilot, lambda: table.row_count == 1)
        from textual.widgets import Select

        options = [value for _, value in select._options
                   if value is not Select.NULL]

    assert options == ["alpha", "beta"]
    assert select.value == "beta"


async def test_object_preview_renders_text_and_refuses_a_giant_object() -> None:
    fake = FakeGateway()
    fake.route("GET /objects", 200, {"bucket": "documents", "objects": []})
    fake.route("GET /objects/documents/d1/a.md", 200,
               {"bucket": "documents", "key": "documents/d1/a.md",
                "content_type": "text/markdown",
                "data": base64.b64encode("# 标题\n正文".encode()).decode()})
    fake.route("GET /objects/documents/d1/big.bin", 413,
               error_body("too_large", "object is too large to inline; use presign",
                          {"size": 5_000_000}))

    app = app_for(fake)
    async with app.run_test() as pilot:
        await connect(pilot)
        page = await open_tab(pilot, "tab-object")
        await wait_for(pilot, lambda: page.query_one("#object-status").content)
        page.preview("documents/d1/a.md")
        pane = page.query_one("#preview")
        assert await wait_for(pilot, lambda: "标题" in str(pane.content))

        page.preview("documents/d1/big.bin")
        assert await wait_for(pilot, lambda: "预签名" in str(pane.content))


async def test_object_download_goes_through_presign_not_the_gateway(tmp_path) -> None:
    """The whole point of presigning: bytes never cross the gateway."""
    fake = FakeGateway()
    fake.route("GET /objects", 200, {"bucket": "documents", "objects": []})
    fake.route("POST /objects/documents/d1/a.md/presign", 200,
               {"bucket": "documents", "key": "documents/d1/a.md",
                "url": "http://minio.local/a.md", "method": "GET",
                "expires_in": 300})

    app = app_for(fake)
    async with app.run_test() as pilot:
        await connect(pilot)
        page = await open_tab(pilot, "tab-object")
        page.download_dir = tmp_path
        # A transport that serves the presigned URL itself.
        import httpx

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "minio.local":
                return httpx.Response(200, content=b"hello bytes")
            return fake.handler(request)

        app.client._transport_override = True
        from rag_store.tui.client import StoreClient
        await app.client.close()
        app.client = StoreClient(app.client.connection,
                                 transport=httpx.MockTransport(handler))
        page.download("documents/d1/a.md")
        written = tmp_path / "a.md"
        assert await wait_for(pilot, lambda: written.exists())

    assert written.read_bytes() == b"hello bytes"


# -------------------------------------------------------------------- graph
async def test_graph_search_shows_chinese_entity_ids() -> None:
    """`entity_id` is Unicode; a page that mangles it makes the graph unusable."""
    fake = FakeGateway()
    fake.route("GET /graph/search", 200,
               {"workspace": "base", "query": "知识图谱", "total": 1,
                "hits": [{"entity_id": "知识图谱", "score": 0.93,
                          "entity_type": "概念", "description": "一种表示"}]})

    app = app_for(fake)
    async with app.run_test() as pilot:
        await connect(pilot)
        page = await open_tab(pilot, "tab-graph")
        page.query_one("#graph-query").value = "知识图谱"
        page.trigger_search()
        table = page.query_one("#entities")
        assert await wait_for(pilot, lambda: table.row_count == 1)
        row = tuple(table.get_row_at(0))
        status = str(page.query_one("#graph-status").content)

    assert row[0] == "知识图谱"
    assert "1 个结果" in status


async def test_graph_subgraph_lists_edges_with_depth_two() -> None:
    fake = FakeGateway()
    fake.route("GET /graph/nodes/知识图谱/subgraph", 200,
               {"workspace": "base", "entity_id": "知识图谱", "depth": 2,
                "nodes": [{"entity_id": "知识图谱"}, {"entity_id": "向量"}],
                "edges": [{"source": "知识图谱", "target": "向量",
                           "description": "包含"}], "truncated": False})

    app = app_for(fake)
    async with app.run_test() as pilot:
        await connect(pilot)
        page = await open_tab(pilot, "tab-graph")
        page.selected = "知识图谱"
        page.trigger_subgraph(2)
        table = page.query_one("#neighbors")
        assert await wait_for(pilot, lambda: table.row_count == 1)
        row = tuple(table.get_row_at(0))
        status = str(page.query_one("#graph-status").content)

    assert "知识图谱 ⇒ 向量" in row[1]
    assert "2 节点" in status


async def test_graph_paging_reenables_load_more_only_when_a_cursor_arrives() -> None:
    fake = FakeGateway()
    fake.route("GET /graph/nodes", 200,
               {"workspace": "base", "count": 1, "truncated": True,
                "next_cursor": "abc", "nodes": [{"entity_id": "a"}]})

    app = app_for(fake)
    async with app.run_test() as pilot:
        await connect(pilot)
        page = await open_tab(pilot, "tab-graph")
        page.trigger_list()
        more = page.query_one("#graph-more")
        assert await wait_for(pilot, lambda: more.disabled is False)


# -------------------------------------------------------------------- audit
async def test_audit_page_renders_entries_and_counts_failures() -> None:
    fake = FakeGateway()
    fake.route("GET /audit", 200, {"count": 2, "entries": [
        {"id": 2, "created_at": "2026-12-11T07:00:00+00:00", "server": "object",
         "tool": "object_get", "status": "error", "latency_ms": 5,
         "client_id": "dev", "error": "not found"},
        {"id": 1, "created_at": "2026-12-11T06:59:00+00:00", "server": "vector",
         "tool": "collections_list", "status": "ok", "latency_ms": 3,
         "client_id": "dev", "error": ""}]})

    app = app_for(fake)
    async with app.run_test() as pilot:
        await connect(pilot)
        page = await open_tab(pilot, "tab-audit")
        table = page.query_one("#audit-entries")
        assert await wait_for(pilot, lambda: table.row_count == 2)
        summary = str(page.query_one("#audit-summary").content)
        first = tuple(table.get_row_at(0))

    assert "1 条失败" in summary
    assert first[2] == "object_get" and first[3] == "error"


async def test_audit_page_explains_a_403_instead_of_showing_an_empty_table() -> None:
    """An empty table reads as "nothing happened"; a 403 must say so."""
    fake = FakeGateway()
    fake.route("GET /audit", 403,
               error_body("insufficient_scope", "requires rag:admin"))

    app = app_for(fake)
    async with app.run_test() as pilot:
        await connect(pilot)
        page = await open_tab(pilot, "tab-audit")
        summary = page.query_one("#audit-summary")
        assert await wait_for(pilot, lambda: "rag:admin" in str(summary.content))
        assert page.query_one("#audit-entries").row_count == 0


# -------------------------------------------------------------- app wiring
async def test_refresh_key_hits_the_visible_page_the_not_the_dashboard() -> None:
    """`r` used to be hard-wired to the dashboard, which made it look dead."""
    fake = FakeGateway()
    fake.route("GET /graph/nodes", 200,
               {"workspace": "base", "nodes": [], "truncated": False})

    app = app_for(fake)
    async with app.run_test() as pilot:
        await connect(pilot)
        await open_tab(pilot, "tab-graph")
        before = len([c for c in fake.calls if c[1] == "/v1/graph/nodes"])
        await pilot.press("r")
        await pilot.pause()
        after = len([c for c in fake.calls if c[1] == "/v1/graph/nodes"])

    assert after == before + 1


# ------------------------------------------------------------------ users
async def test_users_page_lists_users_and_their_grants() -> None:
    fake = FakeGateway()
    fake.route("GET /users", 200, {"count": 2, "users": [
        {"subject": "admin", "display_name": "", "role": "admin", "enabled": True},
        {"subject": "workbench", "display_name": "工作台", "role": "member",
         "enabled": True}]})
    fake.route("GET /users/workbench/grants", 200,
               {"subject": "workbench", "count": 1, "grants": [
                   {"resource": "milvus_database", "name": "db1", "write": False}]})
    fake.route("GET /users/workbench/quota", 200,
               {"subject": "workbench", "window_secs": 3600, "max_calls": 200,
                "explicit": False})

    app = app_for(fake)
    async with app.run_test() as pilot:
        await connect(pilot)
        page = await open_tab(pilot, "tab-users")
        table = page.query_one("#users")
        assert await wait_for(pilot, lambda: table.row_count == 2)
        # Selecting a row loads that user's grants and quota.
        page.selected = "workbench"
        page.load_grants("workbench")
        grants = page.query_one("#grants")
        assert await wait_for(pilot, lambda: grants.row_count == 1)
        row = tuple(grants.get_row_at(0))

    assert row[0] == "milvus_database" and row[1] == "db1" and row[2] == "只读"


async def test_users_page_explains_a_403_rather_than_showing_an_empty_table() -> None:
    fake = FakeGateway()
    fake.route("GET /users", 403,
               error_body("insufficient_scope", "requires rag:admin"))

    app = app_for(fake)
    async with app.run_test() as pilot:
        await connect(pilot)
        page = await open_tab(pilot, "tab-users")
        detail = page.query_one("#user-detail")
        assert await wait_for(pilot, lambda: "rag:admin" in str(detail.content))
        assert page.query_one("#users").row_count == 0


async def test_saving_a_user_sends_the_role_and_never_a_blank_password() -> None:
    """A blank password field must mean "leave it alone", not "clear it"."""
    fake = FakeGateway()
    fake.route("GET /users", 200, {"count": 0, "users": []})
    fake.route("POST /users", 201,
               {"subject": "newbie", "display_name": "", "role": "member",
                "enabled": True})

    app = app_for(fake)
    async with app.run_test() as pilot:
        await connect(pilot)
        page = await open_tab(pilot, "tab-users")
        page.query_one("#user-subject").value = "newbie"
        page.save_user()
        assert await wait_for(
            pilot, lambda: any(c[0] == "POST" and "users" in c[1] for c in fake.calls))
        body = [c for c in fake.calls if c[0] == "POST" and "users" in c[1]][0][2]

    import json as _json
    sent = _json.loads(body)
    assert sent["role"] == "member"
    assert "password" not in sent


async def test_adding_a_grant_sends_the_resource_kind_and_write_flag() -> None:
    fake = FakeGateway()
    fake.route("GET /users", 200, {"count": 1, "users": [
        {"subject": "workbench", "role": "member", "enabled": True}]})
    fake.route("GET /users/workbench/grants", 200,
               {"subject": "workbench", "count": 0, "grants": []})
    fake.route("PUT /users/workbench/grants", 201,
               {"resource": "bucket", "name": "documents", "write": True})

    app = app_for(fake)
    async with app.run_test() as pilot:
        await connect(pilot)
        page = await open_tab(pilot, "tab-users")
        page.query_one("#user-subject").value = "workbench"
        page.query_one("#grant-name").value = "documents"
        page.query_one("#grant-write").value = "1"
        page.add_grant()
        assert await wait_for(
            pilot, lambda: any(c[0] == "PUT" and "grants" in c[1] for c in fake.calls))
        body = [c for c in fake.calls if c[0] == "PUT" and "grants" in c[1]][0][2]

    import json as _json
    sent = _json.loads(body)
    assert sent == {"resource": "bucket", "name": "documents", "write": True}


async def test_oauth_clients_are_listed_and_registered() -> None:
    fake = FakeGateway()
    fake.route("GET /users", 200, {"count": 0, "users": []})
    fake.route("GET /oauth/clients", 200, {"count": 1, "clients": [
        {"client_id": "workbench", "client_name": "工作台",
         "redirect_uris": ["http://127.0.0.1:8765/cb"],
         "scopes": ["rag:read", "rag:write"]}]})
    fake.route("PUT /oauth/clients", 201,
               {"client_id": "probe", "redirect_uris": ["http://localhost/cb"],
                "scopes": ["rag:read"]})

    app = app_for(fake)
    async with app.run_test() as pilot:
        await connect(pilot)
        page = await open_tab(pilot, "tab-users")
        table = page.query_one("#clients")
        assert await wait_for(pilot, lambda: table.row_count == 1)

        page.query_one("#client-id").value = "probe"
        page.query_one("#client-redirect").value = "http://localhost/cb"
        page.add_client()
        assert await wait_for(
            pilot, lambda: any(c[0] == "PUT" and "oauth/clients" in c[1]
                               for c in fake.calls))
        body = [c for c in fake.calls
                if c[0] == "PUT" and "oauth/clients" in c[1]][0][2]

    import json as _json
    assert _json.loads(body) == {"client_id": "probe",
                                 "redirect_uris": ["http://localhost/cb"],
                                 "scopes": ["rag:read"]}


async def test_dev_mode_explains_why_there_are_no_clients() -> None:
    """409 in dev mode is expected, not a failure to report as an error."""
    fake = FakeGateway()
    fake.route("GET /users", 200, {"count": 0, "users": []})
    fake.route("GET /oauth/clients", 409,
               error_body("not_oauth", "clients exist only in auth_mode=oauth"))

    app = app_for(fake)
    async with app.run_test() as pilot:
        await connect(pilot)
        page = await open_tab(pilot, "tab-users")
        table = page.query_one("#clients")
        assert await wait_for(
            pilot, lambda: table.row_count == 1
            and "dev" in str(table.get_row_at(0)[1]))


async def test_deleting_the_selected_client_sends_its_id() -> None:
    """The button was wired to a handler nothing called; this pins the wiring."""
    fake = FakeGateway()
    fake.route("GET /users", 200, {"count": 0, "users": []})
    fake.route("GET /oauth/clients", 200, {"count": 1, "clients": [
        {"client_id": "obsolete", "redirect_uris": ["http://localhost/cb"],
         "scopes": ["rag:read"]}]})
    fake.route("DELETE /oauth/clients/obsolete", 200,
               {"client_id": "obsolete", "deleted": True})

    app = app_for(fake)
    async with app.run_test() as pilot:
        await connect(pilot)
        page = await open_tab(pilot, "tab-users")
        table = page.query_one("#clients")
        assert await wait_for(pilot, lambda: table.row_count == 1)

        page.query_one("#client-delete").press()
        assert await wait_for(
            pilot, lambda: any(c[0] == "DELETE" and "obsolete" in c[1]
                               for c in fake.calls))
