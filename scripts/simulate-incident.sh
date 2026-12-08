#!/usr/bin/env bash
set -euo pipefail

CLUSTER_CONTEXT="${CLUSTER_CONTEXT:-kind-self-healing-cluster}"
APP_NAMESPACE="${APP_NAMESPACE:-app}"
HEALING_NAMESPACE="${HEALING_NAMESPACE:-self-healing}"
BACKEND_DEPLOYMENT="${BACKEND_DEPLOYMENT:-demo-app-backend}"
BACKEND_SERVICE="${BACKEND_SERVICE:-demo-app-backend}"
REMEDIATION_SERVICE="${REMEDIATION_SERVICE:-remediation-engine}"
LOCAL_PORT="${LOCAL_PORT:-18000}"
REMEDIATION_PORT="${REMEDIATION_PORT:-18001}"
CHAOS_MB="${CHAOS_MB:-512}"
TIMEOUT_SECONDS="${TIMEOUT_SECONDS:-180}"
POLL_INTERVAL="${POLL_INTERVAL:-5}"
SCENARIO="memory"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --scenario|-s)
      SCENARIO="${2:-memory}"
      shift 2
      ;;
    memory|error|crashloop|all)
      SCENARIO="$1"
      shift
      ;;
    *)
      echo "Usage: $0 [--scenario memory|error|crashloop|all]" >&2
      exit 1
      ;;
  esac
done

PF_PID=""
REM_PF_PID=""
LOGS_PID=""

cleanup() {
  for pid in "${LOGS_PID}" "${PF_PID}" "${REM_PF_PID}"; do
    if [[ -n "${pid}" ]] && kill -0 "${pid}" 2>/dev/null; then
      kill "${pid}" 2>/dev/null || true
    fi
  done
}
trap cleanup EXIT INT TERM

for cmd in kubectl curl; do
  if ! command -v "${cmd}" >/dev/null 2>&1; then
    echo "ERROR: '${cmd}' is required but not installed." >&2
    exit 1
  fi
done

ensure_backend_port_forward() {
  if [[ -n "${PF_PID}" ]] && kill -0 "${PF_PID}" 2>/dev/null; then
    return 0
  fi
  echo "==> Starting port-forward to svc/${BACKEND_SERVICE} on localhost:${LOCAL_PORT}..."
  kubectl --context "${CLUSTER_CONTEXT}" -n "${APP_NAMESPACE}" \
    port-forward "svc/${BACKEND_SERVICE}" "${LOCAL_PORT}:8000" >/tmp/demo-app-pf.log 2>&1 &
  PF_PID=$!

  for _ in $(seq 1 20); do
    if curl -fsS "http://127.0.0.1:${LOCAL_PORT}/health" >/dev/null 2>&1; then
      return 0
    fi
    sleep 1
  done

  echo "ERROR: Backend did not become reachable via port-forward." >&2
  cat /tmp/demo-app-pf.log >&2 || true
  exit 1
}

start_log_tail() {
  if [[ -n "${LOGS_PID}" ]] && kill -0 "${LOGS_PID}" 2>/dev/null; then
    return 0
  fi
  echo "==> Tailing remediation-engine logs in namespace '${HEALING_NAMESPACE}'..."
  kubectl --context "${CLUSTER_CONTEXT}" -n "${HEALING_NAMESPACE}" \
    logs -l app.kubernetes.io/name=remediation-engine -f --tail=20 --prefix=true &
  LOGS_PID=$!
}

wait_for_scale_up() {
  local initial_replicas="$1"
  local deadline=$((SECONDS + TIMEOUT_SECONDS))

  echo "==> Waiting up to ${TIMEOUT_SECONDS}s for ${BACKEND_DEPLOYMENT} to scale above ${initial_replicas}..."
  while (( SECONDS < deadline )); do
    local current_replicas ready_replicas
    current_replicas="$(kubectl --context "${CLUSTER_CONTEXT}" -n "${APP_NAMESPACE}" \
      get deployment "${BACKEND_DEPLOYMENT}" -o jsonpath='{.spec.replicas}')"
    ready_replicas="$(kubectl --context "${CLUSTER_CONTEXT}" -n "${APP_NAMESPACE}" \
      get deployment "${BACKEND_DEPLOYMENT}" -o jsonpath='{.status.readyReplicas}')"
    ready_replicas="${ready_replicas:-0}"

    if (( current_replicas > initial_replicas )); then
      echo ""
      echo "==> SUCCESS: Deployment ${BACKEND_DEPLOYMENT} auto-scaled from ${initial_replicas} to ${current_replicas} desired replicas (${ready_replicas} ready)."
      return 0
    fi
    sleep "${POLL_INTERVAL}"
  done

  echo ""
  echo "ERROR: Timed out after ${TIMEOUT_SECONDS}s waiting for ${BACKEND_DEPLOYMENT} to scale above ${initial_replicas}." >&2
  return 1
}

run_memory_scenario() {
  ensure_backend_port_forward
  local initial_replicas
  initial_replicas="$(kubectl --context "${CLUSTER_CONTEXT}" -n "${APP_NAMESPACE}" \
    get deployment "${BACKEND_DEPLOYMENT}" -o jsonpath='{.spec.replicas}')"
  initial_replicas="${initial_replicas:-1}"
  echo "==> [memory] Initial desired replicas: ${initial_replicas}"

  echo "==> [memory] Triggering memory chaos (${CHAOS_MB} MB > 400 MB alert threshold)..."
  curl -fsS -X POST "http://127.0.0.1:${LOCAL_PORT}/chaos/memory?mb=${CHAOS_MB}&allocate=false"
  echo ""

  start_log_tail
  wait_for_scale_up "${initial_replicas}"

  echo "==> [memory] Resetting chaos gauge so Alertmanager emits a resolved MTTR notification..."
  curl -fsS -X POST "http://127.0.0.1:${LOCAL_PORT}/chaos/reset" >/dev/null
}

run_error_scenario() {
  ensure_backend_port_forward
  local initial_replicas
  initial_replicas="$(kubectl --context "${CLUSTER_CONTEXT}" -n "${APP_NAMESPACE}" \
    get deployment "${BACKEND_DEPLOYMENT}" -o jsonpath='{.spec.replicas}')"
  initial_replicas="${initial_replicas:-1}"
  echo "==> [error] Initial desired replicas: ${initial_replicas}"

  echo "==> [error] Generating HTTP 500 error burst (> 5% threshold)..."
  for _ in $(seq 1 30); do
    curl -s -o /dev/null -X POST "http://127.0.0.1:${LOCAL_PORT}/chaos/error" || true
  done

  start_log_tail
  wait_for_scale_up "${initial_replicas}"
}

run_crashloop_scenario() {
  local before_restart after_restart
  before_restart="$(kubectl --context "${CLUSTER_CONTEXT}" -n "${APP_NAMESPACE}" \
    get deployment "${BACKEND_DEPLOYMENT}" -o jsonpath='{.spec.template.metadata.annotations.kubectl\.kubernetes\.io/restartedAt}' || true)"

  echo "==> [crashloop] Port-forwarding svc/${REMEDIATION_SERVICE} to localhost:${REMEDIATION_PORT}..."
  kubectl --context "${CLUSTER_CONTEXT}" -n "${HEALING_NAMESPACE}" \
    port-forward "svc/${REMEDIATION_SERVICE}" "${REMEDIATION_PORT}:8000" >/tmp/remediation-pf.log 2>&1 &
  REM_PF_PID=$!

  for _ in $(seq 1 20); do
    if curl -fsS "http://127.0.0.1:${REMEDIATION_PORT}/health" >/dev/null 2>&1; then
      break
    fi
    sleep 1
  done

  start_log_tail
  echo "==> [crashloop] Dispatching PodCrashLooping webhook payload to remediation-engine..."
  curl -fsS -X POST "http://127.0.0.1:${REMEDIATION_PORT}/webhook" \
    -H "Content-Type: application/json" \
    -d "{
      \"status\": \"firing\",
      \"alerts\": [{
        \"status\": \"firing\",
        \"labels\": {
          \"alertname\": \"PodCrashLooping\",
          \"namespace\": \"${APP_NAMESPACE}\",
          \"deployment\": \"${BACKEND_DEPLOYMENT}\",
          \"severity\": \"critical\"
        },
        \"annotations\": {
          \"summary\": \"Simulated PodCrashLooping verification\"
        }
      }]
    }"
  echo ""

  after_restart="$(kubectl --context "${CLUSTER_CONTEXT}" -n "${APP_NAMESPACE}" \
    get deployment "${BACKEND_DEPLOYMENT}" -o jsonpath='{.spec.template.metadata.annotations.kubectl\.kubernetes\.io/restartedAt}' || true)"

  if [[ -n "${after_restart}" && "${after_restart}" != "${before_restart}" ]]; then
    echo "==> SUCCESS: Rolling restart triggered (restartedAt=${after_restart})."
  else
    echo "ERROR: Expected deployment restartedAt annotation to update." >&2
    exit 1
  fi
}

case "${SCENARIO}" in
  memory)
    run_memory_scenario
    ;;
  error)
    run_error_scenario
    ;;
  crashloop)
    run_crashloop_scenario
    ;;
  all)
    run_memory_scenario
    run_error_scenario
    run_crashloop_scenario
    ;;
esac
