import json
from pathlib import Path
from urllib.parse import quote_plus

from boto3.dynamodb.conditions import Key

from ingest.handler import lambda_handler

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
BAD_STATIONS_CSV = "\n".join(
    [
        "event_id,customer_id,event_type,station_code,event_time",
        "E1,C001,CHECK_IN,LDS,2026-11-18T08:00:00Z",
        "E2,C001,CHECK_OUT,XXX,2026-11-18T08:30:00Z",
        "E3,C002,CHECK_IN,YYY,2026-11-18T09:00:00Z",
        "E4,C002,CHECK_OUT,ZZZ,2026-11-18T09:30:00Z",
    ]
).encode("utf-8")


def _make_sqs_s3_event(
    bucket: str,
    key: str,
    message_id: str = "msg-1",
    url_encode_key: bool = True,
) -> dict:
    encoded_key = quote_plus(key) if url_encode_key else key
    s3_body = {
        "Records": [
            {
                "eventSource": "aws:s3",
                "eventName": "ObjectCreated:Put",
                "s3": {
                    "bucket": {"name": bucket},
                    "object": {"key": encoded_key},
                },
            }
        ]
    }
    return {
        "Records": [
            {
                "messageId": message_id,
                "body": json.dumps(s3_body),
            }
        ]
    }


def _query_day_events(table, service_day: str) -> list[dict]:
    resp = table.query(KeyConditionExpression=Key("pk").eq(f"DAY#{service_day}"))
    return resp["Items"]


def _get_file_status(table, file_id: str) -> dict | None:
    resp = table.get_item(Key={"pk": f"FILE#{file_id}", "sk": "STATUS"})
    return resp.get("Item")


def test_valid_file_stores_all_events_and_marks_processed(aws_resources: dict) -> None:
    s3 = aws_resources["s3"]
    table = aws_resources["table"]
    bucket = aws_resources["landing_bucket"]
    key = "incoming/supplier-a/events_good.csv"

    csv_bytes = (DATA_DIR / "events_good.csv").read_bytes()
    s3.put_object(Bucket=bucket, Key=key, Body=csv_bytes)

    result = lambda_handler(_make_sqs_s3_event(bucket, key, message_id="msg-good"), None)

    assert result == {"batchItemFailures": []}

    events = _query_day_events(table, "2026-11-18")
    assert len(events) == 41

    status = _get_file_status(table, "supplier-a/events_good")
    assert status is not None
    assert status["status"] == "PROCESSED"
    assert status["row_count"] == 41
    assert status["stored_count"] == 41
    assert status["bad_row_count"] == 0


def test_reprocessing_same_file_is_idempotent(aws_resources: dict) -> None:
    s3 = aws_resources["s3"]
    table = aws_resources["table"]
    bucket = aws_resources["landing_bucket"]
    key = "incoming/supplier-a/events_good.csv"

    s3.put_object(Bucket=bucket, Key=key, Body=(DATA_DIR / "events_good.csv").read_bytes())

    first = lambda_handler(_make_sqs_s3_event(bucket, key, message_id="msg-1"), None)
    second = lambda_handler(_make_sqs_s3_event(bucket, key, message_id="msg-2"), None)

    assert first == {"batchItemFailures": []}
    assert second == {"batchItemFailures": []}

    events = _query_day_events(table, "2026-11-18")
    assert len(events) == 41

    status = _get_file_status(table, "supplier-a/events_good")
    assert status is not None
    assert status["status"] == "PROCESSED"
    assert status["row_count"] == 41


def test_few_bad_rows_are_skipped_and_counted(aws_resources: dict) -> None:
    s3 = aws_resources["s3"]
    table = aws_resources["table"]
    bucket = aws_resources["landing_bucket"]
    key = "incoming/supplier-a/events_mixed.csv"

    csv_content = "\n".join(
        [
            "event_id,customer_id,event_type,station_code,event_time",
            "E1,C001,CHECK_IN,LDS,2026-11-18T08:00:00Z",
            "E2,C001,CHECK_OUT,SHF,2026-11-18T08:50:00Z",
            "E3,C002,CHECK_IN,NOT,2026-11-18T09:00:00Z",
            "E4,C002,CHECK_OUT,DBY,2026-11-18T09:40:00Z",
            "E5,C003,CHECK_IN,HGT,2026-11-18T10:00:00Z",
            "E6,C003,CHECK_OUT,LDS,2026-11-18T10:35:00Z",
            "E7,C004,CHECK_IN,ZZZ,2026-11-18T11:00:00Z",  # unknown station
            "E8,C004,TAP_IN,LDS,2026-11-18T11:05:00Z",  # bad event_type
            "E9,C004,CHECK_OUT,SHF,not-a-timestamp",  # bad event_time
        ]
    )
    s3.put_object(Bucket=bucket, Key=key, Body=csv_content.encode("utf-8"))

    result = lambda_handler(_make_sqs_s3_event(bucket, key, message_id="msg-mixed"), None)

    assert result == {"batchItemFailures": []}

    events = _query_day_events(table, "2026-11-18")
    assert len(events) == 6
    assert {e["event_id"] for e in events} == {"E1", "E2", "E3", "E4", "E5", "E6"}

    status = _get_file_status(table, "supplier-a/events_mixed")
    assert status is not None
    assert status["status"] == "PROCESSED"
    assert status["row_count"] == 9
    assert status["stored_count"] == 6
    assert status["bad_row_count"] == 3


def test_more_than_half_bad_rows_fails_file_and_returns_batch_failure(aws_resources: dict) -> None:
    s3 = aws_resources["s3"]
    table = aws_resources["table"]
    bucket = aws_resources["landing_bucket"]
    key = "incoming/supplier-b/events_bad.csv"

    s3.put_object(Bucket=bucket, Key=key, Body=BAD_STATIONS_CSV)

    result = lambda_handler(_make_sqs_s3_event(bucket, key, message_id="msg-bad"), None)

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-bad"}]}

    # No events should be stored for a failed feed
    assert _query_day_events(table, "2026-11-18") == []

    status = _get_file_status(table, "supplier-b/events_bad")
    assert status is not None
    assert status["status"] == "FAILED"
    assert status["row_count"] == 4
    assert status["bad_row_count"] == 3
    assert status["reason"]
    assert status["reject_summary"] == ["unknown station_code x3 (XXX, YYY, ZZZ)"]


def test_lowercase_station_codes_rejected(aws_resources: dict) -> None:
    s3 = aws_resources["s3"]
    table = aws_resources["table"]
    bucket = aws_resources["landing_bucket"]
    key = "incoming/supplier-b/events_lowercase_codes.csv"

    s3.put_object(
        Bucket=bucket,
        Key=key,
        Body=(DATA_DIR / "events_lowercase_codes.csv").read_bytes(),
    )

    result = lambda_handler(_make_sqs_s3_event(bucket, key, message_id="msg-lower"), None)

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-lower"}]}
    assert _query_day_events(table, "2026-11-18") == []

    status = _get_file_status(table, "supplier-b/events_lowercase_codes")
    assert status is not None
    assert status["status"] == "FAILED"
    assert status["row_count"] == 20
    assert status["bad_row_count"] == 20
    assert status["reject_summary"] == ["unknown station_code x20 (lds, hgt, don)"]


def test_missing_required_column_fails_file_and_returns_batch_failure(aws_resources: dict) -> None:
    s3 = aws_resources["s3"]
    table = aws_resources["table"]
    bucket = aws_resources["landing_bucket"]
    key = "incoming/supplier-c/missing_col.csv"

    csv_content = "\n".join(
        [
            "event_id,customer_id,event_type,event_time",
            "E1,C001,CHECK_IN,2026-11-18T08:00:00Z",
        ]
    )
    s3.put_object(Bucket=bucket, Key=key, Body=csv_content.encode("utf-8"))

    result = lambda_handler(_make_sqs_s3_event(bucket, key, message_id="msg-missing"), None)

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-missing"}]}

    status = _get_file_status(table, "supplier-c/missing_col")
    assert status is not None
    assert status["status"] == "FAILED"
    assert "station_code" in status["reason"]


def test_s3_test_event_is_ignored(aws_resources: dict) -> None:
    table = aws_resources["table"]
    event = {
        "Records": [
            {
                "messageId": "msg-test-event",
                "body": json.dumps(
                    {
                        "Service": "Amazon S3",
                        "Event": "s3:TestEvent",
                        "Time": "2026-11-18T00:00:00.000Z",
                        "Bucket": aws_resources["landing_bucket"],
                    }
                ),
            }
        ]
    }

    result = lambda_handler(event, None)

    assert result == {"batchItemFailures": []}
    assert table.scan()["Items"] == []


def test_partial_batch_failure_isolates_bad_file_and_decodes_url_key(aws_resources: dict) -> None:
    s3 = aws_resources["s3"]
    table = aws_resources["table"]
    bucket = aws_resources["landing_bucket"]

    good_key = "incoming/supplier-a/events good+1.csv"
    bad_key = "incoming/supplier-b/events_bad.csv"

    s3.put_object(Bucket=bucket, Key=good_key, Body=(DATA_DIR / "events_good.csv").read_bytes())
    s3.put_object(Bucket=bucket, Key=bad_key, Body=BAD_STATIONS_CSV)

    event = {
        "Records": [
            _make_sqs_s3_event(bucket, good_key, message_id="msg-good")["Records"][0],
            _make_sqs_s3_event(bucket, bad_key, message_id="msg-bad")["Records"][0],
        ]
    }

    result = lambda_handler(event, None)

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-bad"}]}
    assert len(_query_day_events(table, "2026-11-18")) == 41

    good_status = _get_file_status(table, "supplier-a/events good+1")
    bad_status = _get_file_status(table, "supplier-b/events_bad")
    assert good_status is not None and good_status["status"] == "PROCESSED"
    assert bad_status is not None and bad_status["status"] == "FAILED"


def test_structured_json_logs_emitted_with_correlation_id_and_stage(
    aws_resources: dict, capsys
) -> None:
    s3 = aws_resources["s3"]
    bucket = aws_resources["landing_bucket"]
    key = "incoming/supplier-a/events_good.csv"
    s3.put_object(Bucket=bucket, Key=key, Body=(DATA_DIR / "events_good.csv").read_bytes())

    lambda_handler(_make_sqs_s3_event(bucket, key, message_id="msg-logs"), None)

    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(lines) >= 3
    parsed = [json.loads(line) for line in lines]
    assert [entry["stage"] for entry in parsed] == ["received", "validated", "stored"]
    for entry in parsed:
        assert entry["correlation_id"] == "supplier-a/events_good"
        assert "level" in entry
        assert "message" in entry


def test_failed_log_includes_attempt_and_max_attempts(
    aws_resources: dict, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("MAX_ATTEMPTS", "3")
    s3 = aws_resources["s3"]
    bucket = aws_resources["landing_bucket"]
    key = "incoming/supplier-b/events_bad.csv"
    s3.put_object(Bucket=bucket, Key=key, Body=BAD_STATIONS_CSV)

    event = _make_sqs_s3_event(bucket, key, message_id="msg-attempt")
    event["Records"][0]["attributes"] = {"ApproximateReceiveCount": "3"}

    result = lambda_handler(event, None)

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-attempt"}]}
    logs = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    failed_logs = [entry for entry in logs if entry["stage"] == "failed"]
    assert len(failed_logs) == 1
    assert failed_logs[0]["attempt"] == 3
    assert failed_logs[0]["max_attempts"] == 3
