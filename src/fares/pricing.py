import csv
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from fares.journeys import Journey

FARES_CSV = Path(__file__).resolve().parents[1] / "common" / "reference" / "fares.csv"


@dataclass(frozen=True)
class Fare:
    single_pence: int
    day_return_pence: int


@dataclass(frozen=True)
class PricedJourney:
    customer_id: str
    origin: str
    destination: str | None
    check_in_time: str
    check_out_time: str | None
    status: str
    needs_review: bool
    review_reason: str | None
    fare_pence: int
    fare_type: str


@dataclass(frozen=True)
class CustomerCharge:
    customer_id: str
    journey_count: int
    complete_count: int
    incomplete_count: int
    day_return_pairs: int
    total_pence: int


@dataclass(frozen=True)
class FlowSettlement:
    origin: str
    destination: str
    journey_count: int
    revenue_pence: int


@lru_cache(maxsize=1)
def load_fares() -> dict[tuple[str, str], Fare]:
    """Load (origin, destination) -> Fare in integer pence from reference CSV."""
    lines = [
        line
        for line in FARES_CSV.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    fares: dict[tuple[str, str], Fare] = {}
    for row in csv.DictReader(lines):
        fares[(row["origin"], row["destination"])] = Fare(
            single_pence=int(row["single_pence"]),
            day_return_pence=int(row["day_return_pence"]),
        )
    return fares


def _is_billable_inter_station(journey: Journey) -> bool:
    return (
        journey.status == "COMPLETE"
        and journey.destination is not None
        and journey.origin != journey.destination
    )


def price_customer_journeys(
    journeys: Sequence[Journey],
    fares: Mapping[tuple[str, str], Fare],
) -> tuple[list[PricedJourney], CustomerCharge]:
    """Price one customer's daily journeys in integer pence, applying day-return caps."""
    ordered = sorted(journeys, key=lambda j: j.check_in_time)
    if not ordered:
        raise ValueError("price_customer_journeys requires at least one journey")

    customer_id = ordered[0].customer_id
    leg_pence: list[int] = []
    leg_types: list[str] = []

    for journey in ordered:
        if journey.status == "INCOMPLETE" or journey.destination is None:
            leg_pence.append(0)
            leg_types.append("UNCHARGED")
        elif journey.origin == journey.destination:
            leg_pence.append(0)
            leg_types.append("ZERO_SAME_STATION")
        else:
            fare = fares[(journey.origin, journey.destination)]
            leg_pence.append(fare.single_pence)
            leg_types.append("SINGLE")

    paired_indices: set[int] = set()
    day_return_pairs = 0

    for i, outbound in enumerate(ordered):
        if i in paired_indices or not _is_billable_inter_station(outbound):
            continue
        assert outbound.destination is not None
        outbound_fare = fares[(outbound.origin, outbound.destination)]

        for j in range(i + 1, len(ordered)):
            if j in paired_indices:
                continue
            inbound = ordered[j]
            if not _is_billable_inter_station(inbound):
                continue
            if inbound.origin != outbound.destination or inbound.destination != outbound.origin:
                continue

            assert inbound.destination is not None
            inbound_fare = fares[(inbound.origin, inbound.destination)]
            two_singles = outbound_fare.single_pence + inbound_fare.single_pence
            if outbound_fare.day_return_pence < two_singles:
                outbound_pence = outbound_fare.day_return_pence // 2
                inbound_pence = outbound_fare.day_return_pence - outbound_pence
                leg_pence[i] = outbound_pence
                leg_types[i] = "DAY_RETURN"
                leg_pence[j] = inbound_pence
                leg_types[j] = "DAY_RETURN"
                paired_indices.add(i)
                paired_indices.add(j)
                day_return_pairs += 1
                break

    priced = [
        PricedJourney(
            customer_id=journey.customer_id,
            origin=journey.origin,
            destination=journey.destination,
            check_in_time=journey.check_in_time,
            check_out_time=journey.check_out_time,
            status=journey.status,
            needs_review=journey.needs_review,
            review_reason=journey.review_reason,
            fare_pence=pence,
            fare_type=fare_type,
        )
        for journey, pence, fare_type in zip(ordered, leg_pence, leg_types, strict=True)
    ]

    complete_count = sum(1 for j in priced if j.status == "COMPLETE")
    incomplete_count = sum(1 for j in priced if j.status == "INCOMPLETE")
    charge = CustomerCharge(
        customer_id=customer_id,
        journey_count=len(priced),
        complete_count=complete_count,
        incomplete_count=incomplete_count,
        day_return_pairs=day_return_pairs,
        total_pence=sum(j.fare_pence for j in priced),
    )
    return priced, charge


def price_journeys(
    journeys: Sequence[Journey],
    fares: Mapping[tuple[str, str], Fare],
) -> tuple[list[PricedJourney], list[CustomerCharge]]:
    """Price all journeys across customers for a service day."""
    by_customer: dict[str, list[Journey]] = defaultdict(list)
    for journey in journeys:
        by_customer[journey.customer_id].append(journey)

    all_priced: list[PricedJourney] = []
    all_charges: list[CustomerCharge] = []
    for customer_id in sorted(by_customer):
        priced, charge = price_customer_journeys(by_customer[customer_id], fares)
        all_priced.extend(priced)
        all_charges.append(charge)

    return all_priced, all_charges


def build_settlement(priced_journeys: Sequence[PricedJourney]) -> list[FlowSettlement]:
    """Aggregate completed inter-station journeys and revenue per origin-destination flow."""
    counts: dict[tuple[str, str], int] = defaultdict(int)
    revenue: dict[tuple[str, str], int] = defaultdict(int)

    for journey in priced_journeys:
        if (
            journey.status != "COMPLETE"
            or journey.destination is None
            or journey.origin == journey.destination
        ):
            continue
        flow = (journey.origin, journey.destination)
        counts[flow] += 1
        revenue[flow] += journey.fare_pence

    return [
        FlowSettlement(
            origin=origin,
            destination=destination,
            journey_count=counts[(origin, destination)],
            revenue_pence=revenue[(origin, destination)],
        )
        for origin, destination in sorted(counts)
    ]
