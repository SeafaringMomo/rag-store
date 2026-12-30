# rag-workbench 接入方法

本文描述运行在另一台服务器上的 rag-workbench 如何通过网关访问 Milvus、
MinIO、Neo4j。workbench 不 import `rag_store`，仅持有 base URL 与 token，
通过 `https://10.63.59.6:8765/v1` 访问。TUI 的接入方式见
[`TUI功能说明.md`](TUI功能说明.md)，接口细节见 [`API.md`](API.md)。

## 1. 证书

网关使用自带 CA 的 TLS（`RAG_STORE_TLS=auto`）时，客户端需信任其根证书。
将根证书分发到 workbench 服务器：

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

- 支持的 grant：`authorization_code`、`refresh_token`、
  `urn:ietf:params:oauth:grant-type:device_code`
- 客户端须预先登记（动态注册关闭）。在网关侧登记：

  ```bash
  .venv/bin/rag-store-seed-client --client-id rag-workbench \
    --redirect-uri http://<workbench-host>:<port>/oauth/callback \
    --scope rag:read --scope rag:write --name "RAG workbench"
  ```

  `--redirect-uri` 必须与 workbench 实际发送的值完全一致。回调地址不必能被
  网关主动访问，但 workbench 须能接收该重定向。

workbench 若以常驻服务或 CI 形式运行、没有浏览器，应实现设备码授权
（RFC 8628），无需驱动同意页表单：

```python
# 1. 申请设备码
POST /device_authorization
  client_id=rag-workbench
  scope=rag:read rag:write
# -> device_code、user_code、verification_uri、interval

# 2. 运维在 verification_uri 输入 user_code 并批准（一次性）

# 3. 按 interval 轮询
POST /token
  grant_type=urn:ietf:params:oauth:grant-type:device_code
  device_code=<device_code>
  client_id=rag-workbench
# authorization_pending 表示尚未批准；取得 access_token 与 refresh_token 即完成
```

错误码与轮询规则见 [`API.md`](API.md) 第 3.3 节。该流程签发的 token 与授权码
流程完全等价，subject 为批准它的账号。

调试阶段也可使用仓库中的 [`store_token.py`](store_token.py) 手工取得 token
（用法见 [`TUI功能说明.md`](TUI功能说明.md) 第 3.1 节）；加 `--json` 可同时得到
refresh token。该方式依赖对同意页 HTML 的解析，长期运行应改用设备码授权。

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

- workbench 服务器须能直连 `10.63.59.6:9000`（已配置为可达地址）；
- 该链路不经过网关，不受网关的审计、脱敏与配额约束；
- 预签名 URL 为短时凭据（默认 900 秒），不应缓存。

网络可达性、防火墙规则与最小权限账号的建立步骤见
[`MinIO直连方案.md`](MinIO直连方案.md)。workbench 账号只具备目标 bucket 内的
`GetObject` / `PutObject`，不具备列举与删除权限；删除只能经网关执行。

**注意：`member` 账号默认拿不到预签名 `url`。** 第 4 节建议 workbench 使用
`member` 账号，而 `member` 的模板隐藏了预签名响应里的 `url` 字段（它等同于可
直接读取字节的凭据）。因此以 `member` 身份调用 `/presign` 会得到 200 但响应中
没有 `url`，workbench 会无法完成大对象传输。两种可行做法：

1. **推荐**：workbench 只走内联路径，保持 `member` 账号；把
   `RAG_STORE_MAX_INLINE_KB` 调到业务需要的大小。缺点是大于该值的对象无法读取。
2. 需要预签名直连时，由管理员在网关的 `field_policies` 表为 `member` 角色放开
   `bucket` 资源的 `url` 字段（见 [`权限说明.md`](权限说明.md) 第 5.1 节）。
   这是一项安全取舍：放开后该角色的 presign URL 可直读字节，不受网关审计、
   配额与脱敏约束。不要为了这一点把 workbench 改成 `admin` 账号。

## 7. 网络与防火墙

| 方向 | 端口 | 是否必需 |
| --- | --- | --- |
| workbench → 网关 | `8765/tcp` | 必需 |
| workbench → MinIO | `9000/tcp` | 已开放；预签名上传与下载所需 |
| 任何客户端 → Milvus / Neo4j | `19530` / `7687` | 不应开放 |

Milvus 与 Neo4j 没有 OAuth 层。将其暴露给 workbench 等于绕过网关的鉴权、
审计与脱敏，workbench 也将失去仅凭 token 访问的边界。

## 8. 故障排查

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `CERTIFICATE_VERIFY_FAILED: unable to get local issuer certificate` | 根证书未配置 | 安装 `ca.crt` 并设置 `SSL_CERT_FILE` |
| issuer 校验失败 / 无法发现授权服务器 | `RAG_STORE_PUBLIC_URL` 为 `http://` | 改为 `https://` |
| OAuth 回调 `invalid_request: Redirect URI ... not registered` | 客户端登记的回调与 workbench 发送的不一致 | 用 `rag-store-seed-client` 重新登记 |
| `403 ... no read access to milvus_database 'apptest_database'` | 未授权，或授权时使用了 `apptest-database` | 以下划线形式授权 |
| `403 ... no read access to bucket 'x'` | 该桶未授权给此账号 | 添加 `bucket` 授权 |
| 预签名调用返回 200 但没有 `url` | 当前账号是 `member`，模板隐藏了 `url` | 见第 6 节：改用内联，或为 `member` 放开 `url` 字段；不要改用 `admin` 账号 |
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
