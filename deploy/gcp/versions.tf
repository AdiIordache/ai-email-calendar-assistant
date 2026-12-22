terraform {
  required_version = ">= 1.9"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 7.0"
    }
  }

  # State is a local file. For a team, use a bucket instead: README.md, "Limits".
}

provider "google" {
  project = var.project_id
  region  = var.region
  zone    = var.zone
}
