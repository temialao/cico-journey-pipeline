import pytest

from fares.submit import main, submit_and_wait


class _FakeBatchClient:
    def __init__(self, responses: list[dict]) -> None:
        self.submit_calls: list[dict] = []
        self.describe_calls: list[list[str]] = []
        self._responses = list(responses)
        self._index = 0

    def submit_job(self, **kwargs) -> dict:
        self.submit_calls.append(kwargs)
        return {"jobId": "job-123", "jobName": kwargs["jobName"]}

    def describe_jobs(self, *, jobs: list[str]) -> dict:
        self.describe_calls.append(jobs)
        idx = min(self._index, len(self._responses) - 1)
        self._index += 1
        return {"jobs": [self._responses[idx]]}


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_submit_and_wait_passes_date_override_and_polls_to_succeeded(capsys) -> None:
    client = _FakeBatchClient(
        [
            {"jobId": "job-123", "status": "SUBMITTED"},
            {"jobId": "job-123", "status": "RUNNABLE"},
            {"jobId": "job-123", "status": "RUNNING"},
            {
                "jobId": "job-123",
                "status": "SUCCEEDED",
                "container": {"logStreamName": "fare-job/default/abc"},
            },
        ]
    )
    clock = _FakeClock()

    job = submit_and_wait(
        job_queue="cico-fares",
        job_definition="cico-fare-job",
        service_day="2026-11-18",
        poll_interval_seconds=5.0,
        batch_client=client,
        clock=clock,
        sleep=clock.advance,
    )

    assert job["status"] == "SUCCEEDED"
    assert client.submit_calls == [
        {
            "jobName": "cico-fare-job-2026-11-18",
            "jobQueue": "cico-fares",
            "jobDefinition": "cico-fare-job",
            "containerOverrides": {"command": ["--date", "2026-11-18"]},
        }
    ]
    out = capsys.readouterr().out
    assert "SUCCEEDED" in out
    assert "fare-job/default/abc" in out


def test_submit_and_wait_without_date_omits_command_override() -> None:
    client = _FakeBatchClient([{"jobId": "job-123", "status": "SUCCEEDED"}])
    clock = _FakeClock()

    job = submit_and_wait(
        job_queue="cico-fares",
        job_definition="cico-fare-job",
        batch_client=client,
        clock=clock,
        sleep=clock.advance,
    )

    assert job["status"] == "SUCCEEDED"
    assert "containerOverrides" not in client.submit_calls[0]


def test_submit_and_wait_prints_hint_when_runnable_over_three_minutes(capsys) -> None:
    # Each poll advances 60s: RUNNABLE at t=0, 60, 120, 180, 240 (>180s -> hint), then SUCCEEDED
    client = _FakeBatchClient(
        [
            {"jobId": "job-123", "status": "RUNNABLE"},
            {"jobId": "job-123", "status": "RUNNABLE"},
            {"jobId": "job-123", "status": "RUNNABLE"},
            {"jobId": "job-123", "status": "RUNNABLE"},
            {"jobId": "job-123", "status": "RUNNABLE"},
            {"jobId": "job-123", "status": "RUNNABLE"},
            {"jobId": "job-123", "status": "SUCCEEDED"},
        ]
    )
    clock = _FakeClock()

    job = submit_and_wait(
        job_queue="cico-fares",
        job_definition="cico-fare-job",
        poll_interval_seconds=60.0,
        runnable_hint_seconds=180.0,
        max_wait_seconds=900.0,
        batch_client=client,
        clock=clock,
        sleep=clock.advance,
    )

    assert job["status"] == "SUCCEEDED"
    out = capsys.readouterr().out
    assert out.count("check the Batch compute environment status") == 1


def test_submit_and_wait_times_out_after_fifteen_minutes() -> None:
    client = _FakeBatchClient([{"jobId": "job-123", "status": "RUNNABLE"}])
    clock = _FakeClock()

    with pytest.raises(TimeoutError, match="did not finish within 900s"):
        submit_and_wait(
            job_queue="cico-fares",
            job_definition="cico-fare-job",
            poll_interval_seconds=100.0,
            runnable_hint_seconds=180.0,
            max_wait_seconds=900.0,
            batch_client=client,
            clock=clock,
            sleep=clock.advance,
        )


def test_main_returns_nonzero_on_failed_job(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    client = _FakeBatchClient(
        [
            {
                "jobId": "job-123",
                "status": "FAILED",
                "statusReason": "Essential container in task exited",
            }
        ]
    )
    monkeypatch.setattr("fares.submit._get_batch_client", lambda: client)

    code = main(["--job-queue", "cico-fares", "--job-definition", "cico-fare-job"])

    assert code == 1
    assert "Essential container in task exited" in capsys.readouterr().err
