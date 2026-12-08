# Repository Guidelines

## Project Overview

`rag_mcp` is the storage layer for a RAG application: it exposes **Milvus**
(chunk vectors) and **MinIO** (originals and artifacts) as MCP tools, plus a
`/v1` REST/JSON surface for callers that do not speak MCP. One process runs both
services, the gateway that fronts them, and the OAuth 2.1 authorization server.

It is deployed as its own service and is imported by nothing: a RAG application
reaches it over HTTP through the gateway, using only a token and a base URL.
This repository therefore has no dependency on any application package.

## Layout

```
rag_mcp/               Python package (import root)
  sdk/                 auth middleware, audit, schema validation, metrics, settings
  vector/              Milvus service (read/write chunk vectors)
  object/              MinIO service (objects, presigned transfers)
  gateway/             MCP router + OAuth 2.1 authorization server, consent page
  rest/                /v1 REST/JSON surface
  INTERFACE.md         the contract an outside team codes against
tests/                 in-process contract tests (no Milvus / MinIO needed)
scripts/               wheel build
pyproject.toml
.env.example           template; `.env` is git-ignored
```

## Commands

The repository has its own virtualenv in `.venv` (create with `uv venv --python
3.12`; there is no pip, install with
`uv pip install -e '.[test]' --python .venv/bin/python`). Run Python as
`.venv/bin/python`.

```bash
.venv/bin/python -m pytest tests -q              # full suite (~13 s)
.venv/bin/python -m pytest tests/test_x.py       # one file
.venv/bin/python -m rag_mcp.gateway.main         # the gateway (or `mcp-gateway`)
scripts/build_rag_mcp_wheel.sh                   # dist/rag_mcp-0.1.0-py3-none-any.whl
```

Any Python 3.12 interpreter works from the repository root without installing,
because the package sits beside `pyproject.toml`.

## Architecture notes

**One process, two mounts, one issuer.** `/mcp/vector` and `/mcp/object` are
separate Starlette apps behind a single origin; a single bearer token reaches
both. The `/v1` REST routes live on the gateway app itself and authenticate with
the same middleware, so `/v1` is never more open than the MCP mounts.

**The gateway must bind loopback.** It serves bearer tokens and an unencrypted
consent form, so `build_app` refuses a non-loopback `MCP_GATEWAY_HOST` (raises
`RuntimeError`). Remote access means a TLS-terminating reverse proxy in front,
with `MCP_PUBLIC_URL` set to the proxy's address. Do not weaken this guard to
"make it work on the LAN".

**OAuth codes and pending requests are peek-then-consume.** `peek_pending` and
`peek_code` must not consume: the consent page re-renders on reload and PKCE is
verified before the code is spent, so only a successful exchange calls
`delete_code`.

**Presigning keeps large bytes off JSON-RPC.** Objects up to `MCP_MAX_INLINE_KB`
travel inline as base64; anything larger switches to presigned PUT/GET, so a
2 MB file never crosses the tool call body.

**Settings are read once, at import.** `rag_mcp.sdk.settings` loads `.env` at
module import and `McpSettings` is a frozen dataclass, so tests monkeypatch a
whole settings object rather than individual attributes.

**The audit trail lives in SQLite, never the text.** Every `tools/call` is
written to `MCP_AUDIT_DATABASE` with its tool name and outcome, never the object
body or chunk text.

## Configuration

`.env` (git-ignored) is the source of truth; `.env.example` is the template and
must be updated whenever a knob is added. Groups: Milvus, MinIO, gateway
(`MCP_GATEWAY_HOST`/`PORT`, `MCP_PUBLIC_URL`, `MCP_AUTH_MODE`, `MCP_DEV_TOKEN`,
`MCP_ADMIN_PASSWORD`, TTLs and size limits), and data paths
(`USAGE_DATABASE`, `MCP_AUDIT_DATABASE`).

`MCP_GATEWAY_HOST` must be loopback. `MCP_AUTH_MODE=dev` accepts
`MCP_DEV_TOKEN`; `oauth` runs authorization-code + PKCE gated by
`MCP_ADMIN_PASSWORD`, and an empty password refuses to issue tokens.

A RAG application that uses this service mirrors a few keys in its own `.env`
(`MCP_AUTH_MODE`, `MCP_DEV_TOKEN`, the host/port, `MCP_MAX_INLINE_KB`); those
must stay in sync with this file.

## Code style

- Python 3.12, type annotations, dataclasses for state.
- English for code comments, log messages and commit messages. User-facing
  documentation may be Chinese; `README.md` and `INTERFACE.md` are maintained.
- Package-absolute imports (`from rag_mcp.sdk import auth`); never import an
  application package such as `simplerag`.
- Use `logging`, not `print`.

## Testing

- Tests live under `tests/`, mirroring the module under test. Add a regression
  pin for every bug fix.
- Contract tests with fakes: the Milvus / MinIO services are stubbed, so the
  suite needs no live storage.
- `test_interface_document_lists_every_route` keeps `INTERFACE.md` and the
  `/v1` route table in step — a route added to one without the other fails.
- Every test must assert an observable outcome and must be able to fail.

## Git

- Commit messages in English, conventional prefix (`feat:`, `fix:`, `refactor:`,
  `docs:`, `test:`, `chore:`).
- `.env` and everything it holds are **never** committed. `.venv/`, `data/`,
  `dist/`, `build/`, `*.sqlite3`, `*.log` and `__pycache__/` are git-ignored.
- Push only when asked.
