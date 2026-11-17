# Dependency Alert API

值班工程师面对一串服务故障告警时，需要先处理真正的**上游根因故障**，同时保留尚未恢复的
下游告警但予以抑制。本服务用 **FastAPI + SQLite（WAL）** 实现：

- 整版提交服务依赖图（`A` 依赖 `B`，则 `B` 是 `A` 的上游）；
- 带**每服务递增正整数序号**上报故障 / 恢复，支持幂等重试、冲突拒绝、迟到不回退；
- 查询时动态计算**需处理故障**与**被抑制故障**及其上游根因；
- 替换依赖图时按服务名保留状态，恢复后下游自动重新归类，无需重报；
- 按服务记录**归因变更历史**：每次有效上报或成功换版后分类 / 根因发生变化即留痕，
  供事故复盘追查服务为何从待处理变成被抑制、或恢复后再次报警；
- 所有写操作走序列化事务，并发上报 / 换版 / 查询不会混合不同已提交状态。

## 运行

### Docker Compose（推荐）

```bash
docker compose up --build
# API:   http://localhost:8000
# 文档:  http://localhost:8000/docs   （Swagger UI，可直接操作）
# 健康:  http://localhost:8000/health
```

SQLite 数据文件保存在命名卷 `alert-data`（容器内 `/data/alerts.db`）。

### 本地直接运行

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
ALERT_DB_PATH=./data/alerts.db uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/graph` | 整版替换依赖图。校验失败（环路 / 未知引用 / 重名 / 重边 / 自依赖）返回 `422` 并**保留旧版** |
| `GET` | `/graph` | 读取当前已提交图（含内部修订号 `revision`） |
| `POST` | `/reports` | 上报故障 / 恢复 |
| `GET` | `/alerts` | 查询告警分类（需处理 / 被抑制 / 根因 / 路径） |
| `GET` | `/attribution/changes` | 按服务查询归因变更记录（发生顺序） |
| `POST` | `/admin/reset` | 清空全部数据（测试 / 运维辅助） |
| `GET` | `/health` | 健康检查 |

### 提交依赖图

```json
POST /graph
{
  "version": "v1",
  "services": [
    {"name": "A", "dependencies": ["B", "C"]},
    {"name": "B", "dependencies": ["D"]},
    {"name": "C", "dependencies": ["D"]},
    {"name": "D", "dependencies": []}
  ]
}
```

`dependencies` 中列出的是**上游**服务；所有被引用服务必须在同一次提交中出现，
整图必须是 DAG（Kahn 算法检环）。每次成功提交 `revision` 递增。

### 上报故障 / 恢复

```json
POST /reports
{"service": "B", "seq": 7, "status": "fault"}
```

序号 `seq` 为**每个服务各自维护的严格递增正整数**，规则：

| 情况 | 结果 |
| --- | --- |
| `seq > last_seq` | 应用新状态 |
| `seq == last_seq` 且内容相同 | 幂等重试，`applied=false, duplicate=true`，状态不变 |
| `seq == last_seq` 但内容不同（fault/recover 互斥） | `409 conflict`，状态不变 |
| `seq < last_seq`（迟到上报） | `409 conflict`，**绝不回退状态** |
| 服务不在当前图中 | `404 unknown_service` |
| `seq <= 0` | `422`（请求体校验） |

序号允许有空洞（如 1 之后直接 3）。每次上报（含被拒绝的）都写入 `events` 审计表。

### 查询告警

```json
GET /alerts
{
  "graph_revision": 1,
  "graph_version": "v1",
  "services": ["A", "B", "C", "D"],
  "actionable_faults": [{"service": "D", "last_seq": 1}],
  "suppressed_faults": [
    {
      "service": "B",
      "last_seq": 1,
      "root_causes": ["D"],
      "paths": [["B", "D"]]
    }
  ],
  "down_services": ["B", "D"],
  "unreported_services": ["C"],
  "healthy_services": []
}
```

## 抑制规则（核心语义）

1. 只有当前仍处于故障（down）状态的服务才会出现在 `actionable_faults` 或
   `suppressed_faults` 中，两类互斥且并集恰为全部 down 服务。
2. **根因**：故障且没有任何故障上游的服务。根因永远是需处理故障。
3. 一个非根因故障被抑制，当且仅当存在一条到达某根因的依赖路径，且**路径上每个节点都
   处于故障中**。
4. 健康节点或**从未上报**的节点会截断路径：其下游即使故障也不能经由该路径被抑制；
   若所有路径都被截断，该故障仍归入需处理。
5. 分类是查询时根据当前图 + 当前状态**动态计算**的。服务恢复、依赖图换版后立即重新
   归类，不需要下游重新上报。

## 换版与状态保留

- 服务状态（up/down、最后序号）独立于图存储，按服务名为主键。换版后同名服务的状态与
  序号历史原样保留；被移除服务的状态行不删除但不会出现在查询中，将来重新加入时恢复可见。
- 新图中首次出现的服务归入 `unreported_services`。

## 归因变更记录（复盘 API）

```
GET /attribution/changes?service=A[&limit=20]
```

返回该服务按发生顺序（全局自增 `id`）排列的归因变更，每条记录包含触发来源与变化前后的
分类、根因集合，以及记录对应的已提交图修订号：

```json
{
  "service": "A",
  "count": 2,
  "changes": [
    {
      "id": 3,
      "service": "A",
      "trigger_type": "report",
      "trigger_ref": 1,
      "graph_revision": 1,
      "before_classification": null,
      "after_classification": "suppressed",
      "before_root_causes": null,
      "after_root_causes": ["D"],
      "recorded_at": "2026-11-17T04:39:45.342Z"
    },
    {
      "id": 7,
      "service": "A",
      "trigger_type": "report",
      "trigger_ref": 2,
      "graph_revision": 1,
      "before_classification": "suppressed",
      "after_classification": "actionable",
      "before_root_causes": ["D"],
      "after_root_causes": ["A"],
      "recorded_at": "2026-11-17T04:41:02.118Z"
    }
  ]
}
```

字段与记录规则：

- `trigger_type`：`report`（有效故障 / 恢复上报）或 `graph_revision`（成功换版）；
  `trigger_ref` 分别为**上报序号**或**图修订号**。
- 分类取值：`actionable`（需处理）、`suppressed`（被抑制）、`recovered`（恢复结束）、
  `removed`（移出图结束）。
- 仅当**分类或上游根因集合发生变化**才插入一条记录；路径数量变化但分类与根因不变
  （例如新增一条同根因的全故障路径）不产生记录。
- **结束记录**：服务恢复（`-> recovered`）或在换版中被移出图（`-> removed`）都会留痕；
  服务重新加入图且仍处于故障时，会从 `removed` 重新变为 `actionable` / `suppressed`。
- 同号幂等重试、被拒上报（404/409/422）、校验失败的换版**不产生任何变更记录**；
  拓扑与状态均无变化的换版同样不产生记录。
- 变更记录与状态 / 图写入在**同一个 `BEGIN IMMEDIATE` 事务**内提交：写入失败整体回滚，
  不会留下部分历史；记录中的触发原因与分类必然对应同一个已提交状态，重启后仍可查询。
- 查询参数：`service` 必填（缺失返回 `422`）；`limit` 可选且必须为正整数；
  查询无记录的服务返回空列表。
- `POST /reports` 与 `POST /graph` 的响应新增 `change_count`，告知本次提交写入了多少条
  归因变更记录。

## 并发模型

- SQLite 开启 WAL；每个写事务以 `BEGIN IMMEDIATE` 开始，写者全局串行化，遇
  `SQLITE_BUSY` 短时重试。
- 读事务持有单一已提交快照，因此换版与查询并发时，每次 `/alerts` 或
  `/attribution/changes` 看到的节点集、边、修订号与归因记录必然属于同一个已提交版本，
  不会出现混合状态。
- 归因变更的快照对比、记录插入与状态 / 图变更共享同一写事务，故触发原因（上报序号或
  图修订号）与记录的分类永远对应同一已提交状态，崩溃时二者同时回滚。
- 每个请求使用独立的线程级连接，请求结束即关闭。

## 自测

`tests/selftest.py` 仅依赖标准库，对运行中的服务做端到端校验：

```bash
python tests/selftest.py                      # 默认 http://127.0.0.1:8000
BASE_URL=http://localhost:8000 python tests/selftest.py
# 容器内：docker compose exec alert-api python tests/selftest.py
```

覆盖：图校验与原子替换、序号幂等 / 冲突 / 迟到语义、全故障路径抑制与健康 / 未上报截断、
恢复即时重分类、换版状态保留、归因变更记录（首次留痕、重试 / 拒报 / 失败换版不留痕、
恢复与移出图结束记录、重入图、链式连续性与查询参数），以及同序号并发重试、同序号异内容
竞争、多序号乱序竞争、并发换版、换版与查询交错等关键并发场景（共 89 项断言）。

## 目录结构

```
app/
  main.py            FastAPI 路由与异常映射
  database.py        SQLite 连接、schema、事务管理
  graph_service.py   图校验、整版替换、告警分类
  report_service.py  上报序号语义
  attribution.py     归因分类（与 /alerts 共用的纯函数）、变更对比与历史查询
  schemas.py         Pydantic 模型
  errors.py          领域错误
tests/selftest.py    端到端自测（标准库）
Dockerfile, docker-compose.yml, requirements.txt
```
