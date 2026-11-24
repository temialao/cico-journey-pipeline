import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from boto3.dynamodb.conditions import Key

from common.schema import (
    charge_pk,
    event_pk,
    event_sk,
    journey_pk,
    run_pk,
    settlement_pk,
    validate_csv,
)
from common.stations import load_stations
from fares.job import default_service_day, main, run_fare_job

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
SERVICE_DAY = "2026-11-18"


def _seed_good_events(table) -> int:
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
    return len(result.events)


def _query_partition(table, pk: str) -> list[dict]:
    items: list[dict] = []
    kwargs = {"KeyConditionExpression": Key("pk").eq(pk)}
    while True:
        resp = table.query(**kwargs)
        items.extend(resp.get("Items", []))
        if "LastEvaluatedKey" not in resp:
            break
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    return items


def test_run_fare_job_builds_journeys_charges_settlement_and_run_status(
    aws_resources: dict, capsys
) -> None:
    table = aws_resources["table"]
    event_count = _seed_good_events(table)

    summary = run_fare_job(SERVICE_DAY)

    assert summary["status"] == "SUCCEEDED"
    assert summary["event_count"] == event_count
    assert summary["journey_count"] == 21  # 20 complete + 1 incomplete
    assert summary["complete_count"] == 20
    assert summary["incomplete_count"] == 1
    assert summary["orphan_checkout_count"] == 0
    assert summary["customer_count"] == 6
    assert summary["total_revenue_pence"] > 0

    journeys = _query_partition(table, journey_pk(SERVICE_DAY))
    charges = _query_partition(table, charge_pk(SERVICE_DAY))
    settlements = _query_partition(table, settlement_pk(SERVICE_DAY))

    assert len(journeys) == 21
    assert len(charges) == 6
    assert sum(int(c["total_pence"]) for c in charges) == summary["total_revenue_pence"]
    assert sum(int(s["revenue_pence"]) for s in settlements) == summary["total_revenue_pence"]
    assert sum(int(s["journey_count"]) for s in settlements) == 20

    # Check C001 got the day-return rate (LDS <-> SHF = 1950 pence, not 2360)
    c001_charge = next(c for c in charges if c["customer_id"] == "C001")
    assert int(c001_charge["total_pence"]) == 1950

    run_item = table.get_item(Key={"pk": run_pk(SERVICE_DAY), "sk": "STATUS"})["Item"]
    assert run_item["status"] == "SUCCEEDED"
    assert int(run_item["journey_count"]) == 21
    assert int(run_item["incomplete_count"]) == 1
    assert int(run_item["total_revenue_pence"]) == summary["total_revenue_pence"]

    log_lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert [entry["stage"] for entry in log_lines] == ["journeys_built", "priced", "settled"]
    assert all(entry["correlation_id"] == f"fare-run/{SERVICE_DAY}" for entry in log_lines)


def test_run_fare_job_clears_stale_items_and_is_idempotent(aws_resources: dict) -> None:
    table = aws_resources["table"]
    _seed_good_events(table)

    # Plant stale derived items from an earlier run
    table.put_item(
        Item={
            "pk": journey_pk(SERVICE_DAY),
            "sk": "CUST#STALE#2026-11-18T00:00:00Z",
            "customer_id": "STALE",
        }
    )
    table.put_item(
        Item={
            "pk": charge_pk(SERVICE_DAY),
            "sk": "CUST#STALE",
            "customer_id": "STALE",
            "total_pence": 99999,
        }
    )
    table.put_item(
        Item={
            "pk": settlement_pk(SERVICE_DAY),
            "sk": "FLOW#XXX-YYY",
            "revenue_pence": 99999,
        }
    )

    run_fare_job(SERVICE_DAY)
    first_journeys = _query_partition(table, journey_pk(SERVICE_DAY))
    first_charges = _query_partition(table, charge_pk(SERVICE_DAY))
    first_settlements = _query_partition(table, settlement_pk(SERVICE_DAY))

    # Stale items must be gone
    assert all(j["customer_id"] != "STALE" for j in first_journeys)
    assert all(c["customer_id"] != "STALE" for c in first_charges)
    assert all(s["sk"] != "FLOW#XXX-YYY" for s in first_settlements)

    # Running a second time produces identical derived items
    run_fare_job(SERVICE_DAY)
    assert _query_partition(table, journey_pk(SERVICE_DAY)) == first_journeys
    assert _query_partition(table, charge_pk(SERVICE_DAY)) == first_charges
    assert _query_partition(table, settlement_pk(SERVICE_DAY)) == first_settlements


def test_run_fare_job_paginates_dynamodb_event_queries(
    aws_resources: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    table = aws_resources["table"]
    _seed_good_events(table)

    # Force tiny query pages (Limit=5) to prove LastEvaluatedKey looping works
    original_query = table.query
    query_calls = 0

    def paged_query(**kwargs):
        nonlocal query_calls
        query_calls += 1
        kwargs.setdefault("Limit", 5)
        return original_query(**kwargs)

    monkeypatch.setattr(table, "query", paged_query)
    monkeypatch.setattr("fares.job._get_table", lambda: table)

    summary = run_fare_job(SERVICE_DAY)

    assert summary["event_count"] == 41
    assert summary["journey_count"] == 21
    # 41 events at Limit=5 requires at least 9 query pages for DAY# alone
    assert query_calls >= 9


def test_run_fare_job_records_failed_status_on_error(
    aws_resources: dict, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    table = aws_resources["table"]
    _seed_good_events(table)

    def boom(*_args, **_kwargs):
        raise RuntimeError("simulated pricing failure")

    monkeypatch.setattr("fares.job.price_journeys", boom)

    with pytest.raises(RuntimeError, match="simulated pricing failure"):
        run_fare_job(SERVICE_DAY)

    run_item = table.get_item(Key={"pk": run_pk(SERVICE_DAY), "sk": "STATUS"})["Item"]
    assert run_item["status"] == "FAILED"
    assert "simulated pricing failure" in run_item["reason"]

    log_lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert log_lines[-1]["stage"] == "failed"
    assert log_lines[-1]["correlation_id"] == f"fare-run/{SERVICE_DAY}"


def test_cli_defaults_to_previous_utc_day_and_accepts_date_flag(aws_resources: dict) -> None:
    now = datetime(2026, 11, 19, 2, 0, 0, tzinfo=UTC)
    assert default_service_day(now=now) == "2026-11-18"

    table = aws_resources["table"]
    _seed_good_events(table)
    exit_code = main(["--date", SERVICE_DAY])
    assert exit_code == 0

    run_item = table.get_item(Key={"pk": run_pk(SERVICE_DAY), "sk": "STATUS"})["Item"]
    assert run_item["status"] == "SUCCEEDED"
