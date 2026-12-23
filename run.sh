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
    echo "  WORKER_NAME, WORKER_RESULTS_DIR, WORKER_CP2K_TIMEOUT   optional"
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
    echo "If Docker is missing, the script installs it automatically: Debian/Ubuntu"
    echo "(apt), Fedora/RHEL family (dnf), Arch (pacman), openSUSE (zypper)."
    echo "On WSL2 it installs the native Linux Docker Engine inside WSL, configures"
    echo "systemd autostart and adds the user to the docker group; on WSL1 it"
    echo "prints the WSL2 upgrade instructions."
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

ORIG_ARGS=("$@")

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
# Run privileged commands without requiring sudo when already root.
if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
    SUDO=""
elif command -v sudo &>/dev/null; then
    SUDO="sudo"
else
    echo "ERROR: root privileges or sudo are required to install Docker." >&2
    exit 1
fi

# Distribution detection (/etc/os-release is the standard on systemd distros).
OS_ID=""; OS_ID_LIKE=""; OS_CODENAME=""; OS_UBUNTU_CODENAME=""; OS_PRETTY=""
if [[ -r /etc/os-release ]]; then
    # shellcheck disable=SC1091
    . /etc/os-release
    OS_ID="${ID:-}"
    OS_ID_LIKE="${ID_LIKE:-}"
    OS_CODENAME="${VERSION_CODENAME:-}"
    OS_UBUNTU_CODENAME="${UBUNTU_CODENAME:-}"
    OS_PRETTY="${PRETTY_NAME:-${NAME:-Linux}}"
fi

start_docker_service() {
    if command -v systemctl &>/dev/null; then
        $SUDO systemctl enable --now docker 2>/dev/null || \
            $SUDO systemctl start docker 2>/dev/null || true
    elif command -v service &>/dev/null; then
        $SUDO service docker start 2>/dev/null || true
    fi
}

install_docker_apt() {
    local keyring="/etc/apt/keyrings/docker.asc"
    local list="/etc/apt/sources.list.d/docker.list"
    # A failed earlier attempt may have left an apt source for another
    # distribution (e.g. ubuntu on debian); apt-get update must not see it.
    if [[ -f "$list" ]] && grep -q 'download.docker.com' "$list" 2>/dev/null; then
        echo ">>> Removing a stale Docker apt source..."
        $SUDO rm -f "$list" "$keyring"
    fi

    $SUDO apt-get update
    $SUDO apt-get install -y ca-certificates curl gnupg
    $SUDO install -m 0755 -d /etc/apt/keyrings

    local repo_distro="" repo_codename=""
    case " ${OS_ID} ${OS_ID_LIKE} " in
        *" ubuntu "*|*" linuxmint "*|*" pop "*)
            repo_distro="ubuntu"
            repo_codename="${OS_UBUNTU_CODENAME:-$OS_CODENAME}"
            ;;
        *" debian "*)
            repo_distro="debian"
            repo_codename="$OS_CODENAME"
            ;;
    esac

    if [[ -n "$repo_distro" && -n "$repo_codename" ]]; then
        echo ">>> Configuring the official Docker repository ($repo_distro $repo_codename)..."
        if $SUDO curl -fsSL "https://download.docker.com/linux/$repo_distro/gpg" -o "$keyring" \
            && $SUDO chmod a+r "$keyring" \
            && echo "deb [arch=$(dpkg --print-architecture) signed-by=$keyring] https://download.docker.com/linux/$repo_distro $repo_codename stable" \
               | $SUDO tee "$list" > /dev/null \
            && $SUDO apt-get update \
            && $SUDO apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin; then
            start_docker_service
            echo ">>> Docker installed successfully."
            return 0
        fi
        echo ">>> The official Docker repository is not available for $OS_PRETTY; removing it from apt sources."
        $SUDO rm -f "$list" "$keyring"
    fi

    echo ">>> Installing the distribution Docker package (docker.io)..."
    if ! $SUDO apt-get install -y docker.io; then
        echo "ERROR: Could not install Docker automatically." >&2
        echo "Install it manually for your distribution: https://docs.docker.com/engine/install/" >&2
        return 1
    fi
    start_docker_service
    echo ">>> Docker installed successfully."
}

install_docker_dnf() {
    $SUDO dnf install -y dnf-plugins-core || true
    local repo_url="https://download.docker.com/linux/centos/docker-ce.repo"
    case " ${OS_ID} ${OS_ID_LIKE} " in
        *" fedora "*) repo_url="https://download.docker.com/linux/fedora/docker-ce.repo" ;;
    esac
    echo ">>> Configuring the official Docker repository ($repo_url)..."
    if { $SUDO dnf config-manager addrepo --from-repofile="$repo_url" 2>/dev/null || \
         $SUDO dnf config-manager --add-repo "$repo_url"; } \
        && $SUDO dnf install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin; then
        start_docker_service
        echo ">>> Docker installed successfully."
        return 0
    fi
    echo ">>> Official Docker repository failed; installing the distribution package..."
    if ! ($SUDO dnf install -y docker || $SUDO dnf install -y moby-engine); then
        echo "ERROR: Could not install Docker automatically." >&2
        echo "Install it manually for your distribution: https://docs.docker.com/engine/install/" >&2
        return 1
    fi
    start_docker_service
    echo ">>> Docker installed successfully."
}

install_docker_yum() {
    $SUDO yum install -y yum-utils || true
    if $SUDO yum-config-manager --add-repo https://download.docker.com/linux/centos/docker-ce.repo \
        && $SUDO yum install -y docker-ce docker-ce-cli containerd.io; then
        start_docker_service
        echo ">>> Docker installed successfully."
        return 0
    fi
    if ! $SUDO yum install -y docker; then
        echo "ERROR: Could not install Docker automatically." >&2
        echo "Install it manually for your distribution: https://docs.docker.com/engine/install/" >&2
        return 1
    fi
    start_docker_service
    echo ">>> Docker installed successfully."
}

install_docker_pacman() {
    $SUDO pacman -Sy --noconfirm --needed docker docker-compose || {
        echo "ERROR: Could not install Docker automatically." >&2
        return 1
    }
    start_docker_service
    echo ">>> Docker installed successfully."
}

install_docker_zypper() {
    $SUDO zypper --non-interactive refresh || true
    $SUDO zypper --non-interactive install docker docker-compose || {
        echo "ERROR: Could not install Docker automatically." >&2
        return 1
    }
    start_docker_service
    echo ">>> Docker installed successfully."
}

install_docker() {
    echo ">>> Docker is not available. Detected distribution: ${OS_PRETTY:-unknown}."
    if command -v apt-get &>/dev/null; then
        install_docker_apt
    elif command -v dnf &>/dev/null; then
        install_docker_dnf
    elif command -v yum &>/dev/null; then
        install_docker_yum
    elif command -v pacman &>/dev/null; then
        install_docker_pacman
    elif command -v zypper &>/dev/null; then
        install_docker_zypper
    else
        echo "ERROR: Unsupported package manager. Install Docker manually:" >&2
        echo "  https://docs.docker.com/engine/install/" >&2
        return 1
    fi
}

# ==========================================
# WSL (Windows) helpers
# ==========================================
# WSL1 is a syscall translation layer: it has no real Linux kernel and no
# systemd, so the native Linux Docker Engine cannot run there (only Docker
# Desktop's remote VM). WSL2 is the newer architecture with a real Linux kernel
# in a lightweight VM; systemd and Docker Engine work natively there.
is_wsl() {
    [[ -n "${WSL_DISTRO_NAME:-}" ]] && return 0
    grep -qiE '(microsoft|wsl)' /proc/version 2>/dev/null
}

wsl_version() {
    local rel
    rel="$(uname -r 2>/dev/null || true)"
    case "$rel" in
        *WSL2*|*microsoft-standard*) echo 2 ;;
        *[Mm]icrosoft*) echo 1 ;;
        *) echo 0 ;;
    esac
}

systemd_running() {
    [[ -d /run/systemd/system ]] \
        && [[ "$(cat /proc/1/comm 2>/dev/null || true)" == "systemd" ]]
}

wsl_warn_upgrade() {
    local distro="${WSL_DISTRO_NAME:-Ubuntu}"
    echo "WARNING: WSL1 detected ($(uname -r 2>/dev/null || echo unknown))."
    echo "  WSL2 is the newer generation (a real Linux kernel in a light VM) and"
    echo "  is required to run the native Linux Docker Engine inside WSL."
    echo "  WSL1 cannot run Docker Engine or systemd natively."
    echo ""
    echo "  In Windows PowerShell (as Administrator) run:"
    echo "      wsl --set-default-version 2"
    echo "      wsl --set-version $distro 2"
    echo "  If Windows asks to enable Virtual Machine Platform or reboot, accept it."
    echo "  Then reopen $distro and rerun:"
    echo "      ./run.sh --cpu -d"
    echo "  More: https://learn.microsoft.com/windows/wsl/install"
    if [[ -t 0 && -t 1 ]]; then
        read -r -p "Press Enter to exit..." _ || true
    fi
}

ensure_wsl_systemd() {
    local cfg="/etc/wsl.conf" tmp
    if grep -qE '^[[:space:]]*systemd[[:space:]]*=[[:space:]]*true' "$cfg" 2>/dev/null; then
        return 0
    fi
    tmp="$(mktemp)"
    if [[ -f "$cfg" ]]; then
        awk '
            BEGIN { inboot = 0; added = 0 }
            /^[[:space:]]*\[boot\][[:space:]]*$/ {
                inboot = 1
                print
                if (!added) { print "systemd=true"; added = 1 }
                next
            }
            /^[[:space:]]*\[/ { inboot = 0 }
            inboot && /^[[:space:]]*systemd[[:space:]]*=/ { next }
            { print }
            END {
                if (!added) {
                    if (NR > 0) print ""
                    print "[boot]"
                    print "systemd=true"
                }
            }
        ' "$cfg" > "$tmp"
    else
        printf '[boot]\nsystemd=true\n' > "$tmp"
    fi
    $SUDO install -m 0644 "$tmp" "$cfg"
    rm -f "$tmp"
    echo ">>> WSL: enabled systemd in /etc/wsl.conf ([boot] systemd=true)."
}

docker_daemon_up() {
    if command -v docker &>/dev/null && docker info &>/dev/null; then
        return 0
    fi
    # -n: never hang on a hidden sudo password prompt while probing.
    if [[ -n "${SUDO:-}" ]] && $SUDO -n docker info &>/dev/null; then
        return 0
    fi
    return 1
}

wait_for_docker_daemon() {
    local tries="${1:-45}" i
    for ((i = 0; i < tries; i++)); do
        if docker_daemon_up; then
            return 0
        fi
        sleep 1
    done
    return 1
}

enable_docker_unit() {
    if systemd_running; then
        $SUDO systemctl daemon-reload 2>/dev/null || true
        $SUDO systemctl enable --now docker 2>/dev/null || \
            $SUDO systemctl start docker 2>/dev/null || true
        return 0
    fi
    local unit="" u
    for u in /lib/systemd/system/docker.service /usr/lib/systemd/system/docker.service; do
        if [[ -f "$u" ]]; then
            unit="$u"
            break
        fi
    done
    if [[ -n "$unit" ]]; then
        $SUDO mkdir -p /etc/systemd/system/multi-user.target.wants
        $SUDO ln -sf "$unit" /etc/systemd/system/multi-user.target.wants/docker.service
        echo ">>> WSL: docker.service enabled for the next systemd boot."
    fi
}

start_wsl_dockerd_manual() {
    echo ">>> WSL: starting dockerd in the background for this session..."
    $SUDO sh -c 'nohup dockerd >/tmp/dockerd-wsl.log 2>&1 </dev/null &'
    if wait_for_docker_daemon 60; then
        return 0
    fi
    echo "ERROR: dockerd did not start in WSL. Last lines of /tmp/dockerd-wsl.log:" >&2
    $SUDO tail -n 20 /tmp/dockerd-wsl.log 2>/dev/null >&2 || true
    return 1
}

wsl_setup_docker() {
    local ver
    ver="$(wsl_version)"
    [[ "$ver" == "2" ]] || return 0
    # Docker Desktop integration or an already running native engine is fine.
    if docker_daemon_up; then
        return 0
    fi
    if ! command -v dockerd &>/dev/null; then
        echo ">>> WSL2: Docker Engine (dockerd) is missing; installing Docker for Linux inside WSL..."
        install_docker || return 1
    fi
    if systemd_running; then
        enable_docker_unit
        if wait_for_docker_daemon 45; then
            return 0
        fi
        echo ">>> WSL: systemd is running but docker.service did not start; trying dockerd directly..."
        start_wsl_dockerd_manual || return 1
        return 0
    fi
    # This WSL boot has no systemd yet. Enable it for the next boot AND start
    # dockerd now so the user's first ./run.sh completes in one go.
    ensure_wsl_systemd || true
    enable_docker_unit
    start_wsl_dockerd_manual || return 1
    echo ">>> WSL: Docker is running now. After this run, to activate systemd (and Docker autostart):"
    echo ">>>      run 'wsl --shutdown' in Windows PowerShell, reopen Ubuntu, and rerun ./run.sh."
    return 0
}

ensure_docker_group() {
    if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
        return 0
    fi
    local user="${USER:-$(id -un)}"
    if ! id -nG "$user" | grep -qw docker; then
        echo ">>> Adding $user to 'docker' group..."
        $SUDO usermod -aG docker "$user"
    fi
}

docker_accessible() {
    docker info &>/dev/null
}

WSL_VERSION=0
if is_wsl; then
    WSL_VERSION="$(wsl_version)"
fi
if [[ "$WSL_VERSION" == "1" ]]; then
    if command -v docker &>/dev/null && docker info &>/dev/null; then
        echo "WARNING: WSL1 detected - WSL2 is required for the native Linux Docker Engine."
        echo ">>> Continuing with the already reachable Docker; upgrade to WSL2 when possible."
    else
        wsl_warn_upgrade
        exit 1
    fi
fi

if ! command -v docker &>/dev/null; then
    install_docker
elif [[ "$WSL_VERSION" == "2" ]] && ! command -v dockerd &>/dev/null \
        && ! (command -v docker &>/dev/null && docker info &>/dev/null); then
    echo ">>> WSL2: found a Docker CLI without a Linux engine; installing Docker Engine inside WSL..."
    install_docker
fi

if [[ "$WSL_VERSION" == "2" ]]; then
    wsl_setup_docker
fi

ensure_docker_group

if ! docker_accessible; then
    echo ">>> Docker daemon not accessible for current user."
    echo ">>> Trying to activate 'docker' group in current session..."
    # Re-exec via `sg docker` at most once: when the daemon is down, every
    # re-exec would fail the same way and loop forever (audit 2026-12-21, A-4).
    if [[ "${DOCKER_SG_REEXEC:-0}" != "1" ]] && command -v sg &>/dev/null; then
        printf -v RE_EXEC '%q ' "$0" "${ORIG_ARGS[@]}"
        exec sg docker -c "DOCKER_SG_REEXEC=1 $RE_EXEC"
    fi
    echo "ERROR: Docker daemon is not accessible (or 'docker' group is still inactive)."
    echo "  Start the daemon and log out and back in (or run 'newgrp docker'), then rerun this script."
    exit 1
fi

# ==========================================
# 2. NVIDIA toolkit (GPU only)
# ==========================================
install_nvidia_toolkit() {
    if ! command -v apt-get &>/dev/null; then
        echo "ERROR: automatic NVIDIA Container Toolkit installation is supported on apt-based distributions only." >&2
        echo "Install nvidia-container-toolkit for $OS_PRETTY manually: https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html" >&2
        exit 1
    fi
    echo ">>> Installing NVIDIA Container Toolkit..."
    curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey | \
        $SUDO gpg --dearmor -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg

    curl -s -L https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list | \
        sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' | \
        $SUDO tee /etc/apt/sources.list.d/nvidia-container-toolkit.list > /dev/null

    $SUDO apt-get update
    $SUDO apt-get install -y nvidia-container-toolkit

    $SUDO nvidia-ctk runtime configure --runtime=docker
    if command -v systemctl &>/dev/null; then
        $SUDO systemctl restart docker
    else
        $SUDO service docker restart || true
    fi

    echo ">>> NVIDIA Container Toolkit installed."
}

setup_gpu_runtime() {
    if ! command -v nvidia-smi &>/dev/null || ! nvidia-smi &>/dev/null; then
        if ! command -v apt-get &>/dev/null; then
            echo "ERROR: NVIDIA driver not found. Install the NVIDIA driver for $OS_PRETTY manually, then rerun with --gpu." >&2
            exit 1
        fi
        echo ">>> Installing nvidia-driver..."
        $SUDO apt-get update
        if ! $SUDO apt-get install -y nvidia-driver-595-server; then
            $SUDO apt-get install -y nvidia-driver-595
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
cleanup_node_env_file() {
    if [[ -n "${NODE_ENV_FILE:-}" ]]; then
        rm -f "$NODE_ENV_FILE"
    fi
}
# Remove the 0600 credentials file on EVERY exit path (error, set -e, SIGINT),
# not only after a successful docker run.
trap cleanup_node_env_file EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
for var in MASTER_REWARD_ADDRESS WORKER_REWARD_ADDRESS \
           MASTER_WALLET MASTER_PASSWORD WORKER_WALLET WORKER_PASSWORD \
           WORKER_MASTERS WORKER_NAME WORKER_RESULTS_DIR \
           WORKER_CP2K_TIMEOUT WEBUI_ADMIN_PASSWORD \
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
