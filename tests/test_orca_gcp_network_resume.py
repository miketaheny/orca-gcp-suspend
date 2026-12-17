"""Unit tests for bin/orca-gcp-network-resume."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
RESUME_SCRIPT = REPO_ROOT / "bin" / "orca-gcp-network-resume"


def _write_exec(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    os.chmod(path, 0o755)


class TestNetworkResumeHook(unittest.TestCase):
    def test_bash_syntax_valid(self) -> None:
        proc = subprocess.run(
            ["bash", "-n", str(RESUME_SCRIPT)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def _run_with_stubs(self, tmpdir: Path, ip_script: str, tailscale_script: str) -> tuple:
        fake_bin = tmpdir / "bin"
        sys_net = tmpdir / "sys_net"
        log_file = tmpdir / "calls.log"
        fake_bin.mkdir(parents=True, exist_ok=True)
        (sys_net / "ens3").mkdir(parents=True, exist_ok=True)
        (sys_net / "lo").mkdir(parents=True, exist_ok=True)
        log_file.write_text("", encoding="utf-8")

        _write_exec(fake_bin / "ip", ip_script)
        _write_exec(fake_bin / "tailscale", tailscale_script)
        _write_exec(
            fake_bin / "systemctl",
            f"#!/usr/bin/env bash\necho \"systemctl $*\" >> \"{log_file}\"\nexit 0\n",
        )
        _write_exec(
            fake_bin / "networkctl",
            f"#!/usr/bin/env bash\necho \"networkctl $*\" >> \"{log_file}\"\nexit 0\n",
        )

        env = os.environ.copy()
        env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
        env["RESUME_SETTLE_SECONDS"] = "0"
        env["RETRY_WAIT_SECONDS"] = "0"
        env["MAX_ATTEMPTS"] = "3"
        env["SYS_NET_DIR"] = str(sys_net)

        proc = subprocess.run(
            [str(RESUME_SCRIPT)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        calls = [line for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        return proc, calls

    def test_healthy_route_and_running_tailscale_noop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc, calls = self._run_with_stubs(
                Path(tmp),
                ip_script="#!/usr/bin/env bash\necho 'default via 192.0.2.1 dev ens3 proto dhcp'\n",
                tailscale_script="#!/usr/bin/env bash\necho '{\"BackendState\": \"Running\"}'\n",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(calls, [])

    def test_missing_route_recovered_by_networkd_and_tailscale_restarted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            counter = tmp_p / "ip_calls"
            counter.write_text("0", encoding="utf-8")
            ip_script = (
                "#!/usr/bin/env bash\n"
                f"n=$(cat \"{counter}\")\n"
                "n=$((n + 1))\n"
                f"echo \"$n\" > \"{counter}\"\n"
                "if [[ \"$n\" -ge 2 ]]; then\n"
                "  echo 'default via 192.0.2.1 dev ens3 proto dhcp'\n"
                "fi\n"
            )
            ts_script = "#!/usr/bin/env bash\necho '{\"BackendState\": \"Starting\"}'\n"
            proc, calls = self._run_with_stubs(tmp_p, ip_script, ts_script)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("systemctl restart systemd-networkd", calls)
            self.assertIn("systemctl restart tailscaled", calls)
            self.assertNotIn("networkctl reconfigure ens3", calls)

    def test_fallback_to_networkctl_reconfigure_on_ens3(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            counter = tmp_p / "ip_calls"
            counter.write_text("0", encoding="utf-8")
            # Call 1 (initial) -> missing; Call 2 (after systemd-networkd) -> missing; Call 3 (after networkctl) -> present
            ip_script = (
                "#!/usr/bin/env bash\n"
                f"n=$(cat \"{counter}\")\n"
                "n=$((n + 1))\n"
                f"echo \"$n\" > \"{counter}\"\n"
                "if [[ \"$n\" -ge 3 ]]; then\n"
                "  echo 'default via 192.0.2.1 dev ens3 proto dhcp'\n"
                "fi\n"
            )
            ts_script = "#!/usr/bin/env bash\necho '{\"BackendState\": \"Running\"}'\n"
            proc, calls = self._run_with_stubs(tmp_p, ip_script, ts_script)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(
                calls,
                [
                    "systemctl restart systemd-networkd",
                    "networkctl reconfigure ens3",
                ],
            )

    def test_exhausted_attempts_returns_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc, calls = self._run_with_stubs(
                Path(tmp),
                ip_script="#!/usr/bin/env bash\nexit 0\n",
                tailscale_script="#!/usr/bin/env bash\necho '{\"BackendState\": \"NoState\"}'\n",
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(calls.count("systemctl restart systemd-networkd"), 3)
            self.assertEqual(calls.count("networkctl reconfigure ens3"), 3)
            self.assertIn("systemctl restart tailscaled", calls)


if __name__ == "__main__":
    unittest.main()
