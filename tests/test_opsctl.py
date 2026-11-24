import json
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import MagicMock

import boto3
import opsctl
import pytest
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from common.schema import (
    FILE_STATUS_SK,
    RUN_STATUS_SK,
    event_pk,
    event_sk,
    file_pk,
    run_pk,
    validate_csv,
)
from common.stations import load_stations

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
SERVICE_DAY = "2026-11-18"


def _seed_supplier_a_events(table) -> int:
    csv_text = (DATA_DIR / "events_good.csv").read_text(encoding="utf-8")
    result = validate_csv(csv_text, load_stations())
    with table.batch_writer() as batch:
        for evt in result.events:
            batch.put_item(
                Item={
                    "pk": event_pk(evt.service_day),
                    "sk": event_sk(evt.customer_id, evt.event_time, evt.event_id),
                    "entity_type": "EVENT",
                    "event_id": evt.event_id,
                    "customer_id": evt.customer_id,
                    "event_type": evt.event_type,
                    "station_code": evt.station_code,
                    "event_time": evt.event_time,
                    "service_day": evt.service_day,
                    "supplier_id": "supplier-a",
                    "file_id": "supplier-a/events_good",
                }
            )
    table.put_item(
        Item={
            "pk": file_pk("supplier-a/events_good"),
            "sk": FILE_STATUS_SK,
            "entity_type": "FILE",
            "file_id": "supplier-a/events_good",
            "supplier_id": "supplier-a",
            "file_name": "events_good",
            "status": "PROCESSED",
            "row_count": 41,
            "stored_count": 41,
            "bad_row_count": 0,
        }
    )
    return len(result.events)


def _setup_queues(sqs_client) -> tuple[str, str, str, str]:
    dlq = sqs_client.create_queue(QueueName="cico-ingest-dlq")
    dlq_url = dlq["QueueUrl"]
    dlq_arn = sqs_client.get_queue_attributes(QueueUrl=dlq_url, AttributeNames=["QueueArn"])[
        "Attributes"
    ]["QueueArn"]
    queue = sqs_client.create_queue(QueueName="cico-ingest")
    queue_url = queue["QueueUrl"]
    queue_arn = sqs_client.get_queue_attributes(QueueUrl=queue_url, AttributeNames=["QueueArn"])[
        "Attributes"
    ]["QueueArn"]
    return queue_url, queue_arn, dlq_url, dlq_arn


def test_status_uses_get_item_for_last_n_days_without_scanning(
    aws_resources: dict, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    table = aws_resources["table"]
    sqs = boto3.client("sqs", region_name="eu-west-2")
    queue_url, _, dlq_url, _ = _setup_queues(sqs)
    sqs.send_message(QueueUrl=dlq_url, MessageBody=json.dumps({"test": 1}))

    # Seed two runs: one inside 14-day window (2026-11-18) and one outside (2026-10-01)
    table.put_item(
        Item={
            "pk": run_pk("2026-11-18"),
            "sk": RUN_STATUS_SK,
            "service_day": "2026-11-18",
            "status": "SUCCEEDED",
            "journey_count": 21,
            "incomplete_count": 1,
            "total_revenue_pence": 24510,
        }
    )
    table.put_item(
        Item={
            "pk": run_pk("2026-10-01"),
            "sk": RUN_STATUS_SK,
            "service_day": "2026-10-01",
            "status": "FAILED",
            "journey_count": 0,
            "incomplete_count": 0,
            "total_revenue_pence": 0,
        }
    )

    # Guard: status must NEVER call table.scan
    def forbid_scan(*_args, **_kwargs):
        raise AssertionError("status must not scan the DynamoDB table")

    monkeypatch.setattr(table, "scan", forbid_scan)

    cw = MagicMock()
    cw.describe_alarms.return_value = {
        "MetricAlarms": [
            {"AlarmName": "cico-ingest-dlq-messages", "StateValue": "ALARM"},
            {"AlarmName": "cico-ingest-lambda-errors", "StateValue": "OK"},
        ]
    }

    code = opsctl.cmd_status(
        days=14,
        today=date(2026, 11, 24),
        table=table,
        sqs_client=sqs,
        cw_client=cw,
        ingest_queue_url=queue_url,
        dlq_url=dlq_url,
    )

    assert code == 0
    out = capsys.readouterr().out
    assert "cico-ingest-dlq" in out
    assert "cico-ingest-dlq-messages" in out
    assert "2026-11-18" in out
    assert "2026-10-01" not in out
    assert "\033[32mSUCCEEDED\033[0m" in out
    assert "\033[31mALARM\033[0m" in out


def test_trace_file_shows_reject_summary_uses_last_modified_and_peeks_dlq(
    aws_resources: dict, capsys
) -> None:
    table = aws_resources["table"]
    s3 = aws_resources["s3"]
    bucket = aws_resources["landing_bucket"]
    key = "incoming/supplier-b/events_lowercase_codes.csv"
    s3.put_object(Bucket=bucket, Key=key, Body=b"event_id\n")

    sqs = boto3.client("sqs", region_name="eu-west-2")
    queue_url, _, dlq_url, dlq_arn = _setup_queues(sqs)
    sqs.set_queue_attributes(
        QueueUrl=queue_url,
        Attributes={
            "RedrivePolicy": json.dumps({"deadLetterTargetArn": dlq_arn, "maxReceiveCount": 3})
        },
    )

    file_id = "supplier-b/events_lowercase_codes"
    table.put_item(
        Item={
            "pk": file_pk(file_id),
            "sk": FILE_STATUS_SK,
            "file_id": file_id,
            "s3_bucket": bucket,
            "s3_key": key,
            "status": "FAILED",
            "row_count": 20,
            "stored_count": 0,
            "bad_row_count": 20,
            "reason": "Rejected 20/20 rows (100.0%), exceeding 50% threshold",
            "reject_summary": ["unknown station_code x20 (lds, hgt, don)"],
        }
    )
    sqs.send_message(
        QueueUrl=dlq_url,
        MessageBody=json.dumps(
            {
                "Records": [
                    {
                        "s3": {
                            "bucket": {"name": bucket},
                            "object": {"key": key},
                        }
                    }
                ]
            }
        ),
    )

    logs_client = MagicMock()
    logs_client.start_query.return_value = {"queryId": "q-1"}
    logs_client.get_query_results.return_value = {
        "status": "Complete",
        "results": [
            [
                {"field": "@timestamp", "value": "2026-11-24 10:00:00.000"},
                {"field": "stage", "value": "received"},
                {"field": "message", "value": "Received supplier file"},
            ],
            [
                {"field": "@timestamp", "value": "2026-11-24 10:00:01.000"},
                {"field": "stage", "value": "failed"},
                {"field": "message", "value": "Rejected 20/20 rows (100.0%)"},
                {"field": "attempt", "value": "3"},
                {"field": "max_attempts", "value": "3"},
            ],
        ],
    }

    last_mod = s3.head_object(Bucket=bucket, Key=key)["LastModified"]
    expected_start = int(last_mod.timestamp()) - 60

    code = opsctl.cmd_trace(
        file_id=file_id,
        table=table,
        s3_client=s3,
        sqs_client=sqs,
        logs_client=logs_client,
        ingest_queue_url=queue_url,
        dlq_url=dlq_url,
        sleep=lambda _s: None,
    )

    assert code == 0
    out = capsys.readouterr().out
    assert "\033[31mFAILED\033[0m" in out
    assert "Reject reasons:" in out
    assert "\033[31munknown station_code x20 (lds, hgt, don)\033[0m" in out
    assert "on DLQ after 3 failed attempts" in out
    assert "receive_count" not in out
    assert "3/3" in out

    # Logs query started at S3 LastModified - 60s
    assert logs_client.start_query.call_args.kwargs["startTime"] == expected_start

    # Confirm DLQ message was NOT deleted
    attrs = sqs.get_queue_attributes(
        QueueUrl=dlq_url,
        AttributeNames=["ApproximateNumberOfMessages"],
    )["Attributes"]
    assert int(attrs["ApproximateNumberOfMessages"]) == 1


def test_trace_since_override_bypasses_s3_last_modified(aws_resources: dict) -> None:
    table = aws_resources["table"]
    sqs = boto3.client("sqs", region_name="eu-west-2")
    queue_url, _, dlq_url, _ = _setup_queues(sqs)

    logs_client = MagicMock()
    logs_client.start_query.return_value = {"queryId": "q-since"}
    logs_client.get_query_results.return_value = {"status": "Complete", "results": []}

    fixed_now = int(datetime(2026, 11, 24, 16, 0, 0, tzinfo=UTC).timestamp())
    code = opsctl.cmd_trace(
        file_id="supplier-a/events_good",
        since="15m",
        table=table,
        s3_client=aws_resources["s3"],
        sqs_client=sqs,
        logs_client=logs_client,
        ingest_queue_url=queue_url,
        dlq_url=dlq_url,
        now_ts=fixed_now,
        sleep=lambda _s: None,
    )

    assert code == 0
    assert logs_client.start_query.call_args.kwargs["startTime"] == fixed_now - 900


def test_trace_run_filters_to_latest_log_stream_and_hides_succeeded_reason(
    aws_resources: dict, capsys
) -> None:
    table = aws_resources["table"]
    table.put_item(
        Item={
            "pk": run_pk(SERVICE_DAY),
            "sk": RUN_STATUS_SK,
            "service_day": SERVICE_DAY,
            "status": "SUCCEEDED",
            "event_count": 41,
            "journey_count": 21,
            "complete_count": 20,
            "incomplete_count": 1,
            "total_revenue_pence": 24510,
        }
    )

    batch_client = MagicMock()
    batch_client.list_jobs.side_effect = lambda **kwargs: {
        "jobSummaryList": [
            {
                "jobId": "job-abc",
                "jobName": f"cico-fare-job-{SERVICE_DAY}",
                "status": "SUCCEEDED",
                "createdAt": 1700000000000,
            }
        ]
        if kwargs["jobStatus"] == "SUCCEEDED"
        else []
    }
    batch_client.describe_jobs.return_value = {
        "jobs": [
            {
                "jobId": "job-abc",
                "jobName": f"cico-fare-job-{SERVICE_DAY}",
                "status": "SUCCEEDED",
                "statusReason": "Essential container in task exited",
                "container": {"exitCode": 0, "logStreamName": "fare-job/default/abc"},
            }
        ]
    }

    logs_client = MagicMock()
    logs_client.start_query.return_value = {"queryId": "q-run"}
    logs_client.get_query_results.return_value = {
        "status": "Complete",
        "results": [
            [
                {"field": "@timestamp", "value": "2026-11-24 10:05:00.000"},
                {"field": "stage", "value": "settled"},
                {"field": "message", "value": "Settled daily journeys and revenue"},
            ]
        ],
    }

    code = opsctl.cmd_trace_run(
        service_day=SERVICE_DAY,
        table=table,
        batch_client=batch_client,
        logs_client=logs_client,
        sleep=lambda _s: None,
    )

    assert code == 0
    out = capsys.readouterr().out
    assert "\033[32mSUCCEEDED\033[0m" in out
    assert "21" in out
    assert "24510" in out
    assert "job-abc" in out
    assert "Essential container in task exited" not in out
    assert "Settled daily journeys and revenue" in out

    query_str = logs_client.start_query.call_args.kwargs["queryString"]
    assert '@logStream = "fare-job/default/abc"' in query_str


def test_redrive_starts_message_move_task_and_polls_until_completed(capsys) -> None:
    sqs_client = MagicMock()
    sqs_client.start_message_move_task.return_value = {"taskHandle": "handle-1"}
    sqs_client.list_message_move_tasks.side_effect = [
        {
            "Results": [
                {
                    "TaskHandle": "handle-1",
                    "Status": "RUNNING",
                    "ApproximateNumberOfMessagesMoved": 0,
                    "ApproximateNumberOfMessagesToMove": 1,
                }
            ]
        },
        {
            "Results": [
                {
                    "TaskHandle": "handle-1",
                    "Status": "COMPLETED",
                    "ApproximateNumberOfMessagesMoved": 1,
                    "ApproximateNumberOfMessagesToMove": 1,
                }
            ]
        },
    ]

    code = opsctl.cmd_redrive(
        sqs_client=sqs_client,
        dlq_arn="arn:aws:sqs:eu-west-2:123456789012:cico-ingest-dlq",
        ingest_queue_arn="arn:aws:sqs:eu-west-2:123456789012:cico-ingest",
        sleep=lambda _s: None,
    )

    assert code == 0
    sqs_client.start_message_move_task.assert_called_once_with(
        SourceArn="arn:aws:sqs:eu-west-2:123456789012:cico-ingest-dlq",
        DestinationArn="arn:aws:sqs:eu-west-2:123456789012:cico-ingest",
    )
    out = capsys.readouterr().out
    assert "COMPLETED" in out


def test_rerun_submits_and_returns_zero_on_succeeded(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict] = []

    def fake_submit_and_wait(**kwargs):
        calls.append(kwargs)
        return {"jobId": "job-999", "status": "SUCCEEDED"}

    monkeypatch.setattr(opsctl, "submit_and_wait", fake_submit_and_wait)

    code = opsctl.cmd_rerun(
        service_day=SERVICE_DAY,
        job_queue="cico-fares",
        job_definition="cico-fare-job",
    )

    assert code == 0
    assert calls[0]["service_day"] == SERVICE_DAY
    assert calls[0]["job_queue"] == "cico-fares"


def test_reset_demo_deletes_only_supplier_b_keeps_41_supplier_a_events_and_reruns(
    aws_resources: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    table = aws_resources["table"]
    sqs = boto3.client("sqs", region_name="eu-west-2")
    ingest_queue_url, _, dlq_url, _ = _setup_queues(sqs)

    supplier_a_count = _seed_supplier_a_events(table)
    assert supplier_a_count == 41

    # Seed supplier B file status + events:
    # 1) events tagged with supplier_id / file_id
    # 2) a legacy supplier B event WITHOUT supplier_id/file_id (must still match C007-C010)
    table.put_item(
        Item={
            "pk": file_pk("supplier-b/events_lowercase_codes"),
            "sk": FILE_STATUS_SK,
            "file_id": "supplier-b/events_lowercase_codes",
            "status": "PROCESSED",
            "row_count": 20,
        }
    )
    table.put_item(
        Item={
            "pk": event_pk(SERVICE_DAY),
            "sk": event_sk("C007", "2026-11-18T08:00:00Z", "E101"),
            "event_id": "E101",
            "customer_id": "C007",
            "event_type": "CHECK_IN",
            "station_code": "LDS",
            "event_time": "2026-11-18T08:00:00Z",
            "service_day": SERVICE_DAY,
            "supplier_id": "supplier-b",
            "file_id": "supplier-b/events_lowercase_codes",
        }
    )
    table.put_item(
        Item={
            "pk": event_pk(SERVICE_DAY),
            "sk": event_sk("C008", "2026-11-18T09:00:00Z", "E107"),
            "event_id": "E107",
            "customer_id": "C008",
            "event_type": "CHECK_IN",
            "station_code": "SHF",
            "event_time": "2026-11-18T09:00:00Z",
            "service_day": SERVICE_DAY,
            # Intentionally no supplier_id or file_id to exercise C007-C010 fallback
        }
    )
    sqs.send_message(QueueUrl=ingest_queue_url, MessageBody=json.dumps({"mid_retry": True}))
    sqs.send_message(QueueUrl=dlq_url, MessageBody=json.dumps({"broken": True}))

    purge_order: list[str] = []
    real_purge = sqs.purge_queue

    def tracked_purge(*, QueueUrl: str):
        purge_order.append(QueueUrl)
        return real_purge(QueueUrl=QueueUrl)

    monkeypatch.setattr(sqs, "purge_queue", tracked_purge)

    rerun_calls: list[dict] = []

    def fake_rerun(**kwargs):
        rerun_calls.append(kwargs)
        return {"jobId": "job-reset", "status": "SUCCEEDED"}

    monkeypatch.setattr(opsctl, "submit_and_wait", fake_rerun)

    code = opsctl.cmd_reset_demo(
        service_day=SERVICE_DAY,
        table=table,
        sqs_client=sqs,
        ingest_queue_url=ingest_queue_url,
        dlq_url=dlq_url,
        job_queue="cico-fares",
        job_definition="cico-fare-job",
    )

    assert code == 0

    # Supplier B status item deleted; Supplier A status item preserved
    assert (
        table.get_item(
            Key={"pk": file_pk("supplier-b/events_lowercase_codes"), "sk": FILE_STATUS_SK}
        ).get("Item")
        is None
    )
    assert (
        table.get_item(Key={"pk": file_pk("supplier-a/events_good"), "sk": FILE_STATUS_SK}).get(
            "Item"
        )
        is not None
    )

    # Exactly Supplier A's 41 events remain
    remaining = table.query(KeyConditionExpression=Key("pk").eq(event_pk(SERVICE_DAY)))["Items"]
    assert len(remaining) == 41
    assert all(item["supplier_id"] == "supplier-a" for item in remaining)
    assert all(item["customer_id"] not in {"C007", "C008", "C009", "C010"} for item in remaining)

    # Ingest queue purged BEFORE DLQ, and both are empty
    assert purge_order == [ingest_queue_url, dlq_url]
    ingest_depth = int(
        sqs.get_queue_attributes(
            QueueUrl=ingest_queue_url,
            AttributeNames=["ApproximateNumberOfMessages"],
        )["Attributes"]["ApproximateNumberOfMessages"]
    )
    dlq_depth = int(
        sqs.get_queue_attributes(
            QueueUrl=dlq_url,
            AttributeNames=["ApproximateNumberOfMessages"],
        )["Attributes"]["ApproximateNumberOfMessages"]
    )
    assert ingest_depth == 0
    assert dlq_depth == 0

    # Fare job re-run triggered for 2026-11-18
    assert len(rerun_calls) == 1
    assert rerun_calls[0]["service_day"] == SERVICE_DAY


def test_reset_demo_handles_purge_queue_in_progress_on_both_queues(
    aws_resources: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    table = aws_resources["table"]
    sqs = MagicMock()
    sqs.purge_queue.side_effect = ClientError(
        {"Error": {"Code": "PurgeQueueInProgress", "Message": "Only one purge per 60s"}},
        "PurgeQueue",
    )
    monkeypatch.setattr(
        opsctl,
        "submit_and_wait",
        lambda **_kwargs: {"jobId": "job-reset", "status": "SUCCEEDED"},
    )

    code = opsctl.cmd_reset_demo(
        service_day=SERVICE_DAY,
        table=table,
        sqs_client=sqs,
        ingest_queue_url="https://sqs.eu-west-2.amazonaws.com/123/cico-ingest",
        dlq_url="https://sqs.eu-west-2.amazonaws.com/123/cico-ingest-dlq",
        job_queue="cico-fares",
        job_definition="cico-fare-job",
    )

    assert code == 0
    assert sqs.purge_queue.call_count == 2
