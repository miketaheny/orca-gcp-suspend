# orca-gcp-suspend

Zero-dependency auto-suspend and instant auto-wake toolkit for GCP Compute Engine VMs running [Orca](https://github.com/miketaheny/orca-gcp-suspend) over Tailscale or Headscale.

Suspend your dev VM automatically after idle periods (stopping compute billing while preserving RAM, processes, and open sessions) and wake it transparently on demand via CLI or SSH `ProxyCommand` — without `gcloud` or any Python pip packages.

## Why GCP Suspend?

- **Fast resume**: GCP Suspend snapshots VM memory to persistent disk and resumes in seconds with all processes, shells, and caches intact.
- **No false wakes from Orca**: Persistent Orca WebSockets (port `6768`) send lightweight heartbeats across paired peers. Naive network/socket watchdogs never let the VM sleep. `orca-idle-watchdog` combines 5 targeted signals that distinguish real developer and agent activity from idle heartbeats.
- **Zero pip dependencies**: Pure Python 3.9+ standard library plus the system `openssl` CLI for Google OAuth2 RS256 JWT signing.

## Architecture

```mermaid
flowchart LR
  Client["Mac / Linux Client"] -->|"ssh dev-vm (ProxyCommand)"| Proxy["orca-gcp-power ssh-proxy"]
  Proxy -->|"1. Fast TCP probe (2s)"| VM_SSH["GCP VM (100.64.0.10:22)"]
  Proxy -->|"2. If asleep: RS256 JWT + REST v1"| GCP["GCP Compute Engine API"]
  GCP -->|"Resume / Start VM"| VM["GCP Dev VM (dev-vm)"]
  VM -->|"Tailscale / Headscale"| VM_SSH
  Timer["systemd timer (1m)"] --> Watchdog["orca-idle-watchdog"]
  Watchdog -->|"5 Activity Signals + state.json"| Decision{"Idle >= 15m?"}
  Decision -->|"No / Inhibited"| Sleep["Stay Awake"]
  Decision -->|"Yes"| Power["orca-gcp-power suspend"]
  Power -->|"RS256 JWT + REST v1"| GCP
```

See [docs/architecture.md](docs/architecture.md) for the full state machine and signal pipeline, and [docs/security.md](docs/security.md) for the IAM and key-handling model.

## How the 5 Idle Signals Avoid False Wakes

Every minute, `orca-idle-watchdog` checks 5 signals and resets the idle clock if any signal is active (or if a wall-clock jump > `RESUME_GAP_SECONDS` indicates the VM just resumed from suspend, or uptime < `BOOT_GRACE_MINUTES`):

1. **Inhibit lockfile** (`/run/orca-gcp-suspend/inhibit`): Manual override via `orca-suspend-inhibit 2h` or `forever`.
2. **Orca sessions, coding agents & builds**: Scans `/proc` for configured `ACTIVE_PROCESS_PATTERNS` (e.g. `codex`, `claude`, `antigravity`, `next build`, `playwright`, `vitest`, `cargo build`, `docker build`), walks descendants of `orca-terminal-host` while **ignoring bare idle login shells** (`bash`, `zsh`, `sh`), and optionally queries the `orca` CLI with a 3-second timeout.
3. **Interactive SSH / TTY activity**: Inspects active login PTYs (`who -u` and `/dev/pts/*` `mtime`). Active typing keeps the VM awake; **forgotten idle SSH tabs** older than `SSH_IDLE_MINUTES` do not block suspend.
4. **Dev server & Tailscale traffic**:
   - Parses `ss -tin state established` across `DEV_PORT_RANGES` (`3000-3999`, `4000-4999`, `5173-5199`, `8000-9999`), **explicitly excluding `ORCA_PORT` (`6768`) and SSH (`22`)**. Compares per-socket `bytes_received + bytes_sent/bytes_acked` deltas (including newly opened dev sockets) against `state.json` and triggers only when delta >= `DEV_TRAFFIC_MIN_BYTES` (`1024` bytes).
   - Tracks `rx_bytes + tx_bytes` on `tailscale0` and triggers only when per-tick delta >= `TAILSCALE_TRAFFIC_THRESHOLD_BYTES` (`131072` bytes / 128 KiB), safely above idle multi-peer Orca heartbeats.
5. **CPU load floor**: Reads `/proc/loadavg` 1-minute load average and keeps the VM awake when `>= CPU_LOAD_THRESHOLD` (`0.75`).

## Quickstart

### 1. Provision Least-Privilege GCP IAM

Run on any machine with `gcloud` authenticated as a project IAM admin:

```bash
./scripts/setup-gcp-iam.sh \
  --project my-gcp-project \
  --zone us-central1-a \
  --instance dev-vm \
  --key-out ./sa-key.json
```

This creates the `orcaVmPowerControl` custom role (6 permissions only), a dedicated service account, a **per-VM conditional IAM binding**, and writes `sa-key.json` with `chmod 600`.

### 2. Install on the GCP VM (Linux)

```bash
git clone https://github.com/miketaheny/orca-gcp-suspend.git
cd orca-gcp-suspend
sudo ./scripts/install-vm.sh
```

Copy `sa-key.json` to `/etc/orca-gcp-suspend/sa-key.json` (`chmod 600`), edit `/etc/orca-gcp-suspend/config.env`, and inspect live signals:

```bash
sudo chmod 600 /etc/orca-gcp-suspend/sa-key.json
sudo orca-idle-watchdog --status
```

> Tip: Set `DRY_RUN=true` in `/etc/orca-gcp-suspend/config.env` for your first day to watch idle decisions in `journalctl -u orca-idle-watchdog.service -f` before enabling live suspends.

### 3. Install on Your Mac / Linux Client

```bash
./scripts/install-client.sh
```

Copy `sa-key.json` to `~/.config/orca-gcp-suspend/sa-key.json` (`chmod 600`) and edit `~/.config/orca-gcp-suspend/config.env`.

Add auto-wake to `~/.ssh/config`:

```sshconfig
Host dev-vm
  HostName 100.64.0.10
  User devuser
  ProxyCommand ~/.local/bin/orca-gcp-power ssh-proxy %h %p
  ServerAliveInterval 30
  ServerAliveCountMax 3
```

Now `ssh dev-vm` connects immediately if the VM is awake (2s probe), or automatically resumes/starts the VM, waits for SSH over Tailscale, and relays the session cleanly with zero `nc` dependency.

## Orca Multi-Machine Workflow

When pairing a local Mac/Linux workstation with a remote GCP VM over Tailscale or self-hosted Headscale (e.g. `https://headscale.example.com`):

- **Wake before switching to the remote machine**:
  ```bash
  orca-vm-wake          # runs: orca-gcp-power wake --wait-orca
  ```
  Waits until GCP reports `RUNNING` and both SSH (`:22`) and Orca (`:6768`) are reachable on `100.64.0.10`.
- **Check VM and endpoint health**:
  ```bash
  orca-vm-status        # or: orca-gcp-power status --json
  ```
- **Manual suspend when stepping away**:
  ```bash
  orca-vm-suspend       # runs: orca-gcp-power suspend --wait
  ```
- **Transparent SSH / rsync / git over SSH**: Any SSH command to `dev-vm` triggers `ssh-proxy` automatically.

## Suspend Inhibit

Keep the VM awake manually during long demos, pair programming, or manual jobs:

```bash
orca-suspend-inhibit 2h        # block auto-suspend for 2 hours
orca-suspend-inhibit 45m       # block for 45 minutes
orca-suspend-inhibit 1h30m     # compound durations supported
orca-suspend-inhibit forever   # block indefinitely until cleared
orca-suspend-inhibit status    # show current inhibit status
orca-suspend-inhibit off       # remove lock and re-enable auto-suspend
```

## Configuration Reference

### Power Control (`config/client.env.example` & `config/server.env.example`)

| Variable | Default | Description |
| --- | --- | --- |
| `GCP_PROJECT` | *(required)* | GCP project ID (e.g. `my-gcp-project`) |
| `GCP_ZONE` | *(required)* | GCP zone (e.g. `us-central1-a`) |
| `GCP_INSTANCE` | *(required)* | Compute Engine VM name (e.g. `dev-vm`) |
| `GCP_SA_KEY_FILE` | *(required)* | Path to service account JSON key (`chmod 600`) |
| `TAILSCALE_IP` | `""` | VM Tailscale/Headscale IP (e.g. `100.64.0.10`) |
| `ORCA_PORT` | `6768` | Orca server TCP port |
| `SSH_PORT` | `22` | SSH TCP port |
| `WAKE_TIMEOUT_SECONDS` | `120` | Max seconds to wait during `wake` / `ssh-proxy` |
| `OPERATION_TIMEOUT_SECONDS` | `240` | Max seconds to wait for `--wait` GCP zone operations (`suspend`/`resume`/`start`/`stop`; 32+ GiB VMs can take 120–160s to suspend) |

### Idle Watchdog (`config/server.env.example`)

| Variable | Default | Description |
| --- | --- | --- |
| `IDLE_TIMEOUT_MINUTES` | `15` | Continuous idle minutes before suspending |
| `BOOT_GRACE_MINUTES` | `5` | Skip suspend when `/proc/uptime` is below this |
| `RESUME_GAP_SECONDS` | `180` | Reset idle timer if wall-clock jump between ticks exceeds this |
| `ORCA_USER` | `echo` | Linux user owning Orca sessions (set e.g. `devuser`) |
| `DEV_PORT_RANGES` | `3000-3999,4000-4999,5173-5199,8000-9999` | Dev server port ranges inspected via `ss` |
| `DEV_TRAFFIC_MIN_BYTES` | `1024` | Min byte delta per tick on dev ports to count as active |
| `TAILSCALE_IFACE` | `tailscale0` | Network interface monitored in `/sys/class/net` |
| `TAILSCALE_TRAFFIC_THRESHOLD_BYTES` | `131072` | Per-tick `rx+tx` byte threshold (128 KiB) |
| `SSH_IDLE_MINUTES` | `15` | Max PTY idle age before a terminal is considered stale |
| `CPU_LOAD_THRESHOLD` | `0.75` | 1-minute `/proc/loadavg` floor to stay awake |
| `ACTIVE_PROCESS_PATTERNS` | `codex,claude,antigravity,...` | Comma-separated regexes matching active agents/builds |
| `INHIBIT_FILE` | `/run/orca-gcp-suspend/inhibit` | Lockfile managed by `orca-suspend-inhibit` |
| `STATE_FILE` | `/var/lib/orca-gcp-suspend/state.json` | Persisted tick timestamps and traffic baselines |
| `POWER_BIN` | `/usr/local/bin/orca-gcp-power` | Power binary invoked to suspend the VM |
| `DRY_RUN` | `false` | When `true`, logs suspend decisions without calling GCP |

## Troubleshooting & GCP Caveats

- **Debian 13 + GCP gVNIC (`ens3`) post-resume network drop**: On Debian 13 VMs using gVNIC, ACPI S3 resume can race with `systemd-networkd` / `netplan` and drop the DHCPv4 default route (causing martian packets and `tailscaled` `network is unreachable`). `scripts/install-vm.sh` installs and enables `orca-gcp-network-resume.service` (`After=systemd-suspend.service`, `WantedBy=suspend.target`), which runs `orca-gcp-network-resume` 3 seconds after resume to verify `ip -4 route show default`, restart `systemd-networkd` (with `networkctl reconfigure` fallback on `en*`/`eth*`) across up to 3 attempts if missing, and restart `tailscaled` only if `tailscale status --json` is not `Running`. Inspect logs with `journalctl -u orca-gcp-network-resume.service -n 50 --no-pager`.
- **`ZONE_RESOURCE_POOL_EXHAUSTED` on resume/start**: GCP zones can temporarily run out of host capacity for specific machine shapes (for example newer series like `n4d-highmem-4`). Because suspended VMs release their physical host, resuming requires available capacity in that zone. `orca-gcp-power` surfaces an explicit, actionable error when this occurs — retry shortly, or move the VM to another zone / switch machine series if the zone is frequently constrained.
- **Large-RAM suspend duration (32+ GiB VMs)**: Suspending a 32+ GiB RAM VM writes full memory state to disk and commonly takes 120–160 seconds. `OPERATION_TIMEOUT_SECONDS` defaults to `240` (separate from `WAKE_TIMEOUT_SECONDS=120`) so `suspend --wait` does not time out prematurely; increase it further for 64+ GiB VMs.
- **VM never suspends**: Run `sudo orca-idle-watchdog --status` to see the exact active signal in `Active Signals` (e.g., `cpu_load:0.92`, `proc:vitest(pid=...)`, `ssh_tty:pts/0`, or `dev_traffic:...`).
- **VM suspends right after resuming**: Ensure `RESUME_GAP_SECONDS` (default `180`) is greater than the systemd timer interval (`60s`) and smaller than typical suspend durations, and check that `/var/lib/orca-gcp-suspend/state.json` is writable.
- **`ssh-proxy` fails with permission or auth errors**: Verify `~/.config/orca-gcp-suspend/sa-key.json` exists (`chmod 600`), `openssl` is in `PATH`, and `orca-gcp-power status` works directly.
- **GCP suspend fails on your VM machine type**: GCP Suspend requires a supported machine family and cannot be used on VMs with local SSDs or GPUs attached. Check `gcloud compute instances describe` or GCP documentation for suspend compatibility.
- **View watchdog history**: `journalctl -u orca-idle-watchdog.service -n 50 --no-pager`.

## Testing

```bash
python3 -m unittest discover -s tests -v
```

## Security Model

This repository is designed for least-privilege single-VM control:

- Custom role `orcaVmPowerControl` grants only `get`, `suspend`, `resume`, `start`, `stop`, and `zoneOperations.get`.
- Conditional IAM binding restricts the service account to a single VM (`projects/<PROJECT>/zones/<ZONE>/instances/<INSTANCE>`) and its zone operations.
- Private keys are never passed on the command line; JWT signing uses a `chmod 600` temporary file deleted immediately in a `finally` block.

Read the full details in [docs/security.md](docs/security.md).

## License

MIT — see [LICENSE](LICENSE).
