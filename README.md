# rag-store

数据库与 RAG 应用之间的存储网关。对外提供 REST/JSON 接口（主协议，前缀
`/v1`），后端为 Milvus（chunk 向量）、MinIO（原件与产物）、Neo4j（知识
图谱）。单个进程组装三个后端、鉴权、审计与 `/v1` 接口；`/mcp/*` 为 MCP
原生客户端提供兼容适配层，默认关闭。

以容器方式部署，不发布 Python wheel，不与任何具体 RAG 应用耦合。

## 1. 仓库结构

```
rag_store/                 该仓库根目录
  rag_store/               Python 包
    sdk/                   鉴权、审计、配置、Schema 校验、metrics
    vector/                Milvus 后端（chunk 读写与检索）
    object/                MinIO 后端（对象、列举、预签名）
    graph/                 Neo4j 后端（实体、:DIRECTED 关系、遍历）
    rest/                  /v1 REST 表面（主协议）
    gateway/               组装、OAuth 2.1、用户权限、TLS、health、可选 MCP 挂载
    tui/                   运维终端（独立工具，不在镜像内）
  docs/API.md              对外接口契约（REST 为主，MCP 差异单列）
  docs/TUI功能说明.md       运维终端的操作手册
  docs/rag-workbench接入方法.md  rag-workbench 接入 Milvus / MinIO / Neo4j
  tests/                   进程内契约测试（不需要 Milvus / MinIO / Neo4j）
  Dockerfile               两阶段构建，非 root，/data 卷
  pyproject.toml
  .env.example             配置模板；`.env` 已被 git 忽略
```

## 2. 架构定位

RAG 应用不 import 本包，只通过 HTTP 访问网关。三种协议面共享同一套后端实现：

```
RAG 应用 ──HTTP/JSON──> /v1  ──┐
                                ├── VectorStore ── Milvus
MCP 客户端 ──JSON-RPC──> /mcp/* ─┤   ObjectStore ── MinIO
                                └── GraphStore  ── Neo4j
```

MCP 仅为适配层：工具与 REST 调用同一个 store 方法，两条路径不会产生差异。
MCP 默认关闭（`RAG_STORE_MCP_ENABLED=false`），原因是其 Streamable HTTP
会引入会话状态，而网关需要无状态、可水平复制。

## 3. 存储能力

### 3.1 向量（Milvus）

| 能力 | 说明 |
| --- | --- |
| 集合管理 | 创建、列举、查询、删除 |
| 片段写入 | 按 `document_id` 整篇替换，或写入指定片段 |
| 片段读取 | 按文档取回全部片段 |
| 片段删除 | 按文档删除 |
| 相似检索 | 向量 top-k，支持元数据过滤 |
| 回填 | 为已存在的 chunk 补写元数据（`title`/`url`/`page`/`section`） |

向量编码统一为 little-endian float32 + base64，较十进制 JSON 节省约三分之
一体积。`database` 为隔离单元，可按库指定，见第 6 节。

### 3.2 对象（MinIO）

| 能力 | 说明 |
| --- | --- |
| 桶管理 | 创建、列举 |
| 对象上传 | 内联 base64 或预签名直传 |
| 对象读取 | 内联返回或预签名直连 |
| 存在性检查 | `HEAD` |
| 删除 | 单个删除、按前缀批量删除（返回实际删除数） |
| 列举 | 按前缀分页 |

大文件不经过网关：不超过 `RAG_STORE_MAX_INLINE_KB` 的对象以内联方式传输，
超过时切换为预签名 PUT/GET，字节直接在客户端与 MinIO 之间流动。

### 3.3 图谱（Neo4j）

| 能力 | 说明 |
| --- | --- |
| 节点写入 | 按 `entity_id` 合并，未知属性经 `extra` 透传 |
| 节点读取 | 单个、列表 |
| 邻居 | 一跳邻居 |
| 子图 | 指定深度的子图 |
| 边读写 | `:DIRECTED`，带 `description`/`keywords`/`weight`/`source_id` |
| 搜索 | 按实体名，支持中文 |
| 健康 | 连通性检查 |

图 schema 沿用 LightRAG 约定。节点标签由 `KB_NEO4J_WORKSPACE` 决定，留空为
`base`。`database` 为隔离单元。

## 4. 认证

两种模式，由 `RAG_STORE_AUTH_MODE` 选择。取值非法时拒绝启动，不会静默降级
至 `dev`。

### 4.1 dev：静态 token

`RAG_STORE_DEV_TOKEN` 直接作为 bearer token，拥有全部 scope，且在 `dev`
模式下视为部署 owner：所有数据库与桶免授权。该模式用于本机开发与首次自举
建号，不适用于暴露在网络接口上的部署——静态 token 无法轮换，且会写入日志。

### 4.2 oauth：授权码 + PKCE

标准 OAuth 2.1 流程，客户端预先登记，用户登录同意页授权。

```
管理员登记客户端（rag-store-seed-client）
  → 客户端跳转 /authorize
  → 同意页：用户名 + 密码
  → 换取 token（PKCE 校验）
  → 携带 token 调用 /v1
```

要点：

- token 的身份是用户账号，而非固定字符串；角色与资源授权据此生效。
- 首次部署走自举：尚无任何用户时，同意页接受管理员密码，签发
  `subject=operator` 的 token；创建第一个管理员后改为用户名登录。
- 登录失败不消耗授权请求：密码错误时仅重新渲染表单，无需重走客户端流程。
- 未知用户与密码错误返回同一消息，避免同意页成为用户名枚举工具。

## 5. 权限模型

三层，分离的原因在于失效方式不同。

### 5.1 身份（`data/access.sqlite3`）

`subject` + `role`（`admin` / `member`）+ scrypt 密码哈希。

### 5.2 资源授权

管理员可访问全部资源；普通成员仅能访问显式授权的资源。

| 资源类型 | 对应后端 |
| --- | --- |
| `milvus_database` | Milvus 库 |
| `neo4j_database` | Neo4j 库 |
| `bucket` | MinIO 桶 |

MinIO 没有 database 层，其隔离单元即桶。授权分只读与读写。默认值同样受
检查：普通成员不传 `?database=` 时落到配置的默认库，并按该名字校验，以避免
漏写参数导致访问其他资源。

`role` 与 `scope` 相互独立：`role=admin` 但仅持有 `rag:read` 的 token 无法
访问 `/v1/users`，便于向管理员发放只读凭据。

### 5.3 配额

按 subject 的固定窗口限流，默认 3600 秒 / 200 次。超额返回 429 并带
`Retry-After`。管理员默认豁免，除非单独设置配额。

实现为 SQLite 软限流，位于 `RateLimiter` 协议之后，可替换为 Redis。软限流
指固定窗口边界处最多可放过约 2 倍。

### 5.4 返回内容控制

- 字段隐藏：按资源的默认隐藏列表（如 `presign.url`、`etag`），管理员可
  自行配置。
- 敏感词脱敏：以词库形式配置，命中后替换为 `***`，最长匹配优先。

两者作用于已生成的响应，因此错误响应同样受约束。脱敏仅作用于自由文本，不
作用于标识符——改写 `entity_id` 或对象 key 会使数据无法定位。

`presign.url` 对普通成员默认隐藏：它等同于可直接读取字节的凭据，获取后即
绕过其余控制。

## 6. 多数据库与多桶

Milvus、Neo4j、MinIO 均按库或桶隔离：

- `?database=` 指定 Milvus 或 Neo4j 库；`?bucket=` 指定桶。
- 不传则使用配置默认值。
- 网关按库缓存 Milvus 客户端；Neo4j 复用 driver 池，仅切换 session。

Milvus 数据库名仅允许字母、数字与下划线；配置中的连字符会被归一化为下划线，
授权检查与实际打开的库名使用同一个归一化结果。

## 7. 配置

```bash
cp .env.example .env             # 填写 Milvus / MinIO / Neo4j 地址与凭据
```

`.env` 含密钥，已被 `.gitignore` 忽略，不应提交。容器部署不使用 `.env`，
直接通过环境变量传入；`RAG_STORE_HOME` 指定相对路径的根（容器内为 `/data`）。

主要配置项（完整清单见 `.env.example`）：

| 变量 | 说明 |
| --- | --- |
| `MILVUS_URI` / `MILVUS_TOKEN` / `MILVUS_DATABASE` / `MILVUS_COLLECTION` | Milvus 连接与默认集合 |
| `MINIO_ENDPOINT` / `MINIO_ACCESS_KEY` / `MINIO_SECRET_KEY` / `MINIO_BUCKET` | MinIO 连接与默认桶 |
| `NEO4J_URI` / `NEO4J_USER` / `NEO4J_PASSWORD` / `NEO4J_DATABASE` | Neo4j 连接 |
| `KB_NEO4J_WORKSPACE`（或 `NEO4J_WORKSPACE`） | 节点标签，须与查询端一致；留空为 `base` |
| `NEO4J_BATCH_SIZE` | 图批量写的事务大小（默认 1000） |
| `RAG_STORE_GATEWAY_HOST` / `RAG_STORE_GATEWAY_PORT` | 监听地址与端口 |
| `RAG_STORE_PUBLIC_URL` | 对外 URL（经代理或自带 TLS 时均填写） |
| `RAG_STORE_AUTH_MODE` | `dev`（静态 token）或 `oauth`（授权码 + PKCE）；其他值拒绝启动 |
| `RAG_STORE_DEV_TOKEN` / `RAG_STORE_DEV_SCOPES` | dev 模式的 token 与作用域；`dev` 下该 token 为部署 owner（全部 scope + 所有库/桶免授权），也是自举建号的入口 |
| `RAG_STORE_ADMIN_PASSWORD` | oauth 自举与同意页回退密码 |
| `RAG_STORE_REST_ENABLED` / `RAG_STORE_MCP_ENABLED` | 分别控制 `/v1` 与 `/mcp/*` |
| `RAG_STORE_ALLOW_PUBLIC_BIND` | 允许绑定非回环地址（见第 10 节） |
| `RAG_STORE_TLS` | `off` / `auto`（网关自带 CA）/ `manual`（自备证书） |
| `RAG_STORE_TLS_HOSTS` | 证书额外 SAN 的主机名或 IP，逗号分隔 |
| `RAG_STORE_TLS_DIRECTORY` | `auto` 模式的证书目录（默认 `data/pki`） |
| `RAG_STORE_MAX_INLINE_KB` | 对象内联上限，超过则走预签名 |
| `RAG_STORE_RATE_LIMIT_ENABLED` | 启用按用户的配额限流 |
| `RAG_STORE_AUDIT_DATABASE` | 审计库路径（默认 `data/audit.sqlite3`） |

用户、授权、配额、脱敏词库与 OAuth 客户端保存在 `data/access.sqlite3` 与
`data/oauth.sqlite3`，与审计库同目录。容器内均位于 `/data` 卷上，丢失这些
文件将丢失全部 token 与权限。

旧名 `MCP_*` 不再读取；仍使用该前缀的部署会取得上述默认值，需一并更名。

## 8. 运行

容器（推荐）：

```bash
docker build -t rag-store .
docker run --rm -p 10.63.59.6:8765:8765 -v rag-store-data:/data \
  --env-file .env.rag-store rag-store
```

源码直接运行（开发）：

```bash
.venv/bin/python -m rag_store.gateway.main   # 或安装后的 rag-store
```

默认监听 `127.0.0.1:8765`。接口：

| 接口 | 路径 | 用途 |
| --- | --- | --- |
| REST | `/v1/...` | 主协议，任何 HTTP 客户端 |
| 发现 | `GET /v1/openapi.json` | 生成类型化客户端 |
| MCP（可选） | `POST /mcp/vector`、`/mcp/object`、`/mcp/graph` | MCP 客户端 |
| 运维 | `GET /healthz`、`GET /metrics` | 存活探针、Prometheus |

## 9. 路由（`/v1`）

```
GET    /v1/health
GET    /v1/openapi.json
GET    /v1/audit                          需 rag:admin

GET    /v1/vector/collections
POST   /v1/vector/collections
GET    /v1/vector/collections/{collection}
DELETE /v1/vector/collections/{collection}
POST   /v1/vector/chunks/search
POST   /v1/vector/collections/{collection}/chunks/backfill
GET    /v1/vector/collections/{collection}/documents/{document_id}/chunks
PUT    /v1/vector/collections/{collection}/documents/{document_id}/chunks
DELETE /v1/vector/collections/{collection}/documents/{document_id}

GET    /v1/objects
DELETE /v1/objects?prefix=
POST   /v1/objects/buckets
PUT    /v1/objects/{key}
GET    /v1/objects/{key}
HEAD   /v1/objects/{key}
DELETE /v1/objects/{key}
POST   /v1/objects/{key}/presign

GET    /v1/graph/health
GET    /v1/graph/nodes
POST   /v1/graph/nodes
GET    /v1/graph/nodes/{entity_id}
DELETE /v1/graph/nodes/{entity_id}
GET    /v1/graph/nodes/{entity_id}/neighbors
GET    /v1/graph/nodes/{entity_id}/subgraph
GET    /v1/graph/edges
POST   /v1/graph/edges
GET    /v1/graph/search

GET    /v1/users                          需 rag:admin
POST   /v1/users                          需 rag:admin
DELETE /v1/users/{subject}                需 rag:admin
GET    /v1/users/{subject}/grants         需 rag:admin
PUT    /v1/users/{subject}/grants         需 rag:admin
DELETE /v1/users/{subject}/grants/{resource}  需 rag:admin
GET    /v1/users/{subject}/quota          需 rag:admin
PUT    /v1/users/{subject}/quota          需 rag:admin
DELETE /v1/users/{subject}/quota          需 rag:admin

GET    /v1/oauth/clients                  需 rag:admin，仅 oauth
PUT    /v1/oauth/clients                  需 rag:admin，仅 oauth
DELETE /v1/oauth/clients/{client_id}      需 rag:admin，仅 oauth
```

完整接口说明见 [`docs/API.md`](docs/API.md)。

## 10. 对外开放与传输安全

网关承载 bearer token 与未加密的同意表单，因此默认只允许绑定回环地址。容器
需要绑定 `0.0.0.0`，镜像因此默认设置 `RAG_STORE_ALLOW_PUBLIC_BIND=true`；该
开关另要求 `RAG_STORE_AUTH_MODE=oauth` 且 `RAG_STORE_ADMIN_PASSWORD` 非空，
否则拒绝启动。

TLS 有两种受支持的方式：

```bash
# A. 网关自带私有 CA（单机内网）
RAG_STORE_TLS=auto
RAG_STORE_TLS_HOSTS=10.63.59.6
RAG_STORE_PUBLIC_URL=https://10.63.59.6:8765

.venv/bin/rag-store-pki ca-out --copy-to /tmp/rag-store-ca.crt   # 分发给客户端
.venv/bin/rag-store-pki status                                   # 查 SAN 与到期日
```

```bash
# B. 反向代理终结
RAG_STORE_TLS=off
RAG_STORE_PUBLIC_URL=https://10.63.59.6:8765
```

`auto` 生成的证书含 IP SAN，不是 DNS 名。分发至客户端的应为 `ca.crt`（根
证书），而非 `server.crt`。`data/pki/ca.key` 能签发任意名字的证书，须保持
0600，不经镜像、不入 git。证书不自动续期，到期前 30 天告警。

oauth 模式下 `RAG_STORE_PUBLIC_URL` 必须为 `https://`（回环地址可用
`http://` 便于本地测试），否则 issuer 元数据校验失败。

## 11. 被 RAG 应用使用

应用只需知道如何连接网关，变量名与本仓库一致：

```
RAG_STORE_STORAGE_MODE=gateway
RAG_STORE_PUBLIC_URL=https://10.63.59.6:8765   # 留空则用 host:port
RAG_STORE_GATEWAY_HOST=10.63.59.6
RAG_STORE_GATEWAY_PORT=8765
RAG_STORE_AUTH_MODE=oauth
RAG_STORE_DEV_TOKEN=<与网关一致>
RAG_STORE_MAX_INLINE_KB=1024
```

`RAG_STORE_AUTH_MODE`、`RAG_STORE_DEV_TOKEN` 与端口在两侧必须一致。工作台
（`rag-workbench`，原 `SimpleRAG`）的 `.env.example` 已使用同一组名字。
接入步骤见 [`docs/rag-workbench接入方法.md`](docs/rag-workbench接入方法.md)。

## 12. 审计与可观测

每一次 `/v1` 请求与 MCP `tools/call` 均写入 SQLite
（`RAG_STORE_AUDIT_DATABASE`）：路由/工具名、调用者、作用域、目标、结果、
耗时、字节数。不记录对象内容或 chunk 文本。

审计查询走 `GET /v1/audit`，需要 `rag:admin`。指标暴露于 `/metrics`
（Prometheus），存活探针为 `/healthz`。

## 13. 已知限制

- 软限流：固定窗口，边界处可略超。
- 字段隐藏与脱敏仅在经由网关时有效；直连 MinIO/Milvus 的应用不受约束。
- 审计不记录被访问的 database；增加该列需要迁移。
- `neighbors`/`subgraph` 存在跨 workspace 泄漏：目标节点未加标签约束，
  当前以 database 级权限为边界，尚未修复。
- TLS 不等于客户端认证：持有 `ca.crt` 的任何人均可连接，仍需通过同意页。
  双向证书（mTLS）未实现。

## 14. 命令行工具

| 命令 | 用途 |
| --- | --- |
| `rag-store` | 启动网关 |
| `rag-store-tui` | 运维终端（需 `.[tui]` 额外依赖），见 [`docs/TUI功能说明.md`](docs/TUI功能说明.md) |
| `rag-store-seed-client` | 本地登记 OAuth 客户端，打破首次自举死锁 |
| `rag-store-pki` | 管理自带 TLS 的私有 CA：`init`/`status`/`ca-out`/`renew` |

`rag-store-seed-client` 的存在原因：登记客户端需要 `rag:admin`，而获取 token
又需要先有客户端。该命令直接写 SQLite 打破此循环，避免在 HTTP 面开设免认证
入口。

```bash
.venv/bin/rag-store-seed-client --client-id workbench \
  --redirect-uri https://10.63.59.6:8765/callback \
  --scope rag:read --scope rag:write
```

## 15. TUI（运维终端）

网关的运维客户端，走 `/v1`，不直连后端，为独立工具，不在容器镜像内。安装、
登录、页面与远程运行方式见 [`docs/TUI功能说明.md`](docs/TUI功能说明.md)。

## 16. 测试

```bash
.venv/bin/python -m pytest tests -q      # 进程内契约测试
```

测试在驱动边界打桩，不需要运行中的 Milvus / MinIO / Neo4j。TUI 测试使用
`httpx.MockTransport` 模拟网关，同样不需要真实服务。
