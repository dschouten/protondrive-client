PY      := .venv/bin/python
PYTEST  := .venv/bin/pytest
RUFF    := .venv/bin/ruff
export PYTHONPATH := src
# Development runs use the vendored CLI; installed builds use /usr/lib/protondrive-client/.
export PDC_CLI := $(CURDIR)/vendor/proton-drive

.PHONY: help venv test test-integration lint fmt vendor-check run-ui run-service clean

help:
	@echo "venv              create .venv (uses system PyGObject)"
	@echo "test              unit tests"
	@echo "test-integration  tests against a real Drive account (writes in a test folder)"
	@echo "lint / fmt        ruff check / ruff format"
	@echo "vendor-check      verify vendor/proton-drive against the pinned checksum"
	@echo "run-ui            run the UI from source"
	@echo "run-service       run the background service from source"

venv:
	python3 -m venv --system-site-packages .venv
	.venv/bin/pip install -q -e '.[dev]'

test:
	$(PYTEST) -q

test-integration:
	PDC_INTEGRATION=1 $(PYTEST) -q -m integration

lint:
	$(RUFF) check src tests
	$(RUFF) format --check src tests

fmt:
	$(RUFF) format src tests
	$(RUFF) check --fix src tests

vendor-check:
	cd vendor && sha256sum -c proton-drive.sha256
	@echo "pinned version: $$(cat vendor/proton-drive.version)"

run-ui:
	$(PY) -m protondrive_client.ui.main

run-service:
	$(PY) -m protondrive_client.service.main

clean:
	rm -rf build dist *.egg-info .pytest_cache .ruff_cache
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
