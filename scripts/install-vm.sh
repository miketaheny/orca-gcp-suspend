#!/usr/bin/env bash
# Install orca-gcp-suspend binaries, systemd timer/service, and config template on a Linux GCP VM.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

BIN_DIR="/usr/local/bin"
SYSTEMD_DIR="/etc/systemd/system"
CONFIG_DIR="/etc/orca-gcp-suspend"
STATE_DIR="/var/lib/orca-gcp-suspend"
RUN_DIR="/run/orca-gcp-suspend"
ENABLE_TIMER="true"

usage() {
  cat <<'EOF'
Usage:
  sudo scripts/install-vm.sh [options]

Options:
  --bin-dir <dir>       Destination for executables (default: /usr/local/bin)
  --config-dir <dir>    Destination for config.env (default: /etc/orca-gcp-suspend)
  --no-enable           Install systemd units without enabling/starting the timer
  -h, --help            Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --bin-dir)    BIN_DIR="$2"; shift 2 ;;
    --config-dir) CONFIG_DIR="$2"; shift 2 ;;
    --no-enable)  ENABLE_TIMER="false"; shift ;;
    -h|--help)    usage; exit 0 ;;
    *)
      echo "Error: unknown argument: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

if [[ "${EUID}" -ne 0 ]]; then
  echo "Error: scripts/install-vm.sh must be run as root (try: sudo $0)." >&2
  exit 1
fi

echo "==> Installing executables to ${BIN_DIR}..."
install -d -m 0755 "${BIN_DIR}"
install -m 0755 "${REPO_ROOT}/bin/orca-gcp-power" "${BIN_DIR}/orca-gcp-power"
install -m 0755 "${REPO_ROOT}/bin/orca-idle-watchdog" "${BIN_DIR}/orca-idle-watchdog"
install -m 0755 "${REPO_ROOT}/bin/orca-suspend-inhibit" "${BIN_DIR}/orca-suspend-inhibit"
install -m 0755 "${REPO_ROOT}/bin/orca-gcp-network-resume" "${BIN_DIR}/orca-gcp-network-resume"

echo "==> Preparing config, state, and runtime directories..."
install -d -m 0750 "${CONFIG_DIR}"
install -d -m 0750 "${STATE_DIR}"
install -d -m 0775 "${RUN_DIR}"

if [[ ! -f "${CONFIG_DIR}/config.env" ]]; then
  install -m 0600 "${REPO_ROOT}/config/server.env.example" "${CONFIG_DIR}/config.env"
  echo "Created ${CONFIG_DIR}/config.env from server.env.example (edit with your VM settings)."
else
  echo "Preserving existing ${CONFIG_DIR}/config.env."
fi

echo "==> Installing systemd services and timer to ${SYSTEMD_DIR}..."
install -m 0644 "${REPO_ROOT}/systemd/orca-idle-watchdog.service" "${SYSTEMD_DIR}/orca-idle-watchdog.service"
install -m 0644 "${REPO_ROOT}/systemd/orca-idle-watchdog.timer" "${SYSTEMD_DIR}/orca-idle-watchdog.timer"
install -m 0644 "${REPO_ROOT}/systemd/orca-gcp-network-resume.service" "${SYSTEMD_DIR}/orca-gcp-network-resume.service"

if command -v systemctl >/dev/null 2>&1; then
  systemctl daemon-reload
  if [[ "${ENABLE_TIMER}" == "true" ]]; then
    echo "==> Enabling orca-idle-watchdog.timer and orca-gcp-network-resume.service..."
    systemctl enable --now orca-idle-watchdog.timer
    systemctl enable orca-gcp-network-resume.service
  fi
else
  echo "Warning: systemctl not found; skipped daemon-reload and unit enable."
fi

cat <<EOF

Installation complete!

Next steps:
  1. Copy your least-privilege service account key to:
       ${CONFIG_DIR}/sa-key.json
     and lock permissions:
       sudo chmod 600 ${CONFIG_DIR}/sa-key.json
  2. Edit ${CONFIG_DIR}/config.env with your GCP_PROJECT, GCP_ZONE, GCP_INSTANCE,
     TAILSCALE_IP, and ORCA_USER. (Tip: start with DRY_RUN=true to observe ticks safely.)
  3. Verify watchdog signals without mutating state:
       sudo orca-idle-watchdog --status
  4. Check timer logs:
       journalctl -u orca-idle-watchdog.service -f
EOF
