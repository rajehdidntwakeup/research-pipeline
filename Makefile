.PHONY: test dry-run live

test:
	python -m pytest

dry-run:
	rp run --config workloads/literature-review.yaml --dry-run

live:
	python tests/live_smoke.py "$(WORKLOAD)"

WORKLOAD ?= workloads/live-smoke.yaml
