# rag-store API Reference

`rag-store` 是 RAG 应用与存储后端之间的网关。它对外提供两个协议面：

| 协议 | 前缀 | 状态 | 适用 |
| --- | --- | --- | --- |
| **REST/JSON** | `/v1` | **主协议**，默认启用 | RAG 应用、后端服务、任何 HTTP 客户端 |
| MCP（Streamable HTTP） | `/mcp/*` | 兼容适配层，默认关闭 | Claude Desktop、MCP Inspector、官方 SDK |

两个协议面共享同一套后端实现、同一套鉴权、同一套审计，返回相同的数据模型。
本文档定义请求/响应契约；配置与部署见 [`配置说明.md`](配置说明.md)，权限
模型见 [`权限说明.md`](权限说明.md)。

- 版本：`0.2.0`（响应体 `version` 字段一致）
- 基址：`RAG_STORE_PUBLIC_URL`；未设置时为
  `http://<RAG_STORE_GATEWAY_HOST>:<RAG_STORE_GATEWAY_PORT>`
- 机器可读描述：`GET /v1/openapi.json`（需 `rag:read`）
- 后端实体：`vector`（Milvus）、`object`（MinIO）、`graph`（Neo4j）

---

## 1. 快速开始

```bash
BASE=https://10.63.59.6:8765               # 自带 TLS 的部署；回环调试用 http://127.0.0.1:8765
TOKEN=$RAG_STORE_DEV_TOKEN

# 连通性
curl -s --cacert data/pki/ca.crt -H "Authorization: Bearer $TOKEN" $BASE/v1/health | jq

# 写入两个实体和一条关系
curl -s -X POST $BASE/v1/graph/nodes -H "Authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -d '{"nodes":[{"entity_id":"A","entity_type":"org"},
                {"entity_id":"B","entity_type":"place"}]}'
curl -s -X POST $BASE/v1/graph/edges -H "Authorization: Bearer $TOKEN" \
  -H 'content-type: application/json' \
  -d '{"edges":[{"source":"A","target":"B","description":"located in","weight":1.0}]}'

# 检索
curl -s "$BASE/v1/graph/search?q=A" -H "Authorization: Bearer $TOKEN" | jq
```

---

## 2. 鉴权与权限

### 2.1 Bearer token

除 `GET /healthz` 与 `GET /metrics` 外，**所有接口**（含 `/v1/openapi.json`）都需要：

```
Authorization: Bearer <access_token>
```

### 2.2 两种模式（`RAG_STORE_AUTH_MODE`）

| 模式 | 适用 | 如何拿 token |
| --- | --- | --- |
| `dev` | 内网联调、测试、自举建号 | 直接使用 `RAG_STORE_DEV_TOKEN` |
| `oauth` | 生产 | OAuth 2.1 授权码 + PKCE，见第 3 节 |

`dev` 模式下该 token 视为部署 owner：拥有全部 scope，且所有库与桶免授权。
两种模式的身份与授权语义见 [`权限说明.md`](权限说明.md) 第 6.4、6.5 节。

### 2.3 scope

| scope | 能力 |
| --- | --- |
| `rag:read` | 检索、列举、读取对象与实体 |
| `rag:write` | 建集合、写/删片段、写/删对象、写/删实体与关系 |
| `rag:admin` | 隐含以上全部 |

缺 scope 返回 `403 insufficient_scope`；token 缺失或无效返回 `401`。
每个路由声明它需要的 scope（见第 5 节各表），由网关在进入 handler 前校验，
被拒绝的请求不会触碰任何后端。

scope 之外还有资源授权一层：`member` 必须对目标 database / bucket 显式授权，
`admin` 不受其约束。两层都通过才抵达后端；失败时的响应体与 `detail` 见
[`权限说明.md`](权限说明.md) 第 3 节。

### 2.4 错误响应

所有错误——**包括 `401`**——都是同一个结构，客户端只需一个解析分支：

```json
{
  "error": "insufficient_scope",
  "message": "this credential has rag:read; rag:write is required",
  "detail": null
}
```

`detail` 在可结构化时是对象（例如 `413` 会给出 `size` 与 `presign_endpoint`），
否则为 `null`。未知的 `/v1/*` 路径同样返回这个结构，不会退化成 `text/plain`。

`401` 一定带 `WWW-Authenticate`，客户端据此定位授权服务器：

```
WWW-Authenticate: Bearer error="invalid_token", resource_metadata="https://10.63.59.6/.well-known/oauth-protected-resource/v1"
```

| HTTP | `error` | 含义 |
| --- | --- | --- |
| `400` | `invalid_request` | 缺少必填参数，例如普通成员未指定 `?database=` / `?bucket=` |
| `401` | `invalid_token` | 无 token，或 token 无效/过期 |
| `403` | `insufficient_scope` | token 缺少所需 scope，或该账号对目标资源无授权 |
| `404` | `not_found` | 未知路径，或目标实体/对象/bucket/集合不存在 |
| `413` | `payload_too_large` | 对象超过内联上限，改用预签名 GET |
| `422` | `invalid_request` | 参数不合法（含向量维度不符、key 非法、长度不符） |
| `502` | `upstream_error` | 后端不可达或后端自身报错 |

`401` 的 `error` 沿用 OAuth 的 `invalid_token`（RFC 6750 的 `WWW-Authenticate`
已经这么写），其余字段与上表一致。

**对象读超限（`413`）**：`GET /v1/objects/{key}` 只内联到
`RAG_STORE_MAX_INLINE_KB`，超过就返回 `413`，并在 `detail` 里给出出路：

```json
{
  "error": "payload_too_large",
  "message": "object documents/d1/big.pdf is 2097152 bytes, above the 1048576-byte inline limit; ...",
  "detail": {"size": 2097152, "max_inline_bytes": 1048576,
             "presign_endpoint": "/v1/objects/documents/d1/big.pdf/presign"}
}
```

先 `POST` 该 `presign_endpoint` 取得 URL，再直接向 MinIO 取字节。

每个响应都回带请求侧传入的 `x-request-id`（没有则为空串），可用于对账审计。

---

## 3. OAuth 2.1 接入（`auth_mode=oauth`）

### 3.1 发现（免 token）

```
GET /.well-known/oauth-authorization-server
GET /.well-known/oauth-protected-resource/v1
GET /.well-known/oauth-protected-resource/mcp/vector   # 仅 MCP 开启时
```

### 3.2 授权码 + PKCE（S256）

```
GET /authorize?response_type=code&client_id=...&redirect_uri=...
    &code_challenge=...&code_challenge_method=S256&scope=rag:read+rag:write
```

浏览器打开后显示本地确认页，运维输入 `RAG_STORE_ADMIN_PASSWORD` 批准，重定向回
`redirect_uri?code=...&state=...`。

```
POST /token
  grant_type=authorization_code
  code=<code>
  redirect_uri=<与 authorize 相同>
  client_id=<id>
  code_verifier=<verifier>
```

```json
{ "access_token": "...", "token_type": "Bearer", "expires_in": 3600,
  "scope": "rag:read rag:write", "refresh_token": "..." }
```

- **刷新**：`POST /token` + `grant_type=refresh_token`，旧 refresh token 立即失效（轮换）。
- **撤销**：`POST /revoke`（RFC 7009），`token` + `client_id` 即可；公开客户端
  无需 `client_secret`。未知或不属于该 client 的 token 仍返回 `200`，
  `client_id` 未登记返回 `401 unauthorized_client`。
- **动态注册关闭**：client 由部署方预置，把 `client_id`、`redirect_uri`、允许的 scope 交给运维。

> `code` 是先校验、后消费：PKCE 或 redirect 校验失败时 code 仍可重试，
> 只有成功换到 token 才作废。

手工取得 token 的可执行示例见 [`store_token.py`](store_token.py)（同一套流程，
以脚本提交同意页表单）。无浏览器且需要长期运行的客户端应使用第 3.3 节的设备码
授权，不依赖同意页的表单结构。

### 3.3 设备码授权（无浏览器客户端，RFC 8628）

无图形界面的客户端（CI、服务器上的常驻服务）不必驱动同意页表单，改用设备码授权。
`/.well-known/oauth-authorization-server` 的 `grant_types_supported` 包含
`urn:ietf:params:oauth:grant-type:device_code`，并给出
`device_authorization_endpoint`。

**第一步，申请设备码**：

```
POST /device_authorization          # form-urlencoded
  client_id=<id>
  scope=rag:read rag:write          # 可省略；省略时取该客户端登记的全部 scope
```

```json
{ "device_code": "...", "user_code": "FP6W-CTCP",
  "verification_uri": "https://10.63.59.6:8765/device",
  "verification_uri_complete": "https://10.63.59.6:8765/device?user_code=FP6W-CTCP",
  "expires_in": 900, "interval": 5 }
```

- `client_id` 未登记返回 `401 invalid_client`；
- 请求的 scope 超出该客户端的登记范围返回 `400 invalid_scope`。

**第二步，运维批准**：在任意可访问网关的机器上打开 `verification_uri`
（`GET /device`），输入 `user_code`、账号与密码并批准（`POST /device`）。
`user_code` 不区分大小写，可带空格或省略连字符。

**第三步，轮询换取 token**：

```
POST /token                          # form-urlencoded
  grant_type=urn:ietf:params:oauth:grant-type:device_code
  device_code=<device_code>
  client_id=<id>
```

成功时响应与授权码流程相同（含 `refresh_token`）。未成功时按 RFC 8628 §3.5 返回
`400` 与下列之一：

| `error` | 含义 | 客户端动作 |
| --- | --- | --- |
| `authorization_pending` | 运维尚未批准 | 按 `interval` 秒后重试 |
| `slow_down` | 轮询快于 `interval` | 延长间隔后重试 |
| `access_denied` | 运维拒绝 | 停止 |
| `expired_token` | 设备码过期（默认 900 秒） | 重新申请 |
| `invalid_grant` | 设备码不存在或已被使用 | 停止 |

一个设备码只签发一次 token：批准后首次成功轮询即消费该码。token 的 subject 是
批准它的账号，权限模型与授权码流程一致。

### 3.4 `/authorize` 的错误码

按 RFC 6749 §4.1.2.1 区分原因，便于自动化脚本判断该改哪一侧：

| 情况 | 响应 |
| --- | --- |
| `client_id` 未登记 | `400 unauthorized_client` |
| `redirect_uri` 未在该客户端登记 | `400 invalid_request` |
| `redirect_uri` 指向已登记地址但其它参数不合法 | `400 invalid_request` |

错误体为 `{"error", "error_description", "state"}`；`state` 在请求带有时回显。

## 4. 通用约定

### 4.1 向量编码

向量统一为 **little-endian `float32`，base64**。比十进制 JSON 省约 1/3 体积，
且维度在服务端校验。

```python
import base64, numpy as np
blob = base64.b64encode(np.asarray(vec, dtype="<f4").tobytes()).decode()
```

### 4.2 分页

图接口用**游标**，不是 `offset`：

- 请求带 `limit`（有上限，见各接口）和可选的 `cursor`。
- 响应带 `truncated` 与 `next_cursor`；`next_cursor` 非空时原样回传取下一页。

游标是索引友好的边界（`entity_id > $after`），图增长时不会像 `SKIP n` 那样变慢。

### 4.3 命名规则

| 字段 | 规则 | 违反 |
| --- | --- | --- |
| `collection` | 字母或下划线开头，仅字母/数字/下划线，≤255 | `422` |
| `document_id` | 1–128 字符，字母/数字/`-`/`_` | `422` |
| `key`（对象） | 见下：允许任意 UTF-8，禁止控制字符、`..` 段、以 `/` 开头，≤1024 | `422` |
| `entity_id`（图） | 1–255 字符，不含控制字符或反引号；允许 Unicode | `422` |

**对象 key 遵循 S3 的规则，不是 ASCII 白名单。** 中文、空格、括号、`#`、`&`
等真实文件名都合法，`documents/d1/报告 (v2).pdf` 可以直接作为 key。被拒绝的只有：

- 空字符串，或**编码后超过 1024 字节**；
- 任一 `/` 分段**编码后超过 255 字节**（S3/MinIO 的硬限制）；
- 以 `/` 开头；
- 含 `.` 或 `..` 路径段（防路径穿越）；
- 含控制字符（`U+0000`–`U+001F`、`U+007F`）——它们在日志里不可见。

**两个上限都按 UTF-8 字节数算，不是字符数。** 一个 300 字的中文文件名是 900
字节，超了单段 255 字节的限制，会被拒。ASCII 名字大约等于字符数，中文名字
一个字符占 3 字节。

**REST 与 MCP 对百分号编码的处理不同**，客户端必须知道：

| 入口 | `报告.md` 应传什么 | 网关存什么 |
| --- | --- | --- |
| REST `PUT /v1/objects/{key}` | `%E6%8A%A5%E5%91%8A.md`（URL 编码） | `报告.md` |
| MCP `object_put` | `报告.md`（原样，**不要编码**） | `报告.md` |

REST 的路径参数由框架解码一次，所以**必须**按 URL 规则编码（`#`、空格、`%`
本身都不是路径里的合法裸字符）。MCP 的参数是 JSON 字符串，网关**原样使用**：
传 `%E6%8A%A5...` 进去，MinIO 里看到的就是字面量 `%E6%8A%A5...`。

下载时 `Content-Disposition` 由 REST 侧还原原始名字；MCP 侧没有这层还原。

### 4.4 幂等性

- `POST /v1/vector/collections`、`POST /v1/objects/buckets`：已存在则校验后返回（`200`）。
- 图节点/关系写入是 `MERGE`：重复提交同一 `entity_id` / `(source, target)` 只更新属性。
- 其余写操作按请求语义执行，不隐式去重。

---

## 5. REST 接口（`/v1`）

所有请求/响应为 `application/json`，对象二进制内容以 base64 内联或走预签名。

### 5.1 健康检查

```
GET /v1/health          # rag:read
```

```json
{
  "status": "connected",
  "gateway": "rag-store",
  "version": "0.2.0",
  "auth_mode": "oauth",
  "rest_base": "https://10.63.59.6:8765/v1",
  "vector": { "status": "connected", "uri": "http://10.63.59.6:19530",
              "database": "apptest_database", "collections": [], "error": null },
  "object": { "status": "connected", "endpoint": "10.63.59.6:9000",
              "bucket": "apptest-bucket", "bucket_ready": true,
              "buckets": ["apptest-bucket"], "error": null },
  "graph":  { "status": "connected", "uri": "bolt://10.63.59.6:7687",
              "database": "neo4j", "workspace": "base",
              "node_count": 2, "edge_count": 1,
              "workspaces": ["base", "lightrag"], "error": null }
}
```

`graph.node_count` 与 `graph.edge_count` 都是**本 workspace** 的计数（同一个标签），
与 `GET /v1/graph/nodes` / `edges` 的总数一致。早期版本里 `edge_count` 统计的是全库
`:DIRECTED` 关系，会在本 workspace 只有 1 条边时报出全库的约 293 条。`workspaces`
列出本库现有的全部标签，用于发现"写入端与网关的 workspace 不一致"。

整体 `status` 只有在三个后端都连通时才是 `connected`。单个后端不可达仍返回
`200`，在对应字段给出 `error`，运维据此定位是哪一个。`object.bucket_ready`
表示配置的 bucket 是否已存在。健康检查为只读，不会创建 bucket。

另有 `GET /healthz`（免鉴权，仅网关自身存活与配置）和 `GET /metrics`（Prometheus）。

### 5.2 向量：集合

| 方法 | 路径 | scope |
| --- | --- | --- |
| `GET` | `/v1/vector/collections` | `rag:read` |
| `POST` | `/v1/vector/collections` | `rag:write` |
| `GET` | `/v1/vector/collections/{collection}` | `rag:read` |
| `DELETE` | `/v1/vector/collections/{collection}` | `rag:write` |

列举：

```json
{ "names": ["docs"], "database": "default" }
```

`database` 是**本次实际查询的库**，由 `?database=` 决定（缺省为配置的默认库）。
普通成员应据此核对响应来自它被授权的那个库，而不是配置里的默认库。

创建 / 校验（幂等）——新建返回 `201`，已存在返回 `200`；维度不一致返回 `422`，
**不会**改写已有集合：

```json
POST /v1/vector/collections
{ "collection": "docs", "dimension": 1024 }
```

```json
{ "collection": "docs", "created": true, "index_created": true,
  "loaded": true, "dimension": 1024 }
```

集合的字段由服务固定（见上方 `fields`），不支持调用方自定义列。请求里带
`fields` 等未定义参数会被 `422` 拒绝，并在 `message` 中点名该字段，而不是
静默忽略——静默忽略会让调用方以为字段已写入。

描述：

```json
{ "name": "docs", "dimension": 1024, "row_count": 128, "loaded": true,
  "fields": ["id", "doc_id", "doc_name", "chunk_index", "content", "vector",
             "title", "url", "page", "metadata"] }
```

删除（**不可逆**，集合与其全部向量一起消失）：

```
DELETE /v1/vector/collections/{collection}   # rag:write
```

```json
{ "collection": "docs", "dropped": true }
```

集合不存在返回 `404 not_found`。删除是独立调用而不是 `collection_ensure` 的
一个标志：销毁不能藏在一个"创建"动词后面，一次手误的 `ensure` 不应能毁掉数据。

### 5.3 向量：写入片段

```
PUT /v1/vector/collections/{collection}/documents/{document_id}/chunks   # rag:write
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
| `vectors` | 是 | 与 `chunks` **等长** |
| `pages` / `sections` | 否 | 逐段溯源，与 `chunks` 等长；长度不符 `422` |
| `page` / `section` | 否 | 文档级兜底，仅在没给逐段值时使用 |
| `title` / `url` / `doc_name` | 否 | 文档级元数据 |
| `replace` | 否 | `true` 时删掉同一文档多出的旧片段 |

以上是全部可写字段。片段的列由服务固定，写入时不能附加自定义列（例如
`entity_name`）：这类字段会被 `422` 拒绝并在 `message` 中点名，而不是被静默
丢弃后仍返回 `200`。需要保存与片段无关的自定义数据时，写入对象存储中的 JSON
对象，不要放进向量集合。

```json
{ "collection": "docs", "document_id": "d1", "written": 2,
  "replace": false, "dimension": 1024 }
```

写入使用 `Strong` 一致性，写完立刻可被另一个请求检索到。`replace=true` 先 upsert、
再删除多余的高位 `chunk_index`。

### 5.4 向量：检索

```
POST /v1/vector/chunks/search      # rag:read
```

```json
{ "collection": "docs", "query_vector": "<base64 float32>",
  "top_k": 5, "filter": "doc_id == \"d1\"", "radius": 0.7 }
```

```json
{
  "chunks": [{
    "chunk_id": "d1-0", "document_id": "d1",
    "content": "第一段……", "title": "年度报告",
    "url": "minio://documents/reports/2025.pdf",
    "page": 0, "chunk_index": 0, "score": 0.91, "distance": 0.09,
    "metadata": { "doc_name": "2025.pdf", "section": "概览",
                  "chunk_index": 0, "embedding_model": "bge-m3",
                  "collection": "docs", "extra": {} }
  }],
  "total": 1,
  "query": { "collection": "docs", "top_k": 5, "filter": null, "radius": null }
}
```

- `top_k`：默认 5，上限是配置项 `RAG_STORE_MAX_TOP_K`（默认 200）。超限返回
  `422`，`message` 给出当前上限，例如 `top_k must be between 1 and 200`。
- `radius`：可选的余弦相似度下限（0–1），低于它的命中被丢弃；对应 Milvus 的
  `radius`/`range_filter` 区间检索。省略则不做区间过滤。
- `score` 为余弦相似度，越大越相似；`distance` 为其补数 `1 - score`，越小越
  接近，供按 LightRAG 约定比较的调用方使用。两者同时返回，语义方向各自固定。
- `chunks_list` 的读回不是相似度检索，其 `distance` 为 `null`。
- 请求里出现未定义参数（例如 `output_fields`）返回 `422` 并点名该字段。
- `query_vector` 的维度必须与集合创建时的维度一致；不一致返回 `422`，`message`
  给出两边的维度（例如 `query_vector has dimension 3; collection 'docs' was
  created with 4`）。这是调用方的错误，不是后端故障，因此不是 `502`。
- `page` / `section` 解析不到时为 `null`，不报错。
- `filter` 是 Milvus 布尔表达式，**只用于过滤，不承担鉴权**。

### 5.5 向量：读回、删除与补写溯源

| 方法 | 路径 | scope |
| --- | --- | --- |
| `GET` | `/v1/vector/collections/{collection}/documents/{document_id}/chunks` | `rag:read` |
| `DELETE` | `/v1/vector/collections/{collection}/documents/{document_id}` | `rag:write` |
| `POST` | `/v1/vector/collections/{collection}/chunks/backfill` | `rag:write` |

读回：

```json
{ "collection": "docs", "document_id": "d1", "count": 2,
  "chunks": [ { "chunk_id": "d1-0", "chunk_index": 0, "page": 0,
                "metadata": { "section": "概览", "...": "..." }, "...": "..." } ] }
```

删除：

```json
{ "collection": "docs", "document_id": "d1", "deleted": true }
```

补写溯源（不重新向量化）：

```json
POST /v1/vector/collections/docs/chunks/backfill
{ "document_id": "d1",
  "items": [ { "chunk_id": "d1-0", "page": 3, "section": "概览" } ] }
```

```json
{ "collection": "docs", "requested": 1, "updated": 1 }
```

### 5.6 对象存储

| 方法 | 路径 | scope | 说明 |
| --- | --- | --- | --- |
| `GET` | `/v1/objects?prefix=&bucket=&limit=` | `rag:read` | 递归列举（≤1000） |
| `DELETE` | `/v1/objects?prefix=&bucket=&limit=` | `rag:write` | 按前缀批量删除（≤5000） |
| `POST` | `/v1/objects/buckets` | `rag:write` | 确保 bucket 存在（幂等） |
| `PUT` | `/v1/objects/{key}?bucket=` | `rag:write` | base64 请求体写入 |
| `GET` | `/v1/objects/{key}?bucket=` | `rag:read` | base64 响应体读取 |
| `HEAD` | `/v1/objects/{key}?bucket=` | `rag:read` | 对象元数据写在响应头，无响应体 |
| `DELETE` | `/v1/objects/{key}?bucket=` | `rag:write` | 删除单个对象 |
| `POST` | `/v1/objects/{key}/presign?bucket=` | `rag:write` | 签发临时 GET/PUT URL |

`key` 可含 `/`，允许中文、空格等真实文件名（规则见 4.3）。**`?bucket=` 在包括
`PUT` 在内的每一个对象路由上都生效**；缺省用 `MINIO_BUCKET`，响应体里的
`bucket` 字段就是实际写入/读取的 bucket，可以据此核对。**写入不会创建 bucket**：
目标 bucket 不存在时返回 `404`，需先调用 `POST /v1/objects/buckets`（见下）。

写入：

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

不存在返回 `404 not_found`（不是 `502`：key 不存在是调用方的答案，不是后端故障）。

**内联上限**：`GET` 只返回不超过 `RAG_STORE_MAX_INLINE_KB`（默认 1024）的对象；
超过时返回 `413 payload_too_large`，`detail.presign_endpoint` 给出该对象对应的
presign 路径，改用 `/presign` 拿临时 URL 直连 MinIO，字节不经过网关。

**元数据（`HEAD`）**：`HEAD /v1/objects/{key}` 返回空 body，对象元数据在响应头：

```http
HTTP/1.1 200 OK
Content-Length: 2048
Content-Type: text/markdown
ETag: "3f8a1c..."
Last-Modified: Thu, 17 Dec 2026 08:40:00 GMT
X-Object-Bucket: documents
X-Object-Key: documents/d1/a.md
```

| 响应头 | 含义 |
| --- | --- |
| `Content-Length` | **对象字节数**，不是响应信封长度 |
| `Content-Type` | 对象写入时记录的类型 |
| `ETag` | MinIO 返回的 ETag（带引号） |
| `Last-Modified` | 对象最后修改时间（RFC 9110 格式） |
| `X-Object-Bucket` / `X-Object-Key` | 实际访问的 bucket 与 key，用于核对 `?bucket=` |

`HEAD` **不受内联上限约束**：它不读取对象内容，因此超过 `RAG_STORE_MAX_INLINE_KB`
的对象同样返回 `200` 与真实大小。对象不存在返回 `404 not_found`，错误体与其他
接口相同。需要读取内容时用 `GET`（受上限约束）或 `/presign`。

签发临时 URL：

```json
POST /v1/objects/documents/d1/a.pdf/presign
{ "method": "GET", "expires_in": 900 }
```

```json
{ "bucket": "documents", "key": "documents/d1/a.pdf",
  "url": "http://10.63.59.6:9000/...", "method": "GET", "expires_in": 900 }
```

`expires_in` 范围 60–604800 秒，缺省用 `RAG_STORE_PRESIGN_TTL`。

`url` 是可直接读取字节的凭据，**对普通成员默认不返回**：`member` 调用该接口
得到 200，但响应中没有 `url` 字段（`admin` 正常返回）。普通成员因此无法走预签名
直连，只能经 `GET /v1/objects/{key}` 读内联内容。要允许某个 member 直连，用
`field_policies` 表放开 `bucket` 资源的 `url` 字段，见
[`权限说明.md`](权限说明.md) 第 5.1 节。

对象列举的 `limit` 取值 1–1000，超界返回 `422 invalid_request`（与按前缀删除的
5000 上限不同）。

**写操作不会创建 bucket。** `PUT /v1/objects/{key}?bucket=` 与
`POST /v1/objects/{key}/presign`（`method=PUT`）都要求目标 bucket 已存在；
写一个不存在的 bucket（包括缺省 bucket 尚未创建时）返回 `404 not_found`，
消息里指出是哪个 bucket：

```json
{ "error": "not_found",
  "message": "bucket 'typo-bucket' does not exist; create it first (POST /v1/objects/buckets, or the bucket_ensure tool)",
  "detail": null }
```

这是有意的：写操作若自动建 bucket，一个手误的 `?bucket=` 就会静默建出一个新
bucket，对象散落在没人列举的地方。新建 bucket 只能显式调用 `bucket_ensure`。

确保 bucket（**唯一**能创建 bucket 的调用）：

```json
POST /v1/objects/buckets
{ "bucket": "documents" }
```

```json
{ "bucket": "documents", "created": false }
```

`bucket` 也可以放在查询串里（`POST /v1/objects/buckets?bucket=documents`），与
其它对象路由一致；body 与查询串同时给出且不一致时返回 `422`，不代为选择。

**没有删除 bucket 的路由。** `/v1/objects/buckets/<name>` 是 bucket 管理的保留
命名空间，`DELETE`/`PUT`/`GET` 落在它上面返回 `400 invalid_request` 并说明原因
——这几个路径**不会**被当成 key `buckets/<name>` 处理。要清空一个 bucket，按
前缀删：`DELETE /v1/objects?prefix=&bucket=`。

删除单个对象时 `removed` 反映**实际**结果：key 不存在返回 `200` 且
`{"removed": 0, "keys": []}`，不谎报 1。S3 的删除本身是幂等的，网关多查一次
stat 只为把答案说准。

按前缀删除（转换产物清理）：

```
DELETE /v1/objects?prefix=conversions/d1/&limit=1000
```

```json
{ "bucket": "documents", "removed": 3, "keys": ["conversions/d1/a.md", "..."] }
```

### 5.7 知识图谱（Neo4j）

图模型沿用 LightRAG 的 schema，网关不引入第二套：节点以 `entity_id` 为唯一键、
带 workspace 标签；关系类型固定为 `:DIRECTED`，属性为 `description` /
`keywords` / `weight` / `source_id`。节点和边上的其它属性原样保留在 `extra`，
读写不丢字段（包括不在上述清单中的属性，例如 `confidence`）。

边是**无向**的，与 LightRAG 的 `BaseGraphStorage` 一致：`A → B` 与 `B → A`
是同一条关系，重复写入只会更新属性而不会产生第二条。写入时给出的方向会记录
在该关系上，读取时按写入方向返回 `source` / `target`；不带方向的历史边按
规范顺序返回。因此删除边时给出任意一端即可。

| 方法 | 路径 | scope | 说明 |
| --- | --- | --- | --- |
| `GET` | `/v1/graph/health` | `rag:read` | 连通性、本 workspace 计数与可见 workspace 列表 |
| `GET` | `/v1/graph/nodes?entity_type=&cursor=&limit=&order=` | `rag:read` | 分页；`order=entity_id`（默认）或 `degree` |
| `POST` | `/v1/graph/nodes` | `rag:write` | 批量 merge 节点 |
| `GET` | `/v1/graph/node?entity_id=` | `rag:read` | 单个实体；不存在 `404` |
| `DELETE` | `/v1/graph/node?entity_id=` | `rag:write` | 删除实体及其所有边 |
| `GET` | `/v1/graph/node/neighbors?entity_id=` | `rag:read` | 邻接关系及方向 |
| `GET` | `/v1/graph/node/subgraph?entity_id=&depth=` | `rag:read` | N 跳子图 |
| `GET` | `/v1/graph/nodes/{entity_id}` | `rag:read` | 同上，路径写法（`entity_id` 不含 `/` 时） |
| `DELETE` | `/v1/graph/nodes/{entity_id}` | `rag:write` | 同上，路径写法 |
| `GET` | `/v1/graph/nodes/{entity_id}/neighbors` | `rag:read` | 同上，路径写法 |
| `GET` | `/v1/graph/nodes/{entity_id}/subgraph` | `rag:read` | 同上，路径写法 |
| `GET` | `/v1/graph/edges?cursor=&limit=` | `rag:read` | 关系分页 |
| `POST` | `/v1/graph/edges` | `rag:write` | 批量 merge 关系（无向） |
| `DELETE` | `/v1/graph/edges?source=&target=` | `rag:write` | 删除一条关系，任意一端命名均可 |
| `DELETE` | `/v1/graph/source/{source_id}?workspace=` | `rag:write` | 删除某文档贡献的全部实体及其边 |
| `GET` | `/v1/graph/search?q=&limit=` | `rag:read` | `entity_id` / `description` 子串匹配 |

**`entity_id` 含 `/` 时用查询参数写法。** LightRAG 的 `entity_id` 来自文档名，
可以含 `/`（例如 `Docs/Features.Md`）。路径写法里的 `%2F` 会被解码成路径分隔符，
于是 `/v1/graph/nodes/Docs/Features.Md` 变成一段更长的路径，匹配不到路由。这时用
`/v1/graph/node?entity_id=Docs%2FFeatures.Md`（查询串里的 `/` 原样传递）。
两种写法语义相同，路径写法在 id 不含 `/` 时更简洁。`entity_id` 为空时返回 `400`。

**`?workspace=` 与 `?database=` 并列。** 每个图接口都接受 `?workspace=`，缺省用网关
配置的 workspace（`NEO4J_WORKSPACE` / `KB_NEO4J_WORKSPACE`，留空为 `base`）。这是
让一个网关服务多个应用的图命名空间：客户端按自己的 workspace 读写，而不是依赖
网关进程的配置。workspace 是数据库内的标签，**不越过 database 级的资源授权**——
`?database=` 决定能打开哪个库，`?workspace=` 只在该库的标签之间选择。

**未知查询参数返回 `422` 并点名**，与请求体拒绝未定义字段一致：传了未实现的
参数（例如旧版本下拼错的 `order`）不会被静默忽略。

写入节点（幂等 merge）：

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

删除关系（两端用查询参数，因为 `entity_id` 可能包含 `/`，路径段无法无歧义地承载）：

```
DELETE /v1/graph/edges?source=杭州&target=阿里巴巴
```

```json
{ "workspace": "base", "removed": 1 }
```

删除某文档贡献的全部实体（按来源删除）：

```
DELETE /v1/graph/source/d1?workspace=base
```

```json
{ "workspace": "base", "source_id": "d1",
  "nodes_deleted": 12, "edges_deleted": 8 }
```

- 删除**所有** `source_id` 属性等于该值的节点，以及与它们相连的全部边（包括
  连向其它来源的边）。节点与边在一条 Cypher 语句内删除，不存在「节点已删、
  边还挂着」的中间状态。
- 匹配限定在本次 `?workspace=` 指定的标签内；不会经共享边删到其它 workspace。
- **空结果是 `200`，计数为零**，不是 `404`：该文档可能从未产出实体，也可能已经
  删过。删除因此可以安全重试。
- 这是删除文档时的推荐做法：`DELETE /v1/graph/node?entity_id=` 需要调用方先知道
  每个实体 id，而节点列表是分页的，扫描全图再逐个删可能中途截断却报告成功。
- `source_id` 允许 `/`（LightRAG 由文档名派生），路径段里的 `%2F` 会被解码后使用。
  长度上限 255，不允许控制字符与反引号。

读取单个实体：

```json
{ "entity_id": "阿里巴巴", "labels": ["base"],
  "entity_type": "organization", "description": "中国电商与云计算公司",
  "source_id": "d1-0", "file_path": "", "extra": { "confidence": 0.9 } }
```

邻接（方向由边计算，或为 `out` / `in` / `both`）：

```json
{ "workspace": "base", "entity_id": "阿里巴巴", "count": 1, "truncated": false,
  "neighbors": [ { "neighbor": "杭州", "direction": "out",
                   "edge": { "source": "阿里巴巴", "target": "杭州",
                             "description": "总部位于", "weight": 1.0,
                             "keywords": "总部,所在地", "source_id": "d1-0",
                             "extra": {} } } ] }
```

子图：

```json
{ "workspace": "base", "entity_id": "阿里巴巴", "depth": 1,
  "nodes": [ { "entity_id": "阿里巴巴", "...": "..." },
             { "entity_id": "杭州", "...": "..." } ],
  "edges": [ { "source": "阿里巴巴", "target": "杭州", "...": "..." } ],
  "truncated": false }
```

搜索（`entity_id` 或 `description` 的子串匹配，大小写不敏感）：

```
GET /v1/graph/search?q=Probe&limit=20      # rag:read
```

```json
{ "workspace": "base", "query": "Probe", "total": 2, "truncated": false,
  "hits": [ { "entity_id": "ProbeA", "score": 1.0,
              "entity_type": "t", "description": "d" },
            { "entity_id": "ProbeB", "score": 0.5,
              "entity_type": "t", "description": "contains Probe" } ] }
```

| 字段 | 语义 |
| --- | --- |
| `hits` | 命中列表。**不是** `entities`，字段名固定为 `hits` |
| `hits[].score` | 匹配等级，不是相似度：`entity_id` 命中为 `1.0`，仅 `description` 命中为 `0.5` |
| `hits[].entity_type` / `description` | 该实体的对应属性，缺失时为空字符串 |
| `total` | 本次返回的命中数，恒等于 `len(hits)` |
| `truncated` | 匹配数超过 `limit` 时为 `true`，此时 `hits` 只含前 `limit` 条 |
| `limit` | 默认 20，上限 100 |

该接口不提供分页：结果按 `entity_id` 升序返回，需要更精确的结果时收窄 `q`。
不支持按 `entity_type` 过滤；需要按类型筛选时用 `GET /v1/graph/nodes?entity_type=`。

- `depth`：1–3，默认 1（变长 Cypher 的展开量随深度快速增长）。
- `limit`：列举默认 100、上限 1000；`subgraph` 默认 200、上限 1000。
- 分页用游标：`next_cursor` 非空时原样回传；`order=degree` 例外，见下一节。
- `order=degree`：`GET /v1/graph/nodes?order=degree` 按本 workspace 内的连接数倒序，
  `entity_id` 作次序键。它**不返回游标**（度数不在 `entity_id` 索引里，按索引续页会
  静默漏行），`truncated` 表示是否还有更多；需要更多时提高 `limit`（上限 1000）或
  按 `entity_type` 收窄。
- **整图没有单独入口**：整图 = 翻页列举 `nodes` 与 `edges` 后由客户端组装。不提供
  无起点的 `subgraph`，因为其返回量随图规模无界增长，与本接口"每个列表都有 `limit`
  与 `truncated`"的约定冲突。
- **workspace 选择**：节点的 workspace 标签由 `?workspace=` 指定，缺省为网关配置的
  `NEO4J_WORKSPACE` / `KB_NEO4J_WORKSPACE`（留空即 LightRAG 的默认 `base`）。
  一个网关可服务多个应用的图命名空间；写入端与读取端的 `?workspace=` 必须一致，
  否则读到的是另一张图。`GET /v1/graph/health` 的 `workspaces` 列出本库现有的全部
  标签，看到空图时先比对它。
- **workspace 不越过 database 授权**：`?database=` 决定能打开哪个库，`?workspace=`
  只在该库的标签之间选择；标签不会成为绕过资源授权的入口。

### 5.8 自身身份（`rag:read`）

```
GET /v1/me      # rag:read
```

返回调用者的 subject、client_id、scope、角色和已授予的资源，供客户端自查
"为什么这个请求被拒绝"，而不需要 `rag:admin` 去列举全部用户：

```json
{ "subject": "workbench", "client_id": "workbench",
  "scopes": ["rag:read", "rag:write"], "role": "member", "enabled": true,
  "grants": [ { "resource": "milvus_database", "name": "apptest_database",
                "write": true },
              { "resource": "neo4j_database", "name": "neo4j", "write": true },
              { "resource": "bucket", "name": "documents", "write": true } ] }
```

- `role` 为 `admin` 或 `member`；`rag:admin` 的 token 不会改变 `role`，两者
  是独立的一层。
- `enabled=false` 表示账号已被停用或已删除：除本接口外，它的请求一律返回
  `403 insufficient_scope`（`detail.enabled` 为 `false`）。本接口仍可调用，
  否则客户端无从得知 `403` 的原因是账号被停用而不是缺授权。
- `grants` 是该 subject 的全部资源授权，按只读 / 读写区分；`admin` 不受其约束，
  该列表通常为空。
- 只返回调用者自己的授权，看不到其它账户。

该接口只要求 `rag:read`，任何持有该 scope 的凭据均可调用；客户端据此判断一次
`403` 是缺 scope、缺资源授权，还是账号已停用。

### 5.9 审计（`rag:admin`）

```
GET /v1/audit?limit=100&status=&tool=&server=&since=   # rag:admin
```

```json
{
  "count": 2,
  "entries": [
    { "id": 411, "created_at": "2026-12-11T07:13:09+00:00", "request_id": "",
      "server": "graph", "tool": "graph_nodes_list", "client_id": "dev",
      "subject": "dev", "scope": "rag:read rag:write rag:admin",
      "target": "", "status": "ok", "latency_ms": 53,
      "bytes_in": 0, "bytes_out": 0, "error": "" }
  ]
}
```

- **需要 `rag:admin`**，不是 `rag:read`：审计记录每个调用方的身份，比读取数据更敏感。
- 每条 REST 请求与每次 MCP `tools/call` 都会落一行。
- `status` 取值：`ok` / `denied` / `error` / `crash`。
- 过滤参数全部可选；`since` 用 ISO-8601 时间戳，`limit` 上限 1000。
- **不回传 `detail`**：它可能含调用方数据；审计记录的是"发生了什么"，不是重放请求体。
- **不记录内容**：从没有对象字节、chunk 文本或图谱描述进入这张表。
- 该表位于网关自身的数据库中：默认是 `RAG_STORE_AUDIT_DATABASE`（容器内为
  `/data/audit.sqlite3`），配置 `RAG_STORE_DATABASE_URL` 后为同一 PostgreSQL
  schema 中的 `audit_log` 表。见 [`配置说明.md`](配置说明.md) 第 3 节。

---

### 5.10 用户与授权（`rag:admin`）

权限模型（三层结构、资源类型、缺省资源、配额默认值与响应层控制）见
[`权限说明.md`](权限说明.md)。本节仅列出接口与请求/响应模型。

#### 用户

```
GET    /v1/users                      # 列出
POST   /v1/users                      # 创建/更新（同名即更新）
DELETE /v1/users/{subject}            # 删除（连同其授权与配额）
```

```json
POST /v1/users
{ "subject": "workbench", "role": "member", "password": "…", "enabled": true }
```

- `role`：`admin` 可访问一切且绕过授权检查；`member` 只能访问被显式授权的资源。
- `password` 仅在 `auth_mode=oauth` 时用于同意页登录；省略则保留原密码。
- `enabled: false` 停用账号：已签发的 token 立即失效（除 `/v1/me` 外一律
  `403`），且无法再登录取得新 token；`admin` 不豁免。
- 不能删除自己（`422`），避免管理员把自己锁在外面。

#### 授权

```
GET    /v1/users/{subject}/grants
PUT    /v1/users/{subject}/grants
DELETE /v1/users/{subject}/grants/{resource}?name=
```

```json
PUT /v1/users/workbench/grants
{ "resource": "milvus_database", "name": "db1", "write": false }
```

- `write: false` 只允许读；写操作需要 `write: true`。
- 授权按精确名字匹配，没有通配符。
- 未授权访问返回 `403 insufficient_scope`，`detail` 带 `resource` / `name` / `write`。

#### 配额

```
GET    /v1/users/{subject}/quota
PUT    /v1/users/{subject}/quota
DELETE /v1/users/{subject}/quota     # 回到默认
```

```json
PUT /v1/users/workbench/quota
{ "window_secs": 3600, "max_calls": 200 }
```

- 超出返回 `429 too_many_requests`，带 `Retry-After` 头与 `detail.reset_at`。
- `max_calls: 0` 表示不限制。
- 仅当网关 `RAG_STORE_RATE_LIMIT_ENABLED=true` 时计数；关闭时保存的配额不生效。
- 默认值与管理员豁免规则见 [`权限说明.md`](权限说明.md) 第 4 节。

#### 响应字段策略

字段隐藏与敏感词脱敏按角色生效，可能省略响应中的部分字段。策略与默认值见
[`权限说明.md`](权限说明.md) 第 5 节。

---

### 5.11 OAuth 客户端预置（`rag:admin`，仅 oauth）

动态注册保持关闭（开放注册等于让任何进程都能申请凭据）。管理员显式登记客户端：

```bash
# 登记：redirect_uris 必须预注册，scopes 即该客户端的权限上限
curl -X PUT $BASE/v1/oauth/clients -H "Authorization: Bearer $ADMIN" \
  -d '{"client_id":"workbench","client_name":"RAG 工作台",
       "redirect_uris":["https://10.63.59.6:8765/callback"],
       "scopes":["rag:read","rag:write"]}'

curl $BASE/v1/oauth/clients -H "Authorization: Bearer $ADMIN"
curl -X DELETE $BASE/v1/oauth/clients/workbench -H "Authorization: Bearer $ADMIN"
```

路由：`GET /v1/oauth/clients`、`PUT /v1/oauth/clients`、`DELETE /v1/oauth/clients/{client_id}`。

**首次部署用本地命令**：登记客户端需要 `rag:admin`，而取得 token 又需要先有
客户端。在运行网关的机器上直接写库，HTTP 上不开放该能力：

```bash
rag-store-seed-client --client-id workbench \
  --redirect-uri https://10.63.59.6:8765/callback \
  --scope rag:read --scope rag:write
```

与接口相同的 scope 校验；同时设置 `token_endpoint_auth_method=none`
（公开客户端 + PKCE）。

不在 `rag:read`/`rag:write`/`rag:admin` 内的 scope 返回 422。

`auth_mode=dev` 时这些路由返回 **409**：客户端只对 OAuth 模式有意义。

**scope 是上限，不是授予**。客户端持有 `rag:write` 只表示它可以请求写权限；
用户仍须在同意页登录，其角色与资源授权另行检查。

## 6. MCP 接口（兼容适配层）

```
POST /mcp/vector        # 9 个工具
POST /mcp/object        # 10 个工具
POST /mcp/graph         # 11 个工具
```

**默认不启用**。设置 `RAG_STORE_MCP_ENABLED=true` 后才挂载；关闭时这些路径
返回 `404`，进程里也没有 Streamable HTTP 会话管理器。它的用途是让 MCP 原生
客户端能连，不是给 RAG 应用做服务间调用。

传输：Streamable HTTP（MCP 2.3）。路径有无结尾 `/` 都可以（网关内部改写，不返回
307，因为 MCP 客户端不跟随重定向）。

### 6.1 工具清单

**vector**

| 工具 | scope | 必填 | 可选 |
| --- | --- | --- | --- |
| `health` | read | — | — |
| `collections_list` | read | — | — |
| `collection_describe` | read | `collection` | — |
| `chunks_search` | read | `collection`, `query_vector` | `top_k`, `encoding`, `filter` |
| `chunks_list` | read | `collection`, `document_id` | — |
| `collection_ensure` | write | `collection`, `dimension` | — |
| `collection_drop` | write | `collection` | —（**不可逆**） |
| `chunks_upsert` | write | `collection`, `document_id`, `chunks`, `vectors` | `title`, `url`, `page`, `doc_name`, `embedding_model`, `section`, `pages`, `sections`, `encoding`, `replace` |
| `chunks_delete` | write | `collection`, `document_id` | — |
| `chunks_backfill_meta` | write | `collection`, `document_id`, `items` | — |

**object**

| 工具 | scope | 必填 | 可选 |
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

| 工具 | scope | 必填 | 可选 |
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
| `graph_source_delete` | write | `source_id` | — |

参数 JSON Schema 由 `tools/list` 返回；模型与 `/v1/openapi.json` 是同一批
pydantic 定义。

### 6.2 对应关系

每个 REST 路由都有对应的 MCP 工具（启用时），并调用同一个 store 方法：

| REST | MCP 工具 |
| --- | --- |
| `GET /v1/health` | 三个服务的 `health` 合并 |
| `GET /v1/vector/collections` | `collections_list` |
| `POST /v1/vector/collections` | `collection_ensure` |
| `GET /v1/vector/collections/{c}` | `collection_describe` |
| `DELETE /v1/vector/collections/{c}` | `collection_drop` |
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
| `DELETE /v1/graph/edges` | `graph_edge_delete` |
| `DELETE /v1/graph/source/{source_id}` | `graph_source_delete` |

REST 是完整的，MCP 是它的适配层。`tests/test_rest_auth.py::
test_api_document_lists_every_route` 保证新增路由必须同步写进本文档。

### 6.3 MCP 错误语义

预期内的失败（参数不合法、集合不存在、上游不可用）以 `isError: true` 的**结果**
返回，不是协议异常：

```json
{ "content": [ { "type": "text", "text": "collection does not exist" } ],
  "isError": true }
```

鉴权失败是协议错误，code `-32001`：

```json
{ "jsonrpc": "2.0", "id": 1,
  "error": { "code": -32001, "message": "Tool 'chunks_search' requires scope 'rag:read'; this credential has no scopes" } }
```

传输层缺 token 则是 HTTP `401`，请求到不了工具。

---

## 7. 相关文档

| 主题 | 文档 |
| --- | --- |
| 配置项全表、`.env`、数据文件、绑定地址、TLS | [`配置说明.md`](配置说明.md) |
| 身份、资源授权、配额、字段隐藏与脱敏、已知限制 | [`权限说明.md`](权限说明.md) |
| 运维终端 | [`TUI功能说明.md`](TUI功能说明.md) |
| rag-workbench 接入 | [`rag-workbench接入方法.md`](rag-workbench接入方法.md) |
| 大对象上传、预签名与直连 MinIO | [`MinIO直连方案.md`](MinIO直连方案.md) |
| 项目结构、功能与使用方法 | [`../README.md`](../README.md) |
