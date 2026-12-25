# rag-store 接入问题与需求：处理记录

来源：rag-workbench 接入 rag-store 0.2.0（网关 `10.63.59.6:8765`，oauth 模式）。
本文件记录收到反馈后的处理结果：每条问题的结论、代码改动、文档改动与验证结果。

- 修复前基线：提交 `eb2d189`
- 测试：`283 passed`（新增 `tests/test_gateway_device.py` 21 项，`tests/test_rest_object.py`
  新增 6 项 HEAD 回归，`tests/test_graph_service.py` 新增 3 项搜索回归）
- 验证方式：临时实例（`127.0.0.1:8771`，自带 CA TLS）连接真实 Milvus / MinIO /
  Neo4j 复现并验证，验证后已停止
- 后续修复：见文末「后续修复（验收套件回查）」；全文测试数在补入该批回归后为
  `307 passed`（SQLite 默认）与 `319 passed`（含 `RAG_STORE_TEST_PG_URL`）

---

## A1. `HEAD /v1/objects/{key}` 不返回对象元数据（缺陷）

### 结论

已修复。采用反馈中的**修法一**：HEAD 返回真实元数据头。

### 根因

两条原因叠加，反馈中的推测方向正确：

1. **路由层面**：Starlette 在构造 `Route` 时，对含 `GET` 的路由自动追加 `HEAD`
   （`starlette/routing.py`：`if "GET" in self.methods: self.methods.add("HEAD")`）。
   原路由表中 `GET /objects/{key:path}` 声明在 `HEAD /objects/{key:path}` 之前，
   而 Starlette 按声明顺序匹配，因此 **HEAD 请求从不进入 `stat_object`**，而是
   进入 `get_object`。
2. **处理器层面**：`get_object` 调用 `c.objects.get_object(..., max_bytes=内联上限)`，
   超过 `RAG_STORE_MAX_INLINE_KB` 抛 `ObjectTooLarge` → `413`；未超限时构造完整的
   `ObjectPayload`（含 `data`）再序列化为 JSON，框架把 JSON 信封长度写入
   `Content-Length`。这解释了反馈中的两条证据：长度随 key 长度线性变化（信封里含
   key），以及大对象直接 413（内联上限在构造载荷前检查）。

### 代码改动

文件：`rag_store/rest/__init__.py`

- 路由顺序：`HEAD /objects/{key:path}` 移到 `GET` 之前，并加注释说明原因。
- `stat_object` 处理器重写：改为调用 `c.objects.stat_object()`（只读元数据，不读对象
  内容），返回 `Response(status_code=200, headers=...)`，body 为空：

  | 响应头 | 值 |
  | --- | --- |
  | `Content-Length` | 对象字节数（`ObjectStat.size`） |
  | `Content-Type` | 对象类型；为空时 `application/octet-stream` |
  | `ETag` | MinIO 的 ETag，补双引号 |
  | `Last-Modified` | RFC 9110 格式 |
  | `X-Object-Bucket` | 实际访问的 bucket |
  | `X-Object-Key` | 实际访问的 key |

- 新增辅助函数 `_http_date(value)`：把 ISO-8601 时间转成 RFC 9110 的
  `Thu, 17 Dec 2026 08:40:00 GMT` 形式；解析失败时原样返回，不因此让整个请求失败。
- 不构造 `ObjectPayload`，因此**不触发内联上限**。

### 文档改动

`docs/API.md`：

- 5.6 路由表：HEAD 一行的说明由「大小 / ETag / 类型（无响应体）」改为
  「对象元数据写在响应头，无响应体」。
- 5.6 新增「元数据（`HEAD`）」小节：HTTP 响应示例、6 个响应头的含义表、明确
  `Content-Length` 是对象字节数、明确 HEAD 不受内联上限约束、404 语义、读取内容
  应改用 GET 或 `/presign`。

`docs/API.md` 的 `/v1/openapi.json`（由 `rag_store/rest/__init__.py` 的 `openapi()`
生成）：

- HEAD 的 200 响应由 `ObjectStat` 的 body schema 改为 `headers` 声明（6 个头），
  不再声明 body。
- `summary` 改为「Object metadata in HTTP headers, no body」，并补 `description`
  说明不受内联上限约束。

### 验证

真实 MinIO 上实测：

| 请求 | 结果 |
| --- | --- |
| HEAD 3 字节对象，key 20 字符 | `200`，`content-length: 3`，body 0 字节 |
| HEAD 同一内容，key 39 字符 | `200`，`content-length: 3`（恒等于对象大小） |
| HEAD 2 MiB 对象 | `200`，`content-length: 2097152` |
| GET 同一 2 MiB 对象 | `413 payload_too_large`（内联上限仍生效） |
| HEAD 不存在的 key | `404 not_found` |
| 响应头 | 含 `etag`、`last-modified`、`x-object-bucket`、`x-object-key` |

回归测试（`tests/test_rest_object.py`）：

- `test_head_returns_the_objects_size_not_the_envelope_length`
- `test_head_does_not_grow_with_the_key_length`
- `test_head_works_above_the_inline_limit`
- `test_head_names_the_object_and_bucket_it_answered_for`
- `test_head_of_a_missing_object_is_404`
- `test_head_answers_200_with_no_body`

### workbench 侧需要做什么

`stat()` 从「解析 JSON body」改为「读响应头」。响应仍为 `200`/`404`，错误体格式
不变，无需改动错误处理。

---

## A2. `GET /v1/graph/search` 的响应结构未写进文档（文档缺口）

### 结论

已补文档与 OpenAPI；同时修正了一处响应契约不一致。

### 排查结果

实际响应字段为 `workspace`、`query`、`total`、`hits`，与反馈一致。

同时发现 `total` 的语义有缺陷：查询为判断「是否还有更多」额外取了 `limit + 1`
行，但把未截断的行数直接当作 `total` 返回。结果**任何被截断的搜索结果，`total`
都等于 `limit + 1`**，与 `len(hits)` 不相等，读起来像「共 limit+1 条」。

### 代码改动

`rag_store/graph/service.py`：

- 新增 `truncated` 字段：由「取回行数 > limit」计算。
- `total` 改为 `len(hits)`，与返回条数恒等。
- Cypher 增加 `ORDER BY entity_id`，使重复调用返回相同顺序（此前顺序由存储决定，
  不稳定）。
- docstring 补充 `score` 的语义：`1.0` 表示命中 `entity_id`，`0.5` 表示仅命中
  `description`，是匹配等级而非相似度。

`rag_store/graph/contracts.py`：

- `GraphSearchHit.score` 补 `description`。
- `GraphSearchResult` 补 `truncated` 字段与字段说明；`total` 说明为「返回条数，
  等于 `len(hits)`」。

`rag_store/rest/__init__.py`（OpenAPI）：

- `/v1/graph/search` 补 `description`（命中在 `hits` 下、`total` 等于 `len(hits)`、
  `truncated` 含义）。
- `limit` 参数补 `maximum: 100`，与服务的实际上限一致。

### 文档改动

`docs/API.md` 5.7 节新增「搜索」小节：

- 请求与完整响应示例（含 `truncated`）。
- 字段语义表：**`hits` 而非 `entities`**、`score` 的取值与含义、`total` 恒等于
  `len(hits)`、`truncated`、`limit` 默认 20 上限 100。
- 明确该接口不提供分页、按 `entity_id` 升序返回；不支持 `entity_type` 过滤，需要
  按类型筛选时改用 `GET /v1/graph/nodes?entity_type=`。

### 验证

真实 Neo4j 上实测：

```
GET /v1/graph/search?q=Probe            -> 200, total=2, truncated=false, len(hits)=2
GET /v1/graph/search?q=Probe&limit=1    -> 200, total=1, truncated=true
```

回归测试（`tests/test_graph_service.py`）：

- `test_search_returns_hits_and_reports_whether_it_truncated`
- `test_search_score_is_a_rank_not_a_similarity`
- `test_search_results_are_ordered_so_a_repeat_call_is_stable`

`tests/conftest.py` 的 `FakeGraphStore.search` 同步返回 `truncated`。

---

## A3. 无浏览器客户端无法获得长期凭据（能力缺口）

### 结论

已实现反馈中的推荐方案：**增加 device code grant（RFC 8628）**。同时
`store_token.py` 增加 `--json`。

### 代码改动

新增文件：`rag_store/gateway/device.py`

- `POST /device_authorization`：接收 `client_id` 与可选 `scope`，返回
  `device_code`、`user_code`、`verification_uri`、`verification_uri_complete`、
  `expires_in`（900 秒）、`interval`（5 秒）。
  - 未登记的 `client_id` → `401 invalid_client`。
  - 请求的 scope 超出该客户端登记范围 → `400 invalid_scope`。
  - 省略 `scope` 时取该客户端登记的全部 scope，**不会**退化为全部 `ALL_SCOPES`。
- `GET /device`：运维批准页；`POST /device`：批准或拒绝。
  - 认证复用同意页的同一套逻辑，token 的 subject 即批准它的账号。
  - `user_code` 不区分大小写，接受空格、省略连字符。
  - 已批准/已拒绝的记录不会被第二次提交覆盖。
- `POST /token` 的 `urn:ietf:params:oauth:grant-type:device_code` 分支：按
  RFC 8628 §3.5 返回 `authorization_pending`、`slow_down`、`access_denied`、
  `expired_token`、`invalid_grant`。
  - 一个设备码只签发一次 token：批准后首次成功轮询即消费。消费是一次带条件的
    `DELETE`，按 `rowcount` 判定唯一成功者，两个同时在途的轮询不会各签发一个 token。
- `user_code` 字母表排除 `0 O 1 I L`，长度 8，形如 `FP6W-CTCP`；分配时检查唯一性。

`rag_store/gateway/store.py`

- 新增 `oauth_devices` 表（`device_code`、`user_code`、`client_id`、`scopes`、
  `resource`、`subject`、`approved`、`denied`、时间与轮询间隔）。
- 新增方法：`put_device`、`load_device`、`load_device_by_user_code`、
  `approve_device`、`deny_device`、`take_device`、`note_device_poll`。
- `stats()` 增加 `pending_devices` 计数。

`rag_store/gateway/oauth_provider.py`

- 新增公开方法 `authenticate_operator(password, subject)`，供 `/device` 与同意页
  共用同一处密码校验（内部即原 `_authenticate`）。

`rag_store/gateway/main.py`

- 新增 `device_authorization_metadata(settings)`：重建
  `/.well-known/oauth-authorization-server` 文档，在
  `grant_types_supported` 中追加 device grant，并增加
  `device_authorization_endpoint`。
  - 重建而非就地修改：SDK 的 `OAuthMetadata` 模型没有该字段，且其
    `grant_types_supported` 由固定列表生成。
- 路由装配：`/authorize`、`/token`、`/.well-known/oauth-authorization-server`
  由本模块接管，其余 SDK 路由（资源元数据）保持原样。
  - `/token` 只拦截 device grant，其它 grant 原样委托给 SDK 的 `TokenHandler`。
  - 原因：SDK 的路由把处理器包在 ASGI 中间件里，`route.endpoint` 不是请求处理器，
    必须用同一 provider 重建处理器。
  - `/revoke` 后来也改为本模块实现：SDK 的 `RevocationHandler` 要求
    `client_secret`，而本网关的客户端都是公开客户端（`token_endpoint_auth_method=none`），
    按 RFC 7009 它应可选。见下方「后续修复」。

`docs/store_token.py`（由仓库外的 `tui_oauth/store_token.py` 移入，随本次提交）

- 新增 `--json`：输出
  `{"access_token","refresh_token","expires_in","scope","token_type"}`，默认行为
  仍是只打印 access token。
- 移入仓库时同时调整两处默认值，使其不再绑定某一台部署：
  - `--url` 默认值由 `https://10.63.59.6:8765` 改为 `https://127.0.0.1:8765`
    （仍可用 `--url` 或 `RAG_STORE_TUI_URL` 覆盖）；
  - `--redirect-uri` 改为必填，取消 `http://127.0.0.1:9999/cb` 这个与任何客户端
    登记都不匹配的默认值。

### 文档改动

`docs/API.md` 新增 3.3 节「设备码授权（无浏览器客户端，RFC 8628）」：

- 三步流程（申请、批准、轮询）与请求/响应示例。
- 轮询错误码表：`authorization_pending`、`slow_down`、`access_denied`、
  `expired_token`、`invalid_grant`，含各自含义与客户端动作。
- 一个设备码只签发一次 token；token 的 subject 是批准它的账号。

`docs/rag-workbench接入方法.md` 第 3 节：

- 「支持的 grant」补 `urn:ietf:params:oauth:grant-type:device_code`。
- 原「可临时使用 `store_token.py`」的段落替换为设备码授权的三步示例，并指向
  `API.md` 第 3.3 节。
- `store_token.py` 降级为「调试阶段」手段，注明它依赖对同意页 HTML 的解析、
  长期运行应改用设备码；并注明 `--json` 可同时取得 refresh token。

`docs/TUI功能说明.md`：

- 3.1 节新增 `--json` 用法（输出完整 token 文档、`chmod 600`）。
- 第 7 节「常见问题」新增两行：`400 unauthorized_client`（client 未登记）、
  `400 invalid_request`（redirect_uri 不匹配）。

`README.md` 3.2 节：`oauth` 模式说明补充「无浏览器客户端（CI、常驻服务）使用
设备码授权（RFC 8628）」。

### 验证

真实网关上实测（`127.0.0.1:8771`）：

| 步骤 | 结果 |
| --- | --- |
| metadata | `grant_types_supported` 含 device grant；`device_authorization_endpoint` 为 `https://127.0.0.1:8771/device_authorization` |
| `POST /device_authorization` | `200`，返回 `user_code` 与 `interval: 5` |
| 批准前轮询 | `400 authorization_pending` |
| `GET /device` | `200`，返回表单 |
| `POST /device` 批准（user_code 小写） | `200`，页面显示 Approved |
| 批准后轮询 | `200`，含 `access_token` 与 `refresh_token` |
| `GET /v1/me` 用该 token | `200`，`scopes: ["rag:read"]`，`subject: admin` |
| 同一 device_code 再轮询 | `400 invalid_grant` |
| 未登记 client | `401 invalid_client` |
| scope 超出登记范围 | `400 invalid_scope` |
| 轮询快于 interval | `400 slow_down` |
| 授权码流程 | 仍为 `302`，未受影响 |

回归测试：新增文件 `tests/test_gateway_device.py`，21 项，覆盖 metadata 声明、
申请、批准、一次性消费（含存储层的并发消费）、拒绝、错误密码、scope 上限、
未登记 client、用户码规范化、用户码字母表，以及对 A4 错误码与正常路径的断言。

---

## A4. `/authorize` 的错误码无法区分原因（次要）

### 结论

已修复。按 RFC 6749 §4.1.2.1 区分。

### 根因

MCP SDK 的 `AuthorizationHandler` 对「客户端不存在」与「redirect_uri 未登记」
都返回 `invalid_request`，仅 `error_description` 不同
（`mcp/server/auth/handlers/authorize.py`）。

### 代码改动

`rag_store/gateway/main.py`

- `/authorize` 路由由本模块接管（此前直接使用 SDK 路由）。
- 在委托给 SDK 处理器之前，仅做一次客户端存在性查询：
  - 客户端不存在 → `400 unauthorized_client`，`error_description` 为
    `Client ID '<id>' is not registered`。
  - 其余情况原样委托 SDK，因此 redirect_uri、scope、PKCE 的判定完全不变，
    未登记 redirect 仍为 `400 invalid_request`。
- 路由保持与其他 SDK 路由一致的请求体上限（`RequestBodyLimitMiddleware`）。

### 文档改动

`docs/API.md` 新增 3.4 节「`/authorize` 的错误码」：

| 情况 | 响应 |
| --- | --- |
| `client_id` 未登记 | `400 unauthorized_client` |
| `redirect_uri` 未在该客户端登记 | `400 invalid_request` |
| `redirect_uri` 已登记但其它参数不合法 | `400 invalid_request` |

并说明错误体为 `{"error", "error_description", "state"}`，请求带 `state` 时回显。

### 验证

真实网关上实测：

| 请求 | 结果 |
| --- | --- |
| 未登记 client + 已登记 redirect | `400 unauthorized_client` |
| 已登记 client + 未登记 redirect | `400 invalid_request` |
| 已登记 client + 已登记 redirect | `302` 到 `/authorize/consent?request_id=...` |

回归测试（`tests/test_gateway_device.py`）：

- `test_an_unknown_client_uses_unauthorized_client`
- `test_an_unregistered_redirect_stays_invalid_request`
- `test_a_valid_authorize_request_still_reaches_the_consent_page`

---

## 文档与索引改动汇总

| 文件 | 改动 | 对应问题 |
| --- | --- | --- |
| `docs/API.md` | 新增 3.3 设备码授权、3.4 `/authorize` 错误码 | A3、A4 |
| `docs/API.md` | 3.2 节末尾指向 `store_token.py`，并说明长期运行应改用设备码 | A3 |
| `docs/API.md` | 5.6 路由表 HEAD 说明；新增 HEAD 响应头小节 | A1 |
| `docs/API.md` | 5.7 新增搜索小节（字段语义、`hits` 而非 `entities`、`total`/`truncated`） | A2 |
| `docs/API.md` | `/v1/openapi.json` 的 HEAD 响应改为 headers、搜索补 description 与 limit 上限 | A1、A2 |
| `docs/rag-workbench接入方法.md` | 支持的 grant 列表；设备码三步示例；`store_token.py` 定位为调试手段并链接到仓库内路径 | A3 |
| `docs/TUI功能说明.md` | 3.1 节 `--json` 用法；第 7 节新增两条故障排查 | A3 |
| `README.md` | 3.2 节补充设备码授权；1 节目录中反馈文档的索引指向本文件、并列出 `docs/store_token.py`；第 7 节补充该脚本的用法入口 | A3、索引 |
| `docs/store_token.py` | 从仓库外移入；新增 `--json`；默认值与 `--redirect-uri` 改为不绑定具体部署 | A3 |

未改动：`docs/配置说明.md`、`docs/权限说明.md`、`docs/MinIO直连方案.md`。本次
改动不涉及配置项、权限模型或对象传输方式。

---

## 需要 workbench 侧配合的改动

| 问题 | workbench 需要做什么 |
| --- | --- |
| A1 | `stat()` 改为读取响应头（`Content-Length`、`Content-Type`、`ETag`、`Last-Modified`）；不再需要为取大小而 GET 全文；大对象也可直接 HEAD |
| A2 | 按 `hits` 读取；`total` 现在等于返回条数，不再把 `total` 当作「匹配总数」，需要判断是否还有更多时读 `truncated` |
| A3 | 可实现设备码授权，不再依赖同意页表单结构；调试阶段可用仓库内 `docs/store_token.py --json` 取得 refresh token |
| A4 | 配置脚本可据 `unauthorized_client` 与 `invalid_request` 区分「client 未登记」与「redirect_uri 不匹配」 |

## 已知限制

- 设备码授权的批准页与同意页在同一监听地址上，因此沿用同一套绑定与 TLS 规则；
  非回环绑定仍需 `RAG_STORE_ALLOW_PUBLIC_BIND=true`。
- `/device_authorization` 未实现基于 `resource` 的 RFC 8707 校验，`resource` 仅被
  记录并在签发 token 时带回。
- 设备码轮询的 `slow_down` 仅依据上次轮询时间判断，不累计增加间隔（RFC 8628 允许
  实现选择不递增）。

## 后续修复（验收套件回查）

用仓库外的 `store-api-test` 验收套件（设备码授权逐账号登录，TLS 固定 CA）回查
运行中的网关时，发现并修复了以下问题。它们不在 workbench 的原始反馈里，但同属
「文档与行为不一致」，一并记录。

| 问题 | 现象 | 处理 |
| --- | --- | --- |
| `/revoke` 要求 `client_secret` | 公开客户端按文档撤销 token 得到 `400 invalid_request: client_secret: Field required` | 本模块重写 `/revoke`：`token` + `client_id` 即可，未知 token 仍返回 `200`（RFC 7009） |
| 预签名 `url` 对 member 未隐藏 | member 调用 `/presign` 拿到完整 URL，可绕过内联上限 | 隐藏规则由 `presign.url` 改为顶层 `url` |
| 停用账号的旧 token 仍可用 | 停用后旧 token 仍 200 | 每请求检查账号当前状态，`/v1/me` 豁免以便看到 `enabled: false` |
| 已删除账号的 `/v1/me` 报告 `enabled: true` | 与其余路由的 `403`/`detail.enabled: false` 矛盾 | 已删除账号同样报告 `enabled: false` |
| 列举集合回带的 `database` 恒为默认库 | `?database=perm_alpha` 时仍回 `apptest_database` | 回带本次实际查询的库 |
| 对象列举 `limit` 无校验 | `limit=1001` 放行，`limit=-1` 返回空 | 加 1–1000 校验 |
| 向量维度不符返回 502 | 带 Milvus 内部错误文本 | 改为 `422` 并给出两边维度 |
| seed 与 `/v1/oauth/clients` 写死 SQLite | PostgreSQL 部署下登记成功却无法登录 | 改用 `settings.database(...)`，与网关读的是同一个后端 |

回归测试见 `tests/test_gateway_device.py`、`tests/test_access_control.py`、
`tests/test_rest_object.py`、`tests/test_vector_service.py`、`tests/test_database.py`；
权限相关的说明见 [`权限说明.md`](权限说明.md) 第 9.4 节。

## 越权记录

本节记录 rag-workbench 超出其授权的请求。规则见 `AGENTS.md` 的「The workbench is
a client, never a privileged one」：任何扩大其权限的请求都记录在此并向用户反馈，
不通过放宽网关校验来满足。

| 日期 | 请求 | 若批准的暴露面 | 结论 |
| --- | --- | --- | --- |
| — | 暂无 | — | — |

记录格式：日期、请求内容（原样描述）、若批准会让 workbench 获得什么、结论
（拒绝 / 以其它方式解决 / 已批准并说明理由）。以其它方式解决的，注明实际采用的
接口或参数。
