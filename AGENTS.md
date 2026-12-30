# Repository Guidelines

## Project Overview

`rag_store` is the storage gateway between a RAG application and three backends:
**Milvus** (chunk vectors), **MinIO** (originals and artifacts) and **Neo4j**
(knowledge graph). The primary protocol is **REST/JSON** at `/v1`; the `/mcp/*`
mounts are a compatibility adapter for MCP-native clients and are off by default.

It is deployed as its own service (a container, not a Python wheel) and is
imported by nothing: a RAG application reaches it over HTTP through the gateway,
using only a token and a base URL. This repository therefore has no dependency on
any application package.

## Layout

```
rag_store/               Python package (import root)
  sdk/                 auth middleware, audit, schema validation, metrics, settings
  vector/              Milvus backend (read/write chunk vectors)
  object/              MinIO backend (objects, presigned transfers)
  graph/               Neo4j backend (entities, :DIRECTED edges, traversal)
  rest/                /v1 REST/JSON surface — the primary protocol
  gateway/             assembly, OAuth 2.1, users/grants/quotas, private CA, health
  tui/                 operator terminal (separate tool, not in the image)
docs/API.md            the contract an outside team codes against
docs/配置说明.md        configuration, data files, bind address and TLS
docs/权限说明.md        identities, resource grants, quotas, response filtering
docs/TUI功能说明.md     TUI operator manual (install, login, pages, remote use)
docs/rag-workbench接入方法.md  rag-workbench connecting to the three backends
docs/RAG-WORKBENCH-API-FEEDBACK.md  workbench feedback, verdicts and overreach log
docs/store_token.py     browser-free token fetch (stdlib; not in the image)
tests/                 in-process contract tests (no backends needed)
Dockerfile             two-stage build, non-root, /data volume (the release artifact)
pyproject.toml
.env.example           template; `.env` is git-ignored
```

The Chinese-named docs are the user-facing ones; `API.md` and `README.md` stay
maintained in step with the code. `README.md` is the entry point for "what can
this do" (capabilities, auth, permissions, deployment), `API.md` for exact
payloads.

## Commands

The repository has its own virtualenv in `.venv` (create with `uv venv --python
3.12`; there is no pip, install with
`uv pip install -e '.[test]' --python .venv/bin/python`). Run Python as
`.venv/bin/python`.

```bash
.venv/bin/python -m pytest tests/test_x.py       # one file (after a change)
.venv/bin/python -m pytest tests -q              # full suite (~25 s)
.venv/bin/python -m rag_store.gateway.main       # the gateway (or `rag-store`)
docker build -t rag-store .                      # the deployable artifact
```

Any Python 3.12 interpreter works from the repository root without installing,
because the package sits beside `pyproject.toml`.

## Architecture notes

**REST is primary; MCP is an adapter.** Every `/v1` handler and every MCP tool
calls the same store method (`VectorStore` / `ObjectStore` / `GraphStore`), never
each other, so the two surfaces cannot drift. `RAG_STORE_MCP_ENABLED` defaults to
false: the MCP mounts each start a Streamable HTTP session manager, which is
state a horizontally-replicated gateway does not want.

**One origin, one issuer.** All mounts and `/v1` sit behind a single bearer-token
check, so `/v1` is never more open than the MCP mounts.

**A non-loopback bind is opt-in and gated.** Loopback is always allowed. A public
bind needs `RAG_STORE_ALLOW_PUBLIC_BIND=true` *and* `auth_mode=oauth` *and* a
non-empty admin password; otherwise `build_app` raises `RuntimeError`. Do not
weaken it to "make it work on the LAN".

TLS is a separate choice with two supported answers: a TLS-terminating reverse
proxy (`RAG_STORE_TLS=off`), or the gateway's own private CA
(`RAG_STORE_TLS=auto`, certs under `data/pki/`). The gated-bind rule is the same
for both. `auto` exists because `mcp`'s issuer validation rejects plaintext HTTP
off loopback, so an OAuth deployment anywhere but localhost needs the gateway to
terminate TLS itself. `data/pki/ca.key` can sign any name — keep it 0600, out of
images and out of git.

**OAuth codes and pending requests are peek-then-consume.** `peek_pending` and
`peek_code` must not consume: the consent page re-renders on reload and PKCE is
verified before the code is spent, so only a successful exchange calls
`delete_code`.

**Presigning keeps large bytes off the gateway.** Objects up to
`RAG_STORE_MAX_INLINE_KB` travel inline as base64; anything larger switches to a
presigned PUT/GET URL (`/v1/objects/{key}/presign`), so a 2 MB file never crosses
the request body.

**The graph schema is LightRAG's.** Nodes are keyed by `entity_id` under the
workspace label (empty config means `base`), edges are `:DIRECTED` with
`description` / `keywords` / `weight` / `source_id`. Unknown properties are
carried through `extra` so a gateway write never drops a field the application
set. Cypher labels cannot be parameters, so the workspace label is
backtick-escaped by `_escape_label` and every value is bound.

**Settings are environment-only.** The SQLite endpoint-override lookup was
removed: a container must not depend on another application's database. The old
`MCP_*` names are gone; `Settings` reads `RAG_STORE_*` only.

**Settings are read once, at import.** `rag_store.sdk.settings` loads `.env` at
module import and `Settings` is a frozen dataclass, so tests monkeypatch a
whole settings object rather than individual attributes.

**The gateway's own state has one schema, two backends.** Audit, users, grants,
quotas and OAuth live behind `rag_store.sdk.database`: SQLite by default, or one
PostgreSQL schema when `RAG_STORE_DATABASE_URL` is set. The stores write SQLite
dialect; the PostgreSQL connection translates `?` to `%s` and the DDL rewrites
`AUTOINCREMENT`, so there is one copy of every statement. A new statement must
work on both: qualify a column in an `ON CONFLICT ... DO UPDATE` (PostgreSQL
calls it ambiguous otherwise), read `SELECT COUNT(*)` by an alias rather than by
position, and never rely on a bare `REAL` staying a double — SQLite's `REAL` is
an 8-byte double, PostgreSQL's is float4, and a Unix timestamp near 1.8e9 is
then rounded to 128-second granularity, which made a freshly issued device code
read as expired. The DDL translation maps `REAL` to `DOUBLE PRECISION`.
`DatabaseError` is the one exception type both backends raise.

**The audit trail holds identifiers, never the text.** Every REST request and
`tools/call` is written to `RAG_STORE_AUDIT_DATABASE` with its route/tool name
and outcome, never the object body or chunk text. In a container this file and
the OAuth store live on the `/data` volume — losing them loses every token.

## Configuration

`.env` (git-ignored) is the source of truth in a checkout; `.env.example` is the
template and must be updated whenever a knob is added. Groups: Milvus, MinIO,
Neo4j (`NEO4J_URI`/`USER`/`PASSWORD`/`DATABASE`, `KB_NEO4J_WORKSPACE`,
`NEO4J_BATCH_SIZE`), gateway (`RAG_STORE_*`: host/port, public URL, auth mode,
dev token, admin password, protocol toggles, TTLs and size limits), and data
paths (`RAG_STORE_AUDIT_DATABASE`, `RAG_STORE_HOME`).

A container gets every knob from its environment; nothing reads `.env` inside
the image. `RAG_STORE_GATEWAY_HOST` must be loopback unless
`RAG_STORE_ALLOW_PUBLIC_BIND=true`. `RAG_STORE_AUTH_MODE=dev` accepts
`RAG_STORE_DEV_TOKEN`; `oauth` runs authorization-code + PKCE gated by
`RAG_STORE_ADMIN_PASSWORD`, and an empty password refuses to issue tokens.

A RAG application that uses this service mirrors a few keys in its own `.env`
(`RAG_STORE_AUTH_MODE`, `RAG_STORE_DEV_TOKEN`, the host/port,
`RAG_STORE_MAX_INLINE_KB`); those must stay in sync with this file. The
workbench (`rag-workbench`, formerly `SimpleRAG`) already uses the same names.

## The workbench is a client, never a privileged one

`rag-workbench` sits outside the trust boundary and reaches the backends only
through the gateway, with a token and its grants. Any request that would widen
its authority is a security decision, not a feature, and is recorded rather than
implemented quietly:

- **Record every overreach in `docs/RAG-WORKBENCH-API-FEEDBACK.md`**: asking for
  `rag:admin` where `rag:read`/`rag:write` suffices, expecting an admin route to
  answer a read/write token, wanting direct Milvus/Neo4j access, wanting a
  gateway check relaxed or a limit removed, or reading/deleting a resource it
  holds no grant for.
- **Report it to the user in the reply** in the same turn, with what was asked,
  what granting it would expose, and the verdict. Do not pre-approve it.
- **Answer with the model, not a bypass.** A refused route is usually an
  identity question (`GET /v1/me`), a missing parameter (a documented one), or a
  real gap that belongs in the API — say which. `RAG_STORE_ALLOW_PUBLIC_BIND`,
  the grant checks and the inline-size ceiling are not negotiable to make a
  client work.

## Code style

- Python 3.12, type annotations, dataclasses for state.
- English for code comments, log messages and commit messages. User-facing
  documentation may be Chinese; `README.md` and `docs/API.md` are maintained.
- Package-absolute imports (`from rag_store.sdk import auth`); never import an
  application package such as `simplerag`.
- Use `logging`, not `print`.

## Testing

### Layout: one file per module, splits when a file outgrows one concern

- Tests live under `tests/`, mirroring the module under test: one file per
  module, named `test_<module>_<aspect>.py` when a module has more than one
  aspect worth isolating (e.g. `test_object_service.py`, `test_mcp_object.py`).
- A file that covers several unrelated concerns is split, not appended to. The
  split follows the sections the file already has (auth / vector / object /
  graph / audit), because a reader looking for "the graph tests" should not have
  to scan 1200 lines of vector tests to find them.
- Shared fixtures live in a `conftest.py` beside the files that use them, never
  imported from another test module by path.

### Running: only the tests the change can affect

After a code change, run the file(s) that cover the changed module, not the
whole suite:

```bash
.venv/bin/python -m pytest tests/test_vector_service.py -q      # one module
.venv/bin/python -m pytest tests/test_access_control.py -q      # one aspect
.venv/bin/python -m pytest tests -q -k "search or radius"       # one behaviour
```

The full suite (`.venv/bin/python -m pytest tests -q`, ~30 s) is for a change
that crosses modules, before a commit that will be pushed, or when the narrow
run passes but you suspect a wider interaction.

- A change to a shared piece — `rag_store/sdk/`, `rag_store/gateway/main.py`,
  the route wrapper, `settings` — is a cross-module change: run the whole suite.
- A change to one backend module runs that module's file plus the REST file,
  since the REST routes are what call it.

### What a test must do

- Contract tests with fakes: the Milvus / MinIO services and the Neo4j driver are
  stubbed, so the suite needs no live storage. PostgreSQL cases are skipped
  without `RAG_STORE_TEST_PG_URL`.
- `test_api_document_lists_every_route` keeps `docs/API.md` and the
  `/v1` route table in step — a route added to one without the other fails.
- Every test must assert an observable outcome and must be able to fail.

## Git

- Commit messages in English, conventional prefix (`feat:`, `fix:`, `refactor:`,
  `docs:`, `test:`, `chore:`).
- `.env` and everything it holds are **never** committed. `.venv/`, `data/`,
  `dist/`, `build/`, `*.sqlite3`, `*.log` and `__pycache__/` are git-ignored.
  `.dockerignore` keeps `.env` out of the image as well.
- Push only when asked.
