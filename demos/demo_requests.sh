#!/usr/bin/env bash
# =============================================================================
# RoCE PFC 队列互锁检测与清空预算规划 —— 可直接调用的演示请求
#
# 用法：
#   1) 先启动服务（二选一）：
#        docker compose up --build        # 容器方式，端口 8000
#        .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000   # 本地
#   2) 运行本脚本：
#        bash demos/demo_requests.sh
#      可选：BASE_URL=http://127.0.0.1:8000 bash demos/demo_requests.sh
#
# 依赖：curl、jq（环境中已自带；jq 仅用于美化/提取，不影响请求本身）
# =============================================================================
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
PAYLOAD_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/payloads"

# 颜色（非 TTY 时自动关闭）
if [[ -t 1 ]]; then
  C_BOLD=$'\033[1m'; C_GREEN=$'\033[32m'; C_YELLOW=$'\033[33m'; C_RED=$'\033[31m'; C_RESET=$'\033[0m'
else
  C_BOLD=""; C_GREEN=""; C_YELLOW=""; C_RED=""; C_RESET=""
fi

step() { printf "\n%s==== %s ====%s\n" "$C_BOLD" "$1" "$C_RESET"; }
ok()   { printf "%s[PASS]%s %s\n" "$C_GREEN" "$C_RESET" "$1"; }
warn() { printf "%s[HOLD]%s %s\n" "$C_YELLOW" "$C_RESET" "$1"; }

# 等待服务就绪（最多 30 秒）
step "0. 健康检查  GET /health  ->  ${BASE_URL}"
for i in $(seq 1 30); do
  if curl -fsS "${BASE_URL}/health" >/tmp/pfc_health.json 2>/dev/null; then
    jq . /tmp/pfc_health.json
    ok "服务已就绪"
    break
  fi
  sleep 1
  [[ $i -eq 30 ]] && { echo "${C_RED}服务在 30s 内未就绪：${BASE_URL}/health${C_RESET}" >&2; exit 1; }
done

# -----------------------------------------------------------------------------
step "1. 演示一：三队列稳定互锁 + 预算充足（POST /api/v1/analyze）"
curl -fsS -X POST "${BASE_URL}/api/v1/analyze" \
  -H 'Content-Type: application/json' \
  --data @"${PAYLOAD_DIR}/analyze_ring_adequate.json" \
  | jq '{
      verdict, verdict_text,
      suspected_loops: [.suspected_deadlocks[] | {loop_id, queue_ids, criteria: .classification_detail.criteria_passed}],
      pending: (.pending_confirmations | length),
      plan: {
        status: .plan.status,
        budget: .plan.drop_budget_bytes,
        recommended: [.plan.recommended_clear[] | {queue_id, estimated_drop_bytes, breaks_loop_ids}],
        total_estimated_drop_bytes: .plan.total_estimated_drop_bytes,
        budget_remaining: .plan.budget_remaining_bytes
      }
    }'
ok "预期：verdict=recommend_clear，推荐清空 RoCE-P3-Q2（预计丢弃 8000 字节，为环内最便宜队列）"

# -----------------------------------------------------------------------------
step "2. 演示二：预算 500 字节无解（同一环）→ 返回最小覆盖代价与原因"
curl -fsS -X POST "${BASE_URL}/api/v1/analyze" \
  -H 'Content-Type: application/json' \
  --data @"${PAYLOAD_DIR}/analyze_ring_tight_budget.json" \
  | jq '{
      verdict, hold_reasons,
      plan: {
        status: .plan.status,
        budget: .plan.drop_budget_bytes,
        reason: .plan.reason,
        minimum_cover: {queues: .plan.minimum_cover.clear_queue_ids, cost: .plan.minimum_cover.total_estimated_drop_bytes},
        shortfall_bytes: .plan.shortfall_bytes,
        best_effort: .plan.best_effort_within_budget
      }
    }'
warn "预期：verdict=hold，status=infeasible，最小覆盖需 8000 字节、缺口 7500，原因中给出上调预算建议"

# -----------------------------------------------------------------------------
step "3. 演示三：最近一轮 Q2 积压缺测（null）→ 闭环待确认，提示暂缓"
curl -fsS -X POST "${BASE_URL}/api/v1/analyze" \
  -H 'Content-Type: application/json' \
  --data @"${PAYLOAD_DIR}/analyze_missing_measurement.json" \
  | jq '{
      verdict, verdict_text, hold_reasons,
      pending_loops: [.pending_confirmations[] | {loop_id, queue_ids, missing: .classification_detail.missing_queues}],
      suspected_count: (.suspected_deadlocks | length)
    }'
warn "预期：verdict=hold，1 个 pending_confirmation，缺测字段 round2:backlog_bytes_null"

# -----------------------------------------------------------------------------
step "4. 演示四：两个共享队列的环 → 推荐每环各清最便宜队列（Q2+Q4，共 200 字节）"
curl -fsS -X POST "${BASE_URL}/api/v1/analyze" \
  -H 'Content-Type: application/json' \
  --data @"${PAYLOAD_DIR}/analyze_two_rings.json" \
  | jq '{
      verdict,
      suspected_loops: [.suspected_deadlocks[] | {loop_id, queue_ids}],
      plan: {
        status: .plan.status,
        recommended: [.plan.recommended_clear[] | {queue_id, estimated_drop_bytes}],
        total: .plan.total_estimated_drop_bytes,
        covered: .plan.covered_loop_ids,
        acyclic_after_clear: .plan.verification.graph_acyclic_after_clear
      }
    }'
ok "预期：两个疑似环 L01/L02，推荐 [RoCE-P3-Q2, RoCE-P3-Q4]，合计 200 字节，清空后确认子图无环"

# -----------------------------------------------------------------------------
step "5. 会话式流程：建会话 → 两轮遥测 → 生成预案 → 新两轮遥测 → 复核原预案"

echo "${C_BOLD}5.1 创建会话（priority=3，预算 20000）${C_RESET}"
SESSION_JSON="$(curl -fsS -X POST "${BASE_URL}/api/v1/sessions" \
  -H 'Content-Type: application/json' \
  -d '{"priority": 3, "name": "roce-pfc-ring-demo", "drop_budget_bytes": 20000}')"
echo "${SESSION_JSON}" | jq .
SID="$(echo "${SESSION_JSON}" | jq -r '.session.session_id')"
ok "session_id=${SID}"

echo "${C_BOLD}5.2 上报第 1 轮（不足两轮，仅记录）${C_RESET}"
curl -fsS -X POST "${BASE_URL}/api/v1/sessions/${SID}/telemetry" \
  -H 'Content-Type: application/json' \
  --data @"${PAYLOAD_DIR}/session_round_1.json" \
  | jq '{message, round_count: .session.round_count, latest_analysis}'

echo "${C_BOLD}5.3 上报第 2 轮（自动分析最近两轮）${C_RESET}"
curl -fsS -X POST "${BASE_URL}/api/v1/sessions/${SID}/telemetry" \
  -H 'Content-Type: application/json' \
  --data @"${PAYLOAD_DIR}/session_round_2.json" \
  | jq '{message, verdict: .latest_analysis.verdict, recommended: .latest_analysis.plan.recommended_clear_queue_ids, total: .latest_analysis.plan.total_estimated_drop_bytes}'

echo "${C_BOLD}5.4 生成并保存预案（预算 20000，原推荐清 Q2=8000）${C_RESET}"
PLAN_JSON="$(curl -fsS -X POST "${BASE_URL}/api/v1/sessions/${SID}/plans" \
  -H 'Content-Type: application/json' \
  -d '{"drop_budget_bytes": 20000, "note": "初始预案：清最便宜的 Q2"}')"
echo "${PLAN_JSON}" | jq '{plan: {plan_id: .plan.plan_id, clear: .plan.clear_queue_ids, total: .plan.total_estimated_drop_bytes}}'
PID="$(echo "${PLAN_JSON}" | jq -r '.plan.plan_id')"
ok "plan_id=${PID}"

echo "${C_BOLD}5.5 收到新遥测第 3、4 轮（Q2 积压由 8000 涨到 26000，两轮一致）${C_RESET}"
for f in session_round_3.json session_round_4.json; do
  curl -fsS -X POST "${BASE_URL}/api/v1/sessions/${SID}/telemetry" \
    -H 'Content-Type: application/json' \
    --data @"${PAYLOAD_DIR}/${f}" \
    | jq -r '"  \(.message) (round_count=\(.session.round_count))"'
done

echo "${C_BOLD}5.6 用最近两轮复核原预案 POST .../plans/${PID}/revalidate${C_RESET}"
curl -fsS -X POST "${BASE_URL}/api/v1/sessions/${SID}/plans/${PID}/revalidate" \
  | jq '{
      verdict, verdict_text, hold_reasons,
      coverage: .checks.coverage | {ok, graph_acyclic_after_original_clear, uncovered: [.uncovered_loops[]?.loop_id]},
      budget: .checks.budget | {ok, budget_bytes, estimated_drop_bytes, shortfall_bytes, items},
      evidence: .checks.evidence,
      loop_persistence: .checks.loop_persistence,
      fresh_plan: {
        status: .fresh_plan.status,
        recommended: .fresh_plan.recommended_clear_queue_ids,
        total: .fresh_plan.total_estimated_drop_bytes,
        remaining: .fresh_plan.budget_remaining_bytes
      }
    }'
warn "预期：verdict=budget_exceeded（原 Q2 最新预计丢弃 26000 > 预算 20000，缺口 6000；覆盖仍成立）"
ok "复核同时给出同预算新推荐：RoCE-P3-Q1（12000 字节）"

step "演示完成。交互式文档：${BASE_URL}/docs ；规则说明：${BASE_URL}/api/v1/info"
