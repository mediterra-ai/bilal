# Bilal – Home Adhan System

Bilal runs on a Raspberry Pi and plays the call to prayer on Google Nest and Google Home speakers.

> Follow the [deployment runbook](./docs/DEPLOYMENT-RUNBOOK.md) to set up a Pi for someone else.

## Features

- **Automatic prayer time calculation** using the `adhan` library with 13+ calculation methods
- **Chromecast/Google Nest discovery** via mDNS – plays `.mp3` files from local storage
- **Per-speaker Adhan and Iqamah schedules**, with optional Ezan duası and prayer window reminders
- **Playback log** per speaker (7-day retention, auto-pruned)
- **IP-based auto-location** on first boot (ipapi / ipinfo fallback)
- **Password-protected dashboard** with seven languages and a mobile layout
- **Dockerized** with multi-arch CI/CD (ARM64 for Pi, AMD64 for dev)
- **Auto-updates** via Watchtower pulling from GitHub Container Registry (GHCR)
- **Security hardened** – non-root containers, SSH lockdown, UFW firewall

## Bluetooth speaker

On a Raspberry Pi OS Trixie installation, run `./scripts/enable-bluetooth.sh`
from the Bilal installation account. Open the dashboard's Speakers tab, put
an existing Classic Bluetooth speaker in pairing mode, and choose **Scan**.
Select the speaker, choose **Pair & connect**, and use **Test** to check audio.
Enable scheduled playback after confirming the test. Bilal stores one
Bluetooth speaker and reconnects to it when an adhan is due.

## Architecture

```
┌────────────────────────────────────────────────────┐
│  Raspberry Pi 4                                    │
│                                                    │
│  ┌──────────────┐  ┌────────────────┐              │
│  │  bilal-web   │  │ bilal-scheduler│              │
│  │  (Flask/     │  │ (APScheduler + │              │
│  │   Gunicorn)  │  │  pychromecast) │              │
│  │  :5000       │  │  host network  │              │
│  └──────┬───────┘  └───────┬────────┘              │
│         │   Shared /data volume    │               │
│         └──────────┬───────────────┘               │
│                    │                               │
│  ┌─────────────────┴──────────────────┐            │
│  │         Watchtower                 │            │
│  │      (auto-pull from GHCR)         │            │
│  └────────────────────────────────────┘            │
└────────────────────────────────────────────────────┘
         │                        │
         ┌────────────┐
         │  Google    │
         │  Nest/Home │
         └────────────┘
```

## Quick Start

### Prerequisites

- Raspberry Pi 4, Pi Zero 2W, or Pi 3B+ with Raspberry Pi OS Lite (64-bit)
- Docker and Docker Compose installed
- Adhan `.mp3` files placed in the `audio/` directory

### Installation

From a fresh Pi SSH session:

```bash
# Preconditions: git + curl + ca-certificates
sudo apt update && sudo apt install -y git curl ca-certificates

# Clone and install
git clone https://github.com/mediterra-ai/bilal.git ~/bilal
cd ~/bilal && ./scripts/install.sh
```

The installer will:

1. Install Docker + Compose plugin
2. Optionally join a tailnet from a protected auth-key file
3. Clone the repo to `~/bilal`
4. Generate a `.env` with a random `SECRET_KEY`
5. `docker compose pull && docker compose up -d`

If you've already cloned the repo, just run the installer directly:

```bash
cd ~/bilal
./scripts/install.sh
```

### Access the Dashboard

Open `http://<pi-ip-address>:5000` in your browser. On first visit, you'll be asked to create a password.

## Gifting a Pi

Use the [gift setup runbook](docs/DEPLOYMENT-RUNBOOK.md). Set up the Pi on a trusted 2.4 GHz network, create a unique dashboard password, and save the recipient's Wi-Fi profile before handoff. For remote support, enroll the device with a one-off tagged Tailscale key and verify that its tailnet access is limited to the intended maintenance connections.

## Minaret enclosure

The [print and assembly guide](hardware/minaret/Print-and-assembly.pdf) covers the Raspberry Pi Zero 2 W enclosure. The [print kit](hardware/minaret/Bilal-print-kit.zip) includes the 3MF project and individual STL files.

## Configuration

### Dashboard Features

| Feature | Description |
|---------|-------------|
| **Prayer Times** | Shows today's 5 prayer times with the selected calculation method |
| **Skip Prayers** | Toggle individual prayers on/off |
| **Calculation Method** | Choose from ISNA, MWL, Egyptian, UmmAlQura, and more |
| **Audio Selection** | Pick different `.mp3` files for regular and Fajr adhans |
| **Volume Control** | Adjust playback volume (0-100%) |
| **Speaker Discovery** | Scan network for Google Nest/Home devices |
| **Test on Speaker** | Play a test adhan on any discovered speaker |
| **Preview** | Listen to the adhan in your browser |
| **Playback Log** | Per-speaker success/failure history (7 days, auto-pruned) |

### Captive Portal (First Boot WiFi Setup)

If the Pi can't connect to any known WiFi network:

1. It creates a hotspot called **Bilal-Setup** (password: `bilal1234`)
2. Connect your phone to this hotspot
3. Open `http://192.168.4.1:5000` to configure WiFi credentials

```bash
# Manual hotspot control
./scripts/captive-portal.sh auto      # Auto-detect or start hotspot
./scripts/captive-portal.sh hotspot   # Force start hotspot
./scripts/captive-portal.sh stop      # Stop hotspot
```

## GitHub Actions CI/CD Setup

The included workflow (`.github/workflows/build-push.yml`) builds multi-arch images and pushes them to the GitHub Container Registry (GHCR). No external secrets are required — the workflow authenticates with the built-in `GITHUB_TOKEN`.

### How It Works

1. Merge a reviewed change into `main` to publish `:latest`, or create a version tag for a versioned image.
2. Tests run; on success, GitHub Actions builds `linux/amd64` + `linux/arm64` images
3. Images are pushed to `ghcr.io/mediterra-ai/bilal-web` and `ghcr.io/mediterra-ai/bilal-scheduler`
4. Watchtower checks the running image references hourly. The weekly systemd updater also refreshes the repository and applies Compose changes.

## Security Hardening

Run the hardening script on your Pi:

```bash
sudo ./scripts/harden.sh
```

This will:
- Lock the default `pi` user password
- Disable SSH password authentication (use SSH keys instead)
- Install automatic security updates
- Configure UFW firewall (allow ports 22 and 5000 only)

## Project Structure

```
bilal/
├── audio/                  # Place .mp3 adhan files here
├── scheduler/
│   ├── main.py             # Scheduler entry point
│   ├── adhan_scheduler.py  # Prayer time computation & job scheduling
│   ├── config.py           # Shared configuration (JSON on disk)
│   ├── discovery.py        # Chromecast mDNS discovery & playback
│   ├── geolocation.py      # IP-based location detection
│   ├── playback_log.py     # Per-speaker playback log (JSONL + retention)
│   └── requirements.txt
├── web/
│   ├── app.py              # Flask web dashboard
│   ├── templates/
│   │   ├── dashboard.html  # Main dashboard UI
│   │   └── login.html      # Authentication page
│   └── requirements.txt
├── scripts/
│   ├── captive-portal.sh   # WiFi hotspot setup
│   ├── harden.sh           # Pi security hardening
│   └── install.sh          # One-line installer
├── .github/workflows/
│   └── build-push.yml      # Multi-arch CI/CD pipeline
├── docker-compose.yml      # Service orchestration
├── Dockerfile              # Multi-stage build (web + scheduler)
└── .env.example            # Environment template
```

## License

[PolyForm Noncommercial 1.0.0](./LICENSE) — free for personal and non-commercial use. Commercial use requires written permission from the author.
