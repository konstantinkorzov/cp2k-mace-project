#!/usr/bin/env bash
set -euo pipefail

# ==========================================
# Defaults
# ==========================================
MODE="cpu"               # cpu | gpu
RUN_MODE="interactive"   # interactive | detached
ROLE="shell"             # shell | worker
PULL_IMAGE="true"        # true | false
PRUNE_OLD="false"        # true | false

IMAGE_CPU="ghcr.io/konstantinkorzov/cp2k-mace:latest-cpu"
IMAGE_GPU="ghcr.io/konstantinkorzov/cp2k-mace:latest-gpu"

# Host ports
HOST_PORT_8443="8443"
HOST_PORT_8000="8000"
MASTER_HOST="host.docker.internal"

# Optional suffix or full name for the container
CUSTOM_NAME=""

# ==========================================
# Command line
# ==========================================
usage() {
    echo "Usage: $0 [--cpu|--gpu] [--detach|-d] [--worker|-w] [--name|-n NAME] [--port PORT1] [--port2 PORT2] [--master-host HOST] [--no-pull] [--prune]"
    echo ""
    echo "Options:"
    echo "  --cpu               Run CPU image (default)"
    echo "  --gpu               Run GPU image (requires NVIDIA driver + nvidia-container-toolkit)"
    echo "  --detach, -d        Run container in background (detached mode)"
    echo "  --worker, -w        Worker node: needs WORKER_REWARD_ADDRESS (a dft1... address)"
    echo "  --name, -n NAME     Custom suffix or full name for the container (allows running multiple instances)"
    echo "  --port PORT1        Host port mapped to container port 8443 (default: 8443)"
    echo "  --port2 PORT2       Host port mapped to container port 8000 (default: 8000)"
    echo "  --master-host HOST  Master hostname/IP for worker to connect to (default: host.docker.internal)"
    echo "  --no-pull           Skip 'docker pull' before starting container"
    echo ""
    echo "Node credentials (host env -> container, via a 0600 env file):"
    echo "  MASTER_REWARD_ADDRESS            start the master, paying its block share here"
    echo "  WORKER_REWARD_ADDRESS            start a worker, paying its block reward here"
    echo "  (legacy wallets: MASTER_WALLET/MASTER_PASSWORD, WORKER_WALLET/WORKER_PASSWORD)"
    echo "  WORKER_MASTERS                   comma-separated masters (default: the master above)"
    echo "  WORKER_NAME, WORKER_RESULTS_DIR, WORKER_CP2K_TIMEOUT, WORKER_MAX_SCF   optional"
    echo "  WEBUI_ADMIN_PASSWORD            admin password when the panel database is created"
    echo ""
    echo "Without credentials the container starts the panel only: create the wallets"
    echo "there (Wallet tab), then start the master and the worker."
    echo ""
    echo "Bind (env):"
    echo "  PANEL_BIND          host interface for the HTTPS panel (default: 0.0.0.0)"
    echo "                      set PANEL_BIND=127.0.0.1 to keep it local-only"
    echo "  WEBUI_ALLOW_UPDATE  =0 disables the web update button (default: on;"
    echo "                      signed tags only)"
    echo "  ALLOWED_SIGNERS_FILE release key allowlist (default:"
    echo "                      ~/.config/cp2k/allowed_signers, else the repo's"
    echo "                      allowed_signers); mounted read-only"
    echo "  UPDATE_REQUIRE_SIGNED 1 - updates go only to a signed tag (default: 1)"
    echo "  MASTER_API_BIND     host interface for master API :8000 (default: 0.0.0.0)"
    echo "  MASTER_BIND         bind address INSIDE the container (default: 0.0.0.0);"
    echo "                      127.0.0.1 makes the master loopback-only (no encryption needed)"
    echo "  SHM_SIZE            /dev/shm size for the container (default: 512m;"
    echo "                      CP2K/MPICH shared-memory segments live there)"
    echo "  --prune             Remove dangling (<none>) images after starting container"
    echo "  -h, --help          Show this help"
    echo ""
    echo "Examples:"
    echo "  One command (node = master + local worker):"
    echo "    MASTER_REWARD_ADDRESS=dft1... WORKER_REWARD_ADDRESS=dft1... $0 --cpu -d"
    echo "  Panel only (start the roles in the browser): $0 --cpu -d"
    echo "  Worker on another server:"
    echo "    WORKER_REWARD_ADDRESS=dft1... MASTER_HOST=10.0.0.5 $0 --gpu -d --worker"
    echo "  Interactive shell: $0 --cpu"
    exit 1
}

if [[ $# -eq 0 ]]; then
    usage
fi

while [[ $# -gt 0 ]]; do
    case "$1" in
        --cpu) MODE="cpu"; shift ;;
        --gpu) MODE="gpu"; shift ;;
        --detach|-d) RUN_MODE="detached"; shift ;;
        --worker|-w) ROLE="worker"; shift ;;
        --name|-n) CUSTOM_NAME="$2"; shift 2 ;;
        --port) HOST_PORT_8443="$2"; shift 2 ;;
        --port2) HOST_PORT_8000="$2"; shift 2 ;;
        --master-host) MASTER_HOST="$2"; shift 2 ;;
        --no-pull) PULL_IMAGE="false"; shift ;;
        --prune) PRUNE_OLD="true"; shift ;;
        -h|--help) usage ;;
        *) echo "Unknown option: $1"; usage ;;
    esac
done

# ==========================================
# Project directory
# ==========================================
# A worker node never starts a master, even if the host env has the password.
if [[ "$ROLE" == "worker" ]]; then
    MASTER_PASSWORD=""
    if [[ -z "${WORKER_MASTERS:-}" ]]; then
        WORKER_MASTERS="http://$MASTER_HOST:$HOST_PORT_8000"
    fi
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# ==========================================
# 1. Docker check and install
# ==========================================
install_docker() {
    echo ">>> Docker not found. Installing manually for Ubuntu..."

    sudo apt-get update
    sudo apt-get install -y ca-certificates curl

    sudo install -m 0755 -d /etc/apt/keyrings
    sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
    sudo chmod a+r /etc/apt/keyrings/docker.asc

    echo \
      "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu \
      $(. /etc/os-release && echo "$VERSION_CODENAME") stable" | \
      sudo tee /etc/apt/sources.list.d/docker.list > /dev/null

    sudo apt-get update
    sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin

    sudo systemctl start docker
    sudo systemctl enable docker

    echo ">>> Docker installed successfully."
}

ensure_docker_group() {
    if ! id -nG "$USER" | grep -qw docker; then
        echo ">>> Adding $USER to 'docker' group..."
        sudo usermod -aG docker "$USER"
    fi
}

docker_accessible() {
    docker info &>/dev/null
}

if ! command -v docker &>/dev/null; then
    install_docker
fi

ensure_docker_group

if ! docker_accessible; then
    echo ">>> Docker daemon not accessible for current user."
    echo ">>> Trying to activate 'docker' group in current session..."
    if command -v sg &>/dev/null; then
        exec sg docker -c "\"$0\" $*"
    fi
    echo "ERROR: Please log out and log back in (or run 'newgrp docker'), then rerun this script."
    exit 1
fi

# ==========================================
# 2. NVIDIA toolkit (GPU only)
# ==========================================
install_nvidia_toolkit() {
    echo ">>> Installing NVIDIA Container Toolkit..."
    curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey | \
        sudo gpg --dearmor -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg

    curl -s -L https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list | \
        sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' | \
        sudo tee /etc/apt/sources.list.d/nvidia-container-toolkit.list > /dev/null

    sudo apt-get update
    sudo apt-get install -y nvidia-container-toolkit

    sudo nvidia-ctk runtime configure --runtime=docker
    sudo systemctl restart docker

    echo ">>> NVIDIA Container Toolkit installed."
}

setup_gpu_runtime() {
    if ! command -v nvidia-smi &>/dev/null || ! nvidia-smi &>/dev/null; then
        echo ">>> Installing nvidia-driver..."
        sudo apt-get update
        if ! sudo apt-get install -y nvidia-driver-595-server; then
            sudo apt-get install -y nvidia-driver-595
        fi
        if ! command -v nvidia-smi &>/dev/null || ! nvidia-smi &>/dev/null; then
            echo "ERROR: System reboot REQUIRED after installing NVIDIA drivers."
            exit 1
        fi
    fi

    if ! docker info 2>/dev/null | grep -qi nvidia; then
        install_nvidia_toolkit
    fi

    echo ">>> Verifying GPU access..."
    if ! docker run --rm --gpus all ubuntu:22.04 nvidia-smi &>/dev/null; then
        echo "ERROR: GPU is not accessible inside Docker."
        exit 1
    fi
}

if [[ "$MODE" == "gpu" ]]; then
    setup_gpu_runtime
fi

# ==========================================
# 3. Container and image name
# ==========================================
if [[ -n "$CUSTOM_NAME" ]]; then
    CONTAINER_NAME="cp2k-mace-${MODE}-${CUSTOM_NAME}"
else
    CONTAINER_NAME="cp2k-mace-${MODE}"
fi

IMAGE_TO_RUN="$IMAGE_CPU"
if [[ "$MODE" == "gpu" ]]; then
    IMAGE_TO_RUN="$IMAGE_GPU"
fi

# ==========================================
# 4. Pull the image
# ==========================================
if [[ "$PULL_IMAGE" == "true" ]]; then
    echo ">>> Pulling latest image '$IMAGE_TO_RUN'..."
    docker pull "$IMAGE_TO_RUN"
else
    echo ">>> Skipping image pull (--no-pull)."
fi

# ==========================================
# 5. Start the container
# ==========================================
echo ">>> Starting container '$CONTAINER_NAME' in $MODE mode ($RUN_MODE)..."
echo ">>> Ports: ${PANEL_BIND:-0.0.0.0}:$HOST_PORT_8443 -> container:8443, ${MASTER_API_BIND:-0.0.0.0}:$HOST_PORT_8000 -> container:8000"
echo ">>> Panel: ${PANEL_BIND:-0.0.0.0} - reachable on the network (PANEL_BIND=127.0.0.1 keeps it local only)."
echo ">>> Admin password: results/webui_admin_password.txt (0600), not written to the log."
if [[ -n "${MASTER_REWARD_ADDRESS:-}" ]]; then
    echo ">>> Master: reward ${MASTER_REWARD_ADDRESS} on host port $HOST_PORT_8000 (no wallet)."
elif [[ -n "${MASTER_PASSWORD:-}" ]]; then
    echo ">>> Master (legacy): wallet ${MASTER_WALLET:-master} on host port $HOST_PORT_8000."
fi
if [[ -n "${WORKER_REWARD_ADDRESS:-}" ]]; then
    echo ">>> Worker: reward ${WORKER_REWARD_ADDRESS} -> ${WORKER_MASTERS:-http://127.0.0.1:8000} (no wallet)."
elif [[ -n "${WORKER_PASSWORD:-}" ]]; then
    echo ">>> Worker (legacy): wallet ${WORKER_WALLET:-worker} -> ${WORKER_MASTERS:-http://127.0.0.1:8000}."
fi
if [[ -z "${MASTER_REWARD_ADDRESS:-}${MASTER_PASSWORD:-}${WORKER_REWARD_ADDRESS:-}${WORKER_PASSWORD:-}" ]]; then
    echo ">>> No reward address: the panel starts, the calculation is started from the browser."
fi

DOCKER_FLAGS="-i"
if [[ "$RUN_MODE" == "interactive" ]]; then
    DOCKER_FLAGS="-it"
else
    DOCKER_FLAGS="-d"
fi

# The container entry (scripts/container_start.sh) starts the panel and whatever
# roles have credentials. Panel dependencies are baked into the image
# (/opt/panel + NODE_PATH), so there is no npm install and no network at start;
# wallets are created when their name is missing.
if [[ "$RUN_MODE" == "detached" ]]; then
    CONTAINER_CMD="bash scripts/container_start.sh"
else
    CONTAINER_CMD="bash"
fi

# Remove an old container with the same name.
if docker ps -a --format '{{.Names}}' | grep -q "^${CONTAINER_NAME}$"; then
    echo ">>> Removing existing container $CONTAINER_NAME..."
    docker rm -f "$CONTAINER_NAME" >/dev/null
fi

EXTRA_FLAGS=""
if [[ "$MODE" == "gpu" ]]; then
    EXTRA_FLAGS="--gpus all"
fi

# Credentials go through an env FILE (0600), not `-e`: `-e` would put the
# password into the host `ps`. The file is read when the container is created
# and removed right after. docker inspect still shows the container env - the
# same as for any env-file; do not share the daemon with untrusted users.
NODE_ENV_FILE=""
ENV_FILE_FLAG=""
for var in MASTER_REWARD_ADDRESS WORKER_REWARD_ADDRESS \
           MASTER_WALLET MASTER_PASSWORD WORKER_WALLET WORKER_PASSWORD \
           WORKER_MASTERS WORKER_NAME WORKER_RESULTS_DIR \
           WORKER_CP2K_TIMEOUT WORKER_MAX_SCF WEBUI_ADMIN_PASSWORD \
           WEBUI_ALLOW_UPDATE; do
    if [[ -n "${!var:-}" ]]; then
        if [[ -z "$NODE_ENV_FILE" ]]; then
            NODE_ENV_FILE="$(mktemp)"
            chmod 600 "$NODE_ENV_FILE"
        fi
        printf '%s=%s\n' "$var" "${!var}" >> "$NODE_ENV_FILE"
    fi
done
if [[ -n "$NODE_ENV_FILE" ]]; then
    ENV_FILE_FLAG="--env-file $NODE_ENV_FILE"
fi

# --init: PID 1 must reap orphans. Without it PID 1 is `sleep infinity`,
# which never calls wait(), so every process orphaned by a panel restart
# stays a zombie for ever - `ps` fills with defunct node/git/python3/cp2k,
# and the panel shows a killed worker as running (a zombie cannot be
# stopped, only reaped). Takes effect when the container is recreated.
# The release trust anchor: a signed tag is applied only when its key is
# pinned in this file. Order: an explicit ALLOWED_SIGNERS_FILE, the operator's
# file in ~/.config/cp2k, else the key shipped in the repository (bootstrap: a
# fresh clone works with no extra commands). Mounted read-only.
TRUST_FILE=""
if [[ -n "${ALLOWED_SIGNERS_FILE:-}" ]]; then
    TRUST_FILE="$ALLOWED_SIGNERS_FILE"
elif [[ -f "$HOME/.config/cp2k/allowed_signers" ]]; then
    TRUST_FILE="$HOME/.config/cp2k/allowed_signers"
elif [[ -f "$SCRIPT_DIR/allowed_signers" ]]; then
    TRUST_FILE="$SCRIPT_DIR/allowed_signers"
fi
TRUST_MOUNT=()
if [[ -n "$TRUST_FILE" && -f "$TRUST_FILE" ]]; then
    TRUST_MOUNT=(-v "$TRUST_FILE:/etc/cp2k/allowed_signers:ro")
else
    echo ">>> No release trust file: signed updates will refuse."
fi

docker run --init --restart "${RESTART_POLICY:-unless-stopped}" \
    --shm-size "${SHM_SIZE:-512m}" \
    --log-opt max-size=50m --log-opt max-file=5 \
    $DOCKER_FLAGS $EXTRA_FLAGS $ENV_FILE_FLAG \
    --add-host=host.docker.internal:host-gateway \
    "${TRUST_MOUNT[@]}" \
    -e UPDATE_REQUIRE_SIGNED="${UPDATE_REQUIRE_SIGNED:-1}" \
    -e UPDATE_ALLOWED_SIGNERS=/etc/cp2k/allowed_signers \
    -e MASTER_HOST="$MASTER_HOST" \
    -e WEBUI_TLS_SAN="${WEBUI_TLS_SAN:-}" \
    -e MASTER_PORT="8000" \
    -e MASTER_BIND="${MASTER_BIND:-0.0.0.0}" \
    -p "${PANEL_BIND:-0.0.0.0}:${HOST_PORT_8443}:8443" \
    -p "${MASTER_API_BIND:-0.0.0.0}:${HOST_PORT_8000}:8000" \
    -v "$SCRIPT_DIR":/workspace \
    -w /workspace \
    --name "$CONTAINER_NAME" \
    "$IMAGE_TO_RUN" \
    bash -c "$CONTAINER_CMD"

if [[ -n "$NODE_ENV_FILE" ]]; then
    rm -f "$NODE_ENV_FILE"
fi

if [[ "$PRUNE_OLD" == "true" ]]; then
    echo ">>> Cleaning up dangling images..."
    docker image prune -f >/dev/null
fi

if [[ "$RUN_MODE" == "detached" ]]; then
    echo ""
    echo ">>> Container started in background."
    echo ">>> Logs:  docker logs -f $CONTAINER_NAME"
    echo ">>> Exec:  docker exec -it $CONTAINER_NAME bash"
    echo ">>> Stop:  docker stop $CONTAINER_NAME"
fi
