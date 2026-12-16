"""Exercise the actual portable native caller against isolated local fixtures."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from tools import reference_verify_native as native


class NativeExecutionBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        self.source = self.root / "source"
        self.action = self.source / "actions/reference-verify"
        self.action.mkdir(parents=True)
        (self.source / "tools").mkdir()
        (self.source / "devflow_mapped_read").mkdir()
        (self.source / "devflow_mapped_read/__init__.py").touch()
        self.policy = self.action / "reference-host-policy.toml"
        self.policy.write_bytes(b"fixed policy fixture")
        self.digest = "d" * 64
        self.policy.with_suffix(".sha256").write_text(self.digest, encoding="ascii")
        self.consumer = self.root / "consumer"
        self.temp = self.root / "temporary"
        self.bin = self.root / "bin"
        for path in (self.consumer, self.temp, self.bin):
            path.mkdir()
        self.windows = os.name == "nt"
        suffix = ".exe" if self.windows else ""
        self.git = self.bin / ("git" + suffix)
        self.pwsh = self.bin / ("pwsh" + suffix)
        self.python = self.bin / ("python" + suffix)
        for path in (self.git, self.pwsh, self.python):
            path.touch()
        self.env = {
            "RUNNER_OS": "Windows" if self.windows else "Linux",
            "KNT_VERIFY_SHELL": "pwsh", "GITHUB_ACTIONS": "true",
            "KNT_VERIFY_SOURCE_SHA": "a" * 40, "GITHUB_SHA": "b" * 40,
            "GITHUB_REPOSITORY": "owner/repo", "KNT_VERIFY_ACTION_PATH": str(self.action),
            "GITHUB_WORKSPACE": str(self.consumer), "RUNNER_TEMP": str(self.temp),
            "PATH": str(self.bin), "GH_TOKEN": "not-forwarded", "GITHUB_TOKEN": "not-forwarded",
            "PYTHONPATH": "not-forwarded", "GIT_CONFIG_COUNT": "1",
        }
        self.decision = {"status": "RESOLVED", "mode": "CURRENT",
                         "repository": "kinoko34077/kinotch-repository-base",
                         "repository_id": 1380962239, "channel": "host-entry-v1",
                         "commit": "c" * 40, "tree_sha": "e" * 40}
        self.checkout = self.env["GITHUB_SHA"]
        self.base_head = self.decision["commit"]
        self.base_tree = self.decision["tree_sha"]
        self.calls = []
        self.fail_verify = False
        self.addCleanup(patch.stopall)
        patch.object(native, "__file__", str(self.source / "tools/reference_verify_native.py")).start()
        patch.object(native.sys, "executable", str(self.python)).start()
        patch.object(native.subprocess, "run", side_effect=self._run).start()

    def _run(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        self.assertIs(kwargs["check"], True)
        self.assertEqual(kwargs["cwd"], self.temp)
        self.assertEqual(kwargs["input"], b"")
        env = kwargs["env"]
        for key in ("GH_TOKEN", "GITHUB_TOKEN", "GIT_CONFIG_COUNT"):
            self.assertNotIn(key, env)
        stdout = b""
        if argv[0] == str(self.git):
            self.assertNotIn("PYTHONPATH", env)
            self.assertEqual(env["GIT_CONFIG_NOSYSTEM"], "1")
            self.assertEqual(env["GIT_NO_REPLACE_OBJECTS"], "1")
            self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
            self.assertEqual(Path(env["GIT_CONFIG_GLOBAL"]).read_bytes(), b"")
            for flag in ("--no-replace-objects", "credential.helper=", "http.followRedirects=false",
                         "http.sslVerify=true", "core.autocrlf=false"):
                self.assertIn(flag, argv)
            hooks = next(x.split("=", 1)[1] for x in argv if x.startswith("core.hooksPath="))
            self.assertEqual(list(Path(hooks).iterdir()), [])
            if "rev-parse" in argv:
                if argv[-1] == "HEAD^{tree}":
                    stdout = self.base_tree.encode()
                elif argv[argv.index("-C") + 1] == str(self.consumer):
                    stdout = self.checkout.encode()
                else:
                    stdout = self.base_head.encode()
            if "fetch" in argv:
                self.assertEqual(argv[-2:], ["https://github.com/kinoko34077/kinotch-repository-base.git",
                                            self.decision["commit"]])
                for flag in ("--depth=1", "--no-tags", "--no-recurse-submodules"):
                    self.assertIn(flag, argv)
        elif argv[0] == str(self.python):
            self.assertNotIn("PYTHONPATH", env)
            self.assertEqual(argv[1:3], ["-I", "-B"])
            if argv[3].endswith("reference_host_policy.py"):
                self.assertEqual(argv[argv.index("--channel") + 1], "host-entry-v1")
                self.assertEqual(argv[argv.index("--approved-digest") + 1], self.digest)
                self.assertEqual(argv[argv.index("--policy-revision") + 1], self.digest)
                stdout = json.dumps(self.decision).encode()
            else:
                self.assertTrue(argv[3].endswith("reference_host_stage.py"))
                self.assertEqual(argv[argv.index("--channel") + 1], "stable-v1")
                self.assertEqual(argv[argv.index("--approved-digest") + 1], self.digest)
        else:
            self.assertEqual(argv[0], str(self.pwsh))
            self.assertEqual(argv[-2:], [str(self.consumer), "verification"])
            self.assertTrue(argv[-3].endswith("reference-cli.ps1"))
            self.assertEqual(env["PYTHONDONTWRITEBYTECODE"], "1")
            self.assertTrue((Path(env["PYTHONPATH"]) / "devflow_mapped_read/__init__.py").is_file())
            self.assertFalse(kwargs["capture_output"])
            if self.fail_verify:
                raise subprocess.CalledProcessError(7, argv)
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr=b"")

    def _run_success(self):
        with contextlib.redirect_stdout(io.StringIO()):
            native.run_native_verify(self.env)
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_native_execution_contract_and_cleanup(self):
        self._run_success()
        self.assertEqual(len(self.calls), 9)
        self.assertEqual(self.calls[-1][0][0], str(self.pwsh))
        self.assertEqual(sum("fetch" in args for args, _ in self.calls), 1)

    def test_reject_invalid_context_before_execution(self):
        for change in (
            {"RUNNER_OS": "invalid"}, {"GITHUB_ACTIONS": "false"},
            {"KNT_VERIFY_SOURCE_SHA": "main"}, {"GITHUB_SHA": "main"},
            {"GITHUB_REPOSITORY": "invalid"},
            {"KNT_VERIFY_ACTION_PATH": str(self.consumer)},
            {"GITHUB_WORKSPACE": str(self.temp)},
            {"RUNNER_TEMP": str(self.source)},
        ):
            with self.subTest(change=change), self.assertRaises(native.NativeVerifyError):
                native.run_native_verify(dict(self.env, **change))
        self.assertEqual(self.calls, [])

    def test_reject_candidate_python(self):
        bad = self.consumer / self.python.name
        bad.touch()
        with patch.object(native.sys, "executable", str(bad)), self.assertRaises(native.NativeVerifyError):
            native.run_native_verify(self.env)
        self.assertEqual(self.calls, [])

    def test_reject_checkout_and_policy_digest(self):
        self.checkout = "f" * 40
        with self.assertRaises(native.NativeVerifyError):
            native.run_native_verify(self.env)
        self.assertEqual(len(self.calls), 1)
        self.checkout = self.env["GITHUB_SHA"]
        self.policy.with_suffix(".sha256").write_text("bad", encoding="ascii")
        self.calls.clear()
        with self.assertRaises(native.NativeVerifyError):
            native.run_native_verify(self.env)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_reject_invalid_resolution_before_fetch(self):
        initial = dict(self.decision)
        for field, bad in (("status", "BLOCKED"), ("mode", "OFFLINE"),
                           ("repository", "other/repo"), ("repository_id", 1),
                           ("channel", "other"), ("commit", "main"), ("tree_sha", "bad")):
            self.decision = dict(initial, **{field: bad})
            self.calls.clear()
            with self.subTest(field=field), self.assertRaises(native.NativeVerifyError):
                native.run_native_verify(self.env)
            self.assertEqual(len(self.calls), 2)
            self.assertEqual(list(self.temp.iterdir()), [])

    def test_reject_base_head_or_tree_before_stage(self):
        for bad_head, bad_tree in (("f"*40, self.base_tree), (self.base_head, "f"*40)):
            self.base_head, self.base_tree = bad_head, bad_tree
            self.calls.clear()
            with self.assertRaises(native.NativeVerifyError):
                native.run_native_verify(self.env)
            self.assertFalse(any("reference_host_stage.py" in " ".join(args) for args, _ in self.calls))
            self.assertEqual(list(self.temp.iterdir()), [])
            self.base_head = self.decision["commit"]
            self.base_tree = self.decision["tree_sha"]

    def test_reject_missing_mapper_before_project_execution(self):
        (self.source / "devflow_mapped_read/__init__.py").unlink()
        with self.assertRaises(native.NativeVerifyError):
            native.run_native_verify(self.env)
        self.assertFalse(any(args[0] == str(self.pwsh) for args, _ in self.calls))
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_project_failure_propagates_and_cleans(self):
        self.fail_verify = True
        with patch.dict(native.os.environ, self.env, clear=True):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(native.main(), 1)
        self.assertEqual(err.getvalue().strip(), "Trusted native reference verification failed")
        self.assertEqual(list(self.temp.iterdir()), [])

    @unittest.skipUnless(os.name == "posix" and native.sys.platform.startswith("linux"),
                         "seed host is Linux only")
    def test_seed_host_guards_and_fixed_staging(self):
        (self.source / ".git").mkdir()
        (self.source / ".git/config").write_text("fixture", encoding="utf-8")
        (self.source / "__pycache__").mkdir()
        self.consumer = self.source
        env = dict(self.env, GITHUB_WORKSPACE=str(self.source),
                   GITHUB_REPOSITORY="kinoko34077/devflow",
                   GITHUB_REF="refs/heads/main", DEVFLOW_EVENT_NAME="issues",
                   KNT_VERIFY_SHELL="invalid")
        for change in ({"GITHUB_WORKSPACE": str(self.root)},
                       {"GITHUB_REF": "refs/heads/other"},
                       {"GITHUB_REPOSITORY": "other/repo"},
                       {"DEVFLOW_EVENT_NAME": "push"},
                       {"REPOSITORY_BOOTSTRAP_TOKEN": ""}):
            with self.subTest(change=change), self.assertRaises(native.NativeVerifyError):
                with native.prepared_reference_host(dict(env, **change), for_seed=True):
                    self.fail("invalid seed host was prepared")
        self.assertEqual(self.calls, [])
        with native.prepared_reference_host(env, for_seed=True) as prepared:
            _, pwsh, _, staged, clean, consumer, pin, _, _, engine = prepared
            self.assertEqual(pwsh, self.pwsh)
            self.assertEqual(engine, "pwsh")
            self.assertEqual(pin, env["GITHUB_SHA"])
            self.assertEqual(consumer, self.source)
            self.assertFalse((staged / ".git").exists())
            self.assertFalse((staged / "__pycache__").exists())
            self.assertNotIn("DEVFLOW_TOKEN", clean)
            self.assertIn("--admitted-native-verify", self.calls[-1][0])
        self.assertEqual(list(self.temp.iterdir()), [])

    
    
class DynamicMetadataExecutionTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix" and native.sys.platform.startswith("linux"),
                         "dynamic metadata host is Linux only")
    def test_dynamic_public_host_executes_only_staged_release(self):
        fixture = NativeExecutionBoundaryTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        event = fixture.temp / "event.json"
        env = dict(fixture.env, GITHUB_EVENT_NAME="pull_request", GITHUB_EVENT_PATH=str(event))
        base = fixture.consumer / "trusted-base"
        base.mkdir()
        source = fixture.temp / "staged"
        (source / "tools").mkdir(parents=True)
        for name in ("ci_metadata_edit_gate.py", "control_semantic_postmerge_event.py"):
            (source / "tools" / name).touch()
        receipt = {"status": "RELEASE_SOURCE_STAGED", "checkout_identity_verified": True,
                   "publisher_id": 79015263, "channel": "native-verify-v1",
                   "repository": "kinoko34077/devflow", "repository_id": 1385584542,
                   "commit": "c" * 40, "tree_sha": "d" * 40, "release_id": 1,
                   "approved_policy_digest": "e" * 64, "can_authorize_execution": False}
        run = Mock()
        git = Mock()
        clean = native._clean_environment(env, fixture.temp)
        @contextlib.contextmanager
        def commands(*args):
            yield fixture.temp, run, git, fixture.git, fixture.python, clean
        @contextlib.contextmanager
        def stage(reader, channel, host, git_run):
            self.assertEqual((channel.publisher_id, channel.channel), (79015263, "native-verify-v1"))
            self.assertEqual(channel.required_jobs, ("verify", "mcp-stdio-python311"))
            self.assertIs(git_run, git)
            yield source, receipt
        def write_event(kind, private=False):
            event.write_text(json.dumps({"action": kind,
                "repository": {"private": private, "full_name": env["GITHUB_REPOSITORY"],
                               "default_branch": "main"},
                "pull_request": {"base": {"ref": "main"}}}), encoding="utf-8")
        with patch.object(native, "_prepared_native_commands", side_effect=commands), \
             patch.object(native, "staged_central_policy_release", side_effect=stage) as staged, \
             contextlib.redirect_stdout(io.StringIO()):
            write_event("opened")
            native.run_native_dynamic_metadata(env)
            self.assertEqual(run.call_count, 1)
            self.assertIn(str(source), run.call_args.args[0])
            write_event("edited")
            run.reset_mock()
            native.run_native_dynamic_metadata(env)
            self.assertEqual(run.call_count, 2)
            self.assertEqual(run.call_args_list[0].args[0][3:],
                             [str(source / "tools/ci_metadata_edit_gate.py"), "--base-root", str(base)])
            for call in run.call_args_list:
                self.assertEqual(call.args[0][1:3], ["-I", "-B"])
                self.assertEqual(call.kwargs["environment"]["GITHUB_EVENT_PATH"], str(event))
                for key in ("GH_TOKEN", "GITHUB_TOKEN", "GIT_CONFIG_COUNT", "PYTHONPATH"):
                    self.assertNotIn(key, call.kwargs["environment"])
            run.reset_mock()
            receipt["publisher_id"] = 2
            with self.assertRaises(native.NativeVerifyError):
                native.run_native_dynamic_metadata(env)
            run.assert_not_called()
            receipt["publisher_id"] = 79015263
            run.side_effect = subprocess.CalledProcessError(1, ["fixture"])
            with self.assertRaises(subprocess.CalledProcessError):
                native.run_native_dynamic_metadata(env)
            self.assertEqual(run.call_count, 1)
            run.reset_mock(side_effect=True)
            staged.reset_mock()
            write_event("opened", private=True)
            with self.assertRaises(native.NativeVerifyError):
                native.run_native_dynamic_metadata(env)
            staged.assert_not_called()
            run.assert_not_called()
            write_event("opened")
            with self.assertRaises(native.NativeVerifyError):
                native.run_native_dynamic_metadata(dict(env, KNT_VERIFY_SOURCE_SHA="main"))
            staged.assert_not_called()
