# What outlives the server: the data volume and, in public mode, the address
# the probes connect to. Its state is separate from ../host, so that
# destroying the host cannot reach the data.
#
# prevent_destroy refuses any plan that deletes or replaces these, before the
# first request. Hetzner's own protection is not enough: the provider detaches
# the volume, or powers the server off and takes its address, and only then
# learns that the delete is refused.
#
# To delete the data, destroy ../host first. Then take two steps, because
# provider 1.72.0 does not lift Hetzner's protection, although its
# documentation says it does:
#
#   tofu apply   -var protect_volume=false -var protect_ipv4=false ...
#   tofu destroy -var protect_volume=false -var protect_ipv4=false ...
#
# To leave public mode, apply ../host with public=false first, so that the
# server no longer uses the kept address. Then release the address, also in
# two steps:
#
#   tofu apply -var protect_ipv4=false -var public=true ...
#   tofu apply -var protect_ipv4=false -var public=false ...

locals {
  labels = {
    managed-by = "smoking-pi"
    lead       = var.name
  }
}

# No format: `smoking-pi fleet lead install --data-device` formats a volume that
# is blank, and refuses one that holds a filesystem it did not make.
resource "hcloud_volume" "data" {
  name              = "${var.name}-data"
  location          = var.location
  size              = var.volume_gb
  labels            = local.labels
  delete_protection = var.protect_volume

  lifecycle {
    prevent_destroy = var.protect_volume
  }
}

resource "hcloud_primary_ip" "lead" {
  count             = var.public ? 1 : 0
  name              = "${var.name}-ipv4"
  type              = "ipv4"
  location          = var.location
  auto_delete       = false
  labels            = local.labels
  delete_protection = var.protect_ipv4

  lifecycle {
    prevent_destroy = var.protect_ipv4
  }
}
