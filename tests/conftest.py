from collections.abc import Iterator

import boto3
import pytest
from moto import mock_aws

TEST_TABLE_NAME = "cico-records"
TEST_LANDING_BUCKET = "cico-landing-test"
TEST_EXPORTS_BUCKET = "cico-exports-test"


@pytest.fixture(autouse=True)
def aws_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force dummy AWS credentials so tests never touch real AWS."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SECURITY_TOKEN", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-2")
    monkeypatch.delenv("AWS_PROFILE", raising=False)


@pytest.fixture
def aws_resources(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict]:
    """Spin up moto S3 buckets and the cico-records DynamoDB table."""
    monkeypatch.setenv("TABLE_NAME", TEST_TABLE_NAME)
    monkeypatch.setenv("EXPORT_BUCKET", TEST_EXPORTS_BUCKET)

    with mock_aws():
        s3 = boto3.client("s3", region_name="eu-west-2")
        s3.create_bucket(
            Bucket=TEST_LANDING_BUCKET,
            CreateBucketConfiguration={"LocationConstraint": "eu-west-2"},
        )
        s3.create_bucket(
            Bucket=TEST_EXPORTS_BUCKET,
            CreateBucketConfiguration={"LocationConstraint": "eu-west-2"},
        )

        dynamodb = boto3.resource("dynamodb", region_name="eu-west-2")
        table = dynamodb.create_table(
            TableName=TEST_TABLE_NAME,
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        table.wait_until_exists()

        yield {
            "s3": s3,
            "dynamodb": dynamodb,
            "table": table,
            "landing_bucket": TEST_LANDING_BUCKET,
            "exports_bucket": TEST_EXPORTS_BUCKET,
            "table_name": TEST_TABLE_NAME,
        }
