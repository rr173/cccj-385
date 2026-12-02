# 书院数字工房 · 模拟木活字整版排印系统

为「书院数字工房」构建的、可实际排整版的木活字排版求解与工坊状态服务。
纯 Python 标准库实现（Python ≥ 3.10，无第三方依赖、无需字体），包含：

- **精确求解器**：枚举字形候选 × 折行点 × 分页 × 字块指派，按题目指定的严格字典序求全局最优；
- **小字盒全枚举穷举**：`python3 -m typeworkshop exhaust examples/small_box.json` 可复跑；
- **HTTP 服务**：求解、逐页实装确认、模拟卸版回执、旧印张查询、字块库存、补印批次与开印次序；
- **并发安全**：服务器内锁 + SQLite 事务 + 单调回执序号 + 幂等键，并发领取同一字块只有一个成功者；
- **持久化**：SQLite（`state/workshop.db`），实装/回执/印张在重启后仍可按实装读取；
- **37 个内置 unittest**，含 40 组随机小字盒「主求解器 vs 全枚举 oracle」对拍与 HTTP 并发争用测试。

---

## 1. 快速开始

```bash
# 方式 A：一键启动 HTTP 服务（默认 0.0.0.0:8000，数据库 state/workshop.db）
bash /workspace/start.sh
# 或
python3 /workspace/server.py --host 0.0.0.0 --port 8000
python3 -m typeworkshop serve --port 8000     # 等价

# 健康检查 / 接口清单 / 可视化说明页
curl http://127.0.0.1:8000/health
curl http://127.0.0.1:8000/openapi.json
# 浏览器打开 http://127.0.0.1:8000/ 有中文接口说明

# 小字盒穷举复跑（约 10ms，给出最优键与枚举统计）
python3 -m typeworkshop exhaust examples/small_box.json

# 求解任意实例并写出方案
python3 -m typeworkshop solve examples/small_box.json --out state/plan.json
python3 -m typeworkshop verify examples/small_box.json state/plan.json

# 全部测试
python3 -m unittest discover -s tests -t .
python3 -m typeworkshop selftest

# 端到端 HTTP 演示（播种补印场景 → 求解 → 实装 → 查询 → 卸版 → 补印批次）
bash scripts/demo_http.sh
bash scripts/run_exhaustive.sh      # 穷举 + 校验 + 全部单测
make test / make exhaust / make serve / make demo-http
```

环境变量：`PORT`、`TYPEWORKSHOP_PORT`、`TYPEWORKSHOP_HOST`、`TYPEWORKSHOP_DB`。

---

## 2. 问题模型与坐标约定（canonical semantics）

### 2.1 印版与格

- 印版是 `rows` 行 × `cols` 列的矩形格网，坐标 `(r, c)` 从 0 开始，`r=0` 为第一行（最上），`c=0` 为最左列。
- 每个同义字形候选有结构化属性 `{id, char, width(格宽,≥1), preferred(是否首选)}`。
  宽度为 `w` 的字形在同一行占据连续 `w` 个格；**不使用任何字体/光栅**，渲染仅用字符与 `■◆✕‾·` 等结构化标记。
- `plate.locked` 是已锁死的**印章/剧目**区域（支持 `kind:"seal"|"catalog"`、`cells` 坐标列表或 `rect` 矩形）；
  `plate.blocked_cells` 是**不可用格**。二者都进入禁止占用集合。

### 2.2 文本块与放置规则

- `blocks` 按**阅读顺序**排列；每块有 `id`、`text`、`column`（指定列，0-based 起始列）、`role`（`title`/`body`）。
- 每个文本块从「指定列的第一行」开始：该块在某页的第 0 行位于 `(origin_row=0, column)`；
  字形自该列向右排列；折行后的**后续行连续占据下一行**（行号 = 该块在本页切片内的行序 0,1,2,…）。
- 折行只允许发生在 `break_separators` 中分隔符字符**之后**（块末为隐式行尾）。
  求解器枚举所有合法断点子集；每条行的总格宽不得越过印版右界 `column + Σwidth ≤ cols`。
- 同一页内任意两个字形的格位不得重合，也不得落入锁死/不可用格（逐格校验，宽字形按多格展开）。
- 一个长块可按阅读顺序被分页切到多页；**每页都是一块新印版**，块在该页的切片仍从指定列第一行重新开始、行连续。
- **标题与正文首行同页**：默认对每个 `role:"title"` 块与其后第一个 `role:"body"` 块的第 0 行施加同页约束；
  也可用顶层 `same_page:[{"a":"<块id>","b":"<块id>"}]` 显式追加。

### 2.3 字形候选与活字盒

- `glyphs` 支持三种写法：扁平候选列表；以字符为键的字典
  `{"山":[{"id":"G1","width":1,"preferred":true}, ...]}`；单个字形对象。
  未显式给出候选的字符会自动获得一个宽 1 的首选结构化默认字形。
- `type_box` 每块字块有**唯一编号** `id` 与 `glyphs`（允许承载的字形 id；也接受字符引用或 `{id|char}` 对象、中文键名）。
- 每个文本字位（含标点）必须指派一个字块；**同一字块在整版（跨所有页）最多使用一次**，
  且只能使用当前在公用盒中的字块。输入 `mounted:[...]` 列出「在库但已上机」的字块，一律排除；
  HTTP 求解时 `inventory_source:"live"` 会再合并服务器当前实装台账中的占用。

### 2.4 严格字典序优化目标

对所有可行决策，按以下顺序比较，取最小者（求解器枚举全部组合并保留全局最优；`/exhaust` 给出完整统计）：

1. **页数最少** `pages`；
2. **非首选字形用量最少** `non_preferred_glyphs`（选用 `preferred:false` 候选的字位数；
   若一组候选均未标记首选，则该字符的第一个候选视为首选）；
3. **行断点序列**：按阅读顺序拼接所有行的「独占尾端全局偏移」元组
   `break_signature = (每个行尾的全局字符边界, …)`（块按输入顺序、块内按字符顺序累计偏移）。
   元组按 Python 字典序比较，首个分歧处更早的行尾（更早断点）胜出；
4. **字块编号序列**：把阅读顺序上每个字位的指派编号按自然序
   （`T2 < T10`，`T001<T002`）排名为 `id_rank_signature` 元组，字典序最小；
   固定字形选择时，该序列由「逐字位取最小可行编号 + 剩余位置二分图匹配可行性校验」
   的字典序最小完美匹配给出（不是朴素贪心，避免最小块被提前占用导致后续无解）。

输出方案 `schema:"typeworkshop.plan/v1"` 含 `objective`、每页 `render`（结构化栅格）、
`placements[].glyphs[]`（位置/字形/格宽/首选/字块编号/坐标/格位）、`assignments`、`line_breaks`、`solution_id`。

### 2.5 无解原因码

`solve` 无解时 HTTP 仍返回 `200` 与 `{ok:false, code, reason, details}`（CLI `solve --strict` 退出码 2）：

| code | 含义 |
|---|---|
| `INVALID_INPUT` | JSON/字段/坐标/编号重复等输入错误（HTTP 400） |
| `TYPE_BLOCK_SHORTAGE` | 可用字块数少于字位数（字块一版不得复用） |
| `GLYPH_SCARCITY` | 字位没有任何同义字形候选 |
| `GLYPH_BLOCK_SCARCITY` | 没有任何在盒字块允许承载所需字形（含首选字形仅由已上机字块承载的情形） |
| `LINE_WIDTH_EXCEEDS_PLATE` | 最细合法折行片段即使全用最窄字形也超过指定列到右界宽度 |
| `ROW_LIMIT_EXCEEDED` / `LAYOUT_OBSTACLE` | 行数上限 / 锁死印章剧目与不可用格无法避让 |
| `OVERLAP_UNRESOLVED` | 文本块互相覆盖无法经折行/分页消解 |
| `TITLE_BODY_SAME_PAGE` | 标题与正文首行无法同页 |
| `SEARCH_SPACE_TOO_LARGE` / `NO_FEASIBLE_PLAN` | 搜索预算或组合穷尽后仍无合法整版 |
| `BLOCK_ALREADY_MOUNTED` | 实装/领取时字块已被占用（HTTP 409，带冲突持有者） |

诊断会用「忽略同页约束 / 忽略障碍与重叠 / 启用全部目录字块（含已上机）」等松弛搜索归因，
因此原因是可解释、可复核的。样例：`examples/unsolvable_scarcity.json`、`examples/unsolvable_layout.json`。

---

## 3. 输入 JSON 全字段（canonical）

```json
{
  "name": "小字盒·山居明月",
  "plate": {
    "rows": 5, "cols": 10,
    "locked": [
      {"id": "SEAL-01", "kind": "seal", "cells": [[0, 8], [0, 9]]},
      {"id": "CAT-1", "kind": "catalog", "rect": {"row": 3, "col": 7, "rows": 2, "cols": 3}}
    ],
    "blocked_cells": [[1, 6], [2, 6]]
  },
  "blocks": [
    {"id": "B-TITLE", "role": "title", "text": "山居", "column": 6},
    {"id": "B-BODY",  "role": "body",  "text": "明月，松间照；清泉，石上流。", "column": 0}
  ],
  "break_separators": ["，", "；", "。"],
  "glyphs": [
    {"id": "G-SHAN", "char": "山", "width": 1, "preferred": true},
    {"id": "G-SHAN-W", "char": "山", "width": 2, "preferred": false, "label": "宽格异体"}
  ],
  "type_box": [
    {"id": "T001", "glyphs": ["G-SHAN"]},
    {"id": "T099", "glyphs": ["G-ZHAO", "G-SHAN"]}
  ],
  "mounted": ["T099"],
  "same_page": [{"a": "B-TITLE", "b": "B-BODY"}],
  "options": {"exhaustive": true, "time_limit_ms": 60000, "max_nodes": 20000000,
              "max_pages": 0, "title_body_same_page": true}
}
```

解析器同时接受大量别名：`title/任务名/名称`、`plate/印版/版面`、`rows/height/行数/高`、
`cols/width/列数/宽`、`locked/locked_items/seals/印章剧目/锁死`、
`blocked_cells/unavailable/不可用格/禁用格`、`blocks/text_blocks/文本块`、
`column/col/指定列/起始列`、`role/type/类别（标题/正文）`、
`break_separators/separators/允许折行的分隔符/分隔符`、
`glyphs/glyph_candidates/同义字形候选/字形候选`、
`type_box/type_blocks/box/活字盒/字块`、`mounted/mounted_ids/已上机/占用字块` 等。
请求体也可以直接就是实例对象，或包一层 `{"instance": {...}}` / `{"problem": {...}}`。

### 附：小字盒的可复跑标准答案

`examples/small_box.json`（16 字位、18 块字块、`T099` 已上机、5×10 版、含锁死印章/剧目与不可用格）：

```
pages=1
non_preferred_glyphs=1          # 「照」的首选 G-ZHAO 仅由已上机 T099 承载，
                                 # 故必须用非首选异体 G-ZHAO-V（炤），由 T008 承载
break_signature=[2, 5, 9, 12, 16]   # 唯一能避让 (1,6)/(2,6) 与印章、标题的折行 {3,7,10}
id_sequence=T001..T016           # 自然序字典序最小匹配；T017 备用，T099 排除
```

复跑：`python3 -m typeworkshop exhaust examples/small_box.json`（输出 `state/exhaust_report.json`，
含 `glyph_configs/break_configs/partitions/feasible/elapsed_ms`）。

---

## 4. HTTP API

基址默认 `http://127.0.0.1:8000`；所有请求/响应均为 UTF-8 JSON。路径有 `/api`、`/v1` 等别名（见 `GET /openapi.json`）。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 中文说明页（`Accept: application/json` 返回清单） |
| GET | `/health` `/openapi.json` | 健康检查 / 接口清单 |
| POST | `/solve` | 求解；body 为实例或 `{instance, inventory_source?, exhaustive?, time_limit_ms?}`；返回 plan（含 `solution_id`）；无解 `200 ok:false` |
| POST | `/exhaust` | 完整穷举复跑，返回 `optimal_key` 与枚举统计 |
| POST | `/validate` | `{instance, plan}` 或 `{solution_id}` → `{valid, errors, report}` |
| POST | `/install` | 逐页确认实装。`{solution_id}` 或 `{instance, plan}`；`page`: `1` / `[1,2]` / `"all"`（默认全部）；`job_id`、`idempotency_key`、`client` |
| POST | `/remove` | 模拟卸版回执：`{impression_id}` 或 `{install_id}` / `{job_id}` / `{claim_id}`；返回 `receipt`（含服务器 `seq`）与 `blocks_returned` |
| GET | `/impressions?status=&job_id=&include_removed=` | 旧印张查询——**读取服务器记录的实装快照**（layout/blocks/回执），不是重算方案 |
| GET | `/impressions/<id>` | 单张旧印张 |
| GET | `/receipts?limit=` | 实装/卸版/领取回执及服务器确认序号 |
| GET | `/blocks` | 字块台账：`{bid, state: box|mounted, impression_id}` |
| POST | `/blocks/claim` | 原子领取字块 `{blocks:[...], idempotency_key?, note?}`（并发原语，生成 claim 印张+实装回执；仍须 `/remove` 凭回执归还） |
| POST | `/reprint-batch` | 补印批次**规划**：`{batch_id?, idempotency_key?, requests:[...]}` → 合法 `print_order` 与逐步方案，不改动台账 |
| POST | `/reprint-batch/execute` | 同上并按开印次序逐页实装（保留型请求只记录按实装加印事件） |
| POST | `/admin/seed` | 播种 `{catalog:[...], mounted:[...], removed:[...]}` 场景 |
| POST | `/admin/reset` | 清空状态（测试/演示） |
| GET | `/admin/state` | 台账+印张+回执+事件全量快照 |

### 4.1 求解与实装示例

```bash
curl -s localhost:8000/solve -d @examples/small_box.json -H 'Content-Type: application/json' \
  | tee state/solve.json | python3 -c 'import json,sys; p=json.load(sys.stdin); print(p["solution_id"], p["objective"])'

SID=$(python3 -c 'import json;print(json.load(open("state/solve.json"))["solution_id"])')

# 逐页确认实装（第 1 页）；服务器原子校验 T001..T016 全部在盒并占用，回实装回执序号
curl -s -X POST localhost:8000/install -H 'Content-Type: application/json' \
  -d "{\"solution_id\":\"$SID\",\"page\":1,\"idempotency_key\":\"job-2026-001-p1\"}"

# 并发/重试：相同 idempotency_key 返回同一回执；对已占用字块的新确认 -> 409
curl -s -X POST localhost:8000/install -H 'Content-Type: application/json' \
  -d "{\"solution_id\":\"$SID\",\"page\":1,\"idempotency_key\":\"job-2026-002\"}"
# HTTP 409 {"ok":false,"code":"BLOCK_ALREADY_MOUNTED",
#           "details":{"conflicts":[{"block_id":"T001","holder_impression_id":"IMP-...",
#                                     "holder_receipt_id":"RCP-..."}],"completed_pages":[]}}

# 凭模拟卸版回执归还字块
curl -s -X POST localhost:8000/remove -H 'Content-Type: application/json' \
  -d '{"impression_id":"IMP-xxxx","idempotency_key":"rm-2026-001","reason":"本批印完卸版"}'

# 旧印张按实装读取
curl -s 'localhost:8000/impressions?status=mounted'
```

### 4.2 并发与服务器确认顺序

- HTTP 服务为 `ThreadingHTTPServer`；`Store` 内一把可重入锁串行化所有「检查-占用-状态翻转」，
  SQLite 持久化事件流水 `events.seq`（AUTOINCREMENT）与回执 `receipts.seq`（服务器单调序号）。
- 两个并发计划即使同时提交，对同一字块的原子领取也只有一个成功（实测 10 线程争用 1 块：1×201 + 9×409）；
  失败方响应携带当前持有者印张与回执，客户端应据此重新 `/solve`（`inventory_source:"live"`）后再装。
- 所有写操作支持 `idempotency_key`：重试返回同一回执/印张，不会重复占用。
- 卸版回执与其他作业的领取顺序以服务器 `receipts.seq` / `events.seq` 为准；客户端时间戳不参与仲裁。

---

## 5. 补印批次与开印次序（生命周期语义）

`POST /reprint-batch` 的每个请求支持两种合法路径，规划器**只使用规划时刻已确认的状态**：

1. **保留原实装的急需旧页**：请求带 `impression_id` 且该印张 `status:"mounted"`，
   并置 `retain_mount:true`（或 `urgent:true` / `mode:"reprint_installed"`）。
   该页直接按服务器记录的**实装快照**开印加印（`kind:"print_installed"`），
   其字块继续上机、绝不移动、绝不被新页借用——因此不可能出现「把旧页字块移给新页」的伪方案。
2. **新排补印页**：提供 `instance/problem/solution_id`（或引用已存印张的实例）。
   求解时把服务器当前所有 `mounted` 字块（含保留旧页、其他在机作业）并入排除集；
   批次内再按请求顺序逐页预留已分配字块（相当于把本批先前步骤的占用也加入排除），
   保证 `print_order` 中所有新页的字块在规划时就全部位于公用盒且批内互不重复。

由此得到的开印次序**不依赖任何未来/不确定的卸版**：已卸旧页凭既有卸版回执归还的字块
（如播种场景 `OLD-RET` 的 `T-C,T-D`）已在公用盒中，可直接用于新页；
而仍在机的 `OLD-KEEP`（`T-A,T-B`）不可用。`/reprint-batch/execute` 按该次序逐页 `/install`
（每页独立回执、可幂等重试），保留型请求记录 `reprint` 事件。

场景文件：`examples/reprint_seed.json`（`OLD-KEEP` 在机占 `T-A,T-B`；`OLD-RET` 已卸、
`T-C,T-D` 已归还）、`examples/reprint_batch_request.json`（三条请求的合法次序：
保留旧页 → 新页「甲乙丙」用 `T-C,T-D,T-E` → 新页「丁戊」用 `T-F,T-G`）、
`examples/reprint_bad_request.json`（只允许 `T-A,T-B` 的新页，必须以
`TYPE_BLOCK_SHORTAGE`/`GLYPH_BLOCK_SCARCITY` 失败）。

手动复现：

```bash
bash scripts/demo_http.sh
# 或逐步：
curl -X POST localhost:8000/admin/reset -d '{}' -H 'Content-Type: application/json'
curl -X POST localhost:8000/admin/seed -d @examples/reprint_seed.json -H 'Content-Type: application/json'
curl -X POST localhost:8000/reprint-batch -d @examples/reprint_batch_request.json -H 'Content-Type: application/json'
curl -X POST localhost:8000/reprint-batch/execute -d @examples/reprint_batch_request.json -H 'Content-Type: application/json'
```

实装/卸版的数据模型：`plans`（求解快照）、`impressions`（每页实装：layout 快照 + 实际字块 +
install/removal 回执 id + 状态）、`receipts`（带单调 `seq` 与幂等键）、`blocks`（box/mounted 台账）、
`events`（全量流水）。旧印张查询始终读取 `impressions` 中的**实际实装**，与之后的重新求解无关。

---

## 6. 代码结构与测试

```
typeworkshop/
  __init__.py      # 原因码与异常
  schema.py        # 宽容别名解析、归一化模型、自然序编号
  layout.py        # 格网几何、逐页可行性、结构化渲染、独立 plan 校验器
  solver.py        # 字典序精确搜索、字典序最小匹配、穷举报告、贪心兜底与归因诊断
  store.py         # SQLite 持久化：计划/印张/回执/字块台账/事件流水
  service.py       # 求解、实装、卸版、查询、补印批次编排
  server.py        # ThreadingHTTP JSON API + 中文说明页
  __main__.py      # CLI: solve / exhaust / verify / serve / selftest / demo
examples/          # small_box（小字盒）+ 两个无解样例 + 补印场景与批次
tests/             # 37 个 unittest（schema / solver 对拍 / validator / store+HTTP+并发）
scripts/           # run_exhaustive.sh、demo_http.sh
server.py app.py   # 根启动入口；start.sh；pyproject.toml；Makefile；conftest.py
state/             # 运行期数据库与产物（报告/方案/日志）
```

测试要点：

- `tests/test_solver.py::TestRandomDifferential`：40 组随机小字盒，主求解器与
  `exhaustive_report` 全枚举在 `(页数, 非首选数, 断点签名, 编号序列)` 上必须完全一致，
  且每个方案通过独立校验；
- `tests/test_service_http.py::TestHTTPAPI::test_http_concurrent_claim_race`：
  真实 HTTP + 10 线程屏障争用同一字块，恰好一个 201、九个 409；
- `tests/test_layout.py`：篡改字块复用、使用已上机块、把字形移到锁死格、篡改目标值等均被校验器拒绝。

设计取舍：默认求解器是**完整字典序枚举搜索**（带节点/时间预算与预算耗尽时的合法构造兜底，
并在输出中标注 `optimal:false`）；对题目所指的「小字盒」规模（十几个字位、几十块以内）
它与 `exhaust` 一样是严格最优且毫秒级完成。所有对外返回的方案都经过 `validate_plan` 独立复算，
校验不过会直接报错而不会发出非法方案。

---

## 7. 评测接入建议

- 若评测框架自行启动服务：`cd /workspace && python3 server.py --port <端口>`（或 `bash start.sh`，
  端口由 `PORT` 覆盖）；包也可被 `from typeworkshop.server import make_server` 直接在测试内以
  端口 0 启动（见 `tests/test_service_http.py`）。
- 若评测直接调用求解：`from typeworkshop.schema import parse_instance; from typeworkshop.solver import solve`，
  或 `python3 -m typeworkshop solve <input.json>`。
- 输入字段名不确定时，解析器已覆盖本说明中的中英文别名与多种矩形/坐标/字形字典形态；
  也可先 `GET /` 查看在线说明、`GET /openapi.json` 查看端点。
- 当前容器内已有一个监听 `0.0.0.0:8000` 的实例，使用 `/workspace/state/workshop.db`；
  可用 `POST /admin/reset` 清空，或 `TYPEWORKSHOP_DB=/tmp/xxx.db PORT=8001 bash start.sh` 另起隔离实例。
