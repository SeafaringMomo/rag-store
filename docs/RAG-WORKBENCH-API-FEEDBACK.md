# rag-store 接入问题与需求：处理记录

来源：rag-workbench 接入 rag-store（网关 `10.63.59.6:8765`，oauth 模式）。本文件
记录收到的反馈与处理结论，以及越权请求的裁决。规则见
[`AGENTS.md`](../AGENTS.md) 的「The workbench is a client, never a privileged one」：
workbench 位于信任边界之外，只能凭 token 与其授权经网关访问后端；任何扩大其权限
的请求都是安全决策，记录下来并向用户说明，不通过放宽网关校验来满足。

## 1. 当前状态

**2026-12-30：收到 B1（按来源删除图谱实体），已核实并已实现。** workbench 可接
`DELETE /v1/graph/source/{source_id}`（REST）或 `graph_source_delete`（MCP）。
处理记录见第 2 节。

**2026-12-25：已清空。** 此前两轮反馈均已由 workbench 侧确认解决，未决项为零。

| 轮次 | 内容 | 归档位置 |
| --- | --- | --- |
| 第一轮 | A1 HEAD 元数据、A2 图搜索字段语义、A3 设备码授权、A4 `/authorize` 错误码 | 提交 `c029a6d` 中本文件的历史版本（`git show c029a6d:docs/RAG-WORKBENCH-API-FEEDBACK.md`） |
| 第二轮 | 预签名 `url` 未对 member 隐藏、停用/删除账号的 token 未即时失效、维度不符返回 502、`/revoke` 要求 `client_secret`、seed 写死 SQLite、列举回带默认库、对象列举 `limit` 无校验 | 提交 `7bbbf70` 的提交说明（全部七项）；其中权限相关的四项另见 `docs/权限说明.md` 第 9.4 节 |

后续收到新反馈时，按第 2 节处理、第 3 节的格式追加；已关闭的条目不必重抄，保留在 git 历史
里即可。

## 2. 处理记录

### B1. 网关没有「按来源删除图谱实体」的入口（需求，已修复）

#### 结论

**已修复，采用 workbench 的方案 A。** REST：`DELETE /v1/graph/source/{source_id}
?workspace=`（`rag:write`，`neo4j_database` 资源授权）；MCP：`graph_source_delete`。
方案 B（`?source_id=` 过滤）未实现，方案 A 已覆盖删除场景。

该请求不构成越权：它要求的是 `rag:write` 范围内的业务能力，不涉及 `rag:admin`、
不要求放宽网关校验、不要求直连 Neo4j。记录于本文件，不记入越权记录。

#### 现象与复现

在进程内契约测试（假 GraphStore）上重放，2026-12-30：

| 步骤 | 请求 | 实际 | 期望 |
| --- | --- | --- | --- |
| 1 | `POST /v1/graph/nodes` 写 A、B 两个节点，均带 `source_id=doc1` | `200 nodes_written=2` | 同 |
| 2 | `POST /v1/graph/edges` 写 A–B，带 `source_id=doc1` | `200 edges_written=1` | 同 |
| 3 | 删除该文档在 Milvus 的片段 | `200` | 同 |
| 4 | `GET /v1/graph/nodes` | 仍返回 `A`、`B` | 该文档贡献的节点应已删除 |
| 5 | `DELETE /v1/graph/source/doc1` | 修复前 `404 no such route`；现为 `200` | 方案 A 的入口 |
| 6 | `GET /v1/graph/nodes?source_id=doc1` | `422 unknown query parameter(s): source_id` | 方案 B 的过滤 |
| 7 | `GET /v1/graph/whole?source_id=doc1` | `404 no such route` | 方案 C（网关从未有过该路由） |

补充核实两点：

- `source_id` 能写、能读回（`GET /v1/graph/node?entity_id=` 与列表都返回它），
  **但没有任何按它筛选的入口**。`/v1/graph/search` 只匹配 `entity_id` 与
  `description`。
- `GET /v1/graph/nodes?limit=1` 返回 `truncated:true` 与 `next_cursor`，翻页可用但
  无总数；边用 `(source, target)` 复合游标。workbench 所述「扫全图删一半会报成功」
  成立：客户端无法在一次调用里确认已覆盖全部。

#### 根因

`rag_store/graph/service.py` 只提供 `delete_node(entity_id)` 与
`delete_edge(source, target)`，均按已知标识删除；`rag_store/rest/__init__.py` 的
`graph_routes()` 没有按属性删除或按属性筛选的路由。`source_id` 在
`NODE_KNOWN` / `EDGE_KNOWN` 中只是被保留的普通属性，没有配套查询。

#### 代码改动

- `rag_store/graph/service.py`：新增 `delete_by_source()`。一条 Cypher 完成——
  匹配 `n.source_id = $source_id` 的节点，收集后连同其全部 `:DIRECTED` 边一起删除，
  节点与边的远端都限定在 workspace 标签内；用 `size()` 从收集的列表取计数，
  避免 `DELETE` 之后 `count(r)` 数到的是幸存行。
- `rag_store/rest/__init__.py`：新增路由 `DELETE /graph/source/{source_id}`，
  `rag:write` + `neo4j_database` 资源授权，拒绝未定义查询参数。
- `rag_store/graph/contracts.py`：新增 `GraphSourceDeleteResult`
  （`workspace` / `source_id` / `nodes_deleted` / `edges_deleted`）。
- `rag_store/graph/server.py`：新增 MCP 工具 `graph_source_delete`，与 REST
  调用同一个 store 方法。
- `rag_store/sdk/validation.py`：新增 `source_id()` 校验（非空、≤255 字符、
  拒绝控制字符与反引号，允许 `/`）。

#### 文档改动

- `docs/API.md` 5.7 节：路由表与「删除某文档贡献的全部实体」小节（含空结果为
  `200` 的说明）；6.1 / 6.2 节补充 MCP 工具与对应关系。
- 本文件：本条状态改为已修复。

#### 验证

- `tests/test_rest_graph.py`：删除连同其边（`nodes_deleted=2`、`edges_deleted=2`，
  含一条连向其它来源节点的边）、不误删其它来源、未知来源为 `200` 计数为零、
  只读凭据 `403` 且未删除任何数据、未定义查询参数 `422`、`?workspace=` 传递。
- `tests/test_graph_service.py`：属性绑定而非拼接、两端都限定 workspace 标签、
  计数取自 `size()`、空 `source_id` 拒绝且不发出查询。
- 全量套件：344 passed，14 skipped。

#### 附：核实中被排除的一项

初查时曾怀疑「单节点读取不返回 `source_id`」，重放后不成立：`GET
/v1/graph/node?entity_id=` 与 `GET /v1/graph/nodes/{id}` 均正常返回。读回接口
无需改动。

---

## 3. 记录格式

每个问题一节，编号连续（`B1`、`B2`……，接在已归档的 `A4` 之后）：

```markdown
### B1. <一句话标题>（缺陷 / 需求 / 澄清）

#### 结论

已修复 / 文档澄清 / 未采纳（写明理由）/ 以其它方式解决（写明实际采用的接口）。

#### 现象与复现

请求、响应、期望与实际，足以让另一个人重放。

#### 根因

代码位置与原因。若根因不在本仓库（例如客户端用法），如实写明。

#### 代码改动

文件与行为变化；没有代码改动时写「无」。

#### 文档改动

同步了哪些文档的哪一节。

#### 验证

用哪个测试或哪次实测确认，以及结果。
```

## 4. 越权记录

记录 rag-workbench 超出其授权的请求。批准会让它获得什么、结论如何，都要写明；
以其它方式解决的，注明实际采用的接口或参数。

| 日期 | 请求 | 若批准的暴露面 | 结论 |
| --- | --- | --- | --- |
| — | 暂无 | — | — |

## 5. 已知限制（与本文件相关，仍成立）

- 设备码授权的批准页与同意页在同一监听地址上，因此沿用同一套绑定与 TLS 规则；
  非回环绑定仍需 `RAG_STORE_ALLOW_PUBLIC_BIND=true`。
- `/device_authorization` 未实现基于 `resource` 的 RFC 8707 校验：`resource` 仅被
  记录并在签发 token 时带回，不参与授权判定。
- 设备码轮询的 `slow_down` 只依据上次轮询时间判断，不累计增加间隔（RFC 8628
  允许实现选择不递增）。

接口语义以 [`API.md`](API.md) 为准；权限模型见 [`权限说明.md`](权限说明.md)。
