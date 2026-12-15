# rag-store

数据库与 RAG 应用之间的存储网关，前端是 **REST/JSON**（主协议），后端是三个
实体：Milvus（chunk 向量）、MinIO（原件与产物）、Neo4j（知识图谱）。一个进程
组装三个后端、鉴权、审计与 `/v1` 接口；`/mcp/*` 是给 MCP 原生客户端的兼容
适配层，默认关闭。

以容器方式部署，不发布 Python wheel。与任何具体的 RAG 应用解耦。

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
  docs/功能说明.md          这个服务能做什么
  docs/TUI功能说明.md       运维终端的操作手册
  docs/远程访问.md          rag-workbench 接入 Milvus / MinIO / Neo4j
  docs/TUI远程登录.md       通过 SSH 远程登录并运行 TUI
  tests/                   进程内契约测试（不需要 Milvus / MinIO / Neo4j）
  Dockerfile               两阶段构建，非 root，/data 卷
  pyproject.toml
```

功能总览见 [`docs/功能说明.md`](docs/功能说明.md)。

## 架构定位

RAG 应用不 import 本包，只通过 HTTP 访问网关。三种接口共享同一套后端实现：

```
RAG 应用 ──HTTP/JSON──> /v1  ──┐
                                ├── VectorStore ── Milvus
MCP 客户端 ──JSON-RPC──> /mcp/* ─┤   ObjectStore ── MinIO
                                └── GraphStore  ── Neo4j
```

MCP 只是适配层：工具与 REST 调用同一个 store 方法，因此两条路不会漂移。
它默认关闭（`RAG_STORE_MCP_ENABLED=false`），因为 MCP 的 Streamable HTTP
会引入会话状态，而网关需要无状态、可水平复制。

## 配置

```bash
cp .env.example .env             # 填写 Milvus / MinIO / Neo4j 地址与凭据
```

`.env` 含密钥，已被 `.gitignore` 忽略，不要提交。容器部署不用 `.env`，直接
通过环境变量传入；`RAG_STORE_HOME` 指定相对路径的根（容器里是 `/data`）。

主要配置项（完整清单见 `.env.example`）：

| 变量 | 说明 |
| --- | --- |
| `MILVUS_URI` / `MILVUS_TOKEN` / `MILVUS_DATABASE` / `MILVUS_COLLECTION` | Milvus 连接与默认集合 |
| `MINIO_ENDPOINT` / `MINIO_ACCESS_KEY` / `MINIO_SECRET_KEY` / `MINIO_BUCKET` | MinIO 连接与默认桶 |
| `NEO4J_URI` / `NEO4J_USER` / `NEO4J_PASSWORD` / `NEO4J_DATABASE` | Neo4j 连接 |
| `KB_NEO4J_WORKSPACE`（或 `NEO4J_WORKSPACE`） | 节点标签，**必须与查询端一致**；留空为 `base` |
| `NEO4J_BATCH_SIZE` | 图批量写的事务大小（默认 1000） |
| `RAG_STORE_GATEWAY_HOST` / `RAG_STORE_GATEWAY_PORT` | 监听地址与端口 |
| `RAG_STORE_PUBLIC_URL` | 对外 URL（经代理或自带 TLS 时都填它） |
| `RAG_STORE_AUTH_MODE` | `dev`（静态 token）或 `oauth`（授权码 + PKCE）；其他值拒绝启动 |
| `RAG_STORE_DEV_TOKEN` / `RAG_STORE_DEV_SCOPES` | dev 模式的 token 与作用域；`dev` 下该 token 是部署 owner（全部 scope + 所有库/桶免授权），也是自举建号的入口 |
| `RAG_STORE_ADMIN_PASSWORD` | oauth 自举与同意页回退密码 |
| `RAG_STORE_REST_ENABLED` / `RAG_STORE_MCP_ENABLED` | 分别控制 `/v1` 与 `/mcp/*` |
| `RAG_STORE_ALLOW_PUBLIC_BIND` | 允许绑定非回环地址（见下） |
| `RAG_STORE_TLS` | `off` / `auto`（网关自带 CA）/ `manual`（自备证书） |
| `RAG_STORE_TLS_HOSTS` | 证书额外 SAN 的主机名或 IP，逗号分隔 |
| `RAG_STORE_TLS_DIRECTORY` | `auto` 模式的证书目录（默认 `data/pki`） |
| `RAG_STORE_MAX_INLINE_KB` | 对象内联上限，超过则走预签名 |
| `RAG_STORE_RATE_LIMIT_ENABLED` | 启用按用户的配额限流 |
| `RAG_STORE_AUDIT_DATABASE` | 审计库路径（默认 `data/audit.sqlite3`） |

用户、授权、配额、脱敏词库与 OAuth 客户端存放在 `data/access.sqlite3` 与
`data/oauth.sqlite3`，与审计库同目录。容器里都在 `/data` 卷上——**丢掉它们
就丢掉了全部 token 与权限**。

旧名 `MCP_*` 已不再读取；仍在使用它的部署会拿到上面的默认值，请一并改过来。

## 运行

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
| REST | `/v1/...` | **主协议**，任何 HTTP 客户端 |
| 发现 | `GET /v1/openapi.json` | 生成类型化客户端 |
| MCP（可选） | `POST /mcp/vector`、`/mcp/object`、`/mcp/graph` | MCP 客户端 |
| 运维 | `GET /healthz`、`GET /metrics` | 存活探针、Prometheus |

`/v1` 路由：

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
DELETE /v1/users/{subject}/grants/{resource}
GET    /v1/users/{subject}/quota          需 rag:admin
PUT    /v1/users/{subject}/quota          需 rag:admin
DELETE /v1/users/{subject}/quota          需 rag:admin

GET    /v1/oauth/clients                  需 rag:admin，仅 oauth
PUT    /v1/oauth/clients                  需 rag:admin，仅 oauth
DELETE /v1/oauth/clients/{client_id}      需 rag:admin，仅 oauth
```

完整接口说明见 [`docs/API.md`](docs/API.md)。

### 对外开放

网关承载 bearer token 和未加密的确认表单，所以默认只允许绑定回环地址。
容器需要绑 `0.0.0.0`，因此镜像默认设置 `RAG_STORE_ALLOW_PUBLIC_BIND=true`；
该开关还要求 `RAG_STORE_AUTH_MODE=oauth` 且 `RAG_STORE_ADMIN_PASSWORD` 非空，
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

> `auto` 的证书含 IP SAN，不是 DNS 名。`data/pki/ca.key` 能签发任意名字的
> 证书，须保持 0600、不进镜像、不进 git。证书不自动续期，到期前 30 天告警。

oauth 模式下 `RAG_STORE_PUBLIC_URL` 必须是 `https://`（回环地址可用
`http://` 便于本地测试），否则 issuer 元数据校验失败。

## 被 RAG 应用使用

应用只需要知道**怎么连到网关**，变量名与本仓库一致：

```
RAG_STORE_STORAGE_MODE=gateway
RAG_STORE_PUBLIC_URL=https://10.63.59.6:8765   # 留空则用 host:port
RAG_STORE_GATEWAY_HOST=10.63.59.6
RAG_STORE_GATEWAY_PORT=8765
RAG_STORE_AUTH_MODE=oauth
RAG_STORE_DEV_TOKEN=<与这里一致>
RAG_STORE_MAX_INLINE_KB=1024
```

`RAG_STORE_AUTH_MODE`、`RAG_STORE_DEV_TOKEN` 与端口在两侧必须一致。工作台
（`rag-workbench`，原 `SimpleRAG`）的 `.env.example` 已使用同一组名字。

## TUI（运维终端）

网关的运维客户端，走 `/v1`，不直连后端。它是**独立工具**，不在容器镜像里：

```bash
uv pip install -e '.[tui]' --python .venv/bin/python
.venv/bin/rag-store-tui --url https://10.63.59.6:8765     # 或 RAG_STORE_TUI_URL
```

认证与 REST 相同（`RAG_STORE_TUI_TOKEN` 或登录屏输入）。六个页面：

| 页 | 读 | 写 |
| --- | --- | --- |
| 仪表盘 | `/v1/health` | — |
| 向量 | 集合、维度、片段 | 建/删集合、删片段 |
| 对象 | 列举、预览、下载 | 上传、删除 |
| 图谱 | 搜索、节点、邻居、子图 | —（图谱归 LightRAG 引擎） |
| 审计 | `GET /v1/audit` | —（需 `rag:admin`） |
| 用户 | 用户、授权、配额、OAuth 客户端 | 建/改/删用户、授权、配额、客户端（需 `rag:admin`） |

超过 `RAG_STORE_MAX_INLINE_KB` 的对象，预览会提示改用预签名直连，下载与上传
的字节**不经过网关**。删除类操作要求键入对象名确认。`r` 刷新当前页。

标签页按需加载：登录后只拉当前页，其余在首次切到时加载，避免一次打出十几个
后端请求。操作手册见 [`docs/TUI功能说明.md`](docs/TUI功能说明.md)。

### 在部署网关的服务器上启动 TUI

网关自带私有 CA（`RAG_STORE_TLS=auto`）时，TUI 必须先信任那张根证书——
`httpx` 不读系统信任库，只认 `SSL_CERT_FILE`。完整步骤：

```bash
cd ~/code/RAG/rag-store

# 1. 信任网关的根证书（每次新 shell 都要做）
export SSL_CERT_FILE=$PWD/data/pki/ca.crt

# 2. 换一个 access token（oauth 模式；脚本同目录要有 rag-store-ca.crt）
cd ~/code/RAG/tui_oauth
python3 store_token.py --username admin          # 提示时输入密码
cd ~/code/RAG/rag-store
export RAG_STORE_TUI_TOKEN=<上一步打印的 token>

# 3. 启动；地址必须是证书 SAN 里的 127.0.0.1 或 10.63.59.6，不能是 0.0.0.0
.venv/bin/rag-store-tui --url https://127.0.0.1:8765
```

登录屏出现后按 **Enter** 才会真正连接。常见误判：不设 `SSL_CERT_FILE`
时登录屏报"地址不可达"，看起来像网络故障，实际是证书未被信任。

如果是从自己的电脑 SSH 进来操作，或想让 TUI 跑在别处，见
[`docs/TUI远程登录.md`](docs/TUI远程登录.md)。

## 命令行工具

| 命令 | 用途 |
| --- | --- |
| `rag-store` | 启动网关 |
| `rag-store-tui` | 运维终端（需 `.[tui]`） |
| `rag-store-seed-client` | 本地登记 OAuth 客户端 |
| `rag-store-pki` | 管理自带 TLS 的私有 CA |

首次部署到 `oauth` 模式时，客户端登记与取 token 互为前提。用本地命令打破：

```bash
.venv/bin/rag-store-seed-client --client-id workbench \
  --redirect-uri https://10.63.59.6:8765/callback \
  --scope rag:read --scope rag:write
```

## 测试

```bash
.venv/bin/python -m pytest tests -q      # 进程内契约测试
```

测试在驱动边界打桩，不需要 Milvus / MinIO / Neo4j 在跑。TUI 测试用
`httpx.MockTransport` 假装网关，同样不需要真实服务。
