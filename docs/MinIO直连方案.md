# 大对象存取：预签名与 MinIO 直连

本文说明大对象的存取方式。已确定的方案为：预签名 + MinIO 直连，MinIO
端点使用 workbench 可达地址，开放 `9000/tcp`，并为 workbench 建立最小权限的
MinIO 账号。

## 1. 结论

| 事项 | 结论 |
| --- | --- |
| 大对象上传方式 | 网关签发预签名 URL，workbench 直连 MinIO 传输字节 |
| `MINIO_ENDPOINT` | 配置为 workbench 可达的地址（主机名或 IP），不使用回环地址 |
| `9000/tcp` | 对 workbench 所在网段开放，仅此端口 |
| MinIO 账号 | 为 workbench 新建最小权限账号，与网关账号分离 |
| 独立项目 | 不新建。上传能力由预签名 URL 提供，不需要额外代码库 |
| `19530` / `7687` | 不开放。Milvus 与 Neo4j 只允许网关访问 |

## 2. 预签名机制

预签名（presigned URL）是 MinIO/S3 的临时授权方式：持有长期密钥的客户端用该
密钥计算一个带签名与过期时间的 URL，调用方在有效期内以普通 `PUT` / `GET`
访问该 URL，MinIO 校验签名，调用方无需持有密钥。

网关侧流程：

```
workbench ──POST /v1/objects/{key}/presign──▶ 网关（持 MinIO 密钥）
workbench ◀──────── 预签名 URL ───────────────┘
workbench ──PUT 预签名 URL─────────────────▶ MinIO:9000（校验签名）
```

- URL 的签名为单个对象、单个方法授权，不能访问其它 key；
- 有效期为 `RAG_STORE_PRESIGN_TTL`（默认 900 秒）；
- 网关只签发，不转发字节，大文件不经过网关，不占用网关内存与带宽；
- 该链路不在网关的审计、字段脱敏与配额范围内。授权在签发时完成，之后的传输
  网关不可见；
- URL 为短时凭据，不得写入日志、不得长期缓存、不得跨调用方传递。

## 3. 网络配置

### 3.1 `MINIO_ENDPOINT`

`MINIO_ENDPOINT` 同时用于两处：网关连接 MinIO，以及生成预签名 URL 的主机名。
因此它必须是 workbench 可解析、可直连的地址。

| 取值 | 结果 |
| --- | --- |
| `10.63.59.6:9000` | 网关与 workbench 均可使用（当前部署的取值） |
| `127.0.0.1:9000` | 仅与网关同机的调用方可用；远程 workbench 的预签名 URL 不可达 |
| `minio.internal:9000` | 要求 workbench 的 DNS 能解析该名称 |

`MINIO_SECURE=false` 表示直连使用明文 HTTP。若 MinIO 启用 TLS，将其改为
`true`，预签名 URL 的协议随之变为 `https`。

### 3.2 防火墙

| 方向 | 端口 | 规则 |
| --- | --- | --- |
| workbench → 网关 | `8765/tcp` | 必需 |
| workbench → MinIO | `9000/tcp` | 预签名上传与下载所需 |
| 其它来源 → MinIO | 拒绝 | 仅允许 workbench 网段与网关主机 |

应限制为源地址白名单，而不是对全部地址开放。MinIO 的管理控制台端口（默认
`9001/tcp`）不对 workbench 开放。

## 4. MinIO 账号

### 4.1 账号划分

| 账号 | 使用者 | 权限 |
| --- | --- | --- |
| 网关账号（`MINIO_ACCESS_KEY`） | 网关进程 | 该 bucket 的读写、列举、删除与预签名 |
| workbench 账号 | workbench 进程 | 该 bucket 内对象的读取与写入，不可列举、不可删除 |

两个账号的密钥分别保存在各自部署环境中，不交叉、不共享。workbench 账号的
密钥不得放入网关的 `.env`，网关账号的密钥不得下发给 workbench。

### 4.2 最小权限策略

workbench 账号只绑定以下策略，作用域限定为单个 bucket：

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["s3:GetObject", "s3:PutObject"],
      "Resource": ["arn:aws:s3:::apptest-bucket/*"]
    }
  ]
}
```

策略说明：

- 不授予 `s3:ListBucket`：账号只能按已知 key 读写，不能枚举 bucket 内容；
- 不授予 `s3:DeleteObject`：删除只能经网关执行，保留审计记录；
- 不授予 `s3:*` 与桶管理动作（`s3:CreateBucket`、`s3:DeleteBucket`、
  `s3:PutBucketPolicy` 等）；
- `Resource` 只包含目标 bucket 的对象路径，不包含 bucket 本身，也不包含
  `*`。

### 4.3 建立账号

以下命令在可访问 MinIO 的主机上执行，`mc` 为 MinIO 客户端，命令形式以最近
版本为准（旧版本的策略子命令为 `mc admin policy add`）。策略内容保存为
`workbench-upload.json`。

```bash
# 1. 配置管理员别名（使用管理密钥执行一次）
mc alias set local http://10.63.59.6:9000 <管理密钥ID> <管理密钥>

# 2. 建立账号
mc admin user add local workbench <强随机密钥>

# 3. 创建策略
mc admin policy create local workbench-upload workbench-upload.json

# 4. 绑定策略
mc admin policy attach local workbench-upload --user workbench

# 5. 验证：可写已知 key，不可列举
mc cp ./probe.bin local/apptest-bucket/probe/upload.bin     # 成功
mc ls local/apptest-bucket                                  # AccessDenied
mc rm local/apptest-bucket/probe/upload.bin                 # AccessDenied
```

密钥长度不少于 32 个字符，随机生成，只保存在 workbench 的部署环境变量中。

### 4.4 凭据在 workbench 侧的使用

若 workbench 仅通过预签名 URL 传输，则不需要该账号的密钥：URL 已包含授权。
账号的用途是 workbench 需要自行发起请求时使用，例如分块上传、失败重试或独立
的下载流程。此时在 workbench 侧配置：

```
MINIO_ENDPOINT=10.63.59.6:9000
MINIO_ACCESS_KEY=workbench
MINIO_SECRET_KEY=<强随机密钥>
MINIO_SECURE=false
MINIO_BUCKET=apptest-bucket
```

变量名与网关一致，但取值是 workbench 账号，不是网关账号。

## 5. 两条路径的分工

| 场景 | 路径 | 使用的凭据 |
| --- | --- | --- |
| 小于 `RAG_STORE_MAX_INLINE_KB`（默认 1024 KB）的对象 | `PUT /v1/objects/{key}`，base64 内联 | 网关 token |
| 超过内联上限的上传 | `POST /v1/objects/{key}/presign`（`method=PUT`），再 `PUT` 该 URL | 预签名 URL |
| 大对象下载 | `POST /v1/objects/{key}/presign`（`method=GET`），再 `GET` 该 URL | 预签名 URL |
| workbench 自行管理传输（分块、重试） | 直连 MinIO | workbench 账号 |

> **role 为 `member` 的调用方默认拿不到预签名 URL。** 预签名响应里的 `url` 是
> 可直读字节的凭据，网关模板对 `member` 隐藏它（`admin` 不受影响）。所以
> 上方「预签名」两行要求调用方是 `admin`，或管理员已为 `member` 角色在
> `field_policies` 表放开 `bucket.url`（见 [`权限说明.md`](权限说明.md) 第 5.1
> 节）。放开这一字段等于把直连能力授予该角色，属于安全决策而非配置便利。

内联路径受 `RAG_STORE_MAX_INLINE_KB` 与请求体上限 `RAG_STORE_MAX_BODY_MB`
共同约束，且 base64 使体积增大约三分之一。超过上限时网关返回
`413 payload_too_large`，`detail.presign_endpoint` 给出对应的预签名端点。

## 6. 安全约束

1. 预签名 URL 视为凭据：不得写入应用日志，不得在错误信息中回显，不得存入
   长期缓存或数据库。
2. 过期时间保持默认 900 秒。确需延长时，同时评估 URL 泄漏的影响窗口。
3. workbench 账号不具备删除权限，删除操作只能经网关的
   `DELETE /v1/objects/{key}` 执行，该调用写入审计。
4. `MINIO_ENDPOINT` 使用内网地址，不映射到公网。若必须跨公网，先经 VPN 或
   反向代理，并启用 `MINIO_SECURE=true`。
5. 网关账号与 workbench 账号的密钥分别轮换；轮换 workbench 账号不影响网关
   签发的 URL 之外的服务。
6. 网关层次的第一道防线是**隐藏 `url` 字段**：`member` 默认拿不到预签名 URL。
   为 `member` 放开 `bucket.url` 是一项显式决定，应记录在部署说明中，并定期
   复核是否仍有必要——一旦放开，持有该 URL 的一方即可绕过网关的全部控制。

## 7. 验证清单

| 检查项 | 预期结果 |
| --- | --- |
| `curl -k https://10.63.59.6:8765/healthz` | `200` |
| 在 workbench 上 `curl http://10.63.59.6:9000/minio/health/live` | `200` |
| `POST /v1/objects/{key}/presign` 返回的 URL 主机名 | 等于 `MINIO_ENDPOINT` |
| `POST /v1/objects/{key}/presign` 的响应来自 `member` 账号 | 无 `url` 字段（除非已放开 `bucket.url`） |
| 用返回的 URL 执行 `PUT` | `200`，对象大小与源文件一致 |
| 用 workbench 账号执行 `mc ls` | `AccessDenied` |
| 用 workbench 账号执行 `mc rm` | `AccessDenied` |

验证完成后删除探测对象。
