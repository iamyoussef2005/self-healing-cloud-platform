# Self-Healing Cloud Platform

An end-to-end DevOps / SRE portfolio project demonstrating **GitOps continuous delivery**, **Prometheus & Grafana observability**, **supply-chain security**, and **automated Kubernetes incident remediation** with **Least-Privilege Cross-Namespace RBAC**, **cooldown guardrails**, **crash-loop diagnostics**, and **MTTR incident reporting**.

When an application pod experiences a simulated memory spike (`app_simulated_memory_mb > 400`), elevated HTTP 5xx error rates (`> 5%`), or container crash loops, Prometheus and Alertmanager route the critical alert to a custom FastAPI **Remediation Engine** that scales or restarts the affected Deployment via the Kubernetes API, enriches crash alerts with previous pod logs, prevents flapping via per-target cooldowns, and dispatches structured firing + resolved (MTTR) reports.

---

## Architecture

```mermaid
flowchart LR
    GitHub["GitHub Repository (main)"] -->|"PR / Push triggers CI/CD"| Actions["GitHub Actions (Ruff, pytest, Terraform, kubeconform, Trivy)"]
    Actions -->|"Push & Cosign Sign"| GHCR["GitHub Container Registry (ghcr.io)"]
    Actions -->|"Update Helm & Kustomize tags"| GitHub
    GitHub -->|"Auto-Sync & Self-Heal"| ArgoCD["ArgoCD (argocd namespace)"]
    ArgoCD -->|"Sync Chart, Engine & Monitoring"| App["demo-app Frontend & Backend (app namespace)"]
    App -->|"Expose /metrics"| Prom["Prometheus & Grafana (monitoring namespace)"]
    Engine -->|"Expose /metrics"| Prom
    Prom -->|"Evaluate PrometheusRule"| AM["Alertmanager (monitoring namespace)"]
    AM -->|"POST /webhook (critical + resolved)"| Engine["Remediation Engine (self-healing namespace)"]
    Engine -->|"Scale / Restart + Crash Logs (Least-Privilege RBAC)"| K8sAPI["Kubernetes API Server"]
    K8sAPI -->|"Reconcile Pods"| App
    Engine -->|"Firing + Resolved MTTR Report"| Telegram["Telegram Bot API (or Console Fallback)"]
```

---

## Tech Stack & Components

| Layer | Technology | Location |
| :--- | :--- | :--- |
| **Application** | FastAPI (`prometheus-fastapi-instrumentator`), Nginx (unprivileged, env-templated proxy), Docker multi-stage | [`app/backend/`](app/backend/), [`app/frontend/`](app/frontend/) |
| **Local Development** | Docker Compose | [`docker-compose.yml`](docker-compose.yml) |
| **Infrastructure as Code** | Terraform (`kind`, `kubernetes`, `helm` providers: Kind, `ingress-nginx`, optional Cilium CNI, `kube-prometheus-stack`, ArgoCD) | [`terraform/`](terraform/) |
| **Kubernetes Packaging** | Parameterized Helm v3 chart (hardened `securityContext`, `NetworkPolicy`, `Ingress`, optional HPA) | [`charts/demo-app/`](charts/demo-app/) |
| **GitOps Delivery** | ArgoCD `AppProject` & `Application`s (`demo-app`, `remediation-engine`, `monitoring-config`) | [`gitops/`](gitops/) |
| **Observability & Alerting** | `kube-prometheus-stack`, `ServiceMonitor`s, `PrometheusRule`, `AlertmanagerConfig`, provisioned Grafana dashboard | [`monitoring-config/`](monitoring-config/) |
| **Auto-Remediation** | Python FastAPI + `kubernetes` client + `prometheus-client` + cooldowns + crash diagnostics + Telegram API | [`remediation-engine/`](remediation-engine/) |
| **CI/CD & Supply Chain** | GitHub Actions (`ruff`, `pytest`, `terraform validate`, `kubeconform`, `trivy image` + `trivy config`, `cosign`, GitOps bump) | [`.github/workflows/ci-cd.yml`](.github/workflows/ci-cd.yml) |
| **Verification** | Multi-scenario chaos & remediation verification script (`memory`, `error`, `crashloop`, `all`) | [`scripts/simulate-incident.sh`](scripts/simulate-incident.sh) |
| **Engineering Decisions** | Architecture Decision Records (RBAC, webhook vs. operator, MTTR & scaling ownership) | [`docs/adr/`](docs/adr/) |

---

## Quickstart Guide

### Prerequisites

- Docker & Docker Compose
- `terraform` (`>= 1.5.0`), `kind`, `kubectl`, `helm`, `make`

### 1. Run Locally with Docker Compose (Optional)

```bash
docker compose up --build
```

- Dashboard UI: `http://localhost:8080`
- Backend API / Metrics: `http://localhost:8000/api/items` and `http://localhost:8000/metrics`

### 2. Provision the Multi-Node Kubernetes Cluster

Bootstrap the 3-node Kind cluster (`self-healing-cluster`: 1 control-plane with `ingress-ready=true`, 2 workers), namespaces (`app`, `monitoring`, `argocd`, `self-healing`), `ingress-nginx`, `kube-prometheus-stack` (with pre-loaded Grafana dashboard), and `argo-cd`:

```bash
make infra-up
make status
```

To enable Cilium CNI for kernel-level `NetworkPolicy` enforcement on Kind:

```bash
terraform -chdir=terraform apply -var="enable_cilium=true" -auto-approve
```

### 3. Build, Load, and Deploy Locally (or Bootstrap GitOps)

For local offline Kind testing without pushing to GHCR:

```bash
make build-local
make load-kind
make deploy-local
```

Or to bootstrap full ArgoCD GitOps reconciliation (update `repoURL` in [`gitops/`](gitops/) if using a fork):

```bash
make gitops-apply
```

### 4. Access Grafana & Simulate Incidents

Open the provisioned **Self-Healing Cloud Platform** Grafana dashboard:

```bash
kubectl -n monitoring port-forward svc/kube-prometheus-stack-grafana 3000:80
```

Run automated chaos verification scenarios:

```bash
# Memory spike (>400 MB -> scale-up + resolved MTTR report)
./scripts/simulate-incident.sh --scenario memory

# HTTP 5xx error burst (>5% -> scale-up)
./scripts/simulate-incident.sh --scenario error

# PodCrashLooping webhook -> diagnostics capture + rolling restart
./scripts/simulate-incident.sh --scenario crashloop
```

### 5. Run Tests & Tear Down

```bash
make test
make infra-down
```

---

## Key Engineering Decisions

### 1. Strict Least-Privilege RBAC & Pod Security Hardening
- The Remediation Engine runs inside `self-healing` under `remediation-sa`, isolated from `app`.
- Rather than a cluster-wide `ClusterRole`, [`remediation-engine/k8s/rbac.yaml`](remediation-engine/k8s/rbac.yaml) binds a namespaced `Role` exclusively inside `app` (`deployments` and `pods` mutations, plus read-only `pods/log` and `events` for crash-loop root-cause capture).
- Every container (`backend`, `frontend`, `remediation-engine`) runs as UID/GID `10001` with `runAsNonRoot: true`, `readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false`, `capabilities.drop: ["ALL"]`, `RuntimeDefault` seccomp, and `NetworkPolicy` isolation.

### 2. MTTR Latency Budget & Scaling Ownership
- **Detection-to-action budget**: `15s` Prometheus scrape interval + `30s` `PrometheusRule` `for` window + `10s` Alertmanager `groupWait` = **~55–70s** target remediation time without flapping.
- **Guardrailed Remediation Engine**: Enforces `MAX_REPLICAS=5`, a per-target `COOLDOWN_SECONDS=120` deduplication window, `PodCrashLooping` previous-log diagnostics, `/metrics` self-instrumentation, and `resolved` MTTR reporting.
- **GitOps Drift vs. Auto-Scaling**: [`gitops/demo-app-application.yaml`](gitops/demo-app-application.yaml) uses `RespectIgnoreDifferences=true` on `/spec/replicas` so ArgoCD self-heals images and security config without reverting Remediation Engine scale-ups.

### 3. Architecture Decision Records (ADRs)
- [ADR-001: Cross-Namespace Least-Privilege RBAC Over ClusterRole](docs/adr/001-least-privilege-cross-namespace-rbac.md)
- [ADR-002: Alertmanager Webhook Engine Over Custom Kubernetes Operator](docs/adr/002-webhook-remediation-vs-operator.md)
- [ADR-003: MTTR Latency Budget & Scaling Ownership](docs/adr/003-mttr-tuning-and-scaling-ownership.md)

---

## Demo & Screenshots

> Add real captures from your Kind run under `docs/images/` (Grafana dashboard spike/recovery, ArgoCD `Synced / Healthy` view, and Telegram incident + MTTR resolution message) to showcase the live self-healing loop.
