# Architecture

This document details the internals of `orca-gcp-power`, `orca-idle-watchdog`, and `orca-suspend-inhibit`.

## Components Overview

1. **`bin/orca-gcp-power`** — Stateless CLI + SSH `ProxyCommand` helper used on both clients (to wake/check/suspend) and the GCP VM itself (invoked by the watchdog to self-suspend).
2. **`bin/orca-idle-watchdog`** — Oneshot evaluator executed every minute by `orca-idle-watchdog.timer`, persisting minimal tick state in `/var/lib/orca-gcp-suspend/state.json`.
3. **`bin/orca-suspend-inhibit`** — Lightweight CLI writing `/run/orca-gcp-suspend/inhibit` to pause auto-suspend temporarily or indefinitely.
4. **`bin/orca-gcp-network-resume`** — Post-resume systemd hook (`orca-gcp-network-resume.service`) that recovers dropped DHCPv4 default routes and stalled `tailscaled` sessions after ACPI S3 resume on GCP gVNIC VMs.

## `orca-gcp-power` Design

### Zero-Dependency GCP OAuth2 & Compute REST v1

Instead of invoking `gcloud` (slow startup, large dependency footprint, broad user credentials), `orca-gcp-power` talks directly to Google APIs using Python's `urllib.request`:

1. Loads `client_email`, `private_key`, and optional `private_key_id`/`token_uri` from `GCP_SA_KEY_FILE`.
2. Constructs an RS256 JWT assertion with scope `https://www.googleapis.com/auth/compute` and 1-hour lifetime.
3. Writes the PEM private key to a `chmod 600` temporary file (`tempfile.mkstemp`), invokes `openssl dgst -sha256 -sign <tmp_path>` with the signing input on stdin, and immediately unlinks the temporary file in a `finally` block.
4. Exchanges the signed JWT at `https://oauth2.googleapis.com/token` (`grant_type=urn:ietf:params:oauth:grant-type:jwt-bearer`) and caches the bearer token in memory for the lifetime of the invocation.
5. Calls Compute Engine REST API v1 endpoints directly:
   - `GET .../instances/{instance}`
   - `POST .../instances/{instance}/{suspend|resume|start|stop}`
   - `GET .../operations/{op}`

### Smart `wake` State Machine

`orca-gcp-power wake` handles every GCP VM lifecycle state idempotently within `WAKE_TIMEOUT_SECONDS`:

| Observed GCP Status | Action |
| --- | --- |
| `RUNNING` | Skip GCP mutation; proceed straight to TCP reachability checks |
| `SUSPENDED` | Call `instances.resume`, wait for zone operation `DONE`, re-check |
| `TERMINATED` / `STOPPED` | Call `instances.start`, wait for zone operation `DONE`, re-check |
| `SUSPENDING` / `STOPPING` | Poll until transition completes, then resume/start on next iteration |
| `STAGING` / `PROVISIONING` / `REPAIRING` | Poll until `RUNNING` |

Once `RUNNING`, `wake` polls TCP connectivity on `TAILSCALE_IP:SSH_PORT` (and `TAILSCALE_IP:ORCA_PORT` when `--wait-orca` is set) until reachable or timeout.

### Operation Timeouts & Zone Capacity Errors

- **Separate operation vs. wake timeouts**: Suspending a 32+ GiB RAM VM can take 120–160 seconds while GCP flushes memory state to persistent storage. `OPERATION_TIMEOUT_SECONDS` (default `240`) governs `--wait` polling on `suspend`, `resume`, `start`, and `stop` independently of `WAKE_TIMEOUT_SECONDS` (default `120`).
- **Zone capacity exhaustion (`ZONE_RESOURCE_POOL_EXHAUSTED`)**: Because suspending a VM releases its underlying physical host, resuming requires available capacity for that machine series in the same zone. When GCP returns `ZONE_RESOURCE_POOL_EXHAUSTED` (either in a zone operation error or synchronously from the API), `orca-gcp-power` translates it into an actionable error naming the zone and instance and suggesting retrying shortly or switching zones/machine series.

### Half-Close-Safe `ssh-proxy`

When configured as an SSH `ProxyCommand` (`orca-gcp-power ssh-proxy %h %p`):

1. Attempts a fast 2-second TCP connect to `<host>:<port>`.
2. If reachable, enters the relay immediately with zero GCP API calls.
3. If unreachable, logs progress exclusively to **stderr** (keeping SSH stdout completely clean), runs `do_wake` targeting `<host>:<port>`, and opens the TCP connection once reachable.
4. Relays bytes bidirectionally between `stdin`/`stdout` and the TCP socket using `select.select` with bounded buffers and proper TCP half-close handling (`stdin` EOF flushes pending bytes and calls `sock.shutdown(socket.SHUT_WR)` while continuing to drain remote `sock -> stdout` until remote EOF).

## `orca-idle-watchdog` Design

### Tick Lifecycle & Resume-Gap Handling

```mermaid
flowchart TD
  Start["Timer fires (every 1 min)"] --> Load["Load /var/lib/orca-gcp-suspend/state.json"]
  Load --> Gap{"now - last_tick_ts > RESUME_GAP_SECONDS?"}
  Gap -->|"Yes (just resumed)"| Reset["Reset last_active_ts = now; clear traffic baselines"]
  Gap -->|"No"| Checks["Evaluate Boot Grace + 5 Activity Signals"]
  Reset --> Checks
  Checks --> Any{"Any signal active?"}
  Any -->|"Yes"| Active["last_active_ts = now; idle = 0"]
  Any -->|"No"| Idle["idle = now - last_active_ts"]
  Active --> Save["Atomically save state.json"]
  Idle --> Save
  Save --> Ready{"!active && idle >= IDLE_TIMEOUT?"}
  Ready -->|"No or DRY_RUN"| Done["Log 1-line summary and exit 0"]
  Ready -->|"Yes"| Suspend["Run orca-gcp-power suspend"]
```

Writing `state.json` **before** calling `orca-gcp-power suspend` guarantees that `last_tick_ts` records the exact timestamp prior to suspension. When the VM later resumes (minutes or hours afterward), the next timer tick observes `now - last_tick_ts > RESUME_GAP_SECONDS`, resets `last_active_ts = now`, and grants a full fresh idle window instead of immediately re-suspending.

### State File Schema (`/var/lib/orca-gcp-suspend/state.json`)

```json
{
  "dev_sockets": {
    "100.64.0.10:3000->100.64.0.2:54321": 24576
  },
  "last_active_ts": 1700000000.0,
  "last_reasons": [],
  "last_tick_ts": 1700000300.0,
  "tailscale_bytes": 987654321
}
```

State updates use `tempfile.mkstemp` in the same directory followed by `os.replace` for crash-safe atomic writes.

### Why Idle Orca WebSockets Do Not Prevent Suspend

- `ss -tin state established` filters strictly to `DEV_PORT_RANGES` and **always excludes `ORCA_PORT` (`6768`) and port `22`**, even if a user configures overlapping ranges.
- Existing dev sockets only count as active when their combined `bytes_received + bytes_sent` (or `bytes_acked`) increases by at least `DEV_TRAFFIC_MIN_BYTES` (default `1024` bytes) between ticks; newly opened dev sockets are compared against baseline `0`.
- `tailscale0` interface byte deltas require at least `TAILSCALE_TRAFFIC_THRESHOLD_BYTES` (`131072` bytes = 128 KiB per minute), filtering out periodic Orca keepalives while catching active file transfers, heavy terminal streaming, or non-standard dev ports.
- Under `orca-terminal-host`, bare login shells (`bash`, `zsh`, `sh`, `fish`, `dash`) do not keep the VM awake; only active child processes running inside those shells (or matching `ACTIVE_PROCESS_PATTERNS`) do.

## Post-Resume Network Recovery (`orca-gcp-network-resume`)

During live suspend/resume testing on Debian 13 with GCP gVNIC (`ens3`), ACPI S3 resume can race with `systemd-networkd` / `netplan` reconfiguration, leaving the primary interface up without its DHCPv4 default route (manifesting as kernel martian packet warnings and `tailscaled` logging `network is unreachable`).

`systemd/orca-gcp-network-resume.service` (`After=systemd-suspend.service`, `Type=oneshot`, `WantedBy=suspend.target`) runs `/usr/local/bin/orca-gcp-network-resume` automatically on every resume:

1. Waits 3 seconds (`RESUME_SETTLE_SECONDS=3`) for link-up and DHCP negotiation to settle.
2. Checks `ip -4 route show default`. If present, takes no disruptive network action.
3. If the default IPv4 route is missing, retries up to 3 times (`MAX_ATTEMPTS=3`): restarts `systemd-networkd`, re-checks the default route, and falls back to `networkctl reconfigure` on each `en*`/`eth*` interface if still missing.
4. Queries `tailscale status --json` and restarts `tailscaled` **only** if `BackendState` is not `"Running"`, avoiding unnecessary disruption when Tailscale reconnects cleanly on its own.
