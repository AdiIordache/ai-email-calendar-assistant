# deploy.sh fills these from the repository's .env file, except the two at the end. No variable holds a secret.

variable "project_id" {
  description = "Google Cloud project to deploy into. It must exist and have billing enabled."
  type        = string

  validation {
    condition     = length(var.project_id) > 0
    error_message = "Set GCP_PROJECT_ID in .env."
  }
}

variable "region" {
  description = "Region of the network and the release bucket."
  type        = string
  default     = "europe-west3"
}

variable "zone" {
  description = "Zone of the VM, inside the region."
  type        = string
  default     = "europe-west3-a"

  validation {
    condition     = startswith(var.zone, "${var.region}-")
    error_message = "The zone must be in the region."
  }
}

variable "machine_type" {
  description = "The containers may use 3 GB, and a rollout builds the image next to them: 4 GB is too tight for both."
  type        = string
  default     = "e2-standard-2"
}

variable "alert_email" {
  description = "Who is told when the assistant stops reading the inbox. Empty: the alert shows in the console only."
  type        = string
  default     = ""
}

variable "dashboard_port" {
  description = "Port of the dashboard on the VM's loopback address. Only used in the tunnel command."
  type        = number
}

variable "temporal_ui_port" {
  description = "Port of the Temporal UI on the VM's loopback address. Only used in the tunnel command."
  type        = number
}

# Not in .env: to change these two, write them into terraform.tfvars (terraform.tfvars.example).

variable "snapshots_per_day" {
  description = "How often the VM's disk, and with it the database, is backed up."
  type        = number
  default     = 1

  validation {
    condition     = contains([1, 2, 3, 4, 6, 8, 12, 24], var.snapshots_per_day)
    error_message = "The day must divide evenly: 1, 2, 3, 4, 6, 8, 12 or 24."
  }
}

variable "snapshot_retention_days" {
  description = "Days until a scheduled snapshot is deleted."
  type        = number
  default     = 7

  validation {
    condition     = var.snapshot_retention_days >= 1
    error_message = "Keep snapshots for at least 1 day."
  }
}
