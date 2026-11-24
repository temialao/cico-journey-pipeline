import csv
import io
import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from api.handler import lambda_handler
from common.schema import FILE_STATUS_SK, event_pk, event_sk, file_pk, validate_csv
from common.stations import load_stations
from fares.job import run_fare_job

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
SERVICE_DAY = "2026-11-18"


def _seed_day_and_run_fares(table) -> None:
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
            "updated_at": "2026-11-18T20:00:00Z",
        }
    )
    run_fare_job(SERVICE_DAY)


def _proxy_event(
    method: str,
    resource: str,
    *,
    path: str | None = None,
    path_params: dict[str, str] | None = None,
    query_params: dict[str, str] | None = None,
    body: str | None = None,
    request_id: str = "req-123",
) -> dict:
    return {
        "httpMethod": method,
        "resource": resource,
        "path": path or resource,
        "pathParameters": path_params,
        "queryStringParameters": query_params,
        "body": body,
        "requestContext": {"requestId": request_id},
    }


def test_get_customer_journeys_happy_path(aws_resources: dict, capsys) -> None:
    _seed_day_and_run_fares(aws_resources["table"])
    capsys.readouterr()

    response = lambda_handler(
        _proxy_event(
            "GET",
            "/customers/{customer_id}/journeys",
            path="/customers/C001/journeys",
            path_params={"customer_id": "C001"},
            query_params={"date": SERVICE_DAY},
            request_id="req-cust",
        ),
        None,
    )

    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["customer_id"] == "C001"
    assert body["date"] == SERVICE_DAY
    assert len(body["journeys"]) == 2
    assert body["charge"]["total_pence"] == 1950
    assert isinstance(body["charge"]["total_pence"], int)

    logs = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert any(
        log["stage"] == "api_request"
        and log["correlation_id"] == "req-cust"
        and log["status_code"] == 200
        for log in logs
    )


def test_get_customer_journeys_unknown_customer_returns_404(aws_resources: dict) -> None:
    _seed_day_and_run_fares(aws_resources["table"])

    response = lambda_handler(
        _proxy_event(
            "GET",
            "/customers/{customer_id}/journeys",
            path="/customers/C999/journeys",
            path_params={"customer_id": "C999"},
            query_params={"date": SERVICE_DAY},
        ),
        None,
    )

    assert response["statusCode"] == 404


def test_get_customer_journeys_missing_or_bad_date_returns_400(aws_resources: dict) -> None:
    missing = lambda_handler(
        _proxy_event(
            "GET",
            "/customers/{customer_id}/journeys",
            path="/customers/C001/journeys",
            path_params={"customer_id": "C001"},
            query_params=None,
        ),
        None,
    )
    bad = lambda_handler(
        _proxy_event(
            "GET",
            "/customers/{customer_id}/journeys",
            path="/customers/C001/journeys",
            path_params={"customer_id": "C001"},
            query_params={"date": "18-11-2026"},
        ),
        None,
    )

    assert missing["statusCode"] == 400
    assert bad["statusCode"] == 400


def test_get_settlement_happy_path(aws_resources: dict) -> None:
    _seed_day_and_run_fares(aws_resources["table"])

    response = lambda_handler(
        _proxy_event(
            "GET",
            "/settlement/{date}",
            path=f"/settlement/{SERVICE_DAY}",
            path_params={"date": SERVICE_DAY},
        ),
        None,
    )

    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["date"] == SERVICE_DAY
    assert body["total_journeys"] == 20
    assert body["total_revenue_pence"] > 0
    assert isinstance(body["total_revenue_pence"], int)
    assert len(body["flows"]) > 0
    assert sum(flow["revenue_pence"] for flow in body["flows"]) == body["total_revenue_pence"]


def test_get_settlement_unknown_date_returns_404_and_bad_date_returns_400(
    aws_resources: dict,
) -> None:
    not_found = lambda_handler(
        _proxy_event(
            "GET",
            "/settlement/{date}",
            path="/settlement/2026-01-01",
            path_params={"date": "2026-01-01"},
        ),
        None,
    )
    bad_date = lambda_handler(
        _proxy_event(
            "GET",
            "/settlement/{date}",
            path="/settlement/not-a-date",
            path_params={"date": "not-a-date"},
        ),
        None,
    )

    assert not_found["statusCode"] == 404
    assert bad_date["statusCode"] == 400


def test_get_file_status_happy_path_and_404(aws_resources: dict) -> None:
    _seed_day_and_run_fares(aws_resources["table"])

    without_ext = lambda_handler(
        _proxy_event(
            "GET",
            "/files/{supplier_id}/{file_name}",
            path="/files/supplier-a/events_good",
            path_params={"supplier_id": "supplier-a", "file_name": "events_good"},
        ),
        None,
    )
    with_ext = lambda_handler(
        _proxy_event(
            "GET",
            "/files/{supplier_id}/{file_name}",
            path="/files/supplier-a/events_good.csv",
            path_params={"supplier_id": "supplier-a", "file_name": "events_good.csv"},
        ),
        None,
    )
    missing = lambda_handler(
        _proxy_event(
            "GET",
            "/files/{supplier_id}/{file_name}",
            path="/files/supplier-a/no_such_file",
            path_params={"supplier_id": "supplier-a", "file_name": "no_such_file"},
        ),
        None,
    )

    assert without_ext["statusCode"] == 200
    assert json.loads(without_ext["body"])["status"] == "PROCESSED"
    assert json.loads(without_ext["body"])["row_count"] == 41
    assert with_ext["statusCode"] == 200
    assert missing["statusCode"] == 404


def test_get_fare_run_happy_path_404_and_400(aws_resources: dict) -> None:
    _seed_day_and_run_fares(aws_resources["table"])

    ok = lambda_handler(
        _proxy_event(
            "GET",
            "/fare-runs/{date}",
            path=f"/fare-runs/{SERVICE_DAY}",
            path_params={"date": SERVICE_DAY},
        ),
        None,
    )
    not_found = lambda_handler(
        _proxy_event(
            "GET",
            "/fare-runs/{date}",
            path="/fare-runs/2026-01-01",
            path_params={"date": "2026-01-01"},
        ),
        None,
    )
    bad = lambda_handler(
        _proxy_event(
            "GET",
            "/fare-runs/{date}",
            path="/fare-runs/bad",
            path_params={"date": "bad"},
        ),
        None,
    )

    assert ok["statusCode"] == 200
    body = json.loads(ok["body"])
    assert body["status"] == "SUCCEEDED"
    assert body["journey_count"] == 21
    assert not_found["statusCode"] == 404
    assert bad["statusCode"] == 400


def test_post_exports_writes_csv_and_returns_15_min_presigned_url(
    aws_resources: dict, capsys
) -> None:
    _seed_day_and_run_fares(aws_resources["table"])
    capsys.readouterr()

    response = lambda_handler(
        _proxy_event(
            "POST",
            "/exports",
            path="/exports",
            body=json.dumps({"date": SERVICE_DAY}),
            request_id="req-export",
        ),
        None,
    )

    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["date"] == SERVICE_DAY
    assert body["journey_count"] == 21
    assert body["expires_in_seconds"] == 900

    parsed = urlparse(body["url"])
    qs = parse_qs(parsed.query)
    assert qs["X-Amz-Expires"] == ["900"]
    assert qs["X-Amz-Algorithm"] == ["AWS4-HMAC-SHA256"]

    obj = aws_resources["s3"].get_object(
        Bucket=aws_resources["exports_bucket"],
        Key=body["key"],
    )
    csv_text = obj["Body"].read().decode("utf-8")
    rows = list(csv.DictReader(io.StringIO(csv_text)))
    assert len(rows) == 21
    assert set(rows[0].keys()) == {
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
    }
    review_values = {row["needs_review"] for row in rows}
    assert review_values == {"true", "false"}

    logs = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    stages = [log["stage"] for log in logs]
    assert "export_created" in stages
    assert "api_request" in stages


def test_post_exports_404_for_missing_date_and_400_for_bad_body(aws_resources: dict) -> None:
    not_found = lambda_handler(
        _proxy_event(
            "POST",
            "/exports",
            path="/exports",
            body=json.dumps({"date": "2026-01-01"}),
        ),
        None,
    )
    bad_json = lambda_handler(
        _proxy_event(
            "POST",
            "/exports",
            path="/exports",
            body="not-json",
        ),
        None,
    )
    bad_date = lambda_handler(
        _proxy_event(
            "POST",
            "/exports",
            path="/exports",
            body=json.dumps({"date": "2026/11/18"}),
        ),
        None,
    )

    assert not_found["statusCode"] == 404
    assert bad_json["statusCode"] == 400
    assert bad_date["statusCode"] == 400
