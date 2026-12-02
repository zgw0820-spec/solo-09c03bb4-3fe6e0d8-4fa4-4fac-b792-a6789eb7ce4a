"""请求/响应数据模型。

遥测语义（来自需求）：
- 同一优先级一次最多上报 12 个队列；
- 每个队列包含积压字节 ``backlog_bytes``、累计发送字节 ``sent_bytes``、
  等待的下游队列 ``waits_for``；
- 字段允许为 ``None``（显式缺测），缺测的闭环在分析结果中标记为待确认。
"""
from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field, model_validator

#: 同一优先级允许上报的最大队列数
MAX_QUEUES_PER_PRIORITY = 12
#: RoCE PFC 优先级取值范围（3 bit，0..7）
MIN_PRIORITY = 0
MAX_PRIORITY = 7
#: 单个队列等待关系列表的安全上限（实际 PFC 场景通常很少）
MAX_WAIT_TARGETS = 32


class QueueTelemetry(BaseModel):
    """单个队列在某一轮的遥测样本。"""

    queue_id: str = Field(
        ..., min_length=1, max_length=64, description="队列唯一标识，如 Q1 / PortA-Prio3-Q2"
    )
    backlog_bytes: Optional[int] = Field(
        default=None, ge=0, description="当前积压字节数；null 表示该字段缺测"
    )
    sent_bytes: Optional[int] = Field(
        default=None, ge=0, description="累计发送字节数（计数器，单调递增）；null 表示缺测"
    )
    waits_for: list[str] = Field(
        default_factory=list,
        max_length=MAX_WAIT_TARGETS,
        description="该队列正在等待的下游队列 ID 列表（PFC 反压关系）",
    )

    @model_validator(mode="after")
    def _normalize_waits(self) -> "QueueTelemetry":
        cleaned: list[str] = []
        for target in self.waits_for:
            tid = str(target).strip()
            if tid and tid not in cleaned:
                cleaned.append(tid)
        self.waits_for = cleaned
        return self


class RoundTelemetry(BaseModel):
    """一轮遥测：同一优先级下的若干队列样本。"""

    round_id: Optional[str] = Field(default=None, max_length=64, description="轮次标识")
    collected_at: Optional[str] = Field(default=None, max_length=64, description="采集时间（ISO 字符串）")
    queues: list[QueueTelemetry] = Field(
        ...,
        min_length=1,
        max_length=MAX_QUEUES_PER_PRIORITY,
        description=f"本轮该优先级的队列样本，最多 {MAX_QUEUES_PER_PRIORITY} 个",
    )

    @model_validator(mode="after")
    def _unique_queue_ids(self) -> "RoundTelemetry":
        ids = [q.queue_id for q in self.queues]
        duplicated = sorted({qid for qid in ids if ids.count(qid) > 1})
        if duplicated:
            raise ValueError(f"同一轮内 queue_id 重复: {', '.join(duplicated)}")
        return self


class AnalysisRequest(BaseModel):
    """一次性提交两轮遥测并直接给出检测+预案的请求。

    ``rounds`` 必须恰好包含两轮，按时间先后排列：第 1 个为较早轮，
    第 2 个为最近轮。
    """

    priority: int = Field(
        ..., ge=MIN_PRIORITY, le=MAX_PRIORITY, description="PFC 优先级（0..7），两轮均为同一优先级"
    )
    drop_budget_bytes: Optional[int] = Field(
        default=None, ge=0, description="本次允许的最大预计丢弃字节；不传则不做预算约束"
    )
    rounds: list[RoundTelemetry] = Field(
        ..., min_length=2, max_length=2, description="两轮遥测，顺序为 [较早轮, 最近轮]"
    )
    note: Optional[str] = Field(default=None, max_length=512)

    @model_validator(mode="after")
    def _check_rounds_distinct(self) -> "AnalysisRequest":
        if len(self.rounds) != 2:
            raise ValueError("必须提供恰好两轮遥测")
        return self


class SessionCreateRequest(BaseModel):
    """创建一个持续接收遥测的会话（同一优先级）。"""

    priority: int = Field(..., ge=MIN_PRIORITY, le=MAX_PRIORITY)
    name: Optional[str] = Field(default=None, max_length=128)
    drop_budget_bytes: Optional[int] = Field(default=None, ge=0)


class RoundIngestRequest(BaseModel):
    """向会话追加一轮遥测。"""

    round: RoundTelemetry
    priority: Optional[int] = Field(
        default=None,
        ge=MIN_PRIORITY,
        le=MAX_PRIORITY,
        description="可选；若会话尚未固定优先级则必须提供，且需与会话一致",
    )


class PlanCreateRequest(BaseModel):
    """基于会话最近两轮遥测生成清空预案。"""

    drop_budget_bytes: int = Field(..., ge=0, description="指定丢弃预算（字节）")
    note: Optional[str] = Field(default=None, max_length=512)
