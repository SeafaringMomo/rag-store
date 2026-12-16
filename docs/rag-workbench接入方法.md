# rag-workbench 接入方法

本文描述运行在另一台服务器上的 rag-workbench 如何通过网关访问 Milvus、
MinIO、Neo4j。workbench 不 import `rag_store`，仅持有 base URL 与 token，
通过 `https://10.63.59.6:8765/v1` 访问。TUI 的接入方式见
[`TUI功能说明.md`](TUI功能说明.md)，接口细节见 [`API.md`](API.md)。

## 1. 证书

远程 workbench 需要安装的是 `ca.crt`（根证书），不是 `server.crt`。

| 文件 | 内容 | 分发范围 |
| --- | --- | --- |
| `ca.crt` | 私有 CA 根证书（公钥） | 每台客户端（workbench、浏览器、curl、TUI） |
| `server.crt` | 网关服务端证书 | 仅网关 |
| `ca.key` | 根私钥，可签发任意名字的证书 | 仅网关，权限 0600，不对外分发 |

客户端验证的是服务端证书是否由受信任的 CA 签发。以 `server.crt` 作为信任锚
在 Python 中失败：

```
httpx verify=server.crt -> CERTIFICATE_VERIFY_FAILED: unable to get local issuer certificate
httpx verify=ca.crt     -> 200
```

`curl` 在带 `--cacert` 时会接受自签叶子证书作为锚，因此其结果不能用于判断
workbench 能否连接。获取根证书：

```bash
# 网关机
rag-store-pki ca-out --copy-to /tmp/rag-store-ca.crt
rag-store-pki status          # 确认 SAN 含 workbench 实际访问的地址
```

将其复制到 workbench 服务器，例如 `/etc/ssl/certs/rag-store-ca.crt`。

## 2. workbench 侧配置

workbench 使用的变量与 `rag-store` 同名：

```dotenv
RAG_STORE_STORAGE_MODE=gateway
RAG_STORE_GATEWAY_HOST=10.63.59.6
RAG_STORE_GATEWAY_PORT=8765
RAG_STORE_PUBLIC_URL=https://10.63.59.6:8765
RAG_STORE_AUTH_MODE=oauth
RAG_STORE_MAX_INLINE_KB=1024
```

- `RAG_STORE_PUBLIC_URL` 必须为 `https://`。`oauth` 模式下网关的 issuer
  元数据仅基于 TLS；使用 `http://` 时 workbench 的 OAuth 客户端会在 issuer
  校验处失败。
- 证书路径不在这组变量中。workbench 底层的 `httpx` 通过 `SSL_CERT_FILE`
  指定：

  ```bash
  export SSL_CERT_FILE=/etc/ssl/certs/rag-store-ca.crt
  ```

  `httpx` 默认仅信任自带的 `certifi` 包，不读取系统信任库；即使已将 `ca.crt`
  装入系统信任库（`update-ca-certificates`），workbench 仍需该变量。
  `SSL_CERT_FILE` 替换默认证书包而非追加，若同一进程需访问公网站点，应拼接
  两份证书：

  ```bash
  python3 -c 'import certifi; print(certifi.where())'
  cat /etc/ssl/certs/rag-store-ca.crt "$(python3 -c 'import certifi; print(certifi.where())')" \
    > /etc/ssl/certs/rag-store-combined.pem
  export SSL_CERT_FILE=/etc/ssl/certs/rag-store-combined.pem
  ```
- 端口为网关端口 `8765`，不是 Milvus `19530`、MinIO `9000` 或 Neo4j
  `7687`。workbench 通过网关访问三者，由网关连接后端。

## 3. 获取 token

`oauth` 模式下没有静态 dev token。workbench 按 OAuth 2.1 授权码 + PKCE 取得
access token，此后每次请求携带：

```
Authorization: Bearer <access_token>
```

网关的授权服务器元数据：

```bash
curl --cacert /etc/ssl/certs/rag-store-ca.crt \
  https://10.63.59.6:8765/.well-known/oauth-authorization-server
```

- 支持的 grant：`authorization_code`、`refresh_token`
- 客户端须预先登记（动态注册关闭）。在网关侧登记：

  ```bash
  .venv/bin/rag-store-seed-client --client-id rag-workbench \
    --redirect-uri http://<workbench-host>:<port>/oauth/callback \
    --scope rag:read --scope rag:write --name "RAG workbench"
  ```

  `--redirect-uri` 必须与 workbench 实际发送的值完全一致。回调地址不必能被
  网关主动访问，但 workbench 须能接收该重定向。

workbench 尚未实现授权码流程时，可临时使用网关机上的 `store_token.py`
（见 [`TUI功能说明.md`](TUI功能说明.md) 第 3.1 节）取得 token 手工配置。
其默认有效期为 1 小时，不适合长期运行；workbench 应实现 refresh。

## 4. 账号、角色与授权

token 可访问的库与桶由两层决定：

1. 账号角色：`admin` 无需逐项授权；`member` 须对每个资源单独授权。
2. token scope：`rag:read`、`rag:write`、`rag:admin`。

建议为 workbench 单独创建 `member` 账号，使其不持有管理员权限：

```bash
# 网关机，使用管理员 token
curl --cacert data/pki/ca.crt -X POST https://10.63.59.6:8765/v1/users \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H 'content-type: application/json' \
  -d '{"subject":"workbench","role":"member","password":"<密码>"}'
```

随后对 workbench 将访问的每一个资源授权（按精确名字匹配，无通配符）：

```json
PUT /v1/users/workbench/grants
{ "resource": "milvus_database", "name": "apptest_database", "write": true }
{ "resource": "neo4j_database",  "name": "neo4j",           "write": true }
{ "resource": "bucket",          "name": "apptest-bucket",  "write": true }
```

Milvus 库名须使用 Milvus 的形式。`MILVUS_DATABASE=apptest-database` 会被
归一化为 `apptest_database`（Milvus 仅允许字母、数字与下划线）。以连字符形式
授权无法匹配，workbench 会收到
`403 insufficient_scope: ... milvus_database 'apptest_database'`。网关的授权
检查与实际打开的库名使用同一归一化结果；显式传 `?database=apptest_database`
最为明确。

MinIO 的隔离单元是桶，没有 database 层；`bucket` 授权的是桶名，不是
`endpoint/bucket`。

## 5. 连通性验证

在 workbench 服务器上执行（无需安装 Python 库）：

```bash
CA=/etc/ssl/certs/rag-store-ca.crt
TOKEN=<access token>

# 网关
curl -s --cacert $CA -H "Authorization: Bearer $TOKEN" \
  https://10.63.59.6:8765/v1/health | jq '.status, .vector.status, .object.status, .graph.status'

# Milvus（显式库名）
curl -s --cacert $CA -H "Authorization: Bearer $TOKEN" \
  'https://10.63.59.6:8765/v1/vector/collections?database=apptest_database'

# MinIO
curl -s --cacert $CA -H "Authorization: Bearer $TOKEN" \
  'https://10.63.59.6:8765/v1/objects?bucket=apptest-bucket'

# Neo4j
curl -s --cacert $CA -H "Authorization: Bearer $TOKEN" \
  'https://10.63.59.6:8765/v1/graph/nodes'
```

结果判读：

| 现象 | 含义 |
| --- | --- |
| `200` 且返回数据 | 正常 |
| `401 invalid_token` | token 缺失或过期，需重新取得 |
| `403 insufficient_scope` 且 `detail.resource` 有值 | 该账号对该库/桶无授权（见第 4 节），或 token 缺少 scope |
| `502 upstream_error` | 网关无法连接后端；在网关机查看 `/v1/health` 的 `error` 字段 |
| `curl: (60)` | 未带 `--cacert`，或所用文件不是 `ca.crt` |

## 6. 大文件与预签名

对象小于 `RAG_STORE_MAX_INLINE_KB`（默认 1024 KB）时以 base64 内联经由网关；
超过时返回 `413 payload_too_large`，`detail.presign_endpoint` 给出预签名
端点。预签名 URL 指向 MinIO 本身（形如 `http://10.63.59.6:9000/...`），
因此：

- workbench 服务器须能直连 `10.63.59.6:9000`；
- 该链路不经过网关，不受网关的审计、脱敏与配额约束；
- 预签名 URL 为短时凭据（默认 900 秒），不应缓存。

若不允许 workbench 直连 MinIO，可调大 `RAG_STORE_MAX_INLINE_KB` 以覆盖实际
文件大小，以网关带宽换取部署简化。

## 7. 网络与防火墙

| 方向 | 端口 | 是否必需 |
| --- | --- | --- |
| workbench → 网关 | `8765/tcp` | 必需 |
| workbench → MinIO | `9000/tcp` | 仅在使用预签名（大文件）时 |
| 任何客户端 → Milvus / Neo4j | `19530` / `7687` | 不应开放 |

Milvus 与 Neo4j 没有 OAuth 层。将其暴露给 workbench 等于绕过网关的鉴权、
审计与脱敏，workbench 也将失去仅凭 token 访问的边界。

## 8. 故障排查

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `CERTIFICATE_VERIFY_FAILED: unable to get local issuer certificate` | 信任的是 `server.crt`，或未设置 `SSL_CERT_FILE` | 改用 `ca.crt` 并设置 `SSL_CERT_FILE` |
| issuer 校验失败 / 无法发现授权服务器 | `RAG_STORE_PUBLIC_URL` 为 `http://` | 改为 `https://` |
| OAuth 回调 `invalid_request: Redirect URI ... not registered` | 客户端登记的回调与 workbench 发送的不一致 | 用 `rag-store-seed-client` 重新登记 |
| `403 ... no read access to milvus_database 'apptest_database'` | 未授权，或授权时使用了 `apptest-database` | 以下划线形式授权 |
| `403 ... no read access to bucket 'x'` | 该桶未授权给此账号 | 添加 `bucket` 授权 |
| `502 upstream_error` | 网关到后端不通 | 在网关机查看 `/v1/health` |
| 大文件下载失败 | workbench 无法连接 MinIO `9000` | 放通 9000，或调大内联上限 |
| token 每小时失效 | access token TTL 为 3600 秒 | 实现 refresh（30 天），不要延长 access 有效期 |

## 9. 安全约定

- workbench 持有的是单个账号的 token，不是后端根凭据。应使用 `member` 账号
  与最小授权，不使用管理员账号。
- `ca.crt` 为公钥，可以分发；`ca.key` 永不离开网关。
- token 等同于权限：不应写入日志、进程参数或提交至仓库。使用环境变量或
  权限为 0600 的配置文件。
- 直连后端会绕过网关的全部控制；不应为简化配置而开放 19530 与 7687。
