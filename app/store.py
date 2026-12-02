"""内存会话存储：累积多轮遥测，保存预案并支持用最近两轮复核。

服务进程内状态（重启清空）。无外部数据库依赖，便于 Docker Compose 一键启动与
演示；存储接口集中在 ``Store``，后续如需持久化可替换实现。
"""
from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

from .engine import analyze_rounds, utc_now_iso
from .models import RoundTelemetry


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


@dataclass
class PlanRecord:
    plan_id: str
    session_id: str
    priority: int
    drop_budget_bytes: int
    clear_queue_ids: list[str]
    total_estimated_drop_bytes: Optional[int]
    created_at: str
    round_refs: list[dict[str, Any]]
    original_loop_signatures: list[list[str]]
    note: Optional[str] = None
    analysis_summary: dict[str, Any] = field(default_factory=dict)

    def to_revalidate_input(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "session_id": self.session_id,
            "priority": self.priority,
            "drop_budget_bytes": self.drop_budget_bytes,
            "clear_queue_ids": list(self.clear_queue_ids),
            "created_at": self.created_at,
            "round_refs": list(self.round_refs),
            "original_loop_signatures": [list(sig) for sig in self.original_loop_signatures],
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "session_id": self.session_id,
            "priority": self.priority,
            "drop_budget_bytes": self.drop_budget_bytes,
            "clear_queue_ids": list(self.clear_queue_ids),
            "total_estimated_drop_bytes": self.total_estimated_drop_bytes,
            "created_at": self.created_at,
            "round_refs": list(self.round_refs),
            "original_loop_signatures": [list(sig) for sig in self.original_loop_signatures],
            "note": self.note,
            "analysis_summary": self.analysis_summary,
        }


@dataclass
class Session:
    session_id: str
    priority: int
    name: Optional[str]
    created_at: str
    default_budget_bytes: Optional[int]
    rounds: list[RoundTelemetry] = field(default_factory=list)
    round_received_at: list[str] = field(default_factory=list)
    plans: dict[str, PlanRecord] = field(default_factory=dict)

    def round_refs(self) -> list[dict[str, Any]]:
        refs = []
        for i, r in enumerate(self.rounds):
            refs.append(
                {
                    "index": i,
                    "round_id": r.round_id,
                    "collected_at": r.collected_at,
                    "received_at": self.round_received_at[i] if i < len(self.round_received_at) else None,
                    "queue_count": len(r.queues),
                }
            )
        return refs

    def latest_pair(self) -> Optional[tuple[RoundTelemetry, RoundTelemetry]]:
        if len(self.rounds) < 2:
            return None
        return self.rounds[-2], self.rounds[-1]

    def to_dict(self) -> dict[str, Any]:
        pair = self.latest_pair()
        return {
            "session_id": self.session_id,
            "name": self.name,
            "priority": self.priority,
            "created_at": self.created_at,
            "default_drop_budget_bytes": self.default_budget_bytes,
            "round_count": len(self.rounds),
            "rounds": self.round_refs(),
            "plan_ids": list(self.plans.keys()),
            "latest_pair_ready": pair is not None,
        }


class SessionNotFound(KeyError):
    pass


class PlanNotFound(KeyError):
    pass


class NotEnoughRounds(Exception):
    pass


class PriorityMismatch(Exception):
    pass


class Store:
    """线程安全的内存存储（FastAPI 同步路由在线程池中调用）。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sessions: dict[str, Session] = {}

    def create_session(
        self,
        priority: int,
        name: Optional[str] = None,
        drop_budget_bytes: Optional[int] = None,
    ) -> Session:
        with self._lock:
            session = Session(
                session_id=_new_id("sess"),
                priority=priority,
                name=name,
                created_at=utc_now_iso(),
                default_budget_bytes=drop_budget_bytes,
            )
            self._sessions[session.session_id] = session
            return session

    def get_session(self, session_id: str) -> Session:
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                raise SessionNotFound(session_id)
            return session

    def ingest_round(
        self, session_id: str, round_: RoundTelemetry, priority: Optional[int] = None
    ) -> tuple[Session, Optional[dict[str, Any]]]:
        """追加一轮；若已有至少两轮，返回基于最近两轮的分析结果。"""
        with self._lock:
            session = self.get_session(session_id)
            if priority is not None and priority != session.priority:
                raise PriorityMismatch(
                    f"会话优先级为 {session.priority}，上报优先级为 {priority}，同一会议必须同一优先级"
                )
            session.rounds.append(round_)
            session.round_received_at.append(utc_now_iso())
            # 仅保留最近 20 轮，避免长会话无限增长；复核始终使用最近两轮
            if len(session.rounds) > 20:
                dropped = len(session.rounds) - 20
                session.rounds = session.rounds[dropped:]
                session.round_received_at = session.round_received_at[dropped:]

            pair = session.latest_pair()
            latest_analysis = None
            if pair is not None:
                latest_analysis = analyze_rounds(
                    pair[0], pair[1],
                    budget=session.default_budget_bytes,
                    priority=session.priority,
                )
            return session, latest_analysis

    def create_plan(
        self, session_id: str, drop_budget_bytes: int, note: Optional[str] = None
    ) -> tuple[PlanRecord, dict[str, Any]]:
        with self._lock:
            session = self.get_session(session_id)
            pair = session.latest_pair()
            if pair is None:
                raise NotEnoughRounds(
                    f"会话 {session_id} 当前只有 {len(session.rounds)} 轮遥测，生成预案需要至少两轮"
                )
            analysis = analyze_rounds(
                pair[0], pair[1],
                budget=drop_budget_bytes,
                priority=session.priority,
            )
            plan = analysis["plan"]
            record = PlanRecord(
                plan_id=_new_id("plan"),
                session_id=session.session_id,
                priority=session.priority,
                drop_budget_bytes=drop_budget_bytes,
                clear_queue_ids=list(plan.get("recommended_clear_queue_ids") or []),
                total_estimated_drop_bytes=plan.get("total_estimated_drop_bytes"),
                created_at=utc_now_iso(),
                round_refs=session.round_refs()[-2:],
                original_loop_signatures=[
                    list(loop["signature"]) for loop in analysis["suspected_deadlocks"]
                ],
                note=note,
                analysis_summary={
                    "verdict": analysis["verdict"],
                    "verdict_text": analysis["verdict_text"],
                    "suspected_count": len(analysis["suspected_deadlocks"]),
                    "pending_count": len(analysis["pending_confirmations"]),
                    "observed_cycle_count": len(analysis["observed_cycles"]),
                    "plan_status": plan.get("status"),
                    "hold_reasons": analysis["hold_reasons"],
                },
            )
            session.plans[record.plan_id] = record
            return record, analysis

    def get_plan(self, session_id: str, plan_id: str) -> PlanRecord:
        with self._lock:
            session = self.get_session(session_id)
            plan = session.plans.get(plan_id)
            if plan is None:
                raise PlanNotFound(plan_id)
            return plan

    def revalidate(self, session_id: str, plan_id: str) -> dict[str, Any]:
        with self._lock:
            session = self.get_session(session_id)
            record = session.plans.get(plan_id)
            if record is None:
                raise PlanNotFound(plan_id)
            pair = session.latest_pair()
            if pair is None:
                raise NotEnoughRounds("复核需要最近两轮遥测")
            from .engine import revalidate_plan

            return revalidate_plan(record.to_revalidate_input(), pair[0], pair[1])

    def list_sessions(self) -> list[dict[str, Any]]:
        with self._lock:
            return [s.to_dict() for s in self._sessions.values()]


#: 进程级单例
store = Store()
