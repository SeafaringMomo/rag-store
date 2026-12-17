# Workbench 反馈的 8 个问题：排查结论与处理

本文逐条回应 workbench 联调反馈的 8 个问题：能否改动、排查结论、处理方式。
所有结论均在临时实例（`127.0.0.1:8771`）上对真实 Milvus / MinIO / Neo4j 复现
并验证，验证实例已停止。测试见 `tests/`，文档已同步更新。

## 1. 向量写入静默丢弃未知字段（高）

**能否改动**：能，已改。

**排查**：`ChunksWriteRequest` 用 pydantic `BaseModel`，默认 `extra="ignore"`。
请求带 `entity_name` 时它被直接丢弃，服务端仍返回 `200 written:1`，读回
`metadata.extra` 为 `{}`。集合的列由 `ensure_collection` 固定为 10 列
（`id`/`doc_id`/`doc_name`/`chunk_index`/`content`/`vector`/`title`/`url`/
`page`/`metadata`），本就没有存放任意列的机制，所以"写入成功但读不到"。

**处理**：所有 `/v1` 请求体改为 `extra="forbid"`。未知字段返回 `422`，并在
`message` 中点名，例如：

```
unknown field(s): entity_name. The API rejects fields it does not define
instead of silently ignoring them.
```

选择拒绝而不是自动建列：Milvus 集合不能动态加任意列，自动建列会让 schema 随
调用方漂移，且无法保证检索时的字段语义。

## 2. 创建集合的 `fields` 参数被接受但忽略（高）

**能否改动**：不能按"自定义列"实现；已改为显式拒绝。

**排查**：`CollectionCreate` 只有 `collection` 和 `dimension`，`fields` 被
pydantic 忽略。集合始终建为第 1 条所述的 10 列。

**处理**：带 `fields` 的请求现在返回 `422` 并点名该字段。自定义列不在接口
范围内；若确有需要，应作为独立需求评估（涉及 schema 演进、索引与检索语义）。

## 3. 边是有向的，与 LightRAG 无向契约冲突（高）

**能否改动**：能，已改。

**排查**：`upsert_edges` 使用 `MERGE (a)-[r:DIRECTED]->(b)`，A→B 与 B→A 各存
一条，`neighbors` 从 B 查 A 得到 `direction: in`、从 B 查 A 再写一次会多一条。

**处理**：按 LightRAG `BaseGraphStorage` 的无向语义改写：

- 写入：端点按字典序规范化为 `(lo, hi)`，`MERGE (lo)-[r:DIRECTED]-(hi)`。
  实测重复写 A→B、B→A 后只有一条关系；
- 读取：`list_edges` / `neighbors` / `subgraph` / `delete_edge` 全部改为无向
  匹配。无向匹配会产生镜像行，`list_edges` 用 `WITH DISTINCT r` 收敛为一条；
- 方向：写入时给出的方向保存在关系的 `source` / `target` 属性上，读取时按该
  方向返回；未给方向的历史边按规范顺序返回，`neighbors.direction` 为 `both`；
- 已有数据无需迁移：无向匹配同时命中历史定向边。

## 4. 缺少 `DELETE /v1/graph/edges`（中）

**能否改动**：能，已加。

**排查**：删除边只有 MCP 工具 `graph_edge_delete`，`/v1` 没有对应路由。

**处理**：新增

```
DELETE /v1/graph/edges?source=&target=    # rag:write
→ { "workspace": "base", "removed": 1 }
```

用查询参数而非路径段：`entity_id` 可能包含 `/`。边为无向，给出任意一端即可删除。
`/v1/openapi.json` 与 `docs/API.md` 已同步。

## 5. `top_k` 上限 50，`top_k=51` 返回 422（中）

**能否改动**：能，已改。

**排查**：上限硬编码在 `validation.bounded_top_k(maximum=50)` 与请求模型的
`le=50`，无法配置，错误信息也未说明上限。

**处理**：

- 新增配置项 `RAG_STORE_MAX_TOP_K`，默认 `200`（覆盖 LightRAG 的 `TOP_K=40`
  与常见上调）；
- 请求模型只校验 `ge=1`，上限由配置决定；
- 超限返回 `422`，`message` 明确给出当前上限
  （`top_k must be between 1 and 200`）；
- 已写入 `.env.example` 与 `docs/配置说明.md`。

workbench 若需要更大取值，调整该环境变量即可，无需改代码。

## 6. `fields` / `radius` / `output_fields` 参数不存在；返回 `score` 而非 `distance`（中）

**能否改动**：部分改，部分说明。

**排查**：

| 参数 | 实际状态 |
| --- | --- |
| `output_fields` | 不存在。检索输出的字段集由服务固定（`SEARCH_OUTPUT_FIELDS`），调用方无法裁剪或增补 |
| `radius` | 原不存在，已新增 |
| `fields` | 创建集合时不存在（见第 2 条） |
| `distance` | 原不返回；现已新增，`distance = 1 - score` |

**处理**：

- `radius` 已实现为余弦相似度下限，映射到 Milvus 区间检索。实测
  `radius=0.99` 只保留相似度 1.0 的命中，省略则不过滤。
- `output_fields` 保持拒绝（`422` 点名）。输出字段固定是刻意的：响应模型是
  契约的一部分，允许任意裁剪会让下游拿不到它依赖的键。
- `distance` 已新增。COSINE 下 `score` 越大越相似，而 `distance` 越小越接近，
  因此两者并存：`score` 保留原值与方向，`distance = 1 - score` 供按 LightRAG
  约定比较的调用方使用。未经过相似度检索的读回（`chunks_list`）返回
  `distance: null`，不伪造数值。请求与响应示例见 `docs/API.md` 5.4 节。

## 7. `/v1/users`、`/v1/audit` 需要 `rag:admin`，workbench 无法自查（低）

**能否改动**：能，已新增替代接口。

**排查**：这两条路由要求 `rag:admin`，workbench 的 client 只有
`rag:read`/`rag:write`，因此无法自查角色与被拒原因。给 workbench 加
`rag:admin` 不可取：它会连带获得用户与授权管理权限。

**处理**：新增

```
GET /v1/me    # rag:read
```

返回调用者自己的 subject、client_id、scopes、role、enabled 和授权列表：

```json
{ "subject": "workbench", "client_id": "workbench",
  "scopes": ["rag:read", "rag:write"], "role": "member", "enabled": true,
  "grants": [ { "resource": "milvus_database", "name": "apptest_database",
                "write": true } ] }
```

只返回调用者自身信息，不暴露其它账户。`/v1/users`、`/v1/audit` 维持
`rag:admin` 不变。

## 8. 大对象读取需要直连 MinIO `9000`（低）

**能否改动**：不能在只依赖 `/v1` 的前提下消除；已确定采用预签名 + MinIO
直连。

**结论**：网关保持无状态且不承载大文件带宽，要求字节不经过网关；预签名是满足
该条件的唯一方式，代价是调用方须能直连 MinIO。已确定：

- `MINIO_ENDPOINT` 配置为 workbench 可达地址，不使用回环地址；
- 对 workbench 所在网段开放 `9000/tcp`，其余来源拒绝；
- 为 workbench 新建最小权限 MinIO 账号：仅 `s3:GetObject` / `s3:PutObject`，
  作用域限定单个 bucket，不授予列举与删除；
- 不新建独立项目，上传能力由预签名 URL 提供。

实施步骤、策略 JSON、账号建立命令、安全约束与验证清单见
[`MinIO直连方案.md`](MinIO直连方案.md)。

## 附：改动清单

| 文件 | 改动 |
| --- | --- |
| `rag_store/rest/__init__.py` | 请求体 `extra="forbid"` 并点名未知字段；`radius` 参数；`top_k` 由设置决定；新增 `DELETE /v1/graph/edges` 与 `GET /v1/me`；OpenAPI 同步 |
| `rag_store/graph/service.py` | 边改为无向、幂等、方向存于关系属性；`list_edges` 去重与游标改为规范对 |
| `rag_store/graph/contracts.py` | 节点/边未知属性折入 `extra`，与文档承诺一致 |
| `rag_store/vector/service.py` | `radius` 映射为 Milvus `radius`/`range_filter` 区间检索；检索结果填充 `distance` |
| `rag_store/sdk/settings.py` | 新增 `RAG_STORE_MAX_TOP_K`（默认 200） |
| `rag_store/sdk/validation.py` | `bounded_top_k` 默认上限改为 200 |
| `rag_store/vector/contracts.py` | `SearchQuery.radius`；`RetrievedChunk.distance` |
| `.env.example`、`docs/API.md`、`docs/配置说明.md`、`docs/权限说明.md`、`README.md` | 同步上述行为 |
| `tests/` | 每个问题一条回归测试，并 pin Milvus 区间参数方向与无向去重 |
