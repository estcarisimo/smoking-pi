# No credentials and no API: the provider is a mock. What the provider sends
# is tested against a fake API in ../tests.
mock_provider "hcloud" {}

variables {
  name           = "office"
  location       = "nbg1"
  server_type    = "cx23"
  volume_id      = 111
  public         = false
  ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExampleExampleExampleExampleExampleExampleExa operator@example"
  ssh_from       = ["203.0.113.9/32"]
}

# The provider wants numeric ids, and a mock makes up letters.
override_resource {
  target = hcloud_ssh_key.operator
  values = { id = "1" }
}
override_resource {
  target = hcloud_firewall.lead
  values = { id = "2" }
}
override_resource {
  target = hcloud_server.lead
  values = { id = "3", ipv4_address = "203.0.113.7" }
}

run "tailnet_mode_opens_only_ssh_to_the_operator" {
  assert {
    condition = [
      for r in hcloud_firewall.lead.rule : [r.direction, r.protocol, r.port, join(",", r.source_ips)]
    ] == [["in", "tcp", "22", "203.0.113.9/32"]]
    error_message = "Port 22 from the operator, and nothing else."
  }
  assert {
    condition = alltrue([
      for labels in [hcloud_ssh_key.operator.labels, hcloud_firewall.lead.labels, hcloud_server.lead.labels] :
      labels == tomap({ managed-by = "smoking-pi", lead = "office" })
    ])
    error_message = "The labels are how a lost state is found again."
  }
}

run "outputs_describe_the_machine" {
  assert {
    condition = [output.ssh_address, output.ssh_user, output.public_ipv4_on_host, output.data_device] == [
      "203.0.113.7", "smokingpi", "203.0.113.7", "/dev/disk/by-id/scsi-0HC_Volume_111"
    ]
    error_message = "The caller builds none of these by itself."
  }
}

run "public_mode_adds_8443_for_everyone" {
  variables {
    public  = true
    ipv4_id = 222
  }
  assert {
    condition = toset([
      for r in hcloud_firewall.lead.rule : "${r.direction} ${r.protocol} ${r.port} ${join(",", r.source_ips)}"
    ]) == toset(["in tcp 22 203.0.113.9/32", "in tcp 8443 0.0.0.0/0"])
    error_message = "Port 22 from the operator and 8443 from everywhere, and nothing else."
  }
}

run "an_empty_ssh_from_closes_ssh" {
  variables {
    ssh_from = []
  }
  assert {
    condition     = length(hcloud_firewall.lead.rule) == 0
    error_message = "No rule means no inbound traffic."
  }
}

run "ssh_from_everywhere_is_refused" {
  command = plan
  variables {
    ssh_from = ["203.0.113.9/32", "0.0.0.0/0"]
  }
  expect_failures = [var.ssh_from]
}

run "ssh_from_everywhere_in_two_halves_is_refused" {
  command = plan
  variables {
    ssh_from = ["0.0.0.0/1", "128.0.0.0/1"]
  }
  expect_failures = [var.ssh_from]
}

run "ssh_from_every_ipv6_address_is_refused" {
  command = plan
  variables {
    ssh_from = ["::/0"]
  }
  expect_failures = [var.ssh_from]
}

run "ssh_from_an_address_without_a_prefix_is_refused" {
  command = plan
  variables {
    ssh_from = ["203.0.113.9"]
  }
  expect_failures = [var.ssh_from]
}

run "public_mode_without_the_kept_address_is_refused" {
  command = plan
  variables {
    public = true
  }
  expect_failures = [var.ipv4_id]
}

run "a_kept_address_outside_public_mode_is_refused" {
  command = plan
  variables {
    ipv4_id = 222
  }
  expect_failures = [var.ipv4_id]
}

run "a_private_key_is_refused" {
  command = plan
  variables {
    ssh_public_key = "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXk=\n-----END OPENSSH PRIVATE KEY-----"
  }
  expect_failures = [var.ssh_public_key]
}

run "a_second_line_after_the_key_is_refused" {
  command = plan
  variables {
    ssh_public_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExample operator\nruncmd: [reboot]"
  }
  expect_failures = [var.ssh_public_key]
}
