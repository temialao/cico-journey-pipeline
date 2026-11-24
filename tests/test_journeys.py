from common.schema import Event
from fares.journeys import build_journeys


def _evt(
    event_id: str,
    customer_id: str,
    event_type: str,
    station_code: str,
    event_time: str,
) -> Event:
    return Event(
        event_id=event_id,
        customer_id=customer_id,
        event_type=event_type,
        station_code=station_code,
        event_time=event_time,
        service_day=event_time[:10],
    )


def test_single_check_in_then_check_out_produces_one_journey() -> None:
    events = [
        _evt("E1", "C001", "CHECK_IN", "LDS", "2026-11-18T08:00:00Z"),
        _evt("E2", "C001", "CHECK_OUT", "SHF", "2026-11-18T08:50:00Z"),
    ]

    result = build_journeys(events)

    assert result.orphan_checkout_count == 0
    assert len(result.journeys) == 1
    j = result.journeys[0]
    assert j.customer_id == "C001"
    assert j.origin == "LDS"
    assert j.destination == "SHF"
    assert j.check_in_time == "2026-11-18T08:00:00Z"
    assert j.check_out_time == "2026-11-18T08:50:00Z"
    assert j.status == "COMPLETE"
    assert j.needs_review is False
    assert j.review_reason is None


def test_two_journeys_in_a_day_are_in_time_order() -> None:
    events = [
        _evt("E1", "C001", "CHECK_IN", "LDS", "2026-11-18T08:00:00Z"),
        _evt("E2", "C001", "CHECK_OUT", "SHF", "2026-11-18T08:50:00Z"),
        _evt("E3", "C001", "CHECK_IN", "SHF", "2026-11-18T17:10:00Z"),
        _evt("E4", "C001", "CHECK_OUT", "LDS", "2026-11-18T18:00:00Z"),
    ]

    result = build_journeys(events)

    assert len(result.journeys) == 2
    assert [(j.origin, j.destination) for j in result.journeys] == [
        ("LDS", "SHF"),
        ("SHF", "LDS"),
    ]
    assert result.journeys[0].check_in_time < result.journeys[1].check_in_time


def test_events_arriving_out_of_order_give_same_result() -> None:
    ordered = [
        _evt("E1", "C001", "CHECK_IN", "LDS", "2026-11-18T08:00:00Z"),
        _evt("E2", "C001", "CHECK_OUT", "SHF", "2026-11-18T08:50:00Z"),
        _evt("E3", "C001", "CHECK_IN", "SHF", "2026-11-18T17:10:00Z"),
        _evt("E4", "C001", "CHECK_OUT", "LDS", "2026-11-18T18:00:00Z"),
    ]
    shuffled = [ordered[3], ordered[1], ordered[2], ordered[0]]

    assert build_journeys(shuffled) == build_journeys(ordered)


def test_check_in_with_no_check_out_is_incomplete_and_flagged() -> None:
    events = [
        _evt("E1", "C001", "CHECK_IN", "LDS", "2026-11-18T08:00:00Z"),
    ]

    result = build_journeys(events)

    assert result.orphan_checkout_count == 0
    assert len(result.journeys) == 1
    j = result.journeys[0]
    assert j.origin == "LDS"
    assert j.destination is None
    assert j.check_out_time is None
    assert j.status == "INCOMPLETE"
    assert j.needs_review is True
    assert j.review_reason == "INCOMPLETE_JOURNEY"


def test_consecutive_check_ins_mark_first_incomplete_and_pair_second() -> None:
    events = [
        _evt("E1", "C001", "CHECK_IN", "LDS", "2026-11-18T08:00:00Z"),
        _evt("E2", "C001", "CHECK_IN", "HGT", "2026-11-18T12:00:00Z"),
        _evt("E3", "C001", "CHECK_OUT", "DON", "2026-11-18T13:00:00Z"),
    ]

    result = build_journeys(events)

    assert len(result.journeys) == 2
    assert result.journeys[0].status == "INCOMPLETE"
    assert result.journeys[0].origin == "LDS"
    assert result.journeys[1].status == "COMPLETE"
    assert (result.journeys[1].origin, result.journeys[1].destination) == ("HGT", "DON")


def test_check_out_with_no_check_in_is_orphan_ignored_and_counted() -> None:
    events = [
        _evt("E1", "C001", "CHECK_OUT", "SHF", "2026-11-18T07:30:00Z"),
        _evt("E2", "C001", "CHECK_IN", "SHF", "2026-11-18T09:00:00Z"),
        _evt("E3", "C001", "CHECK_OUT", "LDS", "2026-11-18T09:50:00Z"),
        _evt("E4", "C001", "CHECK_OUT", "LDS", "2026-11-18T11:00:00Z"),
    ]

    result = build_journeys(events)

    assert result.orphan_checkout_count == 2
    assert len(result.journeys) == 1
    assert (result.journeys[0].origin, result.journeys[0].destination) == ("SHF", "LDS")


def test_same_station_check_in_and_out_is_flagged_for_review() -> None:
    events = [
        _evt("E1", "C001", "CHECK_IN", "LDS", "2026-11-18T08:00:00Z"),
        _evt("E2", "C001", "CHECK_OUT", "LDS", "2026-11-18T08:15:00Z"),
    ]

    result = build_journeys(events)

    assert len(result.journeys) == 1
    j = result.journeys[0]
    assert j.origin == "LDS"
    assert j.destination == "LDS"
    assert j.status == "COMPLETE"
    assert j.needs_review is True
    assert j.review_reason == "SAME_STATION"
