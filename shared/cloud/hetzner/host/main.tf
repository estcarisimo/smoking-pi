# The machine of a dedicated lead. Everything here can be destroyed and
# created again. The data is in ../keep, and this state knows only its ids.
#
# A destroy detaches the volume while the server still runs. Stop the stack
# and unmount the volume first.

locals {
  labels = {
    managed-by = "smoking-pi"
    lead       = var.name
  }
  ssh_user = "smokingpi"
}

resource "hcloud_ssh_key" "operator" {
  name       = "${var.name}-operator"
  public_key = var.ssh_public_key
  labels     = local.labels
}

# Hetzner drops inbound traffic that no rule allows. This runs outside the
# server, so the ports that Docker publishes cannot bypass it.
resource "hcloud_firewall" "lead" {
  name   = "${var.name}-lead"
  labels = local.labels

  dynamic "rule" {
    for_each = length(var.ssh_from) > 0 ? [var.ssh_from] : []
    content {
      description = "SSH from the operator"
      direction   = "in"
      protocol    = "tcp"
      port        = "22"
      source_ips  = rule.value
    }
  }

  dynamic "rule" {
    for_each = var.public ? [["0.0.0.0/0"]] : []
    content {
      description = "Probes to the lead (mutual TLS)"
      direction   = "in"
      protocol    = "tcp"
      port        = "8443"
      source_ips  = rule.value
    }
  }
}

resource "hcloud_server" "lead" {
  name        = var.name
  server_type = var.server_type
  image       = "ubuntu-24.04"
  location    = var.location
  labels      = local.labels
  # Without a key here, Hetzner sets a root password and sends it by email.
  ssh_keys = [hcloud_ssh_key.operator.id]
  # In the request that creates the server, so it never runs without one.
  firewall_ids = [hcloud_firewall.lead.id]
  user_data = templatefile("${path.module}/cloud-init.yaml", {
    ssh_user       = local.ssh_user
    ssh_public_key = var.ssh_public_key
  })

  public_net {
    ipv4_enabled = true
    ipv4         = var.ipv4_id
    ipv6_enabled = false
  }

  lifecycle {
    # Both matter only on the first boot. Without this, a new version of this
    # module would replace a running lead when the operator only wants to
    # change a firewall rule. A new SSH key still replaces the server.
    ignore_changes = [image, user_data]
  }
}

resource "hcloud_volume_attachment" "data" {
  volume_id = var.volume_id
  server_id = hcloud_server.lead.id
  automount = false
}
