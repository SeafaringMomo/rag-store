# 通过 SSH 远程登录 TUI

场景：网关跑在 `10.63.59.6`，你从自己的电脑（Windows/macOS/Linux）SSH 到
**存 `rag-store` 的那台服务器**，然后在那台服务器的终端里启动
`rag-store-tui`，用它管理网关。

TUI 是一个终端程序，不是 Web 服务：**它没有自己的监听端口，也没有"从
浏览器登录"的入口**。所谓"远程登录 TUI"，就是 SSH 到某台机器，在那台机器
的终端里运行它。本文给出两种方式：

- **方式 A（推荐）**：TUI 跑在 store 服务器上，SSH 的终端直接显示它。
- **方式 B**：TUI 跑在你自己的电脑上，对网关服务器直连 `8765`。

---

## 一、方式 A：SSH 进服务器，在服务器上跑 TUI

### 1. SSH 登录

```bash
ssh operator@10.63.59.6
```

需要 TUI 所在机器上有 Python 3.12 环境和仓库。如果 TUI 还没装：

```bash
cd ~/code/RAG/rag-store
uv venv --python 3.12
uv pip install -e '.[tui]' --python .venv/bin/python
```

### 2. 信任网关证书（每次 SSH 会话都要做）

证书校验是客户端行为，"同机"不豁免：TUI 底层的 `httpx` 默认只信自带的
`certifi`，不认识网关的私有 CA。在本机直接指向仓库里的根证书：

```bash
export SSL_CERT_FILE=$HOME/code/RAG/rag-store/data/pki/ca.crt
```

> 不设这个变量，登录屏会显示 **"地址不可达，检查 URL 与网关是否在运行"**
> ——网关明明在跑，错误却指向网络。这是最常见的误判。

### 3. 取一个 access token

先看模式：`RAG_STORE_AUTH_MODE=dev` 时**不需要**下面任何 OAuth 步骤，直接用
`RAG_STORE_DEV_TOKEN`，并且它在 `dev` 模式下是部署 owner（全部 scope、所有
库/桶免授权），用户页/审计页也能进。

**dev 模式**

```bash
export SSL_CERT_FILE=$HOME/code/RAG/rag-store/data/pki/ca.crt
export RAG_STORE_TUI_TOKEN=$RAG_STORE_DEV_TOKEN   # dev token
export RAG_STORE_TUI_URL=https://127.0.0.1:8765
.venv/bin/rag-store-tui
```

注意 TUI **不读 `RAG_STORE_DEV_TOKEN`**，它只认 `RAG_STORE_TUI_TOKEN`（或
`--token`）；上文的赋值是显式转发，别指望省略。

**oauth 模式**

TUI 不弹浏览器，要先把 token 换好。两种做法：

**用 store_token.py（推荐，一次一小时）**

在服务器上跑 `tui_oauth/store_token.py`（脚本会把同意页的表单直接提交，
不需要浏览器）：

```bash
cd ~/code/RAG/tui_oauth      # 这里有 store_token.py 和 rag-store-ca.crt
python3 store_token.py --username admin
# 提示 password: 输入该账号密码；成功后最后一行就是 token
```

脚本把 token 打印到 stdout、诊断信息到 stderr，所以可以直接捕获：

```bash
TOKEN=$(cd ~/code/RAG/tui_oauth && \
        RAG_STORE_USER=admin RAG_STORE_PASSWORD='你的密码' python3 store_token.py 2>/dev/null)
```

（`RAG_STORE_PASSWORD` 会出现在 shell 历史里；交互输入更安全。）

**还没有管理员账号时：用 dev 模式建号（推荐）**

`dev` 模式的 dev token 是部署 owner，`POST /v1/users` 直接可用——这是建第一个
管理员和普通账号的正路，不需要任何已有 token：

```bash
# 1. 网关切到 dev 并只绑回环（dev + 0.0.0.0 会被安全门拒绝启动）
#    .env: RAG_STORE_AUTH_MODE=dev  RAG_STORE_GATEWAY_HOST=127.0.0.1
#          RAG_STORE_ALLOW_PUBLIC_BIND=false
.venv/bin/rag-store          # 重启

# 2. 建管理员和普通账号
DEV=$RAG_STORE_DEV_TOKEN
CA=data/pki/ca.crt
curl -s -X POST https://127.0.0.1:8765/v1/users --cacert $CA \
  -H "Authorization: Bearer $DEV" -H 'content-type: application/json' \
  -d '{"subject":"admin","role":"admin","password":"强密码"}'
curl -s -X POST https://127.0.0.1:8765/v1/users --cacert $CA \
  -H "Authorization: Bearer $DEV" -H 'content-type: application/json' \
  -d '{"subject":"workbench","role":"member","password":"另一个密码"}'
# 顺手给普通账号加授权（切回 oauth 后就不用再要一个 admin token）
curl -s -X PUT https://127.0.0.1:8765/v1/users/workbench/grants --cacert $CA \
  -H "Authorization: Bearer $DEV" -H 'content-type: application/json' \
  -d '{"resource":"bucket","name":"apptest-bucket","write":true}'

# 3. 改回 RAG_STORE_AUTH_MODE=oauth、host=0.0.0.0，重启，再走上面的 store_token.py
```

也可以完全不开网关，直接写库（适合 oauth 模式下的应急建号）：

```bash
cd ~/code/RAG/rag-store
.venv/bin/python - <<'PY'
from rag_store.gateway.access import AccessStore
from rag_store.sdk.settings import load_settings
AccessStore(load_settings().audit_database.with_name("access.sqlite3")).put_user(
    "admin", role="admin", display_name="管理员", password="换成强密码")
PY
```

`put_user` 对已存在的 subject 是覆盖语义，重复执行安全。但**授权仍要用
`dev` 模式或一个 `rag:admin` token 去调 `PUT /v1/users/{subject}/grants`**——
本机命令只负责账号，不负责授权。

**用 refresh token 续期（不重登）**

access token 默认 1 小时。如果保存了 refresh token（默认 30 天），过期时
在服务器上换新的，不必重新走授权：

```bash
curl --cacert ~/code/RAG/rag-store/data/pki/ca.crt -s -X POST \
  https://127.0.0.1:8765/token \
  -d grant_type=refresh_token \
  -d client_id=workbench \
  -d refresh_token="$REFRESH" | jq -r .access_token
```

### 4. 启动 TUI

```bash
cd ~/code/RAG/rag-store
export RAG_STORE_TUI_URL=https://127.0.0.1:8765
export RAG_STORE_TUI_TOKEN="$TOKEN"
.venv/bin/rag-store-tui
```

或者显式传参：

```bash
.venv/bin/rag-store-tui --url https://127.0.0.1:8765 --token "$TOKEN"
```

**地址用 `127.0.0.1` 或 `10.63.59.6`，不能是 `0.0.0.0`**。`0.0.0.0` 是网关
的**监听**地址，不在证书 SAN 里，连它会报
`IP address mismatch, certificate is not valid for '0.0.0.0'`。

登录屏出现后按 **Enter**（预填的地址和 token 不会自动登录）：
先 `/healthz` 判可达，再 `/v1/health` 判 token。连上后状态栏：

```
rag-store  https://127.0.0.1:8765  oauth  ✓ 已连接
vector ✓  object ✓  graph ✓  mode oauth  r 刷新
```

页面与键位见 [`TUI功能说明.md`](TUI功能说明.md)。

### 5. 中文显示与窗口

- 终端需 UTF-8：`export LANG=C.UTF-8`。
- 窗口太窄时 TUI 会截断列；SSH 会话建议至少 100×30。
- `tmux` / `screen` 里运行没问题，断线重连后 TUI 仍在（`tmux attach`）。

---

## 二、方式 B：TUI 跑在自己电脑上，直连网关

如果不想在服务器上装 TUI 的依赖，可以在自己的电脑上跑，让它连
`https://10.63.59.6:8765`。前提：

1. 本机能访问服务器的 `8765/tcp`（`ufw allow 8765` 已在服务器上执行过）；
2. 本机装有 TUI 与一份 `rag-store-ca.crt`；
3. 本机设置 `SSL_CERT_FILE` 指向那份 `ca.crt`。

```bash
# 你自己的电脑
export SSL_CERT_FILE=$HOME/rag-store-ca.crt
rag-store-tui --url https://10.63.59.6:8765
# token 从方式 A 第 3 步换好，复制过来
```

`ca.crt` 从服务器取：

```bash
# 服务器上
rag-store-pki ca-out --copy-to /tmp/rag-store-ca.crt
# 你的电脑上
scp operator@10.63.59.6:/tmp/rag-store-ca.crt ~/rag-store-ca.crt
```

**不要用 `server.crt` 代替 `ca.crt`**：Python 的 `ssl`/`httpx` 会报
`unable to get local issuer certificate`。

---

## 三、两种方式的取舍

| | 方式 A（TUI 在服务器） | 方式 B（TUI 在本机） |
| --- | --- | --- |
| 防火墙 | 只需 SSH | 需对客户端开放 8765 |
| token 在哪 | 不离开服务器 | 复制到本机 |
| CA 分发 | 不需要 | 每台客户端一份 |
| 断线 | `tmux` 保持会话 | 本机进程不受影响 |
| 依赖 | 服务器装 `[tui]` | 本机装 `[tui]` |

单人运维、只想排查服务器时，方式 A 更省事，token 也不用离开服务器。

---

## 四、常见问题

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| `地址不可达`（但 `curl` 能通） | 没设 `SSL_CERT_FILE` | 第一节第 2 步 |
| `IP address mismatch ... 0.0.0.0` | `--url` 写成了监听地址 | 改用 `127.0.0.1` / `10.63.59.6` |
| `token 无效或已过期` | token 过期（1 小时），或用了 dev token | 重新取 |
| 用户页/审计页提示需要 `rag:admin` | `workbench` 客户端未登记该 scope | 网关机 `rag-store-seed-client` 补 `--scope rag:admin`（全量覆盖），重取 |
| SSH 断线后 TUI 死了 | 没在 `tmux` 里运行 | 下次 `tmux new -s tui` 后启动 |
| 中文乱码 | 终端非 UTF-8 | `export LANG=C.UTF-8` |
| `store_token.py` 报 404 | 网关在 `dev` 模式 | `dev` 模式没有 `/authorize`，切回 `oauth` |
| `store_token.py` 报 `authorization code does not exist` | code 120 秒过期 | 新版脚本直接提交表单，不会出现；重启网关进程 |

---

## 五、安全

- token 等于账号权限。方式 A 里它不离开服务器；方式 B 里从服务器复制到
  本机，注意终端历史（用 `read -s` 或环境变量文件）。
- 关闭 SSH 时退出 TUI（`q`）；`tmux` 会话里留着等于 token 一度可用。
- 不要把 `8765` 直接暴露到公网。远程用 SSH 隧道或只允许内网访问。
