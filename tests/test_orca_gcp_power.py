"""Unit tests for bin/orca-gcp-power."""

from __future__ import annotations

import base64
import importlib.machinery
import importlib.util
import io
import json
import os
import socket
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
POWER_SCRIPT = REPO_ROOT / "bin" / "orca-gcp-power"


def load_power_module():
    loader = importlib.machinery.SourceFileLoader("orca_gcp_power_mod", str(POWER_SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    import sys
    sys.modules[loader.name] = mod
    loader.exec_module(mod)
    return mod


POWER = load_power_module()


def b64url_decode(segment: str) -> bytes:
    pad = "=" * ((4 - len(segment) % 4) % 4)
    return base64.urlsafe_b64decode(segment + pad)


class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start
        self.slept: List[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


class TestConfigLoading(unittest.TestCase):
    def test_load_config_and_env_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.env"
            cfg_path.write_text(
                "\n".join(
                    [
                        "# comment line",
                        "GCP_PROJECT=my-gcp-project",
                        "GCP_ZONE='us-central1-a'",
                        'export GCP_INSTANCE="dev-vm"',
                        "GCP_SA_KEY_FILE=~/sa-key.json # trailing comment",
                        "TAILSCALE_IP=100.64.0.10",
                        "ORCA_PORT=6768",
                        "SSH_PORT=22",
                        "WAKE_TIMEOUT_SECONDS=90",
                    ]
                ),
                encoding="utf-8",
            )
            env = {
                "GCP_INSTANCE": "override-vm",
                "ORCA_PORT": "7000",
            }
            cfg = POWER.load_config(explicit_path=str(cfg_path), env=env)
            self.assertEqual(cfg.gcp_project, "my-gcp-project")
            self.assertEqual(cfg.gcp_zone, "us-central1-a")
            self.assertEqual(cfg.gcp_instance, "override-vm")
            self.assertEqual(cfg.gcp_sa_key_file, os.path.expanduser("~/sa-key.json"))
            self.assertEqual(cfg.tailscale_ip, "100.64.0.10")
            self.assertEqual(cfg.orca_port, 7000)
            self.assertEqual(cfg.ssh_port, 22)
            self.assertEqual(cfg.wake_timeout_seconds, 90)
            self.assertEqual(cfg.operation_timeout_seconds, 240)

    def test_operation_timeout_seconds_from_config_and_env_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.env"
            cfg_path.write_text(
                "GCP_PROJECT=my-gcp-project\n"
                "GCP_ZONE=us-central1-a\n"
                "GCP_INSTANCE=dev-vm\n"
                "GCP_SA_KEY_FILE=/tmp/key.json\n"
                "WAKE_TIMEOUT_SECONDS=90\n"
                "OPERATION_TIMEOUT_SECONDS=300\n",
                encoding="utf-8",
            )
            cfg = POWER.load_config(explicit_path=str(cfg_path), env={})
            self.assertEqual(cfg.wake_timeout_seconds, 90)
            self.assertEqual(cfg.operation_timeout_seconds, 300)

            cfg_env = POWER.load_config(
                explicit_path=str(cfg_path),
                env={"OPERATION_TIMEOUT_SECONDS": "360"},
            )
            self.assertEqual(cfg_env.operation_timeout_seconds, 360)

    def test_missing_required_config_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.env"
            cfg_path.write_text("GCP_PROJECT=my-gcp-project\n", encoding="utf-8")
            with self.assertRaises(POWER.ConfigError):
                POWER.load_config(explicit_path=str(cfg_path), env={})

    def test_env_config_path_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "custom.env"
            cfg_path.write_text(
                "GCP_PROJECT=my-gcp-project\n"
                "GCP_ZONE=us-central1-a\n"
                "GCP_INSTANCE=dev-vm\n"
                "GCP_SA_KEY_FILE=/tmp/key.json\n",
                encoding="utf-8",
            )
            cfg = POWER.load_config(
                explicit_path=None,
                env={"ORCA_GCP_SUSPEND_CONFIG": str(cfg_path)},
                home_dir=Path(tmp),
            )
            self.assertEqual(cfg.config_path, str(cfg_path))
            self.assertEqual(cfg.orca_port, 6768)
            self.assertEqual(cfg.ssh_port, 22)
            self.assertEqual(cfg.wake_timeout_seconds, 120)
            self.assertEqual(cfg.operation_timeout_seconds, 240)


class TestJwtAndOpensslSigning(unittest.TestCase):
    def test_jwt_header_and_claims(self) -> None:
        sa_info = {
            "client_email": "orca-vm-power@my-gcp-project.iam.gserviceaccount.com",
            "private_key": "DUMMY-KEY-FOR-MOCK-SIGNER",
            "private_key_id": "key-id-123",
            "token_uri": "https://oauth2.googleapis.com/token",
        }
        seen_inputs: List[bytes] = []

        def fake_signer(data: bytes, key: str) -> bytes:
            seen_inputs.append(data)
            self.assertEqual(key, "DUMMY-KEY-FOR-MOCK-SIGNER")
            return b"\x01\x02\x03sig"

        jwt_str, token_uri = POWER.build_service_account_jwt(
            sa_info, now=1_700_000_000, signer=fake_signer
        )
        self.assertEqual(token_uri, "https://oauth2.googleapis.com/token")
        parts = jwt_str.split(".")
        self.assertEqual(len(parts), 3)
        header = json.loads(b64url_decode(parts[0]).decode("utf-8"))
        claims = json.loads(b64url_decode(parts[1]).decode("utf-8"))
        sig = b64url_decode(parts[2])

        self.assertEqual(header, {"alg": "RS256", "kid": "key-id-123", "typ": "JWT"})
        self.assertEqual(claims["iss"], sa_info["client_email"])
        self.assertEqual(claims["scope"], "https://www.googleapis.com/auth/compute")
        self.assertEqual(claims["aud"], "https://oauth2.googleapis.com/token")
        self.assertEqual(claims["iat"], 1_700_000_000)
        self.assertEqual(claims["exp"], 1_700_003_600)
        self.assertEqual(sig, b"\x01\x02\x03sig")
        self.assertEqual(seen_inputs[0], f"{parts[0]}.{parts[1]}".encode("ascii"))

    def test_real_openssl_rs256_sign_and_verify(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            priv_path = Path(tmp) / "test-priv.pem"
            pub_path = Path(tmp) / "test-pub.pem"
            sig_path = Path(tmp) / "sig.bin"
            msg_path = Path(tmp) / "msg.txt"

            subprocess.run(
                ["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(priv_path)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            subprocess.run(
                ["openssl", "pkey", "-in", str(priv_path), "-pubout", "-out", str(pub_path)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

            priv_pem = priv_path.read_text(encoding="utf-8")
            sa_info = {
                "client_email": "orca-vm-power@my-gcp-project.iam.gserviceaccount.com",
                "private_key": priv_pem,
            }
            jwt_str, _ = POWER.build_service_account_jwt(sa_info, now=1_700_000_000)
            head, body, sig_b64 = jwt_str.split(".")
            msg_path.write_bytes(f"{head}.{body}".encode("ascii"))
            sig_path.write_bytes(b64url_decode(sig_b64))

            verify = subprocess.run(
                ["openssl", "dgst", "-sha256", "-verify", str(pub_path), "-signature", str(sig_path), str(msg_path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertEqual(verify.returncode, 0, verify.stderr.decode("utf-8", errors="replace"))


class MockGcpBackend:
    """In-memory mock of OAuth2 token endpoint and Compute Engine REST API."""

    def __init__(self, status_sequence: List[str]) -> None:
        self.status_sequence = list(status_sequence)
        self.calls: List[Tuple[str, str]] = []
        self.token_requests = 0
        self.op_polls = 0

    def _current_status(self) -> str:
        if len(self.status_sequence) > 1:
            return self.status_sequence.pop(0)
        return self.status_sequence[0]

    def request(
        self,
        url: str,
        method: str = "GET",
        headers: Optional[Dict[str, str]] = None,
        body: Optional[bytes] = None,
        timeout: float = 30.0,
    ) -> Tuple[int, bytes]:
        self.calls.append((method, url))
        if url == "https://oauth2.googleapis.com/token":
            self.token_requests += 1
            return 200, json.dumps({"access_token": "mock-token-1", "expires_in": 3600}).encode("utf-8")

        assert headers and headers.get("Authorization") == "Bearer mock-token-1"

        if method == "GET" and url.endswith("/instances/dev-vm"):
            payload = {
                "name": "dev-vm",
                "zone": "https://www.googleapis.com/compute/v1/projects/my-gcp-project/zones/us-central1-a",
                "machineType": "https://www.googleapis.com/compute/v1/projects/my-gcp-project/zones/us-central1-a/machineTypes/e2-standard-4",
                "status": self._current_status(),
            }
            return 200, json.dumps(payload).encode("utf-8")

        if method == "POST" and url.endswith("/instances/dev-vm/suspend"):
            return 200, json.dumps({"name": "op-suspend-1", "status": "RUNNING"}).encode("utf-8")
        if method == "POST" and url.endswith("/instances/dev-vm/resume"):
            return 200, json.dumps({"name": "op-resume-1", "status": "RUNNING"}).encode("utf-8")
        if method == "POST" and url.endswith("/instances/dev-vm/start"):
            return 200, json.dumps({"name": "op-start-1", "status": "RUNNING"}).encode("utf-8")
        if method == "POST" and url.endswith("/instances/dev-vm/stop"):
            return 200, json.dumps({"name": "op-stop-1", "status": "RUNNING"}).encode("utf-8")

        if method == "GET" and "/operations/" in url:
            self.op_polls += 1
            op_status = "PENDING" if self.op_polls == 1 else "DONE"
            return 200, json.dumps({"name": url.rsplit("/", 1)[-1], "status": op_status}).encode("utf-8")

        raise AssertionError(f"Unexpected mock request: {method} {url}")


class TestComputeStateMachine(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.key_file = Path(self._tmp.name) / "sa-key.json"
        self.key_file.write_text(
            json.dumps(
                {
                    "client_email": "orca-vm-power@my-gcp-project.iam.gserviceaccount.com",
                    "private_key": "MOCK-PRIVATE-KEY",
                    "token_uri": "https://oauth2.googleapis.com/token",
                }
            ),
            encoding="utf-8",
        )
        self.config = POWER.PowerConfig(
            gcp_project="my-gcp-project",
            gcp_zone="us-central1-a",
            gcp_instance="dev-vm",
            gcp_sa_key_file=str(self.key_file),
            tailscale_ip="100.64.0.10",
            orca_port=6768,
            ssh_port=22,
            wake_timeout_seconds=60,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_client(self, statuses: List[str]) -> Tuple[Any, MockGcpBackend, FakeClock]:
        backend = MockGcpBackend(statuses)
        clock = FakeClock()
        client = POWER.ComputeClient(
            config=self.config,
            http_request=backend.request,
            signer=lambda data, key: b"mock-sig",
            time_fn=clock.time,
            sleep_fn=clock.sleep,
        )
        return client, backend, clock

    def test_status_reports_metadata_and_tcp(self) -> None:
        client, backend, _ = self._make_client(["RUNNING"])
        info = POWER.do_status(client, tcp_check=lambda h, p, t: p == 22)
        self.assertEqual(info["status"], "RUNNING")
        self.assertEqual(info["machineType"], "e2-standard-4")
        self.assertEqual(info["zone"], "us-central1-a")
        self.assertTrue(info["sshReachable"])
        self.assertFalse(info["orcaReachable"])
        self.assertEqual(backend.token_requests, 1)

    def test_suspend_idempotent_when_already_suspended_or_terminated(self) -> None:
        for state in ("SUSPENDED", "TERMINATED"):
            client, backend, _ = self._make_client([state])
            buf = io.StringIO()
            result = POWER.do_suspend(client, wait=True, log=buf)
            self.assertEqual(result, state)
            self.assertFalse(any(m == "POST" and u.endswith("/suspend") for m, u in backend.calls))

    def test_suspend_from_running_with_wait(self) -> None:
        client, backend, _ = self._make_client(["RUNNING"])
        buf = io.StringIO()
        result = POWER.do_suspend(client, wait=True, log=buf)
        self.assertEqual(result, "SUSPENDED")
        self.assertTrue(any(m == "POST" and u.endswith("/suspend") for m, u in backend.calls))
        self.assertGreaterEqual(backend.op_polls, 2)

    def test_resume_from_suspended_and_error_from_terminated(self) -> None:
        client, backend, _ = self._make_client(["SUSPENDED"])
        buf = io.StringIO()
        res = POWER.do_resume(client, wait=True, log=buf)
        self.assertEqual(res, "RUNNING")
        self.assertTrue(any(m == "POST" and u.endswith("/resume") for m, u in backend.calls))

        client2, _, _ = self._make_client(["TERMINATED"])
        with self.assertRaises(POWER.PowerError):
            POWER.do_resume(client2, log=io.StringIO())

    def test_wake_from_running_only_verifies_tcp(self) -> None:
        client, backend, _ = self._make_client(["RUNNING"])
        probes: List[Tuple[str, int]] = []

        def tcp_check(host: str, port: int, timeout: float) -> bool:
            probes.append((host, port))
            return True

        res = POWER.do_wake(client, wait_orca=True, tcp_check=tcp_check, log=io.StringIO())
        self.assertEqual(res["actions"], [])
        self.assertTrue(res["orcaVerified"])
        self.assertEqual(probes, [("100.64.0.10", 22), ("100.64.0.10", 6768)])
        self.assertFalse(any(m == "POST" for m, u in backend.calls if "compute" in u))

    def test_wake_from_suspended_resumes_and_waits_for_tcp(self) -> None:
        client, backend, _ = self._make_client(["SUSPENDED", "RUNNING"])
        attempts = {"ssh": 0}

        def tcp_check(host: str, port: int, timeout: float) -> bool:
            if port == 22:
                attempts["ssh"] += 1
                return attempts["ssh"] >= 2
            return True

        res = POWER.do_wake(client, wait_orca=True, tcp_check=tcp_check, log=io.StringIO(), poll_interval=1.0)
        self.assertEqual(res["actions"], ["resume"])
        self.assertEqual(attempts["ssh"], 2)
        self.assertTrue(any(m == "POST" and u.endswith("/resume") for m, u in backend.calls))

    def test_wake_from_terminated_starts(self) -> None:
        client, backend, _ = self._make_client(["TERMINATED", "RUNNING"])
        res = POWER.do_wake(client, tcp_check=lambda h, p, t: True, log=io.StringIO(), poll_interval=1.0)
        self.assertEqual(res["actions"], ["start"])
        self.assertTrue(any(m == "POST" and u.endswith("/start") for m, u in backend.calls))

    def test_wake_from_staging_and_suspending_transitions(self) -> None:
        client, backend, _ = self._make_client(["STAGING", "STAGING", "RUNNING"])
        res = POWER.do_wake(client, tcp_check=lambda h, p, t: True, log=io.StringIO(), poll_interval=1.0)
        self.assertEqual(res["actions"], [])
        self.assertEqual(res["status"], "RUNNING")

        client2, backend2, _ = self._make_client(["SUSPENDING", "SUSPENDED", "RUNNING"])
        res2 = POWER.do_wake(client2, tcp_check=lambda h, p, t: True, log=io.StringIO(), poll_interval=1.0)
        self.assertEqual(res2["actions"], ["resume"])
        self.assertTrue(any(m == "POST" and u.endswith("/resume") for m, u in backend2.calls))

    def test_start_and_stop_idempotent(self) -> None:
        client, backend, _ = self._make_client(["TERMINATED"])
        self.assertEqual(POWER.do_start(client, wait=True, log=io.StringIO()), "RUNNING")
        self.assertTrue(any(m == "POST" and u.endswith("/start") for m, u in backend.calls))

        client_run, backend_run, _ = self._make_client(["RUNNING"])
        self.assertEqual(POWER.do_start(client_run, wait=False, log=io.StringIO()), "RUNNING")
        self.assertFalse(any(m == "POST" and u.endswith("/start") for m, u in backend_run.calls))

        client_stop, backend_stop, _ = self._make_client(["RUNNING"])
        self.assertEqual(POWER.do_stop(client_stop, wait=True, log=io.StringIO()), "TERMINATED")
        self.assertTrue(any(m == "POST" and u.endswith("/stop") for m, u in backend_stop.calls))

        client_stopped, backend_stopped, _ = self._make_client(["TERMINATED"])
        self.assertEqual(POWER.do_stop(client_stopped, wait=False, log=io.StringIO()), "TERMINATED")
        self.assertFalse(any(m == "POST" and u.endswith("/stop") for m, u in backend_stopped.calls))

    def test_cli_parser_accepts_config_before_or_after_subcommand(self) -> None:
        parser = POWER.build_parser()
        a1 = parser.parse_args(["--config", "/tmp/a.env", "status", "--json"])
        self.assertEqual(a1.config, "/tmp/a.env")
        self.assertTrue(a1.json)
        a2 = parser.parse_args(["status", "--config", "/tmp/b.env", "--json"])
        self.assertEqual(a2.config, "/tmp/b.env")
        self.assertTrue(a2.json)
        a3 = parser.parse_args(["ssh-proxy", "100.64.0.10", "22", "--config", "/tmp/c.env"])
        self.assertEqual(a3.host, "100.64.0.10")
        self.assertEqual(a3.port, 22)
        self.assertEqual(a3.config, "/tmp/c.env")

    def test_suspend_uses_operation_timeout_separately_from_wake_timeout(self) -> None:
        # Simulate a 32+ GiB VM suspend taking ~160s (> WAKE_TIMEOUT_SECONDS=60, < OPERATION_TIMEOUT_SECONDS=240)
        self.config.wake_timeout_seconds = 60
        self.config.operation_timeout_seconds = 240
        clock = FakeClock()
        polls = {"count": 0}

        def slow_suspend_http(url, method="GET", headers=None, body=None, timeout=30.0):
            if url == "https://oauth2.googleapis.com/token":
                return 200, json.dumps({"access_token": "tok", "expires_in": 3600}).encode("utf-8")
            if method == "GET" and url.endswith("/instances/dev-vm"):
                return 200, json.dumps({"name": "dev-vm", "status": "RUNNING"}).encode("utf-8")
            if method == "POST" and url.endswith("/instances/dev-vm/suspend"):
                return 200, json.dumps({"name": "op-slow-suspend", "status": "RUNNING"}).encode("utf-8")
            if method == "GET" and url.endswith("/operations/op-slow-suspend"):
                polls["count"] += 1
                # Finish after 80 polls * 2s = 160s
                status = "DONE" if polls["count"] >= 80 else "RUNNING"
                return 200, json.dumps({"name": "op-slow-suspend", "status": status}).encode("utf-8")
            raise AssertionError(f"Unexpected request: {method} {url}")

        client = POWER.ComputeClient(
            config=self.config,
            http_request=slow_suspend_http,
            signer=lambda data, key: b"sig",
            time_fn=clock.time,
            sleep_fn=clock.sleep,
        )
        res = POWER.do_suspend(client, wait=True, log=io.StringIO())
        self.assertEqual(res, "SUSPENDED")
        self.assertGreaterEqual(sum(clock.slept), 150)

    def test_zone_resource_pool_exhausted_error_formatting(self) -> None:
        for code in ("ZONE_RESOURCE_POOL_EXHAUSTED", "ZONE_RESOURCE_POOL_EXHAUSTED_WITH_DETAILS"):
            clock = FakeClock()

            def exhausted_http(url, method="GET", headers=None, body=None, timeout=30.0):
                if url == "https://oauth2.googleapis.com/token":
                    return 200, json.dumps({"access_token": "tok", "expires_in": 3600}).encode("utf-8")
                if method == "GET" and url.endswith("/instances/dev-vm"):
                    return 200, json.dumps({"name": "dev-vm", "status": "SUSPENDED"}).encode("utf-8")
                if method == "POST" and url.endswith("/instances/dev-vm/resume"):
                    return 200, json.dumps({"name": "op-resume-fail", "status": "RUNNING"}).encode("utf-8")
                if method == "GET" and url.endswith("/operations/op-resume-fail"):
                    return 200, json.dumps(
                        {
                            "name": "op-resume-fail",
                            "status": "DONE",
                            "error": {
                                "errors": [
                                    {
                                        "code": code,
                                        "message": "The zone 'projects/my-gcp-project/zones/us-central1-a' does not have enough resources available to fulfill the request.",
                                    }
                                ]
                            },
                        }
                    ).encode("utf-8")
                raise AssertionError(f"Unexpected request: {method} {url}")

            client = POWER.ComputeClient(
                config=self.config,
                http_request=exhausted_http,
                signer=lambda data, key: b"sig",
                time_fn=clock.time,
                sleep_fn=clock.sleep,
            )
            with self.assertRaises(POWER.GcpApiError) as ctx:
                POWER.do_wake(client, tcp_check=lambda h, p, t: True, log=io.StringIO())
            msg = str(ctx.exception)
            self.assertIn("us-central1-a", msg)
            self.assertIn("dev-vm", msg)
            self.assertIn("lacks capacity", msg)
            self.assertIn("Retry shortly", msg)
            self.assertIn("machine series", msg)
            self.assertIn(code, msg)

    def test_setup_gcp_iam_dry_run_smoke(self) -> None:
        script = REPO_ROOT / "scripts" / "setup-gcp-iam.sh"
        proc = subprocess.run(
            [
                str(script),
                "--project", "my-gcp-project",
                "--zone", "us-central1-a",
                "--instance", "dev-vm",
                "--dry-run",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("orcaVmPowerControl", proc.stdout)
        self.assertIn("projects/my-gcp-project/zones/us-central1-a/instances/dev-vm", proc.stdout)


class TestRelayHalfClose(unittest.TestCase):
    def test_relay_stdio_socket_half_close_safe(self) -> None:
        s_local, s_remote = socket.socketpair()
        in_r, in_w = os.pipe()
        out_r, out_w = os.pipe()

        def remote_echo_server() -> None:
            chunks = []
            while True:
                data = s_remote.recv(4096)
                if not data:
                    break
                chunks.append(data)
            s_remote.sendall(b"ECHO:" + b"".join(chunks))
            s_remote.close()

        t_srv = threading.Thread(target=remote_echo_server, daemon=True)
        t_srv.start()

        t_relay = threading.Thread(
            target=POWER.relay_stdio_socket,
            args=(s_local, in_r, out_w),
            daemon=True,
        )
        t_relay.start()

        os.write(in_w, b"hello-ssh-proxy")
        os.close(in_w)  # trigger stdin EOF -> SHUT_WR half-close

        t_relay.join(timeout=5.0)
        t_srv.join(timeout=5.0)
        self.assertFalse(t_relay.is_alive())

        os.close(out_w)
        received = os.read(out_r, 4096)
        os.close(in_r)
        os.close(out_r)
        s_local.close()

        self.assertEqual(received, b"ECHO:hello-ssh-proxy")


if __name__ == "__main__":
    unittest.main()
