variable "name" {
  description = "The lead's name, the same as in ../keep. It is also the server's hostname."
  type        = string
  nullable    = false
  validation {
    condition     = can(regex("^[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?$", var.name))
    error_message = "The name is 1 to 40 lowercase letters, digits and hyphens, and starts and ends with a letter or a digit."
  }
}

variable "location" {
  description = "The `location` output of ../keep. Hetzner attaches a volume only in its own location."
  type        = string
  nullable    = false
}

variable "server_type" {
  description = "Hetzner server type, such as cx23 (amd64) or cax11 (arm64)."
  type        = string
  nullable    = false
}

variable "volume_id" {
  description = "The `volume_id` output of ../keep."
  type        = number
  nullable    = false
}

variable "ssh_public_key" {
  description = "The operator's public key, on one line. Hetzner refuses a key that the project already has, so two leads in one project need two keys."
  type        = string
  nullable    = false
  validation {
    condition     = can(regex("^(ssh-|ecdsa-sha2-|sk-)[a-z0-9@.-]+ [A-Za-z0-9+/]+=*( [^\\n\\r]*)?$", var.ssh_public_key))
    error_message = "Give one SSH public key on one line, as in a .pub file. A private key would end up in the state."
  }
}

variable "ssh_from" {
  description = "IPv4 networks that may reach port 22. Empty closes the port."
  type        = list(string)
  nullable    = false
  validation {
    # cidrnetmask() fails on IPv6, which the server does not have. The /16
    # floor also refuses the whole internet written as two /1 halves.
    condition = alltrue([
      for cidr in var.ssh_from :
      can(cidrnetmask(cidr)) && try(tonumber(split("/", cidr)[1]) >= 16, false)
    ])
    error_message = "SSH is never open to the internet: each entry is an IPv4 network of /16 or smaller, such as 203.0.113.9/32."
  }
}

variable "public" {
  description = "Public mode: port 8443, where the probes reach the lead, is open to every address."
  type        = bool
  nullable    = false
}

variable "ipv4_id" {
  description = "The `ipv4_id` output of ../keep. Null outside public mode, where the server gets an address that is released with it. A change replaces the server."
  type        = number
  default     = null
  validation {
    condition     = var.public == (var.ipv4_id != null)
    error_message = "Public mode needs the kept IPv4 (ipv4_id), and only public mode takes one."
  }
}
