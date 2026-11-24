import json
from typing import Any


def log_event(
    level: str,
    message: str,
    *,
    correlation_id: str,
    stage: str,
    **context: Any,
) -> dict[str, Any]:
    """Emit a single-line JSON log record to stdout for CloudWatch Logs."""
    record: dict[str, Any] = {
        "level": level.upper(),
        "message": message,
        "correlation_id": correlation_id,
        "stage": stage,
        **context,
    }
    print(json.dumps(record, default=str), flush=True)
    return record
