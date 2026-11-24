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
