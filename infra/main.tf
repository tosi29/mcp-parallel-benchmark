# AgentCore Runtime に計測用のMCPサーバーを1つだけ置く。
# 測り終えたら `terraform destroy` で全部消す前提で、state は手元に置く。

terraform {
  required_version = ">= 1.9"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.73"
    }
  }
}

provider "aws" {
  region = local.region

  default_tags {
    tags = { Project = "mcp-parallel-benchmark" }
  }
}

data "aws_caller_identity" "current" {}

locals {
  region     = "ap-northeast-1"
  name       = "mcp_parallel_benchmark"
  account_id = data.aws_caller_identity.current.account_id
  server_dir = abspath("${path.module}/../server")
  log_groups = "arn:aws:logs:${local.region}:${local.account_id}:log-group"

  # サーバーの中身が変わったときだけ、タグが変わってビルドし直す
  files     = ["Dockerfile", "gen_data.py", "pyproject.toml", "server.py", "uv.lock"]
  image_tag = substr(sha256(join("", [for f in local.files : filesha256("${local.server_dir}/${f}")])), 0, 16)
  image_uri = "${aws_ecr_repository.server.repository_url}:${local.image_tag}"
}

resource "aws_ecr_repository" "server" {
  name         = "mcp-parallel-benchmark"
  force_delete = true
}

resource "terraform_data" "image" {
  triggers_replace = [local.image_uri]

  provisioner "local-exec" {
    interpreter = ["/bin/bash", "-c"]
    command     = <<-EOT
      set -euo pipefail
      aws ecr get-login-password --region ${local.region} \
        | docker login --username AWS --password-stdin ${split("/", local.image_uri)[0]}
      docker buildx build --platform linux/arm64 --provenance=false --push -t ${local.image_uri} ${local.server_dir}
    EOT
  }
}

resource "aws_iam_role" "runtime" {
  name = "${local.name}_runtime"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "bedrock-agentcore.amazonaws.com" }
      Condition = {
        StringEquals = { "aws:SourceAccount" = local.account_id }
        ArnLike      = { "aws:SourceArn" = "arn:aws:bedrock-agentcore:${local.region}:${local.account_id}:*" }
      }
    }]
  })
}

resource "aws_iam_role_policy" "runtime" {
  name = "pull_image_and_write_logs"
  role = aws_iam_role.runtime.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["ecr:GetAuthorizationToken"]
        Resource = "*"
      },
      {
        Effect   = "Allow"
        Action   = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"]
        Resource = aws_ecr_repository.server.arn
      },
      {
        Effect   = "Allow"
        Action   = ["logs:DescribeLogGroups"]
        Resource = "${local.log_groups}:*"
      },
      {
        # CreateLogGroup は渡さない。ロググループは下で作り、destroy で一緒に消す
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:DescribeLogStreams", "logs:PutLogEvents"]
        Resource = "${local.log_groups}:/aws/bedrock-agentcore/runtimes/${local.name}-*"
      },
    ]
  })
}

resource "aws_bedrockagentcore_agent_runtime" "server" {
  agent_runtime_name = local.name
  role_arn           = aws_iam_role.runtime.arn
  platform_version   = "V2"

  agent_runtime_artifact {
    container_configuration {
      container_uri = local.image_uri
    }
  }

  network_configuration {
    network_mode = "PUBLIC"
  }

  # 認証の設定を書かないと、IAM の署名（SigV4）が必須になる
  protocol_configuration {
    server_protocol = "MCP"
  }

  # 計測スクリプトがセッションを止めるが、止め損ねたときのために短くしておく
  lifecycle_configuration {
    idle_runtime_session_timeout = 300
    max_lifetime                 = 3600
  }

  timeouts {
    create = "30m"
    update = "30m"
  }

  depends_on = [aws_iam_role_policy.runtime, terraform_data.image]
}

resource "aws_cloudwatch_log_group" "server" {
  name              = "/aws/bedrock-agentcore/runtimes/${aws_bedrockagentcore_agent_runtime.server.agent_runtime_id}-DEFAULT"
  retention_in_days = 1
}

output "runtime_arn" {
  value = aws_bedrockagentcore_agent_runtime.server.agent_runtime_arn
}
