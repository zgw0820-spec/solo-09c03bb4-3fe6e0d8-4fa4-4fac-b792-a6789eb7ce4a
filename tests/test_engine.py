"""核心算法测试：闭环判定、缺测待确认、预算规划、复核。"""
from __future__ import annotations

import time

from app.engine import analyze_rounds, revalidate_plan
from tests.conftest import q, ring_round
from app.models import RoundTelemetry


def _loop_ids(result: dict) -> set[frozenset]:
    return {frozenset(loop["queue_ids"]) for loop in result["suspected_deadlocks"]}


# ---------------------------------------------------------------------------
# 检测判定
# ---------------------------------------------------------------------------

def test_stable_ring_is_suspected_deadlock(stable_ring_pair):
    r1, r2 = stable_ring_pair
    result = analyze_rounds(r1, r2, budget=50_000, priority=3)

    assert result["verdict"] == "recommend_clear"
    assert len(result["suspected_deadlocks"]) == 1
    loop = result["suspected_deadlocks"][0]
    assert set(loop["queue_ids"]) == {"Q1", "Q2", "Q3"}
    assert loop["classification"] == "suspected_deadlock"
    assert loop["classification_detail"]["criteria_passed"] == {
        "both_rounds_backlogged": True,
        "sent_bytes_unchanged": True,
        "wait_relations_unchanged": True,
    }
    assert result["pending_confirmations"] == []
    assert result["hold_reasons"] == []


def test_sent_counter_progress_means_not_deadlock():
    r1 = ring_round("r1")
    # 最近一轮所有队列累计发送都增长了 → 转发有进展，不满足计数相同
    r2 = ring_round(
        "r2",
        sents={"Q1": 1_000_128, "Q2": 1_000_256, "Q3": 1_000_512},
    )
    result = analyze_rounds(r1, r2, budget=50_000)

    assert result["suspected_deadlocks"] == []
    assert result["verdict"] == "no_suspected_deadlock"
    assert len(result["observed_cycles"]) == 1
    failed = result["observed_cycles"][0]["classification_detail"]["failed_checks"]
    assert any(c["criterion"] == "sent_bytes_unchanged" for c in failed)
    assert result["plan"]["status"] == "no_confirmed_loop"


def test_wait_relation_change_breaks_criterion():
    r1 = ring_round("r1")  # Q1->Q2->Q3->Q1
    # 相同队列集合，但最近一轮 Q2 的等待边由 Q2->Q3 变为 Q2->Q1（形成新的 Q1<->Q2 环）
    r2 = RoundTelemetry(
        round_id="r2",
        queues=[
            q("Q1", backlog=12000, sent=1_000_000, waits_for=["Q2"]),
            q("Q2", backlog=8000, sent=1_000_000, waits_for=["Q1"]),
            q("Q3", backlog=20000, sent=1_000_000, waits_for=["Q1"]),
        ],
    )
    result = analyze_rounds(r1, r2)

    assert result["suspected_deadlocks"] == []
    assert len(result["observed_cycles"]) == 1
    cycle = result["observed_cycles"][0]
    assert set(cycle["queue_ids"]) == {"Q1", "Q2"}
    detail = cycle["classification_detail"]
    assert any(c["criterion"] == "wait_relations_unchanged" for c in detail["failed_checks"])
    changed = detail["failed_checks"][-1]["changed_edges"]
    assert {"from": "Q2", "to": "Q1"} in changed


def test_missing_backlog_marks_pending_and_hold():
    r1 = ring_round("r1")
    r2 = ring_round("r2", backlogs={"Q2": None})  # Q2 最近一轮积压缺测
    result = analyze_rounds(r1, r2, budget=50_000)

    assert result["suspected_deadlocks"] == []
    assert len(result["pending_confirmations"]) == 1
    pending = result["pending_confirmations"][0]
    assert set(pending["queue_ids"]) == {"Q1", "Q2", "Q3"}
    missing = pending["classification_detail"]["missing_queues"]
    assert any(m["queue_id"] == "Q2" and "round2:backlog_bytes_null" in m["missing_fields"] for m in missing)
    assert result["verdict"] == "hold"
    assert any("证据不足" in reason for reason in result["hold_reasons"])


def test_missing_sent_field_marks_pending():
    r1 = ring_round("r1")
    r2 = ring_round("r2", sents={"Q3": None})
    result = analyze_rounds(r1, r2)
    assert len(result["pending_confirmations"]) == 1
    assert result["pending_confirmations"][0]["classification_detail"]["missing_queues"][0]["queue_id"] == "Q3"


def test_zero_backlog_in_one_round_fails_backlog_criterion():
    r1 = ring_round("r1")
    r2 = ring_round("r2", backlogs={"Q2": 0})  # 0 是真实测量：队列已空
    result = analyze_rounds(r1, r2)
    assert result["suspected_deadlocks"] == []
    assert result["pending_confirmations"] == []
    assert len(result["observed_cycles"]) == 1
    failed = result["observed_cycles"][0]["classification_detail"]["failed_checks"]
    assert any(c["criterion"] == "both_rounds_backlogged" for c in failed)


# ---------------------------------------------------------------------------
# 预算规划
# ---------------------------------------------------------------------------

def test_planner_picks_cheapest_single_queue_in_ring():
    r1, r2 = ring_round("r1"), ring_round("r2")
    result = analyze_rounds(r1, r2, budget=50_000)
    plan = result["plan"]

    assert plan["status"] == "feasible"
    assert plan["recommended_clear_queue_ids"] == ["Q2"]  # 积压 8000 最小
    assert plan["total_estimated_drop_bytes"] == 8000
    assert plan["budget_remaining_bytes"] == 42_000
    assert plan["covered_loop_ids"] == ["L01"]
    assert plan["uncovered_loop_ids"] == []
    assert plan["verification"]["graph_acyclic_after_clear"] is True
    item = plan["recommended_clear"][0]
    assert item["queue_id"] == "Q2"
    assert item["estimated_drop_bytes"] == 8000
    assert item["backlog_bytes_round1"] == 8000
    assert item["breaks_loop_ids"] == ["L01"]


def test_tight_budget_infeasible_explains_reason():
    r1, r2 = ring_round("r1"), ring_round("r2")
    result = analyze_rounds(r1, r2, budget=500)
    plan = result["plan"]

    assert plan["status"] == "infeasible"
    assert plan["recommended_clear"] == []
    assert plan["minimum_cover"]["clear_queue_ids"] == ["Q2"]
    assert plan["minimum_cover"]["total_estimated_drop_bytes"] == 8000
    assert plan["shortfall_bytes"] == 7500
    assert "预算 500 字节" in plan["reason"] and "8000 字节" in plan["reason"]
    # 预算内尽力方案：所有候选成本都 > 500，只能空集合
    assert plan["best_effort_within_budget"]["clear_queue_ids"] == []
    assert result["verdict"] == "hold"
    assert any("不足以断开" in r for r in result["hold_reasons"])


def test_budget_exactly_minimum_is_feasible():
    r1, r2 = ring_round("r1"), ring_round("r2")
    result = analyze_rounds(r1, r2, budget=8000)
    assert result["plan"]["status"] == "feasible"
    assert result["plan"]["total_estimated_drop_bytes"] == 8000
    assert result["verdict"] == "recommend_clear"


def test_two_rings_sharing_queue_picks_independent_cheapest():
    # L1: Q1->Q2->Q3->Q1；L2: Q3->Q4->Q5->Q3，共享 Q3（成本最高）
    r1 = RoundTelemetry(
        round_id="r1",
        queues=[
            q("Q1", backlog=300, waits_for=["Q2"]),
            q("Q2", backlog=100, waits_for=["Q3"]),
            q("Q3", backlog=5000, waits_for=["Q1", "Q4"]),
            q("Q4", backlog=100, waits_for=["Q5"]),
            q("Q5", backlog=300, waits_for=["Q3"]),
        ],
    )
    r2 = r1.model_copy(deep=True)
    result = analyze_rounds(r1, r2, budget=10_000)

    assert len(result["suspected_deadlocks"]) == 2
    plan = result["plan"]
    assert plan["status"] == "feasible"
    # 断开两个环的最小代价：每环各清最便宜节点 Q2(100)+Q4(100)=200
    assert plan["recommended_clear_queue_ids"] == ["Q2", "Q4"]
    assert plan["total_estimated_drop_bytes"] == 200
    assert set(plan["covered_loop_ids"]) == {"L01", "L02"}
    assert plan["verification"]["graph_acyclic_after_clear"] is True


def test_unconstrained_budget_still_optimizes():
    r1, r2 = ring_round("r1"), ring_round("r2")
    result = analyze_rounds(r1, r2, budget=None)
    plan = result["plan"]
    assert plan["status"] == "feasible"
    assert plan["recommended_clear_queue_ids"] == ["Q2"]
    assert plan["budget_remaining_bytes"] is None


def test_twelve_queue_ring_enumeration_is_fast_and_optimal():
    ids = tuple(f"Q{i}" for i in range(1, 13))
    r1 = ring_round("r1", ids=ids, backlogs={qid: 1000 for qid in ids})
    r2 = ring_round("r2", ids=ids, backlogs={qid: 1000 for qid in ids})
    start = time.perf_counter()
    result = analyze_rounds(r1, r2, budget=10_000)
    elapsed = time.perf_counter() - start

    assert len(result["suspected_deadlocks"]) == 1
    plan = result["plan"]
    assert plan["status"] == "feasible"
    assert plan["queue_count"] == 1
    assert plan["total_estimated_drop_bytes"] == 1000
    assert elapsed < 2.0, f"12 队列分析耗时过长: {elapsed:.3f}s"


# ---------------------------------------------------------------------------
# 复核
# ---------------------------------------------------------------------------

def test_revalidate_still_valid_with_same_telemetry():
    r1, r2 = ring_round("r1"), ring_round("r2")
    analysis = analyze_rounds(r1, r2, budget=20_000)
    plan_input = {
        "plan_id": "plan_x",
        "priority": 3,
        "drop_budget_bytes": 20_000,
        "clear_queue_ids": analysis["plan"]["recommended_clear_queue_ids"],
        "created_at": "2026-12-02T10:05:00Z",
        "round_refs": [],
        "original_loop_signatures": [loop["signature"] for loop in analysis["suspected_deadlocks"]],
    }
    rv = revalidate_plan(plan_input, r1, r2)
    assert rv["verdict"] == "still_valid"
    assert rv["checks"]["coverage"]["ok"] is True
    assert rv["checks"]["budget"]["estimated_drop_bytes"] == 8000
    assert rv["checks"]["budget"]["ok"] is True
    assert all(p["status"] == "persisted_suspected" for p in rv["checks"]["loop_persistence"])


def test_revalidate_budget_growth_triggers_replan():
    r1 = ring_round("r1")
    r2 = ring_round("r2")
    plan_input = {
        "plan_id": "plan_x",
        "priority": 3,
        "drop_budget_bytes": 20_000,
        "clear_queue_ids": ["Q2"],  # 原预案选了当时最便宜的 Q2(8000)
        "created_at": "2026-12-02T10:05:00Z",
        "round_refs": [],
        "original_loop_signatures": [["Q1", "Q2", "Q3"]],
    }
    # 新最近两轮：环依旧，但 Q2 积压涨到 26000（两轮一致）
    r3 = ring_round("r3", backlogs={"Q1": 12000, "Q2": 26000, "Q3": 20000})
    r4 = ring_round("r4", backlogs={"Q1": 12000, "Q2": 26000, "Q3": 20000})
    rv = revalidate_plan(plan_input, r3, r4)

    assert rv["verdict"] == "budget_exceeded"
    assert rv["checks"]["budget"]["estimated_drop_bytes"] == 26000
    assert rv["checks"]["budget"]["shortfall_bytes"] == 6000
    # 覆盖仍然成立
    assert rv["checks"]["coverage"]["ok"] is True
    # 同预算下的新推荐改为 Q1(12000)
    assert rv["fresh_plan"]["recommended_clear_queue_ids"] == ["Q1"]
    assert rv["fresh_plan"]["total_estimated_drop_bytes"] == 12000


def test_revalidate_uncovered_loop_requires_revise():
    # 原预案清 Q2；新遥测环结构变成 Q1->Q2->Q4->Q1，且 Q2 不在新环？
    # 构造新环 Q1->Q4->Q5->Q1，原集合 Q2 完全不在环上
    new1 = RoundTelemetry(
        round_id="r3",
        queues=[
            q("Q1", backlog=1000, waits_for=["Q4"]),
            q("Q4", backlog=1000, waits_for=["Q5"]),
            q("Q5", backlog=1000, waits_for=["Q1"]),
            q("Q2", backlog=1000, waits_for=[]),
        ],
    )
    new2 = new1.model_copy(deep=True)
    plan_input = {
        "plan_id": "plan_x",
        "priority": 3,
        "drop_budget_bytes": 100_000,
        "clear_queue_ids": ["Q2"],
        "original_loop_signatures": [["Q1", "Q2", "Q3"]],
    }
    rv = revalidate_plan(plan_input, new1, new2)
    assert rv["verdict"] == "revise_required"
    assert rv["checks"]["coverage"]["uncovered_loops"][0]["queue_ids"] == ["Q1", "Q4", "Q5"]
    assert set(rv["fresh_plan"]["recommended_clear_queue_ids"]) <= {"Q1", "Q4", "Q5"}


def test_revalidate_resolved_when_counters_progress():
    plan_input = {
        "plan_id": "plan_x",
        "priority": 3,
        "drop_budget_bytes": 100_000,
        "clear_queue_ids": ["Q2"],
        "original_loop_signatures": [["Q1", "Q2", "Q3"]],
    }
    # 最新两轮之间发送计数增长 → 环还在但死锁条件不再满足
    r3 = ring_round("r3")
    r4 = ring_round("r4", sents={"Q1": 2_000_000, "Q2": 2_000_000, "Q3": 2_000_000})
    rv = revalidate_plan(plan_input, r3, r4)
    assert rv["verdict"] == "resolved"
    persistence = {p["signature"][0]: p["status"] for p in rv["checks"]["loop_persistence"]}
    assert persistence["Q1"] == "cyclic_but_criteria_failed"


def test_revalidate_evidence_gap_holds():
    plan_input = {
        "plan_id": "plan_x",
        "priority": 3,
        "drop_budget_bytes": 100_000,
        "clear_queue_ids": ["Q2"],
        "original_loop_signatures": [["Q1", "Q2", "Q3"]],
    }
    r3 = ring_round("r3")
    r4 = ring_round("r4", backlogs={"Q2": None})
    rv = revalidate_plan(plan_input, r3, r4)
    assert rv["verdict"] == "hold_evidence_insufficient"
    assert rv["checks"]["evidence"]["pending_loop_count"] == 1
    assert rv["checks"]["budget"]["cost_unknown"] is True
