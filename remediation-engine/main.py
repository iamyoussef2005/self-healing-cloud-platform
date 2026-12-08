import logging
import os
import threading
import time
from datetime import UTC, datetime
from typing import Any

import httpx
from fastapi import FastAPI, Response
from kubernetes import client, config
from kubernetes.client.rest import ApiException
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from pydantic import BaseModel, Field

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("remediation-engine")

MAX_REPLICAS = int(os.getenv("MAX_REPLICAS", "5"))
COOLDOWN_SECONDS = int(os.getenv("COOLDOWN_SECONDS", "120"))
SCALE_UP_ALERTS = {"HighMemoryUsage", "HighSimulatedMemory", "HighErrorRate"}
RESTART_ALERTS = {"PodCrashLooping"}

REMEDIATION_ACTIONS = Counter(
    "remediation_actions_total",
    "Total remediation evaluations by alertname, action, and outcome",
    ["alertname", "action", "outcome"],
)
REMEDIATION_DURATION = Histogram(
    "remediation_duration_seconds",
    "Duration of Kubernetes remediation execution in seconds",
    ["alertname"],
)
TELEGRAM_NOTIFICATIONS = Counter(
    "telegram_notifications_total",
    "Incident notifications dispatched by delivery status",
    ["status"],
)

_cooldown_lock = threading.Lock()
_last_remediation_at: dict[tuple[str, str, str], float] = {}


class AlertItem(BaseModel):
    status: str = "firing"
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)
    startsAt: str | None = None
    endsAt: str | None = None


class AlertmanagerPayload(BaseModel):
    receiver: str | None = None
    status: str = "firing"
    alerts: list[AlertItem] = Field(default_factory=list)
    commonLabels: dict[str, str] = Field(default_factory=dict)
    commonAnnotations: dict[str, str] = Field(default_factory=dict)


def clear_cooldown_cache() -> None:
    """Clear in-memory remediation cooldown timestamps."""
    with _cooldown_lock:
        _last_remediation_at.clear()


def _remaining_cooldown(
    namespace: str,
    deployment: str,
    alertname: str,
    cooldown_seconds: int | None = None,
) -> float:
    """Return remaining cooldown seconds if key is active, else 0.0."""
    window = COOLDOWN_SECONDS if cooldown_seconds is None else cooldown_seconds
    if window <= 0:
        return 0.0
    key = (namespace, deployment, alertname)
    now = time.monotonic()
    with _cooldown_lock:
        last_ts = _last_remediation_at.get(key)
        if last_ts is None:
            return 0.0
        elapsed = now - last_ts
        if elapsed < window:
            return round(window - elapsed, 1)
        return 0.0


def _record_cooldown(namespace: str, deployment: str, alertname: str) -> None:
    """Record timestamp of a completed remediation action."""
    with _cooldown_lock:
        _last_remediation_at[(namespace, deployment, alertname)] = time.monotonic()


def _load_kube_config() -> None:
    """Load in-cluster Kubernetes config with local kubeconfig fallback."""
    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()


def get_apps_v1_client() -> client.AppsV1Api:
    """Initialize a Kubernetes AppsV1Api client."""
    _load_kube_config()
    return client.AppsV1Api()


def get_core_v1_client() -> client.CoreV1Api:
    """Initialize a Kubernetes CoreV1Api client."""
    _load_kube_config()
    return client.CoreV1Api()


def calculate_mttr(starts_at: str | None, ends_at: str | None) -> str | None:
    """Compute human-readable MTTR duration between ISO-8601 timestamps."""
    if not starts_at or not ends_at:
        return None
    try:
        start_dt = datetime.fromisoformat(starts_at)
        end_dt = datetime.fromisoformat(ends_at)
        seconds = max(0, int((end_dt - start_dt).total_seconds()))
    except ValueError:
        return None

    minutes, rem = divmod(seconds, 60)
    if minutes:
        return f"{minutes}m {rem}s"
    return f"{rem}s"


def collect_crash_diagnostics(
    apps_v1: client.AppsV1Api,
    core_v1: client.CoreV1Api | None,
    namespace: str,
    deployment_name: str,
) -> str | None:
    """Best-effort collection of pod termination reason and previous container logs."""
    if core_v1 is None:
        return None
    try:
        deployment = apps_v1.read_namespaced_deployment(
            name=deployment_name,
            namespace=namespace,
        )
        match_labels = (
            getattr(getattr(getattr(deployment, "spec", None), "selector", None), "match_labels", None)
            or {"app.kubernetes.io/name": deployment_name}
        )
        label_selector = ",".join(f"{k}={v}" for k, v in sorted(match_labels.items()))
        pod_list = core_v1.list_namespaced_pod(
            namespace=namespace,
            label_selector=label_selector,
        )
        pods = getattr(pod_list, "items", []) or []
        if not pods:
            return None

        target_pod = pods[0]
        pod_name = target_pod.metadata.name
        reasons: list[str] = []
        for cs in getattr(target_pod.status, "container_statuses", None) or []:
            terminated = getattr(getattr(cs, "last_state", None), "terminated", None)
            waiting = getattr(getattr(cs, "state", None), "waiting", None)
            if terminated and terminated.reason:
                reasons.append(f"{cs.name}={terminated.reason} (exit {terminated.exit_code})")
            elif waiting and waiting.reason:
                reasons.append(f"{cs.name}={waiting.reason}")

        log_tail = ""
        try:
            raw_logs = core_v1.read_namespaced_pod_log(
                name=pod_name,
                namespace=namespace,
                previous=True,
                tail_lines=10,
            )
            log_tail = (raw_logs or "").strip()
        except ApiException:
            log_tail = ""

        parts = [f"Pod: {pod_name}"]
        if reasons:
            parts.append("Reason: " + ", ".join(reasons))
        if log_tail:
            snippet = " | ".join(line.strip() for line in log_tail.splitlines()[-5:] if line.strip())
            parts.append(f"LastLogs: {snippet[:300]}")
        return "; ".join(parts)
    except (ApiException, AttributeError, TypeError, ValueError) as exc:
        logger.debug("Unable to collect crash diagnostics for %s/%s: %s", namespace, deployment_name, exc)
        return None


def scale_up_deployment(
    apps_v1: client.AppsV1Api,
    namespace: str,
    deployment_name: str,
    max_replicas: int = MAX_REPLICAS,
) -> dict[str, Any]:
    """Scale a Deployment up by 1 replica, capped at max_replicas."""
    deployment = apps_v1.read_namespaced_deployment(
        name=deployment_name,
        namespace=namespace,
    )
    current_replicas = deployment.spec.replicas if deployment.spec.replicas is not None else 1

    if current_replicas >= max_replicas:
        return {
            "action": "scale_skipped_at_limit",
            "namespace": namespace,
            "deployment": deployment_name,
            "previous_replicas": current_replicas,
            "new_replicas": current_replicas,
            "detail": f"Deployment already at max replica cap ({max_replicas}).",
        }

    target_replicas = min(current_replicas + 1, max_replicas)
    apps_v1.patch_namespaced_deployment(
        name=deployment_name,
        namespace=namespace,
        body={"spec": {"replicas": target_replicas}},
    )
    return {
        "action": "scaled_up",
        "namespace": namespace,
        "deployment": deployment_name,
        "previous_replicas": current_replicas,
        "new_replicas": target_replicas,
        "detail": f"Scaled {namespace}/{deployment_name} from {current_replicas} to {target_replicas} replicas.",
    }


def rolling_restart_deployment(
    apps_v1: client.AppsV1Api,
    core_v1: client.CoreV1Api | None,
    namespace: str,
    deployment_name: str,
) -> dict[str, Any]:
    """Capture diagnostics and trigger a rolling restart of a Deployment."""
    diagnostics = collect_crash_diagnostics(apps_v1, core_v1, namespace, deployment_name)
    restarted_at = datetime.now(UTC).isoformat()
    patch_body = {
        "spec": {
            "template": {
                "metadata": {
                    "annotations": {
                        "kubectl.kubernetes.io/restartedAt": restarted_at,
                    }
                }
            }
        }
    }
    apps_v1.patch_namespaced_deployment(
        name=deployment_name,
        namespace=namespace,
        body=patch_body,
    )
    result: dict[str, Any] = {
        "action": "rolling_restart",
        "namespace": namespace,
        "deployment": deployment_name,
        "restarted_at": restarted_at,
        "detail": f"Triggered rolling restart for {namespace}/{deployment_name}.",
    }
    if diagnostics:
        result["diagnostics"] = diagnostics
    return result


def format_incident_report(
    alert: AlertItem,
    remediation: dict[str, Any],
) -> str:
    """Format a structured SRE incident & remediation summary."""
    alertname = alert.labels.get("alertname", "UnknownAlert")
    namespace = alert.labels.get("namespace", "unknown")
    deployment = alert.labels.get("deployment", "unknown")
    severity = alert.labels.get("severity", "warning")
    summary = alert.annotations.get("summary") or alert.annotations.get("description") or "No summary provided"

    lines = [
        "SRE Auto-Remediation Report",
        f"Alert: {alertname} ({alert.status.upper()})",
        f"Severity: {severity}",
        f"Target: {namespace}/{deployment}",
        f"Summary: {summary}",
        f"Action: {remediation.get('action')}",
        f"Outcome: {remediation.get('detail')}",
    ]
    if remediation.get("diagnostics"):
        lines.append(f"Diagnostics: {remediation['diagnostics']}")
    if remediation.get("mttr"):
        lines.append(f"MTTR: {remediation['mttr']}")
    return "\n".join(lines)


async def send_telegram_notification(message: str) -> bool:
    """Send report to Telegram Bot API, or log cleanly to console if unconfigured."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()

    if not token or not chat_id:
        logger.info("Telegram credentials not configured; logging report to console:\n%s", message)
        TELEGRAM_NOTIFICATIONS.labels(status="console_fallback").inc()
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": message,
    }
    try:
        async with httpx.AsyncClient(timeout=10.0) as client_http:
            response = await client_http.post(url, json=payload)
            response.raise_for_status()
        logger.info("Sent incident report to Telegram chat %s", chat_id)
        TELEGRAM_NOTIFICATIONS.labels(status="sent").inc()
        return True
    except httpx.HTTPError as exc:
        logger.error("Failed to deliver Telegram notification (%s); fallback report:\n%s", exc, message)
        TELEGRAM_NOTIFICATIONS.labels(status="failed").inc()
        return False


def remediate_alert(
    alert: AlertItem,
    apps_v1: client.AppsV1Api | None = None,
    core_v1: client.CoreV1Api | None = None,
    cooldown_seconds: int | None = None,
) -> dict[str, Any]:
    """Evaluate a single Alertmanager alert and perform Kubernetes remediation if firing."""
    alertname = alert.labels.get("alertname", "UnknownAlert")
    namespace = alert.labels.get("namespace")
    deployment = alert.labels.get("deployment")

    if alert.status.lower() == "resolved":
        mttr = calculate_mttr(alert.startsAt, alert.endsAt)
        detail = f"Alert '{alertname}' resolved" + (f" (MTTR: {mttr})." if mttr else ".")
        result: dict[str, Any] = {
            "action": "resolved_no_action",
            "alertname": alertname,
            "detail": detail,
        }
        if mttr:
            result["mttr"] = mttr
        REMEDIATION_ACTIONS.labels(alertname=alertname, action=result["action"], outcome="resolved").inc()
        return result

    if alert.status.lower() != "firing":
        result = {
            "action": "ignored_non_firing",
            "alertname": alertname,
            "detail": f"Alert status is '{alert.status}'; no remediation needed.",
        }
        REMEDIATION_ACTIONS.labels(alertname=alertname, action=result["action"], outcome="ignored").inc()
        return result

    if not namespace or not deployment:
        result = {
            "action": "skipped_missing_labels",
            "alertname": alertname,
            "detail": "Missing required 'namespace' or 'deployment' label on alert.",
        }
        REMEDIATION_ACTIONS.labels(alertname=alertname, action=result["action"], outcome="skipped").inc()
        return result

    remaining = _remaining_cooldown(namespace, deployment, alertname, cooldown_seconds)
    if remaining > 0:
        result = {
            "action": "skipped_cooldown",
            "alertname": alertname,
            "namespace": namespace,
            "deployment": deployment,
            "cooldown_remaining_seconds": remaining,
            "detail": f"Cooldown active for {namespace}/{deployment} ({remaining}s remaining); skipping duplicate remediation.",
        }
        REMEDIATION_ACTIONS.labels(alertname=alertname, action=result["action"], outcome="skipped").inc()
        return result

    k8s_apps = apps_v1 or get_apps_v1_client()
    k8s_core = core_v1

    start_time = time.perf_counter()
    try:
        if alertname in SCALE_UP_ALERTS:
            result = scale_up_deployment(k8s_apps, namespace, deployment)
            _record_cooldown(namespace, deployment, alertname)
        elif alertname in RESTART_ALERTS:
            result = rolling_restart_deployment(k8s_apps, k8s_core, namespace, deployment)
            _record_cooldown(namespace, deployment, alertname)
        else:
            result = {
                "action": "no_automated_playbook",
                "alertname": alertname,
                "namespace": namespace,
                "deployment": deployment,
                "detail": f"No automated remediation playbook configured for '{alertname}'.",
            }
        outcome = "success" if result["action"] in {"scaled_up", "rolling_restart"} else "noop"
        REMEDIATION_ACTIONS.labels(alertname=alertname, action=result["action"], outcome=outcome).inc()
        return result
    except ApiException as exc:
        logger.exception("Kubernetes API error remediating %s/%s", namespace, deployment)
        REMEDIATION_ACTIONS.labels(
            alertname=alertname,
            action="remediation_failed",
            outcome="remediation_failed",
        ).inc()
        return {
            "action": "remediation_failed",
            "alertname": alertname,
            "namespace": namespace,
            "deployment": deployment,
            "detail": f"Kubernetes API error ({exc.status}): {exc.reason}",
        }
    finally:
        REMEDIATION_DURATION.labels(alertname=alertname).observe(time.perf_counter() - start_time)


app = FastAPI(
    title="Self-Healing Remediation Engine",
    version="0.2.0",
)


@app.get("/health", tags=["probes"])
def health() -> dict[str, str]:
    """Liveness probe endpoint."""
    return {"status": "healthy"}


@app.get("/ready", tags=["probes"])
def ready() -> dict[str, str]:
    """Readiness probe endpoint."""
    return {"status": "ready"}


@app.get("/metrics", tags=["observability"])
def metrics() -> Response:
    """Expose Prometheus metrics for the Remediation Engine."""
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.post("/webhook", tags=["alertmanager"])
async def alertmanager_webhook(payload: AlertmanagerPayload) -> dict[str, Any]:
    """Receive Alertmanager webhooks, run Kubernetes remediation, and notify."""
    results: list[dict[str, Any]] = []
    apps_v1: client.AppsV1Api | None = None
    core_v1: client.CoreV1Api | None = None

    for alert in payload.alerts:
        if alert.status.lower() == "firing" and apps_v1 is None:
            try:
                apps_v1 = get_apps_v1_client()
                core_v1 = get_core_v1_client()
            except (config.ConfigException, OSError, ApiException) as exc:
                logger.error("Unable to initialize Kubernetes client: %s", exc)
                alertname = alert.labels.get("alertname", "UnknownAlert")
                result = {
                    "action": "k8s_client_error",
                    "alertname": alertname,
                    "detail": f"Failed to initialize Kubernetes client: {exc}",
                }
                REMEDIATION_ACTIONS.labels(
                    alertname=alertname,
                    action="k8s_client_error",
                    outcome="remediation_failed",
                ).inc()
                report = format_incident_report(alert, result)
                await send_telegram_notification(report)
                results.append(result)
                continue

        result = remediate_alert(alert, apps_v1=apps_v1, core_v1=core_v1)
        results.append(result)

        if alert.status.lower() in {"firing", "resolved"}:
            report = format_incident_report(alert, result)
            await send_telegram_notification(report)
        else:
            logger.info("Alert %s status '%s'; skipping notification.", alert.labels.get("alertname"), alert.status)

    return {
        "status": "processed",
        "alerts_received": len(payload.alerts),
        "results": results,
    }
