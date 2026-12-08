# ADR-002: Alertmanager Webhook Engine Over Custom Kubernetes Operator

## Status
Accepted

## Context
Automated Kubernetes remediation can be implemented either as a controller-runtime/Kopf Kubernetes Operator watching CRDs and Pod events directly, or as a stateless HTTP webhook receiver triggered by Prometheus + Alertmanager.

## Decision
We implemented a FastAPI webhook-driven Remediation Engine (`remediation-engine`) triggered by Prometheus `PrometheusRule` alerts routed through `AlertmanagerConfig`.

## Rationale
- **Decoupled detection and action**: Alert thresholds, `for` stabilization windows, grouping (`groupWait`, `groupInterval`), and deduplication (`repeatInterval`) remain declarative in Prometheus/Alertmanager YAML rather than hardcoded in controller loops.
- **Guardrailed blast radius**: An in-memory cooldown cache (`COOLDOWN_SECONDS=120`) and `MAX_REPLICAS=5` cap prevent runaway scaling from repeated alerts, while `sendResolved: true` enables MTTR calculation on recovery.
- **Fast iteration & testability**: Pure Python FastAPI handlers with mocked `AppsV1Api`/`CoreV1Api` clients allow deterministic unit testing in CI without requiring a live Kubernetes control plane.

## Consequences
- Remediation depends on Prometheus scrape + Alertmanager webhook availability (mitigated via `RemediationFailuresHigh` alerting).
- Cooldown state is currently process-local to the single `remediation-engine` replica; scaling `remediation-engine` to >1 active replica would require externalizing cooldown state (e.g., Redis or a Kubernetes `Lease`/annotation).
