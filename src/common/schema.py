import csv
import io
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta

REQUIRED_COLUMNS = (
    "event_id",
    "customer_id",
    "event_type",
    "station_code",
    "event_time",
)
VALID_EVENT_TYPES = frozenset({"CHECK_IN", "CHECK_OUT"})
FILE_STATUS_SK = "STATUS"
RUN_STATUS_SK = "STATUS"


@dataclass(frozen=True)
class Event:
    event_id: str
    customer_id: str
    event_type: str
    station_code: str
    event_time: str
    service_day: str


@dataclass(frozen=True)
class RowError:
    row_number: int
    reason: str
    error_type: str = ""
    value: str = ""


def summarize_errors(errors: list[RowError], max_examples: int = 3) -> list[str]:
    """Group row errors by error_type with counts and up to max_examples unique values."""
    counts: dict[str, int] = {}
    examples: dict[str, list[str]] = {}
    order: list[str] = []

    for err in errors:
        err_type = err.error_type or err.reason.split(":", 1)[0].strip()
        if err_type not in counts:
            counts[err_type] = 0
            examples[err_type] = []
            order.append(err_type)
        counts[err_type] += 1
        val = err.value
        if val and val not in examples[err_type] and len(examples[err_type]) < max_examples:
            examples[err_type].append(val)

    ranked = sorted(order, key=lambda k: (-counts[k], order.index(k)))
    summary: list[str] = []
    for err_type in ranked:
        count = counts[err_type]
        vals = examples[err_type]
        if vals:
            summary.append(f"{err_type} x{count} ({', '.join(vals)})")
        else:
            summary.append(f"{err_type} x{count}")
    return summary


@dataclass(frozen=True)
class ValidationResult:
    missing_columns: tuple[str, ...]
    events: list[Event]
    errors: list[RowError]
    total_rows: int

    @property
    def bad_row_count(self) -> int:
        return len(self.errors)

    @property
    def rejection_rate(self) -> float:
        if self.total_rows == 0:
            return 0.0
        return self.bad_row_count / self.total_rows

    @property
    def exceeds_failure_threshold(self) -> bool:
        return self.total_rows > 0 and self.bad_row_count * 2 > self.total_rows


def event_pk(service_day: str) -> str:
    return f"DAY#{service_day}"


def event_sk(customer_id: str, event_time: str, event_id: str) -> str:
    return f"CUST#{customer_id}#{event_time}#{event_id}"


def file_pk(file_id: str) -> str:
    return f"FILE#{file_id}"


def journey_pk(service_day: str) -> str:
    return f"JOURNEYS#{service_day}"


def journey_sk(customer_id: str, check_in_time: str) -> str:
    return f"CUST#{customer_id}#{check_in_time}"


def charge_pk(service_day: str) -> str:
    return f"CHARGES#{service_day}"


def charge_sk(customer_id: str) -> str:
    return f"CUST#{customer_id}"


def settlement_pk(service_day: str) -> str:
    return f"SETTLEMENT#{service_day}"


def settlement_sk(origin: str, destination: str) -> str:
    return f"FLOW#{origin}-{destination}"


def run_pk(service_day: str) -> str:
    return f"RUN#{service_day}"


def parse_s3_key(key: str) -> tuple[str, str, str]:
    """Parse incoming/<supplier_id>/<file>.csv into (supplier_id, file_name, file_id)."""
    trimmed = key.removeprefix("incoming/")
    if "/" not in trimmed:
        raise ValueError(f"S3 key missing supplier prefix: {key}")

    supplier_id, raw_name = trimmed.split("/", 1)
    if not supplier_id or not raw_name:
        raise ValueError(f"Invalid S3 key format: {key}")

    file_name = raw_name.removesuffix(".csv")
    file_id = f"{supplier_id}/{file_name}"
    return supplier_id, file_name, file_id


def parse_utc_timestamp(value: str) -> datetime | None:
    """Parse an ISO 8601 UTC timestamp, returning None if invalid or non-UTC."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None or dt.utcoffset() != timedelta(0):
        return None
    return dt


def validate_csv(csv_text: str, valid_stations: Collection[str]) -> ValidationResult:
    """Validate CSV header and rows. Station code matching is intentionally case-sensitive."""
    reader = csv.DictReader(io.StringIO(csv_text))
    fieldnames = reader.fieldnames or []
    missing = tuple(col for col in REQUIRED_COLUMNS if col not in fieldnames)
    if missing:
        return ValidationResult(missing_columns=missing, events=[], errors=[], total_rows=0)

    events: list[Event] = []
    errors: list[RowError] = []
    total_rows = 0

    for row_number, row in enumerate(reader, start=2):
        total_rows += 1
        event_id = (row.get("event_id") or "").strip()
        customer_id = (row.get("customer_id") or "").strip()
        event_type = (row.get("event_type") or "").strip()
        station_code = row.get("station_code") or ""
        event_time = (row.get("event_time") or "").strip()

        if not event_id:
            errors.append(
                RowError(
                    row_number=row_number,
                    reason="missing event_id",
                    error_type="missing event_id",
                )
            )
            continue
        if not customer_id:
            errors.append(
                RowError(
                    row_number=row_number,
                    reason="missing customer_id",
                    error_type="missing customer_id",
                )
            )
            continue
        if event_type not in VALID_EVENT_TYPES:
            errors.append(
                RowError(
                    row_number=row_number,
                    reason=f"invalid event_type: {event_type}",
                    error_type="invalid event_type",
                    value=event_type,
                )
            )
            continue
        if station_code not in valid_stations:
            errors.append(
                RowError(
                    row_number=row_number,
                    reason=f"unknown station_code: {station_code}",
                    error_type="unknown station_code",
                    value=station_code,
                )
            )
            continue
        parsed_time = parse_utc_timestamp(event_time)
        if parsed_time is None:
            errors.append(
                RowError(
                    row_number=row_number,
                    reason=f"invalid event_time: {event_time}",
                    error_type="invalid event_time",
                    value=event_time,
                )
            )
            continue

        events.append(
            Event(
                event_id=event_id,
                customer_id=customer_id,
                event_type=event_type,
                station_code=station_code,
                event_time=event_time,
                service_day=parsed_time.date().isoformat(),
            )
        )

    return ValidationResult(
        missing_columns=(),
        events=events,
        errors=errors,
        total_rows=total_rows,
    )
