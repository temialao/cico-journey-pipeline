output "landing_bucket_name" {
  description = "Name of the S3 landing bucket for supplier CSV uploads"
  value       = aws_s3_bucket.landing.bucket
}

output "landing_bucket_arn" {
  description = "ARN of the S3 landing bucket"
  value       = aws_s3_bucket.landing.arn
}

output "exports_bucket_name" {
  description = "Name of the S3 exports bucket"
  value       = aws_s3_bucket.exports.bucket
}

output "exports_bucket_arn" {
  description = "ARN of the S3 exports bucket"
  value       = aws_s3_bucket.exports.arn
}

output "ingest_queue_name" {
  description = "Name of the SQS ingest queue"
  value       = aws_sqs_queue.ingest.name
}

output "ingest_queue_url" {
  description = "URL of the SQS ingest queue"
  value       = aws_sqs_queue.ingest.url
}

output "ingest_queue_arn" {
  description = "ARN of the SQS ingest queue"
  value       = aws_sqs_queue.ingest.arn
}

output "ingest_dlq_name" {
  description = "Name of the SQS ingest dead-letter queue"
  value       = aws_sqs_queue.ingest_dlq.name
}

output "ingest_dlq_url" {
  description = "URL of the SQS ingest dead-letter queue"
  value       = aws_sqs_queue.ingest_dlq.url
}

output "dlq_url" {
  description = "URL of the SQS ingest dead-letter queue (alias)"
  value       = aws_sqs_queue.ingest_dlq.url
}

output "ingest_dlq_arn" {
  description = "ARN of the SQS ingest dead-letter queue"
  value       = aws_sqs_queue.ingest_dlq.arn
}

output "dynamodb_table_name" {
  description = "Name of the DynamoDB single table"
  value       = aws_dynamodb_table.records.name
}

output "dynamodb_table_arn" {
  description = "ARN of the DynamoDB single table"
  value       = aws_dynamodb_table.records.arn
}

output "ingest_lambda_name" {
  description = "Name of the ingest Lambda function"
  value       = aws_lambda_function.ingest.function_name
}

output "ingest_lambda_arn" {
  description = "ARN of the ingest Lambda function"
  value       = aws_lambda_function.ingest.arn
}

output "ingest_log_group_name" {
  description = "CloudWatch log group name for the ingest Lambda"
  value       = aws_cloudwatch_log_group.ingest.name
}

output "ecr_repository_name" {
  description = "Name of the ECR repository for the fare job image"
  value       = aws_ecr_repository.fare_job.name
}

output "ecr_repository_url" {
  description = "URL of the ECR repository for the fare job image"
  value       = aws_ecr_repository.fare_job.repository_url
}

output "batch_compute_environment_name" {
  description = "Name of the AWS Batch Fargate compute environment"
  value       = aws_batch_compute_environment.fares.name
}

output "batch_job_queue_name" {
  description = "Name of the AWS Batch fare job queue"
  value       = aws_batch_job_queue.fares.name
}

output "batch_job_queue_arn" {
  description = "ARN of the AWS Batch fare job queue"
  value       = aws_batch_job_queue.fares.arn
}

output "batch_job_definition_name" {
  description = "Name of the AWS Batch fare job definition"
  value       = aws_batch_job_definition.fare_job.name
}

output "batch_job_definition_arn" {
  description = "ARN of the AWS Batch fare job definition"
  value       = aws_batch_job_definition.fare_job.arn
}

output "fare_job_log_group_name" {
  description = "CloudWatch log group name for the AWS Batch fare job"
  value       = aws_cloudwatch_log_group.fare_job.name
}

output "nightly_fares_rule_name" {
  description = "Name of the EventBridge nightly schedule rule"
  value       = aws_cloudwatch_event_rule.nightly_fares.name
}

output "api_url" {
  description = "Full invoke URL for the v1 data-sharing REST API"
  value       = aws_api_gateway_stage.v1.invoke_url
}

output "api_key" {
  description = "API key value for operator access to the data-sharing REST API"
  value       = aws_api_gateway_api_key.operator.value
  sensitive   = true
}

output "api_lambda_name" {
  description = "Name of the API Lambda function"
  value       = aws_lambda_function.api.function_name
}

output "api_lambda_arn" {
  description = "ARN of the API Lambda function"
  value       = aws_lambda_function.api.arn
}

output "api_log_group_name" {
  description = "CloudWatch log group name for the API Lambda"
  value       = aws_cloudwatch_log_group.api.name
}

output "alerts_topic_arn" {
  description = "ARN of the SNS alerts topic"
  value       = aws_sns_topic.alerts.arn
}

output "dashboard_name" {
  description = "Name of the CloudWatch overview dashboard"
  value       = aws_cloudwatch_dashboard.overview.dashboard_name
}

output "dashboard_url" {
  description = "Direct AWS Console URL for the CloudWatch overview dashboard"
  value       = "https://${var.aws_region}.console.aws.amazon.com/cloudwatch/home?region=${var.aws_region}#dashboards:name=${aws_cloudwatch_dashboard.overview.dashboard_name}"
}
