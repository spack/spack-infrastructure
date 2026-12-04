module "spack_aws_k8s" {
  source = "../modules/spack_aws_k8s"

  deployment_name  = "prod"
  deployment_stage = "blue"

  region           = "us-east-1"
  eks_cluster_role = var.eks_cluster_role


  analytics_db_instance_class = "db.t4g.xlarge"

  gitlab_db_instance_class    = "db.m7g.4xlarge"
  gitlab_redis_instance_class = "cache.m6g.xlarge"

  # Between baseline and the 2026-11-20 upgrade peak (~29k IOPS, 1,000 MiB/s); raise before big upgrades
  gitlab_db_iops               = 16000
  gitlab_db_storage_throughput = 750

  cdash_db_instance_class = "db.m6g.large"
}

module "spack_flux" {
  source = "../modules/spack_flux"

  flux_path = "k8s/production/"

  deployment_name  = "prod"
  deployment_stage = "blue"

  region = "us-east-1"

  nat_public_ips = module.spack_aws_k8s.nat_public_ips
}

moved {
  from = module.spack_aws_k8s.flux_bootstrap_git.this
  to   = module.spack_flux.flux_bootstrap_git.this
}

module "spack_gitlab" {
  source = "../modules/spack_gitlab"

  deployment_name  = "prod"
  deployment_stage = "blue"

  pr_binary_mirror_bucket_name        = module.spack_aws_k8s.pr_binary_mirror_bucket_name
  protected_binary_mirror_bucket_name = module.spack_aws_k8s.protected_binary_mirror_bucket_name

  region = "us-east-1"

  gitlab_token   = var.gitlab_token
  nat_public_ips = module.spack_aws_k8s.nat_public_ips
}
