terraform {
  # As ../hetzner asks for: `smoking-pi cloud` looks for one OpenTofu for all.
  required_version = ">= 1.12"
  required_providers {
    cloudflare = {
      source  = "cloudflare/cloudflare"
      version = "5.30.0"
    }
  }
  # The caller sets the path, outside this directory: a package installs the
  # module under /opt, where the operator cannot write.
  backend "local" {}
}

# The token comes from CLOUDFLARE_API_TOKEN and nowhere else. A variable would be
# written to the plan file.
provider "cloudflare" {}
