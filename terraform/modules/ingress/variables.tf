variable "namespace" {
  description = "Kubernetes namespace for ingress-nginx."
  type        = string
  default     = "ingress-nginx"
}

variable "chart_version" {
  description = "Helm chart version for ingress-nginx."
  type        = string
}
