resource "helm_release" "cilium" {
  name             = "cilium"
  repository       = "https://helm.cilium.io/"
  chart            = "cilium"
  version          = var.chart_version
  namespace        = "kube-system"
  create_namespace = false
  wait             = true
  timeout          = 600

  values = [
    yamlencode({
      image = {
        pullPolicy = "IfNotPresent"
      }
      ipam = {
        mode = "kubernetes"
      }
      operator = {
        replicas = 1
      }
    })
  ]
}
