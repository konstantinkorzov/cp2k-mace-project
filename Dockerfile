# Base CP2K build - pinned by digest, not by a floating tag: a tag can be
# rebuilt and then the network nodes would get different binaries (different
# arithmetic and a different log format). The digest changes only with the
# protocol version: see CP2K_BUILD_EXPECTED in src/dftnet/worker/cp2k.py.
ARG CP2K_IMAGE=cp2k/cp2k:2026.2_mpich_generic_psmp@sha256:28e35f63a5253b95cc0f50e786370669185ad9f58eacacf33170cb1257216f36
FROM ${CP2K_IMAGE}

# ARG does not survive FROM - declare it again to put it into ENV.
# CP2K_BUILD goes into header.json of every block: it shows which exact
# build produced the frame.
ARG CP2K_IMAGE
ENV CP2K_BUILD=${CP2K_IMAGE}

# Install Python and pip (without mc to keep the layer cache). The system
# python3 is used only to install uv; the runtime interpreter is separate,
# see the next layer.
RUN apt-get update && apt-get install -y \
    python3 \
    python3-pip \
    python3-venv \
    && rm -rf /var/lib/apt/lists/*

# --- Python runtime ---
# The CP2K 2026.2 base is Ubuntu 26.04 with python3 = 3.14. The project
# dependencies are not tied to it: torch 2.5.1 (pinned below) has no wheels
# for 3.14, and the interpreter itself is part of what produces the numbers.
# So a standalone CPython (python-build-standalone via uv) is installed next
# to it, and the runtime lives in /opt/venv. The system python on 26.04 is
# marked PEP 668 (externally managed): only uv goes there, with
# --break-system-packages.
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

# pip/setuptools/wheel versions are pinned: apt brings setuptools 59.6 and
# wheel 0.37 with known CVEs, and `--upgrade` without a pin would quietly pull
# any new version and break build reproducibility.
RUN pip install --upgrade \
    "pip==26.3" \
    "setuptools==84.2.1" \
    "wheel==0.48.0"

# Install PyTorch (heavy layer, cached). The version is pinned here, not in
# requirements-worker.txt: the wheel comes from download.pytorch.org, and a
# swapped build (cu121 -> cpu, another minor) changes the arithmetic and thus
# the energies in the log. It changes only with the protocol version.
ARG TORCH_VERSION=2.5.1
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install "torch==${TORCH_VERSION}" \
        --index-url https://download.pytorch.org/whl/cu121

# Other dependencies come from the pinned files (see comments inside).
# COPY is separate from the code: editing sources does not rebuild the heavy
# layer.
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
	
# Install Node.js (LTS 20.x) via the official script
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
	
# Install Midnight Commander (and other utilities) at the very end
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

# Pretrained MACE-MP-0 (small) - a universal model for all elements
# (Materials Project, ~89 elements), 32.6 MB. Needed offline: without it MACE
# tries the network on first use and fails. The default path is
# mace_pipeline/config.json -> foundation_model.
ENV MACE_MODEL=/opt/mace-models/mace-mp-0-small.model
RUN mkdir -p /opt/mace-models \
    && curl -fsSL --retry 3 --max-time 600 -o "$MACE_MODEL" \
       "https://github.com/ACEsuit/mace-mp/releases/download/mace_mp_0/2023-12-10-mace-128-L0_energy_epoch-249.model" \
    && python3 -c "import os; print(\"MACE model:\", os.path.getsize(os.environ['MACE_MODEL']), \"bytes\")"

# Create the working directory
WORKDIR /workspace

# OCI labels: link the GHCR package with the GitHub repository.
# LABEL goes at the end so it does not invalidate the cache of the heavy
# layers above.
LABEL org.opencontainers.image.source="https://github.com/konstantinkorzov/cp2k-mace-project" \
      org.opencontainers.image.title="cp2k-mace" \
      org.opencontainers.image.description="CP2K + MACE pipeline: zero-trust master-worker DFT, blockchain ledger, web panel" \
      org.opencontainers.image.licenses="MIT"