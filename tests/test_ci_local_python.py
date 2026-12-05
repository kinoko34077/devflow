import hashlib
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tools.ci_local_python import (
    LocalVerificationError, PythonVerifyRecipe, run_python_verify,
    verify_materialized_tree,
)


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


@unittest.skipUnless(os.name == "posix" and Path("/usr/bin/git").is_file(),
                     "Linux host adapter")
class LocalVerifyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        self.repo = root / "git"
        self.source = root / "source"
        self.runtime = root / "runtime"
        for path in (self.repo, self.source, self.runtime):
            path.mkdir()
        git(self.repo, "init", "-q")
        for name, content in (
            (".github/workflows/verify.yml", b"reviewed recipe\n"),
            ("src/example.py", b"print('help')\n"),
            ("tests/test_example.py", b"import unittest\n"),
        ):
            p = self.repo / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(content)
        git(self.repo, "add", ".")
        self.tree = git(self.repo, "write-tree")
        git(self.repo, "checkout-index", "--all", "--prefix=" + str(self.source) + "/")
        self.workflow = git(self.repo, "rev-parse", self.tree + ":.github/workflows/verify.yml")
        (self.runtime / "bin").mkdir()
        (self.runtime / "bin/python3").touch()
        self.recipe = PythonVerifyRecipe(self.workflow, ("3.11.18",), "example")

    def test_tree_exact_and_negative(self):
        verify_materialized_tree(self.repo, self.source, self.tree, self.workflow)
        with self.assertRaisesRegex(LocalVerificationError, "WORKFLOW_BLOB_MISMATCH"):
            verify_materialized_tree(self.repo, self.source, self.tree, "a" * 40)
        empty = self.source / "src/untracked"
        empty.mkdir()
        with self.assertRaisesRegex(LocalVerificationError, "UNEXPECTED_MATERIALIZED_DIRECTORY"):
            verify_materialized_tree(self.repo, self.source, self.tree, self.workflow)
        empty.rmdir()
        with self.assertRaisesRegex(LocalVerificationError, "TREE_IDENTITY_UNVERIFIED"):
            verify_materialized_tree(self.repo, self.source, self.workflow, self.workflow)
        extra = self.source / "src/untracked.py"
        extra.touch()
        with self.assertRaisesRegex(LocalVerificationError, "UNEXPECTED_MATERIALIZED_ENTRY"):
            verify_materialized_tree(self.repo, self.source, self.tree, self.workflow)
        extra.unlink()
        original = self.source / "src/example.py"
        original.write_text("different", encoding="utf-8")
        with self.assertRaisesRegex(LocalVerificationError, "MATERIALIZED_BLOB_MISMATCH"):
            verify_materialized_tree(self.repo, self.source, self.tree, self.workflow)
        original.unlink()
        with self.assertRaisesRegex(LocalVerificationError, "MATERIALIZED_TREE_INCOMPLETE"):
            verify_materialized_tree(self.repo, self.source, self.tree, self.workflow)

    def test_matrix_fixed_steps_and_no_authority(self):
        with patch("tools.ci_local_python.os.geteuid", return_value=1000), patch(
            "tools.ci_local_python._run",
            side_effect=[(0, b"3.11.18\n", 1), (0, b"Ran 1 test in 0.1s\n", 2),
                         (0, b"", 3), (0, b"help", 4)],
        ) as run:
            r = run_python_verify(self.repo, self.source, self.tree, self.recipe,
                                  {"3.11.18": self.runtime})
        self.assertTrue(r.all_steps_success)
        self.assertFalse(r.can_authorize_merge)
        self.assertFalse(r.native_ci)
        self.assertEqual([x.step for x in r.steps], ["unit", "compile", "cli"])
        self.assertEqual(r.steps[0].tests, 1)
        self.assertEqual(r.steps[2].output_sha256, hashlib.sha256(b"help").hexdigest())
        self.assertIn("--unshare-all", run.call_args.args[0])
        self.assertIn("--clearenv", run.call_args.args[0])
        self.assertEqual(run.call_args.args[1], ["-m", "example", "--help"])

    def test_empty_suite_does_not_pass(self):
        with patch("tools.ci_local_python.os.geteuid", return_value=1000), patch(
            "tools.ci_local_python._run",
            side_effect=[(0, b"3.11.18\n", 1), (0, b"Ran 0 tests in 0.0s\n", 2)],
        ) as run:
            result = run_python_verify(self.repo, self.source, self.tree, self.recipe,
                                       {"3.11.18": self.runtime})
        self.assertFalse(result.all_steps_success)
        self.assertEqual(run.call_count, 2)

    def test_wrong_runtime_denies_before_tests(self):
        with patch("tools.ci_local_python.os.geteuid", return_value=1000), patch(
            "tools.ci_local_python._run", return_value=(0, b"3.12.16\n", 1),
        ) as run:
            with self.assertRaisesRegex(LocalVerificationError, "RUNTIME_VERSION_UNVERIFIED"):
                run_python_verify(self.repo, self.source, self.tree, self.recipe,
                                  {"3.11.18": self.runtime})
        self.assertEqual(run.call_count, 1)
