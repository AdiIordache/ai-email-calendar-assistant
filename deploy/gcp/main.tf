# One VM that runs the repository's docker-compose.yml. Nothing on it can be reached from the
# internet: people come in over SSH through Identity-Aware Proxy (IAP).

locals {
  name = "email-assistant"
}

resource "google_project_service" "required" {
  for_each = toset([
    "cloudresourcemanager.googleapis.com",
    "compute.googleapis.com",
    "iam.googleapis.com",
    "iap.googleapis.com",
    "logging.googleapis.com",
    "monitoring.googleapis.com",
    "secretmanager.googleapis.com",
    "storage.googleapis.com",
  ])

  service = each.value
  # Something else in the project may use them.
  disable_on_destroy = false
}

# ---------------------------------------------------------------------------- network

resource "google_compute_network" "main" {
  name                    = local.name
  auto_create_subnetworks = false

  depends_on = [google_project_service.required]
}

resource "google_compute_subnetwork" "main" {
  name                     = local.name
  network                  = google_compute_network.main.id
  region                   = var.region
  ip_cidr_range            = "10.10.0.0/24"
  private_ip_google_access = true
}

# The only way in: the fixed address range that Google's IAP connects from. Everything else is
# refused by the network's implied rule.
resource "google_compute_firewall" "iap_ssh" {
  name          = "${local.name}-iap-ssh"
  network       = google_compute_network.main.id
  direction     = "INGRESS"
  source_ranges = ["35.235.240.0/20"]
  target_tags   = [local.name]

  allow {
    protocol = "tcp"
    ports    = ["22"]
  }
}

# ---------------------------------------------------------------------------- identity

resource "google_service_account" "vm" {
  account_id   = local.name
  display_name = "Email assistant VM"

  depends_on = [google_project_service.required]
}

resource "google_project_iam_member" "vm" {
  for_each = toset([
    "roles/logging.logWriter",
    "roles/monitoring.metricWriter",
  ])

  project = var.project_id
  role    = each.value
  member  = google_service_account.vm.member
}

# ---------------------------------------------------------------------------- configuration

# Only the container. deploy.sh uploads the value, so it is never in the Terraform state.
resource "google_secret_manager_secret" "env" {
  secret_id = "${local.name}-env"

  replication {
    auto {}
  }

  depends_on = [google_project_service.required]
}

resource "google_secret_manager_secret_iam_member" "vm" {
  secret_id = google_secret_manager_secret.env.id
  role      = "roles/secretmanager.secretAccessor"
  member    = google_service_account.vm.member
}

# ---------------------------------------------------------------------------- release

resource "google_storage_bucket" "release" {
  name                        = "${var.project_id}-${local.name}-release"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  # It holds copies of commits, nothing that has to survive `make destroy`.
  force_destroy = true

  versioning {
    enabled = true
  }

  # The default keeps deleted objects for 7 days, and bills them, even after `make destroy`.
  soft_delete_policy {
    retention_duration_seconds = 0
  }

  lifecycle_rule {
    condition {
      num_newer_versions = 10
    }
    action {
      type = "Delete"
    }
  }

  depends_on = [google_project_service.required]
}

resource "google_storage_bucket_iam_member" "vm" {
  bucket = google_storage_bucket.release.name
  role   = "roles/storage.objectViewer"
  member = google_service_account.vm.member
}

# ---------------------------------------------------------------------------- the VM

resource "google_compute_instance" "vm" {
  name         = local.name
  machine_type = var.machine_type
  zone         = var.zone
  tags         = [local.name]

  # A new machine type restarts the VM and keeps its disk.
  allow_stopping_for_update = true
  desired_status            = "RUNNING"

  # The database is on this disk, in a Docker volume.
  boot_disk {
    initialize_params {
      image = "debian-cloud/debian-12"
      size  = 20
      type  = "pd-balanced"
    }
  }

  network_interface {
    subnetwork = google_compute_subnetwork.main.id

    # An address for outgoing traffic (images, Gmail, Calendar, the model). Cheaper and simpler
    # than Cloud NAT; the firewall lets nothing in through it.
    access_config {}
  }

  service_account {
    email = google_service_account.vm.email
    # What the VM may do is limited by the roles above.
    scopes = ["cloud-platform"]
  }

  shielded_instance_config {
    enable_secure_boot          = true
    enable_vtpm                 = true
    enable_integrity_monitoring = true
  }

  # Not metadata_startup_script: a change of that one replaces the VM.
  metadata = {
    enable-oslogin         = "TRUE"
    block-project-ssh-keys = "TRUE"
    startup-script         = file("${path.module}/startup.sh")
    assistant-bucket       = google_storage_bucket.release.name
    assistant-secret       = google_secret_manager_secret.env.secret_id
  }

  lifecycle {
    # A newer Debian image is no reason to replace the disk with the database.
    ignore_changes = [boot_disk[0].initialize_params[0].image]
  }

  depends_on = [
    google_project_iam_member.vm,
    google_secret_manager_secret_iam_member.vm,
    google_storage_bucket_iam_member.vm,
  ]
}

# ---------------------------------------------------------------------------- backup

resource "google_compute_resource_policy" "snapshots" {
  name        = "${local.name}-snapshots"
  description = "Snapshots of the VM's disk, the only backup of the database."
  region      = var.region

  snapshot_schedule_policy {
    schedule {
      # Google starts it within an hour of this time (UTC).
      dynamic "daily_schedule" {
        for_each = var.snapshots_per_day == 1 ? [1] : []
        content {
          days_in_cycle = 1
          start_time    = "04:00"
        }
      }
      dynamic "hourly_schedule" {
        for_each = var.snapshots_per_day == 1 ? [] : [24 / var.snapshots_per_day]
        content {
          hours_in_cycle = hourly_schedule.value
          start_time     = "04:00"
        }
      }
    }

    retention_policy {
      max_retention_days = var.snapshot_retention_days
      # The default keeps them for ever once the disk is gone.
      on_source_disk_delete = "APPLY_RETENTION_POLICY"
    }

    snapshot_properties {
      storage_locations = [var.region]
      # Terraform does not know the snapshots; destroy.sh finds them by this label.
      labels = {
        created-by = "email-assistant-schedule"
      }
    }
  }

  depends_on = [google_project_service.required]
}

# Not resource_policies of the VM's boot_disk: adding that to an existing VM would replace it.
resource "google_compute_disk_resource_policy_attachment" "snapshots" {
  name = google_compute_resource_policy.snapshots.name
  # The boot disk has the name of its VM.
  disk = google_compute_instance.vm.name
  zone = var.zone

  lifecycle {
    # A new VM has a new disk under the old name, and a schedule in use cannot be deleted.
    replace_triggered_by = [
      google_compute_instance.vm.instance_id,
      google_compute_resource_policy.snapshots.id,
    ]
  }
}

# ---------------------------------------------------------------------------- monitoring

# Docker's gcplogs driver sends each line as text in jsonPayload.message. The other forms are
# what a logging agent would make of the same line.
resource "google_logging_metric" "polls" {
  name        = "${local.name}-polls-ok"
  description = "Polls of the inbox that ended well (the worker's poll_completed line)."
  filter      = <<-EOT
    resource.type="gce_instance"
    (
      (jsonPayload.event="poll_completed" AND jsonPayload.outcome="ok")
      OR (jsonPayload.message:"\"event\": \"poll_completed\"" AND jsonPayload.message:"\"outcome\": \"ok\"")
      OR (textPayload:"\"event\": \"poll_completed\"" AND textPayload:"\"outcome\": \"ok\"")
    )
  EOT

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
  }

  depends_on = [google_project_service.required]
}

resource "google_monitoring_notification_channel" "email" {
  count = var.alert_email == "" ? 0 : 1

  display_name = "Email assistant alerts"
  type         = "email"
  labels = {
    email_address = var.alert_email
  }

  depends_on = [google_project_service.required]
}

resource "google_monitoring_alert_policy" "no_polls" {
  display_name          = "Email assistant: the inbox is not being read"
  combiner              = "OR"
  notification_channels = google_monitoring_notification_channel.email[*].id

  conditions {
    display_name = "No successful poll for 15 minutes"

    condition_threshold {
      filter     = "resource.type = \"gce_instance\" AND metric.type = \"logging.googleapis.com/user/${google_logging_metric.polls.name}\""
      comparison = "COMPARISON_LT"

      # None in 10 minutes, and that for 5 minutes. Log-based metrics can arrive up to 10 minutes
      # late, so a shorter window would raise false alarms.
      threshold_value = 1
      duration        = "300s"
      # A dead VM sends no zeros but nothing at all.
      evaluation_missing_data = "EVALUATION_MISSING_DATA_ACTIVE"

      aggregations {
        alignment_period     = "600s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }
    }
  }

  documentation {
    mime_type = "text/markdown"
    content   = "The assistant finished no poll of the inbox with outcome ok for 15 minutes. Run `make cloud-status` and `make cloud-logs`, then see \"What to do when\" in docs/operations.md. Mail that arrives meanwhile is handled once the polls work again."
  }
}
