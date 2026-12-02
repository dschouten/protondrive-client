PY      := .venv/bin/python
PYTEST  := .venv/bin/pytest
RUFF    := .venv/bin/ruff
export PYTHONPATH := src
# Development runs use the vendored CLI; installed builds use /usr/lib/protondrive-client/.
export PDC_CLI := $(CURDIR)/vendor/proton-drive

.PHONY: help venv test test-integration lint fmt vendor-check run-ui run-service run-demo \
        screenshots dev-install dev-uninstall deb clean

help:
	@echo "venv              create .venv (uses system PyGObject)"
	@echo "test              unit tests"
	@echo "test-integration  tests against a real Drive account (writes in a test folder)"
	@echo "lint / fmt        ruff check / ruff format"
	@echo "vendor-check      verify vendor/proton-drive against the pinned checksum"
	@echo "run-ui            run the UI from source"
	@echo "run-service       run the background service from source"
	@echo "run-demo          run service + UI against an in-memory demo drive (private bus)"
	@echo "screenshots       render UI screenshots headlessly into build/screenshots"
	@echo "dev-install       install D-Bus activation + systemd user unit pointing at this checkout"
	@echo "dev-uninstall     remove them again"
	@echo "deb               build the .deb into build/deb and run lintian"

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

# PDC_DEV=1 lets the UI start the service itself if it isn't installed for activation.
run-ui:
	PDC_DEV=1 $(PY) -m protondrive_client.ui.main

run-service:
	$(PY) -m protondrive_client.service.main

run-demo:
	tools/demo-session.sh "" -- .venv/bin/python -m protondrive_client.ui.main

screenshots:
	dbus-run-session -- tools/headless-screenshots.sh "home,list,folder,trash,light,shared,narrow"

DBUS_DIR    := $(HOME)/.local/share/dbus-1/services
UNIT_DIR    := $(HOME)/.config/systemd/user
DBUS_FILE   := io.github.protondriveclient.ProtonDriveClient.Daemon.service
SYNCD_DEV   := $(CURDIR)/.venv/bin/protondrive-syncd

dev-install:
	@test -x $(SYNCD_DEV) || { echo "run 'make venv' first"; exit 1; }
	mkdir -p $(DBUS_DIR) $(UNIT_DIR)
	sed 's|@SYNCD@|$(SYNCD_DEV)|' data/dbus/$(DBUS_FILE).in > $(DBUS_DIR)/$(DBUS_FILE)
	sed 's|@SYNCD@|$(SYNCD_DEV)|' data/systemd/protondrive-syncd.service.in \
	  > $(UNIT_DIR)/protondrive-syncd.service
	systemctl --user daemon-reload
	@echo "installed; the service now starts on demand (systemctl --user status protondrive-syncd)"

dev-uninstall:
	-systemctl --user stop protondrive-syncd.service
	rm -f $(DBUS_DIR)/$(DBUS_FILE) $(UNIT_DIR)/protondrive-syncd.service
	systemctl --user daemon-reload

deb: vendor-check
	dpkg-buildpackage -us -uc -b
	mkdir -p build/deb
	mv ../protondrive-client_$$(dpkg-parsechangelog -S Version)_* build/deb/
	lintian --info build/deb/*.changes

clean:
	rm -rf build dist *.egg-info .pytest_cache .ruff_cache
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
