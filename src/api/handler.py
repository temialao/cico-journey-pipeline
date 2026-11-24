import csv
import io
import json
import os
from datetime import date
from decimal import Decimal
from typing import Any
from urllib.parse import unquote

import boto3
from boto3.dynamodb.conditions import Key
from botocore.config import Config

from common.log import log_event
from common.schema import (
    FILE_STATUS_SK,
    RUN_STATUS_SK,
    charge_pk,
    charge_sk,
    file_pk,
    journey_pk,
    run_pk,
    settlement_pk,
)

EXPORT_EXPIRES_SECONDS = 900
EXPORT_CSV_COLUMNS = (
    "customer_id",
    "origin",
    "destination",
    "check_in_time",
    "check_out_time",
    "status",
    "needs_review",
    "review_reason",
    "fare_pence",
    "fare_type",
)


def _get_table() -> Any:
    table_name = os.environ["TABLE_NAME"]
    return boto3.resource("dynamodb").Table(table_name)


def _get_s3_client() -> Any:
    region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "eu-west-2"
    return boto3.client("s3", region_name=region, config=Config(signature_version="s3v4"))


def _json_default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return int(value) if value % 1 == 0 else float(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serialisable")


def _response(status_code: int, body: dict[str, Any]) -> dict[str, Any]:
    return {
        "statusCode": status_code,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body, default=_json_default),
    }


def _strip_internal_keys(item: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in item.items() if k not in {"pk", "sk", "entity_type"}}


def _validate_iso_date(raw: str | None) -> str | None:
    if not raw or len(raw) != 10 or raw[4] != "-" or raw[7] != "-":
        return None
    try:
        date.fromisoformat(raw)
    except ValueError:
        return None
    return raw


def _query_all(table: Any, key_condition: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    kwargs: dict[str, Any] = {"KeyConditionExpression": key_condition}
    while True:
        resp = table.query(**kwargs)
        items.extend(resp.get("Items", []))
        last_key = resp.get("LastEvaluatedKey")
        if not last_key:
            break
        kwargs["ExclusiveStartKey"] = last_key
    return items


def _handle_customer_journeys(
    table: Any,
    *,
    customer_id: str,
    raw_date: str | None,
) -> dict[str, Any]:
    service_day = _validate_iso_date(raw_date)
    if service_day is None:
        return _response(400, {"error": "Query parameter 'date' must be YYYY-MM-DD"})

    journeys = _query_all(
        table,
        Key("pk").eq(journey_pk(service_day)) & Key("sk").begins_with(f"CUST#{customer_id}#"),
    )
    charge_resp = table.get_item(
        Key={"pk": charge_pk(service_day), "sk": charge_sk(customer_id)},
    )
    charge = charge_resp.get("Item")

    if not journeys and charge is None:
        return _response(
            404,
            {"error": f"No journeys found for customer '{customer_id}' on {service_day}"},
        )

    return _response(
        200,
        {
            "customer_id": customer_id,
            "date": service_day,
            "journeys": [_strip_internal_keys(item) for item in journeys],
            "charge": _strip_internal_keys(charge) if charge is not None else None,
        },
    )


def _handle_settlement(table: Any, *, raw_date: str | None) -> dict[str, Any]:
    service_day = _validate_iso_date(raw_date)
    if service_day is None:
        return _response(400, {"error": "Path parameter 'date' must be YYYY-MM-DD"})

    flows = _query_all(table, Key("pk").eq(settlement_pk(service_day)))
    if not flows:
        return _response(404, {"error": f"No settlement found for {service_day}"})

    clean_flows = [_strip_internal_keys(item) for item in flows]
    total_journeys = sum(int(item["journey_count"]) for item in flows)
    total_revenue_pence = sum(int(item["revenue_pence"]) for item in flows)
    return _response(
        200,
        {
            "date": service_day,
            "flows": clean_flows,
            "total_journeys": total_journeys,
            "total_revenue_pence": total_revenue_pence,
        },
    )


def _handle_file_status(table: Any, *, supplier_id: str, file_name: str) -> dict[str, Any]:
    decoded_supplier = unquote(supplier_id)
    decoded_name = unquote(file_name).removesuffix(".csv")
    file_id = f"{decoded_supplier}/{decoded_name}"

    resp = table.get_item(Key={"pk": file_pk(file_id), "sk": FILE_STATUS_SK})
    item = resp.get("Item")
    if item is None:
        return _response(404, {"error": f"File status not found for '{file_id}'"})

    return _response(200, _strip_internal_keys(item))


def _handle_fare_run(table: Any, *, raw_date: str | None) -> dict[str, Any]:
    service_day = _validate_iso_date(raw_date)
    if service_day is None:
        return _response(400, {"error": "Path parameter 'date' must be YYYY-MM-DD"})

    resp = table.get_item(Key={"pk": run_pk(service_day), "sk": RUN_STATUS_SK})
    item = resp.get("Item")
    if item is None:
        return _response(404, {"error": f"Fare run not found for {service_day}"})

    return _response(200, _strip_internal_keys(item))


def _handle_create_export(
    table: Any,
    *,
    raw_body: str | None,
    correlation_id: str,
) -> dict[str, Any]:
    try:
        payload = json.loads(raw_body or "")
    except json.JSONDecodeError:
        return _response(400, {"error": "Request body must be valid JSON"})

    if not isinstance(payload, dict):
        return _response(400, {"error": "Request body must be a JSON object"})

    service_day = _validate_iso_date(payload.get("date"))
    if service_day is None:
        return _response(400, {"error": "Field 'date' must be YYYY-MM-DD"})

    journeys = _query_all(table, Key("pk").eq(journey_pk(service_day)))
    if not journeys:
        return _response(404, {"error": f"No journeys found to export for {service_day}"})

    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=EXPORT_CSV_COLUMNS, extrasaction="ignore")
    writer.writeheader()
    for item in journeys:
        row = {col: item.get(col, "") for col in EXPORT_CSV_COLUMNS}
        if isinstance(row["fare_pence"], Decimal):
            row["fare_pence"] = int(row["fare_pence"])
        row["needs_review"] = "true" if item.get("needs_review") else "false"
        writer.writerow(row)

    bucket = os.environ["EXPORT_BUCKET"]
    key = f"exports/{service_day}/journeys.csv"
    s3 = _get_s3_client()
    s3.put_object(
        Bucket=bucket,
        Key=key,
        Body=buf.getvalue().encode("utf-8"),
        ContentType="text/csv",
    )
    url = s3.generate_presigned_url(
        "get_object",
        Params={"Bucket": bucket, "Key": key},
        ExpiresIn=EXPORT_EXPIRES_SECONDS,
    )

    log_event(
        "INFO",
        "Created journeys CSV export",
        correlation_id=correlation_id,
        stage="export_created",
        service_day=service_day,
        bucket=bucket,
        key=key,
        journey_count=len(journeys),
        expires_in_seconds=EXPORT_EXPIRES_SECONDS,
    )

    return _response(
        200,
        {
            "date": service_day,
            "bucket": bucket,
            "key": key,
            "journey_count": len(journeys),
            "expires_in_seconds": EXPORT_EXPIRES_SECONDS,
            "url": url,
        },
    )


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """API Gateway REST proxy handler for operator data-sharing endpoints."""
    method = event.get("httpMethod", "")
    resource = event.get("resource", "")
    path = event.get("path", resource)
    path_params = event.get("pathParameters") or {}
    query_params = event.get("queryStringParameters") or {}
    correlation_id = (event.get("requestContext") or {}).get("requestId") or "api-request"

    table = _get_table()

    if method == "GET" and resource == "/customers/{customer_id}/journeys":
        resp = _handle_customer_journeys(
            table,
            customer_id=unquote(path_params.get("customer_id", "")),
            raw_date=query_params.get("date"),
        )
    elif method == "GET" and resource == "/settlement/{date}":
        resp = _handle_settlement(table, raw_date=path_params.get("date"))
    elif method == "GET" and resource == "/files/{supplier_id}/{file_name}":
        resp = _handle_file_status(
            table,
            supplier_id=path_params.get("supplier_id", ""),
            file_name=path_params.get("file_name", ""),
        )
    elif method == "GET" and resource == "/fare-runs/{date}":
        resp = _handle_fare_run(table, raw_date=path_params.get("date"))
    elif method == "POST" and resource == "/exports":
        resp = _handle_create_export(
            table,
            raw_body=event.get("body"),
            correlation_id=correlation_id,
        )
    else:
        resp = _response(404, {"error": f"Route not found: {method} {path}"})

    log_event(
        "INFO",
        "Handled API request",
        correlation_id=correlation_id,
        stage="api_request",
        method=method,
        path=path,
        status_code=resp["statusCode"],
    )
    return resp
