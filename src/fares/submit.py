import argparse
import sys
import time
from collections.abc import Callable, Sequence
from datetime import date
from typing import Any

import boto3

TERMINAL_STATUSES = frozenset({"SUCCEEDED", "FAILED"})
DEFAULT_POLL_INTERVAL_SECONDS = 5.0
DEFAULT_RUNNABLE_HINT_SECONDS = 180.0
DEFAULT_MAX_WAIT_SECONDS = 900.0


def _get_batch_client() -> Any:
    return boto3.client("batch")


def submit_and_wait(
    *,
    job_queue: str,
    job_definition: str,
    service_day: str | None = None,
    poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
    runnable_hint_seconds: float = DEFAULT_RUNNABLE_HINT_SECONDS,
    max_wait_seconds: float = DEFAULT_MAX_WAIT_SECONDS,
    batch_client: Any | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Submit a fare job to AWS Batch and poll until completion or timeout."""
    if service_day is not None:
        date.fromisoformat(service_day)

    client = batch_client or _get_batch_client()
    job_name = f"cico-fare-job-{service_day}" if service_day else "cico-fare-job-manual"

    submit_kwargs: dict[str, Any] = {
        "jobName": job_name,
        "jobQueue": job_queue,
        "jobDefinition": job_definition,
    }
    if service_day is not None:
        submit_kwargs["containerOverrides"] = {"command": ["--date", service_day]}

    submitted = client.submit_job(**submit_kwargs)
    job_id = submitted["jobId"]
    print(f"Submitted job {job_name} (jobId={job_id})", flush=True)

    started_at = clock()
    runnable_since: float | None = None
    runnable_hint_printed = False
    last_status: str | None = None

    while True:
        response = client.describe_jobs(jobs=[job_id])
        jobs = response.get("jobs", [])
        if not jobs:
            raise RuntimeError(f"Batch job not found: {job_id}")

        job = jobs[0]
        status = job["status"]
        if status != last_status:
            print(f"Job {job_id}: {status}", flush=True)
            last_status = status

        if status in TERMINAL_STATUSES:
            log_stream = job.get("container", {}).get("logStreamName")
            if log_stream:
                print(f"Log stream: {log_stream}", flush=True)
            if status == "FAILED":
                reason = job.get("statusReason", "unknown reason")
                print(f"Job failed: {reason}", file=sys.stderr, flush=True)
            return job

        now = clock()
        if status == "RUNNABLE":
            if runnable_since is None:
                runnable_since = now
            elif not runnable_hint_printed and (now - runnable_since) > runnable_hint_seconds:
                print(
                    "Hint: job has been RUNNABLE for over 3 minutes; "
                    "check the Batch compute environment status and networking.",
                    flush=True,
                )
                runnable_hint_printed = True
        else:
            runnable_since = None

        if (now - started_at) >= max_wait_seconds:
            raise TimeoutError(
                f"Job {job_id} did not finish within {int(max_wait_seconds)}s "
                f"(last status: {status})"
            )

        sleep(poll_interval_seconds)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Submit and poll the CICO AWS Batch fare job")
    parser.add_argument("--job-queue", required=True, help="AWS Batch job queue name or ARN")
    parser.add_argument(
        "--job-definition", required=True, help="AWS Batch job definition name or ARN"
    )
    parser.add_argument(
        "--date",
        dest="service_day",
        default=None,
        help="Optional UTC service day in YYYY-MM-DD format",
    )
    args = parser.parse_args(argv)

    try:
        job = submit_and_wait(
            job_queue=args.job_queue,
            job_definition=args.job_definition,
            service_day=args.service_day,
        )
    except TimeoutError as exc:
        print(str(exc), file=sys.stderr, flush=True)
        return 1

    return 0 if job["status"] == "SUCCEEDED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
