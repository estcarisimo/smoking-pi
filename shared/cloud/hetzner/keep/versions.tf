terraform {
  # 1.12 is the first version where prevent_destroy takes a variable.
  required_version = ">= 1.12"
  required_providers {
    hcloud = {
      source  = "hetznercloud/hcloud"
      version = "1.72.0"
    }
  }
  # The caller sets the path, outside this directory: a package installs the
  # module under /opt, where the operator cannot write.
  backend "local" {}
}

# The token comes from HCLOUD_TOKEN and nowhere else. A variable would be
# written to the plan file.
provider "hcloud" {}
