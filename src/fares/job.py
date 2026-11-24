import argparse
import os
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any

import boto3
from boto3.dynamodb.conditions import Key

from common.log import log_event
from common.schema import (
    RUN_STATUS_SK,
    Event,
    charge_pk,
    charge_sk,
    event_pk,
    journey_pk,
    journey_sk,
    run_pk,
    settlement_pk,
    settlement_sk,
)
from fares.journeys import build_journeys
from fares.pricing import (
    CustomerCharge,
    FlowSettlement,
    PricedJourney,
    build_settlement,
    load_fares,
    price_journeys,
)


def _get_table() -> Any:
    table_name = os.environ["TABLE_NAME"]
    return boto3.resource("dynamodb").Table(table_name)


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def default_service_day(now: datetime | None = None) -> str:
    """Return the previous UTC calendar date as YYYY-MM-DD."""
    reference = now or datetime.now(UTC)
    return (reference.date() - timedelta(days=1)).isoformat()


def _query_all(table: Any, pk: str, projection: str | None = None) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    kwargs: dict[str, Any] = {"KeyConditionExpression": Key("pk").eq(pk)}
    if projection is not None:
        kwargs["ProjectionExpression"] = projection

    while True:
        response = table.query(**kwargs)
        items.extend(response.get("Items", []))
        last_key = response.get("LastEvaluatedKey")
        if not last_key:
            break
        kwargs["ExclusiveStartKey"] = last_key
    return items


def _clear_partition(table: Any, pk: str) -> None:
    existing = _query_all(table, pk, projection="pk, sk")
    if not existing:
        return
    with table.batch_writer() as batch:
        for item in existing:
            batch.delete_item(Key={"pk": item["pk"], "sk": item["sk"]})


def _put_run_started(table: Any, *, service_day: str) -> None:
    now = _utc_now_iso()
    table.put_item(
        Item={
            "pk": run_pk(service_day),
            "sk": RUN_STATUS_SK,
            "entity_type": "FARE_RUN",
            "service_day": service_day,
            "status": "RUNNING",
            "started_at": now,
            "updated_at": now,
        }
    )


def _update_run_succeeded(table: Any, *, service_day: str, summary: dict[str, Any]) -> None:
    now = _utc_now_iso()
    table.update_item(
        Key={"pk": run_pk(service_day), "sk": RUN_STATUS_SK},
        UpdateExpression=(
            "SET #status = :status, "
            "event_count = :event_count, "
            "journey_count = :journey_count, "
            "complete_count = :complete_count, "
            "incomplete_count = :incomplete_count, "
            "same_station_count = :same_station_count, "
            "orphan_checkout_count = :orphan_checkout_count, "
            "customer_count = :customer_count, "
            "flow_count = :flow_count, "
            "total_revenue_pence = :total_revenue_pence, "
            "completed_at = :completed_at, "
            "updated_at = :updated_at "
            "REMOVE reason"
        ),
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={
            ":status": "SUCCEEDED",
            ":event_count": summary["event_count"],
            ":journey_count": summary["journey_count"],
            ":complete_count": summary["complete_count"],
            ":incomplete_count": summary["incomplete_count"],
            ":same_station_count": summary["same_station_count"],
            ":orphan_checkout_count": summary["orphan_checkout_count"],
            ":customer_count": summary["customer_count"],
            ":flow_count": summary["flow_count"],
            ":total_revenue_pence": summary["total_revenue_pence"],
            ":completed_at": now,
            ":updated_at": now,
        },
    )


def _update_run_failed(table: Any, *, service_day: str, reason: str) -> None:
    table.update_item(
        Key={"pk": run_pk(service_day), "sk": RUN_STATUS_SK},
        UpdateExpression="SET #status = :status, reason = :reason, updated_at = :updated_at",
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={
            ":status": "FAILED",
            ":reason": reason,
            ":updated_at": _utc_now_iso(),
        },
    )


def _write_derived_items(
    table: Any,
    *,
    service_day: str,
    priced_journeys: Sequence[PricedJourney],
    charges: Sequence[CustomerCharge],
    settlements: Sequence[FlowSettlement],
) -> None:
    with table.batch_writer(overwrite_by_pkeys=["pk", "sk"]) as batch:
        for journey in priced_journeys:
            item: dict[str, Any] = {
                "pk": journey_pk(service_day),
                "sk": journey_sk(journey.customer_id, journey.check_in_time),
                "entity_type": "JOURNEY",
                "service_day": service_day,
                "customer_id": journey.customer_id,
                "origin": journey.origin,
                "check_in_time": journey.check_in_time,
                "status": journey.status,
                "needs_review": journey.needs_review,
                "fare_pence": journey.fare_pence,
                "fare_type": journey.fare_type,
            }
            if journey.destination is not None:
                item["destination"] = journey.destination
            if journey.check_out_time is not None:
                item["check_out_time"] = journey.check_out_time
            if journey.review_reason is not None:
                item["review_reason"] = journey.review_reason
            batch.put_item(Item=item)

        for charge in charges:
            batch.put_item(
                Item={
                    "pk": charge_pk(service_day),
                    "sk": charge_sk(charge.customer_id),
                    "entity_type": "CHARGE",
                    "service_day": service_day,
                    "customer_id": charge.customer_id,
                    "journey_count": charge.journey_count,
                    "complete_count": charge.complete_count,
                    "incomplete_count": charge.incomplete_count,
                    "day_return_pairs": charge.day_return_pairs,
                    "total_pence": charge.total_pence,
                }
            )

        for flow in settlements:
            batch.put_item(
                Item={
                    "pk": settlement_pk(service_day),
                    "sk": settlement_sk(flow.origin, flow.destination),
                    "entity_type": "SETTLEMENT",
                    "service_day": service_day,
                    "origin": flow.origin,
                    "destination": flow.destination,
                    "journey_count": flow.journey_count,
                    "revenue_pence": flow.revenue_pence,
                }
            )


def run_fare_job(service_day: str) -> dict[str, Any]:
    """Build journeys, price customers, and settle revenue for a single UTC service day."""
    date.fromisoformat(service_day)
    correlation_id = f"fare-run/{service_day}"
    table = _get_table()
    _put_run_started(table, service_day=service_day)

    try:
        raw_items = _query_all(table, event_pk(service_day))
        events = [
            Event(
                event_id=item["event_id"],
                customer_id=item["customer_id"],
                event_type=item["event_type"],
                station_code=item["station_code"],
                event_time=item["event_time"],
                service_day=item["service_day"],
            )
            for item in raw_items
        ]

        build_result = build_journeys(events)
        complete_count = sum(1 for j in build_result.journeys if j.status == "COMPLETE")
        incomplete_count = sum(1 for j in build_result.journeys if j.status == "INCOMPLETE")
        same_station_count = sum(
            1 for j in build_result.journeys if j.review_reason == "SAME_STATION"
        )
        log_event(
            "INFO",
            "Built customer journeys",
            correlation_id=correlation_id,
            stage="journeys_built",
            service_day=service_day,
            event_count=len(events),
            journey_count=len(build_result.journeys),
            complete_count=complete_count,
            incomplete_count=incomplete_count,
            same_station_count=same_station_count,
            orphan_checkout_count=build_result.orphan_checkout_count,
        )

        priced_journeys, charges = price_journeys(build_result.journeys, load_fares())
        total_revenue_pence = sum(c.total_pence for c in charges)
        day_return_pairs = sum(c.day_return_pairs for c in charges)
        log_event(
            "INFO",
            "Priced customer journeys",
            correlation_id=correlation_id,
            stage="priced",
            service_day=service_day,
            customer_count=len(charges),
            day_return_pairs=day_return_pairs,
            total_revenue_pence=total_revenue_pence,
        )

        settlements = build_settlement(priced_journeys)

        _clear_partition(table, journey_pk(service_day))
        _clear_partition(table, charge_pk(service_day))
        _clear_partition(table, settlement_pk(service_day))
        _write_derived_items(
            table,
            service_day=service_day,
            priced_journeys=priced_journeys,
            charges=charges,
            settlements=settlements,
        )

        summary: dict[str, Any] = {
            "service_day": service_day,
            "status": "SUCCEEDED",
            "event_count": len(events),
            "journey_count": len(priced_journeys),
            "complete_count": complete_count,
            "incomplete_count": incomplete_count,
            "same_station_count": same_station_count,
            "orphan_checkout_count": build_result.orphan_checkout_count,
            "customer_count": len(charges),
            "flow_count": len(settlements),
            "total_revenue_pence": total_revenue_pence,
        }
        _update_run_succeeded(table, service_day=service_day, summary=summary)
        log_event(
            "INFO",
            "Settled daily journeys and revenue",
            correlation_id=correlation_id,
            stage="settled",
            service_day=service_day,
            journey_count=summary["journey_count"],
            incomplete_count=summary["incomplete_count"],
            flow_count=summary["flow_count"],
            total_revenue_pence=summary["total_revenue_pence"],
        )
        return summary
    except Exception as exc:
        _update_run_failed(table, service_day=service_day, reason=str(exc))
        log_event(
            "ERROR",
            f"Fare run failed: {exc}",
            correlation_id=correlation_id,
            stage="failed",
            service_day=service_day,
        )
        raise


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run daily CICO fare calculation and settlement")
    parser.add_argument(
        "--date",
        dest="service_day",
        default=None,
        help="UTC service day in YYYY-MM-DD format (defaults to previous UTC day)",
    )
    args = parser.parse_args(argv)
    service_day = args.service_day or default_service_day()
    run_fare_job(service_day)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
