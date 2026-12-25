# No credentials and no API: the provider is a mock. What the provider sends
# is tested against a fake API in ../tests.
mock_provider "hcloud" {}

variables {
  name     = "office"
  location = "nbg1"
  public   = false
}

run "tailnet_mode_keeps_only_the_volume" {
  command = plan
  assert {
    condition     = hcloud_volume.data.delete_protection && hcloud_volume.data.size == 10
    error_message = "The volume is protected, and 10 GB unless told otherwise."
  }
  assert {
    condition     = hcloud_volume.data.labels == tomap({ managed-by = "smoking-pi", lead = "office" })
    error_message = "The labels are how a lost state is found again."
  }
  assert {
    condition     = length(hcloud_primary_ip.lead) == 0
    error_message = "Outside public mode no IPv4 is kept, because it is billed."
  }
}

run "public_mode_keeps_the_address_too" {
  command = plan
  variables {
    public = true
  }
  assert {
    condition     = hcloud_primary_ip.lead[0].delete_protection && !hcloud_primary_ip.lead[0].auto_delete
    error_message = "The address outlives the server."
  }
  assert {
    condition     = hcloud_primary_ip.lead[0].labels == tomap({ managed-by = "smoking-pi", lead = "office" })
    error_message = "The labels are how a lost state is found again."
  }
}

run "a_name_that_is_not_a_hostname_is_refused" {
  command = plan
  variables {
    name = "Office_1"
  }
  expect_failures = [var.name]
}

run "a_volume_below_the_minimum_is_refused" {
  command = plan
  variables {
    volume_gb = 5
  }
  expect_failures = [var.volume_gb]
}
