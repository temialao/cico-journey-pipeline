data "aws_vpc" "default" {
  default = true
}

data "aws_subnets" "default" {
  filter {
    name   = "vpc-id"
    values = [data.aws_vpc.default.id]
  }
}

resource "aws_ecr_repository" "fare_job" {
  name                 = "${var.project_prefix}-fare-job"
  image_tag_mutability = "MUTABLE"
  force_delete         = true

  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_cloudwatch_log_group" "fare_job" {
  name              = "/aws/batch/${var.project_prefix}-fare-job"
  retention_in_days = 7
}

resource "aws_security_group" "batch_fares" {
  name        = "${var.project_prefix}-batch-fares-sg"
  description = "Egress-only security group for Fargate fare job tasks"
  vpc_id      = data.aws_vpc.default.id

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

data "aws_iam_policy_document" "ecs_tasks_assume_role" {
  statement {
    effect = "Allow"

    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }

    actions = ["sts:AssumeRole"]
  }
}

resource "aws_iam_role" "batch_execution" {
  name               = "${var.project_prefix}-batch-exec-role"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume_role.json
}

data "aws_iam_policy_document" "batch_execution_permissions" {
  statement {
    sid       = "EcrAuthToken"
    effect    = "Allow"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }

  statement {
    sid    = "EcrPullFareJobImage"
    effect = "Allow"
    actions = [
      "ecr:BatchCheckLayerAvailability",
      "ecr:GetDownloadUrlForLayer",
      "ecr:BatchGetImage",
    ]
    resources = [aws_ecr_repository.fare_job.arn]
  }

  statement {
    sid    = "CloudWatchLogs"
    effect = "Allow"
    actions = [
      "logs:CreateLogStream",
      "logs:PutLogEvents",
    ]
    resources = ["${aws_cloudwatch_log_group.fare_job.arn}:*"]
  }
}

resource "aws_iam_role_policy" "batch_execution" {
  name   = "${var.project_prefix}-batch-exec-policy"
  role   = aws_iam_role.batch_execution.id
  policy = data.aws_iam_policy_document.batch_execution_permissions.json
}

resource "aws_iam_role" "batch_job" {
  name               = "${var.project_prefix}-batch-job-role"
  assume_role_policy = data.aws_iam_policy_document.ecs_tasks_assume_role.json
}

data "aws_iam_policy_document" "batch_job_permissions" {
  statement {
    sid    = "DynamoDbFareJobActions"
    effect = "Allow"
    actions = [
      "dynamodb:Query",
      "dynamodb:PutItem",
      "dynamodb:UpdateItem",
      "dynamodb:BatchWriteItem",
    ]
    resources = [aws_dynamodb_table.records.arn]
  }
}

resource "aws_iam_role_policy" "batch_job" {
  name   = "${var.project_prefix}-batch-job-policy"
  role   = aws_iam_role.batch_job.id
  policy = data.aws_iam_policy_document.batch_job_permissions.json
}

resource "aws_batch_compute_environment" "fares" {
  name  = "${var.project_prefix}-fares-ce"
  type  = "MANAGED"
  state = "ENABLED"

  compute_resources {
    type               = "FARGATE"
    max_vcpus          = 4
    subnets            = data.aws_subnets.default.ids
    security_group_ids = [aws_security_group.batch_fares.id]
  }
}

resource "aws_batch_job_queue" "fares" {
  name     = "${var.project_prefix}-fares"
  state    = "ENABLED"
  priority = 1

  compute_environment_order {
    order               = 1
    compute_environment = aws_batch_compute_environment.fares.arn
  }
}

resource "aws_batch_job_definition" "fare_job" {
  name                  = "${var.project_prefix}-fare-job"
  type                  = "container"
  platform_capabilities = ["FARGATE"]

  timeout {
    attempt_duration_seconds = 900
  }

  container_properties = jsonencode({
    image            = "${aws_ecr_repository.fare_job.repository_url}:latest"
    executionRoleArn = aws_iam_role.batch_execution.arn
    jobRoleArn       = aws_iam_role.batch_job.arn
    fargatePlatformConfiguration = {
      platformVersion = "LATEST"
    }
    runtimePlatform = {
      cpuArchitecture       = "X86_64"
      operatingSystemFamily = "LINUX"
    }
    networkConfiguration = {
      assignPublicIp = "ENABLED"
    }
    resourceRequirements = [
      {
        type  = "VCPU"
        value = "0.5"
      },
      {
        type  = "MEMORY"
        value = "1024"
      },
    ]
    environment = [
      {
        name  = "TABLE_NAME"
        value = aws_dynamodb_table.records.name
      },
      {
        name  = "AWS_DEFAULT_REGION"
        value = var.aws_region
      },
    ]
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.fare_job.name
        "awslogs-region"        = var.aws_region
        "awslogs-stream-prefix" = "fare-job"
      }
    }
  })
}

resource "aws_cloudwatch_event_rule" "nightly_fares" {
  name                = "${var.project_prefix}-nightly-fares"
  description         = "Run the CICO fare job nightly at 02:00 UTC for the previous UTC day"
  schedule_expression = "cron(0 2 * * ? *)"
}

data "aws_iam_policy_document" "events_assume_role" {
  statement {
    effect = "Allow"

    principals {
      type        = "Service"
      identifiers = ["events.amazonaws.com"]
    }

    actions = ["sts:AssumeRole"]
  }
}

resource "aws_iam_role" "events_batch" {
  name               = "${var.project_prefix}-events-batch-role"
  assume_role_policy = data.aws_iam_policy_document.events_assume_role.json
}

data "aws_iam_policy_document" "events_batch_permissions" {
  statement {
    sid     = "SubmitFareJob"
    effect  = "Allow"
    actions = ["batch:SubmitJob"]
    resources = [
      aws_batch_job_queue.fares.arn,
      aws_batch_job_definition.fare_job.arn_prefix,
      "${aws_batch_job_definition.fare_job.arn_prefix}:*",
    ]
  }
}

resource "aws_iam_role_policy" "events_batch" {
  name   = "${var.project_prefix}-events-batch-policy"
  role   = aws_iam_role.events_batch.id
  policy = data.aws_iam_policy_document.events_batch_permissions.json
}

resource "aws_cloudwatch_event_target" "nightly_fares" {
  rule      = aws_cloudwatch_event_rule.nightly_fares.name
  target_id = "${var.project_prefix}-fare-job"
  arn       = aws_batch_job_queue.fares.arn
  role_arn  = aws_iam_role.events_batch.arn

  batch_target {
    job_definition = aws_batch_job_definition.fare_job.arn
    job_name       = "${var.project_prefix}-nightly-fare-run"
  }
}
