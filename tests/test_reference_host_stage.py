import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools.reference_host_stage import ReferenceHostStageError, main, stage_reference_host


class ReferenceHostStageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.profile = b"# admitted profile\r\n"
        for name, data in {
            "base-source/project/src/reference-cli.ps1": b"# admitted CLI",
            "base-source/project/templates/reference-host/reference-host-profile.ps1": self.profile,
            "devflow-source/tools/reference_host_policy.py": b"# admitted resolver",
        }.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.policy = b"# exact policy bytes\r\n"
        self.digest = hashlib.sha256(self.policy).hexdigest()
        self.verify = b"name: Verify\r\n"
        self.args = dict(
            git_executable=Path(sys.executable), python_executable=Path(sys.executable),
            channel="stable-v1", approved_policy=self.policy, approved_digest=self.digest,
            trusted_verify=self.verify,
        )

    def stage(self, **kwargs):
        return stage_reference_host(self.root, **(self.args | kwargs))

    def outputs(self):
        return sorted(p.name for p in self.root.iterdir() if p.is_file())

    def test_exact_material_and_no_overwrite(self):
        result = self.stage()
        self.assertEqual(result.read_bytes(), self.profile)
        self.assertEqual((self.root / "reference-host-policy.toml").read_bytes(), self.policy)
        self.assertEqual((self.root / "verify.yml").read_bytes(), self.verify)
        config = json.loads((self.root / "reference-host-config.json").read_text())
        self.assertEqual(config, {
            "git_executable": str(Path(sys.executable).resolve()),
            "python_executable": str(Path(sys.executable).resolve()),
            "channel": "stable-v1", "policy_revision": self.digest,
        })
        before = {name: (self.root / name).read_bytes() for name in self.outputs()}
        with self.assertRaises(ReferenceHostStageError):
            self.stage(trusted_verify=b"different")
        self.assertEqual(before, {name: (self.root / name).read_bytes() for name in self.outputs()})

    def test_optional_verify_does_not_reuse_stale_file(self):
        stale = self.root / "verify.yml"
        stale.write_bytes(b"existing")
        with self.assertRaises(ReferenceHostStageError):
            self.stage(trusted_verify=None)
        self.assertEqual(self.outputs(), ["verify.yml"])
        stale.unlink()
        self.stage(trusted_verify=None)
        self.assertFalse(stale.exists())

    def test_bad_digest_and_missing_material_fail_before_writes(self):
        with self.assertRaises(ReferenceHostStageError):
            self.stage(approved_digest="0" * 64)
        self.assertEqual(self.outputs(), [])
        with self.assertRaises(ReferenceHostStageError):
            self.stage(trusted_verify=b"  ")
        self.assertEqual(self.outputs(), [])
        (self.root / "devflow-source/tools/reference_host_policy.py").unlink()
        with self.assertRaises(OSError):
            self.stage()
        self.assertEqual(self.outputs(), [])

    def test_partial_stage_cleans_only_its_own_files(self):
        existing_open = Path.open

        def fail_verify(path, *args, **kwargs):
            if path == self.root / "verify.yml":
                raise OSError("fixture write failure")
            return existing_open(path, *args, **kwargs)

        with patch.object(Path, "open", fail_verify):
            with self.assertRaises(OSError):
                self.stage()
        self.assertEqual(self.outputs(), [])
        self.assertTrue((self.root / "base-source/project/src/reference-cli.ps1").is_file())

    def test_symlinked_profile_is_rejected(self):
        profile = self.root / "base-source/project/templates/reference-host/reference-host-profile.ps1"
        target = self.root / "other.ps1"
        target.write_bytes(self.profile)
        profile.unlink()
        try:
            profile.symlink_to(target)
        except OSError:
            self.skipTest("symlink unavailable")
        with self.assertRaises(ReferenceHostStageError):
            self.stage()
        self.assertEqual(self.outputs(), ["other.ps1"])

    def test_cli_admitted_native_verify_only_writes_after_resolution(self):
        policy = self.root / "source-policy.toml"
        policy.write_bytes(self.policy)
        args = [
            "--host-root", str(self.root),
            "--git-executable", sys.executable, "--python-executable", sys.executable,
            "--channel", "stable-v1", "--approved-policy", str(policy),
            "--approved-digest", self.digest, "--admitted-native-verify",
        ]
        with patch("tools.reference_host_stage.GitHubReader.from_env", return_value=object()), \
                patch("tools.reference_host_stage.render_admitted_reference_verify_caller",
                      side_effect=ReferenceHostStageError("not admitted")):
            self.assertEqual(main(args), 1)
        self.assertEqual(self.outputs(), ["source-policy.toml"])
        with patch("tools.reference_host_stage.GitHubReader.from_env", return_value=object()), \
                patch("tools.reference_host_stage.render_admitted_reference_verify_caller",
                      return_value=self.verify) as render:
            self.assertEqual(main(args), 0)
            self.assertEqual(render.call_args.args[1:], (self.policy, self.digest))
        self.assertEqual((self.root / "verify.yml").read_bytes(), self.verify)

    def test_cli_uses_exact_policy_bytes(self):
        policy = self.root / "source-policy.toml"
        verify = self.root / "source-verify.yml"
        policy.write_bytes(self.policy)
        verify.write_bytes(self.verify)
        self.assertEqual(main([
            "--host-root", str(self.root),
            "--git-executable", sys.executable, "--python-executable", sys.executable,
            "--channel", "stable-v1", "--approved-policy", str(policy),
            "--approved-digest", self.digest, "--trusted-verify", str(verify),
        ]), 0)
        self.assertEqual((self.root / "reference-host-policy.toml").read_bytes(), self.policy)
        self.assertEqual((self.root / "verify.yml").read_bytes(), self.verify)


if __name__ == "__main__":
    unittest.main()
