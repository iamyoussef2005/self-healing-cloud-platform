resource "helm_release" "kube_prometheus_stack" {
  name             = "kube-prometheus-stack"
  repository       = "https://prometheus-community.github.io/helm-charts"
  chart            = "kube-prometheus-stack"
  version          = var.chart_version
  namespace        = var.namespace
  create_namespace = false
  wait             = true
  timeout          = 600

  values = [
    yamlencode({
      alertmanager = {
        enabled = true
        alertmanagerSpec = {
          alertmanagerConfigSelector          = {}
          alertmanagerConfigNamespaceSelector = {}
          alertmanagerConfigMatcherStrategy = {
            type = "None"
          }
        }
      }
      prometheus = {
        prometheusSpec = {
          serviceMonitorSelectorNilUsesHelmValues = false
          podMonitorSelectorNilUsesHelmValues     = false
          ruleSelectorNilUsesHelmValues           = false
        }
      }
      grafana = {
        enabled = true
        sidecar = {
          dashboards = {
            enabled         = true
            label           = "grafana_dashboard"
            labelValue      = "1"
            searchNamespace = "ALL"
          }
        }
      }
    })
  ]
}

resource "kubernetes_config_map" "self_healing_dashboard" {
  metadata {
    name      = "self-healing-platform-dashboard"
    namespace = var.namespace

    labels = {
      grafana_dashboard              = "1"
      "app.kubernetes.io/part-of"    = "self-healing-cloud-platform"
      "app.kubernetes.io/managed-by" = "terraform"
    }
  }

  data = {
    "self-healing-dashboard.json" = file("${path.module}/../../../monitoring-config/dashboards/self-healing-dashboard.json")
  }

  depends_on = [helm_release.kube_prometheus_stack]
}
