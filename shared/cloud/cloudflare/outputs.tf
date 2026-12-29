output "aud" {
  description = "The application's audience tag, for `smoking-pi tunnel sso`. It is not a secret."
  value       = cloudflare_zero_trust_access_application.grafana.aud
}

output "tunnel_id" {
  value = cloudflare_zero_trust_tunnel_cloudflared.lead.id
}
