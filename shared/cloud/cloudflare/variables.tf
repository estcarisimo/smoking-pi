variable "hostname" {
  description = "Grafana's public name, such as grafana.example.com, in the domain of zone_id."
  type        = string
  nullable    = false
  validation {
    condition     = can(regex("^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\\.)+[a-z][a-z0-9-]*[a-z0-9]$", var.hostname))
    error_message = "The hostname is a public name in lowercase, such as grafana.example.com, with no port and no path."
  }
}

variable "team" {
  description = "The Zero Trust team name: TEAM in TEAM.cloudflareaccess.com."
  type        = string
  nullable    = false
  validation {
    condition     = can(regex("^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$", var.team))
    error_message = "The team is the name of your Zero Trust team: TEAM in TEAM.cloudflareaccess.com."
  }
}

variable "emails" {
  description = "Who may sign in. Nobody else can."
  type        = set(string)
  nullable    = false
  validation {
    condition     = length(var.emails) > 0
    error_message = "Say who may sign in: one email address or more."
  }
  validation {
    # Lowercase, because Cloudflare compares them without case.
    condition     = alltrue([for e in var.emails : can(regex("^[a-z0-9.!#$%&'/=?^_`{|}~+-]+@([a-z0-9]([a-z0-9-]*[a-z0-9])?\\.)+[a-z0-9-]*[a-z0-9]$", e))])
    error_message = "Each one is the whole email address of a person, in lowercase. A domain or a pattern is not taken."
  }
}

variable "account_id" {
  description = "The Cloudflare account, which holds the tunnel and Access."
  type        = string
  nullable    = false
  validation {
    condition     = can(regex("^[0-9a-f]{32}$", var.account_id))
    error_message = "An account ID has 32 characters, 0 to 9 and a to f. The overview page of your domain at Cloudflare shows it."
  }
}

variable "zone_id" {
  description = "The domain at Cloudflare that the hostname is in."
  type        = string
  nullable    = false
  validation {
    condition     = can(regex("^[0-9a-f]{32}$", var.zone_id))
    error_message = "A zone ID has 32 characters, 0 to 9 and a to f. The overview page of your domain at Cloudflare shows it."
  }
}
