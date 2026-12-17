"""Public-repository hygiene checks: ensure no secrets or private identifiers are tracked."""

from __future__ import annotations

import re
import subprocess
import unittest
from pathlib import Path
from typing import List

REPO_ROOT = Path(__file__).resolve().parent.parent

ALLOWED_EMAIL_DOMAINS = (
    "example.com",
    "example.org",
    "example.net",
    "my-gcp-project.iam.gserviceaccount.com",
)

ALLOWED_IP_PREFIXES = (
    "100.64.0.",
    "127.0.0.",
    "192.0.2.",
    "198.51.100.",
    "203.0.113.",
    "0.0.0.",
)

PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
SA_JSON_KEY_RE = re.compile(r'"type"\s*:\s*"service_account"')
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
TS_NET_RE = re.compile(r"\b([A-Za-z0-9-]+\.)+ts\.net\b", re.IGNORECASE)
IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
GCP_API_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")


def list_repo_files() -> List[Path]:
    """Return tracked + untracked non-ignored files in the repository."""
    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files", "--cached", "--others", "--exclude-standard"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return [REPO_ROOT / line for line in proc.stdout.splitlines() if line.strip()]
    return [
        p
        for p in REPO_ROOT.rglob("*")
        if p.is_file() and ".git" not in p.parts and "__pycache__" not in p.parts
    ]


class TestPublicRepoHygiene(unittest.TestCase):
    def test_gitignore_covers_required_secret_patterns(self) -> None:
        gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        for required in ("*.json", "*.key", "config.env", ".env", "__pycache__/", ".pytest_cache/"):
            self.assertIn(required, gitignore, f".gitignore missing required entry: {required}")

    def test_no_credentials_or_private_host_identifiers(self) -> None:
        violations: List[str] = []
        self_path = Path(__file__).resolve()

        for path in list_repo_files():
            if not path.is_file():
                continue
            rel = path.relative_to(REPO_ROOT)
            # Never track JSON key files
            if path.suffix.lower() in (".json", ".key", ".pem", ".p12"):
                violations.append(f"{rel}: forbidden key/json file extension")
                continue

            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue

            if path.resolve() == self_path:
                # Skip scanning regex literals inside this test file itself
                continue

            if PRIVATE_KEY_RE.search(text):
                violations.append(f"{rel}: contains PEM private key header")
            if SA_JSON_KEY_RE.search(text):
                violations.append(f"{rel}: contains GCP service_account JSON payload")
            if GCP_API_KEY_RE.search(text):
                violations.append(f"{rel}: contains Google API key pattern")

            for match in EMAIL_RE.finditer(text):
                domain = match.group(1).lower()
                if domain not in ALLOWED_EMAIL_DOMAINS:
                    violations.append(f"{rel}: non-placeholder email {match.group(0)}")

            for match in TS_NET_RE.finditer(text):
                host = match.group(0).lower()
                if not host.endswith("example.ts.net"):
                    violations.append(f"{rel}: real Tailscale domain {host}")

            for match in IPV4_RE.finditer(text):
                ip = match.group(0)
                octets = [int(o) for o in ip.split(".")]
                if any(o > 255 for o in octets):
                    continue
                if not any(ip.startswith(prefix) for prefix in ALLOWED_IP_PREFIXES):
                    violations.append(f"{rel}: non-placeholder IPv4 address {ip}")

        self.assertEqual(violations, [], "Hygiene violations found:\n" + "\n".join(violations))


if __name__ == "__main__":
    unittest.main()
