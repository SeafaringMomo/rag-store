# rag-store API Reference

`rag-store` 是 RAG 应用与存储后端之间的网关。它对外提供两个协议面：

| 协议 | 前缀 | 状态 | 适用 |
| --- | --- | --- | --- |
| **REST/JSON** | `/v1` | **主协议**，默认启用 | RAG 应用、后端服务、任何 HTTP 客户端 |
| MCP（Streamable HTTP） | `/mcp/*` | 兼容适配层，默认关闭 | Claude Desktop、MCP Inspector、官方 SDK |

两个协议面共享同一套后端实现、同一套鉴权、同一套审计，返回相同的数据模型。
本文档以 REST 为主，MCP 的差异单列在第 6 节。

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
| `dev` | 内网联调、测试、**自举建号** | 直接用部署方给的 `RAG_STORE_DEV_TOKEN`，拥有全部 scope **且是部署 owner**（对所有库/桶免授权） |
| `oauth` | 生产 | OAuth 2.1 授权码 + PKCE，见第 3 节 |

`dev` 模式下 `RAG_STORE_DEV_TOKEN` 的 subject 是 `dev`，网关把**整个 dev 模式
的调用者视为 owner**：`rag:read/write/admin` 全部可用，资源级授权（数据库/
桶）也全部放行，即使 `access.sqlite3` 里已有用户和授权表。这是刻意的——
`dev` 模式的存在意义就是"一个 token 打通"，也是创建第一个管理员/普通账号的
路径（见 §8 自举）。`oauth` 模式不经过这条分支，那里仍严格按角色与授权检查。

### 2.3 scope

| scope | 能力 |
| --- | --- |
| `rag:read` | 检索、列举、读取对象与实体 |
| `rag:write` | 建集合、写/删片段、写/删对象、写/删实体与关系 |
| `rag:admin` | 隐含以上全部 |

缺 scope 返回 `403 insufficient_scope`；token 缺失或无效返回 `401`。
每个路由声明它需要的 scope（见第 5 节各表），由网关在进入 handler 前校验，
被拒绝的请求不会触碰任何后端。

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
| `401` | `invalid_token` | 无 token，或 token 无效/过期 |
| `403` | `insufficient_scope` | token 缺少所需 scope |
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

先 `POST` 那个 `presign_endpoint` 拿到 URL，再直接向 MinIO 取字节。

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
- **撤销**：`POST /revoke`。
- **动态注册关闭**：client 由部署方预置，把 `client_id`、`redirect_uri`、允许的 scope 交给运维。

> `code` 是先校验、后消费：PKCE 或 redirect 校验失败时 code 仍可重试，
> 只有成功换到 token 才作废。

### 3.3 绑定地址与 TLS

网关承载 bearer token 和明文确认表单，因此：

- 默认只允许绑定回环地址。
- 容器需要绑 `0.0.0.0`，必须同时满足：`RAG_STORE_ALLOW_PUBLIC_BIND=true`、
  `RAG_STORE_AUTH_MODE=oauth`、`RAG_STORE_ADMIN_PASSWORD` 非空，否则拒绝启动。
TLS 有两种受支持的方式，选其一：

**A. 网关自带（`RAG_STORE_TLS=auto`）** —— 适合单机内网部署：

```bash
RAG_STORE_GATEWAY_HOST=0.0.0.0
RAG_STORE_ALLOW_PUBLIC_BIND=true
RAG_STORE_AUTH_MODE=oauth
RAG_STORE_TLS=auto
RAG_STORE_TLS_HOSTS=10.63.59.6           # 证书 SAN；不填则只用主机名与回环
RAG_STORE_PUBLIC_URL=https://10.63.59.6:8765
```

首次启动在 `data/pki/` 生成根证书与服务端证书。将根证书 `ca.crt` 分发到各
客户端，用于校验网关的服务端证书：

```bash
rag-store-pki ca-out --copy-to /tmp/rag-store-ca.crt
rag-store-pki status      # 查看 SAN 与到期日
rag-store-pki renew       # 到期前 30 天会告警，用这个续
```

客户端信任后 `https://10.63.59.6:8765` 直接可用。curl 测试：

```bash
curl --cacert data/pki/ca.crt https://10.63.59.6:8765/healthz
```

**B. 前置反向代理** —— 适合多实例或已有 nginx/caddy 的场景：网关绑回环，
`RAG_STORE_PUBLIC_URL` 填代理地址，`RAG_STORE_TLS=off`。

> `RAG_STORE_TLS=auto` 的证书含有 IP SAN（`IP Address:10.63.59.6`），
> 不是 DNS 名——这是自签证书最常见的失败点。
>
> **根私钥 `ca.key` 等同最高凭据**：它能签发任意名字的证书。保持 0600、
> 不进镜像、不进 git。丢了它就必须让所有客户端重新信任；泄露它则等于
> 你能伪造任意站点。
>
> 证书**不会**自动续期。到期当天所有客户端同时报 "connection is not
> private"，看起来像网络故障。`rag-store-pki status` 检查，`renew` 续期。
>
> 这不等于客户端认证：任何拿到 `ca.crt` 的人仍可连接，仍需通过同意页。

---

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
              "node_count": 2, "edge_count": 1792, "error": null }
}
```

整体 `status` 只有在三个后端都连通时才是 `connected`。单个后端不可达仍返回
`200`，在对应字段给出 `error`，运维据此定位是哪一个。`object.bucket_ready`
表示配置的 bucket 是否已存在——健康检查只读，不会替你创建它。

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

- `top_k`：1–50，默认 5；`score` 为余弦相似度。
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
| `HEAD` | `/v1/objects/{key}?bucket=` | `rag:read` | 大小 / ETag / 类型（无响应体） |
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
其它对象路由一致；body 和查询串同时给出且不一致时返回 `422`，不会替你挑一个。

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
读写不丢字段。

| 方法 | 路径 | scope | 说明 |
| --- | --- | --- | --- |
| `GET` | `/v1/graph/health` | `rag:read` | 连通性与本 workspace 计数 |
| `GET` | `/v1/graph/nodes?entity_type=&cursor=&limit=` | `rag:read` | 按 `entity_id` 排序分页 |
| `POST` | `/v1/graph/nodes` | `rag:write` | 批量 merge 节点 |
| `GET` | `/v1/graph/nodes/{entity_id}` | `rag:read` | 单个实体；不存在 `404` |
| `DELETE` | `/v1/graph/nodes/{entity_id}` | `rag:write` | 删除实体及其所有边 |
| `GET` | `/v1/graph/nodes/{entity_id}/neighbors` | `rag:read` | 邻接关系及方向 |
| `GET` | `/v1/graph/nodes/{entity_id}/subgraph` | `rag:read` | N 跳子图 |
| `GET` | `/v1/graph/edges?cursor=&limit=` | `rag:read` | 关系分页 |
| `POST` | `/v1/graph/edges` | `rag:write` | 批量 merge 关系 |
| `GET` | `/v1/graph/search?q=&limit=` | `rag:read` | `entity_id` / `description` 子串匹配 |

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

- `depth`：1–3，默认 1（变长 Cypher 的展开量随深度快速增长）。
- `limit`：列举默认 100、上限 1000；`subgraph` 默认 200、上限 1000。
- 分页用游标：`next_cursor` 非空时原样回传。
- **workspace 隔离**：`NEO4J_WORKSPACE` 或 `KB_NEO4J_WORKSPACE` 决定节点标签，
  留空即 LightRAG 的默认 `base`。**必须与查询端一致**，否则网关读写的是一张
  应用永远看不到的图。

### 5.8 审计（`rag:admin`）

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
- 该表位于 `RAG_STORE_AUDIT_DATABASE`（容器里是 `/data/audit.sqlite3`）。

---

### 5.9 用户与授权（`rag:admin`）

控制"哪个外部应用能访问哪个资源"。三层，互相独立：

| 层 | 作用 | 存储 |
| --- | --- | --- |
| 身份 | 谁在调用：`subject` + `role`（`admin` / `member`） | `users` 表 |
| 授权 | 能访问哪个 database / bucket，能否写 | `grants` 表 |
| 配额 | 一段时间内的调用次数 | `quotas` 表 |

**资源类型固定三种**，对应三个后端真实提供的隔离单元：

| `resource` | 对应 | 说明 |
| --- | --- | --- |
| `milvus_database` | Milvus 的 database | |
| `neo4j_database` | Neo4j 的 database | |
| `bucket` | MinIO 的 bucket | **MinIO 没有 database 层**，bucket 就是它的隔离单元 |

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
- **不能删除自己**：避免管理员把自己锁在外面（`422`）。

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
- 授权按**精确名字**匹配，没有通配符。
- 未授权访问返回 `403 insufficient_scope`，`detail` 里带 `resource` / `name` / `write`。

#### 调用时如何指定资源

| 后端 | 参数 | 缺省值 |
| --- | --- | --- |
| Milvus | `?database=` | `MILVUS_DATABASE`（或 `default`） |
| Neo4j | `?database=` | `NEO4J_DATABASE` |
| MinIO | `?bucket=` | `MINIO_BUCKET` |

**缺省值同样受检查。** 普通用户不传参数时会落到配置的默认库，如果没被授权就是 `403`——不会因为"忘了写参数"而访问到别处。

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
- **默认窗口 3600 秒、默认上限 200 次**；未显式配置时普通用户也受此限制。
- **管理员默认豁免**；为管理员显式设置配额后才生效。
- 实现是 SQLite 固定窗口，属**软限流**：窗口边界处最多可放过约 `2 × max_calls`，高并发下计数可能略超。这是有意的取舍，见 `rag_store/gateway/ratelimit.py`。

#### 字段隐藏与脱敏

第一层授权管"能不能访问"，这一层管"返回什么"。

- **字段隐藏**按角色生效，默认策略：

| 资源 | 普通用户看不到 |
| --- | --- |
| `bucket` | `etag`、`last_modified`、`presign.url` |
| `milvus_database` | `row_count` |
| `neo4j_database` | `description` |

  可用 `field_policies` 表覆盖。字段路径支持嵌套（`presign.url`）与列表（`edges[].description`）；规则按字段名递归匹配，不必为每层都写 `[]`。

- **`presign.url` 默认对普通用户隐藏**——它等于一个可直接读取字节的凭据。普通用户因此无法走预签名直连，只能通过 `GET /v1/objects/{key}` 读内联内容（受 `RAG_STORE_MAX_INLINE_KB` 限制）。

- **敏感词脱敏**基于 `redaction_terms` 表，替换为 `***`。作用于自由文本字段（`description`、`error`、`content`、`title` 等），**不作用于标识符**（`entity_id`、对象 `key`）——改写标识符会让数据无法定位。多个词重叠时优先匹配最长的。

**注意**：字段隐藏与脱敏是展示层控制，数据仍在库里。若外部应用能直连 MinIO/Milvus，这些规则不构成保护；它们只在经由网关访问时有效。

---

### 5.10 OAuth 客户端预置（`rag:admin`，仅 oauth）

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

**首次部署用本地命令**：登记客户端需要 `rag:admin`，而拿 token 又需要先有客户端。在跑网关的机器上直接写库，不在 HTTP 上开口子：

```bash
rag-store-seed-client --client-id workbench \
  --redirect-uri https://10.63.59.6:8765/callback \
  --scope rag:read --scope rag:write
```

同样的 scope 校验，且会设 `token_endpoint_auth_method=none`（公开客户端 + PKCE）。

不在 `rag:read`/`rag:write`/`rag:admin` 内的 scope 返回 422。

`auth_mode=dev` 时这些路由返回 **409**：客户端只对 OAuth 模式有意义。

**scope 是上限，不是授予**。客户端拿到 `rag:write` 只意味着它*可以请求*写权限；用户仍须在同意页登录，且其角色与资源授权另行检查。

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
| （无 REST 路由） | `graph_edge_delete` |

REST 是完整的，MCP 是它的适配层。`tests/test_mcp_rest.py::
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

## 7. 配置参考

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `RAG_STORE_GATEWAY_HOST` | `127.0.0.1` | 监听地址；非回环需 `ALLOW_PUBLIC_BIND` |
| `RAG_STORE_GATEWAY_PORT` | `8765` | 监听端口 |
| `RAG_STORE_PUBLIC_URL` | 空 | 对外基址，OAuth issuer 与 `rest_base` 都用它 |
| `RAG_STORE_AUTH_MODE` | `dev` | `dev` 或 `oauth` |
| `RAG_STORE_DEV_TOKEN` | `dev-token` | dev 模式静态 token |
| `RAG_STORE_DEV_SCOPES` | `rag:read,rag:write,rag:admin` | dev token 的 scope |
| `RAG_STORE_ADMIN_PASSWORD` | 空 | oauth 确认页密码；空则禁止签发 token |
| `RAG_STORE_ALLOW_PUBLIC_BIND` | `false` | 允许非回环绑定；要求 oauth + 密码 |
| `RAG_STORE_REST_ENABLED` | `true` | 是否暴露 `/v1` |
| `RAG_STORE_MCP_ENABLED` | `false` | 是否挂载 `/mcp/*` |
| `RAG_STORE_MAX_INLINE_KB` | `1024` | 对象内联上限 |
| `RAG_STORE_MAX_BODY_MB` | `8` | 请求体上限 |
| `RAG_STORE_PRESIGN_TTL` | `900` | 预签名默认有效期（秒） |
| `RAG_STORE_TOKEN_TTL` | `3600` | access token 有效期 |
| `RAG_STORE_REFRESH_TTL` | `2592000` | refresh token 有效期 |
| `RAG_STORE_SERVICE_VERSION` | `0.2.0` | 对外报告的版本 |
| `RAG_STORE_HOME` | 项目根 | `.env` 与相对路径的根；容器里为 `/data` |
| `RAG_STORE_AUDIT_DATABASE` | `data/audit.sqlite3` | 审计库；OAuth 库放在同目录 |
| `MILVUS_URI` / `MILVUS_TOKEN` / `MILVUS_DATABASE` | — | Milvus。库名会归一化：非字母数字转 `_` |
| `MILVUS_COLLECTION` | `tmp_documents` | 调用方未指定集合时的默认值 |
| `MINIO_ENDPOINT` / `MINIO_ACCESS_KEY` / `MINIO_SECRET_KEY` / `MINIO_BUCKET` | — | MinIO |
| `MINIO_SECURE` | `false` | MinIO 是否走 TLS |
| `NEO4J_URI` / `NEO4J_USER` / `NEO4J_PASSWORD` / `NEO4J_DATABASE` | — | Neo4j |
| `NEO4J_WORKSPACE` / `KB_NEO4J_WORKSPACE` | `base` | 节点标签，必须与查询端一致 |
| `NEO4J_BATCH_SIZE` | `1000` | 图批量写的事务大小 |
| `RAG_STORE_TLS` | `off` | `off` / `auto`（自带 CA）/ `manual`（自备证书） |
| `RAG_STORE_TLS_HOSTS` | — | 证书额外 SAN，逗号分隔（IP 或域名） |
| `RAG_STORE_TLS_DIRECTORY` | `data/pki` | `auto` 模式的证书目录 |
| `RAG_STORE_TLS_CERT` / `RAG_STORE_TLS_KEY` | — | `manual` 模式必填 |
| `RAG_STORE_RATE_LIMIT_ENABLED` | `false` | 启用按用户的配额限流 |

旧名 `MCP_*` 已不再读取；仍在使用它的部署会拿到上述默认值。

## 8. 权限模型的实现说明

### 数据在哪

`RAG_STORE_AUDIT_DATABASE` 同目录下的 `access.sqlite3`（容器里即 `/data`）。与审计库分开是因为两者的保留策略不同：审计可以定期清理，权限不能。

### 调用链

```
/v1 请求
  → _RestAuthMiddleware     认证：token → Caller(subject, scopes)
  → _route 包装器
      → _require(scope)     粗粒度：rag:read / write / admin
      → _check_rate()       配额（429）
      → _authorize()        资源级：这个 subject 能用这个 database/bucket 吗（403）
      → handler             调用 store，带 database/bucket 参数
      → _apply_presentation 字段隐藏 + 敏感词脱敏
      → _audit()            审计（含真实 bytes_in / bytes_out）
```

**顺序是有意的**：配额在授权之前，免得一次拒绝的越权请求也消耗配额；展示层在最后，因此错误响应同样受字段策略约束。

### 三个后端的边界

| 后端 | 隔离单元 | 实现 |
| --- | --- | --- |
| Milvus | database | `MilvusClient(db_name=...)`，按库缓存客户端 |
| Neo4j | database | `session(database=...)`，driver 池共享 |
| MinIO | **bucket** | 无 database 层；`bucket` 参数贯穿所有对象方法 |

### 管理员与普通用户

| | 管理员 | 普通用户 |
| --- | --- | --- |
| 资源访问 | 全部，无需授权 | 仅显式授权的 |
| 缺省资源 | 用配置默认值 | 同样落到默认值，但会检查授权 |
| 配额 | 默认豁免 | 默认 3600 秒 / 200 次 |
| 字段可见性 | 全部 | 按 `field_policies`（默认隐藏若干） |
| 敏感词 | 默认不脱敏 | 按 `redaction_terms` |

`role` 与 `scope` 是两回事：`role` 决定能访问哪些资源，`scope` 决定能进哪些路由。一个 `role=admin` 但只有 `rag:read` 的 token 进不了 `/v1/users`——这是有意的，便于给管理员发只读凭据。

### 已知限制

- **软限流**：SQLite 固定窗口，边界处最多可放过约 `2 × max_calls`。
- **展示层不是访问控制**：字段隐藏与脱敏只作用于经由网关的响应；能直连 MinIO/Milvus 的应用不受约束。
- **`presign.url` 对普通用户隐藏**，因此普通用户无法直连大文件，只能读内联（受 `MAX_INLINE_KB` 限制）。
- **无资源级审计细分**：审计记录 `tool` 与 `target`，不记录被访问的 database —— 加 `database` 列需要迁移。
- **`neighbors` / `subgraph` 存在跨 workspace 泄漏**：目标节点未加标签约束，当前以 database 级权限为边界，尚未修复。
- **TLS 不等于客户端认证**：持有 `ca.crt` 的任何人均可连接，仍需通过同意页；双向证书（mTLS）未实现。

### OAuth 模式下的身份

`auth_mode=oauth` 时，同意页（`/authorize/consent`）认证的是**用户账号**，不是管理员密码：

- 有用户时：页面问用户名 + 密码，token 的 `subject` 就是该账号，`role` 由 `users` 表决定。
- 无用户时：回退到管理员密码，`subject` 为 `operator`。这是自举路径——第一个 token 不可能要求先有 token 才能创建用户。

登录失败时页面**重新渲染**而不是重定向：待处理的授权请求仍然有效，不用从头再来。

"用户不存在"与"密码错误"返回**同一条消息**，否则同意页会变成用户名枚举工具。

**自举顺序**：

1. 临时把网关切到 `dev` 模式（`RAG_STORE_AUTH_MODE=dev`，绑回环），用
   `RAG_STORE_DEV_TOKEN` 调 `POST /v1/users` 建第一个管理员，再切回 `oauth`。
   `dev` 模式下这个 token 是部署 owner：`/v1/users` 可写，向量/对象/图谱
   全部可读，不需要任何 grant。
   - `RAG_STORE_DEV_TOKEN` 本身**不要求**临时关掉 `0.0.0.0` 之外的其他配置，
     但 **`dev` + 非回环绑定会被安全门拒绝启动**，所以这一步必须把
     `RAG_STORE_GATEWAY_HOST` 设成 `127.0.0.1`（建完号再改回 `0.0.0.0`）。
   - `store_token.py` 与 TUI 的 `/authorize`、`/token` 在 `dev` 模式不注册，
     建号完成后必须先切回 `oauth` 才能取 token。
2. 之后 OAuth 同意页用该账号登录，token 带上正确的 `subject` 与角色
3. 管理员在 TUI 用户页管理其余账号

> `dev` 模式也可以直接建普通账号并加授权（`POST /v1/users` 设
> `role: "member"`，`PUT /v1/users/{subject}/grants` 加库/桶），这样切回
> `oauth` 后工作台账号已经就绪，不必先有管理员 token 才能配权限。

> 只有账号角色还不够：token 的 `scope` 上限由 OAuth 客户端登记时决定。
> `workbench` 只登记了 `rag:read`/`rag:write`，所以即便用管理员账号登录，
> 拿到的 token 也进不了 `/v1/users` 与 `/v1/audit`。需要时补登记该 scope
> （`rag-store-seed-client` 全量覆盖参数）或换一个客户端。

