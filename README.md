# RoCE 存储网 PFC 队列互锁检测与清空预算规划服务

面向 RoCE 存储网转发停滞场景的网管辅助服务：接收**同一优先级、最多 12 个队列**的
**两轮遥测**（积压字节 `backlog_bytes`、累计发送字节 `sent_bytes`、等待的下游队列
`waits_for`），在等待图上识别 PFC 互锁闭环，按“清空队列后该队列退出当前等待关系”
试算，在**指定丢弃预算**内推荐一组能断开全部已识别闭环的队列并列出预计丢弃字节；
新遥测到达后用**最近两轮**复核原预案。证据不足、仍有环未解或预计丢弃超预算时，
结论一律提示**暂缓**。

- 技术栈：FastAPI + Pydantic v2 + 纯 Python 图算法（无外部图数据库）
- 启动方式：Docker Compose（推荐）或本地 uvicorn
- 自测：33 个 pytest 用例全部通过；两个可直接调用的演示脚本端到端自检通过

---

## 1. 需求与实现对照

| 需求 | 实现 |
| --- | --- |
| FastAPI 接收同一优先级最多 12 个队列的两轮遥测 | `POST /api/v1/analyze` 接收 `priority` + 恰好 `rounds[2]`，每轮 `queues` 1..12 个，Pydantic 强校验（超限/重复 ID/非法优先级返回 422） |
| 字段：积压字节、累计发送字节、等待下游队列 | `QueueTelemetry.backlog_bytes / sent_bytes / waits_for`；数值字段允许 `null` 表示缺测 |
| 两轮都积压、发送计数相同、等待关系未变的闭环才列为疑似死锁 | `app/engine.py`：SCC + 简单环枚举，逐环核验三条件，输出 `suspected_deadlocks` 及每条 criterion 的通过明细 |
| 缺测标为待确认 | 环上任一队列缺样本或关键字段为 `null` → `pending_confirmations`（含缺失字段定位），总体 `verdict=hold` |
| 按清空后队列退出当前等待关系试算 | 清空 = 从有向等待图删除顶点及其全部关联边；规划后用 Kahn 拓扑校验“确认子图无环” |
| 指定丢弃预算内推荐断开所有已识别闭环的队列，列出预计丢弃字节 | 枚举最多 `2^12=4096` 个子集求**带权反馈顶点集**，目标键 `(预计丢弃总量, 队列数, 队列ID字典序)` 取最优；每项给出 `estimated_drop_bytes`（= 最近一轮积压）与 `breaks_loop_ids` |
| 无解时说明原因 | `plan.status=infeasible`：给出无约束最小覆盖集合/代价、预算缺口、中文原因、上调预算建议，以及预算内“尽力方案”（明确标注不能保证断环） |
| 收到新遥测后用最近两轮复核原预案 | 会话接口逐轮追加（滚动保留最近 20 轮，分析恒取最近两轮）；`POST .../plans/{pid}/revalidate` 重跑检测并核对覆盖/预算/证据/原环存续，给出 `still_valid / resolved / revise_required / budget_exceeded / hold_evidence_insufficient` |
| 证据不足、仍有环未解或超预算时提示暂缓 | 一次性分析 `verdict=hold` + `hold_reasons`；复核结论非 `still_valid/resolved` 时均带暂缓/调整原因 |
| Docker Compose 启动 + 可直接调用的演示请求 | `Dockerfile` + `docker-compose.yml`（含健康检查）；`demos/demo_requests.sh`（curl+jq）、`demos/demo_flow.py`（标准库断言版）、`demos/example.http`、`demos/payloads/*.json` |

---

## 2. 目录结构

```
/workspace
├── app/
│   ├── __init__.py
│   ├── models.py        # Pydantic 模型与约束（12 队列上限、优先级 0..7、两轮）
│   ├── engine.py        # 图建模 / SCC / 环枚举 / 三条件判定 / 预算规划 / 预案复核
│   ├── store.py         # 线程安全的会话与预案内存存储
│   └── main.py          # FastAPI 路由、错误码、OpenAPI
├── tests/
│   ├── conftest.py      # 遥测构造辅助
│   ├── test_engine.py   # 算法与边界（17 个测试函数）
│   └── test_api.py      # API / 演示载荷 / 会话复核全流程（14 个测试函数，含 4 个参数化载荷）
├── demos/
│   ├── demo_requests.sh   # 可直接运行的 curl+jq 演示（5 个场景）
│   ├── demo_flow.py        # 纯标准库端到端断言演示（31 项断言）
│   ├── example.http        # VS Code / JetBrains REST Client 请求集
│   └── payloads/          # 演示请求体（4 个 analyze + 4 个会话轮次）
├── Dockerfile
├── docker-compose.yml
├── .dockerignore
├── requirements.txt
├── Makefile
├── pytest.ini
└── README.md
```

---

## 3. 快速开始

### 方式 A：Docker Compose（题目要求的方式）

```bash
docker compose up --build          # 构建并后台启动？前台运行见下
# 前台启动（日志直接输出）：
docker compose up --build
# 后台运行：
docker compose up --build -d
docker compose logs -f pfc-deadlock-api
```

服务监听 `http://localhost:8000`，健康检查：

```bash
curl http://localhost:8000/health
# {"status":"ok","service":"pfc-deadlock-planner","version":"1.0.0"}
```

交互式 API 文档：<http://localhost:8000/docs> ；规则说明：<http://localhost:8000/api/v1/info>。

停止：`docker compose down`。

### 方式 B：本地虚拟环境

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
# 或：make install && make run
```

> 本沙箱系统 Python 缺少 `ensurepip` 且无 root，实际验证时使用 `get-pip.py + virtualenv`
> 建好了 `.venv`（依赖与 `requirements.txt` 完全一致）。常规环境按上面的标准命令即可。

### 运行自测

```bash
.venv/bin/python -m pytest tests/          # 33 passed
# 或 make test
```

### 运行演示（服务启动后，另开终端）

```bash
bash demos/demo_requests.sh                # curl + jq，逐场景打印结论
# 或：make demo

.venv/bin/python demos/demo_flow.py        # 带断言的端到端自检（31 项）
# 或：make demo-py
```

也可以直接用 `demos/example.http` 在 REST Client 中逐条发送，或手工 curl 下面的请求。

---

## 4. API 一览

| 方法 & 路径 | 说明 |
| --- | --- |
| `GET /health`、`GET /api/v1/health` | 健康检查 |
| `GET /api/v1/info` | 判定规则、语义、枚举结论说明 |
| `POST /api/v1/analyze` | **主入口**：一次性提交两轮遥测 + 预算，返回检测与预案（别名 `/api/v1/pfc/analyze`） |
| `POST /api/v1/sessions` | 创建同优先级会话（可带默认预算） |
| `GET /api/v1/sessions` | 列出会话 |
| `GET /api/v1/sessions/{sid}` | 会话状态（轮数、轮次 ID、预案列表） |
| `POST /api/v1/sessions/{sid}/telemetry` | 追加一轮；满两轮自动分析最近两轮 |
| `POST /api/v1/sessions/{sid}/plans` | 用最近两轮生成并保存预算预案 |
| `GET /api/v1/sessions/{sid}/plans/{pid}` | 查询已保存预案 |
| `POST /api/v1/sessions/{sid}/plans/{pid}/revalidate` | **新遥测后用最近两轮复核原预案** |

### 4.1 一次性分析请求示例

```bash
curl -X POST http://localhost:8000/api/v1/analyze \
  -H 'Content-Type: application/json' \
  --data @demos/payloads/analyze_ring_adequate.json | jq
```

请求体骨架：

```json
{
  "priority": 3,
  "drop_budget_bytes": 50000,
  "rounds": [
    {
      "round_id": "R1",
      "collected_at": "2026-12-02T10:00:00Z",
      "queues": [
        {"queue_id": "Q1", "backlog_bytes": 12000, "sent_bytes": 104857600, "waits_for": ["Q2"]},
        {"queue_id": "Q2", "backlog_bytes": 8000,  "sent_bytes": 209715200, "waits_for": ["Q3"]},
        {"queue_id": "Q3", "backlog_bytes": 20000, "sent_bytes": 314572800, "waits_for": ["Q1"]}
      ]
    },
    { "round_id": "R2", "collected_at": "2026-12-02T10:01:00Z", "queues": [ /* 同上，计数/积压相同 */ ] }
  ]
}
```

关键响应（演示一场景的精简结果）：

```json
{
  "verdict": "recommend_clear",
  "suspected_deadlocks": [
    { "loop_id": "L01", "queue_ids": ["RoCE-P3-Q1", "RoCE-P3-Q2", "RoCE-P3-Q3"],
      "classification_detail": { "criteria_passed": {
        "both_rounds_backlogged": true,
        "sent_bytes_unchanged": true,
        "wait_relations_unchanged": true } } }
  ],
  "pending_confirmations": [],
  "plan": {
    "status": "feasible",
    "drop_budget_bytes": 50000,
    "recommended_clear": [
      { "queue_id": "RoCE-P3-Q2", "estimated_drop_bytes": 8000, "breaks_loop_ids": ["L01"] }
    ],
    "recommended_clear_queue_ids": ["RoCE-P3-Q2"],
    "total_estimated_drop_bytes": 8000,
    "budget_remaining_bytes": 42000,
    "covered_loop_ids": ["L01"],
    "verification": { "graph_acyclic_after_clear": true }
  },
  "hold_reasons": []
}
```

预算无解时 `plan.status="infeasible"`，例如预算 500：

```json
{
  "verdict": "hold",
  "plan": {
    "status": "infeasible",
    "minimum_cover": { "clear_queue_ids": ["RoCE-P3-Q2"], "total_estimated_drop_bytes": 8000 },
    "shortfall_bytes": 7500,
    "reason": "预算 500 字节不足以断开全部 1 个已识别疑似死锁闭环：……最小预计丢弃 8000 字节，超出预算 7500 字节。可选处置：上调丢弃预算至至少 8000 字节；……应暂缓自动清空。",
    "best_effort_within_budget": { "clear_queue_ids": [], "covered_loop_count": 0 }
  }
}
```

### 4.2 会话 + 复核流程（演示脚本 5 已自动化）

```bash
SID=$(curl -s -X POST localhost:8000/api/v1/sessions \
  -H 'Content-Type: application/json' \
  -d '{"priority": 3, "drop_budget_bytes": 20000}' | jq -r .session.session_id)

curl -s -X POST localhost:8000/api/v1/sessions/$SID/telemetry \
  -H 'Content-Type: application/json' --data @demos/payloads/session_round_1.json
curl -s -X POST localhost:8000/api/v1/sessions/$SID/telemetry \
  -H 'Content-Type: application/json' --data @demos/payloads/session_round_2.json

PID=$(curl -s -X POST localhost:8000/api/v1/sessions/$SID/plans \
  -H 'Content-Type: application/json' -d '{"drop_budget_bytes": 20000}' | jq -r .plan.plan_id)

# 新遥测（Q2 积压 8000 -> 26000，两轮一致）
curl -s -X POST localhost:8000/api/v1/sessions/$SID/telemetry -H 'Content-Type: application/json' \
  --data @demos/payloads/session_round_3.json
curl -s -X POST localhost:8000/api/v1/sessions/$SID/telemetry -H 'Content-Type: application/json' \
  --data @demos/payloads/session_round_4.json

# 用最近两轮（R3/R4）复核原预案
curl -s -X POST localhost:8000/api/v1/sessions/$SID/plans/$PID/revalidate | jq '{verdict, checks, fresh_plan}'
```

该演示的复核结论为 `budget_exceeded`：原集合 `[Q2]` 覆盖仍成立（环未变），但按最新积压
重算预计丢弃 26000 > 预算 20000（缺口 6000）；`fresh_plan` 自动给出同预算新最优
`[Q1]`（12000 字节，剩余 8000）。

---

## 5. 算法与判定口径

1. **等待图**：`u -> v` 表示队列 `u` 等待下游 `v`（PFC 反压）。被引用但未上报样本的
   下游 ID 也保留为节点（其无出边，不可能单独构成已测量环）。
2. **环发现**：Tarjan SCC 定位含环强连通分量（含自环/二元环），再用规范化 DFS
   枚举简单环（最小 ID 起点旋转，去重），报告数量有上限保护；**规划不依赖枚举完整性**。
3. **三条件判定**（逐环、逐队列留证）：
   - `both_rounds_backlogged`：环上每个队列两轮 `backlog_bytes` 均非 null 且 > 0
     （`0` 是真实测量，表示队列已空，不满足“积压”）；
   - `sent_bytes_unchanged`：两轮 `sent_bytes` 均非 null 且相等（累计发送无进展）；
   - `wait_relations_unchanged`：环上每条边在第 1 轮邻接表中同样存在
     （闭环拓扑稳定；队列额外的非环等待边变化会在证据中以 `wait_set_unchanged` 体现）。
   - 任一节点缺样本/字段 null → `pending_confirmation`；环存在但条件不满足 →
     `cycle_observed_not_deadlock`（如计数增长说明仍有转发，持续观察）。
4. **规划（可证明最优）**：构造“确认死锁子图” G\*（合格顶点 + 两轮稳定边）。
   候选清空集合 = G\* 中位于环上的顶点（≤12）。枚举全部子集，以
   `G* - S` 是否无环（Kahn）判定覆盖，目标键
   `(Σ 最近一轮 backlog, |S|, 排序后 ID 元组)` 取最小 → 预算内最优集合；
   预算约束为 `Σ cost ≤ budget`。预算内无可行覆盖时，另算无约束最小覆盖与缺口，
   并给出预算内覆盖环数最多的尽力方案。
5. **丢弃估算**：清空队列丢弃其当前缓冲，`estimated_drop_bytes(q) = 最近一轮
   backlog_bytes(q)`；响应同时保留两轮积压/计数便于审计。
6. **复核**：对最近两轮重跑同一分析；把原集合代回新确认子图做无环校验、按最新
   积压重算预算、检查待确认/缺测、按规范化签名比对原环 `persisted / pending /
   criteria_failed / disappeared`，再按优先级产出结论。

**结论优先级（复核）**：`resolved`（无确认环且无待确认）→ `revise_required`
（原集合不能覆盖新确认环）→ `hold_evidence_insufficient`（缺测/待确认/截断）→
`budget_exceeded`（数据完整但超预算）→ `still_valid`。

---

## 6. 演示场景一览

| 载荷 | 场景 | 预期结论 |
| --- | --- | --- |
| `analyze_ring_adequate.json` | 3 队列稳定环，预算 50000 | `recommend_clear`，清 `Q2`，丢弃 8000 |
| `analyze_ring_tight_budget.json` | 同环预算 500 | `hold` / `infeasible`，最小覆盖 8000，缺口 7500，附原因 |
| `analyze_missing_measurement.json` | R2 的 Q2 `backlog=null` | `hold` + 1 个 `pending_confirmation` |
| `analyze_two_rings.json` | 两环共享高价 Q3 | `recommend_clear`，清 `Q2+Q4`，合计 200，双环全覆盖 |
| `session_round_1..4.json` | 会话四轮：建预案 Q2(8000) → 新两轮 Q2 涨到 26000 | 复核 `budget_exceeded`，新推荐 Q1(12000) |

---

## 7. 已实现 / 已验证 / 未完成

### 已实现

- 完整 FastAPI 服务：一次性两轮分析、会话多轮摄入、预案保存、最近两轮复核、
  健康检查与 `/docs`、`/api/v1/info`；CORS 放开便于联调。
- 核心算法：等待图/SCC/简单环枚举、三条件判定与缺测待确认、中文证据明细、
  ≤12 队列子集枚举的预算最优反馈顶点集、无解原因与预算内尽力方案、
  复核覆盖/预算/证据/环存续全套检查与新预案。
- 工程交付：`Dockerfile`（python:3.11-slim、非 root、健康检查）、
  `docker-compose.yml`（端口 8000、健康检查、重启策略）、`.dockerignore`、
  `requirements.txt`、`Makefile`、`.gitignore`。
- 可直接调用的演示：`demos/demo_requests.sh`（curl+jq，5 场景）、
  `demos/demo_flow.py`（标准库、31 项断言）、`demos/example.http`、
  8 个演示 JSON 载荷。
- 测试：`tests/` 共 33 个用例，覆盖判定三条件正反例、缺测、零积压、自环、
  单环/双环/12 队列性能与最优性、预算无解/恰好相等、复核五种结论路径、
  API 校验（13 队列/优先级/轮数/重复 ID/404/409）以及全部演示载荷。

### 已验证（本环境实际执行）

- `python -m py_compile` 全部模块通过；`.venv/bin/python -m pytest tests/`
  **33 passed**。
- 用与容器相同的启动命令 `.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000`
  实际启动服务；`bash demos/demo_requests.sh` 退出码 0，5 个场景输出与预期一致
  （日志留存于构建会话 `/tmp/pfc-run/demo_sh.log`）。
- `python3 demos/demo_flow.py` 对在线服务执行 **31 项断言全部通过**。
- `docker-compose.yml` 通过 YAML 解析校验，服务名/端口/健康检查字段正确；
  OpenAPI 暴露 11 个路径并可由 `/openapi.json` 读取。
- 边界手工验证：自环推荐正确（成本 500）、预算 0 判无解（缺口 500）。

### 未完成 / 环境限制（如实说明）

- **本沙箱没有 Docker/容器运行时**（无 `docker`/`dockerd`/`podman`、无
  `/var/run/docker.sock`，且当前用户无 root/sudo），因此**未能在此环境实际执行
  `docker compose up --build`**；Dockerfile 与 compose 按标准写法编写，依赖版本
  已在同版本 Python 3.11 虚拟环境中成功安装并跑通全部功能，容器启动命令与本地
  验证用的 uvicorn 命令完全一致。在带 Docker 的目标机器上按第 3 节方式 A 即可启动。
- 存储为**进程内内存**（线程安全），服务重启后会话/预案丢失；需求未要求持久化，
  接口层已将存储集中在 `app/store.py`，如需跨重启可替换为 Redis/数据库实现。
- 环枚举为带上限的报告式枚举（默认每 SCC 200、总计 300）；极端稠密图可能截断
  环列表（响应会置 `cycles_truncated=true` 并触发暂缓提示），但**预算规划基于
  精确的确认子图无环校验与全子集枚举，结论不受枚举截断影响**。
- 未接入真实 PFC 交换机/遥测采集器（gNMI/Streaming Telemetry 等）；当前以
  JSON 遥测接口为准，载荷字段可直接由采集适配层转换。
- 未做压测/安全加固（鉴权、限流）；作为网管内网辅助服务，后续可在网关层加认证。
