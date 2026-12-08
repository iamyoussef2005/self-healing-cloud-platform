# Self-Healing Cloud Platform — Complete Project Guide

Welcome! This guide explains how the **Self-Healing Cloud Platform** works from top to bottom—what problem it solves, how every component fits together, what each folder in the repository does, and how to run it yourself.

---

## 1. What Is This Project? (The Big Picture)

In production cloud environments, services occasionally suffer memory spikes, sudden bursts of `HTTP 500` errors, or crashing containers (`CrashLoopBackOff`). Normally, a monitoring system pages an on-call engineer, who wakes up, checks dashboards, inspects logs, and manually scales or restarts the service.

This project automates that entire incident-response loop inside Kubernetes:

1. **Observe**: A web service exposes real-time health, HTTP, and memory metrics to **Prometheus**.
2. **Detect & Route**: When metrics cross critical thresholds, **Alertmanager** fires a webhook to a custom **Remediation Engine**.
3. **Self-Heal**: The **Remediation Engine** talks to the Kubernetes API using strictly scoped permissions (**Least-Privilege RBAC**) to either **scale up** the deployment or capture crash logs and perform a **rolling restart**.
4. **Prevent Mistakes**: Guardrails (`MAX_REPLICAS=5`, `COOLDOWN_SECONDS=120`) prevent runaway scaling or restart loops.
5. **Report**: Structured incident summaries—and **Mean Time To Recovery (MTTR)** reports when the alert resolves—are sent to **Telegram** (or cleanly logged to stdout if Telegram isn't configured).
6. **Stay Declarative (GitOps)**: **Terraform** builds the cluster and platform tools, **GitHub Actions** tests, scans, signs, and pushes container images, and **ArgoCD** keeps the cluster synced with Git.

---

## 2. End-to-End Architecture & Life of an Incident

```mermaid
flowchart LR
    Dev["Developer Push / PR"] -->|"Triggers CI/CD"| CI["GitHub Actions\n(Ruff, pytest, Terraform, kubeconform, Trivy)"]
    CI -->|"Build, Push & Cosign Sign"| GHCR["GitHub Container Registry (ghcr.io)"]
    CI -->|"Bump Image Tags"| Git["GitHub Repository (main)"]
    Git -->|"Auto-Sync & Self-Heal"| Argo["ArgoCD\n(argocd namespace)"]
    Argo -->|"Syncs Helm, Kustomize & Alerts"| App["demo-app Frontend & Backend\n(app namespace)"]
    App -->|"Scraped every 15s (/metrics)"| Prom["Prometheus & Grafana\n(monitoring namespace)"]
    Engine -->|"Scraped every 15s (/metrics)"| Prom
    Prom -->|"Evaluates PrometheusRule (30s)"| AM["Alertmanager\n(monitoring namespace)"]
    AM -->|"POST /webhook (firing + resolved)"| Engine["Remediation Engine\n(self-healing namespace)"]
    Engine -->|"Scale / Restart + Crash Logs"| K8s["Kubernetes API Server"]
    K8s -->|"Updates Pods"| App
    Engine -->|"Incident + MTTR Report"| TG["Telegram Bot API\n(or Console Fallback)"]
```

### Step-by-Step: What Happens During a Memory Spike?
1. You (or `./scripts/simulate-incident.sh`) call `POST /chaos/memory?mb=512` on the backend.
2. The backend updates its custom Prometheus gauge `app_simulated_memory_mb` to `512`.
3. Prometheus scrapes `demo-app-backend:8000/metrics` every `15s`.
4. The `HighSimulatedMemory` rule (`app_simulated_memory_mb{namespace="app"} > 400` for `30s`) transitions to **Firing**.
5. Alertmanager waits `10s` (`groupWait`) to group related alerts, then sends a JSON webhook to `http://remediation-engine.self-healing.svc.cluster.local:8000/webhook`.
6. The Remediation Engine checks that the alert is `firing`, checks its `120s` per-target cooldown cache, reads `demo-app-backend`'s current replicas (e.g., `2`), and patches `spec.replicas` to `3` (capped at `MAX_REPLICAS=5`).
7. The Remediation Engine dispatches a structured incident report to Telegram/logs and increments its own `remediation_actions_total` metric (visible on the Grafana dashboard).
8. Once memory is reset (`POST /chaos/reset`), Alertmanager sends a `resolved` webhook (`sendResolved: true`). The Remediation Engine computes the incident's **MTTR** (`endsAt - startsAt`) and sends a recovery summary.

*(Total target detection-to-remediation time: **~55–70 seconds**.)*

---

## 3. Repository Tour (Folder by Folder)

### `app/` — The Target Demo Application
* **`app/backend/main.py`**: A Python **FastAPI** service listening on port `8000`.
  * `/health` & `/ready`: Kubernetes liveness and readiness probes.
  * `/api/items`: Returns sample platform service telemetry items.
  * `/metrics`: Exposes HTTP request counts/latencies via `prometheus-fastapi-instrumentator` plus the custom `app_simulated_memory_mb` gauge.
  * `/chaos/memory`, `/chaos/reset`, `/chaos/error`: Safe endpoints to trigger memory spikes or `HTTP 500` error bursts on demand.
* **`app/backend/tests/test_main.py`**: 6 unit tests verifying probes, items, chaos memory/reset, 500 errors, and Prometheus instrumentation.
* **`app/frontend/`**: A static dark-theme SRE dashboard (`index.html`) served by unprivileged **Nginx** on port `8080`.
  * `entrypoint.sh` + `nginx.conf`: Uses `envsubst` at startup to template `BACKEND_HOST` and `BACKEND_PORT` into `/tmp/default.conf`, allowing the exact same Docker image to work in Docker Compose (`backend:8000`) and Kubernetes (`demo-app-backend:8000`) even with a read-only root filesystem.

### `remediation-engine/` — The Auto-Healing Brain
* **`remediation-engine/main.py`**: A FastAPI service running in the `self-healing` namespace on port `8000`.
  * **Playbooks**:
    * `HighMemoryUsage`, `HighSimulatedMemory`, `HighErrorRate` → Scales up the target Deployment by `+1` replica (never exceeding `MAX_REPLICAS`, default `5`).
    * `PodCrashLooping` → Queries `CoreV1Api` for matching pods, extracts the last termination reason/exit code (e.g., `OOMKilled`, exit `137`) and last lines of previous container logs (`previous=True`), then triggers a rolling restart via the `kubectl.kubernetes.io/restartedAt` annotation.
  * **Guardrails**: An in-memory thread-safe cooldown cache (`COOLDOWN_SECONDS=120`) prevents Alertmanager `repeatInterval` reminders from repeatedly scaling up the same incident.
  * **MTTR Reporting**: Handles `resolved` webhooks by computing incident duration (`endsAt - startsAt`).
  * **Self-Observability**: Exposes `/metrics` (`remediation_actions_total`, `remediation_duration_seconds`, `telegram_notifications_total`).
* **`remediation-engine/tests/test_remediation.py`**: 8 unit tests mocking the Kubernetes API to verify scale-up, max-replica cap, cooldown suppression, crash-loop diagnostics, MTTR calculation, API error handling, and missing-label guardrails.
* **`remediation-engine/k8s/`**: Kubernetes manifests managed via `kustomization.yaml`:
  * `serviceaccount.yaml`: Dedicated `remediation-sa` in `self-healing`.
  * `rbac.yaml`: Cross-namespace **Least-Privilege RBAC**—a namespaced `Role` + `RoleBinding` scoped *only* to the `app` namespace (never a cluster-wide `ClusterRole`). Grants mutation on `deployments`/`pods` and read-only access on `pods/log` and `events`.
  * `deployment.yaml`: Hardened pod (`runAsNonRoot: true`, UID/GID `10001`, `readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false`, `capabilities.drop: ["ALL"]`, `RuntimeDefault` seccomp).
  * `networkpolicy.yaml`: Allows ingress on port `8000` only from `monitoring` (Prometheus/Alertmanager) and restricts egress to DNS, K8s API (`6443`), and HTTPS (`443` for Telegram).
  * `secret.yaml`: Optional `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` (if blank, reports fall back cleanly to console logs).

### `terraform/` — Infrastructure as Code
Provisions the entire local Kubernetes platform from scratch:
* **`modules/kind-cluster/`**: Creates a 3-node Kind cluster (`self-healing-cluster`, Kubernetes `v1.31.2`) with 1 control-plane node (`ingress-ready=true`, host ports `80`/`443` mapped) and 2 worker nodes. Supports `enable_cilium=true` to disable default `kindnet` and install Cilium CNI for `NetworkPolicy` enforcement.
* **`modules/namespaces/`**: Creates `app`, `monitoring`, `argocd`, and `self-healing`.
* **`modules/ingress/`**: Installs `ingress-nginx` scheduled onto the `ingress-ready` control-plane node.
* **`modules/cilium/`**: Optional Cilium CNI Helm installation when `enable_cilium = true`.
* **`modules/monitoring/`**: Installs `kube-prometheus-stack` (Prometheus, Alertmanager, Grafana), configures cross-namespace `AlertmanagerConfig` discovery, and loads the custom Grafana dashboard `ConfigMap`.
* **`modules/argocd/`**: Installs ArgoCD (`--insecure` for local access).

### `charts/demo-app/` — Application Helm Chart
* Parameterized Helm v3 chart deploying `demo-app-backend`, `demo-app-frontend`, `Service`s, `Ingress` (`demo-app.local`), optional `HorizontalPodAutoscaler`, and `NetworkPolicy` isolation.
* All pods run as non-root UID/GID `10001` with `readOnlyRootFilesystem: true`, dropped capabilities, and `automountServiceAccountToken: false`.
* `backend.autoscaling.enabled` defaults to `false` so the Remediation Engine cleanly owns replica scaling without an HPA reverting scale-ups.

### `gitops/` — ArgoCD Declarative Delivery
* **`app-project.yaml`**: Restricts deployments to `app`, `self-healing`, and `monitoring` namespaces.
* **`demo-app-application.yaml`**: Syncs `charts/demo-app` with `prune: true`, `selfHeal: true`, and `RespectIgnoreDifferences=true` ignoring `/spec/replicas` on `Deployment`s so ArgoCD doesn't revert Remediation Engine scale-ups back to `values.yaml`'s initial count.
* **`remediation-engine-application.yaml`**: Syncs `remediation-engine/k8s/` into `self-healing`.
* **`monitoring-config-application.yaml`**: Syncs top-level `monitoring-config/` manifests into `app` / `self-healing`.

### `monitoring-config/` — Observability & Alerting Rules
* **`servicemonitor.yaml`** & **`remediation-servicemonitor.yaml`**: Tell Prometheus to scrape `/metrics` every `15s` from `demo-app-backend` and `remediation-engine`.
* **`prometheus-rule.yaml`**: Defines `HighSimulatedMemory`, `HighErrorRate`, `PodCrashLooping`, and `RemediationFailuresHigh`.
* **`alertmanager-config.yaml`**: Routes `critical` alerts in the `app` namespace to `remediation-engine` with `sendResolved: true`.
* **`dashboards/self-healing-dashboard.json`**: Pre-built Grafana dashboard showing simulated memory vs. threshold, 5xx error rate, RPS, desired vs. available replicas, remediation action counts, and p95 remediation latency.

### `.github/workflows/ci-cd.yml` — Automated Pipeline
Runs on every Pull Request and push to `main`:
1. **`test`**: `ruff check` (Python lint), `pytest` (backend + remediation-engine), `terraform fmt -check` + `terraform validate`, `helm lint`, `kubeconform` schema validation on rendered Helm & Kustomize manifests, and `trivy config` IaC/K8s misconfiguration scanning.
2. **`security-scan`**: Builds all 3 Docker images and fails on unfixed `CRITICAL` or `HIGH` CVEs using Trivy.
3. **`build-and-push`** *(main branch only)*: Pushes tagged images to `ghcr.io` and signs them using keyless **Cosign** OIDC.
4. **`gitops-update`** *(main branch only)*: Updates image tags in `charts/demo-app/values.yaml` and `remediation-engine/k8s/kustomization.yaml` and commits back to `main` (`[skip ci]`) so ArgoCD deploys the new release automatically.

### `scripts/`, `Makefile`, & `docs/adr/`
* **`scripts/simulate-incident.sh`**: Supports `--scenario memory|error|crashloop|all` to test auto-scaling, 5xx bursts, and crash-loop restarts against a live Kind cluster.
* **`Makefile`**: Shortcuts for `infra-up`, `infra-down`, `build-local`, `load-kind`, `deploy-local`, `gitops-apply`, `demo`, `test`, `lint`, and `status`.
* **`docs/adr/`**: Architecture Decision Records explaining *why* cross-namespace RBAC was chosen over `ClusterRole` (ADR-001), webhook engine vs. custom operator (ADR-002), and MTTR budgeting + scaling ownership (ADR-003).

---

## 4. How to Run It

### Option A: Quick Local Preview (Docker Compose)
```bash
docker compose up --build
```
* Dashboard UI: `http://localhost:8080`
* Backend API / Metrics: `http://localhost:8000/api/items` and `http://localhost:8000/metrics`

### Option B: Full Kubernetes + Prometheus + ArgoCD + Auto-Healing (Kind)
Requires Docker, `terraform`, `kind`, `kubectl`, `helm`, and `make`:

```bash
# 1. Provision Kind cluster, ingress-nginx, kube-prometheus-stack, Grafana, and ArgoCD
make infra-up

# 2. Build local images, load them into Kind, and deploy everything locally
make build-local
make load-kind
make deploy-local

# 3. Open Grafana in another terminal (user: admin / pass from helm secret)
kubectl -n monitoring port-forward svc/kube-prometheus-stack-grafana 3000:80

# 4. Run chaos verification and watch Kubernetes auto-heal
./scripts/simulate-incident.sh --scenario memory
```

### Option C: Run Automated Python Tests & Linting
```bash
make test
make lint
```
