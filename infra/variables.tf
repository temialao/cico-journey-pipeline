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
