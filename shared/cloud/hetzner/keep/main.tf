# What outlives the server: the data volume and, in public mode, the address
# the probes connect to. Its state is separate from ../host, so that
# destroying the host cannot reach the data.
#
# Deleting the data takes two steps, because Hetzner refuses to delete a
# protected resource and provider 1.72.0 does not lift the protection, although
# its documentation says it does:
#
#   tofu apply   -var delete_protection=false ...
#   tofu destroy -var delete_protection=false ...
#
# Destroy the host first. When Hetzner refuses to delete an attached volume,
# the provider has already detached it from the running server.

locals {
  labels = {
    managed-by = "smoking-pi"
    lead       = var.name
  }
}

resource "hcloud_volume" "data" {
  name              = "${var.name}-data"
  location          = var.location
  size              = var.volume_gb
  format            = "ext4"
  labels            = local.labels
  delete_protection = var.delete_protection
}

resource "hcloud_primary_ip" "lead" {
  count             = var.public ? 1 : 0
  name              = "${var.name}-ipv4"
  type              = "ipv4"
  location          = var.location
  auto_delete       = false
  labels            = local.labels
  delete_protection = var.delete_protection
}
