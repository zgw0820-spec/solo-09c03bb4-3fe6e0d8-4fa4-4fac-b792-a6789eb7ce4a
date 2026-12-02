"""PFC 互锁检测与预算内清队列规划的核心算法（无 Web 依赖，可独立测试）。

领域模型
--------
等待图是有向图：边 ``u -> v`` 表示队列 ``u`` 被 PFC 反压、正在等待下游队列 ``v``。
RoCE 存储网中典型互锁是若干队列首尾相接形成有向环（PFC 死锁）。

疑似死锁闭环的判定（需求原文条件）
----------------------------------
对一个有向闭环 ``C``，只有同时满足以下条件才列为 ``suspected_deadlock``：

1. **两轮都积压**：环上每个队列在第 1、2 轮的 ``backlog_bytes`` 都存在且 > 0；
2. **发送计数相同**：环上每个队列两轮的 ``sent_bytes`` 相等（累计发送无进展）；
3. **等待关系未变**：环上每条等待边在两轮中都存在（闭环拓扑稳定）。

任一环上节点缺少样本或关键字段为 ``null``，无法完成上述核验，则该闭环列为
``pending_confirmation``（待确认）。环存在但不满足三条件（例如发送计数增长、
等待边变化）时，记为 ``cycle_observed_not_deadlock``，仅供观察。

清空试算与预算规划
------------------
按需求语义，清空队列 ``q`` 后 ``q`` 退出当前等待关系：在等待图中删除顶点 ``q``
及其全部关联边。预计丢弃字节取最近一轮（第 2 轮）``q`` 的积压字节。

规划目标：在 ``drop_budget_bytes`` 预算内，找到一组队列 ``S``，使“确认死锁
子图”删除 ``S`` 后变为无环 —— 等价于 ``S`` 与每个已识别疑似死锁环相交
（带权反馈顶点集）。队列数 ≤ 12，直接枚举全部 ``2^12 = 4096`` 个子集，
按 ``(预计丢弃总量, 队列数, 队列 ID 字典序)`` 取最优，结果确定且可证明最优。

复核
----
新遥测到达后取最近两轮重新分析，把原预案集合代回新图，检查覆盖、预算、证据
与原环的存续情况，给出 ``still_valid / resolved / revise_required /
budget_exceeded / hold_evidence_insufficient`` 结论。
"""
from __future__ import annotations

import sys
from collections import deque
from datetime import datetime, timezone
from typing import Any, Optional

from .models import RoundTelemetry

#: 单个闭环在响应中最多展开的简单环数量（防止稠密图爆炸；规划本身不依赖枚举完整性）
CYCLE_REPORT_LIMIT = 300
#: 每个 SCC 内枚举环的上限
CYCLES_PER_SCC_LIMIT = 200

VERDICT_RECOMMEND = "recommend_clear"
VERDICT_HOLD = "hold"
VERDICT_NO_DEADLOCK = "no_suspected_deadlock"

REVALIDATE_VALID = "still_valid"
REVALIDATE_RESOLVED = "resolved"
REVALIDATE_REVISE = "revise_required"
REVALIDATE_BUDGET = "budget_exceeded"
REVALIDATE_EVIDENCE = "hold_evidence_insufficient"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# 图基础工具
# ---------------------------------------------------------------------------

def build_adjacency(round_: RoundTelemetry) -> dict[str, set[str]]:
    """从一轮遥测构建等待邻接表；被引用但未上报样本的下游队列也作为节点保留。"""
    adj: dict[str, set[str]] = {}
    for queue in round_.queues:
        adj.setdefault(queue.queue_id, set())
        for target in queue.waits_for:
            adj[queue.queue_id].add(target)
            adj.setdefault(target, set())
    return adj


def strongly_connected_components(adj: dict[str, set[str]]) -> list[list[str]]:
    """Tarjan SCC（递归实现；节点规模很小，抬高递归上限兜底）。"""
    sys.setrecursionlimit(max(10000, sys.getrecursionlimit()))
    index_of: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    components: list[list[str]] = []
    counter = 0

    def visit(v: str) -> None:
        nonlocal counter
        index_of[v] = low[v] = counter
        counter += 1
        stack.append(v)
        on_stack.add(v)
        for w in sorted(adj.get(v, ())):
            if w not in index_of:
                visit(w)
                low[v] = min(low[v], low[w])
            elif w in on_stack:
                low[v] = min(low[v], index_of[w])
        if low[v] == index_of[v]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.discard(w)
                comp.append(w)
                if w == v:
                    break
            components.append(comp)

    for v in sorted(adj):
        if v not in index_of:
            visit(v)
    return components


def enumerate_simple_cycles(
    adj: dict[str, set[str]], nodes: list[str], limit: int
) -> tuple[list[list[str]], bool]:
    """枚举指定节点集合诱导子图中的全部简单有向环（带数量上限）。

    每个环以“环内 ID 排序最小的节点”为起点做规范化旋转，因此同一环不会因
    起点不同而重复；返回的环为节点列表 ``[v0, v1, ..., vk-1]``，边为
    ``vi -> v(i+1)`` 且 ``v(k-1) -> v0``（自环为 ``[v]``）。
    """
    node_set = set(nodes)
    ordered = sorted(node_set)
    rank = {node: i for i, node in enumerate(ordered)}
    cycles: list[list[str]] = []
    truncated = False

    for start in ordered:
        if len(cycles) >= limit:
            truncated = True
            break
        path = [start]
        on_path = {start}

        def dfs(u: str) -> None:
            nonlocal truncated
            for v in sorted(adj.get(u, ())):
                if v not in node_set:
                    continue
                if len(cycles) >= limit:
                    truncated = True
                    return
                if v == start:
                    cycles.append(list(path))
                elif v not in on_path and rank[v] >= rank[start]:
                    path.append(v)
                    on_path.add(v)
                    dfs(v)
                    path.pop()
                    on_path.discard(v)

        dfs(start)

    return cycles, truncated


def is_acyclic_after_removal(adj: dict[str, set[str]], removed: set[str]) -> bool:
    """删除 ``removed`` 顶点后的诱导子图是否无环（Kahn 拓扑排序）。"""
    alive = [n for n in adj if n not in removed]
    indegree = {n: 0 for n in alive}
    alive_set = set(alive)
    for u in alive:
        for v in adj.get(u, ()):
            if v in alive_set:
                indegree[v] += 1
    queue = deque(n for n, deg in indegree.items() if deg == 0)
    seen = 0
    while queue:
        u = queue.popleft()
        seen += 1
        for v in adj.get(u, ()):
            if v in indegree:
                indegree[v] -= 1
                if indegree[v] == 0:
                    queue.append(v)
    return seen == len(alive)


def signature(cycle: list[str]) -> tuple[str, ...]:
    """环的规范化签名（与枚举旋转方式一致：最小 ID 起点）。"""
    if not cycle:
        return tuple()
    min_idx = min(range(len(cycle)), key=lambda i: cycle[i])
    return tuple(cycle[min_idx:] + cycle[:min_idx])


# ---------------------------------------------------------------------------
# 遥测证据对齐
# ---------------------------------------------------------------------------

def build_queue_evidence(
    round1: RoundTelemetry, round2: RoundTelemetry
) -> dict[str, dict[str, Any]]:
    """对齐两轮样本，逐队列生成三条件核验所需的证据记录。"""
    q1 = {q.queue_id: q for q in round1.queues}
    q2 = {q.queue_id: q for q in round2.queues}
    evidence: dict[str, dict[str, Any]] = {}

    for qid in sorted(set(q1) | set(q2)):
        a = q1.get(qid)
        b = q2.get(qid)
        missing: list[str] = []
        if a is None:
            missing.append("round1:queue_sample_missing")
        if b is None:
            missing.append("round2:queue_sample_missing")

        backlog1 = a.backlog_bytes if a is not None else None
        backlog2 = b.backlog_bytes if b is not None else None
        sent1 = a.sent_bytes if a is not None else None
        sent2 = b.sent_bytes if b is not None else None

        if a is not None and a.backlog_bytes is None:
            missing.append("round1:backlog_bytes_null")
        if b is not None and b.backlog_bytes is None:
            missing.append("round2:backlog_bytes_null")
        if a is not None and a.sent_bytes is None:
            missing.append("round1:sent_bytes_null")
        if b is not None and b.sent_bytes is None:
            missing.append("round2:sent_bytes_null")

        waits1 = set(a.waits_for) if a is not None else None
        waits2 = set(b.waits_for) if b is not None else None

        evidence[qid] = {
            "queue_id": qid,
            "observed_round1": a is not None,
            "observed_round2": b is not None,
            "backlog_bytes_round1": backlog1,
            "backlog_bytes_round2": backlog2,
            "sent_bytes_round1": sent1,
            "sent_bytes_round2": sent2,
            "waits_for_round1": sorted(waits1) if waits1 is not None else [],
            "waits_for_round2": sorted(waits2) if waits2 is not None else [],
            "missing_fields": missing,
            "evidence_complete": not missing,
            "backlogged_both_rounds": (
                backlog1 is not None and backlog2 is not None and backlog1 > 0 and backlog2 > 0
            ),
            "sent_counter_unchanged": (
                sent1 is not None and sent2 is not None and sent1 == sent2
            ),
            "wait_set_unchanged": (
                waits1 is not None and waits2 is not None and waits1 == waits2
            ),
        }
    return evidence


def build_confirmed_graph(
    evidence: dict[str, dict[str, Any]],
    adj1: dict[str, set[str]],
    adj2: dict[str, set[str]],
) -> dict[str, set[str]]:
    """构建“确认死锁子图” G*。

    顶点：证据完整且满足“两轮都积压”“发送计数相同”的队列；
    边：最近一轮存在、且第 1 轮也存在的稳定等待边，且两端均为合格顶点。
    G* 中的每个有向环都严格满足疑似死锁三条件；规划器在 G* 上求最小代价
    反馈顶点集，从而保证不依赖环枚举是否被上限截断。
    """
    eligible = {
        qid
        for qid, ev in evidence.items()
        if ev["evidence_complete"]
        and ev["backlogged_both_rounds"]
        and ev["sent_counter_unchanged"]
    }
    graph: dict[str, set[str]] = {qid: set() for qid in eligible}
    for u in eligible:
        stable_edges = adj2.get(u, set()) & adj1.get(u, set())
        for v in stable_edges:
            if v in eligible:
                graph[u].add(v)
    return graph


# ---------------------------------------------------------------------------
# 闭环分类与报告组装
# ---------------------------------------------------------------------------

def _cycle_edges(cycle: list[str]) -> list[dict[str, str]]:
    k = len(cycle)
    return [
        {"from": cycle[i], "to": cycle[(i + 1) % k]}
        for i in range(k)
    ]


def _loop_report(
    loop_id: str,
    cycle: list[str],
    classification: str,
    evidence: dict[str, dict[str, Any]],
    adj1: dict[str, set[str]],
    reason_detail: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    edges = _cycle_edges(cycle)
    queue_evidence = [evidence[qid] for qid in cycle if qid in evidence]
    changed_edges = [
        {"from": e["from"], "to": e["to"]}
        for e in edges
        if e["to"] not in adj1.get(e["from"], set())
    ]
    report: dict[str, Any] = {
        "loop_id": loop_id,
        "classification": classification,
        "queue_ids": list(cycle),
        "signature": list(signature(cycle)),
        "edges": edges,
        "queue_evidence": queue_evidence,
        "stable_loop_edges": not changed_edges,
        "changed_edges_between_rounds": changed_edges,
    }
    if reason_detail:
        report["classification_detail"] = reason_detail
    return report


def classify_cycle(
    cycle: list[str],
    evidence: dict[str, dict[str, Any]],
    adj1: dict[str, set[str]],
) -> tuple[str, dict[str, Any]]:
    """对最近一轮图中的一个环做三条件核验。

    返回 (分类, 明细)。分类为 ``suspected_deadlock`` /
    ``pending_confirmation`` / ``cycle_observed_not_deadlock``。
    """
    missing_nodes: list[dict[str, Any]] = []
    failed_checks: list[dict[str, Any]] = []

    for qid in cycle:
        ev = evidence.get(qid)
        if ev is None or not ev["evidence_complete"]:
            missing_nodes.append(
                {"queue_id": qid, "missing_fields": ev["missing_fields"] if ev else ["queue_sample_missing"]}
            )
            continue
        if not ev["backlogged_both_rounds"]:
            failed_checks.append(
                {
                    "criterion": "both_rounds_backlogged",
                    "queue_id": qid,
                    "backlog_bytes_round1": ev["backlog_bytes_round1"],
                    "backlog_bytes_round2": ev["backlog_bytes_round2"],
                }
            )
        if not ev["sent_counter_unchanged"]:
            failed_checks.append(
                {
                    "criterion": "sent_bytes_unchanged",
                    "queue_id": qid,
                    "sent_bytes_round1": ev["sent_bytes_round1"],
                    "sent_bytes_round2": ev["sent_bytes_round2"],
                }
            )

    changed_edges = [
        {"from": e["from"], "to": e["to"]}
        for e in _cycle_edges(cycle)
        if e["to"] not in adj1.get(e["from"], set())
    ]
    if changed_edges:
        failed_checks.append(
            {"criterion": "wait_relations_unchanged", "changed_edges": changed_edges}
        )

    detail = {
        "missing_queues": missing_nodes,
        "failed_checks": failed_checks,
        "criteria_passed": {
            "both_rounds_backlogged": not any(
                c.get("criterion") == "both_rounds_backlogged" for c in failed_checks
            )
            and not missing_nodes,
            "sent_bytes_unchanged": not any(
                c.get("criterion") == "sent_bytes_unchanged" for c in failed_checks
            )
            and not missing_nodes,
            "wait_relations_unchanged": not changed_edges,
        },
    }

    if missing_nodes:
        return "pending_confirmation", detail
    if failed_checks:
        return "cycle_observed_not_deadlock", detail
    return "suspected_deadlock", detail


def detect_loops(
    round1: RoundTelemetry,
    round2: RoundTelemetry,
    evidence: dict[str, dict[str, Any]],
    adj1: dict[str, set[str]],
    adj2: dict[str, set[str]],
) -> dict[str, Any]:
    """在最近一轮等待图上按 SCC 分组枚举环并分类。"""
    suspected: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    observed: list[dict[str, Any]] = []
    seen_signatures: set[tuple[str, ...]] = set()
    truncated = False
    seq = 0

    for comp in strongly_connected_components(adj2):
        comp_set = set(comp)
        cyclic = len(comp) > 1 or any(v in adj2.get(v, set()) for v in comp)
        if not cyclic:
            continue
        cycles, comp_truncated = enumerate_simple_cycles(adj2, comp, CYCLES_PER_SCC_LIMIT)
        truncated = truncated or comp_truncated
        for cycle in cycles:
            sig = signature(cycle)
            if sig in seen_signatures:
                continue
            seen_signatures.add(sig)
            classification, detail = classify_cycle(cycle, evidence, adj1)
            seq += 1
            loop_id = f"L{seq:02d}"
            report = _loop_report(loop_id, cycle, classification, evidence, adj1, detail)
            if classification == "suspected_deadlock":
                suspected.append(report)
            elif classification == "pending_confirmation":
                pending.append(report)
            else:
                observed.append(report)
            if seq >= CYCLE_REPORT_LIMIT:
                truncated = True
                break
        if seq >= CYCLE_REPORT_LIMIT:
            break

    return {
        "suspected_deadlocks": suspected,
        "pending_confirmations": pending,
        "observed_cycles": observed,
        "cycles_truncated": truncated,
        "reported_cycle_total": seq,
    }


# ---------------------------------------------------------------------------
# 预算内清空集合规划（带权反馈顶点集，子集枚举，最优性可证明）
# ---------------------------------------------------------------------------

def _best_effort_within_budget(
    candidates: list[str],
    costs: dict[str, int],
    confirmed_loops: list[dict[str, Any]],
    budget: int,
) -> dict[str, Any]:
    """预算内无法得到完整覆盖时，给出“尽量多断开已识别环”的尽力方案。"""
    n = len(candidates)
    loop_sets = [set(loop["queue_ids"]) for loop in confirmed_loops]
    best_key: Optional[tuple[Any, ...]] = None
    best_mask = 0
    for mask in range(1 << n):
        chosen = [candidates[i] for i in range(n) if mask & (1 << i)]
        cost = sum(costs[q] for q in chosen)
        if cost > budget:
            continue
        covered = sum(1 for loop_nodes in loop_sets if loop_nodes & set(chosen))
        # 最大化覆盖环数 → 最小代价 → 最少队列 → 字典序
        key = (-covered, cost, len(chosen), tuple(chosen))
        if best_key is None or key < best_key:
            best_key = key
            best_mask = mask
    chosen = [candidates[i] for i in range(n) if best_mask & (1 << i)]
    cost = sum(costs[q] for q in chosen)
    covered_ids = [
        loop["loop_id"]
        for loop, nodes in zip(confirmed_loops, loop_sets)
        if nodes & set(chosen)
    ]
    return {
        "clear_queue_ids": chosen,
        "total_estimated_drop_bytes": cost,
        "covered_loop_ids": covered_ids,
        "covered_loop_count": len(covered_ids),
        "total_confirmed_loop_count": len(confirmed_loops),
    }


def plan_clearance(
    confirmed_graph: dict[str, set[str]],
    evidence: dict[str, dict[str, Any]],
    confirmed_loops: list[dict[str, Any]],
    budget: Optional[int],
) -> dict[str, Any]:
    """枚举候选队列子集，求预算内断开全部确认环的最优清空集合。"""
    # 候选顶点 = 确认子图中位于某个环上的节点（SCC 非平凡或自环）
    candidates_set: set[str] = set()
    for comp in strongly_connected_components(confirmed_graph):
        if len(comp) > 1 or any(v in confirmed_graph.get(v, set()) for v in comp):
            candidates_set.update(comp)
    candidates = sorted(candidates_set)

    if not candidates:
        return {
            "status": "no_confirmed_loop",
            "drop_budget_bytes": budget,
            "recommended_clear": [],
            "total_estimated_drop_bytes": 0,
            "queue_count": 0,
            "budget_remaining_bytes": budget if budget is not None else None,
            "covered_loop_ids": [loop["loop_id"] for loop in confirmed_loops],
            "uncovered_loop_ids": [],
            "verification": {
                "graph_acyclic_after_clear": True,
                "removed_queue_ids": [],
            },
            "minimum_cover": None,
            "reason": "未识别到满足三条件的疑似死锁闭环，无需清空队列。",
        }

    costs: dict[str, int] = {}
    for qid in candidates:
        backlog = evidence[qid]["backlog_bytes_round2"]
        # 进入确认图的队列必然两轮积压且字段完整，backlog 为正整数
        costs[qid] = int(backlog) if backlog is not None else 0

    n = len(candidates)
    best_cover_key: Optional[tuple[int, int, tuple[str, ...]]] = None
    best_cover_mask = 0
    best_budget_key: Optional[tuple[int, int, tuple[str, ...]]] = None
    best_budget_mask = 0

    for mask in range(1 << n):
        chosen = tuple(candidates[i] for i in range(n) if mask & (1 << i))
        if not is_acyclic_after_removal(confirmed_graph, set(chosen)):
            continue
        cost = sum(costs[q] for q in chosen)
        key = (cost, len(chosen), chosen)
        if best_cover_key is None or key < best_cover_key:
            best_cover_key = key
            best_cover_mask = mask
        if budget is None or cost <= budget:
            if best_budget_key is None or key < best_budget_key:
                best_budget_key = key
                best_budget_mask = mask

    assert best_cover_key is not None  # 清空全部候选必破所有环
    min_cover_ids = tuple(candidates[i] for i in range(n) if best_cover_mask & (1 << i))
    min_cover_cost = best_cover_key[0]

    loop_id_by_nodes = {
        loop["loop_id"]: set(loop["queue_ids"]) for loop in confirmed_loops
    }

    def build_items(chosen_ids: list[str]) -> list[dict[str, Any]]:
        items = []
        for qid in sorted(chosen_ids):
            breaks = [
                loop_id
                for loop_id, nodes in loop_id_by_nodes.items()
                if qid in nodes
            ]
            ev = evidence[qid]
            items.append(
                {
                    "queue_id": qid,
                    "estimated_drop_bytes": costs[qid],
                    "backlog_bytes_round1": ev["backlog_bytes_round1"],
                    "backlog_bytes_round2": ev["backlog_bytes_round2"],
                    "sent_bytes_round1": ev["sent_bytes_round1"],
                    "sent_bytes_round2": ev["sent_bytes_round2"],
                    "breaks_loop_ids": sorted(breaks),
                }
            )
        return items

    minimum_cover = {
        "clear_queue_ids": list(min_cover_ids),
        "total_estimated_drop_bytes": min_cover_cost,
        "queue_count": len(min_cover_ids),
        "items": build_items(list(min_cover_ids)),
    }

    if best_budget_key is not None:
        chosen_ids = [candidates[i] for i in range(n) if best_budget_mask & (1 << i)]
        total_cost = best_budget_key[0]
        removed = set(chosen_ids)
        acyclic = is_acyclic_after_removal(confirmed_graph, removed)
        covered = sorted(
            loop_id
            for loop_id, nodes in loop_id_by_nodes.items()
            if nodes & removed
        )
        return {
            "status": "feasible",
            "drop_budget_bytes": budget,
            "optimization_rule": "预算内最小预计丢弃总量；同价取队列数最少；再同取队列ID字典序最小",
            "clear_semantics": "清空队列即从等待图删除该顶点及其全部关联等待边",
            "recommended_clear": build_items(chosen_ids),
            "recommended_clear_queue_ids": sorted(chosen_ids),
            "total_estimated_drop_bytes": total_cost,
            "queue_count": len(chosen_ids),
            "budget_remaining_bytes": (budget - total_cost) if budget is not None else None,
            "covered_loop_ids": covered,
            "uncovered_loop_ids": [
                loop["loop_id"] for loop in confirmed_loops if loop["loop_id"] not in covered
            ],
            "verification": {
                "graph_acyclic_after_clear": acyclic,
                "removed_queue_ids": sorted(removed),
            },
            "minimum_cover": minimum_cover,
            "reason": None,
        }

    # 预算内不存在完整覆盖方案
    assert budget is not None
    shortfall = min_cover_cost - budget
    best_effort = _best_effort_within_budget(candidates, costs, confirmed_loops, budget)
    reason = (
        f"预算 {budget} 字节不足以断开全部 {len(confirmed_loops)} 个已识别疑似死锁闭环："
        f"无约束最优清空集合为 {minimum_cover['clear_queue_ids']}，"
        f"最小预计丢弃 {min_cover_cost} 字节，超出预算 {shortfall} 字节。"
        "可选处置：上调丢弃预算至至少 "
        f"{min_cover_cost} 字节；或人工指定清空队列/协调上游业务暂停后再试算；"
        "当前预算内的尽力方案不能保证断开所有环，应暂缓自动清空。"
    )
    return {
        "status": "infeasible",
        "drop_budget_bytes": budget,
        "optimization_rule": "枚举全部队列子集（最多 12 个队列，4096 种）求带权反馈顶点集",
        "clear_semantics": "清空队列即从等待图删除该顶点及其全部关联等待边",
        "recommended_clear": [],
        "recommended_clear_queue_ids": [],
        "total_estimated_drop_bytes": None,
        "queue_count": 0,
        "budget_remaining_bytes": 0,
        "covered_loop_ids": [],
        "uncovered_loop_ids": [loop["loop_id"] for loop in confirmed_loops],
        "verification": {"graph_acyclic_after_clear": False, "removed_queue_ids": []},
        "minimum_cover": minimum_cover,
        "shortfall_bytes": shortfall,
        "best_effort_within_budget": best_effort,
        "reason": reason,
    }


# ---------------------------------------------------------------------------
# 顶层分析
# ---------------------------------------------------------------------------

def analyze_rounds(
    round1: RoundTelemetry,
    round2: RoundTelemetry,
    budget: Optional[int] = None,
    priority: Optional[int] = None,
) -> dict[str, Any]:
    """对两轮遥测执行完整检测 + 预算规划，返回可直接 JSON 序列化的结果。"""
    adj1 = build_adjacency(round1)
    adj2 = build_adjacency(round2)
    evidence = build_queue_evidence(round1, round2)
    confirmed_graph = build_confirmed_graph(evidence, adj1, adj2)
    loops = detect_loops(round1, round2, evidence, adj1, adj2)

    suspected = loops["suspected_deadlocks"]
    pending = loops["pending_confirmations"]
    observed = loops["observed_cycles"]

    plan = plan_clearance(confirmed_graph, evidence, suspected, budget)

    # ---- 总体结论与暂缓原因 ----
    hold_reasons: list[str] = []
    if pending:
        ids = ", ".join(loop["loop_id"] for loop in pending)
        hold_reasons.append(
            f"存在 {len(pending)} 个含缺测队列的闭环（{ids}），证据不足，"
            "需补齐两轮遥测后再确认，按规则提示暂缓。"
        )
    if loops["cycles_truncated"]:
        hold_reasons.append(
            "闭环枚举达到报告上限，可能存在未展开的环；规划已基于确认子图精确试算，"
            "但建议缩小查询范围或补全遥测后复核。"
        )
    if plan["status"] == "infeasible":
        hold_reasons.append(plan["reason"])
    if plan["status"] == "feasible" and not plan["verification"]["graph_acyclic_after_clear"]:
        hold_reasons.append("试算校验失败：推荐集合清空后确认子图仍有环，应暂缓。")

    if hold_reasons:
        verdict = VERDICT_HOLD
        verdict_text = "暂缓执行：存在证据不足、预算无解或环未完全断开的情况。"
    elif suspected:
        verdict = VERDICT_RECOMMEND
        verdict_text = (
            f"发现 {len(suspected)} 个满足全部条件的疑似死锁闭环，"
            f"已在预算 {budget if budget is not None else '不限'} 字节内给出最优清空集合，"
            "可按预案执行并在新遥测到达后复核。"
        )
    else:
        verdict = VERDICT_NO_DEADLOCK
        if observed:
            verdict_text = (
                f"发现 {len(observed)} 个有向环，但未同时满足两轮积压/计数不变/关系不变，"
                "不构成疑似死锁（可能在转发或关系变化中），建议持续观察。"
            )
        else:
            verdict_text = "最近两轮未发现等待图闭环，无 PFC 互锁迹象。"

    edges_latest = [
        {"from": u, "to": v}
        for u, v in sorted((u, v) for u, targets in adj2.items() for v in targets)
    ]
    edges_first = [
        {"from": u, "to": v}
        for u, v in sorted((u, v) for u, targets in adj1.items() for v in targets)
    ]

    return {
        "analysis_at": utc_now_iso(),
        "priority": priority,
        "rounds": {
            "first": {
                "round_id": round1.round_id,
                "collected_at": round1.collected_at,
                "queue_count": len(round1.queues),
            },
            "second": {
                "round_id": round2.round_id,
                "collected_at": round2.collected_at,
                "queue_count": len(round2.queues),
            },
            "order_note": "rounds[0] 为较早轮，rounds[1] 为最近轮",
        },
        "limits": {"max_queues_per_priority": 12},
        "graph": {
            "node_count_first": len(adj1),
            "node_count_second": len(adj2),
            "edge_count_first": len(edges_first),
            "edge_count_second": len(edges_latest),
            "edges_first": edges_first,
            "edges_second": edges_latest,
        },
        "queue_evidence": [evidence[qid] for qid in sorted(evidence)],
        "suspected_deadlocks": suspected,
        "pending_confirmations": pending,
        "observed_cycles": observed,
        "cycles_truncated": loops["cycles_truncated"],
        "plan": plan,
        "verdict": verdict,
        "verdict_text": verdict_text,
        "hold_reasons": hold_reasons,
    }


# ---------------------------------------------------------------------------
# 原预案复核（最近两轮）
# ---------------------------------------------------------------------------

def revalidate_plan(
    original_plan: dict[str, Any],
    latest_round1: RoundTelemetry,
    latest_round2: RoundTelemetry,
) -> dict[str, Any]:
    """用最近两轮遥测复核既有预案。

    ``original_plan`` 至少包含 ``clear_queue_ids`` 与 ``drop_budget_bytes``，
    可选 ``original_loop_signatures``。
    """
    analysis = analyze_rounds(
        latest_round1,
        latest_round2,
        budget=original_plan.get("drop_budget_bytes"),
        priority=original_plan.get("priority"),
    )

    clear_ids = list(original_plan.get("clear_queue_ids") or [])
    budget = original_plan.get("drop_budget_bytes")
    evidence = {q["queue_id"]: q for q in analysis["queue_evidence"]}

    # ---- 覆盖性检查：原集合代回最新确认子图 ----
    adj1 = build_adjacency(latest_round1)
    adj2 = build_adjacency(latest_round2)
    confirmed_graph = build_confirmed_graph(
        {qid: {**ev} for qid, ev in evidence.items()}, adj1, adj2
    )
    graph_still_acyclic = is_acyclic_after_removal(confirmed_graph, set(clear_ids))

    covered_loops: list[dict[str, Any]] = []
    uncovered_loops: list[dict[str, Any]] = []
    for loop in analysis["suspected_deadlocks"]:
        hit = [qid for qid in clear_ids if qid in loop["queue_ids"]]
        entry = {
            "loop_id": loop["loop_id"],
            "signature": loop["signature"],
            "queue_ids": loop["queue_ids"],
            "hit_clear_queues": hit,
        }
        (covered_loops if hit else uncovered_loops).append(entry)

    coverage_ok = not uncovered_loops and graph_still_acyclic

    # ---- 预算检查：按最新积压重算预计丢弃 ----
    cost_items: list[dict[str, Any]] = []
    total_drop = 0
    cost_unknown = False
    missing_plan_queues: list[str] = []
    for qid in clear_ids:
        ev = evidence.get(qid)
        if ev is None or not ev["observed_round2"]:
            missing_plan_queues.append(qid)
            cost_unknown = True
            cost_items.append(
                {"queue_id": qid, "estimated_drop_bytes": None, "note": "最新轮缺测，无法估算丢弃"}
            )
            continue
        backlog = ev["backlog_bytes_round2"]
        if backlog is None:
            cost_unknown = True
            cost_items.append(
                {"queue_id": qid, "estimated_drop_bytes": None, "note": "最新轮 backlog_bytes 缺测"}
            )
            continue
        total_drop += int(backlog)
        cost_items.append(
            {
                "queue_id": qid,
                "estimated_drop_bytes": int(backlog),
                "backlog_bytes_round1": ev["backlog_bytes_round1"],
                "backlog_bytes_round2": ev["backlog_bytes_round2"],
            }
        )

    budget_ok = budget is None or (not cost_unknown and total_drop <= int(budget))
    shortfall = (total_drop - int(budget)) if budget is not None and not cost_unknown else None

    # ---- 证据检查 ----
    pending_count = len(analysis["pending_confirmations"])
    evidence_ok = pending_count == 0 and not missing_plan_queues and not analysis["cycles_truncated"]

    # ---- 原环存续情况 ----
    new_suspected_sigs = {tuple(loop["signature"]) for loop in analysis["suspected_deadlocks"]}
    new_pending_sigs = {tuple(loop["signature"]) for loop in analysis["pending_confirmations"]}
    new_observed_sigs = {tuple(loop["signature"]) for loop in analysis["observed_cycles"]}
    persistence: list[dict[str, Any]] = []
    for sig in original_plan.get("original_loop_signatures") or []:
        key = tuple(sig)
        if key in new_suspected_sigs:
            status = "persisted_suspected"
        elif key in new_pending_sigs:
            status = "still_cyclic_pending"
        elif key in new_observed_sigs:
            status = "cyclic_but_criteria_failed"
        else:
            status = "disappeared"
        persistence.append({"signature": list(key), "status": status})

    # ---- 结论（优先级：已解除 > 覆盖失效需改预案 > 证据不足暂缓 > 超预算 > 有效）----
    reasons: list[str] = []
    new_suspected = analysis["suspected_deadlocks"]
    if not new_suspected and pending_count == 0:
        verdict = REVALIDATE_RESOLVED
        reasons.append("最近两轮未再发现疑似死锁或待确认闭环，原预案针对的互锁已消失，无需继续清空。")
    elif not coverage_ok:
        verdict = REVALIDATE_REVISE
        ids = ", ".join(item["loop_id"] for item in uncovered_loops) or "图中仍存在环"
        reasons.append(f"原清空集合 {clear_ids} 不能断开最新识别的闭环（未覆盖：{ids}），需按新遥测重新推荐。")
    elif not evidence_ok:
        verdict = REVALIDATE_EVIDENCE
        if pending_count:
            reasons.append(f"最新两轮存在 {pending_count} 个待确认闭环，证据不足，提示暂缓并补测。")
        if missing_plan_queues:
            reasons.append(f"原预案队列在最新遥测中缺测: {', '.join(missing_plan_queues)}。")
        if not budget_ok:
            reasons.append(
                "同时原预案预计丢弃无法在缺测情况下完成预算核对，补测后需重新试算。"
                if cost_unknown
                else f"同时原集合预计丢弃 {total_drop} 字节，已超出预算 {budget} 字节。"
            )
    elif not budget_ok:
        verdict = REVALIDATE_BUDGET
        reasons.append(
            f"按最新积压重算，原集合预计丢弃 {total_drop} 字节，超过预算 {budget} 字节"
            f"（缺口 {shortfall}），需调整清空集合或上调预算。"
        )
    else:
        verdict = REVALIDATE_VALID
        reasons.append(
            f"原清空集合 {clear_ids} 在最近两轮遥测下仍能断开全部 {len(new_suspected)} 个"
            f"疑似死锁闭环，预计丢弃 {total_drop} 字节，预算 {budget} 内，原预案继续有效。"
        )

    verdict_text = {
        REVALIDATE_VALID: "原预案仍然有效，可继续执行/按原集合清空。",
        REVALIDATE_RESOLVED: "互锁已解除，原预案无需执行。",
        REVALIDATE_REVISE: "原预案不再覆盖最新闭环，建议采用新推荐集合。",
        REVALIDATE_BUDGET: "原预案预计丢弃超出预算（或无法估算），需调整。",
        REVALIDATE_EVIDENCE: "最新证据不足，按规则暂缓并补测。",
    }[verdict]

    return {
        "revalidated_at": utc_now_iso(),
        "verdict": verdict,
        "verdict_text": verdict_text,
        "hold_reasons": reasons,
        "original_plan": {
            "plan_id": original_plan.get("plan_id"),
            "clear_queue_ids": clear_ids,
            "drop_budget_bytes": budget,
            "created_at": original_plan.get("created_at"),
            "round_refs": original_plan.get("round_refs"),
        },
        "checks": {
            "coverage": {
                "ok": coverage_ok,
                "graph_acyclic_after_original_clear": graph_still_acyclic,
                "covered_loops": covered_loops,
                "uncovered_loops": uncovered_loops,
            },
            "budget": {
                "ok": budget_ok,
                "budget_bytes": budget,
                "estimated_drop_bytes": total_drop if not cost_unknown else None,
                "cost_unknown": cost_unknown,
                "shortfall_bytes": shortfall,
                "items": cost_items,
            },
            "evidence": {
                "ok": evidence_ok,
                "pending_loop_count": pending_count,
                "missing_plan_queues": missing_plan_queues,
                "cycles_truncated": analysis["cycles_truncated"],
            },
            "loop_persistence": persistence,
        },
        "latest_round_refs": {
            "first": analysis["rounds"]["first"],
            "second": analysis["rounds"]["second"],
        },
        "latest_analysis": analysis,
        "fresh_plan": analysis["plan"],
    }
