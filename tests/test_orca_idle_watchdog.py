"""Unit tests for bin/orca-idle-watchdog."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple, Union

REPO_ROOT = Path(__file__).resolve().parent.parent
WATCHDOG_SCRIPT = REPO_ROOT / "bin" / "orca-idle-watchdog"


def load_watchdog_module():
    loader = importlib.machinery.SourceFileLoader("orca_idle_watchdog_mod", str(WATCHDOG_SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    import sys
    sys.modules[loader.name] = mod
    loader.exec_module(mod)
    return mod


WD = load_watchdog_module()


class FakeEnvFixture:
    """Isolated fake /proc, /dev, /sys/class/net, state, and inhibit directory tree."""

    def __init__(self, tmpdir: Path, now: float = 1_700_000_000.0) -> None:
        self.root = tmpdir
        self.now = now
        self.proc_root = tmpdir / "proc"
        self.dev_root = tmpdir / "dev"
        self.sys_net_root = tmpdir / "sys_net"
        self.state_file = tmpdir / "state.json"
        self.inhibit_file = tmpdir / "inhibit"
        self.proc_root.mkdir(parents=True, exist_ok=True)
        (self.dev_root / "pts").mkdir(parents=True, exist_ok=True)
        (self.sys_net_root / "tailscale0" / "statistics").mkdir(parents=True, exist_ok=True)

        # Idle baseline defaults: uptime 1h, load 0.10, tailscale 1000 bytes
        self.set_uptime(3600.0)
        self.set_loadavg(0.10)
        self.set_tailscale_bytes(500, 500)

        self.cmd_responses: Dict[str, Tuple[int, str, str]] = {
            "who": (0, "", ""),
            "ss": (0, "Recv-Q Send-Q Local Address:Port Peer Address:Port\n", ""),
        }

    def set_uptime(self, seconds: float) -> None:
        (self.proc_root / "uptime").write_text(f"{seconds:.2f} {seconds:.2f}\n", encoding="utf-8")

    def set_loadavg(self, load1: float) -> None:
        (self.proc_root / "loadavg").write_text(f"{load1:.2f} 0.05 0.01 1/100 999\n", encoding="utf-8")

    def set_tailscale_bytes(self, rx: int, tx: int) -> None:
        stats = self.sys_net_root / "tailscale0" / "statistics"
        (stats / "rx_bytes").write_text(f"{rx}\n", encoding="utf-8")
        (stats / "tx_bytes").write_text(f"{tx}\n", encoding="utf-8")

    def add_proc(self, pid: int, ppid: int, comm: str, cmdline: Union[str, Sequence[str]]) -> None:
        pdir = self.proc_root / str(pid)
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "stat").write_text(f"{pid} ({comm}) S {ppid} 1 1 0 -1 0\n", encoding="utf-8")
        parts = cmdline.split() if isinstance(cmdline, str) else list(cmdline)
        raw = ("\x00".join(parts).encode("utf-8") + b"\x00") if parts else b""
        (pdir / "cmdline").write_bytes(raw)

    def add_pts(self, num: int, age_seconds: float) -> None:
        pts_file = self.dev_root / "pts" / str(num)
        pts_file.write_text("", encoding="utf-8")
        ts = self.now - age_seconds
        os.utime(pts_file, (ts, ts))

    def run_cmd(self, cmd: Sequence[str], timeout: float) -> Optional[Tuple[int, str, str]]:
        exe = os.path.basename(cmd[0])
        if exe == "su" and len(cmd) >= 5 and "orca" in cmd[-1]:
            return self.cmd_responses.get("orca")
        return self.cmd_responses.get(exe)

    def probes(self) -> WD.SystemProbes:
        return WD.SystemProbes(
            now_fn=lambda: self.now,
            proc_root=self.proc_root,
            dev_root=self.dev_root,
            sys_net_root=self.sys_net_root,
            run_cmd=self.run_cmd,
            own_pid=99999,
        )

    def config(self, **overrides) -> WD.WatchdogConfig:
        kwargs = dict(
            idle_timeout_minutes=15.0,
            boot_grace_minutes=5.0,
            resume_gap_seconds=180.0,
            orca_user="devuser",
            orca_port=6768,
            inhibit_file=str(self.inhibit_file),
            state_file=str(self.state_file),
            power_bin="/usr/local/bin/orca-gcp-power",
            dry_run=False,
        )
        kwargs.update(overrides)
        return WD.WatchdogConfig(**kwargs)


class TestWatchdogSignals(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.fx = FakeEnvFixture(Path(self._tmp.name))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_completely_idle_baseline(self) -> None:
        cfg = self.fx.config()
        state = {"last_tick_ts": self.fx.now - 60, "last_active_ts": self.fx.now - 300, "dev_sockets": {}, "tailscale_bytes": 1000}
        report, _ = WD.evaluate_idle(cfg, state, probes=self.fx.probes())
        self.assertFalse(report["active"])
        self.assertEqual(report["reasons"], [])
        self.assertEqual(report["idleSeconds"], 300)
        self.assertEqual(report["remainingSeconds"], 600)
        self.assertFalse(report["shouldSuspend"])

    def test_inhibit_forever_future_and_expired(self) -> None:
        cfg = self.fx.config()
        state = {"last_tick_ts": self.fx.now - 60, "last_active_ts": self.fx.now - 1000, "dev_sockets": {}, "tailscale_bytes": 1000}

        # forever
        self.fx.inhibit_file.write_text("forever\n", encoding="utf-8")
        report, _ = WD.evaluate_idle(cfg, state, probes=self.fx.probes())
        self.assertTrue(report["active"])
        self.assertEqual(report["signals"]["inhibit"]["mode"], "forever")

        # future epoch
        self.fx.inhibit_file.write_text(f"{int(self.fx.now + 600)}\n", encoding="utf-8")
        report, _ = WD.evaluate_idle(cfg, state, probes=self.fx.probes())
        self.assertTrue(report["active"])
        self.assertEqual(report["signals"]["inhibit"]["mode"], "until")
        self.assertEqual(report["signals"]["inhibit"]["remainingSeconds"], 600)

        # expired epoch
        self.fx.inhibit_file.write_text(f"{int(self.fx.now - 10)}\n", encoding="utf-8")
        report, _ = WD.evaluate_idle(cfg, state, probes=self.fx.probes())
        self.assertFalse(report["active"])
        self.assertTrue(report["shouldSuspend"])

    def test_active_process_patterns_and_exclusions(self) -> None:
        cfg = self.fx.config()
        state = {"last_tick_ts": self.fx.now - 60, "last_active_ts": self.fx.now - 500, "dev_sockets": {}, "tailscale_bytes": 1000}

        # grep / watchdog itself should be ignored
        self.fx.add_proc(101, 1, "grep", "grep claude /proc/123/cmdline")
        self.fx.add_proc(102, 1, "python3", "python3 /usr/local/bin/orca-idle-watchdog --status")
        report, _ = WD.evaluate_idle(cfg, state, probes=self.fx.probes())
        self.assertFalse(report["active"])

        # real coding agent triggers ACTIVE
        self.fx.add_proc(200, 1, "node", "node /usr/local/bin/claude --resume")
        report, _ = WD.evaluate_idle(cfg, state, probes=self.fx.probes())
        self.assertTrue(report["active"])
        self.assertTrue(any("claude" in r for r in report["reasons"]))

    def test_orca_terminal_host_ignores_bare_shell_but_detects_child_command(self) -> None:
        cfg = self.fx.config()
        state = {"last_tick_ts": self.fx.now - 60, "last_active_ts": self.fx.now - 500, "dev_sockets": {}, "tailscale_bytes": 1000}

        # orca-terminal-host -> idle zsh should NOT trigger active
        self.fx.add_proc(300, 1, "orca-terminal-host", "/usr/bin/orca-terminal-host")
        self.fx.add_proc(301, 300, "zsh", "-zsh")
        report, _ = WD.evaluate_idle(cfg, state, probes=self.fx.probes())
        self.assertFalse(report["active"])

        # running a command inside that zsh SHOULD trigger active
        self.fx.add_proc(302, 301, "python3", "python3 manage.py runserver")
        report, _ = WD.evaluate_idle(cfg, state, probes=self.fx.probes())
        self.assertTrue(report["active"])
        self.assertTrue(any("orca_pty:python3" in r for r in report["reasons"]))

    def test_is_orca_terminal_host_helper_cases(self) -> None:
        # Real binary with Linux 15-char truncated comm
        self.assertTrue(
            WD._is_orca_terminal_host(
                {
                    "pid": 2000,
                    "ppid": 1,
                    "comm": "orca-terminal-h",
                    "argv0": "/home/devuser/.local/share/orca-server/1.4.312/bin/orca-terminal-host",
                    "cmdline": "/home/devuser/.local/share/orca-server/1.4.312/bin/orca-terminal-host --listen /run/user/1000/pty-host.sock",
                }
            )
        )
        # Backward-compatible proc dict without argv0 key
        self.assertTrue(
            WD._is_orca_terminal_host(
                {
                    "pid": 2001,
                    "ppid": 1,
                    "comm": "orca-terminal-h",
                    "cmdline": "/usr/local/bin/orca-terminal-host --listen /tmp/sock",
                }
            )
        )
        # Empty/unreadable cmdline falls back to exact comm or 15-char truncated comm
        self.assertTrue(
            WD._is_orca_terminal_host({"pid": 2002, "ppid": 1, "comm": "orca-terminal-h", "cmdline": ""})
        )
        self.assertTrue(
            WD._is_orca_terminal_host({"pid": 2003, "ppid": 1, "comm": "orca-terminal-host", "cmdline": ""})
        )
        # Path containing spaces works via preserved argv0
        self.assertTrue(
            WD._is_orca_terminal_host(
                {
                    "pid": 2004,
                    "ppid": 1,
                    "comm": "orca-terminal-h",
                    "argv0": "/opt/orca server/bin/orca-terminal-host",
                    "cmdline": "/opt/orca server/bin/orca-terminal-host --listen /tmp/sock",
                }
            )
        )
        # Shell running scope-watch script mentioning orca-terminal-host must be False
        self.assertFalse(
            WD._is_orca_terminal_host(
                {
                    "pid": 1878,
                    "ppid": 1800,
                    "comm": "sh",
                    "argv0": "/bin/sh",
                    "cmdline": '/bin/sh -c case "$host_scope" in orca-terminal-host-*.scope) systemctl --user --no-block stop "$host_scope" ;; esac orca-daemon-scope-watch',
                }
            )
        )
        # Shell without argv0 key must still be False
        self.assertFalse(
            WD._is_orca_terminal_host(
                {
                    "pid": 1878,
                    "ppid": 1800,
                    "comm": "bash",
                    "cmdline": "bash -c echo orca-terminal-host-*.scope",
                }
            )
        )

    def test_daemon_scope_watch_cat_does_not_false_positive_orca_pty(self) -> None:
        cfg = self.fx.config()
        state = {
            "last_tick_ts": self.fx.now - 60,
            "last_active_ts": self.fx.now - 500,
            "dev_sockets": {},
            "tailscale_bytes": 1000,
        }

        # Exact idle Orca Server daemon tree:
        # daemon-entry.js -> sh -c (... orca-terminal-host-*.scope ... orca-daemon-scope-watch) -> cat
        # plus a real idle orca-terminal-host binary (comm truncated to 15 chars by Linux kernel)
        self.fx.add_proc(
            1800,
            1,
            "node",
            ["node", "/home/devuser/.local/share/orca-server/1.4.312/daemon-entry.js", "--port", "6768"],
        )
        self.fx.add_proc(
            1878,
            1800,
            "sh",
            [
                "/bin/sh",
                "-c",
                'cat >/dev/null; case "$host_scope" in orca-terminal-host-*.scope) systemctl --user --no-block stop "$host_scope" ;; esac # orca-daemon-scope-watch pty-host-v1.owner',
            ],
        )
        self.fx.add_proc(1879, 1878, "cat", ["cat"])
        self.fx.add_proc(
            1900,
            1,
            "orca-terminal-h",
            [
                "/home/devuser/.local/share/orca-server/1.4.312/bin/orca-terminal-host",
                "--listen",
                "/run/user/1000/orca-pty-host.sock",
            ],
        )

        # Idle daemon + scope-watch cat + idle orca-terminal-host (no active child) => IDLE
        report, _ = WD.evaluate_idle(cfg, state, probes=self.fx.probes())
        self.assertFalse(report["active"])
        self.assertEqual(report["reasons"], [])
        self.assertEqual(report["signals"]["processes"]["orcaTerminalChildren"], [])

        # Idle bare login shell under real orca-terminal-host => still IDLE
        self.fx.add_proc(1901, 1900, "bash", ["-bash"])
        report_shell, _ = WD.evaluate_idle(cfg, state, probes=self.fx.probes())
        self.assertFalse(report_shell["active"])
        self.assertEqual(report_shell["signals"]["processes"]["orcaTerminalChildren"], [])

        # Real non-shell child under real orca-terminal-host => ACTIVE with orca_pty:...
        self.fx.add_proc(1902, 1901, "npm", ["npm", "run", "dev"])
        report_active, _ = WD.evaluate_idle(cfg, state, probes=self.fx.probes())
        self.assertTrue(report_active["active"])
        self.assertIn("orca_pty:npm(pid=1902)", report_active["signals"]["processes"]["orcaTerminalChildren"])
        self.assertTrue(any("orca_pty:npm(pid=1902)" in r for r in report_active["reasons"]))

    def test_orca_cli_running_turn_detection(self) -> None:
        cfg = self.fx.config()
        state = {"last_tick_ts": self.fx.now - 60, "last_active_ts": self.fx.now - 500, "dev_sockets": {}, "tailscale_bytes": 1000}
        self.fx.cmd_responses["orca"] = (0, json.dumps({"sessions": [{"id": "s1", "status": "running"}]}), "")
        report, _ = WD.evaluate_idle(cfg, state, probes=self.fx.probes())
        self.assertTrue(report["active"])
        self.assertIn("orca_cli:active_turn", report["reasons"])

    def test_ssh_tty_active_vs_stale_forgotten_tab(self) -> None:
        cfg = self.fx.config(ssh_idle_minutes=15.0)
        state = {"last_tick_ts": self.fx.now - 60, "last_active_ts": self.fx.now - 500, "dev_sockets": {}, "tailscale_bytes": 1000}

        # Stale SSH PTY (30 min idle) -> must NOT block suspend
        self.fx.add_pts(0, age_seconds=1800)
        self.fx.cmd_responses["who"] = (0, "devuser  pts/0        2026-12-17 06:00 00:30       1234 (100.64.0.1)\n", "")
        report, _ = WD.evaluate_idle(cfg, state, probes=self.fx.probes())
        self.assertFalse(report["active"])

        # Recently typed SSH PTY (2 min idle) -> ACTIVE
        self.fx.add_pts(0, age_seconds=120)
        report, _ = WD.evaluate_idle(cfg, state, probes=self.fx.probes())
        self.assertTrue(report["active"])
        self.assertTrue(any(r.startswith("ssh_tty:pts/0") for r in report["reasons"]))

    def test_ss_dev_traffic_excludes_orca_and_ssh_and_detects_deltas(self) -> None:
        ss_sample_1 = "\n".join(
            [
                "Recv-Q Send-Q Local Address:Port Peer Address:Port",
                "0 0 100.64.0.10:6768 100.64.0.2:50000",
                "\t cubic bytes_acked:500000 bytes_received:500000",
                "0 0 100.64.0.10:22 100.64.0.2:50001",
                "\t cubic bytes_acked:500000 bytes_received:500000",
                "0 0 100.64.0.10:3000 100.64.0.2:51000",
                "\t cubic bytes_acked:4000 bytes_received:1000",
                "0 0 [::ffff:100.64.0.10]:5173 [::ffff:100.64.0.2]:51001",
                "\t cubic bytes_sent:2000 bytes_received:500",
            ]
        )
        ranges = WD.parse_port_ranges("3000-3999,4000-4999,5173-5199,6000-9999")
        parsed = WD.parse_ss_dev_sockets(ss_sample_1, ranges, excluded_ports={6768, 22})
        # Port 6768 and 22 excluded even though 6000-9999 overlaps 6768!
        self.assertNotIn("100.64.0.10:6768->100.64.0.2:50000", parsed)
        self.assertNotIn("100.64.0.10:22->100.64.0.2:50001", parsed)
        self.assertEqual(parsed["100.64.0.10:3000->100.64.0.2:51000"], 5000)
        self.assertEqual(parsed["[::ffff:100.64.0.10]:5173->[::ffff:100.64.0.2]:51001"], 2500)

        # Idle socket with zero delta should NOT trigger active
        cfg = self.fx.config(dev_traffic_min_bytes=1024)
        self.fx.cmd_responses["ss"] = (0, ss_sample_1, "")
        state = {
            "last_tick_ts": self.fx.now - 60,
            "last_active_ts": self.fx.now - 500,
            "dev_sockets": dict(parsed),
            "tailscale_bytes": 1000,
        }
        report, _ = WD.evaluate_idle(cfg, state, probes=self.fx.probes())
        self.assertFalse(report["active"])
        self.assertEqual(report["signals"]["devTraffic"]["deltaBytes"], 0)

        # Byte increase >= 1024 on port 3000 triggers ACTIVE
        ss_sample_2 = ss_sample_1.replace("bytes_acked:4000", "bytes_acked:6500")
        self.fx.cmd_responses["ss"] = (0, ss_sample_2, "")
        report2, _ = WD.evaluate_idle(cfg, state, probes=self.fx.probes())
        self.assertTrue(report2["active"])
        self.assertEqual(report2["signals"]["devTraffic"]["deltaBytes"], 2500)

        # Newly opened dev socket with >= 1024 bytes triggers ACTIVE
        ss_sample_3 = ss_sample_1 + "\n0 0 100.64.0.10:8080 100.64.0.2:59999\n\t cubic bytes_sent:2048 bytes_received:512\n"
        self.fx.cmd_responses["ss"] = (0, ss_sample_3, "")
        report3, _ = WD.evaluate_idle(cfg, state, probes=self.fx.probes())
        self.assertTrue(report3["active"])
        self.assertEqual(report3["signals"]["devTraffic"]["newSockets"], 1)
        self.assertEqual(report3["signals"]["devTraffic"]["deltaBytes"], 2560)

    def test_tailscale_traffic_threshold(self) -> None:
        cfg = self.fx.config(tailscale_traffic_threshold_bytes=131072)
        state = {"last_tick_ts": self.fx.now - 60, "last_active_ts": self.fx.now - 500, "dev_sockets": {}, "tailscale_bytes": 1000}

        # Small heartbeat (10 KiB) stays IDLE
        self.fx.set_tailscale_bytes(5500, 5500)
        report, _ = WD.evaluate_idle(cfg, state, probes=self.fx.probes())
        self.assertFalse(report["active"])
        self.assertEqual(report["signals"]["tailscaleTraffic"]["deltaBytes"], 10000)

        # Heavy transfer (200 KiB) triggers ACTIVE
        self.fx.set_tailscale_bytes(101000, 101000)
        report2, _ = WD.evaluate_idle(cfg, state, probes=self.fx.probes())
        self.assertTrue(report2["active"])
        self.assertTrue(any(r.startswith("tailscale_traffic:") for r in report2["reasons"]))

    def test_cpu_load_floor(self) -> None:
        cfg = self.fx.config(cpu_load_threshold=0.75)
        state = {"last_tick_ts": self.fx.now - 60, "last_active_ts": self.fx.now - 500, "dev_sockets": {}, "tailscale_bytes": 1000}

        self.fx.set_loadavg(0.74)
        report, _ = WD.evaluate_idle(cfg, state, probes=self.fx.probes())
        self.assertFalse(report["active"])

        self.fx.set_loadavg(0.75)
        report2, _ = WD.evaluate_idle(cfg, state, probes=self.fx.probes())
        self.assertTrue(report2["active"])
        self.assertIn("cpu_load:0.75", report2["reasons"])

    def test_resume_gap_resets_idle_timer(self) -> None:
        cfg = self.fx.config(resume_gap_seconds=180.0, idle_timeout_minutes=15.0)
        # Previous tick was 2 hours ago (VM was suspended for 2 hours)
        state = {
            "last_tick_ts": self.fx.now - 7200,
            "last_active_ts": self.fx.now - 8100,
            "dev_sockets": {},
            "tailscale_bytes": 1000,
        }
        report, next_state = WD.evaluate_idle(cfg, state, probes=self.fx.probes())
        self.assertTrue(report["resumedReset"])
        self.assertTrue(report["active"])
        self.assertFalse(report["shouldSuspend"])
        self.assertEqual(report["idleSeconds"], 0)
        self.assertEqual(next_state["last_active_ts"], self.fx.now)

    def test_boot_grace_window(self) -> None:
        cfg = self.fx.config(boot_grace_minutes=5.0)
        self.fx.set_uptime(120.0)
        state = {"last_tick_ts": self.fx.now - 60, "last_active_ts": self.fx.now - 1000, "dev_sockets": {}, "tailscale_bytes": 1000}
        report, _ = WD.evaluate_idle(cfg, state, probes=self.fx.probes())
        self.assertTrue(report["bootGrace"])
        self.assertTrue(report["active"])
        self.assertFalse(report["shouldSuspend"])


class TestWatchdogLifecycleAndCliModes(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.fx = FakeEnvFixture(Path(self._tmp.name))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_idle_accumulation_triggers_suspend_and_dry_run_blocks_it(self) -> None:
        cfg = self.fx.config(idle_timeout_minutes=3.0)
        suspend_calls: List[Sequence[str]] = []

        def fake_suspend(cmd: Sequence[str]) -> int:
            suspend_calls.append(list(cmd))
            return 0

        # Tick 0 (initial baseline): establishes last_active_ts = T0
        out0 = io.StringIO()
        WD.run_watchdog(cfg, probes=self.fx.probes(), suspend_fn=fake_suspend, out=out0)
        self.assertEqual(suspend_calls, [])

        # Tick 1 (+60s): idle 60s / 180s
        self.fx.now += 60
        WD.run_watchdog(cfg, probes=self.fx.probes(), suspend_fn=fake_suspend, out=io.StringIO())
        self.assertEqual(suspend_calls, [])

        # Tick 2 (+120s): idle 120s / 180s
        self.fx.now += 60
        WD.run_watchdog(cfg, probes=self.fx.probes(), suspend_fn=fake_suspend, out=io.StringIO())
        self.assertEqual(suspend_calls, [])

        # Tick 3 (+180s) with --dry-run: does NOT call suspend
        self.fx.now += 60
        out_dry = io.StringIO()
        rc = WD.run_watchdog(cfg, dry_run_flag=True, probes=self.fx.probes(), suspend_fn=fake_suspend, out=out_dry)
        self.assertEqual(rc, 0)
        self.assertIn("dry_run_suspend", out_dry.getvalue())
        self.assertEqual(suspend_calls, [])

        # Tick 4 (+240s) real run: triggers suspend!
        self.fx.now += 60
        out_real = io.StringIO()
        rc = WD.run_watchdog(cfg, probes=self.fx.probes(), suspend_fn=fake_suspend, out=out_real)
        self.assertEqual(rc, 0)
        self.assertIn("action=suspend", out_real.getvalue())
        self.assertEqual(suspend_calls, [["/usr/local/bin/orca-gcp-power", "suspend"]])

    def test_status_json_does_not_mutate_state_or_suspend(self) -> None:
        cfg = self.fx.config(idle_timeout_minutes=5.0)
        initial_state = {
            "last_tick_ts": self.fx.now - 60,
            "last_active_ts": self.fx.now - 600,
            "dev_sockets": {},
            "tailscale_bytes": 1000,
        }
        self.fx.state_file.write_text(json.dumps(initial_state), encoding="utf-8")
        before_raw = self.fx.state_file.read_text(encoding="utf-8")

        suspend_calls: List[Sequence[str]] = []
        buf = io.StringIO()
        rc = WD.run_watchdog(
            cfg,
            status_mode=True,
            json_output=True,
            probes=self.fx.probes(),
            suspend_fn=lambda cmd: (suspend_calls.append(cmd) or 0),
            out=buf,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(suspend_calls, [])
        self.assertEqual(self.fx.state_file.read_text(encoding="utf-8"), before_raw)

        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["shouldSuspend"])
        self.assertEqual(payload["idleSeconds"], 600)
        self.assertEqual(payload["remainingSeconds"], 0)
        self.assertIn("inhibit", payload["signals"])


if __name__ == "__main__":
    unittest.main()
