variable "aws_region" {
  description = "AWS region for all resources"
  type        = string
  default     = "eu-west-2"
}

variable "project_prefix" {
  description = "Name prefix for all resources"
  type        = string
  default     = "cico"
}

variable "alert_email" {
  description = "Email address for SNS alarm and Batch failure notifications (leave empty to skip subscription)"
  type        = string
  default     = ""
}

variable "ingest_max_receive_count" {
  description = "Maximum SQS receive attempts before routing a failing file to the DLQ"
  type        = number
  default     = 3
}
