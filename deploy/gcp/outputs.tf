output "project_id" {
  description = "Project the VM is in."
  value       = var.project_id
}

output "instance_name" {
  description = "Name of the VM."
  value       = google_compute_instance.vm.name
}

output "instance_id" {
  description = "Changes when the VM is replaced."
  value       = google_compute_instance.vm.instance_id
}

output "zone" {
  description = "Zone of the VM."
  value       = google_compute_instance.vm.zone
}

output "secret_name" {
  description = "Secret Manager secret that holds the .env file."
  value       = google_secret_manager_secret.env.secret_id
}

output "bucket_name" {
  description = "Bucket the VM takes the release from."
  value       = google_storage_bucket.release.name
}

output "tunnel_command" {
  description = "Opens the dashboard and the Temporal UI on localhost; `make tunnel` does the same."
  value = join(" ", [
    "gcloud compute ssh ${google_compute_instance.vm.name}",
    "--project=${var.project_id} --zone=${var.zone} --tunnel-through-iap -- -N",
    "-L 127.0.0.1:${var.dashboard_port}:127.0.0.1:${var.dashboard_port}",
    "-L 127.0.0.1:${var.temporal_ui_port}:127.0.0.1:${var.temporal_ui_port}",
  ])
}
