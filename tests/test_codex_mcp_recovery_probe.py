import os
from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / "tools" / "diagnostics" / "codex_mcp_recovery_probe.py"


class CodexMcpRecoveryProbeTests(unittest.TestCase):
    def test_help_renders_with_windows_cp932_console_encoding(self):
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "cp932"
        env.pop("PYTHONUTF8", None)

        result = subprocess.run(
            [sys.executable, "-B", str(PROBE), "--help"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            encoding="cp932",
            errors="replace",
            timeout=15,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--recovery-window-sec", result.stdout)


if __name__ == "__main__":
    unittest.main()
