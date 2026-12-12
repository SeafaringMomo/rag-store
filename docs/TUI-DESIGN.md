# rag-store TUI 设计

> 状态：**已定稿，待实施**。本文是实施依据，不含代码。
> 对应 rag-store `0.2.0`；接口契约以 `docs/API.md` 为准。
> 环境已验证：`textual 8.2.8`、`httpx 0.29.0`（2026-12-11 实测导入通过）。

---

## 1. 为什么是 TUI

先说清定位，免得后面每个决定都要重新论证一遍。

**TUI 解决的是"没有浏览器，或要在服务器上直接排查"的场景。** 浏览器里看数据、看图谱、预览文件，WebUI 明显更好——但网关镜像里没有 Node，而网关本身是 token 签发方，把前端 JS 塞进签发 token 的 origin 是安全上的坏主意。

所以分工是：

| 需求 | 手段 |
| --- | --- |
| 业务人员看文档、看图、问答 | workbench WebUI（已有） |
| 运维在服务器上查状态、翻审计、清测试数据 | **TUI** |
| 浏览器里快速看只读状态 | 后续可选的服务端渲染页（不在本文范围） |

TUI 不追求好看，追求的是：**能连、能看、能安全地做少量操作，且每一步都进审计。**

---

## 2. 核心决策：TUI 是 REST 客户端

整个设计里唯一真正重要的取舍。

**决策：TUI 一律通过 `/v1` HTTP 调用，绝不 import `rag_store.vector/object/graph`。**

| 进程内直连的后果 | |
| --- | --- |
| 绕过 `_RestAuthMiddleware` | 终端里不需要 token，权限模型形同虚设 |
| 绕过 `_audit()` | 审计表看不到 TUI 做的事，无法对账 |
| 绕过 scope 检查 | `rag:read` 凭据也能删数据 |
| 需要后端凭据 | 操作者得拿到 Milvus/MinIO/Neo4j 密码 |

走 REST 以后，TUI 就是"另一个客户端"，和 workbench 并列，共享同一套鉴权、scope、审计。这个约束比任何 UI 细节都重要。

---

## 3. 架构

```
┌───────────────────────────────────────────────────┐
│ rag_store/tui/                                    │
│   app.py        Textual App，持有 client 与状态   │
│   client.py     唯一 HTTP 出口（httpx.AsyncClient）│
│   models.py     复用 rag_store.*.contracts        │
│   config.py     连接设置（url / token）           │
│   screens/      dashboard vector object graph audit│
│   widgets/      backend_card confirm_dialog …     │
│   app.tcss      样式                             │
└───────────────────────┬───────────────────────────┘
                        │ HTTP /v1  (Bearer token)
                        ▼
┌───────────────────────────────────────────────────┐
│ rag-store gateway（独立进程，本设计不修改它）      │
└───────────────────────────────────────────────────┘
```

**唯一 HTTP 出口原则**：屏幕代码不直接碰 `httpx`。好处是错误处理只有一处、测试只 mock 一处、将来换传输也只改一处。

**models.py 复用 `rag_store.vector.contracts` 等已有 pydantic 模型**，不另写 DTO。契约一变，TUI 立刻在导入期报错，而不是运行时 `KeyError`。

---

## 4. 依赖与打包

```toml
[project.optional-dependencies]
tui = ["textual>=8,<9", "httpx>=0.27,<1"]
tui-test = ["rag-store[tui]", "pytest-asyncio>=0.24"]

[project.scripts]
rag-store-tui = "rag_store.tui.app:main"
```

`[tool.setuptools] packages` 需追加 `rag_store.tui`、`rag_store.tui.screens`、`rag_store.tui.widgets`。

**约束：**

- `textual` / `httpx` **不进默认依赖**，容器镜像不装（`Dockerfile` 里 `pip install .` 不会带 extra）
- `[tui]` 不在镜像里，也就不会把 `rich`、`markdown-it-py` 等带进生产容器
- 实施前需执行：`uv pip install -e '.[tui-test]' --python .venv/bin/python`

**版本下限说明**：`textual>=8` 是实测过的版本（8.2.8）。`work` 装饰器在 `from textual import work`，**不在** `textual.worker` 下——这是个容易写错的地方，已在 §13 记录。

---

## 5. 连接与认证

### 5.1 配置来源

TUI 是客户端，**不读网关的 `.env`**。读取顺序：

1. 命令行：`--url`、`--token`
2. 环境变量：`RAG_STORE_TUI_URL`、`RAG_STORE_TUI_TOKEN`
3. 启动时的登录屏

**不复用** `RAG_STORE_GATEWAY_HOST/PORT`：那是网关的绑定地址。容器里它是 `0.0.0.0`，当连接地址是错的。

### 5.2 两种认证模式

| 网关 `auth_mode` | TUI 行为 |
| --- | --- |
| `dev` | 从 `RAG_STORE_TUI_TOKEN` 或登录屏取 token，`GET /v1/health` 校验 |
| `oauth` | **只支持粘贴已有 access token**，见 §11 开放问题 1 |

OAuth 模式现状（实测）：`client_registration_options.enabled=False`，且没有任何命令能写 `oauth_clients` 表，**拿不到 client_id**，授权码流程发不起来。TUI 不做浏览器跳转——打断交互，且回调地址需预注册。token 过期时提示用户刷新后重新粘贴。

### 5.3 启动自检（顺序很重要）

```
GET /healthz        （免鉴权）
  ↓ 失败 → "地址不可达：<url>"，停在登录屏
GET /v1/health      （验证 token）
  ↓ 401  → "token 无效或过期"
  ↓ 200  → 进入应用，并记住 auth_mode、version、protocols
```

分两步是为了让用户知道**是地址错了还是 token 错了**，而不是笼统地"连不上"。

---

## 6. 错误处理契约

`/v1` 所有错误（含 401）都是同一个 `ErrorBody`，TUI 只需一个解析分支：

```python
{"error": str, "message": str, "detail": Any | None}
```

| HTTP | `error` | TUI 表现 |
| --- | --- | --- |
| 401 | `invalid_token` | 回到登录屏，保留当前页面状态 |
| 403 | `insufficient_scope` | 按钮置灰 + 状态栏显示缺少的 scope |
| 404 | `not_found` | **行内提示，不弹窗**（对象被别人删掉是常态） |
| 413 | `payload_too_large` | 自动改走 presign（见下） |
| 422 | `invalid_request` | 表单字段标红，显示 `message` |
| 502 | `upstream_error` | 顶部横幅，**不清空当前视图** |

### 413 必须自动化

`GET /v1/objects/{key}` 超内联上限时：

```json
{"error": "payload_too_large",
 "detail": {"size": 2097152, "max_inline_bytes": 1048576,
            "presign_endpoint": "/v1/objects/probe/big.bin/presign"}}
```

TUI 拿到 `detail.presign_endpoint` 直接 POST 换 URL、流式落盘，**不提示用户手动操作**。接口已经提供了出路，不用掉它就是在给自己造麻烦。

### 502 不清空视图

后端抖动不该让运维丢失当前浏览位置。横幅显示错误，列表保持不动。

### 连接错误（非 HTTP 错误）

`httpx.ConnectError` / `TimeoutException` 单独处理：状态栏变"离线"，顶部横幅给出目标地址。**不要**把它和 502 混为一谈——一个是网络，一个是后端。

---

## 7. 界面设计

### 7.1 布局

```
┌ rag-store  http://127.0.0.1:8765  dev  ✓ 已连接 ─────────┐
│ 1仪表盘  2向量  3对象  4图谱  5审计                      │ ← TabbedContent
├──────────────────────────────────────────────────────────┤
│                                                          │
│                    当前页内容                            │
│                                                          │
├──────────────────────────────────────────────────────────┤
│ vector ✓  object ✓  graph ✓   rag:read rag:write  12:30  │ ← 状态栏
└──────────────────────────────────────────────────────────┘
```

底部状态栏：三个后端实时健康 + 当前凭据 scope + 最后刷新时间。健康状态来自最近一次 `/v1/health`，**不是**每秒轮询（避免把网关打满），由 `r` 键或定时 30s 刷新。

### 7.2 快捷键

| 键 | 作用 |
| --- | --- |
| `q` | 退出（有未完成上传时确认） |
| `r` | 刷新当前页 |
| `/` | 聚焦搜索/过滤框 |
| `Enter` | 打开选中项 |
| `1`–`5` | 跳页 |
| `?` | 帮助 |
| `Ctrl+P` | 命令面板 |

**危险操作只出现在命令面板里，以完整名称呈现，不绑单键。** 避免误触是本条的唯一目的。

### 7.3 仪表盘（P0）

数据来自 `GET /v1/health`：

```
┌ Milvus ──────────────┐ ┌ MinIO ───────────────┐ ┌ Neo4j ───────────────┐
│ ✓ connected          │ │ ✓ connected          │ │ ✓ connected          │
│ http://10.63.59.6    │ │ 10.63.59.6:9000      │ │ bolt://10.63.59.6    │
│ db apptest-database  │ │ bucket apptest-bucket│ │ workspace base       │
│ 集合 7 个            │ │ bucket_ready true    │ │ 节点 0 / 关系 0      │
└──────────────────────┘ └──────────────────────┘ └──────────────────────┘
```

要点：

- 任一后端 `status=error` 时卡片变红并显示 `error` 原文（截断 200 字符）
- **`object.bucket_ready=false` 必须醒目**：此时所有写操作都会 404，是当前最容易踩的坑
- 整体 `status` 直接用接口给的，不自己重算
- 同时显示 `version`、`auth_mode`、`/healthz` 的 `protocols`（REST 开没开、MCP 开没开）

### 7.4 向量页

```
┌ 集合 ─────────────────┬ 详情 ──────────────────────────┐
│ apptest_collection    │ 名称 apptest_collection        │
│ chunks_bge_m3_1024d   │ 维度 1024  行数 128  已加载 ✓  │
│ entities_bge_m3_1024d │ 字段 id, doc_id, content, ...  │
└───────────────────────┴────────────────────────────────┘
```

| 操作 | 接口 | 阶段 |
| --- | --- | --- |
| 列集合 | `GET /v1/vector/collections` | P1 |
| 集合详情 | `GET /v1/vector/collections/{c}` | P1 |
| 文档片段列表 | `GET .../documents/{d}/chunks` | P1 |
| 创建集合 | `POST /v1/vector/collections` | P4 |
| 删除片段 | `DELETE .../documents/{d}` | P4 |
| 删除集合 | `DELETE /v1/vector/collections/{c}` | P4 |

**不做语义搜索。** `chunks_search` 需要 `query_vector`（base64 float32），TUI 里没有 embedding 模型。联调想看数据长什么样，`chunks_list` 足够。留一个"粘贴 base64 向量"的输入框作为后备即可。

**不做 `chunks_upsert`。** 写入需要向量，不是 TUI 该做的事。

**删除集合的确认方式**：

```
⚠ 删除集合 apptest_collection 及其全部 128 行向量，不可恢复。
  请输入集合名以确认： [                        ]
                                              [取消] [删除]
```

必须完整打出集合名才启用按钮。这是不可逆操作，单个"是/否"不够。

### 7.5 对象页

```
┌ bucket [apptest-bucket ▾]  前缀 [documents/    ]  [刷新] ┐
├───────────────────────────────────────────────────────────┤
│ 类型  键                          大小     修改时间      │
│ 📄    documents/d1/报告.pdf       2.1 MB   12-11 10:22   │
│ 📄    documents/d1/report.md      8.3 KB   12-11 10:20   │
└───────────────────────────────────────────────────────────┘
```

| 操作 | 接口 | 阶段 |
| --- | --- | --- |
| 列举 | `GET /v1/objects?prefix=&bucket=&limit=` | P2 |
| 预览 / 下载 | `GET /v1/objects/{key}`（413 → presign） | P2 |
| 元信息 | `HEAD /v1/objects/{key}` | P2 |
| 上传小对象 | `PUT /v1/objects/{key}`（base64） | P4 |
| 上传大对象 | `POST .../presign`（PUT）→ 直传 | P4 |
| 删除对象 | `DELETE /v1/objects/{key}` | P4 |
| 删除前缀 | `DELETE /v1/objects?prefix=` | P4 |
| 建 bucket | `POST /v1/objects/buckets` | P4 |

要点：

- **bucket 下拉来自 `GET /v1/health` 的 `object.buckets`**，不硬编码
- **上传前检查 bucket 存在**：接口已不再自动建 bucket，写不存在的 bucket 返回 404。选中不存在的 bucket 时上传按钮应禁用并提示"先建 bucket"，而不是让用户点一下吃个 404
- 预览按 `content_type` 分派：文本直显、JSON 格式化、图片提示改用下载、二进制显示前 4KB 十六进制
- **删除前缀必须先 GET 一次拿到 `count`**，确认框里显示"将删除 N 个对象"

### 7.6 图谱页

```
┌ 搜索 [                    ]  workspace base ─────────────┐
├ 实体 ─────────────────────┬ 邻居 ───────────────────────┤
│ 报告.pdf                  │ → 吞吐量        优于基线    │
│ 吞吐量                    │ ← 年度报告      含          │
└───────────────────────────┴─────────────────────────────┘
```

接口：`graph/search`、`graph/nodes`、`graph/nodes/{id}`、`.../neighbors`、`.../subgraph`。

- `entity_id` 允许 Unicode，**输入框不能做 ASCII 过滤**（中文实体名是常态）
- 分页用 `cursor`，底部显示 `truncated` 与"加载更多"
- 子图以缩进树呈现，标注 `depth`（终端里力导向图不可行，不勉强）
- **不提供图谱写入/删除**：那是 LightRAG 引擎的职责，TUI 改了会和引擎状态不一致

### 7.7 审计页（P5，依赖开放问题 2）

见 §8。

---

## 8. 审计页：需要先补一个接口

**现状（实测）**：`AuditLog.recent()` 存在，但 `/v1` 上**没有审计查询路由**。所以 TUI 无法通过 HTTP 拿到审计。

| 方案 | 优点 | 缺点 |
| --- | --- | --- |
| A. TUI 直读 SQLite | 不改网关 | 只本机可用；容器里文件在 `/data` 卷；绕过 HTTP 层 |
| B. 新增 `GET /v1/audit`（`rag:admin`） | 与其余接口一致；容器可用 | 需改网关 |
| **C. B 为主，A 作本地降级** | 覆盖两种部署 | 稍多工作 |

**建议 C，先做 B。** 契约：

```
GET /v1/audit?limit=100&status=error&tool=object_put&server=object
→ {"count": 3, "entries": [{created_at, server, tool, status, latency_ms,
                            client_id, subject, scope, target, error}]}
```

- 需要 `rag:admin`（审计含所有调用方身份，比 `rag:read` 敏感）
- 只读；`limit` 上限 1000；**不回传 `detail`**（可能含调用方数据）
- 加了这条路由，`docs/API.md` 要加一节，`test_api_document_lists_every_route` 会强制这一点

**这是本设计唯一需要修改网关的部分。** 不做 B 的话，审计页按 A 实现，并在容器部署时显示"不可用，请 `docker exec` 查看"。

---

## 9. 异步与并发

Textual 是异步的，但 HTTP 可能很慢（Milvus 冷启动可达数十秒）。

- 所有网络调用用 `from textual import work` 的 `@work` 装饰器（**注意导入路径，见 §13**）
- 每页维护 `loading` 标志，请求期间禁用触发按钮
- 超时分级：健康 5s / 列举 10s / 搜索 30s / 上传 300s
- 切换页面时取消未完成任务（`asyncio.Task.cancel`），否则旧页结果会串到新页
- 上传要显示进度（`ProgressBar`），300s 的超时里没有进度等于卡死

---

## 10. 安全

- **token 只在内存**：不写配置文件、不进日志
- **错误信息里把 token 替换成 `***`**
- **危险操作清单**（必须二次确认）：
  - 删除集合（输入集合名）
  - 删除前缀（显示影响数量）
  - 建 bucket（建了没有删除接口，要慎重）
- **不提供**改配置、重启服务、清空审计的入口

---

## 11. 开放问题

| # | 问题 | 建议 |
| --- | --- | --- |
| 1 | OAuth 模式下怎么登录？当前无 client 预置工具，动态注册关闭 | 第一版只支持粘贴 token；`seed-client` 作为独立后续项 |
| 2 | 审计页选 A 还是 B？ | B（新增 `/v1/audit`），见 §8 |
| 3 | TUI 要不要进容器？ | 不进。如需要，做单独镜像 tag |
| 4 | 要不要向量搜索？ | 第一版不做，只做 `chunks_list` |
| 5 | 多网关 profile？ | 第一版不做 |

---

## 12. 分期

| 阶段 | 内容 | 交付判据 | 状态 |
| --- | --- | --- | --- |
| P0 | `client.py` + 自检 + 仪表盘 | 能连真实网关并正确显示三种后端状态 | ✅ |
| P1 | 向量页（只读） | 能浏览集合与文档片段 | ✅ |
| P2 | 对象页（只读 + 下载） | 能浏览、预览、下载大对象（走 413→presign） | ✅ |
| P3 | 图谱页（只读） | 能搜索、看邻居与子图 | ✅ |
| P4 | 写操作 | 删除、创建、上传，全部带确认 | ✅ |
| P5 | 审计页 | 需要 `GET /v1/audit`（已实现） | ✅ |

P0 完成即可在真实环境跑，不必等全部做完。

### 落地时的两个设计调整

**1. 新增 `GET /v1/audit`（`rag:admin`）。** 原设计的开放问题 2 已按推荐方案解决：
网关加路由，而不是让 TUI 直接读 SQLite。理由没变——直接读文件绕开了
`_RestAuthMiddleware` 与 scope 检查，和"TUI 只走 REST"这条底线冲突。该路由
**不回传 `detail` 列**（可能含调用方数据），只回传"发生了什么"。

**2. 标签页按需加载。** 一开始五个页面在登录后全部刷新，实测会一次打出十几个
后端调用（含两次全量对象列举），而操作员可能一个都不看。现在改为：登录后只
加载当前页，其余在**首次切到该标签页**时加载（`TabActivated`）。`r` 键刷新
当前页，语义统一。

---



## 13. 实施记录（Textual 8.2.8 实测）

P0 实施时踩到的坑，记下来免得重犯：

**1. `work` 的导入路径。**

```python
from textual import work          # ✅
# from textual.worker import work  # ❌ ImportError
```

**2. `Screen` 不能嵌套。** 这是最严重的一个：把 `DashboardScreen(Screen)` 放进
`TabPane` 里，它会被布局成 **0×0**，屏幕上什么都不显示，而"widget 存在吗"这类
断言依然全部通过。**页面用 `Container`，只有登录表单用 `Screen`。**

**3. `TabbedContent` 默认高度是内容高度。** 不写 `TabbedContent { height: 1fr; }`
的话，整个页面只有 2 行高。`TabPane` 与页面容器同样需要 `height: 1fr`。

**4. 查询作用域。** `app.query_one(...)` 查不到当前屏幕上的控件；必须
`app.screen.query_one(...)`。而在 tab 里的页面，`app.screen` 是根 `Screen`，
拿不到页面上的东西——要用 `app.query(DashboardPage).first()`。

**5. 键盘动作不会自动转发。** `App.BINDINGS` 里的 `r` 绑在 app 上，而
`app.screen` 是根 Screen，`getattr(self.screen, "action_refresh")` 永远取不到
页面的方法。必须显式转发到页面实例。

**6. `Static` 的文本读取是 `.content`**，不是 `.renderable`（Textual 8 改了）。

**7. 退出时会清理。** `App.on_unmount` 里关闭 client，所以断言 `app.client is
not None` 必须写在 `run_test()` 上下文**内部**，写在外面永远是 `None`。

**8. 异步等待要用条件轮询。** 登录是一次 worker + 一次屏幕切换，`await
pilot.pause()` 固定几次并不稳；应轮询谓词：

```python
async def wait_for(pilot, condition, tries=40):
    for _ in range(tries):
        if condition():
            return True
        await pilot.pause()
        await asyncio.sleep(0)
    return condition()
```

**9. 布局 bug 要用尺寸断言才能抓到。** `assert len(cards) == 3` 在页面塌成
1 行时也通过。必须断言 `page.size.height > 10` 与 `card.size.width > 10`。

其余已验证存在：`TabbedContent`、`TabPane`、`DataTable`、`Tree`、`Select`、`Input`、
`Button`、`ModalScreen`、`RichLog`、`ProgressBar`、`App.notify`、`App.push_screen`、
`Textual.command.Provider`。

### P0 交付状态（已完成）

| 文件 | 内容 |
| --- | --- |
| `rag_store/tui/client.py` | `StoreClient`、`Connection`、`GatewayError`、`Health`；唯一的 HTTP 出口 |
| `rag_store/tui/app.py` | `StoreTUI`、`LoginScreen`、`main()`；`rag-store-tui` 入口 |
| `rag_store/tui/screens/dashboard.py` | `DashboardPage`：三后端卡片 + 连接状态 |
| `rag_store/tui/widgets/cards.py` | `BackendCard`，含 `bucket_ready` 告警 |
| `rag_store/tui/app.tcss` | 样式 |
| `tests/test_tui_client.py` | 17 项：错误契约、连接归一化、token 脱敏 |
| `tests/test_tui_app.py` | 10 项：登录两种失败、仪表盘、布局尺寸、刷新 |
| `rag_store/tui/screens/vector.py` | `VectorPage`：集合列表、片段、创建/删除 |
| `rag_store/tui/screens/objects.py` | `ObjectPage`：bucket 下拉、预览、下载、上传 |
| `rag_store/tui/screens/graph.py` | `GraphPage`：搜索、节点详情、邻居、子图 |
| `rag_store/tui/screens/audit.py` | `AuditPage`：过滤、失败计数、403 说明 |
| `rag_store/tui/widgets/confirm.py` | `ConfirmDanger`：删除类操作要求键入名称 |
| `tests/test_tui_pages.py` | 14 项：五页行为、确认弹窗、`r` 键路由 |

全量测试 **147 通过**（新增 44 项）。真实网关实测：三个后端均 `connected`，
`bucket_ready=true`，五页均有真实数据渲染。


---

## 14. 测试策略

沿用仓库约定（fake 后端，不需要真实服务）：

- **HTTP 层**：`httpx.MockTransport` 构造响应，覆盖 §6 每个错误码
- **屏幕层**：`App.run_test()` + Pilot，断言界面出现预期文本/行数
- **契约一致性**：断言 `client.py` 用到的字段都能在 `rag_store.*.contracts` 找到——契约改了测试红，不是运行时崩
- **必须钉住的回归**：
  - 413 自动转 presign，不弹错误
  - 502 不清空列表
  - 写不存在的 bucket 被**提前拦截**（不发请求）
  - 删除集合必须输入集合名
  - 401 回到登录屏且保留页面状态

不测：真实 Milvus/MinIO/Neo4j（手工联调）。

---

## 15. 与 workbench 的关系

TUI 只是另一个 REST 客户端，与 workbench 并列、互不依赖：

- 同一个鉴权与审计
- 同一个错误契约
- 不承担 workbench 的业务（入库、切分、问答）

workbench 有 WebUI 满足"看数据"；TUI 补的是"服务器上排查"。

---

## 附：接口假设清单（实施前再核对一次）

| 假设 | 出处 |
| --- | --- |
| 所有错误（含 401）都是 `ErrorBody` | `docs/API.md` §2.4 |
| 413 的 `detail.presign_endpoint` 可直接 POST | §2.4、§5.6 |
| 写不存在的 bucket 返回 404 | §5.6 |
| `health` 有 `object.bucket_ready` | §5.1 |
| `chunks_list` 与 `search` 的 metadata 同构 | §5.5 |
| `collection_drop` 存在且不可逆 | §5.2 |
| **没有** `/v1/audit` 路由 | 实测确认 |
| OAuth 动态注册关闭、无 client 预置工具 | 实测确认 |
