# ADR-001: Cross-Namespace Least-Privilege RBAC Over ClusterRole

## Status
Accepted

## Context
The Remediation Engine runs inside the `self-healing` namespace and needs to scale or trigger rolling restarts on workloads deployed in the `app` namespace. A naive implementation grants a cluster-wide `ClusterRole` / `ClusterRoleBinding`, allowing the remediation service account to mutate deployments across `kube-system`, `monitoring`, and `argocd`.

## Decision
We isolate `remediation-engine` in `self-healing` with a dedicated `ServiceAccount` (`remediation-sa`) and bind a namespaced `Role` (`remediation-app-role`) exclusively inside the `app` namespace using a cross-namespace `RoleBinding` (`remediation-app-rolebinding`).

Granted permissions are strictly limited to:
- `apps/deployments`: `get`, `list`, `watch`, `patch`, `update`
- `core/pods`: `get`, `list`, `watch`, `patch`, `update`
- `core/pods/log`, `core/events`: `get`, `list` (read-only crash diagnostics)

## Consequences
- Compromise of the Remediation Engine cannot affect control-plane namespaces (`kube-system`, `argocd`, `monitoring`).
- Supporting additional workload namespaces in the future requires explicit per-namespace `RoleBinding` grants rather than inheriting cluster-admin-like blast radius.
