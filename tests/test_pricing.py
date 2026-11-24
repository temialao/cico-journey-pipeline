from fares.journeys import Journey
from fares.pricing import (
    Fare,
    build_settlement,
    load_fares,
    price_customer_journeys,
    price_journeys,
)

FIXTURE_FARES: dict[tuple[str, str], Fare] = {
    # Day return is cheaper and odd (600 + 600 = 1200 > 1001)
    ("AAA", "BBB"): Fare(single_pence=600, day_return_pence=1001),
    ("BBB", "AAA"): Fare(single_pence=600, day_return_pence=1001),
    # Day return is NOT cheaper than two singles (500 + 500 = 1000 <= 1050)
    ("AAA", "CCC"): Fare(single_pence=500, day_return_pence=1050),
    ("CCC", "AAA"): Fare(single_pence=500, day_return_pence=1050),
    # Day return equals two singles (400 + 400 = 800 == 800 -> not cheaper)
    ("BBB", "CCC"): Fare(single_pence=400, day_return_pence=800),
    ("CCC", "BBB"): Fare(single_pence=400, day_return_pence=800),
}


def _journey(
    origin: str,
    destination: str | None,
    check_in_time: str,
    check_out_time: str | None = None,
    customer_id: str = "C001",
) -> Journey:
    if destination is None:
        return Journey(
            customer_id=customer_id,
            origin=origin,
            destination=None,
            check_in_time=check_in_time,
            check_out_time=None,
            status="INCOMPLETE",
            needs_review=True,
            review_reason="INCOMPLETE_JOURNEY",
        )
    same_station = origin == destination
    return Journey(
        customer_id=customer_id,
        origin=origin,
        destination=destination,
        check_in_time=check_in_time,
        check_out_time=check_out_time or check_in_time,
        status="COMPLETE",
        needs_review=same_station,
        review_reason="SAME_STATION" if same_station else None,
    )


def test_single_journey_charged_single_fare_in_integer_pence() -> None:
    journeys = [_journey("AAA", "BBB", "2026-11-18T08:00:00Z", "2026-11-18T08:30:00Z")]

    priced, charge = price_customer_journeys(journeys, FIXTURE_FARES)

    assert len(priced) == 1
    assert priced[0].fare_pence == 600
    assert isinstance(priced[0].fare_pence, int)
    assert priced[0].fare_type == "SINGLE"
    assert charge.total_pence == 600
    assert isinstance(charge.total_pence, int)


def test_out_and_back_with_cheaper_odd_day_return_splits_deterministically() -> None:
    journeys = [
        _journey("AAA", "BBB", "2026-11-18T08:00:00Z", "2026-11-18T08:30:00Z"),
        _journey("BBB", "AAA", "2026-11-18T17:00:00Z", "2026-11-18T17:30:00Z"),
    ]

    priced, charge = price_customer_journeys(journeys, FIXTURE_FARES)

    assert [p.fare_type for p in priced] == ["DAY_RETURN", "DAY_RETURN"]
    # Outbound gets floor(1001 / 2) = 500, return gets remainder = 501
    assert [p.fare_pence for p in priced] == [500, 501]
    assert sum(p.fare_pence for p in priced) == 1001
    assert charge.total_pence == 1001
    assert charge.day_return_pairs == 1


def test_out_and_back_when_day_return_is_not_cheaper_charges_two_singles() -> None:
    journeys = [
        _journey("AAA", "CCC", "2026-11-18T08:00:00Z", "2026-11-18T08:30:00Z"),
        _journey("CCC", "AAA", "2026-11-18T17:00:00Z", "2026-11-18T17:30:00Z"),
    ]

    priced, charge = price_customer_journeys(journeys, FIXTURE_FARES)

    assert [p.fare_type for p in priced] == ["SINGLE", "SINGLE"]
    assert [p.fare_pence for p in priced] == [500, 500]
    assert charge.total_pence == 1000
    assert charge.day_return_pairs == 0


def test_out_and_back_when_day_return_equals_two_singles_charges_two_singles() -> None:
    journeys = [
        _journey("BBB", "CCC", "2026-11-18T08:00:00Z", "2026-11-18T08:30:00Z"),
        _journey("CCC", "BBB", "2026-11-18T17:00:00Z", "2026-11-18T17:30:00Z"),
    ]

    priced, charge = price_customer_journeys(journeys, FIXTURE_FARES)

    assert [p.fare_type for p in priced] == ["SINGLE", "SINGLE"]
    assert [p.fare_pence for p in priced] == [400, 400]
    assert charge.total_pence == 800
    assert charge.day_return_pairs == 0


def test_three_legs_ab_ba_ab_charges_one_day_return_plus_one_single() -> None:
    journeys = [
        _journey("AAA", "BBB", "2026-11-18T08:00:00Z", "2026-11-18T08:30:00Z"),
        _journey("BBB", "AAA", "2026-11-18T12:00:00Z", "2026-11-18T12:30:00Z"),
        _journey("AAA", "BBB", "2026-11-18T18:00:00Z", "2026-11-18T18:30:00Z"),
    ]

    priced, charge = price_customer_journeys(journeys, FIXTURE_FARES)

    assert [p.fare_type for p in priced] == ["DAY_RETURN", "DAY_RETURN", "SINGLE"]
    assert [p.fare_pence for p in priced] == [500, 501, 600]
    assert charge.total_pence == 1601
    assert charge.day_return_pairs == 1


def test_incomplete_journey_is_not_charged() -> None:
    journeys = [_journey("AAA", None, "2026-11-18T08:00:00Z")]

    priced, charge = price_customer_journeys(journeys, FIXTURE_FARES)

    assert priced[0].fare_pence == 0
    assert priced[0].fare_type == "UNCHARGED"
    assert priced[0].needs_review is True
    assert charge.total_pence == 0


def test_same_station_journey_is_zero_fare_and_flagged_for_review() -> None:
    journeys = [_journey("AAA", "AAA", "2026-11-18T08:00:00Z", "2026-11-18T08:10:00Z")]

    priced, charge = price_customer_journeys(journeys, FIXTURE_FARES)

    assert priced[0].fare_pence == 0
    assert priced[0].fare_type == "ZERO_SAME_STATION"
    assert priced[0].needs_review is True
    assert priced[0].review_reason == "SAME_STATION"
    assert charge.total_pence == 0


def test_settlement_aggregates_flows_in_integer_pence_and_excludes_non_flow_journeys() -> None:
    journeys = [
        _journey("AAA", "BBB", "2026-11-18T08:00:00Z", "2026-11-18T08:30:00Z"),
        _journey("BBB", "AAA", "2026-11-18T12:00:00Z", "2026-11-18T12:30:00Z"),
        _journey("AAA", "BBB", "2026-11-18T18:00:00Z", "2026-11-18T18:30:00Z"),
        _journey("AAA", "AAA", "2026-11-18T19:00:00Z", "2026-11-18T19:10:00Z"),
        _journey("AAA", None, "2026-11-18T20:00:00Z"),
    ]
    priced, charge = price_customer_journeys(journeys, FIXTURE_FARES)

    settlements = build_settlement(priced)

    by_flow = {(s.origin, s.destination): (s.journey_count, s.revenue_pence) for s in settlements}
    assert by_flow == {
        ("AAA", "BBB"): (2, 1100),  # 500 (day return leg) + 600 (single)
        ("BBB", "AAA"): (1, 501),  # 501 (day return remainder)
    }
    assert sum(s.revenue_pence for s in settlements) == charge.total_pence


def test_load_fares_reads_reference_csv_skipping_comment() -> None:
    fares = load_fares()
    assert len(fares) == 56
    assert fares[("LDS", "SHF")] == Fare(single_pence=1180, day_return_pence=1950)


def test_two_journeys_sharing_route_produce_one_settlement_row_with_count_two() -> None:
    journeys = [
        _journey("AAA", "BBB", "2026-11-18T08:00:00Z", "2026-11-18T08:30:00Z", customer_id="C001"),
        _journey("AAA", "BBB", "2026-11-18T09:00:00Z", "2026-11-18T09:30:00Z", customer_id="C002"),
    ]
    priced, _ = price_journeys(journeys, FIXTURE_FARES)

    settlements = build_settlement(priced)

    assert len(settlements) == 1
    assert settlements[0].origin == "AAA"
    assert settlements[0].destination == "BBB"
    assert settlements[0].journey_count == 2
    assert settlements[0].revenue_pence == 1200
