# No credentials and no API: the provider is a mock. What the provider sends, and
# in which order, is tested against a fake API in tests/.
mock_provider "cloudflare" {
  mock_resource "cloudflare_zero_trust_tunnel_cloudflared" {
    defaults = {
      deleted_at = null
    }
  }
}

variables {
  hostname   = "grafana.example.com"
  team       = "example"
  emails     = ["you@example.com", "second@example.com"]
  account_id = "0123456789abcdef0123456789abcdef"
  zone_id    = "fedcba9876543210fedcba9876543210"
}

run "only_the_people_named_get_in" {
  command = plan
  assert {
    condition = cloudflare_zero_trust_access_policy.people.decision == "allow" && toset([
      for rule in cloudflare_zero_trust_access_policy.people.include : rule.email.email
    ]) == toset(["you@example.com", "second@example.com"])
    error_message = "The policy allows the addresses given."
  }
  assert {
    condition = alltrue([
      for rule in cloudflare_zero_trust_access_policy.people.include :
      [for selector, value in rule : selector if value != null] == ["email"]
    ])
    error_message = "No rule lets in anybody but one address."
  }
  assert {
    condition     = length(cloudflare_zero_trust_access_application.grafana.policies) == 1
    error_message = "The application has no other policy, such as a bypass."
  }
}

run "the_whole_name_asks_for_the_login" {
  command = plan
  assert {
    condition     = cloudflare_zero_trust_access_application.grafana.domain == "grafana.example.com" && cloudflare_zero_trust_access_application.grafana.type == "self_hosted"
    error_message = "The application covers the name, with no path."
  }
  assert {
    condition     = cloudflare_dns_record.grafana.proxied && cloudflare_dns_record.grafana.name == "grafana.example.com"
    error_message = "Access is only in front of a proxied record."
  }
}

run "the_connector_refuses_a_request_without_the_applications_token" {
  command = apply
  assert {
    condition     = cloudflare_zero_trust_tunnel_cloudflared_config.lead.config.ingress[0].hostname == "grafana.example.com" && cloudflare_zero_trust_tunnel_cloudflared_config.lead.config.ingress[0].path == null
    error_message = "The first rule is the whole name."
  }
  assert {
    condition = alltrue([
      for access in [cloudflare_zero_trust_tunnel_cloudflared_config.lead.config.ingress[0].origin_request.access] :
      access.required && access.team_name == "example" && one(access.aud_tag) == cloudflare_zero_trust_access_application.grafana.aud
    ])
    error_message = "The route to Grafana requires this application's token."
  }
  assert {
    condition     = [for rule in cloudflare_zero_trust_tunnel_cloudflared_config.lead.config.ingress : rule.service] == ["http://grafana:3000", "http_status:404"]
    error_message = "The tunnel serves nothing but Grafana."
  }
}

run "nobody_to_let_in_is_refused" {
  command = plan
  variables {
    emails = []
  }
  expect_failures = [var.emails]
}

run "a_domain_is_not_a_person" {
  command = plan
  variables {
    emails = ["@example.com"]
  }
  expect_failures = [var.emails]
}

run "a_pattern_is_not_a_person" {
  command = plan
  variables {
    emails = ["*@example.com"]
  }
  expect_failures = [var.emails]
}

run "a_name_with_a_path_is_refused" {
  command = plan
  variables {
    hostname = "grafana.example.com/d"
  }
  expect_failures = [var.hostname]
}

run "a_wildcard_name_is_refused" {
  command = plan
  variables {
    hostname = "*.example.com"
  }
  expect_failures = [var.hostname]
}
