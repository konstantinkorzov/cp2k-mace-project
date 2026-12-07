# Базовая сборка CP2K — пин по digest, а не по плавающему тегу: тег могут
# пересобрать, и тогда у узлов сети окажутся разные бинарники (другая
# арифметика и другой формат лога). Digest меняется только вместе с версией
# протокола: см. CP2K_BUILD_EXPECTED в src/dftnet/worker/cp2k.py.
ARG CP2K_IMAGE=cp2k/cp2k:2026.2_mpich_generic_psmp@sha256:28e35f63a5253b95cc0f50e786370669185ad9f58eacacf33170cb1257216f36
FROM ${CP2K_IMAGE}

# ARG не переживает FROM — объявляем снова, чтобы подставить в ENV.
# CP2K_BUILD уезжает в header.json каждого блока: по нему видно, какой
# именно сборкой посчитан кадр.
ARG CP2K_IMAGE
ENV CP2K_BUILD=${CP2K_IMAGE}

# Устанавливаем Python и pip (без mc, чтобы не ломать кэш). Системный
# python3 остаётся только для загрузки uv; рабочий интерпретатор — отдельно,
# см. следующий слой.
RUN apt-get update && apt-get install -y \
    python3 \
    python3-pip \
    python3-venv \
    && rm -rf /var/lib/apt/lists/*

# --- Рантайм Python ---
# База CP2K 2026.2 — Ubuntu 26.04 с python3 = 3.14. Зависимости проекта к ней
# не привязаны: torch 2.5.1 (закреплён ниже) колёс на 3.14 не имеет, и сам
# интерпретатор — часть того, что даёт числа. Поэтому самостоятельный CPython
# (python-build-standalone через uv) ставится рядом, а рантайм живёт в
# /opt/venv. Системный python в 26.04 помечен PEP 668 (externally managed):
# туда ставится только uv, с --break-system-packages.
ARG PYTHON_VERSION=3.12.16
ARG UV_VERSION=0.13.12
# Ubuntu 24.04+/26.04 marks the system Python as externally managed (PEP 668):
# only uv goes there, and it needs --break-system-packages. The GPU base is
# CP2K 2025.1 (Ubuntu 22.04), whose pip predates the flag and exits on it, so
# the option is applied only when this pip knows it - one layer for both bases.
RUN if pip3 install --help 2>/dev/null | grep -q -- "--break-system-packages"; then \
        pip3 install --break-system-packages "uv==${UV_VERSION}"; \
    else \
        pip3 install "uv==${UV_VERSION}"; \
    fi
RUN --mount=type=cache,target=/root/.cache/uv \
    export UV_PYTHON_INSTALL_DIR=/opt/python \
    && uv python install "${PYTHON_VERSION}" \
    && uv venv /opt/venv --python "${PYTHON_VERSION}" --seed
ENV PATH=/opt/venv/bin:$PATH
ENV PYTHONPATH=/workspace/src

# pip/setuptools/wheel версии закреплены: apt приносит setuptools 59.6 и wheel
# 0.37 с известными CVE, а `--upgrade` без пина тихо подтянет любую новую
# версию и сломает воспроизводимость сборки.
RUN pip install --upgrade \
    "pip==26.3" \
    "setuptools==84.2.1" \
    "wheel==0.48.0"

# Устанавливаем PyTorch (тяжелый слой, кэшируется). Версия закреплена здесь, а
# не в requirements-worker.txt: колесо приходит с download.pytorch.org, и
# подмена сборки (cu121 -> cpu, другой minor) меняет арифметику, а значит и
# энергии в журнале. Меняется только вместе с версией протокола.
ARG TORCH_VERSION=2.5.1
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install "torch==${TORCH_VERSION}" \
        --index-url https://download.pytorch.org/whl/cu121

# Остальные зависимости — из пинованных файлов (см. комментарии внутри).
# COPY отдельно от кода: правка исходников не пересобирает тяжёлый слой.
COPY requirements.txt requirements-worker.txt requirements.lock /tmp/
# Runtime pins and their transitives come from a hashed lock: with
# --require-hashes pip refuses a wheel whose sha256 is not listed, so a
# swapped artifact cannot enter the image and a transitive cannot drift
# between two builds of the same commit. Worker-only packages below see
# these as already satisfied.
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --require-hashes --requirement /tmp/requirements.lock
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --requirement /tmp/requirements-worker.txt
	
# Устанавливаем Node.js (LTS 20.x) через официальный скрипт
RUN apt-get update && apt-get install -y curl ca-certificates gnupg \
    && curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
    && apt-get install -y nodejs \
    && rm -rf /var/lib/apt/lists/*

# Panel runtime (express, ejs). The repository is a bind mount, so node_modules
# cannot live in /workspace: bake the production deps next to the image and let
# require() find them through NODE_PATH. The panel then starts offline - no
# npm install at container start, no network on the server.
COPY package.json package-lock.json /opt/panel/
RUN cd /opt/panel \
    && npm ci --omit=dev --no-audit --no-fund \
    && node -e "require.resolve('express'); require.resolve('ejs')"
ENV NODE_PATH=/opt/panel/node_modules
	
# Устанавливаем Midnight Commander (и другие утилиты) в самом конце
RUN apt-get update && apt-get install -y mc git ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

# CP2K 2026 base: its entrypoint (launch) HARD-SETS PATH and login shells
# rebuild it, both dropping /opt/venv. The project runtime is that venv
# (Python 3.12 + torch + mace), so put it back for docker run (entrypoint
# wrapper) and for docker exec / bash -l (profile.d).
# Base image layouts differ:
#   2024.x - /usr/local/bin/entrypoint.sh sources the toolchain, PATH += exe/local*;
#   2026.x - /opt/cp2k/install/bin/launch sets PATH/LD_LIBRARY_PATH from spack
#            and execs its argument.
# Both rebuild PATH and drop /opt/venv, where the project runtime lives
# (Python 3.12 + torch + mace). One wrapper calls the base entrypoint of either
# layout and puts the venv back; the profile does the same for docker exec and
# login shells.
RUN printf '%s\n' \
        'export PATH=/opt/venv/bin:$PATH' \
        'for _d in /opt/cp2k/exe/local_cuda /opt/cp2k/exe/local; do' \
        '    [ -d "$_d" ] && export PATH="$_d:$PATH"' \
        'done' \
        'unset _d' \
        > /etc/profile.d/99-dftnet-venv.sh \
    && printf '%s\n' \
        '#!/bin/bash' \
        'if [ -x /opt/cp2k/install/bin/launch ]; then' \
        '    exec /opt/cp2k/install/bin/launch /usr/local/bin/dftnet-venv "$@"' \
        'fi' \
        'if [ -x /usr/local/bin/entrypoint.sh ]; then' \
        '    exec /usr/local/bin/entrypoint.sh /usr/local/bin/dftnet-venv "$@"' \
        'fi' \
        'exec /usr/local/bin/dftnet-venv "$@"' \
        > /usr/local/bin/dftnet-entry \
    && printf '%s\n' \
        '#!/bin/bash' \
        'export PATH=/opt/venv/bin:$PATH' \
        'exec "$@"' \
        > /usr/local/bin/dftnet-venv \
    && chmod +x /usr/local/bin/dftnet-entry /usr/local/bin/dftnet-venv
ENV PATH=/opt/venv/bin:/opt/cp2k/install/bin:/opt/cp2k/spack/spack/opt/spack/view/bin:/opt/cp2k/spack/venv/bin:/opt/cp2k/spack/spack/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
ENTRYPOINT ["/usr/local/bin/dftnet-entry"]

# Предобученная MACE-MP-0 (small) — универсальная модель на все элементы
# (Materials Project, ~89 элементов), 32.6 МБ. Нужна офлайн: без неё MACE при
# первом запуске лезет в интернет и падает. Путь по умолчанию —
# mace_pipeline/config.json → foundation_model.
ENV MACE_MODEL=/opt/mace-models/mace-mp-0-small.model
RUN mkdir -p /opt/mace-models \
    && curl -fsSL --retry 3 --max-time 600 -o "$MACE_MODEL" \
       "https://github.com/ACEsuit/mace-mp/releases/download/mace_mp_0/2023-12-10-mace-128-L0_energy_epoch-249.model" \
    && python3 -c "import os; print(\"MACE model:\", os.path.getsize(os.environ['MACE_MODEL']), \"bytes\")"

# Создаем рабочую директорию
WORKDIR /workspace

# Метки OCI: связывают пакет в GHCR с репозиторием GitHub.
# LABEL стоит в конце, чтобы не сбрасывать кэш тяжёлых слоёв выше.
LABEL org.opencontainers.image.source="https://github.com/konstantinkorzov/cp2k-mace-project" \
      org.opencontainers.image.title="cp2k-mace" \
      org.opencontainers.image.description="CP2K + MACE pipeline: zero-trust master-worker DFT, blockchain ledger, web panel" \
      org.opencontainers.image.licenses="MIT"