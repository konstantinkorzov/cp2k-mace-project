#!/usr/bin/env bash
set -euo pipefail

# ==========================================
# Параметры по умолчанию
# ==========================================
MODE="cpu"               # cpu | gpu
RUN_MODE="interactive" # interactive | detached
ROLE="shell"           # shell | worker
PULL_IMAGE="true"      # true | false
PRUNE_OLD="false"      # true | false

IMAGE_CPU="ghcr.io/konstantinkorzov/cp2k-mace:latest-cpu"
IMAGE_GPU="ghcr.io/konstantinkorzov/cp2k-mace:latest-gpu"

# Порты хоста по умолчанию
HOST_PORT_8443="8443"
HOST_PORT_8000="8000"
MASTER_HOST="host.docker.internal"

# Суффикс / Имя контейнера по умолчанию
CUSTOM_NAME=""

# ==========================================
# Разбор аргументов командной строки
# ==========================================
usage() {
    echo "Usage: $0 [--cpu|--gpu] [--detach|-d] [--worker|-w] [--name|-n NAME] [--port PORT1] [--port2 PORT2] [--master-host HOST] [--no-pull] [--prune]"
    echo ""
    echo "Options:"
    echo "  --cpu               Run CPU image (default)"
    echo "  --gpu               Run GPU image (requires NVIDIA driver + nvidia-container-toolkit)"
    echo "  --detach, -d        Run container in background (detached mode)"
    echo "  --worker, -w        Automatically run worker script on start"
    echo "  --name, -n NAME     Custom suffix or full name for the container (allows running multiple instances)"
    echo "  --port PORT1        Host port mapped to container port 8443 (default: 8443)"
    echo "  --port2 PORT2       Host port mapped to container port 8000 (default: 8000)"
    echo "  --master-host HOST  Master hostname/IP for worker to connect to (default: host.docker.internal)"
    echo "  --no-pull           Skip 'docker pull' before starting container"
    echo ""
    echo "Env for --worker (read from the host env and passed to the container):"
    echo "  WORKER_WALLET, WORKER_PASSWORD   required: the worker opens an EXISTING wallet"
    echo "  WORKER_MASTERS, WORKER_CP2K_TIMEOUT, WORKER_MAX_SCF   optional"
    echo ""
    echo "Bind (env):"
    echo "  PANEL_BIND          host interface for the HTTPS panel (default: 0.0.0.0)"
    echo "                      set PANEL_BIND=127.0.0.1 to keep it local-only"
    echo "  MASTER_API_BIND     host interface for master API :8000 (default: 0.0.0.0)"
    echo "  MASTER_BIND         bind address INSIDE the container (default: 0.0.0.0);"
    echo "                      127.0.0.1 makes the master loopback-only (no encryption needed)"
    echo "  --prune             Remove dangling (<none>) images after starting container"
    echo "  -h, --help          Show this help"
    echo ""
    echo "Examples:"
    echo "  CPU interactive:  $0 --cpu"
    echo "  GPU detached:     $0 --gpu -d --prune"
    echo "  Master & Worker:  $0 --cpu -d --name inst1 --port 8443 --port2 8000"
    echo "                    $0 --gpu -d --name inst2 --port 8444 --port2 8001 --worker"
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
# Директория проекта
# ==========================================
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# ==========================================
# 1. Проверка и установка Docker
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
# 2. Настройка NVIDIA Toolkit (только для GPU)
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
# 3. Определение имени контейнера и образа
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
# 4. Обновление образа из реестра
# ==========================================
if [[ "$PULL_IMAGE" == "true" ]]; then
    echo ">>> Pulling latest image '$IMAGE_TO_RUN'..."
    docker pull "$IMAGE_TO_RUN"
else
    echo ">>> Skipping image pull (--no-pull)."
fi

# ==========================================
# 5. Запуск контейнера
# ==========================================
echo ">>> Starting container '$CONTAINER_NAME' in $MODE mode ($RUN_MODE)..."
echo ">>> Ports: ${PANEL_BIND:-0.0.0.0}:$HOST_PORT_8443 -> container:8443, ${MASTER_API_BIND:-0.0.0.0}:$HOST_PORT_8000 -> container:8000"
echo ">>> Panel: ${PANEL_BIND:-0.0.0.0} — доступна по сети (PANEL_BIND=127.0.0.1 оставит только локально)."
echo ">>> Admin password: results/webui_admin_password.txt (0600), в лог не пишется."

DOCKER_FLAGS="-i"
if [[ "$RUN_MODE" == "interactive" ]]; then
    DOCKER_FLAGS="-it"
else
    DOCKER_FLAGS="-d"
fi

# Editable install of the layered dftnet package. The image has no copy of the
# code (/workspace is mounted), so this runs on the first start of a container.
# PYTHONPATH=/workspace/src in the image is the offline fallback.
PKG_INSTALL="pip3 install -e /workspace --no-deps -q >/dev/null 2>&1 || true; "

# Формируем команду старта внутри контейнера
if [[ "$RUN_MODE" == "detached" ]]; then
    if [[ "$ROLE" == "worker" ]]; then
        CONTAINER_CMD="${PKG_INSTALL}npm install && exec python3 ./src/worker/worker.py"
    else
        CONTAINER_CMD="${PKG_INSTALL}npm install && exec sleep infinity"
    fi
else
    if [[ "$ROLE" == "worker" ]]; then
        CONTAINER_CMD="${PKG_INSTALL}npm install && python3 ./src/worker/worker.py"
    else
        CONTAINER_CMD="${PKG_INSTALL}npm install && bash"
    fi
fi

# Удаляем старый контейнер с таким же именем, если он был
if docker ps -a --format '{{.Names}}' | grep -q "^${CONTAINER_NAME}$"; then
    echo ">>> Removing existing container $CONTAINER_NAME..."
    docker rm -f "$CONTAINER_NAME" >/dev/null
fi

EXTRA_FLAGS=""
if [[ "$MODE" == "gpu" ]]; then
    EXTRA_FLAGS="--gpus all"
fi

# Worker credentials go through an env FILE (0600), not `-e`: `-e` would put the
# password into the host `ps` and `docker inspect`. The file is read when the
# container is created and removed right after.
WORKER_ENV_FILE=""
ENV_FILE_FLAG=""
if [[ "$ROLE" == "worker" ]]; then
    for var in WORKER_WALLET WORKER_PASSWORD WORKER_MASTERS \
               WORKER_CP2K_TIMEOUT WORKER_MAX_SCF; do
        if [[ -n "${!var:-}" ]]; then
            if [[ -z "$WORKER_ENV_FILE" ]]; then
                WORKER_ENV_FILE="$(mktemp)"
                chmod 600 "$WORKER_ENV_FILE"
            fi
            printf '%s=%s\n' "$var" "${!var}" >> "$WORKER_ENV_FILE"
        fi
    done
    if [[ -n "$WORKER_ENV_FILE" ]]; then
        ENV_FILE_FLAG="--env-file $WORKER_ENV_FILE"
    fi
fi

# --init: PID 1 must reap orphans. Without it PID 1 is `sleep infinity`,
# which never calls wait(), so every process orphaned by a panel restart
# stays a zombie for ever - `ps` fills with defunct node/git/python3/cp2k,
# and the panel shows a killed worker as running (a zombie cannot be
# stopped, only reaped). Takes effect when the container is recreated.
docker run --init $DOCKER_FLAGS $EXTRA_FLAGS $ENV_FILE_FLAG \
    --add-host=host.docker.internal:host-gateway \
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

if [[ -n "$WORKER_ENV_FILE" ]]; then
    rm -f "$WORKER_ENV_FILE"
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
