# ADR-003: MTTR Latency Budget & Scaling Ownership (HPA vs. Remediation Engine)

## Status
Accepted

## Context
Two subtle production failure modes arise when combining Prometheus-driven scaling with Kubernetes primitives:
1. **Unbounded detection latency**: Long scrape and evaluation windows delay recovery, while zero-delay rules cause alert flapping on transient spikes.
2. **Split-brain scaling ownership**: Running an HPA alongside a webhook scaler that patches `Deployment.spec.replicas` causes the HPA controller to revert webhook scale-ups whenever real CPU/memory utilization stays below target (e.g., during simulated metric spikes).

## Decision
1. **Explicit MTTR Budget**:
   - Prometheus `ServiceMonitor` scrape interval: `15s`
   - `PrometheusRule` `for` stabilization window: `30s`
   - Alertmanager `groupWait`: `10s`
   - Target detection-to-remediation time: **~55–70 seconds** (plus pod readiness time).
2. **Single Scaling Owner + ArgoCD Drift Exclusion**: `backend.autoscaling.enabled` defaults to `false` in `charts/demo-app/values.yaml` so `remediation-engine` owns `spec.replicas` deterministically without HPA contention. To prevent ArgoCD `selfHeal: true` from reverting remediation scale-ups back to `backend.replicaCount`, `gitops/demo-app-application.yaml` sets `RespectIgnoreDifferences=true` and ignores `/spec/replicas` on `apps/Deployment` while still self-healing images, probes, and security configuration.

## Consequences
- Auto-healing scale-ups persist until an operator or `resolved` workflow restores baseline capacity.
- Teams wishing to combine metric-driven HPA with alert-driven floor scaling should switch `remediation-engine` to patch `HorizontalPodAutoscaler.spec.minReplicas` instead of `Deployment.spec.replicas`.
