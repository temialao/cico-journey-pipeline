data "archive_file" "api" {
  type        = "zip"
  source_dir  = "${path.module}/../src"
  output_path = "${path.module}/../build/api.zip"
  excludes = setunion(
    fileset("${path.module}/../src", "**/__pycache__/**"),
    fileset("${path.module}/../src", "**/*.pyc"),
    fileset("${path.module}/../src", "**/*.egg-info/**"),
    fileset("${path.module}/../src", "*.egg-info/**"),
  )
}

resource "aws_cloudwatch_log_group" "api" {
  name              = "/aws/lambda/${var.project_prefix}-api"
  retention_in_days = 7
}

data "aws_iam_policy_document" "api_assume_role" {
  statement {
    effect = "Allow"

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }

    actions = ["sts:AssumeRole"]
  }
}

resource "aws_iam_role" "api" {
  name               = "${var.project_prefix}-api-role"
  assume_role_policy = data.aws_iam_policy_document.api_assume_role.json
}

data "aws_iam_policy_document" "api_permissions" {
  statement {
    sid    = "CloudWatchLogs"
    effect = "Allow"
    actions = [
      "logs:CreateLogStream",
      "logs:PutLogEvents",
    ]
    resources = ["${aws_cloudwatch_log_group.api.arn}:*"]
  }

  statement {
    sid    = "ReadRecordsTable"
    effect = "Allow"
    actions = [
      "dynamodb:Query",
      "dynamodb:GetItem",
    ]
    resources = [aws_dynamodb_table.records.arn]
  }

  statement {
    sid    = "ExportsBucketReadWrite"
    effect = "Allow"
    actions = [
      "s3:PutObject",
      "s3:GetObject",
    ]
    resources = ["${aws_s3_bucket.exports.arn}/*"]
  }
}

resource "aws_iam_role_policy" "api" {
  name   = "${var.project_prefix}-api-policy"
  role   = aws_iam_role.api.id
  policy = data.aws_iam_policy_document.api_permissions.json
}

resource "aws_lambda_function" "api" {
  function_name    = "${var.project_prefix}-api"
  role             = aws_iam_role.api.arn
  handler          = "api.handler.lambda_handler"
  runtime          = "python3.13"
  memory_size      = 256
  timeout          = 30
  filename         = data.archive_file.api.output_path
  source_code_hash = data.archive_file.api.output_base64sha256

  environment {
    variables = {
      TABLE_NAME    = aws_dynamodb_table.records.name
      EXPORT_BUCKET = aws_s3_bucket.exports.bucket
    }
  }

  depends_on = [
    aws_cloudwatch_log_group.api,
    aws_iam_role_policy.api,
  ]
}

resource "aws_api_gateway_rest_api" "cico" {
  name        = "${var.project_prefix}-api"
  description = "Data-sharing REST API for CICO journeys, settlement, and exports"

  endpoint_configuration {
    types = ["REGIONAL"]
  }
}

# /customers/{customer_id}/journeys
resource "aws_api_gateway_resource" "customers" {
  rest_api_id = aws_api_gateway_rest_api.cico.id
  parent_id   = aws_api_gateway_rest_api.cico.root_resource_id
  path_part   = "customers"
}

resource "aws_api_gateway_resource" "customer_id" {
  rest_api_id = aws_api_gateway_rest_api.cico.id
  parent_id   = aws_api_gateway_resource.customers.id
  path_part   = "{customer_id}"
}

resource "aws_api_gateway_resource" "customer_journeys" {
  rest_api_id = aws_api_gateway_rest_api.cico.id
  parent_id   = aws_api_gateway_resource.customer_id.id
  path_part   = "journeys"
}

resource "aws_api_gateway_method" "get_customer_journeys" {
  rest_api_id      = aws_api_gateway_rest_api.cico.id
  resource_id      = aws_api_gateway_resource.customer_journeys.id
  http_method      = "GET"
  authorization    = "NONE"
  api_key_required = true
}

resource "aws_api_gateway_integration" "get_customer_journeys" {
  rest_api_id             = aws_api_gateway_rest_api.cico.id
  resource_id             = aws_api_gateway_resource.customer_journeys.id
  http_method             = aws_api_gateway_method.get_customer_journeys.http_method
  integration_http_method = "POST"
  type                    = "AWS_PROXY"
  uri                     = aws_lambda_function.api.invoke_arn
}

# /settlement/{date}
resource "aws_api_gateway_resource" "settlement" {
  rest_api_id = aws_api_gateway_rest_api.cico.id
  parent_id   = aws_api_gateway_rest_api.cico.root_resource_id
  path_part   = "settlement"
}

resource "aws_api_gateway_resource" "settlement_date" {
  rest_api_id = aws_api_gateway_rest_api.cico.id
  parent_id   = aws_api_gateway_resource.settlement.id
  path_part   = "{date}"
}

resource "aws_api_gateway_method" "get_settlement" {
  rest_api_id      = aws_api_gateway_rest_api.cico.id
  resource_id      = aws_api_gateway_resource.settlement_date.id
  http_method      = "GET"
  authorization    = "NONE"
  api_key_required = true
}

resource "aws_api_gateway_integration" "get_settlement" {
  rest_api_id             = aws_api_gateway_rest_api.cico.id
  resource_id             = aws_api_gateway_resource.settlement_date.id
  http_method             = aws_api_gateway_method.get_settlement.http_method
  integration_http_method = "POST"
  type                    = "AWS_PROXY"
  uri                     = aws_lambda_function.api.invoke_arn
}

# /files/{supplier_id}/{file_name}
resource "aws_api_gateway_resource" "files" {
  rest_api_id = aws_api_gateway_rest_api.cico.id
  parent_id   = aws_api_gateway_rest_api.cico.root_resource_id
  path_part   = "files"
}

resource "aws_api_gateway_resource" "file_supplier" {
  rest_api_id = aws_api_gateway_rest_api.cico.id
  parent_id   = aws_api_gateway_resource.files.id
  path_part   = "{supplier_id}"
}

resource "aws_api_gateway_resource" "file_name" {
  rest_api_id = aws_api_gateway_rest_api.cico.id
  parent_id   = aws_api_gateway_resource.file_supplier.id
  path_part   = "{file_name}"
}

resource "aws_api_gateway_method" "get_file_status" {
  rest_api_id      = aws_api_gateway_rest_api.cico.id
  resource_id      = aws_api_gateway_resource.file_name.id
  http_method      = "GET"
  authorization    = "NONE"
  api_key_required = true
}

resource "aws_api_gateway_integration" "get_file_status" {
  rest_api_id             = aws_api_gateway_rest_api.cico.id
  resource_id             = aws_api_gateway_resource.file_name.id
  http_method             = aws_api_gateway_method.get_file_status.http_method
  integration_http_method = "POST"
  type                    = "AWS_PROXY"
  uri                     = aws_lambda_function.api.invoke_arn
}

# /fare-runs/{date}
resource "aws_api_gateway_resource" "fare_runs" {
  rest_api_id = aws_api_gateway_rest_api.cico.id
  parent_id   = aws_api_gateway_rest_api.cico.root_resource_id
  path_part   = "fare-runs"
}

resource "aws_api_gateway_resource" "fare_run_date" {
  rest_api_id = aws_api_gateway_rest_api.cico.id
  parent_id   = aws_api_gateway_resource.fare_runs.id
  path_part   = "{date}"
}

resource "aws_api_gateway_method" "get_fare_run" {
  rest_api_id      = aws_api_gateway_rest_api.cico.id
  resource_id      = aws_api_gateway_resource.fare_run_date.id
  http_method      = "GET"
  authorization    = "NONE"
  api_key_required = true
}

resource "aws_api_gateway_integration" "get_fare_run" {
  rest_api_id             = aws_api_gateway_rest_api.cico.id
  resource_id             = aws_api_gateway_resource.fare_run_date.id
  http_method             = aws_api_gateway_method.get_fare_run.http_method
  integration_http_method = "POST"
  type                    = "AWS_PROXY"
  uri                     = aws_lambda_function.api.invoke_arn
}

# /exports
resource "aws_api_gateway_resource" "exports" {
  rest_api_id = aws_api_gateway_rest_api.cico.id
  parent_id   = aws_api_gateway_rest_api.cico.root_resource_id
  path_part   = "exports"
}

resource "aws_api_gateway_method" "post_exports" {
  rest_api_id      = aws_api_gateway_rest_api.cico.id
  resource_id      = aws_api_gateway_resource.exports.id
  http_method      = "POST"
  authorization    = "NONE"
  api_key_required = true
}

resource "aws_api_gateway_integration" "post_exports" {
  rest_api_id             = aws_api_gateway_rest_api.cico.id
  resource_id             = aws_api_gateway_resource.exports.id
  http_method             = aws_api_gateway_method.post_exports.http_method
  integration_http_method = "POST"
  type                    = "AWS_PROXY"
  uri                     = aws_lambda_function.api.invoke_arn
}

resource "aws_api_gateway_deployment" "cico" {
  rest_api_id = aws_api_gateway_rest_api.cico.id

  triggers = {
    redeployment = sha1(jsonencode([
      aws_api_gateway_resource.customers.id,
      aws_api_gateway_resource.customer_id.id,
      aws_api_gateway_resource.customer_journeys.id,
      aws_api_gateway_method.get_customer_journeys.id,
      aws_api_gateway_integration.get_customer_journeys.id,
      aws_api_gateway_resource.settlement.id,
      aws_api_gateway_resource.settlement_date.id,
      aws_api_gateway_method.get_settlement.id,
      aws_api_gateway_integration.get_settlement.id,
      aws_api_gateway_resource.files.id,
      aws_api_gateway_resource.file_supplier.id,
      aws_api_gateway_resource.file_name.id,
      aws_api_gateway_method.get_file_status.id,
      aws_api_gateway_integration.get_file_status.id,
      aws_api_gateway_resource.fare_runs.id,
      aws_api_gateway_resource.fare_run_date.id,
      aws_api_gateway_method.get_fare_run.id,
      aws_api_gateway_integration.get_fare_run.id,
      aws_api_gateway_resource.exports.id,
      aws_api_gateway_method.post_exports.id,
      aws_api_gateway_integration.post_exports.id,
    ]))
  }

  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_api_gateway_stage" "v1" {
  deployment_id = aws_api_gateway_deployment.cico.id
  rest_api_id   = aws_api_gateway_rest_api.cico.id
  stage_name    = "v1"
}

resource "aws_api_gateway_api_key" "operator" {
  name    = "${var.project_prefix}-operator-key"
  enabled = true
}

resource "aws_api_gateway_usage_plan" "operator" {
  name = "${var.project_prefix}-operator-plan"

  api_stages {
    api_id = aws_api_gateway_rest_api.cico.id
    stage  = aws_api_gateway_stage.v1.stage_name
  }

  throttle_settings {
    rate_limit  = 10
    burst_limit = 20
  }

  quota_settings {
    limit  = 1000
    period = "DAY"
  }
}

resource "aws_api_gateway_usage_plan_key" "operator" {
  key_id        = aws_api_gateway_api_key.operator.id
  key_type      = "API_KEY"
  usage_plan_id = aws_api_gateway_usage_plan.operator.id
}

resource "aws_lambda_permission" "api_gateway" {
  statement_id  = "AllowExecutionFromApiGateway"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.api.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_api_gateway_rest_api.cico.execution_arn}/*/*"
}
