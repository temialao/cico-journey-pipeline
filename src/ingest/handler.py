import json
import os
from datetime import UTC, datetime
from typing import Any
from urllib.parse import unquote_plus

import boto3

from common.log import log_event
from common.schema import (
    FILE_STATUS_SK,
    Event,
    event_pk,
    event_sk,
    file_pk,
    parse_s3_key,
    summarize_errors,
    validate_csv,
)
from common.stations import load_stations


class _FileIngestError(Exception):
    """Raised when a file fails validation and its SQS message should be retried."""


def _get_s3_client() -> Any:
    return boto3.client("s3")


def _get_table() -> Any:
    table_name = os.environ["TABLE_NAME"]
    return boto3.resource("dynamodb").Table(table_name)


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _put_file_received(
    table: Any,
    *,
    file_id: str,
    supplier_id: str,
    file_name: str,
    bucket: str,
    key: str,
) -> None:
    table.put_item(
        Item={
            "pk": file_pk(file_id),
            "sk": FILE_STATUS_SK,
            "entity_type": "FILE",
            "file_id": file_id,
            "supplier_id": supplier_id,
            "file_name": file_name,
            "s3_bucket": bucket,
            "s3_key": key,
            "status": "RECEIVED",
            "updated_at": _utc_now_iso(),
        }
    )


def _update_file_status(
    table: Any,
    *,
    file_id: str,
    status: str,
    row_count: int,
    stored_count: int,
    bad_row_count: int,
    reason: str | None = None,
    reject_summary: list[str] | None = None,
) -> None:
    update_parts = [
        "#status = :status",
        "row_count = :row_count",
        "stored_count = :stored_count",
        "bad_row_count = :bad_row_count",
        "updated_at = :updated_at",
    ]
    remove_parts: list[str] = []
    expr_values: dict[str, Any] = {
        ":status": status,
        ":row_count": row_count,
        ":stored_count": stored_count,
        ":bad_row_count": bad_row_count,
        ":updated_at": _utc_now_iso(),
    }

    if reason is not None:
        update_parts.append("reason = :reason")
        expr_values[":reason"] = reason
    else:
        remove_parts.append("reason")

    if reject_summary:
        update_parts.append("reject_summary = :reject_summary")
        expr_values[":reject_summary"] = reject_summary
    else:
        remove_parts.append("reject_summary")

    update_expr = f"SET {', '.join(update_parts)}"
    if remove_parts:
        update_expr = f"{update_expr} REMOVE {', '.join(remove_parts)}"

    table.update_item(
        Key={"pk": file_pk(file_id), "sk": FILE_STATUS_SK},
        UpdateExpression=update_expr,
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues=expr_values,
    )


def _store_events(
    table: Any,
    events: list[Event],
    *,
    supplier_id: str,
    file_id: str,
) -> None:
    with table.batch_writer(overwrite_by_pkeys=["pk", "sk"]) as batch:
        for evt in events:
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
                    "supplier_id": supplier_id,
                    "file_id": file_id,
                }
            )


def _process_s3_object(
    s3_client: Any,
    table: Any,
    *,
    bucket: str,
    key: str,
    attempt: int,
    max_attempts: int,
) -> None:
    supplier_id, file_name, file_id = parse_s3_key(key)
    _put_file_received(
        table,
        file_id=file_id,
        supplier_id=supplier_id,
        file_name=file_name,
        bucket=bucket,
        key=key,
    )
    log_event(
        "INFO",
        "Received supplier file",
        correlation_id=file_id,
        stage="received",
        bucket=bucket,
        key=key,
    )

    response = s3_client.get_object(Bucket=bucket, Key=key)
    csv_text = response["Body"].read().decode("utf-8")

    result = validate_csv(csv_text, load_stations())
    if result.missing_columns:
        reason = f"Missing required columns: {', '.join(result.missing_columns)}"
        reject_summary = [f"missing required columns ({', '.join(result.missing_columns)})"]
        _update_file_status(
            table,
            file_id=file_id,
            status="FAILED",
            row_count=0,
            stored_count=0,
            bad_row_count=0,
            reason=reason,
            reject_summary=reject_summary,
        )
        log_event(
            "ERROR",
            reason,
            correlation_id=file_id,
            stage="failed",
            attempt=attempt,
            max_attempts=max_attempts,
            missing_columns=list(result.missing_columns),
        )
        raise _FileIngestError(reason)

    reject_summary = summarize_errors(result.errors)

    log_event(
        "INFO",
        "Validated supplier file",
        correlation_id=file_id,
        stage="validated",
        row_count=result.total_rows,
        valid_count=len(result.events),
        bad_row_count=result.bad_row_count,
    )

    if result.exceeds_failure_threshold:
        pct = round(result.rejection_rate * 100, 1)
        reason = (
            f"Rejected {result.bad_row_count}/{result.total_rows} rows ({pct}%), "
            "exceeding 50% threshold"
        )
        _update_file_status(
            table,
            file_id=file_id,
            status="FAILED",
            row_count=result.total_rows,
            stored_count=0,
            bad_row_count=result.bad_row_count,
            reason=reason,
            reject_summary=reject_summary,
        )
        log_event(
            "ERROR",
            reason,
            correlation_id=file_id,
            stage="failed",
            attempt=attempt,
            max_attempts=max_attempts,
            row_count=result.total_rows,
            bad_row_count=result.bad_row_count,
            reject_summary=reject_summary,
            sample_errors=[err.reason for err in result.errors[:5]],
        )
        raise _FileIngestError(reason)

    _store_events(table, result.events, supplier_id=supplier_id, file_id=file_id)
    _update_file_status(
        table,
        file_id=file_id,
        status="PROCESSED",
        row_count=result.total_rows,
        stored_count=len(result.events),
        bad_row_count=result.bad_row_count,
        reject_summary=reject_summary or None,
    )
    log_event(
        "INFO",
        "Stored supplier events",
        correlation_id=file_id,
        stage="stored",
        row_count=result.total_rows,
        stored_count=len(result.events),
        bad_row_count=result.bad_row_count,
    )


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, list[dict[str, str]]]:
    """Process SQS batch of S3 upload notifications with partial batch failure reporting."""
    s3_client = _get_s3_client()
    table = _get_table()
    max_attempts = int(os.environ.get("MAX_ATTEMPTS", "3"))
    batch_item_failures: list[dict[str, str]] = []

    for sqs_record in event.get("Records", []):
        message_id = sqs_record["messageId"]
        correlation_id = message_id
        raw_receive_count = (sqs_record.get("attributes") or {}).get("ApproximateReceiveCount", "1")
        try:
            attempt = int(raw_receive_count)
        except (TypeError, ValueError):
            attempt = 1

        try:
            body = json.loads(sqs_record["body"])
            if body.get("Event") == "s3:TestEvent":
                log_event(
                    "INFO",
                    "Ignoring S3 test event",
                    correlation_id=message_id,
                    stage="received",
                    bucket=body.get("Bucket"),
                )
                continue

            for s3_record in body.get("Records", []):
                bucket = s3_record["s3"]["bucket"]["name"]
                key = unquote_plus(s3_record["s3"]["object"]["key"])
                try:
                    _, _, correlation_id = parse_s3_key(key)
                except ValueError:
                    correlation_id = message_id
                _process_s3_object(
                    s3_client,
                    table,
                    bucket=bucket,
                    key=key,
                    attempt=attempt,
                    max_attempts=max_attempts,
                )
        except _FileIngestError:
            batch_item_failures.append({"itemIdentifier": message_id})
        except Exception as exc:
            log_event(
                "ERROR",
                f"Unexpected ingest failure: {exc}",
                correlation_id=correlation_id,
                stage="failed",
                attempt=attempt,
                max_attempts=max_attempts,
                message_id=message_id,
            )
            batch_item_failures.append({"itemIdentifier": message_id})

    return {"batchItemFailures": batch_item_failures}
