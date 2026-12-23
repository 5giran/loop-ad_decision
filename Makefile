# Local demo stack and the checks a reviewer can run. See docs/local-demo.md.
COMPOSE := docker compose -f compose.demo.yml
USERS ?= 2000
# Extra seed options, e.g. SEED_ARGS=--fast-load for large audiences.
SEED_ARGS ?=

.PHONY: demo-up demo-seed demo-walkthrough demo-down test gate

# Start PostgreSQL, ClickHouse and the API. The pinned contract schemas are
# downloaded into Docker volumes first (see the contract-schema service).
demo-up:
	$(COMPOSE) up --detach --build --wait

# Seed one synthetic promotion. For a large audience: USERS=100000 SEED_ARGS=--fast-load
demo-seed:
	$(COMPOSE) --profile tools run --rm -T demo-tools python scripts/demo/seed.py --users $(USERS) $(SEED_ARGS)

# Run creation -> assignment -> evaluation, checking every response.
demo-walkthrough:
	$(COMPOSE) --profile tools run --rm -T demo-tools python scripts/demo/walkthrough.py

# Remove the containers and all demo data.
demo-down:
	$(COMPOSE) --profile tools down --volumes --remove-orphans

test:
	python -m pytest -q

gate:
	./scripts/run-contract-gate.sh
