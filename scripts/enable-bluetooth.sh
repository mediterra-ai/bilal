#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."
repo=$PWD
uid=$(id -u)
gid=$(id -g)
socket_dir="$repo/.bilal-bluetooth"
if [[ "$uid" == 0 ]]; then
    printf 'Run this from the Bilal installation account.\n' >&2
    exit 1
fi
source /etc/os-release
if [[ "${VERSION_CODENAME:-}" != trixie ]]; then
    printf 'Bilal Bluetooth setup requires Raspberry Pi OS Trixie.\n' >&2
    exit 1
fi
if [[ -e docker-compose.override.yml ]] &&
    ! grep -qx '# Managed by Bilal Bluetooth setup' docker-compose.override.yml; then
    printf 'Merge the Bluetooth wiring into the existing Compose override first.\n' >&2
    exit 1
fi

missing=()
for package in bluez pipewire-pulse wireplumber libspa-0.2-bluetooth pulseaudio-utils; do
    if [[ "$(dpkg-query -W -f='${db:Status-Status}' "$package" 2>/dev/null || true)" != installed ]]; then
        missing+=("$package")
    fi
done
if ! command -v mpg123 >/dev/null && ! command -v ffmpeg >/dev/null; then
    missing+=(mpg123)
fi
if (( ${#missing[@]} )); then
    sudo apt-get update
    sudo apt-get install -y --no-install-recommends "${missing[@]}"
fi
sudo systemctl enable --now bluetooth.service
sudo loginctl enable-linger "$USER"

export XDG_RUNTIME_DIR="/run/user/$uid"
export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
conf="$HOME/.config/wireplumber/wireplumber.conf.d"
units="$HOME/.config/systemd/user"
mkdir -p "$conf" "$units"
install -d -m 0750 "$socket_dir"
cat > "$conf/50-bilal-bluetooth.conf" <<'CONF'
wireplumber.profiles = {
  main = {
    monitor.bluez.seat-monitoring = disabled
  }
}
CONF

cat > "$units/bilal-bluetooth.service" <<UNIT
[Unit]
Description=Bilal Bluetooth speaker service
Wants=pipewire-pulse.service wireplumber.service
After=pipewire-pulse.service wireplumber.service

[Service]
ExecStart=/usr/bin/python3 "$repo/scripts/bluetooth-bridge.py" "$socket_dir/bridge.sock" "$repo/audio"
Restart=on-failure
NoNewPrivileges=yes
Environment=LC_ALL=C

[Install]
WantedBy=default.target
UNIT
systemctl --user daemon-reload
systemctl --user enable --now pipewire-pulse.socket wireplumber.service
systemctl --user restart wireplumber.service
systemctl --user enable --now bilal-bluetooth.service
systemctl --user restart bilal-bluetooth.service
for _ in 1 2 3 4 5; do
    [[ -S "$socket_dir/bridge.sock" ]] && break
    sleep 1
done
test -S "$socket_dir/bridge.sock"

cat > docker-compose.override.yml <<YAML
# Managed by Bilal Bluetooth setup
services:
  web:
    group_add: ["$gid"]
    volumes:
      - $socket_dir:/run/bilal-bluetooth:ro
  scheduler:
    group_add: ["$gid"]
    volumes:
      - $socket_dir:/run/bilal-bluetooth:ro
YAML
docker compose config --format json | python3 -c '
import json
import sys
services = json.load(sys.stdin)["services"]
for service in ("web", "scheduler"):
    assert any(mount["target"] == "/run/bilal-bluetooth" for mount in services[service]["volumes"])
'
docker compose up -d
