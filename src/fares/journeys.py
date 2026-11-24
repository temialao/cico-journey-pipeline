from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass

from common.schema import Event


@dataclass(frozen=True)
class Journey:
    customer_id: str
    origin: str
    destination: str | None
    check_in_time: str
    check_out_time: str | None
    status: str
    needs_review: bool
    review_reason: str | None = None


@dataclass(frozen=True)
class JourneyBuildResult:
    journeys: list[Journey]
    orphan_checkout_count: int


def build_journeys(events: Iterable[Event]) -> JourneyBuildResult:
    """Pair each customer's daily CHECK_IN and CHECK_OUT events in chronological order."""
    by_customer: dict[str, list[Event]] = defaultdict(list)
    for event in events:
        by_customer[event.customer_id].append(event)

    journeys: list[Journey] = []
    orphan_checkout_count = 0

    for customer_id in sorted(by_customer):
        customer_events = sorted(
            by_customer[customer_id],
            key=lambda e: (e.event_time, e.event_id),
        )
        open_check_in: Event | None = None

        for event in customer_events:
            if event.event_type == "CHECK_IN":
                if open_check_in is not None:
                    journeys.append(
                        Journey(
                            customer_id=customer_id,
                            origin=open_check_in.station_code,
                            destination=None,
                            check_in_time=open_check_in.event_time,
                            check_out_time=None,
                            status="INCOMPLETE",
                            needs_review=True,
                            review_reason="INCOMPLETE_JOURNEY",
                        )
                    )
                open_check_in = event
            elif event.event_type == "CHECK_OUT":
                if open_check_in is None:
                    orphan_checkout_count += 1
                    continue

                same_station = open_check_in.station_code == event.station_code
                journeys.append(
                    Journey(
                        customer_id=customer_id,
                        origin=open_check_in.station_code,
                        destination=event.station_code,
                        check_in_time=open_check_in.event_time,
                        check_out_time=event.event_time,
                        status="COMPLETE",
                        needs_review=same_station,
                        review_reason="SAME_STATION" if same_station else None,
                    )
                )
                open_check_in = None

        if open_check_in is not None:
            journeys.append(
                Journey(
                    customer_id=customer_id,
                    origin=open_check_in.station_code,
                    destination=None,
                    check_in_time=open_check_in.event_time,
                    check_out_time=None,
                    status="INCOMPLETE",
                    needs_review=True,
                    review_reason="INCOMPLETE_JOURNEY",
                )
            )

    return JourneyBuildResult(
        journeys=journeys,
        orphan_checkout_count=orphan_checkout_count,
    )
