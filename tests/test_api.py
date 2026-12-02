"""FastAPI 路由与端到端流程测试（TestClient + 演示载荷）。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app

DEMO_PAYLOADS = Path(__file__).resolve().parent.parent / "demos" / "payloads"


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def test_health_and_info(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"

    r = client.get("/api/v1/info")
    assert r.status_code == 200
    assert r.json()["max_queues_per_priority"] == 12
    assert len(r.json()["deadlock_criteria"]) == 3


def test_analyze_ring_adequate_api(client):
    payload = json.loads((DEMO_PAYLOADS / "analyze_ring_adequate.json").read_text())
    r = client.post("/api/v1/analyze", json=payload)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["verdict"] == "recommend_clear"
    assert len(body["suspected_deadlocks"]) == 1
    plan = body["plan"]
    assert plan["status"] == "feasible"
    assert plan["recommended_clear_queue_ids"] == ["RoCE-P3-Q2"]
    assert plan["total_estimated_drop_bytes"] == 8000
    assert plan["budget_remaining_bytes"] == 42000


def test_analyze_alias_path(client):
    payload = json.loads((DEMO_PAYLOADS / "analyze_ring_adequate.json").read_text())
    r = client.post("/api/v1/pfc/analyze", json=payload)
    assert r.status_code == 200
    assert r.json()["verdict"] == "recommend_clear"


@pytest.mark.parametrize(
    "filename,expected_verdict",
    [
        ("analyze_ring_adequate.json", "recommend_clear"),
        ("analyze_ring_tight_budget.json", "hold"),
        ("analyze_missing_measurement.json", "hold"),
        ("analyze_two_rings.json", "recommend_clear"),
    ],
)
def test_all_demo_analyze_payloads(client, filename, expected_verdict):
    payload = json.loads((DEMO_PAYLOADS / filename).read_text())
    r = client.post("/api/v1/analyze", json=payload)
    assert r.status_code == 200, f"{filename}: {r.text}"
    assert r.json()["verdict"] == expected_verdict


def test_tight_budget_demo_response_explains(client):
    payload = json.loads((DEMO_PAYLOADS / "analyze_ring_tight_budget.json").read_text())
    body = client.post("/api/v1/analyze", json=payload).json()
    plan = body["plan"]
    assert plan["status"] == "infeasible"
    assert plan["minimum_cover"]["total_estimated_drop_bytes"] == 8000
    assert plan["shortfall_bytes"] == 7500
    assert "上调丢弃预算" in plan["reason"]
    assert body["hold_reasons"]


def test_missing_demo_response_pending(client):
    payload = json.loads((DEMO_PAYLOADS / "analyze_missing_measurement.json").read_text())
    body = client.post("/api/v1/analyze", json=payload).json()
    assert body["verdict"] == "hold"
    assert len(body["pending_confirmations"]) == 1
    assert "证据不足" in body["hold_reasons"][0]


def test_validation_rejects_13_queues(client):
    payload = json.loads((DEMO_PAYLOADS / "analyze_ring_adequate.json").read_text())
    # 原轮有 3 个队列，再追加 10 个 → 13 个，超过每优先级 12 个上限
    for i in range(13, 23):
        extra = dict(payload["rounds"][1]["queues"][0])
        extra["queue_id"] = f"RoCE-P3-Q{i}"
        payload["rounds"][1]["queues"].append(extra)
    assert len(payload["rounds"][1]["queues"]) == 13
    r = client.post("/api/v1/analyze", json=payload)
    assert r.status_code == 422


def test_validation_rejects_bad_priority_and_round_count(client):
    payload = json.loads((DEMO_PAYLOADS / "analyze_ring_adequate.json").read_text())
    payload["priority"] = 9
    assert client.post("/api/v1/analyze", json=payload).status_code == 422

    payload = json.loads((DEMO_PAYLOADS / "analyze_ring_adequate.json").read_text())
    payload["rounds"] = payload["rounds"][:1]
    assert client.post("/api/v1/analyze", json=payload).status_code == 422


def test_duplicate_queue_ids_rejected(client):
    payload = json.loads((DEMO_PAYLOADS / "analyze_ring_adequate.json").read_text())
    payload["rounds"][1]["queues"][1]["queue_id"] = payload["rounds"][1]["queues"][0]["queue_id"]
    assert client.post("/api/v1/analyze", json=payload).status_code == 422


def test_session_full_flow_with_revalidation(client):
    # 1. 创建会话（优先级 3，预算 20000）
    r = client.post("/api/v1/sessions", json={"priority": 3, "name": "demo-ring", "drop_budget_bytes": 20000})
    assert r.status_code == 200, r.text
    sid = r.json()["session"]["session_id"]

    # 2. 第 1 轮：不足两轮，不分析
    r1 = json.loads((DEMO_PAYLOADS / "session_round_1.json").read_text())
    r = client.post(f"/api/v1/sessions/{sid}/telemetry", json=r1)
    assert r.status_code == 200, r.text
    assert r.json()["latest_analysis"] is None
    assert r.json()["session"]["round_count"] == 1

    # 3. 第 2 轮：触发分析
    r2 = json.loads((DEMO_PAYLOADS / "session_round_2.json").read_text())
    r = client.post(f"/api/v1/sessions/{sid}/telemetry", json=r2)
    assert r.status_code == 200
    analysis = r.json()["latest_analysis"]
    assert analysis["verdict"] == "recommend_clear"
    assert analysis["plan"]["recommended_clear_queue_ids"] == ["RoCE-P3-Q2"]

    # 4. 生成并保存预案
    r = client.post(f"/api/v1/sessions/{sid}/plans", json={"drop_budget_bytes": 20000, "note": "初始预案"})
    assert r.status_code == 200, r.text
    plan = r.json()["plan"]
    pid = plan["plan_id"]
    assert plan["clear_queue_ids"] == ["RoCE-P3-Q2"]
    assert plan["total_estimated_drop_bytes"] == 8000

    # 5. 第 3、4 轮新遥测（Q2 积压涨到 26000，两轮一致）
    for name in ("session_round_3.json", "session_round_4.json"):
        body = json.loads((DEMO_PAYLOADS / name).read_text())
        r = client.post(f"/api/v1/sessions/{sid}/telemetry", json=body)
        assert r.status_code == 200, r.text

    # 6. 复核原预案
    r = client.post(f"/api/v1/sessions/{sid}/plans/{pid}/revalidate")
    assert r.status_code == 200, r.text
    rv = r.json()
    assert rv["verdict"] == "budget_exceeded"
    assert rv["checks"]["coverage"]["ok"] is True  # Q2 仍在环上，覆盖未失效
    assert rv["checks"]["budget"]["estimated_drop_bytes"] == 26000
    assert rv["checks"]["budget"]["shortfall_bytes"] == 6000
    # 同预算下新推荐切换到 Q1(12000)
    assert rv["fresh_plan"]["recommended_clear_queue_ids"] == ["RoCE-P3-Q1"]
    assert rv["fresh_plan"]["total_estimated_drop_bytes"] == 12000

    # 7. 预案可查询
    r = client.get(f"/api/v1/sessions/{sid}/plans/{pid}")
    assert r.status_code == 200
    assert r.json()["plan"]["plan_id"] == pid


def test_plan_requires_two_rounds_returns_409(client):
    sid = client.post("/api/v1/sessions", json={"priority": 0}).json()["session"]["session_id"]
    r = client.post(f"/api/v1/sessions/{sid}/plans", json={"drop_budget_bytes": 1000})
    assert r.status_code == 409


def test_unknown_session_and_plan_404(client):
    assert client.get("/api/v1/sessions/sess_nope").status_code == 404
    assert client.post("/api/v1/sessions/sess_nope/plans", json={"drop_budget_bytes": 1}).status_code == 404
    sid = client.post("/api/v1/sessions", json={"priority": 1}).json()["session"]["session_id"]
    assert client.post(f"/api/v1/sessions/{sid}/plans/plan_nope/revalidate").status_code == 404


def test_priority_mismatch_returns_409(client):
    sid = client.post("/api/v1/sessions", json={"priority": 3}).json()["session"]["session_id"]
    body = json.loads((DEMO_PAYLOADS / "session_round_1.json").read_text())
    r = client.post(f"/api/v1/sessions/{sid}/telemetry", json={**body, "priority": 7})
    assert r.status_code == 409
