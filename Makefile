# GameShark Runtime: one entry for the runtime tests, the daemon, and the companion apps.
#
#   make check                      lint and the full runtime suite (what CI's test job runs)
#   make doctor                     read only preflight of this host
#   make run INFERENCE_URL=http://127.0.0.1:30000/v1 MODEL=<name>
#   make run-fake                   the daemon with the deterministic demo model
#   make mac-app                    StarkMac.app (macOS)
#
# The runtime targets need uv; the mac and ios targets need macOS with Xcode.

PROTO := prototype
UV    ?= uv
STARK := cd $(PROTO) && $(UV) run stark

INFERENCE_URL ?=
MODEL         ?= default
RUN_ARGS      ?= --notify
SIMULATOR     ?= iPhone 18 Pro

.DEFAULT_GOAL := help
.PHONY: help sync lint test check critical doctor run run-fake demo build clean \
        mac-test mac-integration mac-app mac-demo ios-test ios-demo

help:  ## list the targets
	@awk -F':.*## ' '/^[a-z-]+:.*## /{printf "  %-16s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

sync:  ## install the runtime and its dev tools into prototype/.venv
	cd $(PROTO) && $(UV) sync

lint:  ## ruff over the runtime
	cd $(PROTO) && $(UV) run ruff check .

test:  ## the full runtime suite (real subprocess kills; a few minutes)
	cd $(PROTO) && $(UV) run pytest -q

check: lint test  ## lint, then the full suite

critical:  ## the crash and fencing core only (under a minute)
	cd $(PROTO) && $(UV) run pytest -q tests/test_invariants.py tests/test_recovery.py \
	    tests/test_lease_fencing.py tests/test_expired_lease.py tests/test_webhook_effect.py \
	    tests/test_presence.py tests/test_presence_fuzz.py

doctor:  ## read only preflight: host, database, token, model endpoint
	$(STARK) doctor $(if $(INFERENCE_URL),--inference-url $(INFERENCE_URL) --model $(MODEL))

run:  ## serve Stark; needs INFERENCE_URL (and MODEL)
	@test -n "$(INFERENCE_URL)" || { echo "set INFERENCE_URL, or use make run-fake"; exit 2; }
	$(STARK) run $(RUN_ARGS) --inference-url $(INFERENCE_URL) --model $(MODEL)

run-fake:  ## serve Stark with the deterministic demo model
	$(STARK) run $(RUN_ARGS) --fake-model

demo:  ## the v0.1 and v0.2 narrated demos (real SIGKILL, no network)
	cd $(PROTO) && $(UV) run python demo.py && $(UV) run python demo_v2.py

build:  ## wheel and sdist into prototype/dist
	cd $(PROTO) && $(UV) build

clean:  ## remove build output and caches (never a database)
	rm -rf $(PROTO)/dist $(PROTO)/.pytest_cache $(PROTO)/.ruff_cache mac/build

mac-test:  ## StarkKit unit tests and the sprite tool tests
	$(UV) run --with pillow==11.0.0 --with numpy==2.1.3 --with pytest pytest mac/tools
	mac/scripts/swiftpm.sh test

mac-integration:  ## StarkKit against the real runtime
	STARK_INTEGRATION=1 mac/scripts/swiftpm.sh test --filter IntegrationTests

mac-app:  ## build mac/build/StarkMac.app
	mac/scripts/build-app.sh

mac-demo:  ## the StarkMac acceptance checks
	mac/scripts/demo.sh

ios-test:  ## Stark Pocket unit tests in a simulator
	xcodebuild -project ios/StarkPocket/StarkPocket.xcodeproj -scheme StarkPocket \
	    -destination "platform=iOS Simulator,name=$(SIMULATOR)" \
	    -derivedDataPath ios/StarkPocket/build test -only-testing:StarkPocketTests

ios-demo:  ## Stark Pocket handoff acceptance in a simulator against this Mac's runtime
	ios/scripts/pocket-demo.sh --simulator "$(SIMULATOR)"
