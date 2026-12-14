module "spack_aws_k8s" {
  source = "../modules/spack_aws_k8s"

  deployment_name  = "staging"
  deployment_stage = "blue"

  region = "us-west-2"

  analytics_db_instance_class = "db.t4g.small"

  gitlab_db_instance_class    = "db.t4g.small"
  gitlab_redis_instance_class = "cache.t4g.small"

  cdash_db_instance_class = "db.t4g.small"

  # Staging needs no HA
  single_nat_gateway              = true
  gitlab_redis_num_cache_clusters = 1
  create_gitlab_db_proxy          = false
}

module "spack_flux" {
  source = "../modules/spack_flux"

  flux_path = "k8s/staging/"

  deployment_name  = "staging"
  deployment_stage = "blue"

  region = "us-west-2"

  nat_public_ips = module.spack_aws_k8s.nat_public_ips
}

module "spack_gitlab" {
  source = "../modules/spack_gitlab"

  deployment_name  = "staging"
  deployment_stage = "blue"

  pr_binary_mirror_bucket_name        = module.spack_aws_k8s.pr_binary_mirror_bucket_name
  protected_binary_mirror_bucket_name = module.spack_aws_k8s.protected_binary_mirror_bucket_name

  region = "us-west-2"

  gitlab_token   = var.gitlab_token
  nat_public_ips = module.spack_aws_k8s.nat_public_ips
}
