"""Unit tests for bin/orca-suspend-inhibit."""

from __future__ import annotations

import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
INHIBIT_BIN = REPO_ROOT / "bin" / "orca-suspend-inhibit"


class TestSuspendInhibit(unittest.TestCase):
    def _run(self, args, inhibit_file: Path):
        env = os.environ.copy()
        env["INHIBIT_FILE"] = str(inhibit_file)
        return subprocess.run(
            [str(INHIBIT_BIN), *args],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )

    def test_inhibit_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "run" / "inhibit"

            r_init = self._run(["status"], target)
            self.assertEqual(r_init.returncode, 0)
            self.assertIn("inactive", r_init.stdout)

            # Set duration (45m)
            before = int(time.time())
            r_set = self._run(["45m"], target)
            self.assertEqual(r_set.returncode, 0, r_set.stderr)
            self.assertTrue(target.is_file())
            until = int(target.read_text(encoding="utf-8").strip())
            self.assertGreaterEqual(until, before + 45 * 60 - 2)
            self.assertLessEqual(until, before + 45 * 60 + 5)

            r_stat = self._run(["status"], target)
            self.assertEqual(r_stat.returncode, 0)
            self.assertIn("active", r_stat.stdout)

            # Compound duration (1h30m)
            r_comp = self._run(["1h30m"], target)
            self.assertEqual(r_comp.returncode, 0, r_comp.stderr)
            until2 = int(target.read_text(encoding="utf-8").strip())
            self.assertGreaterEqual(until2, before + 5400 - 2)

            # Forever
            r_for = self._run(["forever"], target)
            self.assertEqual(r_for.returncode, 0)
            self.assertEqual(target.read_text(encoding="utf-8").strip(), "forever")
            r_stat2 = self._run(["status"], target)
            self.assertIn("forever", r_stat2.stdout)

            # Off
            r_off = self._run(["off"], target)
            self.assertEqual(r_off.returncode, 0)
            self.assertFalse(target.exists())

            # Invalid duration fails
            r_bad = self._run(["notaduration"], target)
            self.assertNotEqual(r_bad.returncode, 0)


if __name__ == "__main__":
    unittest.main()
