import hashlib
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from dataclasses import replace
import unittest
from unittest.mock import patch

from tools.ci_local_python import (
    LocalVerificationError, PythonVerifyRecipe, run_python_verify,
    verify_materialized_tree, _run, _sandbox, host_profile_files, _HOST_FILES, _HOST_ALIASES,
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
        self.host = root / "host"
        for name in _HOST_FILES:
            path = self.host / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"host fixture")
            path.chmod(0o444)
        for name, target in _HOST_ALIASES.items():
            os.link(self.host / target, self.host / name)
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
                                  {"3.11.18": self.runtime}, host_root=self.host)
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
            side_effect=[(0, b"3.11.18\n", 1), (0, b"Ran 0 tests in 0.0s\n", 2),
                         (0, b"", 3), (0, b"help", 4)],
        ) as run:
            result = run_python_verify(self.repo, self.source, self.tree, self.recipe,
                                       {"3.11.18": self.runtime}, host_root=self.host)
        self.assertFalse(result.all_steps_success)
        self.assertEqual(run.call_count, 4)
        self.assertEqual([(s.step, s.exit_code) for s in result.steps],
                         [("unit", 125), ("compile", 0), ("cli", 0)])

    def test_wrong_runtime_denies_before_tests(self):
        with patch("tools.ci_local_python.os.geteuid", return_value=1000), patch(
            "tools.ci_local_python._run", return_value=(0, b"3.12.16\n", 1),
        ) as run:
            with self.assertRaisesRegex(LocalVerificationError, "RUNTIME_VERSION_UNVERIFIED"):
                run_python_verify(self.repo, self.source, self.tree, self.recipe,
                                  {"3.11.18": self.runtime}, host_root=self.host)
        self.assertEqual(run.call_count, 1)

    def test_git_replacement_cannot_relabel_tree(self):
        # A replacement shares the reviewed workflow but changes source bytes.
        file = self.repo / "src/example.py"
        file.write_text("different\n", encoding="utf-8")
        git(self.repo, "add", ".")
        replacement = git(self.repo, "write-tree")
        self.assertNotEqual(self.tree, replacement)
        git(self.repo, "replace", self.tree, replacement)
        verify_materialized_tree(self.repo, self.source, self.tree, self.workflow)
        (self.source / "src/example.py").write_bytes(file.read_bytes())
        with self.assertRaisesRegex(LocalVerificationError, "MATERIALIZED_BLOB_MISMATCH"):
            verify_materialized_tree(self.repo, self.source, self.tree, self.workflow)

    def test_tree_mode_and_symlink(self):
        file = self.source / "src/example.py"
        file.chmod(0o755)
        with self.assertRaisesRegex(LocalVerificationError, "MATERIALIZED_BLOB_MISMATCH"):
            verify_materialized_tree(self.repo, self.source, self.tree, self.workflow)
        file.chmod(0o644)
        file.unlink()
        file.symlink_to(self.repo / "src/example.py")
        with self.assertRaisesRegex(LocalVerificationError, "UNEXPECTED_MATERIALIZED_ENTRY"):
            verify_materialized_tree(self.repo, self.source, self.tree, self.workflow)
        file.unlink()
        file.write_bytes((self.repo / "src/example.py").read_bytes())
        (self.source / "extra_dir").symlink_to(self.repo, target_is_directory=True)
        with self.assertRaisesRegex(LocalVerificationError, "UNEXPECTED_MATERIALIZED_DIRECTORY"):
            verify_materialized_tree(self.repo, self.source, self.tree, self.workflow)

    def test_root_recipe_and_runtime_denied(self):
        with patch("tools.ci_local_python.os.geteuid", return_value=0), patch(
            "tools.ci_local_python._run",
        ) as run:
            with self.assertRaisesRegex(LocalVerificationError, "UNSUPPORTED_HOST"):
                run_python_verify(self.repo, self.source, self.tree, self.recipe,
                                  {"3.11.18": self.runtime}, host_root=self.host)
            run.assert_not_called()
        with patch("tools.ci_local_python.os.geteuid", return_value=1000), patch(
            "tools.ci_local_python._run",
        ) as run:
            for recipe, runtimes, reason in (
                (replace(self.recipe, timeout_seconds=181), {"3.11.18": self.runtime}, "INVALID_RECIPE"),
                (replace(self.recipe, cli_module="example; false"), {"3.11.18": self.runtime}, "INVALID_RECIPE"),
                (replace(self.recipe, versions=(None,)), {None: self.runtime}, "INVALID_RECIPE"),
                (self.recipe, {}, "INVALID_RECIPE"),
                (self.recipe, {"3.11.18": self.source}, "INVALID_RUNTIME"),
                (self.recipe, {"3.11.18": self.repo}, "INVALID_RUNTIME"),
                (self.recipe, {"3.11.18": self.runtime / "missing"}, "INVALID_HOST_DIRECTORY"),
            ):
                with self.subTest(reason=reason, recipe=recipe):
                    with self.assertRaisesRegex(LocalVerificationError, reason):
                        run_python_verify(self.repo, self.source, self.tree, recipe, runtimes, host_root=self.host)
            run.assert_not_called()

    def test_post_execution_tree_revalidation(self):
        def fake_run(args, argv, deadline):
            if "-c" in argv:
                return 0, b"3.11.18\n", 1
            if "unittest" in argv:
                return 0, b"Ran 1 test in 0.1s\n", 2
            if "--help" in argv:
                (self.source / "src/example.py").write_text("tampered\n")
            return 0, b"", 3
        with patch("tools.ci_local_python.os.geteuid", return_value=1000), patch(
            "tools.ci_local_python._run", side_effect=fake_run,
        ):
            with self.assertRaisesRegex(LocalVerificationError, "MATERIALIZED_BLOB_MISMATCH"):
                run_python_verify(self.repo, self.source, self.tree, self.recipe,
                                  {"3.11.18": self.runtime}, host_root=self.host)

    def test_sandbox_exact_security_arguments(self):
        expected = ["/usr/bin/prlimit", "--cpu=120:125", "--as=1073741824:1073741824",
                    "--fsize=33554432:33554432", "--core=0:0", "--",
                    "/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--new-session",
                    "--cap-drop", "ALL", "--clearenv",
                    "--ro-bind", str(self.host / "usr"), "/usr",
                    "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
                    "--symlink", "usr/bin", "/bin",
                    "--ro-bind", str(self.runtime), "/runtime",
                    "--ro-bind", str(self.source), "/candidate",
                    "--proc", "/proc", "--dev", "/dev", "--size", "268435456", "--tmpfs", "/tmp",
                    "--dir", "/tmp/home", "--dir", "/home",
                    "--setenv", "HOME", "/tmp/home",
                    "--setenv", "PATH", "/runtime/bin:/usr/bin",
                    "--setenv", "PYTHONPATH", "/candidate/src",
                    "--setenv", "PYTHONPYCACHEPREFIX", "/tmp/pycache",
                    "--setenv", "GIT_CONFIG_NOSYSTEM", "1",
                    "--setenv", "GIT_CONFIG_GLOBAL", "/dev/null",
                    "--setenv", "GIT_TERMINAL_PROMPT", "0",
                    "--chdir", "/candidate"]
        self.assertEqual(_sandbox(self.source, self.runtime, self.host), expected)

    def test_child_stdin_environment_and_timeout(self):
        with patch("tools.ci_local_python.subprocess.run") as run:
            run.return_value.returncode = 0
            code, output, _ = _run(["sandbox"], ["--help"], 5)
            self.assertEqual((code, output), (0, b""))
            self.assertEqual(run.call_args.args[0], ["sandbox", "/runtime/bin/python3", "--help"])
            kw = run.call_args.kwargs
            self.assertEqual(kw["stdin"], subprocess.DEVNULL)
            self.assertEqual(kw["env"], {"PATH": "/usr/bin"})
            self.assertEqual(kw["timeout"], 5)
            run.side_effect = subprocess.TimeoutExpired("sandbox", 5)
            code, _, _ = _run(["sandbox"], ["--help"], 5)
            self.assertEqual(code, 124)

    def test_host_profile_rejects_extra_or_writable_files(self):
        self.assertEqual(set(host_profile_files(self.host)),set(_HOST_FILES) | set(_HOST_ALIASES))
        extra=self.host/"usr/bin/unmeasured"
        extra.write_bytes(b"x")
        with self.assertRaisesRegex(LocalVerificationError,"HOST_PROFILE_INVALID_FILE"):
            host_profile_files(self.host)
        extra.unlink()
        f=self.host/"usr/bin/git"
        f.chmod(0o644)
        with self.assertRaisesRegex(LocalVerificationError,"HOST_PROFILE_INVALID_FILE"):
            host_profile_files(self.host)

    def test_host_profile_requires_exact_local_git_transport_alias(self):
        f=self.host/"usr/bin/git-receive-pack"
        f.unlink()
        with self.assertRaisesRegex(LocalVerificationError,"HOST_PROFILE_INCOMPLETE"):
            host_profile_files(self.host)
        f.write_bytes((self.host/"usr/bin/git").read_bytes())
        f.chmod(0o444)
        with self.assertRaisesRegex(LocalVerificationError,"HOST_PROFILE_ALIAS_MISMATCH"):
            host_profile_files(self.host)

    def test_failed_or_timed_out_step_preserves_output_and_independent_checks(self):
        for first_rc in (1, 124):
            with self.subTest(first_rc=first_rc):
                failures = []
                with patch("tools.ci_local_python.os.geteuid", return_value=1000), patch(
                    "tools.ci_local_python._run",
                    side_effect=[(0, b"3.11.18\n", 1), (first_rc, b"unit error", 2),
                                 (1, b"compile error", 3), (0, b"help", 4)],
                ) as run:
                    result = run_python_verify(
                        self.repo, self.source, self.tree, self.recipe,
                        {"3.11.18": self.runtime}, host_root=self.host,
                        failure_sink=lambda *args: failures.append(args))
                self.assertFalse(result.all_steps_success)
                self.assertFalse(result.can_authorize_merge)
                self.assertFalse(result.native_ci)
                self.assertEqual(run.call_count, 4)
                self.assertEqual([(s.step, s.exit_code) for s in result.steps],
                                 [("unit", first_rc), ("compile", 1), ("cli", 0)])
                self.assertEqual(failures, [("3.11.18", "unit", b"unit error"),
                                            ("3.11.18", "compile", b"compile error")])
                self.assertEqual(result.steps[0].output_sha256,
                                 hashlib.sha256(failures[0][2]).hexdigest())
                self.assertEqual(result.steps[1].output_sha256,
                                 hashlib.sha256(failures[1][2]).hexdigest())

    def test_unit_only_executes_no_unrequested_steps(self):
        from dataclasses import replace
        recipe=replace(self.recipe,cli_module=None)
        with patch("tools.ci_local_python.os.geteuid",return_value=1000),patch(
            "tools.ci_local_python._run",side_effect=[(0,b"3.11.18\n",1),(0,b"Ran 2 tests in 0.1s\nOK",2)]
        ) as run:
            result=run_python_verify(self.repo,self.source,self.tree,recipe,
                                      {"3.11.18":self.runtime},host_root=self.host)
        self.assertTrue(result.all_steps_success)
        self.assertEqual([s.step for s in result.steps],["unit"])
        self.assertEqual(run.call_count,2)

    def test_selected_fixed_steps_do_not_report_suite_pass(self):
        from tools.ci_local_python import LocalVerificationError
        selection=(("3.11.18","cli"),("3.11.18","compile"))
        with patch("tools.ci_local_python.os.geteuid",return_value=1000),patch(
            "tools.ci_local_python._run",side_effect=[(0,b"3.11.18\n",1),(0,b"",1),(0,b"help",2)]
        ) as run:
            result=run_python_verify(self.repo,self.source,self.tree,self.recipe,
                {"3.11.18":self.runtime},host_root=self.host,selected_steps=selection)
            self.assertEqual([s.step for s in result.steps],["compile","cli"])
            self.assertFalse(result.all_steps_success)
            self.assertFalse(result.native_ci)
            self.assertEqual(run.call_count,3)
        with patch("tools.ci_local_python._run") as run:
            for invalid in ((),(("3.11.18","unknown"),), (("3.11.18","cli"),)*2):
                with self.assertRaisesRegex(LocalVerificationError,"INVALID_STEP_SELECTION"):
                    run_python_verify(self.repo,self.source,self.tree,self.recipe,
                        {"3.11.18":self.runtime},host_root=self.host,selected_steps=invalid)
            run.assert_not_called()
