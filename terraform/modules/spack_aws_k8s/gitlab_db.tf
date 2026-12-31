locals {
  gitlab_db_username = "postgres"
}

resource "aws_db_subnet_group" "gitlab_db" {
  name       = "spack-gitlab${local.suffix}"
  subnet_ids = module.vpc.private_subnets
}

resource "random_password" "gitlab_db_password" {
  length = 20

  override_special = "!#$%&*()-_=+[]{}<>:?"

  keepers = {
    version = "2"
  }

  lifecycle {
    ignore_changes = [
      override_special,
      keepers,
    ]
  }
}

module "gitlab_db" {
  source  = "terraform-aws-modules/rds/aws"
  version = "6.13.1"

  identifier = "spack-gitlab${local.suffix}"

  engine               = "postgres"
  family               = "postgres18"
  major_engine_version = "18"
  instance_class       = var.gitlab_db_instance_class

  db_name                     = "gitlabhq_production"
  username                    = local.gitlab_db_username
  port                        = "5432"
  manage_master_user_password = false
  password                    = random_password.gitlab_db_password.result

  publicly_accessible  = false
  db_subnet_group_name = aws_db_subnet_group.gitlab_db.name

  maintenance_window              = "Sun:00:00-Sun:03:00"
  backup_window                   = "03:00-06:00"
  enabled_cloudwatch_logs_exports = ["postgresql", "upgrade"]
  create_cloudwatch_log_group     = true
  performance_insights_enabled    = true

  backup_retention_period = 7
  skip_final_snapshot     = false
  deletion_protection     = true

  allocated_storage     = 500
  max_allocated_storage = 1000
  storage_type          = "gp3"
  iops                  = var.gitlab_db_iops
  storage_throughput    = var.gitlab_db_storage_throughput

  vpc_security_group_ids = [module.postgres_security_group.security_group_id]
}

module "postgres_security_group" {
  source  = "terraform-aws-modules/security-group/aws"
  version = "5.3.1"

  name        = "spack-postgres${local.suffix}-sg"
  description = "Security group for RDS PostgreSQL database"
  vpc_id      = module.vpc.vpc_id

  # Only allow cluster workloads and, if enabled, the GitLab RDS proxy. CI runner nodes use a separate
  # security group and must not be able to reach the databases; see runner_node_security_group.tf.
  ingress_with_source_security_group_id = concat(
    [
      {
        rule                     = "postgresql-tcp"
        description              = "PostgreSQL access from EKS nodes"
        source_security_group_id = module.eks.node_security_group_id
      },
    ],
    var.create_gitlab_db_proxy ? [
      {
        rule                     = "postgresql-tcp"
        description              = "PostgreSQL access from the GitLab RDS proxy"
        source_security_group_id = module.gitlab_db_proxy_sg.security_group_id
      },
    ] : [],
  )
}

# RDS Proxy (connection pooling)
data "aws_kms_alias" "secretsmanager" {
  name = "alias/aws/secretsmanager"
}

resource "aws_secretsmanager_secret" "gitlab_db" {
  count = var.create_gitlab_db_proxy ? 1 : 0

  name        = "spack-gitlab${local.suffix}-db-proxy-credentials"
  description = "GitLab database superuser, ${local.gitlab_db_username}, database connection values"
  kms_key_id  = data.aws_kms_alias.secretsmanager.id

  # Delete at once so the proxy can be re-enabled; the password lives in Terraform
  recovery_window_in_days = 0
}

resource "aws_secretsmanager_secret_version" "gitlab_db" {
  count = var.create_gitlab_db_proxy ? 1 : 0

  secret_id = aws_secretsmanager_secret.gitlab_db[0].id
  secret_string = jsonencode({
    username = local.gitlab_db_username
    password = random_password.gitlab_db_password.result
  })
}

moved {
  from = aws_secretsmanager_secret.gitlab_db
  to   = aws_secretsmanager_secret.gitlab_db[0]
}

moved {
  from = aws_secretsmanager_secret_version.gitlab_db
  to   = aws_secretsmanager_secret_version.gitlab_db[0]
}

module "gitlab_db_proxy" {
  source  = "terraform-aws-modules/rds-proxy/aws"
  version = "4.4.0"

  create = var.create_gitlab_db_proxy

  name                   = "spack-gitlab${local.suffix}"
  iam_role_name          = "spack-gitlab${local.suffix}-db-proxy-role"
  vpc_subnet_ids         = module.vpc.private_subnets
  vpc_security_group_ids = [module.gitlab_db_proxy_sg.security_group_id]

  auth = {
    for s in aws_secretsmanager_secret.gitlab_db : s.name => {
      auth_scheme               = "SECRETS"
      client_password_auth_type = "POSTGRES_SCRAM_SHA_256"
      description               = s.description
      iam_auth                  = "DISABLED"
      secret_arn                = s.arn
    }
  }

  engine_family = "POSTGRESQL"
  debug_logging = false

  target_db_instance     = true
  db_instance_identifier = module.gitlab_db.db_instance_identifier
}


module "gitlab_db_proxy_sg" {
  source  = "terraform-aws-modules/security-group/aws"
  version = "5.3.1"

  create = var.create_gitlab_db_proxy

  name        = "spack-gitlab${local.suffix}-rds-proxy-sg"
  description = "GitLab ${var.deployment_name} PostgreSQL RDS Proxy security group"
  vpc_id      = module.vpc.vpc_id

  revoke_rules_on_delete = true

  # Only allow cluster workloads. CI runner nodes use a separate security group and must not be able
  # to reach the database; see runner_node_security_group.tf.
  ingress_with_source_security_group_id = [
    {
      description              = "PostgreSQL access from EKS nodes"
      rule                     = "postgresql-tcp"
      source_security_group_id = module.eks.node_security_group_id
    }
  ]

  egress_with_cidr_blocks = [
    {
      description = "Database subnet PostgreSQL access"
      rule        = "postgresql-tcp"
      cidr_blocks = join(",", module.vpc.private_subnets_cidr_blocks)
    },
  ]
}

# AWS secrets for Postgres
resource "kubectl_manifest" "gitlab_secrets" {
  # https://docs.gitlab.com/charts/charts/globals.html#connection
  yaml_body = <<-YAML
    apiVersion: v1
    kind: Secret
    metadata:
      name: gitlab-secrets
      namespace: ${kubectl_manifest.gitlab_namespace.name}
    stringData:
      postgres-password: "${random_password.gitlab_db_password.result}"
      values.yaml: |
        global:
          psql:
            host: "${var.create_gitlab_db_proxy ? module.gitlab_db_proxy.proxy_endpoint : module.gitlab_db.db_instance_address}"
  YAML
}

resource "kubectl_manifest" "gitlab_namespace" {
  yaml_body = <<-YAML
    apiVersion: v1
    kind: Namespace
    metadata:
      name: gitlab
  YAML
}
