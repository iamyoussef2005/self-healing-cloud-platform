from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from kubernetes.client.rest import ApiException

from main import app, clear_cooldown_cache


@pytest.fixture(autouse=True)
def reset_cooldowns():
    clear_cooldown_cache()
    yield
    clear_cooldown_cache()


def _make_deployment(replicas: int, match_labels: dict[str, str] | None = None):
    return SimpleNamespace(
        spec=SimpleNamespace(
            replicas=replicas,
            selector=SimpleNamespace(match_labels=match_labels or {"app.kubernetes.io/name": "demo-app-backend"}),
        )
    )


def _make_pod(name: str, reason: str = "OOMKilled", exit_code: int = 137):
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name),
        status=SimpleNamespace(
            container_statuses=[
                SimpleNamespace(
                    name="backend",
                    last_state=SimpleNamespace(
                        terminated=SimpleNamespace(reason=reason, exit_code=exit_code)
                    ),
                    state=SimpleNamespace(waiting=None),
                )
            ]
        ),
    )


def test_health_ready_and_metrics():
    with TestClient(app) as client:
        assert client.get("/health").json() == {"status": "healthy"}
        assert client.get("/ready").json() == {"status": "ready"}
        metrics_resp = client.get("/metrics")
        assert metrics_resp.status_code == 200
        assert "remediation_actions_total" in metrics_resp.text


def test_webhook_scales_up_on_high_memory(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)

    mock_apps_v1 = MagicMock()
    mock_apps_v1.read_namespaced_deployment.return_value = _make_deployment(2)
    mock_core_v1 = MagicMock()

    payload = {
        "status": "firing",
        "alerts": [
            {
                "status": "firing",
                "labels": {
                    "alertname": "HighSimulatedMemory",
                    "namespace": "app",
                    "deployment": "demo-app-backend",
                    "severity": "critical",
                },
                "annotations": {"summary": "Simulated memory exceeded threshold"},
            }
        ],
    }

    with (
        patch("main.get_apps_v1_client", return_value=mock_apps_v1),
        patch("main.get_core_v1_client", return_value=mock_core_v1),
        TestClient(app) as client,
    ):
        resp = client.post("/webhook", json=payload)

    assert resp.status_code == 200
    result = resp.json()["results"][0]
    assert result["action"] == "scaled_up"
    assert result["previous_replicas"] == 2
    assert result["new_replicas"] == 3
    mock_apps_v1.patch_namespaced_deployment.assert_called_once_with(
        name="demo-app-backend",
        namespace="app",
        body={"spec": {"replicas": 3}},
    )


def test_webhook_cooldown_prevents_duplicate_scaling(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)

    mock_apps_v1 = MagicMock()
    mock_apps_v1.read_namespaced_deployment.return_value = _make_deployment(2)
    mock_core_v1 = MagicMock()

    payload = {
        "status": "firing",
        "alerts": [
            {
                "status": "firing",
                "labels": {
                    "alertname": "HighSimulatedMemory",
                    "namespace": "app",
                    "deployment": "demo-app-backend",
                },
            }
        ],
    }

    with (
        patch("main.get_apps_v1_client", return_value=mock_apps_v1),
        patch("main.get_core_v1_client", return_value=mock_core_v1),
        TestClient(app) as client,
    ):
        first = client.post("/webhook", json=payload)
        second = client.post("/webhook", json=payload)

    assert first.json()["results"][0]["action"] == "scaled_up"
    assert second.json()["results"][0]["action"] == "skipped_cooldown"
    mock_apps_v1.patch_namespaced_deployment.assert_called_once()


def test_webhook_respects_max_replica_limit(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)

    mock_apps_v1 = MagicMock()
    mock_apps_v1.read_namespaced_deployment.return_value = _make_deployment(5)
    mock_core_v1 = MagicMock()

    payload = {
        "status": "firing",
        "alerts": [
            {
                "status": "firing",
                "labels": {
                    "alertname": "HighErrorRate",
                    "namespace": "app",
                    "deployment": "demo-app-backend",
                },
            }
        ],
    }

    with (
        patch("main.get_apps_v1_client", return_value=mock_apps_v1),
        patch("main.get_core_v1_client", return_value=mock_core_v1),
        TestClient(app) as client,
    ):
        resp = client.post("/webhook", json=payload)

    assert resp.status_code == 200
    result = resp.json()["results"][0]
    assert result["action"] == "scale_skipped_at_limit"
    assert result["new_replicas"] == 5
    mock_apps_v1.patch_namespaced_deployment.assert_not_called()


def test_webhook_restarts_on_crashloop_with_diagnostics(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)

    mock_apps_v1 = MagicMock()
    mock_apps_v1.read_namespaced_deployment.return_value = _make_deployment(2)
    mock_core_v1 = MagicMock()
    mock_core_v1.list_namespaced_pod.return_value = SimpleNamespace(
        items=[_make_pod("demo-app-backend-abc12-xyz99")]
    )
    mock_core_v1.read_namespaced_pod_log.return_value = "MemoryError: cannot allocate memory"

    payload = {
        "status": "firing",
        "alerts": [
            {
                "status": "firing",
                "labels": {
                    "alertname": "PodCrashLooping",
                    "namespace": "app",
                    "deployment": "demo-app-backend",
                },
            }
        ],
    }

    with (
        patch("main.get_apps_v1_client", return_value=mock_apps_v1),
        patch("main.get_core_v1_client", return_value=mock_core_v1),
        TestClient(app) as client,
    ):
        resp = client.post("/webhook", json=payload)

    assert resp.status_code == 200
    result = resp.json()["results"][0]
    assert result["action"] == "rolling_restart"
    assert "OOMKilled" in result["diagnostics"]
    assert "MemoryError" in result["diagnostics"]
    mock_apps_v1.patch_namespaced_deployment.assert_called_once()


def test_webhook_resolved_alert_computes_mttr(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)

    payload = {
        "status": "resolved",
        "alerts": [
            {
                "status": "resolved",
                "labels": {
                    "alertname": "HighSimulatedMemory",
                    "namespace": "app",
                    "deployment": "demo-app-backend",
                },
                "startsAt": "2026-12-08T10:00:00Z",
                "endsAt": "2026-12-08T10:01:25Z",
            }
        ],
    }

    with TestClient(app) as client:
        resp = client.post("/webhook", json=payload)

    assert resp.status_code == 200
    result = resp.json()["results"][0]
    assert result["action"] == "resolved_no_action"
    assert result["mttr"] == "1m 25s"


def test_webhook_handles_k8s_api_exception(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)

    mock_apps_v1 = MagicMock()
    mock_apps_v1.read_namespaced_deployment.side_effect = ApiException(status=404, reason="Not Found")
    mock_core_v1 = MagicMock()

    payload = {
        "status": "firing",
        "alerts": [
            {
                "status": "firing",
                "labels": {
                    "alertname": "HighSimulatedMemory",
                    "namespace": "app",
                    "deployment": "missing-deploy",
                },
            }
        ],
    }

    with (
        patch("main.get_apps_v1_client", return_value=mock_apps_v1),
        patch("main.get_core_v1_client", return_value=mock_core_v1),
        TestClient(app) as client,
    ):
        resp = client.post("/webhook", json=payload)

    assert resp.status_code == 200
    result = resp.json()["results"][0]
    assert result["action"] == "remediation_failed"
    assert "404" in result["detail"]


def test_webhook_skips_missing_labels(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)

    payload = {
        "status": "firing",
        "alerts": [
            {
                "status": "firing",
                "labels": {"alertname": "HighSimulatedMemory"},
            }
        ],
    }

    with (
        patch("main.get_apps_v1_client", return_value=MagicMock()),
        patch("main.get_core_v1_client", return_value=MagicMock()),
        TestClient(app) as client,
    ):
        resp = client.post("/webhook", json=payload)

    assert resp.status_code == 200
    assert resp.json()["results"][0]["action"] == "skipped_missing_labels"
