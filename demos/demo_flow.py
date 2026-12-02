#!/usr/bin/env python3
"""端到端演示与关键流程自检（仅用 Python 标准库，无需安装依赖）。

前置：服务已启动，例如
    .venv/bin/uvicorn app.main:app --port 8000
或
    docker compose up --build

运行：
    python3 demos/demo_flow.py                 # 默认 http://127.0.0.1:8000
    BASE_URL=http://127.0.0.1:8000 python3 demos/demo_flow.py

脚本会依次调用：4 个 /api/v1/analyze 场景 + 完整会话/预案/复核流程，
并对关键结论做断言；全部通过退出码 0，否则退出码 1。
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE_URL = os.environ.get("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
PAYLOAD_DIR = Path(__file__).resolve().parent / "payloads"
PASS = 0
FAIL = 0


def request(method: str, path: str, body: dict | None = None) -> dict:
    url = f"{BASE_URL}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url, data=data, method=method, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise AssertionError(f"{method} {path} -> HTTP {exc.code}: {detail}") from exc


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail}")


def load(name: str) -> dict:
    return json.loads((PAYLOAD_DIR / name).read_text(encoding="utf-8"))


def wait_for_health(timeout_s: int = 30) -> None:
    deadline = time.time() + timeout_s
    last_err = ""
    while time.time() < deadline:
        try:
            health = request("GET", "/health")
            if health.get("status") == "ok":
                print(f"服务就绪：{BASE_URL}（{health.get('service')} v{health.get('version')}）")
                return
        except Exception as exc:  # noqa: BLE001
            last_err = str(exc)
            time.sleep(1)
    print(f"服务在 {timeout_s}s 内不可用：{last_err}", file=sys.stderr)
    sys.exit(2)


def main() -> int:
    wait_for_health()

    print("\n== 场景 1：稳定三队列环 + 预算充足 ==")
    body = request("POST", "/api/v1/analyze", load("analyze_ring_adequate.json"))
    check("结论 recommend_clear", body["verdict"] == "recommend_clear", body["verdict"])
    check("识别 1 个疑似死锁环", len(body["suspected_deadlocks"]) == 1)
    plan = body["plan"]
    check("推荐清 RoCE-P3-Q2", plan["recommended_clear_queue_ids"] == ["RoCE-P3-Q2"],
          str(plan.get("recommended_clear_queue_ids")))
    check("预计丢弃 8000 字节", plan["total_estimated_drop_bytes"] == 8000)
    check("预算剩余 42000", plan["budget_remaining_bytes"] == 42000)
    check("清空后图无环（试算校验）", plan["verification"]["graph_acyclic_after_clear"] is True)

    print("\n== 场景 2：预算 500 无解，说明原因 ==")
    body = request("POST", "/api/v1/analyze", load("analyze_ring_tight_budget.json"))
    check("结论 hold", body["verdict"] == "hold", body["verdict"])
    plan = body["plan"]
    check("plan status=infeasible", plan["status"] == "infeasible")
    check("最小覆盖代价 8000", plan["minimum_cover"]["total_estimated_drop_bytes"] == 8000)
    check("缺口 7500", plan["shortfall_bytes"] == 7500)
    check("原因包含预算与上调建议", "预算 500" in plan["reason"] and "上调丢弃预算" in plan["reason"])
    check("返回预算内尽力方案", "best_effort_within_budget" in plan)

    print("\n== 场景 3：缺测 → 待确认 → 暂缓 ==")
    body = request("POST", "/api/v1/analyze", load("analyze_missing_measurement.json"))
    check("结论 hold", body["verdict"] == "hold")
    check("1 个待确认闭环", len(body["pending_confirmations"]) == 1)
    missing = body["pending_confirmations"][0]["classification_detail"]["missing_queues"]
    check("定位 Q2 缺 round2:backlog_bytes_null",
          any(m["queue_id"] == "RoCE-P3-Q2" and "round2:backlog_bytes_null" in m["missing_fields"] for m in missing))
    check("暂缓原因含证据不足", any("证据不足" in r for r in body["hold_reasons"]))

    print("\n== 场景 4：双环共享队列，最优组合 Q2+Q4 ==")
    body = request("POST", "/api/v1/analyze", load("analyze_two_rings.json"))
    check("结论 recommend_clear", body["verdict"] == "recommend_clear")
    check("识别 2 个疑似环", len(body["suspected_deadlocks"]) == 2)
    plan = body["plan"]
    check("推荐 [Q2, Q4]", plan["recommended_clear_queue_ids"] == ["RoCE-P3-Q2", "RoCE-P3-Q4"],
          str(plan.get("recommended_clear_queue_ids")))
    check("合计丢弃 200", plan["total_estimated_drop_bytes"] == 200)
    check("覆盖 L01/L02", set(plan["covered_loop_ids"]) == {"L01", "L02"})

    print("\n== 场景 5：会话 + 新遥测复核原预案 ==")
    sess = request("POST", "/api/v1/sessions",
                   {"priority": 3, "name": "demo-flow", "drop_budget_bytes": 20000})
    sid = sess["session"]["session_id"]
    check("创建会话", sid.startswith("sess_"), sid)

    r = request("POST", f"/api/v1/sessions/{sid}/telemetry", load("session_round_1.json"))
    check("第 1 轮后暂无分析", r["latest_analysis"] is None)

    r = request("POST", f"/api/v1/sessions/{sid}/telemetry", load("session_round_2.json"))
    check("第 2 轮后识别死锁", r["latest_analysis"]["verdict"] == "recommend_clear")

    plan_resp = request("POST", f"/api/v1/sessions/{sid}/plans",
                        {"drop_budget_bytes": 20000, "note": "初始预案"})
    pid = plan_resp["plan"]["plan_id"]
    check("预案保存且原集合为 Q2", plan_resp["plan"]["clear_queue_ids"] == ["RoCE-P3-Q2"])

    for name in ("session_round_3.json", "session_round_4.json"):
        request("POST", f"/api/v1/sessions/{sid}/telemetry", load(name))
    check("新两轮遥测已接收", True)

    rv = request("POST", f"/api/v1/sessions/{sid}/plans/{pid}/revalidate")
    check("复核结论 budget_exceeded", rv["verdict"] == "budget_exceeded", rv["verdict"])
    check("原集合覆盖仍成立", rv["checks"]["coverage"]["ok"] is True)
    check("Q2 最新预计丢弃 26000",
          rv["checks"]["budget"]["estimated_drop_bytes"] == 26000)
    check("预算缺口 6000", rv["checks"]["budget"]["shortfall_bytes"] == 6000)
    check("新推荐切换为 Q1(12000)",
          rv["fresh_plan"]["recommended_clear_queue_ids"] == ["RoCE-P3-Q1"],
          str(rv["fresh_plan"].get("recommended_clear_queue_ids")))

    print(f"\n结果：{PASS} 项通过，{FAIL} 项失败")
    if FAIL:
        sys.exit(1)
    print("演示全流程自检通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
