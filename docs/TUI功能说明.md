# TUI 功能说明

运维终端 `rag-store-tui` 的操作手册。该终端是网关的客户端，只通过 `/v1`
访问，不直连任何后端，也不在容器镜像内。rag-workbench 接入网关的步骤见
[`rag-workbench接入方法.md`](rag-workbench接入方法.md)，接口细节见
[`API.md`](API.md)。

## 1. 安装

TUI 依赖 `textual` 与 `httpx`，属于 `[tui]` 可选依赖：

```bash
uv pip install -e '.[tui]' --python .venv/bin/python
```

## 2. 身份认证

网关有两种模式，TUI 的 token 来源随之不同。

| 网关模式 | token 来源 |
| --- | --- |
| `dev` | `RAG_STORE_DEV_TOKEN`（在 `dev` 模式下为部署 owner） |
| `oauth` | OAuth 授权码流程取得的 access token；`dev` token 会被拒绝 |

`rag-store-tui --url https://10.63.59.6:8765`（或环境变量
`RAG_STORE_TUI_URL`）启动后进入登录屏，填写网关地址与访问 token；亦可直接
传入 `--token` 或设置 `RAG_STORE_TUI_TOKEN`。TUI 不读取
`RAG_STORE_DEV_TOKEN`，使用 `dev` 模式时需显式转发：

```bash
export SSL_CERT_FILE=$HOME/code/RAG/rag-store/data/pki/ca.crt
export RAG_STORE_TUI_TOKEN=$RAG_STORE_DEV_TOKEN
export RAG_STORE_TUI_URL=https://127.0.0.1:8765
.venv/bin/rag-store-tui
```

`dev` 模式下未设 `RAG_STORE_TUI_TOKEN` 时，登录屏的 token 为空，连接会因
缺少凭据而失败。
### 2.1 证书信任

网关使用自带 CA 的 TLS（`RAG_STORE_TLS=auto`）时，TUI 必须信任该根证书。
TUI 底层的 `httpx` 默认只使用自带的 `certifi` 证书包，不读取系统信任库，
因此需设置 `SSL_CERT_FILE`：

```bash
export SSL_CERT_FILE=$HOME/code/RAG/rag-store/data/pki/ca.crt     # 网关机
```

若同机其他程序需要访问公网站点，`SSL_CERT_FILE` 会替换默认证书包而非追加，
此时应拼接两份证书：

```bash
python3 -c 'import certifi; print(certifi.where())'
cat $HOME/code/RAG/rag-store/data/pki/ca.crt \
    "$(python3 -c 'import certifi; print(certifi.where())')" \
    > ~/ca-combined.pem
export SSL_CERT_FILE=~/ca-combined.pem
```

未设置该变量时，登录屏显示"地址不可达，检查 URL 与网关是否在运行"，与网关
实际状态无关。

`--url` 只能使用证书 SAN 中的地址（`127.0.0.1`、`10.63.59.6`），不能使用
`0.0.0.0`：后者是监听地址，不在 SAN 中，TLS 握手会失败。

### 2.2 登录检查

登录为两步检查：先请求 `/healthz` 确认可达，再请求 `/v1/health` 验证 token。
两者分离使错误指向具体原因。连接成功后状态栏显示网关地址、`auth_mode` 与
连接状态，底部显示三个后端的连通情况。

预填的地址与 token 不会自动登录，需在登录屏按 `Enter` 或点击"连接"。

## 3. 在网关本机启动

```bash
cd ~/code/RAG/rag-store
export SSL_CERT_FILE=$PWD/data/pki/ca.crt
export RAG_STORE_TUI_TOKEN=<access token>
.venv/bin/rag-store-tui --url https://127.0.0.1:8765
```

证书校验为客户端行为，与网关同机亦不豁免。

### 3.1 oauth 模式取 token

TUI 不发起浏览器跳转，`oauth` 模式下需先取得 access token。取 token 使用
仓库中的 [`store_token.py`](store_token.py)：把网关的 `rag-store-ca.crt` 放在
该脚本同目录，然后运行（脚本直接提交同意页表单，无需浏览器）。`--redirect-uri`
须与该 client 在网关登记的回调地址完全一致，下例为 `workbench` 的登记值：

```bash
cd ~/code/RAG/rag-store/docs
cp /path/to/rag-store-ca.crt .
python3 store_token.py --username admin \
  --redirect-uri http://127.0.0.1:1579/oauth/callback
# 提示 password: 输入该账号密码；最后一行输出 access token
```

脚本将 token 打印到标准输出，诊断信息写入标准错误，可直接捕获：

```bash
TOKEN=$(cd ~/code/RAG/rag-store/docs && \
        RAG_STORE_USER=admin RAG_STORE_PASSWORD='<密码>' python3 store_token.py \
        --username admin --redirect-uri http://127.0.0.1:1579/oauth/callback 2>/dev/null)
```

`RAG_STORE_PASSWORD` 会进入 shell 历史，交互输入更安全。

默认只输出 access token。加 `--json` 则输出完整的 token 文档，包含
`refresh_token`，用于需要长期运行的场景：

```bash
cd ~/code/RAG/rag-store/docs
python3 store_token.py --username admin \
  --redirect-uri http://127.0.0.1:1579/oauth/callback --json > /path/to/token.json
chmod 600 /path/to/token.json
```

access token 默认有效期为 1 小时。持有 refresh token（默认 30 天）时可在过期
后换取新 token，无需重新授权：

```bash
curl --cacert ~/code/RAG/rag-store/data/pki/ca.crt -s -X POST \
  https://127.0.0.1:8765/token \
  -d grant_type=refresh_token \
  -d client_id=workbench \
  -d refresh_token="$REFRESH" | jq -r .access_token
```

### 3.2 尚无账号时创建

同意页认证的是网关中的用户账号。若一个账号都没有，页面改为要求管理员密码，
但该路径签发的 token subject 为 `operator`、不具备 admin 角色，无法进入用户
页。首个管理员与普通账号应通过 `dev` 模式创建：`dev` token 为部署 owner，
`POST /v1/users` 直接可用。

```bash
# 1. 切换至 dev 模式并仅绑定回环地址（dev + 非回环会被安全门拒绝启动）
#    .env: RAG_STORE_AUTH_MODE=dev
#          RAG_STORE_GATEWAY_HOST=127.0.0.1
#          RAG_STORE_ALLOW_PUBLIC_BIND=false
.venv/bin/rag-store

# 2. 创建管理员与普通账号
DEV=$RAG_STORE_DEV_TOKEN
CA=data/pki/ca.crt
curl -s -X POST https://127.0.0.1:8765/v1/users --cacert $CA \
  -H "Authorization: Bearer $DEV" -H 'content-type: application/json' \
  -d '{"subject":"admin","role":"admin","password":"<强密码>"}'
curl -s -X POST https://127.0.0.1:8765/v1/users --cacert $CA \
  -H "Authorization: Bearer $DEV" -H 'content-type: application/json' \
  -d '{"subject":"workbench","role":"member","password":"<密码>"}'

# 3. 为普通账号添加资源授权（切回 oauth 后无需再申请 admin token）
curl -s -X PUT https://127.0.0.1:8765/v1/users/workbench/grants --cacert $CA \
  -H "Authorization: Bearer $DEV" -H 'content-type: application/json' \
  -d '{"resource":"bucket","name":"apptest-bucket","write":true}'

# 4. 改回 RAG_STORE_AUTH_MODE=oauth、host=0.0.0.0，重启后按 3.1 取 token
```

亦可直接写库创建账号，适用于 `oauth` 模式下的应急场景。以下命令读取网关配置，
写入其实际使用的数据库（SQLite 或 PostgreSQL），在网关机上执行：

```bash
cd ~/code/RAG/rag-store
.venv/bin/python - <<'PY'
from rag_store.gateway.access import AccessStore
from rag_store.sdk.settings import load_settings

settings = load_settings()
# `settings.database(...)` 返回 RAG_STORE_DATABASE_URL 选定的后端，
# 因此记录落在网关实际读取的位置。
store = AccessStore(settings.database(
    settings.audit_database.with_name("access.sqlite3")))
store.put_user("admin", role="admin", display_name="管理员",
               password="<强密码>")
PY
```

`put_user` 对已存在的 subject 为覆盖语义，可重复执行。该命令仅创建账号，
资源授权仍需通过 `dev` 模式或持有 `rag:admin` 的 token 调用
`PUT /v1/users/{subject}/grants`。

## 4. 远程运行

TUI 为终端程序，没有独立监听端口，也没有浏览器登录入口。远程使用有两种
方式。

### 4.1 方式 A：在网关服务器上运行

通过 SSH 登录服务器，在服务器终端中运行 TUI。token 不离开服务器。

```bash
ssh operator@10.63.59.6
export SSL_CERT_FILE=$HOME/code/RAG/rag-store/data/pki/ca.crt
export RAG_STORE_TUI_URL=https://127.0.0.1:8765
export RAG_STORE_TUI_TOKEN=<access token>
.venv/bin/rag-store-tui
```

### 4.2 方式 B：在本地电脑上运行

TUI 亦可运行在本地电脑并直连网关，前提如下：

1. 本地可访问服务器的 `8765/tcp`；
2. 本地已安装 TUI 与一份 `rag-store-ca.crt`；
3. 本地 `SSL_CERT_FILE` 指向该 `ca.crt`。

```bash
export SSL_CERT_FILE=$HOME/rag-store-ca.crt
rag-store-tui --url https://10.63.59.6:8765
```

`ca.crt` 从服务器获取：

```bash
# 服务器上
rag-store-pki ca-out --copy-to /tmp/rag-store-ca.crt
# 本地电脑
scp operator@10.63.59.6:/tmp/rag-store-ca.crt ~/rag-store-ca.crt
```

### 4.3 两种方式对比

| 项目 | 方式 A（TUI 在服务器） | 方式 B（TUI 在本地） |
| --- | --- | --- |
| 防火墙 | 仅需 SSH | 需向客户端开放 8765 |
| token 位置 | 不离开服务器 | 复制到本机 |
| CA 分发 | 不需要 | 每台客户端各一份 |
| 断线处理 | `tmux` 保持会话 | 本机进程不受影响 |
| 依赖安装 | 服务器安装 `[tui]` | 本机安装 `[tui]` |

### 4.4 终端与窗口

- 终端需使用 UTF-8：`export LANG=C.UTF-8`。
- 窗口过窄时列会被截断；SSH 会话建议至少 100×30。
- 可在 `tmux` / `screen` 中运行，断线重连后通过 `tmux attach` 恢复。

## 5. 页面

标签页按需加载：登录后仅加载当前页，其余在首次切换时加载，以避免一次发起
十余个后端请求。

### 5.1 仪表盘

只读。展示 `/v1/health` 的连接状态、版本、三类后端的连通情况与桶/库列表。

### 5.2 向量

| 读 | 写 |
| --- | --- |
| 集合列表、维度、片段 | 建集合、删集合、删片段 |

左侧选择集合，右侧显示详情与片段。删除集合需键入集合名确认。

### 5.3 对象

| 读 | 写 |
| --- | --- |
| 列举、预览、下载 | 上传、删除 |

- 顶部下拉框选择桶（列表来自 health），支持按前缀过滤。
- 超过 `RAG_STORE_MAX_INLINE_KB` 的对象，预览会提示改用预签名；下载与上传
  的字节不经过网关。
- 若登录账号是 `member` 且其角色未放开 `bucket.url`，预签名响应里没有 `url`，
  TUI 无法直连下载——这是网关的默认隐藏规则，不是 TUI 的故障。用 `admin`
  登录，或由管理员放开该字段（见 [`权限说明.md`](权限说明.md) 第 5.1 节）。
- 删除需键入对象名确认。

### 5.4 图谱

| 读 | 写 |
| --- | --- |
| 搜索、节点、邻居、子图 | — |

支持中文实体名。分页的"加载更多"仅在收到游标时可用。图谱数据归 LightRAG
引擎，TUI 只读。

### 5.5 审计

查询 `GET /v1/audit`，需要 `rag:admin`。可按状态、服务、工具名过滤，返回
条数上限 1000。权限不足时页面显示"需要 rag:admin"，而非空表。

### 5.6 用户

用户与授权管理界面，需要 `rag:admin`。

左侧用户列表：

| 列 | 含义 |
| --- | --- |
| subject | 账号标识 |
| 显示名 | 备注 |
| 角色 | `admin` / `member` |
| 状态 | 启用 / 停用 |

右侧详情（选中用户后）：

- 新建 / 修改：subject、显示名、角色、密码。密码留空表示不修改，不会清空
  已有密码。
- 状态：启用 / 停用。停用会**立即**让该账号已签发的 token 失效（除 `/v1/me`
  外一律 `403`），不需要等 token 过期；重新登录也取不到新 token。
- 授权：选择资源类型（Milvus database / Neo4j database / MinIO bucket）、
  填写名称、选择只读或读写后添加。已授权列表可逐条删除。
- 配额：窗口秒数与次数上限（0 表示不限），保存后即时生效。需网关端
  `RAG_STORE_RATE_LIMIT_ENABLED=true` 才会真正计数，否则保存的配额不生效。
- OAuth 客户端：登记 `client_id`、`redirect_uri`、scopes（逗号分隔），以及
  删除选中项。仅 `oauth` 模式有意义；`dev` 模式显示"dev 模式无 OAuth
  客户端"，不报错。登记写入网关当前配置的数据库（SQLite 或 PostgreSQL），与
  `rag-store-seed-client` 一致，登记后即可登录。

## 6. 键位

| 键 | 作用 |
| --- | --- |
| `r` | 刷新当前可见页 |
| `Tab` / `Shift+Tab` | 切换焦点 |
| `Esc` | 退出（登录屏）或关闭确认框 |
| `Enter` | 在列表中选中 |

删除类操作会弹出确认框，须键入指定文本后按钮才可用。

## 7. 常见问题

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `地址不可达`，但 `curl` 可通 | 未设置 `SSL_CERT_FILE` | 见 2.1 |
| `IP address mismatch ... 0.0.0.0` | `--url` 使用了监听地址 | 改用 `127.0.0.1` 或 `10.63.59.6` |
| `token 无效或已过期` | token 过期（1 小时），或 `oauth` 模式下使用了 `dev` token | 重新取得 token |
| 登录后页面空白 | 标签页首次切入才加载 | 等待，或按 `r` |
| 审计页 / 用户页提示需要 `rag:admin` | 当前 token 无 `rag:admin` 作用域 | 换用带该作用域的 token；`role=admin` 但 token 为只读时同样无法进入 |
| 用户页 / 审计页提示需要 `rag:admin`，账号已为 admin | 所属 OAuth 客户端未登记 `rag:admin` | 网关机执行 `rag-store-seed-client` 补 `--scope rag:admin`（参数为全量覆盖），重新取 token |
| 对象页桶下拉为空 | 登录成功后由 health 填充；为空说明网关未连通 MinIO | 查看仪表盘状态 |
| 上传 / 下载大文件缓慢或失败 | 字节经预签名直连 MinIO，不经过网关 | 检查客户端到 MinIO 的可达性 |
| SSH 断线后 TUI 退出 | 未在 `tmux` 中运行 | 下次在 `tmux` 会话中启动 |
| 中文乱码 | 终端非 UTF-8 | `export LANG=C.UTF-8` |
| `store_token.py` 报 404 | 网关处于 `dev` 模式 | `dev` 模式不注册 `/authorize`，切回 `oauth` |
| `store_token.py` 报 400 `unauthorized_client` | `--client-id` 未在网关登记 | 用 `rag-store-seed-client` 登记该 client |
| `store_token.py` 报 400 `invalid_request` | `--redirect-uri` 与该 client 登记的地址不一致 | 使两者完全一致 |

## 8. 安全约定

- token 等同于账号权限。方式 A 中 token 不离开服务器；方式 B 中 token 复制到
  本机，应注意终端历史（使用 `read -s` 或权限为 0600 的环境变量文件）。
- token 在界面与日志中脱敏为 `***`，TUI 不打印 token。
- 结束 SSH 会话前应退出 TUI（`q`）；`tmux` 会话中保留 TUI 意味着 token 在
  该会话存活期间可用。
- TUI 仅通过 `/v1` 访问，不持有任何后端凭据。
- 不应将 `8765` 直接暴露至公网；远程访问使用 SSH 隧道或限定内网。
