# Security Model

`orca-gcp-suspend` is built for minimal blast radius when giving a dev workstation and a dev VM the ability to suspend and resume a single GCP Compute Engine instance.

## Least-Privilege GCP IAM

`scripts/setup-gcp-iam.sh` creates a custom project role (`orcaVmPowerControl`) containing **only** the 6 permissions needed for power control:

- `compute.instances.get`
- `compute.instances.suspend`
- `compute.instances.resume`
- `compute.instances.start`
- `compute.instances.stop`
- `compute.zoneOperations.get`

Notably, the service account **cannot**:

- Create or delete VMs, disks, or snapshots
- Modify VM metadata, SSH keys, firewall rules, or IAM policies
- Access GCS buckets, Secret Manager, BigQuery, or any other GCP service
- Power-control any other VM in the same project

### Per-VM Conditional IAM Binding

The role binding applies a GCP IAM Condition (CEL expression):

```cel
resource.name == "projects/my-gcp-project/zones/us-central1-a/instances/dev-vm"
  || resource.name.startsWith("projects/my-gcp-project/zones/us-central1-a/operations/")
```

Even if the key were compromised, an attacker could only inspect or toggle power state on `dev-vm` in `us-central1-a`.

## Credential & Private Key Handling

- **File permissions**:
  - `scripts/setup-gcp-iam.sh` runs `gcloud iam service-accounts keys create` inside a `umask 077` subshell and enforces `chmod 600`.
  - On the VM, store `/etc/orca-gcp-suspend/sa-key.json` and `/etc/orca-gcp-suspend/config.env` owned by `root:root` with mode `0600`.
  - On clients, store `~/.config/orca-gcp-suspend/sa-key.json` and `config.env` with mode `0600` inside a `0700` directory.
- **JWT signing hygiene**:
  - `orca-gcp-power` never places private key material in process arguments (`argv`) or environment variables.
  - Signing writes the PEM key to a `0600` temp file via `tempfile.mkstemp`, passes only the temp file path to `openssl dgst -sha256 -sign`, and unlinks the file unconditionally in a `finally` block.
- **No shell execution of config files**:
  - Both Python scripts parse `config.env` directly as `KEY=VALUE` pairs without invoking a shell (`source`/`eval`), preventing command injection through config values.
- **Separate client and VM keys (optional hardening)**:
  - For stricter audit trails or revocation, you can create two keys (or two service accounts with the same conditional role): one for the VM watchdog (only needing `get`, `suspend`, `zoneOperations.get`) and one for your laptop client.

## Key Rotation

Rotate service account keys periodically or immediately if a device is lost:

```bash
# List existing keys
gcloud iam service-accounts keys list \
  --iam-account="orca-vm-power@my-gcp-project.iam.gserviceaccount.com"

# Create a replacement key with chmod 600
(umask 077 && gcloud iam service-accounts keys create ./sa-key-new.json \
  --iam-account="orca-vm-power@my-gcp-project.iam.gserviceaccount.com")

# Distribute sa-key-new.json, verify `orca-gcp-power status`, then delete the old key ID
gcloud iam service-accounts keys delete <OLD_KEY_ID> \
  --iam-account="orca-vm-power@my-gcp-project.iam.gserviceaccount.com"
```

## Public Repository Hygiene

- `.gitignore` excludes `*.json`, `*.key`, `*.pem`, `*.p12`, `config.env`, `.env`, and cache directories.
- `tests/test_hygiene.py` automatically scans repository files to fail tests if real private keys, service account JSON payloads, non-placeholder emails, real `.ts.net` hostnames, or non-documentation IP addresses are accidentally introduced.
