# What the caller knows about the machine. A module for another provider
# gives the same outputs.

output "ssh_address" {
  value = hcloud_server.lead.ipv4_address
}

output "ssh_user" {
  value = local.ssh_user
}

output "public_ipv4_on_host" {
  description = "The public IPv4 that is on the server's own interface. A provider that translates addresses gives null."
  value       = hcloud_server.lead.ipv4_address
}

output "data_device" {
  description = "Stable path of the data volume on the server."
  value       = "/dev/disk/by-id/scsi-0HC_Volume_${var.volume_id}"
}
