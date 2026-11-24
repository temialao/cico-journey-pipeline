# CICO Journey Pipeline — Operations Runbook

Region: `eu-west-2` · AWS CLI profile: `cico` · Dashboard: `cico-overview`

All commands below are copy-pasteable from the repository root with `--profile cico` (and `AWS_PROFILE=cico` for Terraform/Make).

---

## 1. DLQ alarm: supplier files failing

**Alarm:** `cico-ingest-dlq-messages` (`AWS/SQS` `ApproximateNumberOfMessagesVisible > 0` on `cico-ingest-dlq`)

### What it means
One or more supplier CSV uploads to `s3://<landing-bucket>/incoming/<supplier_id>/<file>.csv` failed validation in `cico-ingest` three times and moved to the dead-letter queue (`cico-ingest-dlq`). Common causes:
- More than 50% of rows were rejected (for example, lowercase station codes, unknown CRS codes, invalid `event_type`, or non-UTC timestamps).
- A required header column is missing (`event_id`, `customer_id`, `event_type`, `station_code`, `event_time`).

### Impact
**High for affected passengers and operators:** events from the failed file were not written to `cico-records`. Those customers' journeys will not be built, priced, or included in operator settlement until the file is recovered and the day's fare run is re-executed. Healthy files from other suppliers continue processing normally (partial batch responses isolate failures).

### First 5 minutes
1. Check alarm state and queue depth:
   ```bash
   aws cloudwatch describe-alarms \
     --alarm-names cico-ingest-dlq-messages cico-ingest-lambda-errors \
     --query 'MetricAlarms[*].{Name:AlarmName,State:StateValue,Reason:StateReason}' \
     --output table --profile cico

   DLQ_URL=$(AWS_PROFILE=cico terraform -chdir=infra output -raw dlq_url)
   aws sqs get-queue-attributes --queue-url "$DLQ_URL" \
     --attribute-names ApproximateNumberOfMessages ApproximateNumberOfMessagesNotVisible \
     --profile cico
   ```
2. Peek at the DLQ message(s) to identify the failing S3 object key (this does **not** delete the message):
   ```bash
   DLQ_URL=$(AWS_PROFILE=cico terraform -chdir=infra output -raw dlq_url)
   aws sqs receive-message --queue-url "$DLQ_URL" \
     --max-number-of-messages 5 --visibility-timeout 10 \
     --query 'Messages[*].Body' --output text --profile cico
   ```
3. Check the file status item in DynamoDB (`file_id` is `<supplier_id>/<file_name_without_.csv>`, e.g. `supplier-b/events_lowercase_codes`):
   ```bash
   FILE_ID="supplier-b/events_lowercase_codes"
   aws dynamodb get-item --table-name cico-records \
     --key "{\"pk\":{\"S\":\"FILE#${FILE_ID}\"},\"sk\":{\"S\":\"STATUS\"}}" \
     --profile cico
   ```

### Finding the root cause
1. **CloudWatch Logs Insights (Console):** open `/aws/lambda/cico-ingest` and run:
   ```text
   fields @timestamp, stage, message
   | filter correlation_id = "supplier-b/events_lowercase_codes"
   | sort @timestamp asc
   ```
2. **CloudWatch Logs Insights (CLI):**
   ```bash
   FILE_ID="supplier-b/events_lowercase_codes"
   START_TIME=$(python3 -c 'import time; print(int(time.time()) - 3600)')
   END_TIME=$(python3 -c 'import time; print(int(time.time()))')

   QUERY_ID=$(aws logs start-query \
     --log-group-name /aws/lambda/cico-ingest \
     --start-time "$START_TIME" --end-time "$END_TIME" \
     --query-string "fields @timestamp, stage, message | filter correlation_id = \"${FILE_ID}\" | sort @timestamp asc" \
     --query 'queryId' --output text --profile cico)

   sleep 3
   aws logs get-query-results --query-id "$QUERY_ID" --profile cico
   ```
3. **Ops helper CLI (added in Phase 7):**
   ```bash
   .venv/bin/python ops/opsctl.py trace supplier-b/events_lowercase_codes
   ```

### Fix and redrive
1. **If the fix is in our code** (e.g. normalising station code casing):
   - Implement the fix with a regression test, verify `make test && make lint`, and deploy:
     ```bash
     make test && make lint && make deploy
     ```
   - Redrive the messages from `cico-ingest-dlq` back to `cico-ingest`:
     ```bash
     DLQ_ARN=$(AWS_PROFILE=cico terraform -chdir=infra output -raw ingest_dlq_arn)
     QUEUE_ARN=$(AWS_PROFILE=cico terraform -chdir=infra output -raw ingest_queue_arn)
     aws sqs start-message-move-task \
       --source-arn "$DLQ_ARN" \
       --destination-arn "$QUEUE_ARN" \
       --profile cico
     ```
   - Confirm the move task completed:
     ```bash
     aws sqs list-message-move-tasks --source-arn "$DLQ_ARN" --profile cico
     ```
2. **If the file itself was corrupt and the supplier sends a replacement:**
   - Upload the corrected CSV under the same supplier prefix (`make upload FILE=<corrected.csv> SUPPLIER=<supplier_id>`), then purge the stale DLQ message once the new file reaches `PROCESSED`.
3. Verify the file status is now `PROCESSED` and the DLQ is empty:
   ```bash
   FILE_ID="supplier-b/events_lowercase_codes"
   aws dynamodb get-item --table-name cico-records \
     --key "{\"pk\":{\"S\":\"FILE#${FILE_ID}\"},\"sk\":{\"S\":\"STATUS\"}}" \
     --profile cico

   DLQ_URL=$(AWS_PROFILE=cico terraform -chdir=infra output -raw dlq_url)
   aws sqs get-queue-attributes --queue-url "$DLQ_URL" \
     --attribute-names ApproximateNumberOfMessages --profile cico
   ```
   *(The `cico-ingest-dlq-messages` alarm will transition back to `OK` within 1–2 minutes and send a recovery email.)*

### Re-run the fare job and verify settlement
1. Re-run the fare job for the affected UTC service day (idempotent — clears and rebuilds `JOURNEYS`, `CHARGES`, and `SETTLEMENT` for that day):
   ```bash
   make run-fares DATE=2026-11-18
   ```
2. Verify the updated fare run and settlement totals through the operator API:
   ```bash
   API=$(AWS_PROFILE=cico terraform -chdir=infra output -raw api_url)
   KEY=$(AWS_PROFILE=cico terraform -chdir=infra output -raw api_key)

   curl -s -H "x-api-key: $KEY" "$API/fare-runs/2026-11-18" | jq
   curl -s -H "x-api-key: $KEY" "$API/settlement/2026-11-18" | jq
   ```

### Follow up with the supplier
Send the supplier's technical contact:
- The `file_id`, upload timestamp, `row_count`, and `bad_row_count`.
- The `reason` and sample rejected rows from the `stage = "failed"` log entry.
- Confirmation of the expected contract (required columns, uppercase 3-letter UK CRS codes, `CHECK_IN`/`CHECK_OUT`, ISO 8601 UTC timestamps) and whether we applied a temporary workaround or need a feed fix on their side.

---

## 2. Fare run failed

**Alert:** EventBridge rule `cico-batch-job-failed` (Batch Job State Change `FAILED` on `cico-fares` → SNS `cico-alerts`)

### What it means
The nightly (`02:00 UTC`) or manual AWS Batch Fargate job `cico-fare-job` exited with a non-zero status or failed to start. Either the Python process threw an exception (recording `RUN#<date> = FAILED` in DynamoDB) or AWS Batch / ECS failed to launch the container (image pull, IAM, timeout, or networking).

### Impact
**High for daily billing and operator settlement:** passenger daily charges and origin-destination revenue settlement for that service day are delayed or missing. Operator API queries (`GET /settlement/<date>`, `GET /customers/.../journeys?date=...`) and `POST /exports` will either return `404` or reflect data from an earlier run until the job succeeds.

### Reading the job logs
1. Check `RUN#<date>` in DynamoDB for the stored error reason:
   ```bash
   SERVICE_DAY="2026-11-18"
   aws dynamodb get-item --table-name cico-records \
     --key "{\"pk\":{\"S\":\"RUN#${SERVICE_DAY}\"},\"sk\":{\"S\":\"STATUS\"}}" \
     --profile cico
   ```
2. List failed jobs on `cico-fares` and inspect the most recent failure (`statusReason` and `logStreamName`):
   ```bash
   JOB_ID=$(aws batch list-jobs --job-queue cico-fares --job-status FAILED \
     --query 'jobSummaryList[0].jobId' --output text --profile cico)
   echo "Latest failed job: $JOB_ID"

   aws batch describe-jobs --jobs "$JOB_ID" \
     --query 'jobs[0].{Name:jobName,Status:status,Reason:statusReason,ExitCode:container.exitCode,LogStream:container.logStreamName}' \
     --profile cico
   ```
3. Check the Batch compute environment if the job failed before starting or stayed `RUNNABLE`:
   ```bash
   aws batch describe-compute-environments --compute-environments cico-fares-ce \
     --query 'computeEnvironments[0].{Name:computeEnvironmentName,State:state,Status:status,Reason:statusReason}' \
     --profile cico
   ```
4. Read the job's structured JSON logs in `/aws/batch/cico-fare-job`:
   ```bash
   SERVICE_DAY="2026-11-18"
   START_TIME=$(python3 -c 'import time; print(int(time.time()) - 86400)')
   END_TIME=$(python3 -c 'import time; print(int(time.time()))')

   QUERY_ID=$(aws logs start-query \
     --log-group-name /aws/batch/cico-fare-job \
     --start-time "$START_TIME" --end-time "$END_TIME" \
     --query-string "fields @timestamp, level, stage, message | filter correlation_id = \"fare-run/${SERVICE_DAY}\" | sort @timestamp asc" \
     --query 'queryId' --output text --profile cico)

   sleep 3
   aws logs get-query-results --query-id "$QUERY_ID" --profile cico
   ```
   Or tail recent logs directly:
   ```bash
   aws logs tail /aws/batch/cico-fare-job --since 1h --profile cico
   ```

### Re-running safely
The fare job is **idempotent**: before writing new results, it clears `JOURNEYS#<date>`, `CHARGES#<date>`, and `SETTLEMENT#<date>` and recomputes them from immutable `DAY#<date>` events.
1. If a code or Docker image fix was required, test, rebuild, push, and deploy first:
   ```bash
   make test && make lint && make deploy && make push-image
   ```
2. Re-run the service day on AWS Batch:
   ```bash
   make run-fares DATE=2026-11-18
   ```
   *(If AWS Batch itself is degraded and settlement is urgent, run the exact same job locally as a fallback: `make run-fares-local DATE=2026-11-18`.)*
3. Confirm `RUN#<date>` is `SUCCEEDED` and verify settlement totals via the API:
   ```bash
   API=$(AWS_PROFILE=cico terraform -chdir=infra output -raw api_url)
   KEY=$(AWS_PROFILE=cico terraform -chdir=infra output -raw api_key)

   curl -s -H "x-api-key: $KEY" "$API/fare-runs/2026-11-18" | jq
   curl -s -H "x-api-key: $KEY" "$API/settlement/2026-11-18" | jq
   ```

### Who to tell
- **If recovery finishes before the morning operator settlement cutoff:** post a brief resolution note in the internal ticketing-ops channel with the affected `service_day`, root cause, and final `journey_count` / `total_revenue_pence`.
- **If settlement will miss the morning SLA:** notify train operator settlement contacts and the ticketing duty manager immediately with an ETA, then send confirmation once `RUN#<date>` reaches `SUCCEEDED` and the settlement API / CSV export is verified.
