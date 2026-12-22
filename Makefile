CACHE_DIR_CPU = .buildx-cache-cpu
CACHE_DIR_GPU = .buildx-cache-gpu

# Your GitHub login
GITHUB_USER = konstantinkorzov
# Image name (any, for example cp2k-mace)
IMAGE_NAME = cp2k-mace
# Registry
REGISTRY = ghcr.io

# Version (set manually or taken from git)
TAG ?= latest

# Image paths
CPU_IMAGE = $(REGISTRY)/$(GITHUB_USER)/$(IMAGE_NAME):$(TAG)-cpu
GPU_IMAGE = $(REGISTRY)/$(GITHUB_USER)/$(IMAGE_NAME):$(TAG)-gpu

.PHONY: build build-cpu build-gpu push push-cpu push-gpu release release-cpu release-gpu clean
.PHONY: test test-offline test-list test-only audit audit-deps audit-deps-env lint types ratchet publish update

# ==========================================
# Build (locally)
# ==========================================

# Build both images (use only after Dockerfile changes)
build: build-cpu build-gpu

# Build the CPU image only (local checks)
build-cpu:
	docker buildx build \
		--build-arg CP2K_IMAGE=cp2k/cp2k:2026.2_mpich_generic_psmp@sha256:28e35f63a5253b95cc0f50e786370669185ad9f58eacacf33170cb1257216f36 \
		--load \
		--cache-to type=local,dest=$(CACHE_DIR_CPU),mode=max \
		--cache-from type=local,src=$(CACHE_DIR_CPU) \
		-t $(CPU_IMAGE) .

# Build the GPU image only (for the server)
build-gpu:
	docker buildx build \
		--build-arg CP2K_IMAGE=cp2k/cp2k:2025.1_mpich_generic_cuda_P100_psmp@sha256:e2912cc9500a42a08b3e057e383182b96f395b7477c8eb55e93db6e29cb1c2ae \
		--load \
		--cache-to type=local,dest=$(CACHE_DIR_GPU),mode=max \
		--cache-from type=local,src=$(CACHE_DIR_GPU) \
		-t $(GPU_IMAGE) .
# ==========================================
# Push to GHCR
# ==========================================

# Push both images
push: push-cpu push-gpu

# Push the CPU image only
push-cpu:
	docker push $(CPU_IMAGE)

# Push the GPU image only
push-gpu:
	docker push $(GPU_IMAGE)

# ==========================================
# Combined commands (build + push)
# ==========================================

# Build and push everything (use only after Dockerfile changes)
release: build push
	@echo "[OK] all images built and pushed to GHCR!"

# Build and push the CPU image only (the usual local command)
release-cpu: build-cpu push-cpu
	@echo "[OK] CPU image built and pushed to GHCR!"

# Build and push the GPU image only (when ready to deploy to the server)
release-gpu: build-gpu push-gpu
	@echo "[OK] GPU image built and pushed to GHCR!"

# ==========================================
# Cleanup
# ==========================================

# Remove local images (careful: unpushed images will be lost)
clean:
	-docker rmi $(CPU_IMAGE) $(GPU_IMAGE) 2>/dev/null || true
	@echo "[OK] local images removed (if they existed)."

# ==========================================
# Code checks (in the cp2k-mace-cpu container)
# ==========================================
# Tests do not need CP2K: stubs of heavy dependencies go to test/_test_env,
# and modules are imported straight from src. The container is needed for numpy/torch/mace.
CONTAINER ?= cp2k-mace-cpu
RUN = docker exec $(CONTAINER) bash -lc

help:                ## list of targets
	@grep -E '^[a-z][a-z -]*:.*##' Makefile | sed 's/:.*##/\t/'

test test-offline:   ## the full offline suite: checks + attack_suite + ratchets
	$(RUN) 'cd /workspace && python3 test/check_project.py --no-cp2k'

test-list:           ## list test groups (for --only)
	$(RUN) 'cd /workspace && python3 test/test_zero_trust.py --list'

test-only:           ## one group: make test-only ONLY=peer,reorg
	$(RUN) 'cd /workspace && python3 test/test_zero_trust.py --only $(ONLY)'

run:                 ## run run.sh: make run ARGS="--cpu -d"
	./run.sh $(ARGS)

audit:               ## adversarial suite (SSRF, reorg, quotas, limits)
	$(RUN) 'cd /workspace && python3 test/attack_suite.py'

ratchet:             ## structural checks (architecture, docs, logs, types)
	$(RUN) 'cd /workspace && python3 test/test_architecture.py && python3 test/test_docs.py && python3 test/test_logs.py && python3 test/test_types.py && python3 test/test_locks.py'

audit-deps:          ## pip-audit over pinned dependencies (needs network)
	$(RUN) 'cd /workspace && python3 -m pip_audit \
		--requirement requirements.txt \
		--progress-spinner off --strict'

audit-deps-env:      ## full image environment audit (covers transitives)
	$(RUN) 'cd /workspace && python3 -m pip_audit --progress-spinner off'

lock-deps:           ## rebuild dependency hash locks (uv, needs network)
	# Writes as root: repository files stay root:root, restore the owner
	# (chown 1000:1000) or run the target on the host with uv.
	$(RUN) 'cd /workspace && uv pip compile requirements.txt --generate-hashes \
		--python-version 3.12 -o requirements.lock && \
		uv pip compile requirements-dev.txt --generate-hashes \
		--python-version 3.12 -o requirements-dev.lock'

publish:             ## sign the tag and push branch+tag: empty = next patch of the PROTOCOL_VERSION series
	./scripts/publish.sh $(ARGS)

# ==========================================
# Update node(s) to a new signed tag (over SSH)
# ==========================================
SERVERS ?= local
UPDATE_CONTAINER ?= cp2k-mace-cpu
# The tag series follows PROTOCOL_VERSION (v32 -> v32.0.x), the same rule as
# scripts/publish.sh: never hardcode the previous protocol series here.
PROTOCOL_VERSION_RAW := $(shell sed -n 's/^PROTOCOL_VERSION = "v\([0-9][0-9.]*\)".*/\1/p' src/dftnet/protocol/consensus.py | head -n 1)
RELEASE_SERIES ?= $(if $(findstring .,$(PROTOCOL_VERSION_RAW)),v$(PROTOCOL_VERSION_RAW),v$(PROTOCOL_VERSION_RAW).0)
UPDATE_TAG ?= $(shell git tag --list '$(RELEASE_SERIES)*' --sort=-v:refname | head -n 1)
SSH_KEY ?=

update:              ## update this node locally (no SSH); remote: make update SERVERS="root@... ..." [UPDATE_TAG=v32.0.1] [SSH_KEY=...]
	@SERVERS='$(SERVERS)' CONTAINER='$(UPDATE_CONTAINER)' UPDATE_TAG='$(UPDATE_TAG)' SSH_KEY='$(SSH_KEY)' ./scripts/update_remote.sh

lint:                ## ruff (unused names, import order, bugs)
	$(RUN) 'cd /workspace && ruff check src test'

types:               ## mypy over the dftnet package (ratchet: no more errors than baseline)
	$(RUN) 'cd /workspace && python3 test/test_types.py'
