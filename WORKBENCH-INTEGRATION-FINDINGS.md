# Workbench ↔ Store 对接问题记录

> 本文由 rag-workbench 侧维护，只记录问题与证据，不修改 rag-store 代码。
> 记录时间：2026-12-11。环境：rag-store `127.0.0.1:1578`，`dev` 认证，
> 后端 `10.63.59.6` 上的 Milvus / MinIO / Neo4j（均健康）。
> 复现方式全部经过实机验证（MCP 与 REST 两条路径）。

## 结论摘要

| 编号 | 严重度 | 位置 | 一句话 |
|---|---|---|---|
| B1 | **高** | object（MCP & REST） | 对象 key 白名单拒绝中文、空格、括号等真实文件名，上传即失败 |
| B2 | 中 | object REST 写入 | `PUT /v1/objects/{key}?bucket=…` 静默丢弃 bucket，写进默认 bucket（MCP 路径正常） |
| B3 | 中 | object `object_get` | 超过内联上限时错误文本只提到 `presign_get`（MCP），REST 客户端无对应的 presign 响应，需要客户端自行拼 URL |
| B4 | 低 | REST 认证 | 401 的 body 是 OAuth 风格的 `{error, error_description}`，其余 `/v1` 错误是 `{error, message, detail}`；客户端要写两套解析 |
| B5 | 低 | 文档 / 命名 | MCP server 仍名为 `simplerag-vector` / `SimpleRAG vector store`，与已改名的 `rag-workbench` 不一致（已实测 `initialize` 响应） |
| B6 | 低 | vector `chunks_list` | `metadata.doc_name` / `metadata.collection` 在回读时为空，只有 `search` 返回完整 metadata |
| B7 | 低 | vector 能力缺口 | 只有 `collection_ensure`，没有 `collection_drop`/`delete`；测试与清理只能旁路走 `pymilvus` |
| B8 | 低 | REST 404 | `/v1` 下未知路径返回 `text/plain` 的 `Not Found`，不是 `ErrorBody` JSON（已实测 `content-type: text/plain`） |

---

## B1（高）对象 key 白名单过窄，真实文件名无法上传

**位置**：`rag_store/sdk/validation.py`

```python
OBJECT_KEY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,1023}$")
```

**现象**：workbench 的对象 key 形如 `documents/<doc_id>/<原始文件名>`
（`services/documents.py`、`services/conversions.py`），文件名直接取
`os.path.basename(filename)`，未做转义。中文名、空格、括号、`#`、`&` 等全部被
网关拒绝，导致**中文文件名的文档无法入库**。

实测（MCP `object_put`）：

```
OK    documents/abc123/report.pdf                 -> 200
FAIL  documents/abc123/报告.pdf                   -> object key has invalid characters
FAIL  documents/abc123/my report.pdf              -> object key has invalid characters
FAIL  documents/abc123/report(v2).pdf             -> object key has invalid characters
```

**为什么是网关的问题而不是客户端的问题**：S3/MinIO 的 key 本身允许
UTF-8、空格和任意可见字符（只有 `/` 表示层级，`..` 需要防穿越）。网关是在
S3 之上额外加了一层比 S3 更严的规则。即使 workbench 改为对文件名做百分号编码，
REST 使用者（任何第三方团队）也会撞上同一个限制，且编码后下载文件名不再等于
原文件名，`Content-Disposition` 无法还原。

**实测补充（2026-12-11 10:00）**：百分号编码也不可行——`%` 不在
`[A-Za-z0-9._/-]` 里，`documents/<id>/%E6%8A%A5...md` 同样被拒。workbench
因此暂时改用 base64url（`u_` 前缀）编码文件名；这是**临时规避**，key 可读性
明显变差（MinIO 控制台里看到的是 `u_5rWL6K-V...`），应当由网关放宽规则后改回
原文件名或百分号编码。如果网关决定保留严格白名单，请至少把“哪些字符合法”写进
`docs/API.md`，并把上限（当前 1024）也写上。

**建议**：放宽 `OBJECT_KEY_PATTERN` 到“非空、无控制字符、无 `..` 路径段、
长度 ≤ 1024、不以 `/` 开头”，即：

```python
forbidden = set("\x00\x01…\x1f")
if not key or len(key) > 1024 or key.startswith("/"):
    raise ValidationFailure(...)
if any(part in (".", "..") for part in key.split("/")):
    raise ValidationFailure(...)
if any(ch in forbidden for ch in key):
    raise ValidationFailure(...)
```

如果出于日志/审计安全希望保守一些，至少应允许所有非 ASCII 可打印字符与空格，
并把规则写进 `docs/API.md`；现在文档只说“invalid characters”，客户端无从预判。

**临时规避（workbench 侧，未实施）**：在拼 key 时对文件名做
`quote(filename, safe="")`，但这会改变对象名与下载文件名，只作为兜底。

---

## B2（中）REST `PUT /v1/objects/{key}` 丢弃 `?bucket=`

**位置**：`rag_store/rest/__init__.py` 的 `put_object`

```python
async def put_object(request, c, caller) -> Response:
    key = validation.object_key(request.path_params["key"])
    ...
    payload = c.objects.put_object(data, key, body.content_type)   # ← 没有 bucket
```

**现象**：REST 侧的 `GET` / `HEAD` / `DELETE` / `LIST` / `presign` 都读取
`request.query_params.get("bucket")`，唯独 `PUT` 没有。实测：

```
PUT /v1/objects/probe/rest-bucket.txt?bucket=test-bucket   -> 200
响应: {"bucket":"apptest-bucket", "key":"probe/rest-bucket.txt", ...}
```

写入落在默认 bucket，请求的 bucket 被静默忽略。

**MCP 路径不受影响**（已实测）：`object_put` 的 `bucket` 参数会传到
`store.put_object(..., bucket)`，写入 `apptest-bucket-lightrag` 后从该 bucket
可读回、从默认 bucket 读不到。

**影响**：只影响 REST 客户端。workbench 目前走 MCP，因此**不触发**；但
`docs/API.md` 与 OpenAPI 都没说明 `PUT` 不认 `bucket`，第三方按其他方法的
惯例传参就会写错位置，且响应体里的 `bucket` 字段会让调用方误以为成功。

**建议**：读取 `?bucket=` 并传入，与其他方法一致；或显式从 OpenAPI 去掉该
参数的可能（目前 OpenAPI 里 `PUT /v1/objects/{key}` 的 parameters 只有
`key`，但所有对象的 GET/HEAD/DELETE 也没有列 `bucket`——文档与实现两处不一致）。
补一条契约测试：写非默认 bucket 后用同 bucket 读回。

---

## B3（中）超过内联上限时，REST 客户端拿不到预签名地址

**位置**：`rag_store/object/service.py` `get_object`

**现象**：`object_get` 超过 `RAG_STORE_MAX_INLINE_KB` 时抛错，MCP 文案是
`"use presign_get for large objects"`，workbench 的 MCP 客户端据此改为调用
`presign_get`。但 REST 侧：

```
GET /v1/objects/{key}   → 422 invalid_request（detail 里含同样的提示）
```

REST 客户端（任何非 MCP 团队）没有等价的可发现路径：`/v1` 的 presign 路由是
`POST /v1/objects/{key}/presign`，文档里没有说明“超出内联上限应改走它”。
另外响应不是 413 / 302，而是 422，语义上把“对象太大”归为客户端参数错误。

**建议**：错误里给出具体的 REST 路径（或直接返回 `302 Location` 到预签名 URL，
更符合“大对象不经过网关”的设计）；至少把错误码与建议写进 `docs/API.md`。

---

## B4（低）401 错误体与其余错误体不一致

**位置**：`rag_store/sdk/auth.py` 与 `rag_store/rest/__init__.py`

实测：

```
无 token:  401 {"error": "invalid_token", "error_description": "Authentication required"}
参数错误:  422 {"error": "invalid_request", "message": "...", "detail": null}
```

前者是 OAuth 2.0 的 `error_description`，后者是网关自己的 `ErrorBody`。workbench
目前只认后者（`clients/gateway.py` 的错误分类依赖 `is_error` 与文本），REST
客户端需要写两套分支。建议统一为 `ErrorBody`，或至少在 `docs/API.md` 注明
401 例外。

---

## B5（低）MCP 服务名仍是 `simplerag-*`

`rag_store/vector/server.py`、`object/server.py`、`graph/server.py` 中
`MCPServer(name="simplerag-vector", title="SimpleRAG vector store", ...)`
（object/graph 同理）。MCP 客户端在 `initialize` 响应里会看到这个名字，与
`rag-workbench` 的品牌不一致，也让日志里出现两个项目名。建议改为
`rag-workbench-vector` 等；这是纯展示字段，不影响协议。

---

## B6（低）`chunks_list` 回读的 metadata 不完整

实测同一文档：

```
search      → metadata: {doc_name: "probe.txt", section: "A", embedding_model: "bge-m3", collection: "wb_probe_…"}
chunks_list → metadata: {doc_name: "",        section: "A", embedding_model: "bge-m3", collection: ""}
```

`title` 在 `chunks_list` 里也是 `""`，而 `search` 里是 `probe.txt`。疑似
`vector/service.py` 的 `document_chunks` 只读取了 `metadata` 中的部分字段
（或 Milvus 列里 `doc_name`/`title` 以 JSON 形式存在 `metadata.extra`）。
workbench 的 provenance 回填（`documents.py:_carry_provenance`）只用
`content` 匹配，因此**当前不受影响**；但任何想用 `chunks_list` 重建索引的调用方
会丢失标题。建议让 `document_chunks` 补齐 `title`、`metadata.doc_name`、
`metadata.collection`，与 `search` 返回同构。

---

## B7（低）vector 面缺少删除 collection 的能力

`/v1` 与 MCP 都只有 `collection_ensure`；清理测试 collection 只能绕过网关用
`pymilvus`（本次联调即如此，留下了 `wb_probe_<ts>` 测试 collection）。建议增加
`collection_drop`（或 `DELETE /v1/vector/collections/{collection}`），并在
`docs/API.md` 标注危险操作。

---

## B8（低）`/v1` 未知路径返回 `text/plain` 而不是 JSON

```
GET /v1/vector/nope      -> 404
content-type: text/plain; charset=utf-8
body: Not Found
```

`/v1` 的其余错误都是 `{error, message, detail}`。客户端（尤其根据 OpenAPI
生成的客户端）通常会 `response.json()`，这里会抛解析异常而不是得到一个可读的
错误对象。建议给 `/v1` 挂一个兜底 404，返回 `ErrorBody`。

---

## 已确认正常的部分（供对照）

- 三个 MCP mount（`/mcp/vector`、`/mcp/object`、`/mcp/graph`）`initialize`
  均 200；workbench 的 `GatewayClient` 能正常建会话、调用并解析结构化结果。
- `/v1/health` 同时报告 vector / object / graph，整体 `connected`。
- `chunks_upsert` 的逐块 provenance（`pages` / `sections`）优先于文档级字段，
  长度校验在 MCP 与 REST 两侧一致（422 信息清楚）。
- `search` 返回 `chunk_id` / `document_id` / `content` / `page` / `score` /
  `metadata.section`，与 workbench `RetrievedChunk` 互操作正常。
- 大对象（1.2 MB）经 `presign_put` → MinIO 直传 → `presign_get` 读回，字节一致。
- `object_remove_prefix` 正确删除前缀下所有对象；空前缀被 422 拒绝（合理）。
- `?bucket=` 在 `GET`/`HEAD`/`DELETE`/`LIST` 上均生效（问题只在写入路径，见 B2）。
