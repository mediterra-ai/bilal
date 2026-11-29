#!/usr/bin/env bash
# -------------------------------------------------------------------
# Bilal – Installer for Raspberry Pi
#
# Usage (from a fresh Pi SSH session):
#
#   # One-time preconditions on a vanilla Pi OS Lite image:
#   sudo apt update && sudo apt install -y git curl ca-certificates
#
#   # Clone the repo and run this script
#   git clone https://github.com/mediterra-ai/bilal.git ~/bilal
#   cd ~/bilal && ./scripts/install.sh
#
# Env vars:
#   TAILSCALE_AUTHKEY_FILE  Optional path to a protected one-off auth key.
#   TAILSCALE_AUTHKEY       Legacy alternative for unattended enrollment.
#   INSTALL_DIR        Where to install bilal (default: $HOME/bilal).
# -------------------------------------------------------------------

set -euo pipefail

INSTALL_DIR="${INSTALL_DIR:-${HOME}/bilal}"
REPO_OWNER="mediterra-ai"
REPO_NAME="bilal"
REPO_URL="https://github.com/${REPO_OWNER}/${REPO_NAME}.git"

log()  { echo "[bilal-install] $*"; }
warn() { echo "[bilal-install] WARNING: $*" >&2; }
err()  { echo "[bilal-install] ERROR: $*" >&2; }

# ---------------------------------------------------------------------------
# 1. Docker
# ---------------------------------------------------------------------------
if ! command -v docker &>/dev/null; then
    log "Installing Docker..."
    curl -fsSL https://get.docker.com | sh
    sudo usermod -aG docker "$USER"
    log "Docker installed. You may need to log out and back in for group changes."
fi

if ! docker compose version &>/dev/null 2>&1; then
    log "Installing Docker Compose plugin..."
    sudo apt-get update -qq
    sudo apt-get install -y -qq docker-compose-plugin
fi

# ---------------------------------------------------------------------------
# 1b. Docker log rotation (host-wide safety net)
#     Docker's default json-file driver is UNBOUNDED — a runaway container can
#     fill the SD card to 100% and silently take the unit dark (this happened:
#     a pychromecast reconnect storm grew one log to 53GB). Cap every
#     container's logs at the daemon level so the limit holds even for
#     containers that bypass the compose-level logging stanza. Idempotent: an
#     existing daemon.json is left untouched.
# ---------------------------------------------------------------------------
if [ ! -f /etc/docker/daemon.json ]; then
    log "Configuring Docker log rotation (10MB x 3 per container)..."
    sudo mkdir -p /etc/docker
    sudo tee /etc/docker/daemon.json >/dev/null <<'JSON'
{
  "log-driver": "json-file",
  "log-opts": {
    "max-size": "10m",
    "max-file": "3"
  }
}
JSON
    sudo systemctl restart docker 2>/dev/null || true
    log "Docker log rotation configured."
else
    log "/etc/docker/daemon.json already present — leaving it untouched."
fi

# Use sudo for docker commands if the current session isn't in the docker
# group yet (usermod takes effect only after re-login).
if docker ps &>/dev/null; then
    DOCKER=docker
else
    DOCKER="sudo docker"
fi

# ---------------------------------------------------------------------------
# 2. Tailscale — install and join the tailnet so the maintainer can SSH in
#    remotely without port-forwarding on the recipient's router.
# ---------------------------------------------------------------------------
if [ -n "${TAILSCALE_AUTHKEY_FILE:-}" ] || [ -n "${TAILSCALE_AUTHKEY:-}" ]; then
    if ! command -v tailscale &>/dev/null; then
        log "Installing Tailscale..."
        curl -fsSL https://tailscale.com/install.sh | sh
    fi

    if sudo tailscale status --json | grep -E '"BackendState":[[:space:]]*"Running"' >/dev/null; then
        log "Tailscale already joined — skipping up."
    else
        TAILSCALE_HOSTNAME=$(hostname)
        if [[ "$TAILSCALE_HOSTNAME" != bilal-* ]]; then
            MACHINE_ID=$(head -c 8 /etc/machine-id 2>/dev/null || true)
            TAILSCALE_HOSTNAME="bilal-${MACHINE_ID:-$TAILSCALE_HOSTNAME}"
        fi
        log "Joining Tailscale as ${TAILSCALE_HOSTNAME}..."
        if [ -n "${TAILSCALE_AUTHKEY_FILE:-}" ]; then
            sudo tailscale up --auth-key="file:$TAILSCALE_AUTHKEY_FILE" --hostname="$TAILSCALE_HOSTNAME" --ssh
        else
            sudo tailscale up --auth-key=file:/dev/stdin --hostname="$TAILSCALE_HOSTNAME" --ssh <<< "$TAILSCALE_AUTHKEY"
        fi
        log "Tailscale joined. SSH via Tailscale is enabled."
    fi
else
    log "Skipping Tailscale enrollment. Enroll separately for remote access."
fi

# ---------------------------------------------------------------------------
# 3. Clone (or update) the repo
# ---------------------------------------------------------------------------
if [ -d "$INSTALL_DIR/.git" ]; then
    log "Updating existing installation at $INSTALL_DIR..."
    cd "$INSTALL_DIR"
    git pull --ff-only
else
    log "Cloning $REPO_OWNER/$REPO_NAME into $INSTALL_DIR..."
    git clone "${REPO_URL}" "$INSTALL_DIR"
    cd "$INSTALL_DIR"
fi

# ---------------------------------------------------------------------------
# 4. Audio files — verify, don't block
# ---------------------------------------------------------------------------
# (GHCR login is no longer needed — the repo and packages are public.)
if [ -z "$(find "$INSTALL_DIR/audio" -maxdepth 1 -name '*.mp3' -print -quit 2>/dev/null)" ]; then
    warn "No .mp3 files found in $INSTALL_DIR/audio/"
    warn "  The scheduler will start but won't have anything to play."
    warn "  scp your adhans to $INSTALL_DIR/audio/ or commit them to the repo."
fi

# ---------------------------------------------------------------------------
# 5. Generate .env with a random SECRET_KEY if missing
# ---------------------------------------------------------------------------
if [ ! -f "$INSTALL_DIR/.env" ]; then
    SECRET=$(openssl rand -hex 32)
    (umask 077; printf 'SECRET_KEY=%s\n' "$SECRET" > "$INSTALL_DIR/.env")
    log "Generated .env with a fresh SECRET_KEY."
fi

# ---------------------------------------------------------------------------
# 6. Pull images from GHCR and start the stack
# ---------------------------------------------------------------------------
log "Pulling latest images from GHCR..."
cd "$INSTALL_DIR"
$DOCKER compose pull

log "Starting bilal..."
$DOCKER compose up -d

# ---------------------------------------------------------------------------
# 7. Self-update backstop — a weekly systemd timer that re-pulls and restarts
#    the stack even if Watchtower dies. Watchtower only updates images and
#    cannot deliver a compose-file change, so a broken updater would otherwise
#    freeze the unit silently. This timer is the independent recovery path.
# ---------------------------------------------------------------------------
if command -v systemctl &>/dev/null; then
    log "Installing weekly self-update timer..."
    chmod +x "${INSTALL_DIR}/scripts/self-update.sh" 2>/dev/null || true

    sudo tee /etc/systemd/system/bilal-update.service >/dev/null <<EOF
[Unit]
Description=Bilal self-update (Watchtower-independent backstop)
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=oneshot
User=${USER}
WorkingDirectory=${INSTALL_DIR}
ExecStart=${INSTALL_DIR}/scripts/self-update.sh
EOF

    sudo tee /etc/systemd/system/bilal-update.timer >/dev/null <<EOF
[Unit]
Description=Run Bilal self-update weekly

[Timer]
OnCalendar=weekly
Persistent=true
RandomizedDelaySec=1h

[Install]
WantedBy=timers.target
EOF

    sudo systemctl daemon-reload
    sudo systemctl enable --now bilal-update.timer
    log "Self-update timer enabled (weekly)."
else
    warn "systemctl not found — skipping self-update timer (no auto-recovery if Watchtower dies)."
fi

# ---------------------------------------------------------------------------
# 8. Summary
# ---------------------------------------------------------------------------
LAN_IP=$(hostname -I 2>/dev/null | awk '{print $1}')
if [ -z "$LAN_IP" ]; then
    LAN_IP=$(ip route get 1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if ($i=="src") print $(i+1)}')
fi

log ""
log "=========================================="
log "  Bilal is running!"
log "  LAN:       http://${LAN_IP:-<pi-ip>}:5000"
if command -v tailscale &>/dev/null && sudo tailscale status &>/dev/null; then
    TS_IP=$(sudo tailscale ip -4 2>/dev/null | head -n1 || true)
    TS_NAME=$(sudo tailscale status --json 2>/dev/null | grep -o '"HostName": *"[^"]*"' | head -n1 | sed 's/.*"\([^"]*\)"$/\1/' || true)
    [ -n "$TS_IP" ] && log "  Tailscale: http://${TS_IP}:5000"
    [ -n "$TS_NAME" ] && log "  MagicDNS:  http://${TS_NAME}:5000"
fi
log "=========================================="
