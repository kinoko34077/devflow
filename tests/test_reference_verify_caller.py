import hashlib
from pathlib import Path
import re
import shutil
import subprocess
import unittest

from tools.reference_host_policy import resolve_fixed_reference
from tools.reference_host_stage import ReferenceHostStageError, render_reference_verify_caller

ROOT = Path(__file__).resolve().parents[1]
ACTION = ROOT / "actions/reference-verify"


class ReferenceVerifyCallerTests(unittest.TestCase):
    def test_existing_native_verify_job_and_checks_are_preserved(self):
        legacy = (ROOT / "templates/bootstrap/verify.yml").read_bytes()
        sha = "a" * 40
        generated = render_reference_verify_caller(sha)
        self.assertTrue(generated.startswith(legacy.rstrip(b"\r\n") + b"\n"))
        self.assertEqual(generated.count(b"kinoko34077/devflow/actions/reference-verify@"), 1)
        self.assertTrue(generated.endswith(sha.encode("ascii") + b"\n"))
        self.assertEqual(re.findall(rb"(?m)^  ([a-zA-Z0-9_-]+):\s*$", generated.split(b"\njobs:\n")[1]), [b"verify"])
        self.assertNotIn(b"pull_request_target", generated)
        self.assertNotIn(b"secrets.", generated)

    def test_only_immutable_approved_source_input_shape(self):
        for bad in ("main", "stable-v1", "a"*39, "a"*40+"\n", "A"*40, "../a", None):
            with self.subTest(bad=bad), self.assertRaises(ReferenceHostStageError):
                render_reference_verify_caller(bad)

    def test_initial_policy_digest_and_unapproved_host_fail_closed(self):
        policy = (ACTION / "reference-host-policy.toml").read_bytes()
        digest = (ACTION / "reference-host-policy.sha256").read_text().strip()
        self.assertEqual(hashlib.sha256(policy).hexdigest(), digest)

        class NoReader:
            def __getattr__(self, name):
                raise AssertionError("Unapproved host must not query native evidence")

        result = resolve_fixed_reference(
            NoReader(), policy, digest,
            repository="kinoko34077/kinotch-repository-base",
            channel="host-entry-v1", policy_revision=digest,
        )
        self.assertEqual(result, {"status": "BLOCKED", "reason": "REFERENCE_SOURCE_NOT_APPROVED"})

    def test_action_delegates_existing_owner_implementations(self):
        action = (ACTION / "action.yml").read_text()
        script = (ACTION / "run.sh").read_text()
        self.assertIn("using: composite", action)
        self.assertNotIn("secrets.", action)
        self.assertIn("github.action_ref", action)
        self.assertIn("tools/reference_host_policy.py", script)
        self.assertIn("tools/reference_host_stage.py", script)
        self.assertIn("reference-cli.ps1", script)
        self.assertIn('"$consumer" verification', script)
        self.assertIn("--channel host-entry-v1", script)
        self.assertIn("--channel stable-v1", script)
        self.assertIn("env -i", script)
        self.assertIn("mktemp -d", script)
        for ref in re.findall(r"uses:\s*[^@\s]+@([^\s#]+)", action):
            self.assertRegex(ref, r"^[0-9a-f]{40}$")
        bash = shutil.which("bash")
        if bash:
            subprocess.run([bash, "-n", str(ACTION / "run.sh")], check=True)


if __name__ == "__main__":
    unittest.main()
