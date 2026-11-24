import argparse
import json
import os
import re
import sys
import time
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import unquote_plus

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

SRC_DIR = str(Path(__file__).resolve().parents[1] / "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from common.schema import (  # noqa: E402
    FILE_STATUS_SK,
    RUN_STATUS_SK,
    event_pk,
    file_pk,
    parse_s3_key,
    run_pk,
)
from fares.submit import submit_and_wait  # noqa: E402

GREEN = "\033[32m"
RED = "\033[31m"
YELLOW = "\033[33m"
BOLD = "\033[1m"
RESET = "\033[0m"

DEFAULT_REGION = "eu-west-2"
DEFAULT_TABLE_NAME = "cico-records"
DEFAULT_INGEST_QUEUE_NAME = "cico-ingest"
DEFAULT_DLQ_NAME = "cico-ingest-dlq"
DEFAULT_INGEST_LOG_GROUP = "/aws/lambda/cico-ingest"
DEFAULT_FARE_LOG_GROUP = "/aws/batch/cico-fare-job"
DEFAULT_JOB_QUEUE = "cico-fares"
DEFAULT_JOB_DEFINITION = "cico-fare-job"
ALARM_NAMES = ("cico-ingest-dlq-messages", "cico-ingest-lambda-errors")
SUPPLIER_B_FALLBACK_CUSTOMERS = frozenset({"C007", "C008", "C009", "C010"})
SUPPLIER_B_DEMO_FILE_ID = "supplier-b/events_lowercase_codes"


def _color_status(status: str, *, use_color: bool = True) -> str:
    if not use_color:
        return status
    upper = status.upper()
    if upper in {"PROCESSED", "SUCCEEDED", "OK", "COMPLETED"}:
        return f"{GREEN}{status}{RESET}"
    if upper in {"FAILED", "ALARM", "CANCELLED"}:
        return f"{RED}{status}{RESET}"
    if upper in {"RUNNING", "RECEIVED", "RUNNABLE", "INSUFFICIENT_DATA", "PRESENT"}:
        return f"{YELLOW}{status}{RESET}"
    return status


def _heading(title: str, *, use_color: bool = True) -> str:
    return f"{BOLD}{title}{RESET}" if use_color else title


def _session(profile: str | None = None) -> boto3.Session:
    region = os.environ.get("AWS_DEFAULT_REGION") or os.environ.get("AWS_REGION") or DEFAULT_REGION
    if profile:
        return boto3.Session(profile_name=profile, region_name=region)
    return boto3.Session(region_name=region)


def _resolve_queue_url(sqs_client: Any, env_var: str, queue_name: str) -> str:
    configured = os.environ.get(env_var)
    if configured:
        return configured
    return sqs_client.get_queue_url(QueueName=queue_name)["QueueUrl"]


def _resolve_queue_arn(sqs_client: Any, env_var: str, queue_url: str) -> str:
    configured = os.environ.get(env_var)
    if configured:
        return configured
    return sqs_client.get_queue_attributes(QueueUrl=queue_url, AttributeNames=["QueueArn"])[
        "Attributes"
    ]["QueueArn"]


def _run_logs_insights_query(
    logs_client: Any,
    *,
    log_group: str,
    query_string: str,
    hours: int = 24,
    start_time: int | None = None,
    end_time: int | None = None,
    poll_interval: float = 1.0,
    max_polls: int = 30,
    sleep: Callable[[float], None] = time.sleep,
) -> list[dict[str, str]]:
    end_ts = end_time if end_time is not None else int(time.time())
    start_ts = start_time if start_time is not None else end_ts - (hours * 3600)
    query_id = logs_client.start_query(
        logGroupName=log_group,
        startTime=start_ts,
        endTime=end_ts,
        queryString=query_string,
    )["queryId"]

    for _ in range(max_polls):
        resp = logs_client.get_query_results(queryId=query_id)
        status = resp.get("status")
        if status == "Complete":
            rows: list[dict[str, str]] = []
            for raw_row in resp.get("results", []):
                rows.append({col["field"]: col["value"] for col in raw_row})
            return rows
        if status in {"Failed", "Cancelled", "Timeout"}:
            raise RuntimeError(f"Logs Insights query {query_id} ended with status {status}")
        sleep(poll_interval)
    raise TimeoutError(f"Logs Insights query {query_id} timed out")


_RELATIVE_SINCE_RE = re.compile(r"^(\d+)([smhd])$")
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def _parse_since(since: str, now_ts: int) -> int:
    match = _RELATIVE_SINCE_RE.match(since.strip())
    if match:
        amount = int(match.group(1))
        unit = match.group(2)
        return now_ts - (amount * _UNIT_SECONDS[unit])
    dt = datetime.fromisoformat(since.strip())
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp())


def _resolve_max_attempts(
    sqs_client: Any,
    *,
    ingest_queue_url: str | None = None,
) -> int:
    try:
        q_url = ingest_queue_url or _resolve_queue_url(
            sqs_client, "INGEST_QUEUE_URL", DEFAULT_INGEST_QUEUE_NAME
        )
        raw_policy = (
            sqs_client.get_queue_attributes(QueueUrl=q_url, AttributeNames=["RedrivePolicy"])
            .get("Attributes", {})
            .get("RedrivePolicy")
        )
        if raw_policy:
            policy = json.loads(raw_policy)
            if "maxReceiveCount" in policy:
                return int(policy["maxReceiveCount"])
    except Exception:
        pass
    return int(os.environ.get("MAX_ATTEMPTS", "3"))


def _resolve_trace_window(
    item: dict[str, Any] | None,
    *,
    s3_client: Any | None,
    since: str | None,
    end_ts: int,
) -> tuple[int, str]:
    if since is not None:
        return _parse_since(since, end_ts), f"since {since}"

    if s3_client is not None and item and item.get("s3_bucket") and item.get("s3_key"):
        try:
            head = s3_client.head_object(Bucket=item["s3_bucket"], Key=item["s3_key"])
            last_modified = head["LastModified"]
            start_ts = int(last_modified.timestamp()) - 60
            iso = datetime.fromtimestamp(start_ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            return start_ts, f"since {iso}"
        except ClientError:
            pass

    return end_ts - (24 * 3600), "last 24h"


def _peek_dlq_for_file(sqs_client: Any, *, dlq_url: str, target_file_id: str) -> dict[str, Any]:
    resp = sqs_client.receive_message(
        QueueUrl=dlq_url,
        MaxNumberOfMessages=10,
        VisibilityTimeout=0,
        WaitTimeSeconds=0,
        AttributeNames=["ApproximateReceiveCount"],
    )
    for msg in resp.get("Messages", []):
        try:
            body = json.loads(msg["Body"])
        except json.JSONDecodeError:
            continue
        for s3_rec in body.get("Records", []):
            raw_key = s3_rec.get("s3", {}).get("object", {}).get("key", "")
            key = unquote_plus(raw_key)
            try:
                _, _, msg_file_id = parse_s3_key(key)
            except ValueError:
                continue
            if msg_file_id == target_file_id:
                receive_count = (msg.get("Attributes") or {}).get("ApproximateReceiveCount", "?")
                return {
                    "present": True,
                    "message_id": msg.get("MessageId", ""),
                    "receive_count": receive_count,
                }
    return {"present": False}


def cmd_status(
    *,
    days: int = 14,
    today: date | None = None,
    profile: str | None = None,
    use_color: bool = True,
    table: Any | None = None,
    sqs_client: Any | None = None,
    cw_client: Any | None = None,
    ingest_queue_url: str | None = None,
    dlq_url: str | None = None,
) -> int:
    sess = _session(profile)
    sqs = sqs_client or sess.client("sqs")
    cw = cw_client or sess.client("cloudwatch")
    ddb_table = table or sess.resource("dynamodb").Table(
        os.environ.get("TABLE_NAME", DEFAULT_TABLE_NAME)
    )

    q_url = ingest_queue_url or _resolve_queue_url(
        sqs, "INGEST_QUEUE_URL", DEFAULT_INGEST_QUEUE_NAME
    )
    d_url = dlq_url or _resolve_queue_url(sqs, "DLQ_URL", DEFAULT_DLQ_NAME)

    q_attrs = sqs.get_queue_attributes(
        QueueUrl=q_url,
        AttributeNames=[
            "ApproximateNumberOfMessages",
            "ApproximateNumberOfMessagesNotVisible",
        ],
    )["Attributes"]
    d_attrs = sqs.get_queue_attributes(
        QueueUrl=d_url,
        AttributeNames=[
            "ApproximateNumberOfMessages",
            "ApproximateNumberOfMessagesNotVisible",
        ],
    )["Attributes"]

    print(_heading("SQS Queues", use_color=use_color))
    print(f"  {'QUEUE':<24} {'VISIBLE':>8} {'IN-FLIGHT':>10}")
    print(
        f"  {DEFAULT_INGEST_QUEUE_NAME:<24} "
        f"{q_attrs.get('ApproximateNumberOfMessages', '0'):>8} "
        f"{q_attrs.get('ApproximateNumberOfMessagesNotVisible', '0'):>10}"
    )
    print(
        f"  {DEFAULT_DLQ_NAME:<24} "
        f"{d_attrs.get('ApproximateNumberOfMessages', '0'):>8} "
        f"{d_attrs.get('ApproximateNumberOfMessagesNotVisible', '0'):>10}"
    )

    alarms = cw.describe_alarms(AlarmNames=list(ALARM_NAMES)).get("MetricAlarms", [])
    print(f"\n{_heading('CloudWatch Alarms', use_color=use_color)}")
    print(f"  {'ALARM':<32} {'STATE'}")
    for alarm in sorted(alarms, key=lambda a: a["AlarmName"]):
        state_colored = _color_status(alarm["StateValue"], use_color=use_color)
        print(f"  {alarm['AlarmName']:<32} {state_colored}")

    ref_date = today or datetime.now(UTC).date()
    runs: list[dict[str, Any]] = []
    for offset in range(days):
        service_day = (ref_date - timedelta(days=offset)).isoformat()
        item = ddb_table.get_item(Key={"pk": run_pk(service_day), "sk": RUN_STATUS_SK}).get("Item")
        if item is not None:
            runs.append(item)

    print(f"\n{_heading(f'Fare Runs (last {days} days)', use_color=use_color)}")
    if not runs:
        print("  (no fare runs recorded in this window)")
    else:
        print(
            f"  {'DATE':<12} {'STATUS':<12} {'JOURNEYS':>8} {'INCOMPLETE':>10} {'REVENUE (p)':>12}"
        )
        for run in runs:
            status_raw = str(run.get("status", "UNKNOWN"))
            pad = " " * max(0, 12 - len(status_raw))
            status_colored = _color_status(status_raw, use_color=use_color) + pad
            journeys = int(run.get("journey_count", 0))
            incomplete = int(run.get("incomplete_count", 0))
            revenue = int(run.get("total_revenue_pence", 0))
            print(
                f"  {run.get('service_day', ''):<12} {status_colored} "
                f"{journeys:>8} {incomplete:>10} {revenue:>12}"
            )
    return 0


def cmd_trace(
    *,
    file_id: str,
    since: str | None = None,
    profile: str | None = None,
    use_color: bool = True,
    table: Any | None = None,
    s3_client: Any | None = None,
    sqs_client: Any | None = None,
    logs_client: Any | None = None,
    ingest_queue_url: str | None = None,
    dlq_url: str | None = None,
    log_group: str | None = None,
    now_ts: int | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    normalized_id = file_id.removesuffix(".csv")
    sess = _session(profile)
    ddb_table = table or sess.resource("dynamodb").Table(
        os.environ.get("TABLE_NAME", DEFAULT_TABLE_NAME)
    )
    s3 = s3_client or sess.client("s3")
    sqs = sqs_client or sess.client("sqs")
    logs = logs_client or sess.client("logs")

    d_url = dlq_url or _resolve_queue_url(sqs, "DLQ_URL", DEFAULT_DLQ_NAME)
    group = log_group or os.environ.get("INGEST_LOG_GROUP", DEFAULT_INGEST_LOG_GROUP)

    item = ddb_table.get_item(Key={"pk": file_pk(normalized_id), "sk": FILE_STATUS_SK}).get("Item")
    print(_heading(f"File Status: {normalized_id}", use_color=use_color))
    if item is None:
        print("  Not found in DynamoDB")
    else:
        status_text = _color_status(str(item.get("status", "UNKNOWN")), use_color=use_color)
        print(f"  {'Status:':<16} {status_text}")
        print(f"  {'Rows:':<16} {int(item.get('row_count', 0))}")
        print(f"  {'Stored:':<16} {int(item.get('stored_count', 0))}")
        print(f"  {'Bad rows:':<16} {int(item.get('bad_row_count', 0))}")
        if item.get("reason"):
            print(f"  {'Reason:':<16} {item['reason']}")
        reject_summary = item.get("reject_summary") or []
        if reject_summary:
            for idx, entry in enumerate(reject_summary):
                label = "Reject reasons:" if idx == 0 else ""
                colored_entry = f"{RED}{entry}{RESET}" if use_color else str(entry)
                print(f"  {label:<16} {colored_entry}")
        if item.get("updated_at"):
            print(f"  {'Updated:':<16} {item['updated_at']}")

    dlq_check = _peek_dlq_for_file(sqs, dlq_url=d_url, target_file_id=normalized_id)
    max_attempts = _resolve_max_attempts(sqs, ingest_queue_url=ingest_queue_url)
    print(f"\n{_heading('DLQ Check (peek, non-destructive)', use_color=use_color)}")
    if dlq_check["present"]:
        badge = _color_status("PRESENT", use_color=use_color)
        print(f"  {badge} — on DLQ after {max_attempts} failed attempts")
    else:
        print(f"  Not currently visible on {DEFAULT_DLQ_NAME}")

    end_ts = now_ts if now_ts is not None else int(time.time())
    start_ts, window_label = _resolve_trace_window(
        item,
        s3_client=s3,
        since=since,
        end_ts=end_ts,
    )

    query_string = (
        "fields @timestamp, stage, message, attempt, max_attempts "
        f'| filter correlation_id = "{normalized_id}" '
        "| sort @timestamp asc"
    )
    rows = _run_logs_insights_query(
        logs,
        log_group=group,
        query_string=query_string,
        start_time=start_ts,
        end_time=end_ts,
        sleep=sleep,
    )
    print(f"\n{_heading(f'CloudWatch Logs ({window_label}, oldest first)', use_color=use_color)}")
    if not rows:
        print("  (no matching log lines found)")
    else:
        print(f"  {'TIMESTAMP':<24} {'STAGE':<10} {'ATTEMPT':<9} {'MESSAGE'}")
        for row in rows:
            ts = row.get("@timestamp", "")
            stage = row.get("stage", "")
            attempt = row.get("attempt", "")
            row_max = row.get("max_attempts", "")
            attempt_col = f"{attempt}/{row_max}" if attempt and row_max else "-"
            msg = row.get("message", "")
            print(f"  {ts:<24} {stage:<10} {attempt_col:<9} {msg}")
    return 0


def cmd_trace_run(
    *,
    service_day: str,
    profile: str | None = None,
    use_color: bool = True,
    table: Any | None = None,
    batch_client: Any | None = None,
    logs_client: Any | None = None,
    job_queue: str | None = None,
    log_group: str | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    date.fromisoformat(service_day)
    sess = _session(profile)
    ddb_table = table or sess.resource("dynamodb").Table(
        os.environ.get("TABLE_NAME", DEFAULT_TABLE_NAME)
    )
    batch = batch_client or sess.client("batch")
    logs = logs_client or sess.client("logs")

    queue_name = job_queue or os.environ.get("BATCH_JOB_QUEUE", DEFAULT_JOB_QUEUE)
    group = log_group or os.environ.get("FARE_LOG_GROUP", DEFAULT_FARE_LOG_GROUP)

    item = ddb_table.get_item(Key={"pk": run_pk(service_day), "sk": RUN_STATUS_SK}).get("Item")
    print(_heading(f"Fare Run: {service_day}", use_color=use_color))
    if item is None:
        print("  Not found in DynamoDB")
    else:
        status_text = _color_status(str(item.get("status", "UNKNOWN")), use_color=use_color)
        print(f"  {'Status:':<16} {status_text}")
        print(f"  {'Events:':<16} {int(item.get('event_count', 0))}")
        print(f"  {'Journeys:':<16} {int(item.get('journey_count', 0))}")
        print(f"  {'Incomplete:':<16} {int(item.get('incomplete_count', 0))}")
        print(f"  {'Revenue (p):':<16} {int(item.get('total_revenue_pence', 0))}")
        if item.get("reason"):
            print(f"  {'Reason:':<16} {item['reason']}")

    candidates: list[dict[str, Any]] = []
    for batch_status in ("RUNNING", "RUNNABLE", "STARTING", "FAILED", "SUCCEEDED"):
        resp = batch.list_jobs(jobQueue=queue_name, jobStatus=batch_status)
        for summary in resp.get("jobSummaryList", []):
            if service_day in summary.get("jobName", ""):
                candidates.append(summary)

    log_stream: str | None = None
    print(f"\n{_heading('AWS Batch Job', use_color=use_color)}")
    if not candidates:
        print(f"  No matching Batch jobs found in {queue_name} for {service_day}")
    else:
        latest = max(candidates, key=lambda j: j.get("createdAt", 0))
        detail = batch.describe_jobs(jobs=[latest["jobId"]]).get("jobs", [latest])[0]
        container = detail.get("container") or {}
        job_status = str(detail.get("status", ""))
        print(f"  {'Job ID:':<16} {detail.get('jobId', '')}")
        print(f"  {'Job Name:':<16} {detail.get('jobName', '')}")
        print(f"  {'Status:':<16} {_color_status(job_status, use_color=use_color)}")
        if "exitCode" in container:
            print(f"  {'Exit Code:':<16} {container['exitCode']}")
        if job_status != "SUCCEEDED" and detail.get("statusReason"):
            print(f"  {'Reason:':<16} {detail['statusReason']}")
        log_stream = container.get("logStreamName")
        if log_stream:
            print(f"  {'Log Stream:':<16} {log_stream}")

    correlation_id = f"fare-run/{service_day}"
    if log_stream:
        filter_expr = f'filter @logStream = "{log_stream}" and correlation_id = "{correlation_id}"'
    else:
        filter_expr = f'filter correlation_id = "{correlation_id}"'

    query_string = f"fields @timestamp, stage, message | {filter_expr} | sort @timestamp asc"
    rows = _run_logs_insights_query(
        logs,
        log_group=group,
        query_string=query_string,
        hours=24,
        sleep=sleep,
    )
    print(f"\n{_heading('CloudWatch Logs (last 24h, oldest first)', use_color=use_color)}")
    if not rows:
        print("  (no matching log lines found)")
    else:
        print(f"  {'TIMESTAMP':<24} {'STAGE':<16} {'MESSAGE'}")
        for row in rows:
            ts = row.get("@timestamp", "")
            stage = row.get("stage", "")
            msg = row.get("message", "")
            print(f"  {ts:<24} {stage:<16} {msg}")
    return 0


def cmd_redrive(
    *,
    profile: str | None = None,
    use_color: bool = True,
    sqs_client: Any | None = None,
    dlq_arn: str | None = None,
    ingest_queue_arn: str | None = None,
    poll_interval: float = 2.0,
    max_polls: int = 60,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    sess = _session(profile)
    sqs = sqs_client or sess.client("sqs")

    src_arn = dlq_arn or _resolve_queue_arn(
        sqs, "DLQ_ARN", _resolve_queue_url(sqs, "DLQ_URL", DEFAULT_DLQ_NAME)
    )
    dst_arn = ingest_queue_arn or _resolve_queue_arn(
        sqs,
        "INGEST_QUEUE_ARN",
        _resolve_queue_url(sqs, "INGEST_QUEUE_URL", DEFAULT_INGEST_QUEUE_NAME),
    )

    resp = sqs.start_message_move_task(SourceArn=src_arn, DestinationArn=dst_arn)
    task_handle = resp["taskHandle"]
    print(f"Started DLQ redrive task ({task_handle})", flush=True)

    for _ in range(max_polls):
        tasks = sqs.list_message_move_tasks(SourceArn=src_arn).get("Results", [])
        matching = next((t for t in tasks if t.get("TaskHandle") == task_handle), None)
        if matching is None and tasks:
            matching = tasks[0]
        if matching is not None:
            status = matching.get("Status", "UNKNOWN")
            moved = matching.get("ApproximateNumberOfMessagesMoved", 0)
            total = matching.get("ApproximateNumberOfMessagesToMove", 0)
            if status in {"COMPLETED", "FAILED", "CANCELLED"}:
                print(
                    f"Redrive {_color_status(status, use_color=use_color)} "
                    f"(moved {moved}/{total} messages)",
                    flush=True,
                )
                return 0 if status == "COMPLETED" else 1
        sleep(poll_interval)

    raise TimeoutError(f"DLQ redrive task {task_handle} did not finish in time")


def cmd_rerun(
    *,
    service_day: str,
    profile: str | None = None,
    use_color: bool = True,
    batch_client: Any | None = None,
    job_queue: str | None = None,
    job_definition: str | None = None,
) -> int:
    date.fromisoformat(service_day)
    sess = _session(profile)
    client = batch_client or sess.client("batch")
    queue = job_queue or os.environ.get("BATCH_JOB_QUEUE", DEFAULT_JOB_QUEUE)
    definition = job_definition or os.environ.get("BATCH_JOB_DEFINITION", DEFAULT_JOB_DEFINITION)

    job = submit_and_wait(
        job_queue=queue,
        job_definition=definition,
        service_day=service_day,
        batch_client=client,
    )
    status = job["status"]
    print(f"Fare run {service_day}: {_color_status(status, use_color=use_color)}", flush=True)
    return 0 if status == "SUCCEEDED" else 1


def _is_supplier_b_event(item: dict[str, Any]) -> bool:
    supplier_id = item.get("supplier_id")
    file_id = item.get("file_id")
    if supplier_id is not None or file_id is not None:
        return supplier_id == "supplier-b" or str(file_id or "").startswith("supplier-b/")
    return item.get("customer_id") in SUPPLIER_B_FALLBACK_CUSTOMERS


def _purge_queue(sqs: Any, *, queue_url: str, label: str) -> None:
    try:
        sqs.purge_queue(QueueUrl=queue_url)
        print(f"Purged queue ({label})")
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "PurgeQueueInProgress":
            print(f"Queue purge already in progress ({label})")
        else:
            raise


def cmd_reset_demo(
    *,
    service_day: str = "2026-11-18",
    profile: str | None = None,
    use_color: bool = True,
    table: Any | None = None,
    sqs_client: Any | None = None,
    batch_client: Any | None = None,
    ingest_queue_url: str | None = None,
    dlq_url: str | None = None,
    job_queue: str | None = None,
    job_definition: str | None = None,
) -> int:
    date.fromisoformat(service_day)
    sess = _session(profile)
    ddb_table = table or sess.resource("dynamodb").Table(
        os.environ.get("TABLE_NAME", DEFAULT_TABLE_NAME)
    )
    sqs = sqs_client or sess.client("sqs")
    batch = batch_client or sess.client("batch")

    q_url = ingest_queue_url or _resolve_queue_url(
        sqs, "INGEST_QUEUE_URL", DEFAULT_INGEST_QUEUE_NAME
    )
    d_url = dlq_url or _resolve_queue_url(sqs, "DLQ_URL", DEFAULT_DLQ_NAME)

    # 1. Delete supplier B's file status item
    ddb_table.delete_item(Key={"pk": file_pk(SUPPLIER_B_DEMO_FILE_ID), "sk": FILE_STATUS_SK})
    print(f"Deleted file status item FILE#{SUPPLIER_B_DEMO_FILE_ID}")

    # 2. Query DAY#<date> (paginated) and delete ONLY supplier B's events
    to_delete: list[dict[str, str]] = []
    kwargs: dict[str, Any] = {"KeyConditionExpression": Key("pk").eq(event_pk(service_day))}
    while True:
        resp = ddb_table.query(**kwargs)
        for item in resp.get("Items", []):
            if _is_supplier_b_event(item):
                to_delete.append({"pk": item["pk"], "sk": item["sk"]})
        last_key = resp.get("LastEvaluatedKey")
        if not last_key:
            break
        kwargs["ExclusiveStartKey"] = last_key

    if to_delete:
        with ddb_table.batch_writer() as batch_writer:
            for key in to_delete:
                batch_writer.delete_item(Key=key)
    print(f"Deleted {len(to_delete)} supplier-b event items for {service_day}")

    # 3. Purge the ingest queue first (clears mid-retry messages), then the DLQ
    _purge_queue(sqs, queue_url=q_url, label=DEFAULT_INGEST_QUEUE_NAME)
    _purge_queue(sqs, queue_url=d_url, label=DEFAULT_DLQ_NAME)

    # 4. Re-run fares for the service day
    return cmd_rerun(
        service_day=service_day,
        profile=profile,
        use_color=use_color,
        batch_client=batch,
        job_queue=job_queue,
        job_definition=job_definition,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="CICO Journey Pipeline operations CLI")
    parser.add_argument(
        "--profile", default=None, help="AWS profile name (defaults to AWS_PROFILE)"
    )
    parser.add_argument("--no-color", action="store_true", help="Disable ANSI color output")

    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="Show queue depths, alarms, and recent fare runs")
    p_status.add_argument("--days", type=int, default=14, help="Number of UTC days to check")

    p_trace = sub.add_parser("trace", help="Trace a supplier file across DynamoDB, DLQ, and logs")
    p_trace.add_argument("file_id", help="File ID, e.g. supplier-b/events_lowercase_codes")
    p_trace.add_argument(
        "--since",
        default=None,
        help="Override log start window (e.g. 15m, 2h, 24h, or ISO 8601 UTC timestamp)",
    )

    p_trace_run = sub.add_parser("trace-run", help="Trace a daily fare run and Batch job")
    p_trace_run.add_argument("date", help="UTC service day in YYYY-MM-DD format")

    sub.add_parser("redrive", help="Redrive messages from DLQ back to ingest queue")

    p_rerun = sub.add_parser("rerun", help="Submit and poll the Batch fare job for a service day")
    p_rerun.add_argument("date", help="UTC service day in YYYY-MM-DD format")

    p_reset = sub.add_parser(
        "reset-demo",
        help="Delete supplier B demo data, purge DLQ, and re-run fares for 2026-11-18",
    )
    p_reset.add_argument("--date", default="2026-11-18", help="Service day to reset")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    use_color = not args.no_color and os.environ.get("NO_COLOR") is None

    if args.command == "status":
        return cmd_status(days=args.days, profile=args.profile, use_color=use_color)
    if args.command == "trace":
        return cmd_trace(
            file_id=args.file_id,
            since=args.since,
            profile=args.profile,
            use_color=use_color,
        )
    if args.command == "trace-run":
        return cmd_trace_run(service_day=args.date, profile=args.profile, use_color=use_color)
    if args.command == "redrive":
        return cmd_redrive(profile=args.profile, use_color=use_color)
    if args.command == "rerun":
        return cmd_rerun(service_day=args.date, profile=args.profile, use_color=use_color)
    if args.command == "reset-demo":
        return cmd_reset_demo(service_day=args.date, profile=args.profile, use_color=use_color)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
