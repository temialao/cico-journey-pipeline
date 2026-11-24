data "archive_file" "ingest" {
  type        = "zip"
  source_dir  = "${path.module}/../src"
  output_path = "${path.module}/../build/ingest.zip"
  excludes = setunion(
    fileset("${path.module}/../src", "**/__pycache__/**"),
    fileset("${path.module}/../src", "**/*.pyc"),
    fileset("${path.module}/../src", "**/*.egg-info/**"),
    fileset("${path.module}/../src", "*.egg-info/**"),
  )
}

resource "aws_cloudwatch_log_group" "ingest" {
  name              = "/aws/lambda/${var.project_prefix}-ingest"
  retention_in_days = 7
}

data "aws_iam_policy_document" "ingest_assume_role" {
  statement {
    effect = "Allow"

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }

    actions = ["sts:AssumeRole"]
  }
}

resource "aws_iam_role" "ingest" {
  name               = "${var.project_prefix}-ingest-role"
  assume_role_policy = data.aws_iam_policy_document.ingest_assume_role.json
}

data "aws_iam_policy_document" "ingest_permissions" {
  statement {
    sid    = "CloudWatchLogs"
    effect = "Allow"
    actions = [
      "logs:CreateLogStream",
      "logs:PutLogEvents",
    ]
    resources = ["${aws_cloudwatch_log_group.ingest.arn}:*"]
  }

  statement {
    sid       = "ReadLandingBucketIncoming"
    effect    = "Allow"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.landing.arn}/incoming/*"]
  }

  statement {
    sid    = "ConsumeIngestQueue"
    effect = "Allow"
    actions = [
      "sqs:ReceiveMessage",
      "sqs:DeleteMessage",
      "sqs:GetQueueAttributes",
    ]
    resources = [aws_sqs_queue.ingest.arn]
  }

  statement {
    sid    = "WriteRecordsTable"
    effect = "Allow"
    actions = [
      "dynamodb:PutItem",
      "dynamodb:UpdateItem",
      "dynamodb:BatchWriteItem",
    ]
    resources = [aws_dynamodb_table.records.arn]
  }
}

resource "aws_iam_role_policy" "ingest" {
  name   = "${var.project_prefix}-ingest-policy"
  role   = aws_iam_role.ingest.id
  policy = data.aws_iam_policy_document.ingest_permissions.json
}

resource "aws_lambda_function" "ingest" {
  function_name    = "${var.project_prefix}-ingest"
  role             = aws_iam_role.ingest.arn
  handler          = "ingest.handler.lambda_handler"
  runtime          = "python3.13"
  memory_size      = 256
  timeout          = 30
  filename         = data.archive_file.ingest.output_path
  source_code_hash = data.archive_file.ingest.output_base64sha256

  environment {
    variables = {
      TABLE_NAME   = aws_dynamodb_table.records.name
      MAX_ATTEMPTS = tostring(var.ingest_max_receive_count)
    }
  }

  depends_on = [
    aws_cloudwatch_log_group.ingest,
    aws_iam_role_policy.ingest,
  ]
}

resource "aws_lambda_event_source_mapping" "ingest_sqs" {
  event_source_arn        = aws_sqs_queue.ingest.arn
  function_name           = aws_lambda_function.ingest.arn
  batch_size              = 5
  function_response_types = ["ReportBatchItemFailures"]
}
