"""测试公共夹具与遥测构造辅助。"""
from __future__ import annotations

from typing import Optional

import pytest

from app.models import QueueTelemetry, RoundTelemetry


def q(
    queue_id: str,
    backlog: Optional[int] = 1000,
    sent: Optional[int] = 1_000_000,
    waits_for: Optional[list[str]] = None,
) -> QueueTelemetry:
    return QueueTelemetry(
        queue_id=queue_id,
        backlog_bytes=backlog,
        sent_bytes=sent,
        waits_for=waits_for or [],
    )


def ring_round(
    round_id: str,
    *,
    backlogs: Optional[dict[str, Optional[int]]] = None,
    sents: Optional[dict[str, Optional[int]]] = None,
    waits: Optional[dict[str, list[str]]] = None,
    ids: tuple[str, ...] = ("Q1", "Q2", "Q3"),
) -> RoundTelemetry:
    """构造一个首尾相接的等待环（默认 Q1->Q2->Q3->Q1）。"""
    default_waits = {
        ids[0]: [ids[1]],
        ids[1]: [ids[2]],
        ids[2]: [ids[0]],
    }
    queues = []
    for qid in ids:
        queues.append(
            q(
                qid,
                backlog=(backlogs or {}).get(qid, 12000 if qid == ids[0] else 8000 if qid == ids[1] else 20000),
                sent=(sents or {}).get(qid, 1_000_000),
                waits_for=(waits or default_waits).get(qid, []),
            )
        )
    return RoundTelemetry(round_id=round_id, collected_at="2026-12-02T10:00:00Z", queues=queues)


@pytest.fixture
def stable_ring_pair():
    """两轮完全一致的三队列环：Q1 积压12000 / Q2 8000 / Q3 20000。"""
    r1 = ring_round("r1")
    r2 = ring_round("r2")
    return r1, r2
