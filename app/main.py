"""FastAPI 入口：PFC 队列互锁检测与清队列预算规划服务。

启动（本地开发）：
    .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload

容器：
    docker compose up --build

主要路由
--------
- ``GET  /health``                         健康检查
- ``GET  /api/v1/info``                    能力与判定规则说明
- ``POST /api/v1/analyze``                 一次性提交两轮遥测，返回检测+预算预案
- ``POST /api/v1/sessions``                创建持续接收遥测的会话
- ``GET  /api/v1/sessions``                列出会话
- ``GET  /api/v1/sessions/{sid}``          查看会话状态
- ``POST /api/v1/sessions/{sid}/telemetry`` 追加一轮遥测（满两轮即分析最近两轮）
- ``POST /api/v1/sessions/{sid}/plans``    用最近两轮生成预算清空预案
- ``GET  /api/v1/sessions/{sid}/plans/{pid}``
- ``POST /api/v1/sessions/{sid}/plans/{pid}/revalidate`` 新遥测后复核原预案
"""
from __future__ import annotations

from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware

from . import __version__
from .engine import analyze_rounds
from .models import (
    AnalysisRequest,
    PlanCreateRequest,
    RoundIngestRequest,
    SessionCreateRequest,
)
from .store import (
    NotEnoughRounds,
    PlanNotFound,
    PriorityMismatch,
    SessionNotFound,
    store,
)

app = FastAPI(
    title="RoCE PFC 队列互锁检测与清空预算规划服务",
    description=(
        "接收同一优先级最多 12 个队列的两轮遥测（积压字节/累计发送字节/等待下游队列），"
        "识别满足『两轮都积压、发送计数相同、等待关系未变』的疑似死锁闭环，"
        "缺测闭环标记待确认；按『清空后队列退出当前等待关系』试算，"
        "在指定丢弃预算内推荐断开全部已识别闭环的队列集合并列出预计丢弃字节；"
        "支持新遥测到达后用最近两轮复核原预案。证据不足/仍有环/超预算时结论为暂缓。"
    ),
    version=__version__,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health", tags=["meta"], summary="健康检查")
def health() -> dict[str, Any]:
    return {"status": "ok", "service": "pfc-deadlock-planner", "version": __version__}


@app.get("/api/v1/health", tags=["meta"], summary="健康检查（版本化路径）")
def health_v1() -> dict[str, Any]:
    return health()


@app.get("/", tags=["meta"], summary="服务入口说明")
def root() -> dict[str, Any]:
    return {
        "service": "pfc-deadlock-planner",
        "version": __version__,
        "docs": "/docs",
        "health": "/health",
        "endpoints": [
            "POST /api/v1/analyze",
            "POST /api/v1/sessions",
            "POST /api/v1/sessions/{session_id}/telemetry",
            "POST /api/v1/sessions/{session_id}/plans",
            "POST /api/v1/sessions/{session_id}/plans/{plan_id}/revalidate",
        ],
    }


@app.get("/api/v1/info", tags=["meta"], summary="能力、判定规则与语义说明")
def info() -> dict[str, Any]:
    return {
        "max_queues_per_priority": 12,
        "priority_range": [0, 7],
        "required_rounds": 2,
        "deadlock_criteria": [
            "环上每个队列两轮 backlog_bytes 均存在且大于 0（两轮都积压）",
            "环上每个队列两轮 sent_bytes 相等（累计发送无进展）",
            "环上每条 waits_for 边在两轮中均存在（等待关系未变）",
        ],
        "missing_data_policy": "任一环上队列缺样本或关键字段为 null，该环标记 pending_confirmation（待确认），总体结论为暂缓",
        "clear_simulation_semantics": "清空队列 q = 从等待图删除顶点 q 及其全部关联边；预计丢弃字节 = 最近一轮 q 的 backlog_bytes",
        "planner": "枚举最多 2^12 个子集求预算内最小预计丢弃的反馈顶点集，同价取队列数最少、ID 字典序最小",
        "verdicts": {
            "recommend_clear": "证据充分且预算内存在断开全部确认环的集合，可执行",
            "hold": "证据不足/预算无解/校验后仍有环，提示暂缓",
            "no_suspected_deadlock": "未发现满足三条件的闭环",
        },
        "revalidate_verdicts": [
            "still_valid",
            "resolved",
            "revise_required",
            "budget_exceeded",
            "hold_evidence_insufficient",
        ],
    }


# ---------------------------------------------------------------------------
# 一次性两轮分析（演示主入口）
# ---------------------------------------------------------------------------

@app.post(
    "/api/v1/analyze",
    tags=["analysis"],
    summary="提交两轮遥测，返回疑似死锁闭环与预算内清空预案",
)
def analyze(req: AnalysisRequest) -> dict[str, Any]:
    return analyze_rounds(
        req.rounds[0],
        req.rounds[1],
        budget=req.drop_budget_bytes,
        priority=req.priority,
    )


# 兼容别名
@app.post("/api/v1/pfc/analyze", tags=["analysis"], include_in_schema=False)
def analyze_alias(req: AnalysisRequest) -> dict[str, Any]:
    return analyze(req)


# ---------------------------------------------------------------------------
# 会话式多轮遥测 + 预案 + 复核
# ---------------------------------------------------------------------------

@app.post("/api/v1/sessions", tags=["sessions"], summary="创建同优先级遥测会话")
def create_session(req: SessionCreateRequest) -> dict[str, Any]:
    session = store.create_session(
        priority=req.priority,
        name=req.name,
        drop_budget_bytes=req.drop_budget_bytes,
    )
    return {"session": session.to_dict()}


@app.get("/api/v1/sessions", tags=["sessions"], summary="列出所有会话")
def list_sessions() -> dict[str, Any]:
    return {"sessions": store.list_sessions()}


@app.get("/api/v1/sessions/{session_id}", tags=["sessions"], summary="查看会话状态")
def get_session(session_id: str) -> dict[str, Any]:
    try:
        session = store.get_session(session_id)
    except SessionNotFound as exc:
        raise HTTPException(status_code=404, detail=f"会话不存在: {session_id}") from exc
    return {"session": session.to_dict()}


@app.post(
    "/api/v1/sessions/{session_id}/telemetry",
    tags=["sessions"],
    summary="追加一轮遥测；满两轮后自动用最近两轮分析",
)
def ingest_telemetry(session_id: str, req: RoundIngestRequest) -> dict[str, Any]:
    try:
        session, latest_analysis = store.ingest_round(
            session_id, req.round, priority=req.priority
        )
    except SessionNotFound as exc:
        raise HTTPException(status_code=404, detail=f"会话不存在: {session_id}") from exc
    except PriorityMismatch as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        "session": session.to_dict(),
        "rounds_ingested": len(session.rounds),
        "latest_analysis": latest_analysis,
        "message": (
            "已收到本轮遥测；已用最近两轮完成分析。"
            if latest_analysis is not None
            else f"已收到第 {len(session.rounds)} 轮遥测，再上报一轮即可分析。"
        ),
    }


@app.post(
    "/api/v1/sessions/{session_id}/plans",
    tags=["plans"],
    summary="基于最近两轮遥测生成预算清空预案并保存",
)
def create_plan(session_id: str, req: PlanCreateRequest) -> dict[str, Any]:
    try:
        record, analysis = store.create_plan(
            session_id, drop_budget_bytes=req.drop_budget_bytes, note=req.note
        )
    except SessionNotFound as exc:
        raise HTTPException(status_code=404, detail=f"会话不存在: {session_id}") from exc
    except NotEnoughRounds as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"plan": record.to_dict(), "analysis": analysis}


@app.get(
    "/api/v1/sessions/{session_id}/plans/{plan_id}",
    tags=["plans"],
    summary="查看已保存的预案",
)
def get_plan(session_id: str, plan_id: str) -> dict[str, Any]:
    try:
        record = store.get_plan(session_id, plan_id)
    except SessionNotFound as exc:
        raise HTTPException(status_code=404, detail=f"会话不存在: {session_id}") from exc
    except PlanNotFound as exc:
        raise HTTPException(status_code=404, detail=f"预案不存在: {plan_id}") from exc
    return {"plan": record.to_dict()}


@app.post(
    "/api/v1/sessions/{session_id}/plans/{plan_id}/revalidate",
    tags=["plans"],
    summary="收到新遥测后，用最近两轮复核原预案",
)
def revalidate_plan(session_id: str, plan_id: str) -> dict[str, Any]:
    try:
        result = store.revalidate(session_id, plan_id)
    except SessionNotFound as exc:
        raise HTTPException(status_code=404, detail=f"会话不存在: {session_id}") from exc
    except PlanNotFound as exc:
        raise HTTPException(status_code=404, detail=f"预案不存在: {plan_id}") from exc
    except NotEnoughRounds as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return result
