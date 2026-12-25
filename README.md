# rag-store

数据库与 RAG 应用之间的存储网关。对外提供 REST/JSON 接口（主协议，前缀
`/v1`），后端为 Milvus（chunk 向量）、MinIO（原件与产物）、Neo4j（知识
图谱）。单个进程组装三个后端、鉴权、审计与 `/v1` 接口；`/mcp/*` 为 MCP
原生客户端提供兼容适配层，默认关闭。

以容器方式部署，不发布 Python wheel，不与任何具体 RAG 应用耦合。

接口契约与错误语义见 [`docs/API.md`](docs/API.md)，配置项与部署参数见
[`docs/配置说明.md`](docs/配置说明.md)，权限模型见
[`docs/权限说明.md`](docs/权限说明.md)。本文只说明项目结构、功能范围与
使用方法。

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
  docs/配置说明.md          配置项、数据文件、绑定地址与 TLS
  docs/权限说明.md          身份、资源授权、配额与响应层控制
  docs/TUI功能说明.md       运维终端的操作手册
  docs/rag-workbench接入方法.md  rag-workbench 接入 Milvus / MinIO / Neo4j
  docs/MinIO直连方案.md     大对象上传：预签名、直连与独立项目边界
  docs/RAG-WORKBENCH-API-FEEDBACK.md  workbench 联调反馈：当前状态、记录格式与越权裁决
  docs/store_token.py      无浏览器取 token 的脚本（标准库，不进镜像）
  tests/                   进程内契约测试（不需要 Milvus / MinIO / Neo4j）
  Dockerfile               两阶段构建，非 root，/data 卷
  pyproject.toml
  .env.example             配置模板；`.env` 已被 git 忽略
```

## 2. 架构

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

网关是鉴权与审计的唯一入口。客户端只持有网关的 base URL 与 token，不需要
后端凭据。

网关自身的状态另有一个数据库：审计记录、用户与授权、配额、OAuth 客户端与
token。默认是数据目录下的 SQLite 文件；配置 `RAG_STORE_DATABASE_URL` 后改用
PostgreSQL 的一个 schema，使多个网关副本共享同一份状态。

## 3. 功能

### 3.1 三类存储

| 后端 | 能力 |
| --- | --- |
| Milvus | 集合管理、片段读写与删除、向量相似检索、元数据回填 |
| MinIO | 桶管理、对象上传与读取、存在性检查、按前缀列举与批量删除 |
| Neo4j | 节点与 `:DIRECTED` 边读写、邻居与子图遍历、实体搜索、健康检查 |

图谱 schema 沿用 LightRAG 约定；节点标签由 `KB_NEO4J_WORKSPACE` 决定，
留空为 `base`。Milvus 与 Neo4j 以 database 隔离，MinIO 以 bucket 隔离。

### 3.2 认证与权限

两种认证模式，由 `RAG_STORE_AUTH_MODE` 选择：

- `dev`：静态 token，拥有全部 scope，且在 `dev` 模式下视为部署 owner
  （所有库与桶免授权）。用于本机开发与首次自举建号。
- `oauth`：OAuth 2.1 授权码 + PKCE。客户端预先登记，用户通过同意页登录，
  token 的身份即用户账号。无浏览器客户端（CI、常驻服务）使用设备码授权
  （RFC 8628），无需驱动同意页表单。

权限分三层：账号角色（`admin` / `member`）、资源级授权（按库/桶精确匹配，
支持逐资源授予只读或读写）、配额限流。另有响应层控制：字段隐藏与敏感词脱敏。
细节与验证结果见 [`docs/权限说明.md`](docs/权限说明.md)。

`role` 与 token scope 是独立的两层：scope 决定能进入哪些路由，role 决定能访问
哪些库与桶。停用一个账号会立即使其**已签发**的 token 失效（除 `/v1/me` 仍可
调用，用于让客户端看到 `enabled: false`），不必等到 token 过期。

### 3.3 大文件

不超过 `RAG_STORE_MAX_INLINE_KB` 的对象经网关内联传输；更大的对象切换为
预签名 URL，字节直接在客户端与 MinIO 之间流动，不经过网关。

预签名 URL 等同于可直接读取字节的凭据，因此对 `member` 默认不返回 `url`
字段（`admin` 不受限）。需要让某个 member 使用直连时，用 `field_policies`
表显式放开，而不是给该账号管理员角色。见
[`docs/权限说明.md`](docs/权限说明.md) 第 5.1 节与
[`docs/MinIO直连方案.md`](docs/MinIO直连方案.md)。

### 3.4 审计与可观测

每一次 `/v1` 请求与 MCP `tools/call` 写入网关数据库（默认 SQLite，配置
`RAG_STORE_DATABASE_URL` 后为 PostgreSQL）：路由/工具名、调用者、
作用域、目标、结果、耗时与字节数；不记录对象内容或 chunk 文本。另有
Prometheus 指标（`/metrics`）与存活探针（`/healthz`）。

## 4. 安装

```bash
cp .env.example .env             # 填写 Milvus / MinIO / Neo4j 地址与凭据
```

`.env` 含密钥，已被 `.gitignore` 忽略，不应提交。容器部署不使用 `.env`，
直接通过环境变量传入；`RAG_STORE_HOME` 指定相对路径的根（容器内为
`/data`）。全部配置项见 [`docs/配置说明.md`](docs/配置说明.md) 与
`.env.example`。

开发环境使用仓库自带的虚拟环境：

```bash
uv venv --python 3.12
uv pip install -e '.[test]' --python .venv/bin/python
```

## 5. 启动

容器：

```bash
docker build -t rag-store .
docker run --rm -p 10.63.59.6:8765:8765 -v rag-store-data:/data \
  --env-file .env.rag-store rag-store
```

源码直接运行：

```bash
.venv/bin/python -m rag_store.gateway.main   # 或安装后的 rag-store
```

默认监听 `127.0.0.1:8765`。对外提供服务前需完成 TLS 与绑定地址配置，见
[`docs/配置说明.md`](docs/配置说明.md) 第 4、5 节。

网关自身的状态（审计、账号、授权、OAuth token）默认位于 `/data` 卷；
数据库后端的选型、切换与从 SQLite 迁移到 PostgreSQL 的方法见
[`docs/配置说明.md`](docs/配置说明.md) 第 3 节。

## 6. 使用

### 6.1 客户端约定

RAG 应用只需知道如何连接网关，变量名与本仓库一致：

```
RAG_STORE_STORAGE_MODE=gateway
RAG_STORE_PUBLIC_URL=https://10.63.59.6:8765   # 留空则用 host:port
RAG_STORE_GATEWAY_HOST=10.63.59.6
RAG_STORE_GATEWAY_PORT=8765
RAG_STORE_AUTH_MODE=oauth
RAG_STORE_DEV_TOKEN=<与网关一致>
RAG_STORE_MAX_INLINE_KB=1024
```

`RAG_STORE_AUTH_MODE`、`RAG_STORE_DEV_TOKEN` 与端口在两侧必须一致。

### 6.2 调用示例

```bash
BASE=https://10.63.59.6:8765
TOKEN=<access token>

curl -s --cacert ca.crt -H "Authorization: Bearer $TOKEN" $BASE/v1/health
curl -s --cacert ca.crt -H "Authorization: Bearer $TOKEN" \
  "$BASE/v1/vector/collections?database=apptest_database"
```

完整接口与请求/响应模型见 [`docs/API.md`](docs/API.md)。

### 6.3 接入方式

| 使用方 | 说明 |
| --- | --- |
| rag-workbench | 见 [`docs/rag-workbench接入方法.md`](docs/rag-workbench接入方法.md) |
| MCP 客户端 | 启用 `RAG_STORE_MCP_ENABLED=true` 后挂载 `/mcp/vector`、`/mcp/object`、`/mcp/graph` |
| 运维终端 | 见 [`docs/TUI功能说明.md`](docs/TUI功能说明.md) |
| 其他 HTTP 客户端 | 按 [`docs/API.md`](docs/API.md) 实现 |

## 7. 命令行工具

| 命令 | 用途 |
| --- | --- |
| `rag-store` | 启动网关 |
| `rag-store-tui` | 运维终端（需 `.[tui]` 额外依赖） |
| `rag-store-seed-client` | 本地登记 OAuth 客户端 |
| `rag-store-pki` | 管理自带 TLS 的私有 CA：`init`/`status`/`ca-out`/`renew` |
| `rag-store-migrate` | 将审计、账号、授权与 OAuth 数据从 SQLite 迁入 PostgreSQL |

`oauth` 模式下首次部署时，登记客户端需要 `rag:admin`，而获取 token 又需要
先有客户端。`rag-store-seed-client` 直接写网关数据库打破此循环：

```bash
.venv/bin/rag-store-seed-client --client-id workbench \
  --redirect-uri https://10.63.59.6:8765/callback \
  --scope rag:read --scope rag:write
```

它写入的是网关**当前配置的后端**：配置了 `RAG_STORE_DATABASE_URL` 时写
PostgreSQL schema，否则写 `data/oauth.sqlite3`。两者由同一处 `Settings` 决定，
所以登记的客户端总能被 `/token` 读到。

`--scope` 是**全量覆盖**而不是追加（登记一个已有客户端时）。要为一个客户端
增加 scope，把完整的 scope 列表重新给出。

仓库还提供 [`docs/store_token.py`](docs/store_token.py)：只依赖标准库，把网关的
`rag-store-ca.crt` 放在同目录后运行，即可在无浏览器的情况下取得 token；加
`--json` 输出含 `refresh_token` 的完整 token 文档。它面向运维调试，常驻客户端应
使用设备码授权（见 [`docs/API.md`](docs/API.md) 第 3.3 节）。

## 8. 测试

```bash
.venv/bin/python -m pytest tests -q                        # 全量（约 30 秒）
.venv/bin/python -m pytest tests/test_rest_vector.py -q    # 只跑改动涉及的
```

测试按模块分文件（`tests/test_rest_*.py` 覆盖 `/v1` 各领域，其余与被测模块同名），
改动后先跑对应文件；跨模块改动或提交前再跑全量。规则见
[`AGENTS.md`](AGENTS.md) 的 Testing 一节。

测试在驱动边界打桩，不需要运行中的 Milvus / MinIO / Neo4j。TUI 测试使用
`httpx.MockTransport` 模拟网关，同样不需要真实服务。PostgreSQL 相关用例在未设置
`RAG_STORE_TEST_PG_URL` 时跳过。

仓库外还有一个针对运行中网关的黑盒验收目录 `store-api-test/`（权限、入库、
检索三个文件，只持 base URL 与 CA，不 import 本包）；它不属于本仓库，说明见该
目录下的 `README.md`。
