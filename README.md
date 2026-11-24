# cico-journey-pipeline

[![CI](https://github.com/temialao/cico-journey-pipeline/actions/workflows/ci.yml/badge.svg)](https://github.com/temialao/cico-journey-pipeline/actions/workflows/ci.yml)

A demo check-in/check-out (CICO) rail ticketing pipeline built on AWS with Python 3.13 and Terraform. App suppliers upload passenger check-in and check-out CSV feeds; the pipeline validates and stores events, builds and prices daily journeys nightly on AWS Batch (Fargate), shares journeys and settlement revenue with train operators through a throttled REST API, and alerts on failures with a runbook and ops CLI.

> **Disclaimer:** All fares, customer IDs, passenger events, and revenue figures in this repository are completely made up for demonstration purposes and do not represent real rail fares or passenger data.

- **Walkthrough video:** [Watch the demo video (placeholder)](TODO-add-demo-video-link)
- **Operations runbook:** [RUNBOOK.md](RUNBOOK.md)

---

## Architecture

```mermaid
flowchart LR
    Supplier["App Suppliers<br/>(CSV Uploads)"] -->|"incoming/&lt;supplier&gt;/*.csv"| S3Landing["S3 Landing Bucket"]
    S3Landing -->|"S3 ObjectCreated Event"| SQS["SQS cico-ingest<br/>(vis 180s, maxReceive 3)"]
    SQS -->|"Batch 5 + Partial Failure"| IngestLambda["Lambda cico-ingest<br/>(Python 3.13)"]
    SQS -->|"After 3 failures"| DLQ["SQS cico-ingest-dlq"]
    IngestLambda -->|"Events & File Status"| DDB[("DynamoDB cico-records<br/>(Single Table)")]

    EBSchedule["EventBridge Schedule<br/>(02:00 UTC nightly)"] -->|"SubmitJob"| Batch["AWS Batch Fargate<br/>(cico-fare-job / ECR)"]
    Batch <-->|"Read DAY# / Write Journeys,<br/>Charges, Settlement, RUN#"| DDB

    Operator["Train Operators"] -->|"x-api-key (v1, Usage Plan)"| APIGW["API Gateway REST API<br/>(10 req/s, 1000/day)"]
    APIGW --> ApiLambda["Lambda cico-api<br/>(Python 3.13)"]
    ApiLambda -->|"Query / GetItem"| DDB
    ApiLambda -->|"PutObject + 15m Presigned URL"| S3Exports["S3 Exports Bucket"]

    DLQ -->|"Alarm (&gt; 0)"| Alerts["SNS cico-alerts<br/>(Email)"]
    IngestLambda -->|"Errors Alarm"| Alerts
    Batch -->|"EventBridge FAILED<br/>(Input Transformer)"| Alerts
    Ops["ops/opsctl.py &amp;<br/>CloudWatch Dashboard"] -.->|"Status, Trace, Redrive, Rerun"| DDB
    Ops -.-> SQS
```

---

## Workflow Stages

1. **Ingest (`src/ingest/handler.py`)**
   - Suppliers upload CSVs (`event_id, customer_id, event_type, station_code, event_time`) to `s3://<landing-bucket>/incoming/<supplier_id>/<file>.csv`.
   - S3 notifies SQS `cico-ingest`, triggering Lambda `cico-ingest` (batch size 5, `ReportBatchItemFailures`).
   - Validates headers, `CHECK_IN`/`CHECK_OUT`, station codes (against `src/common/reference/stations.csv`), and ISO 8601 UTC timestamps.
   - Skips and counts isolated bad rows; fails the entire file (without writing partial events) if `> 50%` of rows are rejected or a required column is missing, recording a grouped `reject_summary` on `FILE#<supplier>/<file>`.
   - After 3 failed attempts, SQS routes the message to `cico-ingest-dlq`.

2. **Nightly Fare Run (`src/fares/`)**
   - An EventBridge cron rule (`02:00 UTC`) submits `cico-fare-job` on AWS Batch (Fargate) with no `--date` flag, processing the previous UTC day.
   - Reads `DAY#<date>` events (paginated), sorts each customer's events chronologically, pairs `CHECK_IN` → next `CHECK_OUT`, flags incomplete check-ins and same-station tap-ins/outs for review, counts orphan check-outs, and prices journeys in **integer pence** (`src/common/reference/fares.csv`), capping out-and-back pairs (`A->B` and `B->A`) at the day return when cheaper than two singles.
   - Clears any existing `JOURNEYS#<date>`, `CHARGES#<date>`, and `SETTLEMENT#<date>` items before writing fresh ones so re-runs are fully idempotent, and updates `RUN#<date>` (`RUNNING` → `SUCCEEDED` | `FAILED`).

3. **Data-Sharing API (`src/api/handler.py`)**
   - Regional API Gateway REST API (`v1`) protected by `x-api-key` with a usage plan (`10 req/s`, burst `20`, `1,000 req/day`):

   | Method & Path | Purpose |
   | --- | --- |
   | `GET /customers/{customer_id}/journeys?date=YYYY-MM-DD` | Customer's journeys and daily charge |
   | `GET /settlement/{date}` | Journeys and revenue per origin-destination flow |
   | `GET /files/{supplier_id}/{file_name}` | Supplier file ingest status, counts, and reject summary |
   | `GET /fare-runs/{date}` | Fare run status and summary counts |
   | `POST /exports` (`{"date": "YYYY-MM-DD"}`) | Writes daily journeys CSV to exports bucket and returns a 15-minute SigV4 presigned URL |

4. **Operations & Observability (`infra/observability.tf`, `ops/opsctl.py`, `RUNBOOK.md`)**
   - Single-line structured JSON logs across every Lambda and Batch container (`level`, `message`, `correlation_id`, `stage`, plus context).
   - CloudWatch alarms on `cico-ingest-dlq` depth and `cico-ingest` errors (both alarm and OK recovery notifications) plus an EventBridge rule with an `input_transformer` for failed Batch jobs → SNS email.
   - CloudWatch dashboard `cico-overview` covering SQS/DLQ depth, Lambda invocations/errors/duration, API Gateway 4XX/5XX/latency, and a Logs Insights table of settled fare runs.
   - `ops/opsctl.py` CLI for `status`, `trace`, `trace-run`, `redrive`, `rerun`, and `reset-demo`.

---

## Testing

All tests run completely offline without touching AWS (`tests/conftest.py` injects dummy credentials and clears `AWS_PROFILE`):

- **Pure unit tests (`tests/test_journeys.py`, `tests/test_pricing.py`, `tests/test_reference_data.py`):** zero AWS dependencies; test event pairing, out-of-order arrival, incomplete/orphan/same-station edge cases, deterministic odd-penny day-return splits, and flow settlement aggregation using fixture fares.
- **Moto integration tests (`tests/test_ingest.py`, `tests/test_job.py`, `tests/test_api.py`, `tests/test_opsctl.py`):** use `moto` (`@mock_aws`) for real DynamoDB, S3, and SQS behaviour (including pagination, idempotency, presigned SigV4 URLs, and partial batch responses).
- **Lightweight mocks/fakes (`tests/test_submit.py`, `tests/test_opsctl.py`):** use `unittest.mock` / fake clients where `moto` does not implement the service API (CloudWatch Logs Insights queries, SQS `start_message_move_task`, and AWS Batch job polling/timeouts).

```bash
make install   # Creates Python 3.13 .venv via uv and installs dev dependencies
make test      # Runs pytest suite
make lint      # Runs ruff check, ruff format --check, and terraform fmt -check
```

---

## Deploy & Demo

### Prerequisites
- AWS CLI profile `cico` configured for `eu-west-2`
- Terraform `>= 1.6`, Docker, `uv`, `jq`, and `curl`

### 1. Deploy infrastructure and push the Batch image
```bash
echo 'alert_email = "you@example.com"' > infra/terraform.tfvars
make plan
make deploy       # Click "Confirm subscription" in the SNS email
make push-image   # Builds linux/amd64 image and pushes git SHA + latest to ECR
```

### 2. Run the end-to-end pipeline
```bash
# Upload valid supplier feed (41 events for 2026-11-18)
make upload FILE=data/events_good.csv SUPPLIER=supplier-a

# Run the fare job on AWS Batch (or make run-fares-local DATE=2026-11-18)
make run-fares DATE=2026-11-18

# Query the data-sharing REST API
API=$(AWS_PROFILE=cico terraform -chdir=infra output -raw api_url)
KEY=$(AWS_PROFILE=cico terraform -chdir=infra output -raw api_key)

curl -s -H "x-api-key: $KEY" "$API/settlement/2026-11-18" | jq
curl -s -H "x-api-key: $KEY" "$API/customers/C001/journeys?date=2026-11-18" | jq
curl -s -o /dev/null -w "%{http_code}\n" "$API/settlement/2026-11-18"   # 403 without key

# Request a 15-minute presigned CSV export
URL=$(curl -s -X POST -H "x-api-key: $KEY" -H "Content-Type: application/json" \
  -d '{"date":"2026-11-18"}' "$API/exports" | jq -r .url)
curl -s -o journeys.csv "$URL" && head -n 5 journeys.csv
rm -f journeys.csv
```

### 3. Operations & failure-recovery demo
```bash
make status
make upload FILE=data/events_lowercase_codes.csv SUPPLIER=supplier-b
make trace FILE_ID=supplier-b/events_lowercase_codes
make trace-run DATE=2026-11-18
make redrive
make reset-demo   # Removes only supplier-b demo data, purges queues, re-runs 2026-11-18
```

See [RUNBOOK.md](RUNBOOK.md) for the step-by-step DLQ and failed-fare-run procedures. To tear down all AWS resources when finished:

```bash
make destroy
```

---

## Design Decisions

- **SQS between S3 and Lambda:** Decouples supplier uploads from ingest processing, absorbs burst uploads without throttling DynamoDB, supports partial batch failures (`ReportBatchItemFailures`) so one broken feed never blocks healthy files in the same batch, and provides a 3-attempt retry policy + DLQ for safe redrive after a fix.
- **The >50% reject rule:** Occasional malformed rows (e.g. a single bad timestamp) are skipped and counted so the rest of a healthy feed still processes, whereas rejecting more than half a file signals a systemic feed issue (such as lowercase station codes or a broken schema) and halts ingestion before polluting DynamoDB.
- **Idempotent re-runs:** Event keys are deterministic (`DAY#<date>` / `CUST#<id>#<time>#<event_id>`), so re-ingesting a file produces zero duplicates. The fare job clears `JOURNEYS#<date>`, `CHARGES#<date>`, and `SETTLEMENT#<date>` before writing new items, guaranteeing re-running a day leaves no stale records.
- **AWS Batch (Fargate) rather than Lambda for the fare run:** Avoids Lambda's 15-minute runtime limit as daily passenger volumes grow, keeps containerised dependencies predictable, and provides native `Batch Job State Change` events for alerting and operational tracing.
- **REST API rather than HTTP API:** API Gateway v2 HTTP APIs do not support API keys or usage plans; using a REST API enables per-key throttling (`10 req/s`, burst `20`) and daily quotas (`1,000/day`) natively.
- **Presigned S3 URLs for CSV exports:** Keeps large CSV downloads off API Gateway's 10 MB payload limit and Lambda execution memory/time, while limiting access with a short 15-minute SigV4 expiry.

---

## What I'd Change for Production

- **`DAY#<date>` hot partition at national volumes:** Storing every event for a service day under one partition key (`DAY#<date>`) works for a demo but would hit DynamoDB's per-partition throughput limit at national rail scale. For production, shard event partitions (e.g. `DAY#<date>#<00..NN>` by customer hash) or land validated events in partitioned Parquet on S3 and run the nightly job over S3/Athena or Spark/Batch.
- **UTC date as the service day:** UK rail operates in `Europe/London` (handling GMT/BST transitions) and uses a post-midnight rail-day boundary (typically `04:30`) so late-night journeys don't split across two calendar dates. Production should derive the service day from `Europe/London` local time with a configurable rail-day cutoff.
- **API keys are identification and throttling, not authentication:** API Gateway API keys identify callers and enforce usage plans, but should not be treated as strong authentication or authorisation. Production should enforce IAM SigV4, mTLS, or OAuth 2.0 / Cognito JWT authorisers with per-operator claims restricting each operator to its own flows.
- **Networking & state:** Move Batch Fargate tasks into private subnets with VPC endpoints (S3, DynamoDB, ECR, CloudWatch Logs) instead of the default VPC with public IPs; move Terraform state to an encrypted S3 backend with state locking and separate `dev`/`staging`/`prod` workspaces.
- **Data lifecycle, security & CI/CD:** Enable customer-managed KMS keys, DynamoDB PITR, and TTL-driven archival to S3 Glacier; add real rail fare rules (peak/off-peak windows, weekly/monthly caps, railcards); and automate deployments via GitHub Actions OIDC with canary Lambda rollouts and X-Ray/OpenTelemetry tracing.
