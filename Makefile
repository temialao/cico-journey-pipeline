AWS_PROFILE ?= cico
VENV := .venv
INFRA_DIR := infra

.PHONY: install test lint plan deploy destroy upload run-fares-local

install:
	uv venv --python 3.13 --allow-existing
	uv pip install --python $(VENV)/bin/python -e ".[dev]"

test:
	$(VENV)/bin/pytest

lint:
	$(VENV)/bin/ruff check src tests
	$(VENV)/bin/ruff format --check src tests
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
