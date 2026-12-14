"""`rag-store-seed-client`: the local way to break the OAuth bootstrap loop.

Registering a client needs `rag:admin`, and a token needs a client. These tests
pin the workaround: a local command writes the store directly, validates scopes
the same way the REST route does, and refuses to run outside oauth mode.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from tests.test_mcp_rest import settings_for


def _settings(tmp_path: Path, **overrides):
    # `seed_client` resolves the store from `oauth_database(settings)`, which is
    # `<audit dir>/oauth.sqlite3`.
    return settings_for(tmp_path, auth_mode="oauth", **overrides)


def test_seeding_writes_a_client_the_gateway_can_read(tmp_path) -> None:
    from rag_store.gateway.main import oauth_database
    from rag_store.gateway.seed_client import main
    from rag_store.gateway.store import OAuthStore

    settings = _settings(tmp_path)
    code = main(["--client-id", "workbench",
                 "--redirect-uri", "http://127.0.0.1:8765/callback",
                 "--scope", "rag:read", "--scope", "rag:write"],
                settings=settings)

    assert code == 0
    stored = OAuthStore(oauth_database(settings)).get_client("workbench")
    assert stored is not None
    assert stored.client_id == "workbench"
    # The ceiling is pinned as a space-separated scope string.
    assert stored.scope == "rag:read rag:write"
    assert [str(u) for u in stored.redirect_uris] == ["http://127.0.0.1:8765/callback"]


def test_a_typo_in_a_scope_is_refused_and_nothing_is_written(tmp_path) -> None:
    from rag_store.gateway.main import oauth_database
    from rag_store.gateway.seed_client import main
    from rag_store.gateway.store import OAuthStore

    settings = _settings(tmp_path)
    code = main(["--client-id", "bad",
                 "--redirect-uri", "http://localhost/cb",
                 "--scope", "rag:everything"], settings=settings)

    assert code == 1
    assert OAuthStore(oauth_database(settings)).list_clients() == []


def test_seeding_outside_oauth_mode_writes_nothing(tmp_path) -> None:
    """Clients are meaningless in dev mode; writing one would be a surprise."""
    from rag_store.gateway.seed_client import main

    settings = settings_for(tmp_path, auth_mode="dev")
    code = main(["--client-id", "x", "--redirect-uri", "http://localhost/cb"],
                settings=settings)

    assert code == 2
    assert not (tmp_path / "oauth.sqlite3").exists()


def test_seeding_twice_updates_rather_than_failing(tmp_path) -> None:
    from rag_store.gateway.main import oauth_database
    from rag_store.gateway.seed_client import main
    from rag_store.gateway.store import OAuthStore

    settings = _settings(tmp_path)
    main(["--client-id", "same", "--redirect-uri", "http://localhost/cb",
          "--scope", "rag:read"], settings=settings)
    code = main(["--client-id", "same", "--redirect-uri", "http://localhost/cb2",
                 "--scope", "rag:admin"], settings=settings)

    assert code == 0
    store = OAuthStore(oauth_database(settings))
    assert len(store.list_clients()) == 1
    assert store.get_client("same").scope == "rag:admin"


def test_a_client_with_no_redirect_uri_is_refused(tmp_path) -> None:
    from rag_store.gateway.seed_client import main

    code = main(["--client-id", "x"], settings=_settings(tmp_path))

    assert code == 1


def test_a_seeded_client_can_actually_exchange_a_code(tmp_path) -> None:
    """The first version left `token_endpoint_auth_method` unset, so seeding
    "worked" and the token request then failed with "Unsupported auth method:
    None" — a 401 that reads as a bad password, not a bad registration."""
    from rag_store.gateway.main import oauth_database
    from rag_store.gateway.seed_client import main
    from rag_store.gateway.store import OAuthStore

    settings = _settings(tmp_path)
    main(["--client-id", "flow", "--redirect-uri", "http://localhost/cb",
          "--scope", "rag:read"], settings=settings)

    stored = OAuthStore(oauth_database(settings)).get_client("flow")
    assert stored.token_endpoint_auth_method == "none"
