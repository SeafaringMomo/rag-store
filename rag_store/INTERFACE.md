# rag-store 网关接口文档 / Gateway Interface

面向**外部团队**：RAG 应用与三个后端实体（Milvus 向量、MinIO 对象、Neo4j
图谱）之间的网关。主协议是 **REST/JSON**，`/mcp/*` 是给 MCP 原生客户端的
兼容适配层。所有接口共享同一套存储实现、鉴权与审计，行为一致。

- 版本：`0.2.0`（响应体 `version` 字段与之一致）
- 基址：`RAG_STORE_PUBLIC_URL`，未设置时为
  `http://<RAG_STORE_GATEWAY_HOST>:<RAG_STORE_GATEWAY_PORT>`
- 机器可读描述：`GET /v1/openapi.json`（需 `rag:read`）

---

## 1. 该选哪种接口

| 你的情况 | 用 |
| --- | --- |
| RAG 应用、后端服务或任何程序化调用 | **REST：`/v1/...`**（默认且推荐） |
| 框架原生支持 MCP（Claude Desktop、MCP Inspector、官方 SDK） | MCP：`/mcp/vector`、`/mcp/object`、`/mcp/graph` |
| 你想先看有哪些字段 | `GET /v1/openapi.json` |

两者返回的数据模型相同，且都由同一批 `VectorStore` / `ObjectStore` /
`GraphStore` 方法实现，因此不存在"两个实现漂移"的问题。

**MCP 默认关闭**（`RAG_STORE_MCP_ENABLED=false`）：它会给网关引入会话状态，
而一个存储网关需要无状态、可水平复制。生产部署请用 REST。

---

## 2. 鉴权

所有接口（含 `/v1/openapi.json`）都需要 `Authorization: Bearer <token>`。

```
Authorization: Bearer <access_token>
```

**两种模式**（由部署方设置 `RAG_STORE_AUTH_MODE`）：

| 模式 | 适用 | 如何拿 token |
| --- | --- | --- |
| `dev` | 内网联调 | 直接用部署方给你的 `RAG_STORE_DEV_TOKEN`，拥有全部 scope |
| `oauth` | 生产 | 走 OAuth 2.1 授权码 + PKCE，见下节 |

### scope

| scope | 能做什么 |
| --- | --- |
| `rag:read` | 检索、列举、读取对象 |
| `rag:write` | 建集合、写/删片段、写/删对象 |
| `rag:admin` | 隐含以上全部 |

缺 scope 返回 `403 insufficient_scope`；token 缺失或无效返回 `401`。

### 错误响应

```json
{ "error": "insufficient_scope", "message": "this credential has no scopes; rag:read is required", "detail": null }
```

`401` 一定带 `WWW-Authenticate` 头，客户端据此定位授权服务器：

```
WWW-Authenticate: Bearer error="invalid_token", resource_metadata="https://<host>/.well-known/oauth-protected-resource/mcp/vector"
```

---

## 3. OAuth 2.1 接入流程

**发现**（不需要 token）：

```
GET /.well-known/oauth-authorization-server
GET /.well-known/oauth-protected-resource/mcp/vector
GET /.well-known/oauth-protected-resource/v1
```

**授权码 + PKCE（S256）**：

```
GET  /authorize?response_type=code&client_id=...&redirect_uri=...
     &code_challenge=...&code_challenge_method=S256&scope=rag:read+rag:write
```

浏览器打开后显示本地确认页，运维输入 `RAG_STORE_ADMIN_PASSWORD` 批准，
重定向回 `redirect_uri?code=...&state=...`。

```
POST /token
  grant_type=authorization_code
  code=<code>
  redirect_uri=<same as authorize>
  client_id=<id>
  code_verifier=<verifier>
```

响应：

```json
{ "access_token": "...", "token_type": "Bearer", "expires_in": 3600,
  "scope": "rag:read rag:write", "refresh_token": "..." }
```

**刷新**：`POST /token` + `grant_type=refresh_token`，旧 refresh token 立即失效（轮换）。

**撤销**：`POST /revoke`。

**动态注册被关闭**：client 由部署方预置。把 `client_id`、`redirect_uri`、
允许的 scope 提供给运维即可。

> 注意：`code` 是"先校验、后消费"。PKCE 校验失败或 redirect 不匹配时，
> code 仍可重试；只有成功换到 token 才作废。

---

## 4. REST 接口（`/v1`）

所有请求/响应均为 `application/json`。

### 4.1 健康检查

```
GET /v1/health          # rag:read
```

```json
{
  "status": "connected",
  "gateway": "rag-store",
  "version": "0.2.0",
  "auth_mode": "oauth",
  "rest_base": "https://rag-store.example.com/v1",
  "vector": { "status": "connected", "uri": "http://milvus:19530",
              "database": "default", "collections": ["docs"], "error": null },
  "object": { "status": "connected", "endpoint": "minio:9000",
              "bucket": "documents", "buckets": ["documents"], "error": null },
  "graph": { "status": "connected", "uri": "bolt://neo4j:7687",
             "database": "neo4j", "workspace": "base",
             "node_count": 120, "edge_count": 340, "error": null }
}
```

整体 `status` 只有在三个后端都连通时才是 `connected`；单个后端不可达时
仍返回 `200`，在对应字段里给出 `error`，运维据此定位是哪一个。

### 4.2 集合

| 方法 | 路径 | scope |
| --- | --- | --- |
| `GET` | `/v1/vector/collections` | `rag:read` |
| `POST` | `/v1/vector/collections` | `rag:write` |
| `GET` | `/v1/vector/collections/{collection}` | `rag:read` |

列举：

```json
{ "names": ["docs"], "database": "default" }
```

创建 / 校验（幂等；已存在则校验维度并补索引）：

```json
POST /v1/vector/collections
{ "collection": "docs", "dimension": 1024 }
```

```json
{ "collection": "docs", "created": true, "index_created": true,
  "loaded": true, "dimension": 1024 }
```

- 新建返回 `201`，已存在返回 `200`。
- 维度与已有集合不一致返回 `422`，**不会**改写已有集合。

描述：

```json
{ "name": "docs", "dimension": 1024, "row_count": 128, "loaded": true,
  "fields": ["id", "doc_id", "doc_name", "chunk_index", "content", "vector",
             "title", "url", "page", "metadata"] }
```

### 4.3 写入片段

```
PUT /v1/vector/collections/{collection}/documents/{document_id}/chunks      # rag:write
```

```json
{
  "collection": "docs",
  "chunks": ["第一段……", "第二段……"],
  "vectors": ["<base64 float32>", "<base64 float32>"],
  "title": "年度报告",
  "url": "minio://documents/reports/2025.pdf",
  "doc_name": "2025.pdf",
  "embedding_model": "bge-m3",
  "pages": [0, 1],
  "sections": ["概览", "3.2 吞吐量"],
  "replace": false
}
```

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `collection` | 是 | 必须与路径一致，否则 `422` |
| `chunks` | 是 | 片段文本，≥1 条 |
| `vectors` | 是 | 与 `chunks` **等长**；小端 float32，base64 |
| `pages` / `sections` | 否 | 逐段溯源，与 `chunks` 等长；长度不符返回 `422` |
| `page` / `section` | 否 | 文档级兜底，仅当没给逐段值时使用 |
| `title` | 否 | 文档标题；缺省用第一段所属章节 |
| `url` | 否 | 原件地址，供前端跳转 |
| `replace` | 否 | `true` 时同一文档多出的旧片段会被删除 |

响应：

```json
{ "collection": "docs", "document_id": "d1", "written": 2,
  "replace": false, "dimension": 1024 }
```

**向量编码**：little-endian `float32`，base64。例（Python）：

```python
import base64, numpy as np
blob = base64.b64encode(np.asarray(vec, dtype="<f4").tobytes()).decode()
```

**写入可见性**：搜索使用 Milvus `Strong` 一致性，写完立刻可被另一个
请求检索到。`replace=true` 会先 upsert、再删除多余的高位 `chunk_index`。

### 4.4 检索

```
POST /v1/vector/chunks/search      # rag:read
```

```json
{ "collection": "docs", "query_vector": "<base64 float32>",
  "top_k": 5, "filter": "doc_id == \"d1\"" }
```

```json
{
  "chunks": [{
    "chunk_id": "d1-0", "document_id": "d1",
    "content": "第一段……", "title": "年度报告",
    "url": "minio://documents/reports/2025.pdf",
    "page": 0, "chunk_index": 0, "score": 0.91,
    "metadata": { "doc_name": "2025.pdf", "section": "概览",
                  "chunk_index": 0, "embedding_model": "bge-m3",
                  "collection": "docs", "extra": {} }
  }],
  "total": 1,
  "query": { "collection": "docs", "top_k": 5, "filter": null }
}
```

- `top_k`：1–50，默认 5。
- `score`：余弦相似度（集合使用 `COSINE` 度量）。
- `page` / `section` 解析不到时为 `null`，不会报错。
- `filter` 是 Milvus 布尔表达式，**只允许**过滤，不承担鉴权职责。

### 4.4b 补写溯源（不重新向量化）

```
POST /v1/vector/collections/{collection}/chunks/backfill      # rag:write
```

为已存在的片段补 `title` / `url` / `page` / `section`，避免为了补元数据而
重新 embedding：

```json
{ "document_id": "d1",
  "items": [ { "chunk_id": "d1-0", "page": 3, "section": "概览" } ] }
```

```json
{ "collection": "docs", "requested": 1, "updated": 1 }
```

### 4.5 读回与删除片段

```
GET    /v1/vector/collections/{collection}/documents/{document_id}/chunks   # rag:read
DELETE /v1/vector/collections/{collection}/documents/{document_id}          # rag:write
```

读回：

```json
{ "collection": "docs", "document_id": "d1", "count": 2,
  "chunks": [ { "chunk_id": "d1-0", "chunk_index": 0, "page": 0,
                "metadata": { "section": "概览", ... }, ... } ] }
```

删除：

```json
{ "collection": "docs", "document_id": "d1", "deleted": true }
```

### 4.6 对象存储

| 方法 | 路径 | scope | 说明 |
| --- | --- | --- | --- |
| `GET` | `/v1/objects?prefix=&bucket=&limit=` | `rag:read` | 递归列举 |
| `DELETE` | `/v1/objects?prefix=&bucket=&limit=` | `rag:write` | 按前缀批量删除 |
| `POST` | `/v1/objects/buckets` | `rag:write` | 确保 bucket 存在（幂等） |
| `PUT` | `/v1/objects/{key}` | `rag:write` | base64 请求体 |
| `GET` | `/v1/objects/{key}?bucket=` | `rag:read` | base64 响应体 |
| `HEAD` | `/v1/objects/{key}?bucket=` | `rag:read` | 大小 / ETag / 类型（无响应体） |
| `DELETE` | `/v1/objects/{key}?bucket=` | `rag:write` | 删除单个对象 |
| `POST` | `/v1/objects/{key}/presign` | `rag:write` | 签发 GET / PUT 临时 URL |

`key` 可含 `/`。写入：

```json
PUT /v1/objects/documents/d1/a.md
{ "data": "<base64>", "content_type": "text/markdown" }
```

```json
{ "bucket": "documents", "key": "documents/d1/a.md", "size": 2048, "etag": "..." }
```

读取：

```json
{ "bucket": "documents", "key": "documents/d1/a.md", "size": 2048,
  "content_type": "text/markdown", "encoding": "base64",
  "data": "<base64>", "truncated": false }
```

**内联上限**：`GET` 只返回不超过 `RAG_STORE_MAX_INLINE_KB`（默认 1024）的对象；
超过时返回 `422`，改用 `/presign` 拿临时 URL 直连 MinIO，字节不经过网关。

签发临时 URL（`method` 为 `PUT` 时要求 `rag:write`）：

```json
POST /v1/objects/documents/d1/a.pdf/presign
{ "method": "GET", "expires_in": 900 }
```

```json
{ "bucket": "documents", "key": "documents/d1/a.pdf",
  "url": "http://minio:9000/...", "method": "GET", "expires_in": 900 }
```

`expires_in` 范围 60–604800 秒，缺省用 `RAG_STORE_PRESIGN_TTL`。

按前缀删除（转换产物清理；`limit` 上限 5000）：

```
DELETE /v1/objects?prefix=conversions/d1/&limit=1000
```

```json
{ "bucket": "documents", "removed": 3, "keys": ["conversions/d1/a.md", "..."] }
```

**key 规则**：必须匹配 `[A-Za-z0-9][A-Za-z0-9._/-]*`，且不允许 `.` / `..`
路径段（`422`）。

### 4.7 知识图谱（Neo4j）

图模型沿用 LightRAG 的 schema，网关不引入第二套：节点以 `entity_id` 为唯一
键、带 workspace 标签；关系类型固定为 `:DIRECTED`，属性为 `description` /
`keywords` / `weight` / `source_id`。节点和边上的其它属性原样保留在 `extra`，
读写不会丢字段。

| 方法 | 路径 | scope | 说明 |
| --- | --- | --- | --- |
| `GET` | `/v1/graph/health` | `rag:read` | 连通性与本 workspace 的节点/边计数 |
| `GET` | `/v1/graph/nodes?entity_type=&cursor=&limit=` | `rag:read` | 按 `entity_id` 排序分页 |
| `POST` | `/v1/graph/nodes` | `rag:write` | 批量 merge 节点 |
| `GET` | `/v1/graph/nodes/{entity_id}` | `rag:read` | 单个实体；不存在返回 `404` |
| `DELETE` | `/v1/graph/nodes/{entity_id}` | `rag:write` | 删除实体及其所有边 |
| `GET` | `/v1/graph/nodes/{entity_id}/neighbors` | `rag:read` | 邻接关系及方向 |
| `GET` | `/v1/graph/nodes/{entity_id}/subgraph` | `rag:read` | N 跳子图（节点 + 边） |
| `GET` | `/v1/graph/edges?cursor=&limit=` | `rag:read` | 边分页 |
| `POST` | `/v1/graph/edges` | `rag:write` | 批量 merge 关系 |
| `GET` | `/v1/graph/search?q=&limit=` | `rag:read` | `entity_id` / `description` 子串匹配 |

写入节点（幂等 merge；`extra` 里的自定义属性原样写入）：

```json
POST /v1/graph/nodes
{ "nodes": [
  { "entity_id": "阿里巴巴", "entity_type": "organization",
    "description": "中国电商与云计算公司", "source_id": "d1-0",
    "extra": { "confidence": 0.9 } }
] }
```

```json
{ "workspace": "base", "nodes_written": 1, "edges_written": 0 }
```

写入关系（两端必须已存在；不存在的一端不会凭空创建）：

```json
POST /v1/graph/edges
{ "edges": [ { "source": "阿里巴巴", "target": "杭州",
               "description": "总部位于", "keywords": "总部,所在地",
               "weight": 1.0, "source_id": "d1-0" } ] }
```

查询子图：

```json
{ "workspace": "base", "entity_id": "阿里巴巴", "depth": 1,
  "nodes": [ { "entity_id": "阿里巴巴", "labels": ["base"],
               "entity_type": "organization", "description": "...",
               "extra": {} } ],
  "edges": [ { "source": "阿里巴巴", "target": "杭州",
               "weight": 1.0, "description": "总部位于", "extra": {} } ],
  "truncated": false }
```

- `depth`：1–3，默认 1。受限是因为变长 Cypher 的展开量随深度快速增长。
- `limit`：列举默认 100，上限 1000；`subgraph` 默认 200、上限 1000。
- 分页用游标，不是 `offset`：`next_cursor` 非空时原样回传来取下一页。
- **workspace 隔离**：`RAG_STORE_NEO4J_WORKSPACE`（或 `KB_NEO4J_WORKSPACE`）
  决定节点标签，留空即 LightRAG 的默认 `"base"`。这个值**必须与查询端一致**，
  否则网关读写的是一张应用永远看不到的图。

---

## 5. MCP 接口（兼容适配层）

```
POST /mcp/vector        # 9 个工具
POST /mcp/object        # 10 个工具
POST /mcp/graph         # 11 个工具
```

**默认不启用**。设置 `RAG_STORE_MCP_ENABLED=true` 后才会挂载这三个入口；
关闭时这些路径返回 `404`，网关只提供 `/v1`，进程里也没有 Streamable HTTP
的会话管理器。它存在的意义是让 MCP 原生客户端能连，不是给 RAG 应用做
服务间调用。

传输：Streamable HTTP（MCP 2.3）。路径有无结尾 `/` 都可以（网关内部改写，
不会返回 307，因为 MCP 客户端不跟随重定向）。

### 5.1 工具清单

**vector**

| 工具 | scope | 必填参数 | 可选参数 |
| --- | --- | --- | --- |
| `health` | read | — | — |
| `collections_list` | read | — | — |
| `collection_describe` | read | `collection` | — |
| `chunks_search` | read | `collection`, `query_vector` | `top_k`, `encoding`, `filter` |
| `chunks_list` | read | `collection`, `document_id` | — |
| `collection_ensure` | write | `collection`, `dimension` | — |
| `chunks_upsert` | write | `collection`, `document_id`, `chunks`, `vectors` | `title`, `url`, `page`, `doc_name`, `embedding_model`, `section`, `pages`, `sections`, `encoding`, `replace` |
| `chunks_delete` | write | `collection`, `document_id` | — |
| `chunks_backfill_meta` | write | `collection`, `document_id`, `items` | — |

**object**

| 工具 | scope | 必填参数 | 可选参数 |
| --- | --- | --- | --- |
| `health` | read | — | — |
| `object_stat` | read | `key` | `bucket` |
| `object_get` | read | `key` | `bucket` |
| `object_list` | read | — | `prefix`, `bucket`, `limit` |
| `presign_get` | read | `key` | `bucket`, `expires_in` |
| `bucket_ensure` | write | — | `bucket` |
| `object_put` | write | `key`, `data` | `content_type`, `bucket`, `encoding` |
| `object_remove` | write | `key` | `bucket` |
| `object_remove_prefix` | write | `prefix` | `bucket`, `limit` |
| `presign_put` | write | `key` | `bucket`, `expires_in` |

**graph**

| 工具 | scope | 必填参数 | 可选参数 |
| --- | --- | --- | --- |
| `health` | read | — | — |
| `graph_node_get` | read | `entity_id` | — |
| `graph_nodes_list` | read | — | `entity_type`, `limit`, `cursor` |
| `graph_edges_list` | read | — | `limit`, `cursor` |
| `graph_neighbors` | read | `entity_id` | `limit` |
| `graph_subgraph` | read | `entity_id` | `depth`, `limit` |
| `graph_search` | read | `query` | `limit` |
| `graph_nodes_upsert` | write | `nodes` | — |
| `graph_edges_upsert` | write | `edges` | — |
| `graph_node_delete` | write | `entity_id` | — |
| `graph_edge_delete` | write | `source`, `target` | — |

完整的参数 JSON Schema 由 MCP 的 `tools/list` 返回；模型与 REST 的
`/v1/openapi.json` 是同一批 pydantic 定义。

### 5.2 MCP 错误语义

预期内的失败（参数不合法、集合不存在、上游不可用）以
`isError: true` 的**结果**返回，不是协议异常：

```json
{ "content": [ { "type": "text", "text": "collection does not exist" } ],
  "isError": true }
```

鉴权失败是协议错误，code `-32001`：

```json
{ "jsonrpc": "2.0", "id": 1,
  "error": { "code": -32001, "message": "Tool 'chunks_search' requires scope 'rag:read'; this credential has no scopes" } }
```

传输层缺 token 则是 HTTP `401`，请求根本到不了工具。

---

## 6. 与 MCP 的对应关系

每个 REST 路由都有对应的 MCP 工具（启用时），且调用同一个 store 方法：

| REST | MCP 工具 |
| --- | --- |
| `GET /v1/health` | 三个服务的 `health` 合并 |
| `GET /v1/vector/collections` | `collections_list` |
| `POST /v1/vector/collections` | `collection_ensure` |
| `GET /v1/vector/collections/{c}` | `collection_describe` |
| `POST /v1/vector/chunks/search` | `chunks_search` |
| `GET .../documents/{d}/chunks` | `chunks_list` |
| `PUT .../documents/{d}/chunks` | `chunks_upsert` |
| `DELETE .../documents/{d}` | `chunks_delete` |
| `POST .../collections/{c}/chunks/backfill` | `chunks_backfill_meta` |
| `GET /v1/objects` | `object_list` |
| `DELETE /v1/objects?prefix=` | `object_remove_prefix` |
| `POST /v1/objects/buckets` | `bucket_ensure` |
| `PUT /v1/objects/{key}` | `object_put` |
| `GET /v1/objects/{key}` | `object_get` |
| `HEAD /v1/objects/{key}` | `object_stat` |
| `DELETE /v1/objects/{key}` | `object_remove` |
| `POST /v1/objects/{key}/presign` | `presign_get` / `presign_put` |
| `GET /v1/graph/health` | `health`（graph 服务） |
| `GET /v1/graph/nodes` | `graph_nodes_list` |
| `POST /v1/graph/nodes` | `graph_nodes_upsert` |
| `GET /v1/graph/nodes/{id}` | `graph_node_get` |
| `DELETE /v1/graph/nodes/{id}` | `graph_node_delete` |
| `GET /v1/graph/nodes/{id}/neighbors` | `graph_neighbors` |
| `GET /v1/graph/nodes/{id}/subgraph` | `graph_subgraph` |
| `GET /v1/graph/edges` | `graph_edges_list` |
| `POST /v1/graph/edges` | `graph_edges_upsert` |
| `GET /v1/graph/search` | `graph_search` |

`graph_edge_delete` 与 `chunks_backfill_meta` 之外没有缺口：REST 是完整的，
MCP 是它的适配层。`tests/test_mcp_rest.py::test_interface_document_lists_every_route`
保证新增路由必须同步写进本文档。

---

## 7. 常见错误

| HTTP | `error` | 含义 | 处理 |
| --- | --- | --- | --- |
| 401 | `invalid_token` | 没有 token / token 无效或过期 | 重新授权；检查 `WWW-Authenticate` |
| 403 | `insufficient_scope` | token 缺少所需 scope | 申请对应 scope 的 token |
| 422 | `invalid_request` | 参数不合法（含向量长度不符、key 非法、维度不符） | 按 `message` 修正 |
| 502 | `upstream_error` | Milvus / MinIO 不可达或报错 | 重试；持续失败联系运维 |

所有响应都回带 `x-request-id`（若请求带了）。

---

## 8. 部署方需要提供的配置

| 变量 | 含义 |
| --- | --- |
| `RAG_STORE_PUBLIC_URL` | 对外基址，OAuth issuer 与 `/v1` 的 `rest_base` 都用它 |
| `RAG_STORE_AUTH_MODE` | `dev` / `oauth` |
| `RAG_STORE_DEV_TOKEN` | dev 模式下的 token |
| `RAG_STORE_ADMIN_PASSWORD` | oauth 模式确认页密码；留空则禁止签发 token |
| `RAG_STORE_REST_ENABLED` | 是否暴露 `/v1`（默认 `true`） |
| `RAG_STORE_MCP_ENABLED` | 是否挂载 `/mcp/*`（默认 `false`） |
| `RAG_STORE_ALLOW_PUBLIC_BIND` | 允许绑定非回环地址（默认 `false`）；开启时强制 `oauth` + 非空管理员密码 |
| `MILVUS_URI` / `MILVUS_TOKEN` / `MILVUS_DATABASE` | 向量库。注意库名会被归一化：非字母数字字符转成 `_`，`apptest-database` → `apptest_database` |
| `MINIO_ENDPOINT` / `MINIO_ACCESS_KEY` / `MINIO_SECRET_KEY` / `MINIO_BUCKET` | 对象库 |
| `NEO4J_URI` / `NEO4J_USER` / `NEO4J_PASSWORD` / `NEO4J_DATABASE` | 图库 |
| `KB_NEO4J_WORKSPACE` / `NEO4J_WORKSPACE` | 节点标签，必须与查询端一致；留空为 `base` |
| `NEO4J_BATCH_SIZE` | 批量写的事务大小（默认 1000） |
| `RAG_STORE_AUDIT_DATABASE` | 审计与 OAuth token 的 SQLite 路径；容器里应挂卷 |
| `RAG_STORE_HOME` | `.env` 与相对路径的根目录；容器里应显式设置 |

网关默认只绑回环地址。容器内绑定 `0.0.0.0` 需要
`RAG_STORE_ALLOW_PUBLIC_BIND=true`，且必须满足 `oauth` + 非空管理员密码，
并由前置 TLS 反向代理终结加密。
