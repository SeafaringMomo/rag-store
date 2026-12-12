"""The TUI screens, driven through Textual's own test harness.

`App.run_test()` + `Pilot` is the only way to assert on what an operator would
actually see — widget tree introspection alone would pass while the screen shows
nothing.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from tui_fakes import HEALTH_OK, FakeGateway, error_body  # noqa: E402

from rag_store.tui.app import LoginScreen, StoreTUI  # noqa: E402
from rag_store.tui.client import Connection, StoreClient  # noqa: E402
from rag_store.tui.screens.dashboard import DashboardPage  # noqa: E402
from rag_store.tui.widgets.cards import BackendCard  # noqa: E402


def make_app(fake: FakeGateway, *, token: str = "t0ken") -> StoreTUI:
    return StoreTUI(Connection(url="http://127.0.0.1:8765", token=token),
                    transport=fake.transport)


async def wait_for(pilot, condition, *, tries: int = 40) -> bool:
    """Wait until `condition()` is true, instead of a fixed number of pauses.

    The login flow is a worker plus a screen transition; a hard-coded pause
    count is a flake waiting to happen. Polling a predicate is deterministic.
    """
    for _ in range(tries):
        if condition():
            return True
        await pilot.pause()
        await asyncio.sleep(0)
    return condition()


async def connect(pilot) -> None:
    """Submit the pre-filled login form and wait for the app to take the client."""
    await pilot.pause()
    await pilot.press("enter")
    await wait_for(pilot, lambda: pilot.app.client is not None)
    await pilot.pause()


# ------------------------------------------------------------------ login
def test_login_screen_shows_both_fields() -> None:
    """The form must pre-fill the URL so the common case is one click."""
    fake = FakeGateway()

    async def go():
        app = make_app(fake)
        async with app.run_test() as pilot:
            await pilot.pause()
            assert isinstance(app.screen, LoginScreen)
            assert app.screen.query_one("#url").value == "http://127.0.0.1:8765"
            return app

    asyncio.run(go())


def test_bad_address_is_reported_as_unreachable() -> None:
    """A wrong URL must not be blamed on the token."""
    fake = FakeGateway()
    fake.healthz = (500, {"detail": "down"})

    async def go():
        app = make_app(fake)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")  # submit from the URL field
            await wait_for(pilot, lambda: "✗" in str(
                app.screen.query_one("#login-status").content))
            return app.screen.query_one("#login-status").content

    message = str(asyncio.run(go()))
    assert "地址不可达" in message


def test_bad_token_is_reported_as_unauthorized() -> None:
    """And a good address with a bad token must say so, not repeat the URL hint."""
    fake = FakeGateway()
    fake.route("GET /health", 401,
               error_body("invalid_token", "Authentication required"))

    async def go():
        app = make_app(fake)
        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("enter")
            await wait_for(pilot, lambda: "✗" in str(
                app.screen.query_one("#login-status").content))
            return app.screen.query_one("#login-status").content

    message = str(asyncio.run(go()))
    assert "token 无效" in message


def test_a_good_connection_enters_the_app() -> None:
    fake = FakeGateway()

    async def go():
        app = make_app(fake)
        async with app.run_test() as pilot:
            await connect(pilot)
            # Assert inside the context: `on_unmount` closes and clears the
            # client on exit, so checking afterwards would always see None.
            return app.client is not None, app.connection_state

    has_client, state = asyncio.run(go())
    assert has_client is True
    assert state == "connected"


# -------------------------------------------------------------- dashboard
def test_dashboard_cards_are_actually_laid_out() -> None:
    """A card in the widget tree is not the same as a card on screen.

    This is the regression for a real bug: `DashboardScreen` was nested inside a
    `TabPane`, which sized it (and the cards) to 0x0 while every "does the card
    exist" assertion still passed. The tab body also defaulted to its content
    height, so the page was two rows tall. Checking rendered size is what makes
    those visible.
    """
    fake = FakeGateway()

    async def go():
        app = make_app(fake)
        async with app.run_test(size=(110, 30)) as pilot:
            await connect(pilot)
            await wait_for(pilot, lambda: len(app.query(BackendCard)) == 3)
            await pilot.pause()
            page = app.query(DashboardPage).first()
            cards = list(app.query(BackendCard))
            return (page.size.height if page else 0,
                    [c.size.height for c in cards],
                    [c.size.width for c in cards])

    page_height, card_heights, card_widths = asyncio.run(go())

    # The tab body must fill the window, not collapse to its content.
    assert page_height > 10, f"dashboard page is {page_height} rows tall"
    # Every card must have a real box, not 0x0.
    assert all(h >= 6 for h in card_heights), card_heights
    assert all(w > 10 for w in card_widths), card_widths


def test_dashboard_renders_one_card_per_backend() -> None:
    fake = FakeGateway()

    async def go():
        app = make_app(fake)
        async with app.run_test() as pilot:
            await connect(pilot)
            await wait_for(pilot, lambda: len(app.query(BackendCard)) == 3)
            return [(c.backend, c.healthy) for c in app.query(BackendCard)]

    cards = asyncio.run(go())

    assert {name for name, _ in cards} == {"vector", "object", "graph"}
    assert all(healthy for _, healthy in cards)


def test_dashboard_shows_a_failed_backend_as_unhealthy() -> None:
    """One backend down must colour its card, not blank the dashboard."""
    fake = FakeGateway()
    broken = dict(HEALTH_OK)
    broken["status"] = "error"
    broken["graph"] = {"status": "error", "uri": "bolt://neo4j:7687",
                       "error": "connection refused"}
    fake.route("GET /health", 200, broken)

    async def go():
        app = make_app(fake)
        async with app.run_test() as pilot:
            await connect(pilot)
            await wait_for(pilot, lambda: len(app.query(BackendCard)) == 3)
            return {c.backend: c.healthy for c in app.query(BackendCard)}

    health = asyncio.run(go())

    assert health["vector"] is True
    assert health["graph"] is False


def test_dashboard_warns_that_a_missing_bucket_breaks_writes() -> None:
    """bucket_ready=false is the likeliest cause of a run of 404s."""
    fake = FakeGateway()
    payload = dict(HEALTH_OK)
    payload["object"] = dict(HEALTH_OK["object"], bucket_ready=False)
    fake.route("GET /health", 200, payload)

    async def go():
        app = make_app(fake)
        async with app.run_test() as pilot:
            await connect(pilot)
            await wait_for(pilot, lambda: len(app.query(BackendCard)) == 3)
            card = next(c for c in app.query(BackendCard) if c.backend == "object")
            return " ".join(str(w.content) for w in card.query(".card-warn"))

    text = asyncio.run(go())
    assert "bucket 不存在" in text


def test_an_offline_gateway_sets_the_connection_state_without_crashing() -> None:
    """The screen must stay usable when the gateway dies after login."""
    fake = FakeGateway()

    async def go():
        app = make_app(fake)
        async with app.run_test() as pilot:
            await connect(pilot)
            fake.healthz = (500, {})
            fake.route("GET /health", 502, error_body("upstream_error", "down"))
            await pilot.press("r")
            await wait_for(pilot, lambda: app.connection_state == "offline")
            return app.connection_state

    assert asyncio.run(go()) == "offline"


def test_refresh_reissues_the_health_request() -> None:
    fake = FakeGateway()

    async def go():
        app = make_app(fake)
        async with app.run_test() as pilot:
            await connect(pilot)
            before = sum(1 for m, p, _ in fake.calls if p == "/v1/health")
            await pilot.press("r")
            await wait_for(pilot, lambda: sum(
                1 for _, p, _ in fake.calls if p == "/v1/health") > before)
            after = sum(1 for m, p, _ in fake.calls if p == "/v1/health")
            return before, after

    before, after = asyncio.run(go())
    assert after > before
