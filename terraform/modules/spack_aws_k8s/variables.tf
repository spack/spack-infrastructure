variable "deployment_name" {
  type = string
}

variable "deployment_stage" {
  type = string
}

variable "region" {
  type = string
}

variable "analytics_db_instance_class" {
  description = "AWS RDS DB instance class for the analytics PostgreSQL database."
  type        = string
  default     = "db.t4g.xlarge"
}

variable "gitlab_db_instance_class" {
  description = "AWS RDS DB instance class for the Spack GitLab PostgreSQL database."
  type        = string
}

variable "gitlab_db_iops" {
  description = "Provisioned IOPS for the GitLab database's gp3 storage. 12,000 is included with >=400 GB."
  type        = number
  default     = 12000

  validation {
    # Assumes allocated_storage >= 400 GB, where gp3 can't go below 12,000
    condition     = var.gitlab_db_iops >= 12000 && var.gitlab_db_iops <= 64000
    error_message = "gitlab_db_iops must be between 12,000 and 64,000 for gp3 storage of 400 GB or more."
  }
}

variable "gitlab_db_storage_throughput" {
  description = "Provisioned throughput (MiB/s) for the GitLab database's gp3 storage. 500 is included with >=400 GB."
  type        = number
  default     = 500

  validation {
    condition     = var.gitlab_db_storage_throughput >= 500 && var.gitlab_db_storage_throughput <= 4000
    error_message = "gitlab_db_storage_throughput must be between 500 and 4,000 MiB/s for gp3 storage of 400 GB or more."
  }

  validation {
    condition     = var.gitlab_db_storage_throughput <= var.gitlab_db_iops / 4
    error_message = "gitlab_db_storage_throughput (MiB/s) can be at most a quarter of gitlab_db_iops on gp3."
  }
}

variable "gitlab_redis_instance_class" {
  description = "AWS ElastiCache instance class for the Spack GitLab redis instance."
  type        = string
}

variable "cdash_db_instance_class" {
  description = "AWS RDS DB instance class for the Spack CDash PostgreSQL database."
  type        = string
}

variable "eks_cluster_role" {
  description = "The IAM role to assume when interacting with EKS resources."
  type        = string
  default     = null
}
