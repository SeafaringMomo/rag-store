# rag_mcp

Milvus 与 MinIO 的存储服务，通过 **MCP** 和普通 **REST/JSON** 两种接口暴露。
一个进程同时提供两个服务、它们前面的网关，以及给不装 MCP SDK 的调用方准备的
`/v1` REST 接口。与任何具体的 RAG 应用解耦，可以单独部署、单独升级。

```
rag_mcp/                 该仓库根目录
  rag_mcp/               Python 包
    sdk/                 鉴权中间件、审计、Schema 校验、metrics
    vector/              Milvus 服务（读/写 chunk 向量）
    object/              MinIO 服务（原件与产物）
    gateway/             MCP 路由 + OAuth 2.1 授权服务器
    rest/                /v1 REST 表面
  tests/                 进程内契约测试
  scripts/               打包脚本
  pyproject.toml
```

## 安装

```bash
uv venv --python 3.12
uv pip install -e '.[test]'      # 开发
# 或安装构建好的 wheel
pip install dist/rag_mcp-0.1.0-py3-none-any.whl
```

wheel 只依赖存储与传输栈（`mcp`、`pymilvus`、`minio`、`numpy`、`pydantic`、
`prometheus-client`、`python-dotenv`、`uvicorn`），**不会**带进聊天模型客户端、
文档解析器或 PDF 库。

## 配置

```bash
cp .env.example .env             # 填写 Milvus / MinIO 地址与凭据
```

`.env` 放在**仓库根目录**（或启动目录，或 `RAG_MCP_ENV_FILE` 指定的路径）。
`.env` 含密钥，已被 `.gitignore` 忽略，不要提交。

主要配置项：

| 变量 | 说明 |
| --- | --- |
| `MILVUS_URI` / `MILVUS_TOKEN` / `MILVUS_DATABASE` / `MILVUS_COLLECTION` | Milvus 连接与默认集合 |
| `MINIO_ENDPOINT` / `MINIO_ACCESS_KEY` / `MINIO_SECRET_KEY` / `MINIO_BUCKET` | MinIO 连接与默认桶 |
| `MCP_GATEWAY_HOST` / `MCP_GATEWAY_PORT` | 网关监听地址；**必须是回环地址** |
| `MCP_PUBLIC_URL` | 网关对外 URL（经反向代理时填它） |
| `MCP_AUTH_MODE` | `dev`（静态 token）或 `oauth`（授权码 + PKCE） |
| `MCP_DEV_TOKEN` / `MCP_DEV_SCOPES` | dev 模式的 token 与作用域 |
| `MCP_ADMIN_PASSWORD` | oauth 模式确认页密码 |
| `MCP_MAX_INLINE_KB` | 对象内联上限，超过则走预签名 |
| `MCP_AUDIT_DATABASE` | 审计库路径（默认 `data/mcp_audit.sqlite3`） |

完整清单见 `.env.example`。

## 运行

```bash
.venv/bin/python -m rag_mcp.gateway.main   # 或安装后的 mcp-gateway
```

默认监听 `127.0.0.1:8765`，挂载：

| 接口 | 路径 | 用途 |
| --- | --- | --- |
| MCP | `POST /mcp/vector`、`POST /mcp/object` | MCP 客户端（Claude Desktop、Inspector、SDK） |
| REST | `/v1/...` | 任何 HTTP 客户端 |
| 运维 | `GET /healthz`、`GET /metrics` | 负载均衡、Prometheus |
| 发现 | `GET /v1/openapi.json`、`/.well-known/oauth-protected-resource/mcp/vector` | 类型化客户端、OAuth |

`/v1` 路由：

```
GET    /v1/health
GET    /v1/openapi.json
GET    /v1/vector/collections
POST   /v1/vector/collections
GET    /v1/vector/collections/{collection}
POST   /v1/vector/chunks/search
GET    /v1/vector/collections/{collection}/documents/{document_id}/chunks
PUT    /v1/vector/collections/{collection}/documents/{document_id}/chunks
DELETE /v1/vector/collections/{collection}/documents/{document_id}
GET    /v1/objects
PUT    /v1/objects/{key}
GET    /v1/objects/{key}
HEAD   /v1/objects/{key}
DELETE /v1/objects/{key}
```

完整请求/响应说明见 [`rag_mcp/INTERFACE.md`](rag_mcp/INTERFACE.md)。

### 对外开放

网关只允许绑定回环地址：它承载 bearer token 和未加密的确认表单。要从局域网或
公网访问，请在前面放一个终止 TLS 的反向代理，并把 `MCP_PUBLIC_URL` 设成代理
对外暴露的地址。

## 被 RAG 应用使用

工作台（例如 SimpleRAG）只需要知道**怎么连到网关**，不需要 import 本包：

```
MCP_STORAGE_MODE=gateway
MCP_GATEWAY_URL=              # 留空则用 host:port
MCP_GATEWAY_HOST=127.0.0.1
MCP_GATEWAY_PORT=8765
MCP_AUTH_MODE=dev
MCP_DEV_TOKEN=<与这里一致>
MCP_MAX_INLINE_KB=1024
```

`MCP_AUTH_MODE`、`MCP_DEV_TOKEN` 与端口在两侧必须一致。

## 打包

```bash
scripts/build_rag_mcp_wheel.sh           # 输出 dist/rag_mcp-0.1.0-py3-none-any.whl
```

## 测试

```bash
.venv/bin/python -m pytest tests -q      # 进程内契约测试，不需要 Milvus / MinIO
```

`MCP_AUTH_MODE=dev` 时服务接受 `MCP_DEV_TOKEN`，可以直接用 MCP Inspector 连接，
无需 OAuth 往返。
