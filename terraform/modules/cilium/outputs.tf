output "release_name" {
  description = "Helm release name for Cilium."
  value       = helm_release.cilium.name
}
