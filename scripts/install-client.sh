#!/usr/bin/env bash
# Install orca-gcp-power and optional convenience wrappers on a Mac or Linux client.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

BIN_DIR="${HOME}/.local/bin"
CONFIG_DIR="${HOME}/.config/orca-gcp-suspend"
INSTALL_WRAPPERS="true"

usage() {
  cat <<'EOF'
Usage:
  scripts/install-client.sh [options]

Options:
  --bin-dir <dir>       Destination for executables (default: ~/.local/bin)
  --config-dir <dir>    Destination for config.env (default: ~/.config/orca-gcp-suspend)
  --no-wrappers         Skip creating orca-vm-wake / orca-vm-suspend / orca-vm-status
  -h, --help            Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --bin-dir)     BIN_DIR="$2"; shift 2 ;;
    --config-dir)  CONFIG_DIR="$2"; shift 2 ;;
    --no-wrappers) INSTALL_WRAPPERS="false"; shift ;;
    -h|--help)     usage; exit 0 ;;
    *)
      echo "Error: unknown argument: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

echo "==> Installing orca-gcp-power to ${BIN_DIR}..."
mkdir -p "${BIN_DIR}"
install -m 0755 "${REPO_ROOT}/bin/orca-gcp-power" "${BIN_DIR}/orca-gcp-power"

if [[ "${INSTALL_WRAPPERS}" == "true" ]]; then
  echo "==> Creating convenience wrappers (orca-vm-wake, orca-vm-suspend, orca-vm-status)..."
  cat > "${BIN_DIR}/orca-vm-wake" <<EOF
#!/usr/bin/env bash
exec "${BIN_DIR}/orca-gcp-power" wake --wait-orca "\$@"
EOF
  cat > "${BIN_DIR}/orca-vm-suspend" <<EOF
#!/usr/bin/env bash
exec "${BIN_DIR}/orca-gcp-power" suspend --wait "\$@"
EOF
  cat > "${BIN_DIR}/orca-vm-status" <<EOF
#!/usr/bin/env bash
exec "${BIN_DIR}/orca-gcp-power" status "\$@"
EOF
  chmod 0755 "${BIN_DIR}/orca-vm-wake" "${BIN_DIR}/orca-vm-suspend" "${BIN_DIR}/orca-vm-status"
fi

echo "==> Preparing client config directory ${CONFIG_DIR}..."
mkdir -p "${CONFIG_DIR}"
chmod 0700 "${CONFIG_DIR}"
if [[ ! -f "${CONFIG_DIR}/config.env" ]]; then
  install -m 0600 "${REPO_ROOT}/config/client.env.example" "${CONFIG_DIR}/config.env"
  echo "Created ${CONFIG_DIR}/config.env from client.env.example."
else
  echo "Preserving existing ${CONFIG_DIR}/config.env."
fi

case ":${PATH}:" in
  *":${BIN_DIR}:"*) ;;
  *)
    echo ""
    echo "Note: ${BIN_DIR} is not currently in your PATH. Add this to your shell rc:"
    echo "  export PATH=\"${BIN_DIR}:\$PATH\""
    ;;
esac

cat <<EOF

Client installation complete!

Next steps:
  1. Place your service account key at ${CONFIG_DIR}/sa-key.json (chmod 600)
     and update ${CONFIG_DIR}/config.env with your GCP_PROJECT, GCP_ZONE,
     GCP_INSTANCE, and TAILSCALE_IP.
  2. Test VM status:
       ${BIN_DIR}/orca-gcp-power status
  3. Add an auto-waking SSH entry to ~/.ssh/config:

Host dev-vm
  HostName 100.64.0.10
  User devuser
  ProxyCommand ${BIN_DIR}/orca-gcp-power ssh-proxy %h %p
  ServerAliveInterval 30
  ServerAliveCountMax 3
EOF
