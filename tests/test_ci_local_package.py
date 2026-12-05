import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from tools.ci_local_package import (
    PackageSupplyError, _stage_from_git, package_files, stage_fixed_package,
)
from tools.ci_github_evidence import measure_input_group


@unittest.skipUnless(os.name == "posix" and Path("/usr/bin/git").is_file(),
                     "Linux fixed package supply")
class FixedPackageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.repo = self.root / "git"
        self.repo.mkdir()
        self.git("init", "-q")
        pkg = self.repo / "devflow_mapped_read"
        pkg.mkdir()
        (pkg / "__init__.py").write_text("VALUE = 1\n")
        (pkg / "github_pages.py").write_text("VALUE = 2\n")
        (self.repo / "not-mounted.py").write_text("raise RuntimeError()\n")
        self.commit = self.commit_all()
        self.tree = self.git("rev-parse", "HEAD^{tree}")

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args], check=True,
            capture_output=True, text=True,
        ).stdout.strip()

    def commit_all(self):
        self.git("add", ".")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def test_exact_object_supply_not_worktree(self):
        (self.repo / "devflow_mapped_read/__init__.py").write_text("VALUE = 9\n")
        p = _stage_from_git(self.repo, self.root / "fixed-package", self.commit, self.tree)
        files = package_files(p)
        self.assertEqual(set(files), {"devflow_mapped_read/__init__.py",
                                     "devflow_mapped_read/github_pages.py"})
        self.assertEqual(files["devflow_mapped_read/__init__.py"].read_text(), "VALUE = 1\n")
        self.assertEqual(len(measure_input_group(files)), 64)
        with self.assertRaises(FileExistsError):
            _stage_from_git(self.repo, p.root, self.commit, self.tree)

    def test_tamper_and_extra_entry_denied(self):
        p = _stage_from_git(self.repo, self.root / "fixed-package", self.commit, self.tree)
        files = package_files(p)
        file = files["devflow_mapped_read/github_pages.py"]
        file.chmod(0o600)
        file.write_text("changed")
        file.chmod(0o400)
        with self.assertRaisesRegex(PackageSupplyError, "PACKAGE_BLOB_MISMATCH"):
            package_files(p)
        (p.root / "extra").touch()
        with self.assertRaisesRegex(PackageSupplyError, "PACKAGE_LAYOUT_MISMATCH"):
            package_files(p)

    def test_wrong_tree_and_extra_package_source_denied(self):
        target = self.root / "fixed-package"
        with self.assertRaisesRegex(PackageSupplyError, "PACKAGE_SOURCE_IDENTITY_MISMATCH"):
            _stage_from_git(self.repo, target, self.commit, "a" * 40)
        (self.repo / "devflow_mapped_read/extra.py").touch()
        commit = self.commit_all()
        with self.assertRaisesRegex(PackageSupplyError, "PACKAGE_LAYOUT_MISMATCH"):
            _stage_from_git(self.repo, target, commit, self.git("rev-parse", "HEAD^{tree}"))
        self.assertFalse(target.exists())

    def test_native_denial_never_fetches(self):
        raw = b"fixture policy"
        digest = hashlib.sha256(raw).hexdigest()
        with patch("tools.ci_local_package.resolve_fixed_reference",
                   return_value={"status": "BLOCKED"}) as resolve, patch(
                       "tools.ci_local_package._git") as git:
            with self.assertRaisesRegex(PackageSupplyError, "PACKAGE_SOURCE_NOT_ADMITTED"):
                stage_fixed_package(Mock(), approved_policy=raw, approved_digest=digest,
                                    commit=self.commit, work_root=self.root)
            self.assertEqual(resolve.call_args.kwargs["pinned_commit"], self.commit)
            self.assertEqual(resolve.call_args.kwargs["channel"], "local-ci-package")
            git.assert_not_called()

    def test_fixed_fetch_and_stage(self):
        raw = b"fixture policy"
        digest = hashlib.sha256(raw).hexdigest()
        approved = {"status": "RESOLVED", "repository": "kinoko34077/devflow",
                    "channel": "local-ci-package", "policy_revision": digest,
                    "commit": self.commit, "tree_sha": self.tree}
        with patch("tools.ci_local_package.resolve_fixed_reference", return_value=approved), patch(
                "tools.ci_local_package._git") as git, patch(
                    "tools.ci_local_package._stage_from_git") as stage:
            stage_fixed_package(Mock(), approved_policy=raw, approved_digest=digest,
                                commit=self.commit, work_root=self.root)
            self.assertEqual(git.call_args.args[1:],
                             ("fetch", "--no-tags", "--no-recurse-submodules", "--depth=1",
                              "https://github.com/kinoko34077/devflow.git", self.commit))
            self.assertEqual(stage.call_args.args[1:],
                             (self.root / "fixed-package", self.commit, self.tree))

    def test_unpinned_or_unprotected_root_denied(self):
        with patch("tools.ci_local_package.resolve_fixed_reference") as resolve:
            with self.assertRaisesRegex(PackageSupplyError, "PACKAGE_PIN_REQUIRED"):
                stage_fixed_package(Mock(), approved_policy=b"x", approved_digest="a" * 64,
                                    commit="main", work_root=self.root)
            self.root.chmod(0o755)
            try:
                with self.assertRaisesRegex(PackageSupplyError, "PACKAGE_ROOT_NOT_PROTECTED"):
                    stage_fixed_package(Mock(), approved_policy=b"x", approved_digest="a" * 64,
                                        commit=self.commit, work_root=self.root)
            finally:
                self.root.chmod(0o700)
            resolve.assert_not_called()
