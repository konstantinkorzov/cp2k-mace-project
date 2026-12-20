CACHE_DIR_CPU = .buildx-cache-cpu
CACHE_DIR_GPU = .buildx-cache-gpu

# Имя вашего логина на GitHub
GITHUB_USER = konstantinkorzov
# Имя образа (можно любое, например cp2k-mace)
IMAGE_NAME = cp2k-mace
# Реестр
REGISTRY = ghcr.io

# Версия (можно менять вручную или брать из git)
TAG ?= latest

# Пути к образам
CPU_IMAGE = $(REGISTRY)/$(GITHUB_USER)/$(IMAGE_NAME):$(TAG)-cpu
GPU_IMAGE = $(REGISTRY)/$(GITHUB_USER)/$(IMAGE_NAME):$(TAG)-gpu

.PHONY: build build-cpu build-gpu push push-cpu push-gpu release release-cpu release-gpu clean
.PHONY: test test-offline test-list test-only audit audit-deps audit-deps-env lint types ratchet publish update

# ==========================================
# Сборка (локально)
# ==========================================

# Сборка обоих образов (используйте, только если меняли Dockerfile)
build: build-cpu build-gpu

# Сборка только CPU-версии (для локальной проверки)
build-cpu:
	docker buildx build \
		--build-arg CP2K_IMAGE=cp2k/cp2k:2026.2_mpich_generic_psmp@sha256:28e35f63a5253b95cc0f50e786370669185ad9f58eacacf33170cb1257216f36 \
		--load \
		--cache-to type=local,dest=$(CACHE_DIR_CPU),mode=max \
		--cache-from type=local,src=$(CACHE_DIR_CPU) \
		-t $(CPU_IMAGE) .

# Сборка только GPU-версии (для сервера)
build-gpu:
	docker buildx build \
		--build-arg CP2K_IMAGE=cp2k/cp2k:2025.1_mpich_generic_cuda_P100_psmp@sha256:e2912cc9500a42a08b3e057e383182b96f395b7477c8eb55e93db6e29cb1c2ae \
		--load \
		--cache-to type=local,dest=$(CACHE_DIR_GPU),mode=max \
		--cache-from type=local,src=$(CACHE_DIR_GPU) \
		-t $(GPU_IMAGE) .
# ==========================================
# Отправка в GHCR
# ==========================================

# Отправка обоих образов
push: push-cpu push-gpu

# Отправка только CPU-версии
push-cpu:
	docker push $(CPU_IMAGE)

# Отправка только GPU-версии
push-gpu:
	docker push $(GPU_IMAGE)

# ==========================================
# Комбинированные команды (сборка + отправка)
# ==========================================

# Собрать и отправить всё (используйте, только если меняли Dockerfile)
release: build push
	@echo "✅ Все образы собраны и отправлены в GHCR!"

# Собрать и отправить только CPU (самая частая команда для локальной работы)
release-cpu: build-cpu push-cpu
	@echo "✅ CPU-образ собран и отправлен в GHCR!"

# Собрать и отправить только GPU (когда готовы к деплою на сервер)
release-gpu: build-gpu push-gpu
	@echo "✅ GPU-образ собран и отправлен в GHCR!"

# ==========================================
# Очистка
# ==========================================

# Удалить локальные образы (осторожно: если не отправили в GHCR, они пропадут)
clean:
	-docker rmi $(CPU_IMAGE) $(GPU_IMAGE) 2>/dev/null || true
	@echo "🧹 Локальные образы удалены (если существовали)."

# ==========================================
# Проверки кода (в контейнере cp2k-mace-cpu)
# ==========================================
# Тесты не требуют CP2K: стабы тяжёлых зависимостей кладутся в test/_test_env,
# а модули импортируются прямо из src. Контейнер нужен из-за numpy/torch/mace.
CONTAINER ?= cp2k-mace-cpu
RUN = docker exec $(CONTAINER) bash -lc

help:                ## список целей
	@grep -E '^[a-z][a-z -]*:.*##' Makefile | sed 's/:.*##/\t/'

test test-offline:   ## весь офлайн-набор: проверки + attack_suite + ratchets
	$(RUN) 'cd /workspace && python3 test/check_project.py --no-cp2k'

test-list:           ## какие группы тестов есть (для --only)
	$(RUN) 'cd /workspace && python3 test/test_zero_trust.py --list'

test-only:           ## одна группа: make test-only ONLY=peer,reorg
	$(RUN) 'cd /workspace && python3 test/test_zero_trust.py --only $(ONLY)'

run:                 ## запустить run.sh: make run ARGS="--cpu -d"
	./run.sh $(ARGS)

audit:               ## состязательный набор (SSRF, реорг, квоты, лимиты)
	$(RUN) 'cd /workspace && python3 test/attack_suite.py'

ratchet:             ## структурные проверки (архитектура, документация, логи, типы)
	$(RUN) 'cd /workspace && python3 test/test_architecture.py && python3 test/test_docs.py && python3 test/test_logs.py && python3 test/test_types.py && python3 test/test_locks.py'

audit-deps:          ## pip-audit по закреплённым зависимостям (нужна сеть)
	$(RUN) 'cd /workspace && python3 -m pip_audit \
		--requirement requirements.txt \
		--progress-spinner off --strict'

audit-deps-env:      ## полный аудит окружения образа (закрывает транзитивы)
	$(RUN) 'cd /workspace && python3 -m pip_audit --progress-spinner off'

lock-deps:           ## пересобрать хэш-локи зависимостей (uv, нужна сеть)
	# Пишет от root: файлы в репозитории останутся root:root, верните владельца
	# (chown 1000:1000) или запускайте цель на хосте с uv.
	$(RUN) 'cd /workspace && uv pip compile requirements.txt --generate-hashes \
		--python-version 3.12 -o requirements.lock && \
		uv pip compile requirements-dev.txt --generate-hashes \
		--python-version 3.12 -o requirements-dev.lock'

publish:             ## подписать тег и запушить ветку+тег: пусто = следующий патч серии из PROTOCOL_VERSION
	./scripts/publish.sh $(ARGS)

# ==========================================
# Обновление узла(ов) на новый подписанный тег (по SSH)
# ==========================================
SERVERS ?= local
UPDATE_CONTAINER ?= cp2k-mace-cpu
# The tag series follows PROTOCOL_VERSION (v32 -> v32.0.x), the same rule as
# scripts/publish.sh: never hardcode the previous protocol series here.
PROTOCOL_VERSION_RAW := $(shell sed -n 's/^PROTOCOL_VERSION = "v\([0-9][0-9.]*\)".*/\1/p' src/dftnet/protocol/consensus.py | head -n 1)
RELEASE_SERIES ?= $(if $(findstring .,$(PROTOCOL_VERSION_RAW)),v$(PROTOCOL_VERSION_RAW),v$(PROTOCOL_VERSION_RAW).0)
UPDATE_TAG ?= $(shell git tag --list '$(RELEASE_SERIES)*' --sort=-v:refname | head -n 1)
SSH_KEY ?=

update:              ## обновить этот узел локально (без SSH); удалённо: make update SERVERS="root@... ..." [UPDATE_TAG=v32.0.1] [SSH_KEY=...]
	@SERVERS='$(SERVERS)' CONTAINER='$(UPDATE_CONTAINER)' UPDATE_TAG='$(UPDATE_TAG)' SSH_KEY='$(SSH_KEY)' ./scripts/update_remote.sh

lint:                ## ruff (неиспользуемые имена, порядок импортов, баги)
	$(RUN) 'cd /workspace && ruff check src test'

types:               ## mypy по пакету dftnet (ratchet: ошибок не больше baseline)
	$(RUN) 'cd /workspace && python3 test/test_types.py'
