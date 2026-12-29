# Grafana at a public name, behind Cloudflare Access: who may sign in, the
# application that asks for the login, the tunnel and its route, and the DNS
# record. The connector, `cloudflared`, runs on the lead (`smoking-pi tunnel
# enable`), and nothing here starts it.
#
# The name must never answer without the login. OpenTofu creates in the order of
# the dependencies below, and destroys in the reverse order: the DNS record is the
# last to come and the first to go, and the application outlives the tunnel.
#
# No secret is kept. The tunnel has no `tunnel_secret` here, so Cloudflare makes
# one and the provider never sees it. The `cloudflare_zero_trust_tunnel_
# cloudflared_token` data source would write the connector's token to the state:
# cli/lib/cloud_access.py asks the API for it instead.

resource "cloudflare_zero_trust_access_policy" "people" {
  account_id = var.account_id
  name       = "smoking-pi ${var.hostname}"
  decision   = "allow"
  include    = [for email in sort(var.emails) : { email = { email = email } }]
}

resource "cloudflare_zero_trust_access_application" "grafana" {
  account_id = var.account_id
  name       = "smoking-pi ${var.hostname}"
  type       = "self_hosted"
  # No path: it covers the whole name.
  domain   = var.hostname
  policies = [{ id = cloudflare_zero_trust_access_policy.people.id, precedence = 1 }]
}

resource "cloudflare_zero_trust_tunnel_cloudflared" "lead" {
  account_id = var.account_id
  name       = "smoking-pi ${var.hostname}"
  config_src = "cloudflare"

  # Cloudflare does not delete a tunnel whose connector runs. When that stops a
  # destroy, the application has to be there still.
  depends_on = [cloudflare_zero_trust_access_application.grafana]

  lifecycle {
    # The API goes on answering for a tunnel that was deleted, with this date.
    postcondition {
      condition     = self.deleted_at == null
      error_message = "Somebody deleted this tunnel at Cloudflare. Run 'smoking-pi cloud access destroy' for this name, and then 'apply' again."
    }
  }
}

resource "cloudflare_zero_trust_tunnel_cloudflared_config" "lead" {
  account_id = var.account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.lead.id
  config = {
    ingress = [
      {
        hostname = var.hostname
        service  = "http://grafana:3000"
        # The connector itself refuses a request without this application's
        # token, whatever Cloudflare let through.
        origin_request = {
          access = {
            required  = true
            team_name = var.team
            aud_tag   = [cloudflare_zero_trust_access_application.grafana.aud]
          }
        }
      },
      # cloudflared wants a last rule for every other name.
      { service = "http_status:404" },
    ]
  }
}

resource "cloudflare_dns_record" "grafana" {
  zone_id = var.zone_id
  name    = var.hostname
  type    = "CNAME"
  content = "${cloudflare_zero_trust_tunnel_cloudflared.lead.id}.cfargotunnel.com"
  # Access works only on a proxied record, whose ttl has to be 1, "automatic".
  proxied = true
  ttl     = 1
  comment = "smoking-pi"

  depends_on = [
    cloudflare_zero_trust_access_application.grafana,
    cloudflare_zero_trust_tunnel_cloudflared_config.lead,
  ]
}
