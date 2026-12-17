#!/usr/bin/env bash
# Provision a least-privilege GCP IAM custom role, service account, per-VM
# conditional IAM binding, and chmod 600 JSON key for orca-gcp-suspend.

set -euo pipefail

PROJECT=""
ZONE=""
INSTANCE=""
SA_NAME="orca-vm-power"
ROLE_ID="orcaVmPowerControl"
KEY_OUT="./sa-key.json"
DRY_RUN="false"

PERMISSIONS="compute.instances.get,compute.instances.suspend,compute.instances.resume,compute.instances.start,compute.instances.stop,compute.zoneOperations.get"

usage() {
  cat <<'EOF'
Usage:
  scripts/setup-gcp-iam.sh --project <PROJECT> --zone <ZONE> --instance <INSTANCE> [options]

Required:
  --project <id>        GCP project ID (e.g. my-gcp-project)
  --zone <zone>         GCP zone (e.g. us-central1-a)
  --instance <name>     Compute Engine VM instance name (e.g. dev-vm)

Options:
  --sa-name <name>      Service account name (default: orca-vm-power)
  --role-id <id>        Custom IAM role ID (default: orcaVmPowerControl)
  --key-out <path>      Output path for JSON key (default: ./sa-key.json)
  --dry-run             Print gcloud commands without executing them
  -h, --help            Show this help message
EOF
}

run_cmd() {
  if [[ "${DRY_RUN}" == "true" ]]; then
    printf '[dry-run] '
    printf '%q ' "$@"
    printf '\n'
  else
    "$@"
  fi
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --project)  PROJECT="$2"; shift 2 ;;
    --zone)     ZONE="$2"; shift 2 ;;
    --instance) INSTANCE="$2"; shift 2 ;;
    --sa-name)  SA_NAME="$2"; shift 2 ;;
    --role-id)  ROLE_ID="$2"; shift 2 ;;
    --key-out)  KEY_OUT="$2"; shift 2 ;;
    --dry-run)  DRY_RUN="true"; shift ;;
    -h|--help)  usage; exit 0 ;;
    *)
      echo "Error: unknown argument: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

if [[ -z "${PROJECT}" || -z "${ZONE}" || -z "${INSTANCE}" ]]; then
  echo "Error: --project, --zone, and --instance are required." >&2
  usage >&2
  exit 1
fi

if [[ "${DRY_RUN}" != "true" ]] && ! command -v gcloud >/dev/null 2>&1; then
  echo "Error: gcloud CLI not found in PATH." >&2
  exit 1
fi

SA_EMAIL="${SA_NAME}@${PROJECT}.iam.gserviceaccount.com"
ROLE_NAME="projects/${PROJECT}/roles/${ROLE_ID}"
CONDITION_EXPR="resource.name == \"projects/${PROJECT}/zones/${ZONE}/instances/${INSTANCE}\" || resource.name.startsWith(\"projects/${PROJECT}/zones/${ZONE}/operations/\")"
CONDITION_TITLE="orca-gcp-suspend-${INSTANCE}"
CONDITION_DESC="Restrict VM power control strictly to ${ZONE}/${INSTANCE} and its zone operations"

echo "==> Step 1/4: Creating or updating custom IAM role '${ROLE_ID}' in project '${PROJECT}'..."
if [[ "${DRY_RUN}" != "true" ]] && gcloud iam roles describe "${ROLE_ID}" --project="${PROJECT}" >/dev/null 2>&1; then
  run_cmd gcloud iam roles update "${ROLE_ID}" \
    --project="${PROJECT}" \
    --title="Orca VM Power Control" \
    --description="Minimal permissions for orca-gcp-suspend (get, suspend, resume, start, stop, zoneOperations.get)" \
    --permissions="${PERMISSIONS}" \
    --stage="GA"
else
  run_cmd gcloud iam roles create "${ROLE_ID}" \
    --project="${PROJECT}" \
    --title="Orca VM Power Control" \
    --description="Minimal permissions for orca-gcp-suspend (get, suspend, resume, start, stop, zoneOperations.get)" \
    --permissions="${PERMISSIONS}" \
    --stage="GA"
fi

echo "==> Step 2/4: Creating service account '${SA_EMAIL}' (if absent)..."
if [[ "${DRY_RUN}" != "true" ]] && gcloud iam service-accounts describe "${SA_EMAIL}" --project="${PROJECT}" >/dev/null 2>&1; then
  echo "Service account ${SA_EMAIL} already exists; reusing."
else
  run_cmd gcloud iam service-accounts create "${SA_NAME}" \
    --project="${PROJECT}" \
    --display-name="Orca GCP VM Power Control (${INSTANCE})"
fi

echo "==> Step 3/4: Binding custom role with per-VM IAM condition..."
run_cmd gcloud projects add-iam-policy-binding "${PROJECT}" \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="${ROLE_NAME}" \
  --condition="expression=${CONDITION_EXPR},title=${CONDITION_TITLE},description=${CONDITION_DESC}"

echo "==> Step 4/4: Downloading service account key to '${KEY_OUT}' (chmod 600)..."
KEY_DIR="$(dirname "${KEY_OUT}")"
if [[ "${DRY_RUN}" != "true" ]]; then
  mkdir -p "${KEY_DIR}"
fi
(
  umask 077
  run_cmd gcloud iam service-accounts keys create "${KEY_OUT}" \
    --iam-account="${SA_EMAIL}" \
    --project="${PROJECT}"
)
if [[ "${DRY_RUN}" != "true" ]]; then
  chmod 600 "${KEY_OUT}"
fi

cat <<EOF

Done! Least-privilege IAM setup is complete.

Next steps:
  1. Keep '${KEY_OUT}' strictly private (never commit it to git).
  2. Copy '${KEY_OUT}' to your client machine (~/.config/orca-gcp-suspend/sa-key.json, chmod 600)
     and to the VM (/etc/orca-gcp-suspend/sa-key.json, chmod 600, owned by root:root).
  3. Verify access from your client:
       orca-gcp-power status
EOF
