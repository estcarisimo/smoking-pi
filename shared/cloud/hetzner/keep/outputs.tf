output "volume_id" {
  value = hcloud_volume.data.id
}

output "location" {
  value = hcloud_volume.data.location
}

output "ipv4" {
  description = "The kept address. Null unless the lead is public."
  value       = one(hcloud_primary_ip.lead[*].ip_address)
}

output "ipv4_id" {
  description = "What ../host takes to use the kept address."
  value       = one(hcloud_primary_ip.lead[*].id)
}
