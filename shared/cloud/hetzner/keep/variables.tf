variable "name" {
  description = "The lead's name. It prefixes every resource and is the value of the `lead` label."
  type        = string
  nullable    = false
  validation {
    condition     = can(regex("^[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?$", var.name))
    error_message = "The name is 1 to 40 lowercase letters, digits and hyphens, and starts and ends with a letter or a digit."
  }
}

variable "location" {
  description = "Hetzner location, such as nbg1. The server has to be in the same one."
  type        = string
  nullable    = false
}

variable "public" {
  description = "Public mode: keep an IPv4 too, because the probes know the lead by that address."
  type        = bool
  nullable    = false
}

variable "volume_gb" {
  description = "Size of the data volume. Hetzner can grow a volume but not shrink it."
  type        = number
  nullable    = false
  default     = 10
  validation {
    condition     = var.volume_gb >= 10 && var.volume_gb <= 10240 && floor(var.volume_gb) == var.volume_gb
    error_message = "A Hetzner volume is a whole number of GB between 10 and 10240."
  }
}

variable "delete_protection" {
  description = "False lets a plan delete the volume and the address. Apply it, then destroy. See main.tf."
  type        = bool
  nullable    = false
  default     = true
}
