AWS_PROFILE ?= cico
VENV := .venv
INFRA_DIR := infra

.PHONY: install test lint plan deploy destroy upload run-fares-local push-image run-fares status trace trace-run redrive rerun reset-demo

install:
	uv venv --python 3.13 --allow-existing
	uv pip install --python $(VENV)/bin/python -e ".[dev]"

test:
	$(VENV)/bin/pytest

lint:
	$(VENV)/bin/ruff check src ops tests
	$(VENV)/bin/ruff format --check src ops tests
	terraform fmt -check -recursive $(INFRA_DIR)

plan:
	AWS_PROFILE=$(AWS_PROFILE) terraform -chdir=$(INFRA_DIR) init -input=false
	AWS_PROFILE=$(AWS_PROFILE) terraform -chdir=$(INFRA_DIR) plan

deploy:
	AWS_PROFILE=$(AWS_PROFILE) terraform -chdir=$(INFRA_DIR) init -input=false
	AWS_PROFILE=$(AWS_PROFILE) terraform -chdir=$(INFRA_DIR) apply

destroy:
	AWS_PROFILE=$(AWS_PROFILE) terraform -chdir=$(INFRA_DIR) destroy

upload:
	@test -n "$(FILE)" || (echo "Usage: make upload FILE=<path/to/file.csv> SUPPLIER=<supplier_id>" && exit 1)
	@test -n "$(SUPPLIER)" || (echo "Usage: make upload FILE=<path/to/file.csv> SUPPLIER=<supplier_id>" && exit 1)
	@BUCKET=$$(AWS_PROFILE=$(AWS_PROFILE) terraform -chdir=$(INFRA_DIR) output -raw landing_bucket_name) && \
	aws s3 cp "$(FILE)" "s3://$$BUCKET/incoming/$(SUPPLIER)/$(notdir $(FILE))" --profile $(AWS_PROFILE)

run-fares-local:
	@TABLE=$$(AWS_PROFILE=$(AWS_PROFILE) terraform -chdir=$(INFRA_DIR) output -raw dynamodb_table_name) && \
	AWS_PROFILE=$(AWS_PROFILE) AWS_DEFAULT_REGION=eu-west-2 TABLE_NAME=$$TABLE PYTHONPATH=src \
	$(VENV)/bin/python -m fares.job $(if $(DATE),--date $(DATE),)

push-image:
	@REPO_URL=$$(AWS_PROFILE=$(AWS_PROFILE) terraform -chdir=$(INFRA_DIR) output -raw ecr_repository_url) && \
	REGISTRY=$${REPO_URL%%/*} && \
	SHA=$$(git rev-parse --short HEAD) && \
	aws ecr get-login-password --region eu-west-2 --profile $(AWS_PROFILE) | \
		docker login --username AWS --password-stdin "$$REGISTRY" && \
	docker build --platform linux/amd64 -f batch/Dockerfile -t "$$REPO_URL:$$SHA" -t "$$REPO_URL:latest" . && \
	docker push "$$REPO_URL:$$SHA" && \
	docker push "$$REPO_URL:latest"

run-fares:
	@QUEUE=$$(AWS_PROFILE=$(AWS_PROFILE) terraform -chdir=$(INFRA_DIR) output -raw batch_job_queue_name) && \
	JOB_DEF=$$(AWS_PROFILE=$(AWS_PROFILE) terraform -chdir=$(INFRA_DIR) output -raw batch_job_definition_name) && \
	AWS_PROFILE=$(AWS_PROFILE) AWS_DEFAULT_REGION=eu-west-2 PYTHONPATH=src \
	$(VENV)/bin/python -m fares.submit --job-queue "$$QUEUE" --job-definition "$$JOB_DEF" $(if $(DATE),--date $(DATE),)

status:
	AWS_PROFILE=$(AWS_PROFILE) AWS_DEFAULT_REGION=eu-west-2 PYTHONPATH=src:ops \
	$(VENV)/bin/python ops/opsctl.py status $(if $(DAYS),--days $(DAYS),)

trace:
	@test -n "$(FILE_ID)" || (echo "Usage: make trace FILE_ID=<supplier_id>/<file_name> [SINCE=15m]" && exit 1)
	AWS_PROFILE=$(AWS_PROFILE) AWS_DEFAULT_REGION=eu-west-2 PYTHONPATH=src:ops \
	$(VENV)/bin/python ops/opsctl.py trace "$(FILE_ID)" $(if $(SINCE),--since "$(SINCE)",)

trace-run:
	@test -n "$(DATE)" || (echo "Usage: make trace-run DATE=YYYY-MM-DD" && exit 1)
	AWS_PROFILE=$(AWS_PROFILE) AWS_DEFAULT_REGION=eu-west-2 PYTHONPATH=src:ops \
	$(VENV)/bin/python ops/opsctl.py trace-run "$(DATE)"

redrive:
	AWS_PROFILE=$(AWS_PROFILE) AWS_DEFAULT_REGION=eu-west-2 PYTHONPATH=src:ops \
	$(VENV)/bin/python ops/opsctl.py redrive

rerun:
	@test -n "$(DATE)" || (echo "Usage: make rerun DATE=YYYY-MM-DD" && exit 1)
	AWS_PROFILE=$(AWS_PROFILE) AWS_DEFAULT_REGION=eu-west-2 PYTHONPATH=src:ops \
	$(VENV)/bin/python ops/opsctl.py rerun "$(DATE)"

reset-demo:
	AWS_PROFILE=$(AWS_PROFILE) AWS_DEFAULT_REGION=eu-west-2 PYTHONPATH=src:ops \
	$(VENV)/bin/python ops/opsctl.py reset-demo $(if $(DATE),--date $(DATE),)
