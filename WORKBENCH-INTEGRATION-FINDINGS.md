# Workbench ↔ Store 对接问题记录（第二轮）

> 本文由 rag-workbench 侧维护，只记录问题与证据，不修改 rag-store 代码。
> 第一轮记录的回应见 `RAG-STORE-CHANGES.md`（`174c99a`、`5350537`），本轮在其之上复核。
> 复核时间：2026-12-11。环境：rag-store `127.0.0.1:1578`，`dev` 认证，
> 后端 `10.63.59.6` 上的 Milvus / MinIO / Neo4j（均健康）。
> 所有结论都经过实机验证，MCP 与 REST 两条路径分别测过。

## 第一轮问题的复核结果

| 编号 | 结论 | 证据 |
|---|---|---|
| B1 对象 key 白名单 | **已修复** | `documents/d1/报告 (1).pdf`、`my report #2 (final).pdf` 经 MCP 与 REST 均写入成功，MinIO 里是原名 |
| B2 REST `PUT ?bucket=` | **已修复** | OpenAPI 五个对象路由都带 `bucket` 参数；`PUT …?bucket=apptest-bucket-lightrag` 写入该 bucket |
| B3 超内联上限 | **已修复** | REST 返回 `413 payload_too_large` + `detail.presign_endpoint`；MCP 报错文本保留 `presign_get` 字样 |
| B4 401 错误体 | **已修复** | `{"error":"invalid_token","message":"Authentication required","detail":null}`，`WWW-Authenticate` 不变 |
| B5 MCP 服务名 | **已修复** | `initialize` 返回 `rag-store-vector` / `rag-store-object` / `rag-store-graph` |
| B6 `chunks_list` metadata | **已修复** | `chunks_list` 与 `search` 回读同构（`doc_name`、`section`、`chunk_index`、`embedding_model`、`collection`、`extra`） |
| B7 `collection_drop` | **已确认可用** | MCP `collection_drop` 与 `DELETE /v1/vector/collections/{c}` 均可用，不存在返回 404 |
| B8 未知 `/v1/*` 404 | **已修复** | 返回 `application/json` 的 `ErrorBody` |

写操作不再自动建 bucket（`5350537`）这一条，workbench 侧已按建议补齐：
`clients/object_store.py` 在每次写入前 `bucket_ensure`，不做进程内缓存（bucket 在两次
写入之间被删时，缓存会让后续写入永久 404）。超过内联上限的 pre-sign 路径同样生效。

---

## 新发现

| 编号 | 严重度 | 位置 | 一句话 |
|---|---|---|---|
| C1 | **高** | object key | 单段 255 字节上限未校验、未文档化；超长 key 的读路径返回 422 而非 404 |
| C2 | **高** | 文档 / MCP | 回复里的 `quote(filename)` 只适用 REST；MCP 会原样存储百分号编码 |
| C3 | 中 | object 删除 | 单对象删除的 `removed` 恒为 1，从未存在也报删了 1 个 |
| C4 | 中 | object 路由 | `DELETE /v1/objects/buckets/<name>` 被当成删 key `buckets/<name>` |
| C5 | 低 | bucket 创建 | `POST /v1/objects/buckets?bucket=` 静默忽略查询参数 |
| C6 | **高** | `/metrics` | `metrics.CONTENT_TYPE` 未定义，`GET /metrics` 恒定 500 |

### C1（高）对象 key 的**单段 255 字节**上限既没校验也没写进文档

**现象**：网关按 S3 规则校验整个 key ≤1024 字符，但 MinIO 还有一条更窄的限制：
**任一路径段（以 `/` 分隔）的 UTF-8 字节数 ≤255**。网关没有检查它，于是

```
put  probe/<255 字节>       -> 200
put  probe/<256 字节>       -> MinIO put failed: XMinioInvalidObjectName,
                               "Object name contains unsupported characters."
```

`1024` 与 `255` 之间这个区间，`docs/API.md` 只提到 1024，客户端会以为什么 key 都行。
workbench 已经自己按 255 字节裁剪并保留扩展名（`core/object_keys.py`），不影响使用，
但这是**契约缺口**：任何其它客户端都会踩到。

**更麻烦的是错误语义**（同一个根因）：

| 请求 | 现在 | 应该 |
|---|---|---|
| `PUT` 单段 >255 字节 | `422 invalid_request`，message 是 `MinIO put failed … XMinioInvalidObjectName` | `422` + 说明是**长度**超限（文案写的是 "unsupported characters"，与长度无关） |
| `GET`/`HEAD`/`stat` 单段 >255 字节（对象**不存在**） | `422 invalid_request`，`MinIO get failed … BadRequest` | `404 not_found`——上层无法从 `422` 判断"该对象不存在"，只能当成请求写错了 |

**建议**：在 `sdk/validation.py` 的 key 规则里加一条"每段 ≤255 字节"，文档同步。
这样上表的三种情况都变成请求校验失败（`422`）或正常成功，`get` 不会再落到
MinIO 的 `BadRequest`。

### C2（高）`quote(filename)` 的建议对 MCP 客户端是**错的**

`RAG-STORE-CHANGES.md` 写：

```python
key = f"documents/{doc_id}/{quote(filename, safe='/')}"
```

这条只对 **REST** 成立。MCP 把 key 当普通字符串参数，不做任何 URL 解码，所以
百分号编码会被**原样存储**：

```
MCP object_put  probe/中文 (v2) #1.txt
             -> MinIO: probe/中文 (v2) #1.txt
MCP object_put  probe/%E4%B8%AD%E6%96%87 (v2) %231.txt
             -> MinIO: probe/%E4%B8%AD%E6%96%87 (v2) %231.txt   ← 字面量
```

两者都能读回（读的时候也按字面量匹配），所以不会报错，但对象名已经和用户上传的
文件名无关；`Content-Disposition` 也只能还原出编码串。

**根因**：REST 走 Starlette 的路径参数，`%XX` 在进入 handler 前就被解码；MCP 没有
这一步。**同一个 key 在两条路径上的写法不同。**

workbench 的处理：key 一律用**原文件名**（MCP 路径），REST 侧只用 MCP，不涉及编码。

**建议**：`docs/API.md` 4.3 节把"客户端仍需百分号编码"限定为 REST；MCP 段落明确
"MCP 的 `key` 是字面量，不要编码"。否则按回复里的示例改代码的 MCP 客户端会把
`%E6%8A%A5` 存进 MinIO。

### C3（中）单对象删除的 `removed` 恒为 1

```
DELETE /v1/objects/probe/ghost.txt   -> 200 {"removed":1,"keys":["probe/ghost.txt"]}
DELETE /v1/objects/probe/ghost.txt   -> 200 {"removed":1,"keys":["probe/ghost.txt"]}
```

对象从未存在，`removed` 却恒为 `1`。S3 的 DELETE 本身是幂等的（不报错是对的），
但 `removed` 这个字段声称"删掉了 1 个"，调用方无法据它判断是否真的有过东西。
`remove_prefix` 的行为是对的（按实际列举数量计），单对象删除了不一致。

**建议**：`removed` 改成 `0/1`（先 `stat_object`，或把 `remove_object` 的返回值改成
`false`），或者干脆去掉 `removed`，只回 `{bucket, key}`。

### C4（中）`DELETE /v1/objects/buckets/<name>` 被当成 key 删除

```
DELETE /v1/objects/buckets/apptest-bucket
-> 200 {"removed":1,"keys":["buckets/apptest-bucket"]}
```

路径 `/v1/objects/{key}` 的 `{key}` 匹配 `buckets/apptest-bucket`，于是这次删除被
解释成"删掉 key 为 `buckets/apptest-bucket` 的对象"。bucket 本身没删（确实也没有删
bucket 的接口），但请求**静默地做了一件别的事**——调用方以为删了 bucket，实际删了
一个碰巧同名的 key。

**建议**：要么加 `DELETE /v1/objects/buckets/{bucket}`，要么让 `/v1/objects/buckets`
这条前缀不落进 `{key}` 路由（返回 `405` / `404 not_found` 并说明"不支持删除 bucket"）。
静默误删比明确报错糟。

### C5（低）`POST /v1/objects/buckets?bucket=` 静默忽略查询参数

```
POST /v1/objects/buckets?bucket=query-only-bucket
-> {"bucket":"apptest-bucket","created":false}
```

响应永远回显默认 bucket：`?bucket=` 既不生效也不报错。其它五个对象路由都用
`?bucket=`，只有这条用 body，形状不一致。与你们"手误的 `?bucket=` 不该静默生效"的
立场一致，那至少应在 `?bucket=` 与 body 不一致时拒绝（`422`），而不是忽略。

**建议**：`?bucket=` 与 body 同时出现且不同时返回 `422`；或者文档里明确"此路由只认
body"。

### C6（高）`GET /metrics` 返回 500：`metrics.CONTENT_TYPE` 未定义

**现象**：任何无鉴权请求都得到 500，Prometheus 抓不到任何指标。

```
$ curl -i http://127.0.0.1:1578/metrics
HTTP/1.1 500 Internal Server Error
content-type: text/plain; charset=utf-8
Internal Server Error
```

网关日志：

```
File "/home/parakeet/code/RAG/rag-store/rag_store/gateway/main.py", line 103, in _metrics
    return Response(metrics.render(), media_type=metrics.CONTENT_TYPE)
AttributeError: module 'rag_store.sdk.metrics' has no attribute 'CONTENT_TYPE'
```

`rag_store/sdk/metrics.py` 里只有 `render()`，从来没有定义 `CONTENT_TYPE`
（`git grep CONTENT_TYPE` 在整个仓库里只有 `gateway/main.py:103` 这一处引用）。
指标本身在内存里正常累加，只是无法导出。

**建议**：改成字面量 `"text/plain; version=0.0.4; charset=utf-8"`（Prometheus 的
标准 exposition 类型），或在 `metrics.py` 里补上该常量并加一条测试钉住
`/metrics` 返回 200 且 `content-type` 正确。

---

## 已复核但**不是**问题（记录备查）

- `presign GET` 对不存在的对象返回 `200` + URL，由 MinIO 自己回 404——S3 的正常语义。
- 健康检查新增的 `bucket_ready` 字段：workbench 只在 `/api/ingest/targets` 读取它，
  不依赖精确形状，新增字段无影响。
- REST 与 MCP 存档的 key 在字符串层面不同（见 C2），但 workbench 只用 MCP，不存在
  跨路径混用。
- 审计表的 `bytes_out` 两条路径都没有填（恒为 0）。不是错误，但该字段目前没有
  信息量，排查流量时不要依赖它。
- `GET /healthz` 正常（200），语义是"进程存活"，与后端连通性无关；后端状态看
  `/v1/health` 或 MCP 的 `health`。
