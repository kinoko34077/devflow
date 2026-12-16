import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import tomllib
import tempfile
import unittest
from unittest.mock import Mock, patch

from tools.reference_host_policy import resolve_fixed_reference
from tools.reference_host_stage import (
    ReferenceHostStageError, render_reference_verify_caller,
    render_admitted_reference_verify_caller,
    render_reference_metadata_caller, render_admitted_reference_metadata_caller,
)
from tools import reference_verify_native as native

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

    def test_metadata_caller_uses_fixed_package_and_no_candidate_execution(self):
        sha = "a" * 40
        rendered = render_reference_metadata_caller(sha).decode("utf-8")
        self.assertIn("uses: kinoko34077/devflow/actions/reference-verify@" + sha, rendered)
        self.assertEqual(rendered.count("mode: package-path"), 1)
        self.assertEqual(rendered.count("working-directory: ${{ steps.central.outputs.pythonpath }}"), 2)
        self.assertIn("types: [opened, synchronize, reopened, edited]", rendered)
        self.assertIn("  pr-owner-metadata:", rendered)
        # Guard the exact narrow permission block and the three edited-only
        # steps, not only the absence of one particular write scope.
        self.assertEqual(rendered.count("permissions:"), 1)
        self.assertIn("\npermissions:\n  contents: read\n\njobs:\n", rendered)
        steps = re.split(r"(?m)^      - ", rendered.split("    steps:\n", 1)[1])[1:]
        self.assertEqual(len(steps), 6)
        expected = {
            "Restrict edit admission to the default base lane",
            "Checkout protected base producer declaration",
            "Validate retained native code-check evidence",
        }
        actual = set()
        for step in steps:
            conditions = re.findall(r"(?m)^        if: (.*)$", step)
            if conditions:
                self.assertEqual(conditions, ["github.event.action == 'edited'"])
                self.assertTrue(step.startswith("name: "))
                actual.add(step.splitlines()[0].removeprefix("name: "))
        self.assertEqual(actual, expected)
        self.assertIn("ref: ${{ github.event.pull_request.base.sha }}", rendered)
        self.assertIn("persist-credentials: false", rendered)
        self.assertIn('python -I -B tools/ci_metadata_edit_gate.py --base-root "$GITHUB_WORKSPACE/trusted-base"', rendered)
        self.assertIn("python -E -s -B -m tools.control_semantic_postmerge_event", rendered)
        self.assertEqual(rendered.count("actions/checkout@"), 1)
        self.assertNotIn("path: candidate", rendered)
        self.assertNotIn("pull_request_target", rendered)
        self.assertNotIn("actions: write", rendered)
        self.assertNotIn("continue-on-error", rendered)
        for value in ("main", "latest", "a" * 39, None):
            with self.subTest(value=value), self.assertRaises(ReferenceHostStageError):
                render_reference_metadata_caller(value)

    def test_metadata_caller_requires_admitted_source_and_capability(self):
        policy = (ACTION / "reference-host-policy.toml").read_bytes()
        digest = (ACTION / "reference-host-policy.sha256").read_text().strip()
        entry = next(e for e in tomllib.loads(policy.decode("utf-8"))["sources"]
                     if e["channel"] == "native-verify-v1")
        reader = Mock()
        reader.get_file.return_value = {"sha": "a" * 40}
        evidence = {"status": "NATIVE_SOURCE_CANDIDATE", "tree_sha": entry["tree_sha"],
                    "source_ref": "fixture"}
        with patch("tools.reference_host_policy.read_fixed_source_verification", return_value=evidence):
            self.assertEqual(render_admitted_reference_metadata_caller(reader, policy, digest),
                             render_reference_metadata_caller(entry["commit"]))
            reader.get_file.assert_called_once_with("kinoko34077/devflow",
                                                   ".devflow/native-ci-producer.json",
                                                   ref=entry["commit"])
            reader.get_file.return_value = None
            with self.assertRaises(ReferenceHostStageError):
                render_admitted_reference_metadata_caller(reader, policy, digest)
        reader.reset_mock()
        with self.assertRaises(ReferenceHostStageError):
            render_admitted_reference_metadata_caller(reader, policy, "0" * 64)
        reader.get_file.assert_not_called()

    def test_packaged_policy_digest_and_independent_channel_resolution(self):
        policy = (ACTION / "reference-host-policy.toml").read_bytes()
        digest = (ACTION / "reference-host-policy.sha256").read_text().strip()
        self.assertEqual(hashlib.sha256(policy).hexdigest(), digest)
        sources = tomllib.loads(policy.decode("utf-8"))["sources"]
        repository = "kinoko34077/kinotch-repository-base"
        for channel in ("stable-v1", "host-entry-v1"):
            with self.subTest(channel=channel):
                entries = [entry for entry in sources
                           if entry["repository"] == repository and entry["channel"] == channel]
                self.assertEqual(len(entries), 1)
                entry = entries[0]
                with patch("tools.reference_host_policy.read_fixed_source_verification",
                           return_value={"status": "NATIVE_SOURCE_CANDIDATE",
                                         "tree_sha": entry["tree_sha"],
                                         "source_ref": "fixture"}) as native:
                    reader = object()
                    result = resolve_fixed_reference(
                        reader, policy, digest, repository=repository,
                        channel=channel, policy_revision=digest,
                    )
                    self.assertEqual(result["status"], "RESOLVED")
                    self.assertEqual(result["mode"], "CURRENT")
                    for key in ("repository", "repository_id", "channel", "commit", "tree_sha"):
                        self.assertEqual(result[key], entry[key])
                    native.assert_called_once()
                    actual_reader, required = native.call_args.args
                    self.assertIs(actual_reader, reader)
                    for key in ("repository", "repository_id", "channel", "commit",
                                "branch", "workflow_id", "workflow_path"):
                        self.assertEqual(getattr(required, key), entry[key])
                    self.assertEqual(required.required_jobs, tuple(entry["required_jobs"]))
                    self.assertEqual(required.policy_revision, digest)

    def test_registered_native_caller_uses_current_fixed_evidence(self):
        policy = (ACTION / "reference-host-policy.toml").read_bytes()
        digest = (ACTION / "reference-host-policy.sha256").read_text().strip()
        entry = next(e for e in tomllib.loads(policy.decode("utf-8"))["sources"]
                     if e["repository"] == "kinoko34077/devflow"
                     and e["channel"] == "native-verify-v1")
        self.assertEqual(entry["repository_id"], 1385584542)
        self.assertEqual(entry["required_jobs"], ["verify", "mcp-stdio-python311"])
        self.assertEqual(entry["workflow_path"], ".github/workflows/project-sync-tests.yml")
        reader = object()
        with patch("tools.reference_host_policy.read_fixed_source_verification",
                   return_value={"status": "NATIVE_SOURCE_CANDIDATE",
                                 "tree_sha": entry["tree_sha"], "source_ref": "fixture"}) as evidence:
            self.assertEqual(render_admitted_reference_verify_caller(reader, policy, digest),
                             render_reference_verify_caller(entry["commit"]))
            evidence.assert_called_once()
            actual_reader, required = evidence.call_args.args
            self.assertIs(actual_reader, reader)
            self.assertEqual(required.commit, entry["commit"])
            self.assertEqual(required.channel, "native-verify-v1")
        for observation in ({"status": "UNKNOWN"},
                            {"status": "NATIVE_SOURCE_CANDIDATE", "tree_sha": "f"*40}):
            with patch("tools.reference_host_policy.read_fixed_source_verification",
                       return_value=observation), self.assertRaises(ReferenceHostStageError):
                render_admitted_reference_verify_caller(reader, policy, digest)
        with patch("tools.reference_host_policy.read_fixed_source_verification") as evidence:
            with self.assertRaises(ReferenceHostStageError):
                render_admitted_reference_verify_caller(reader, policy, "0"*64)
            evidence.assert_not_called()

    def test_unapproved_host_fixture_and_wrong_pin_fail_before_native_read(self):
        policy = (ACTION / "reference-host-policy.toml").read_bytes()
        digest = (ACTION / "reference-host-policy.sha256").read_text().strip()
        repository = "kinoko34077/kinotch-repository-base"
        # A policy with only the existing stable source is not an approved host.
        stable_only = (b'schema_version = 1\n\n[[sources]]\n'
                       b'repository = "kinoko34077/kinotch-repository-base"\n'
                       b'repository_id = 1380962239\nchannel = "stable-v1"\n'
                       b'commit = "' + b'a' * 40 + b'"\ntree_sha = "' + b'b' * 40 +
                       b'"\nbranch = "main"\nworkflow_id = 1\n'
                       b'workflow_path = ".github/workflows/verify.yml"\nrequired_jobs = ["verify"]\n')
        fixture_digest = hashlib.sha256(stable_only).hexdigest()

        class NoReader:
            def __getattr__(self, name):
                raise AssertionError("Unapproved host must not query native evidence")

        result = resolve_fixed_reference(
            NoReader(), stable_only, fixture_digest, repository=repository,
            channel="host-entry-v1", policy_revision=fixture_digest,
        )
        self.assertEqual(result, {"status": "BLOCKED", "reason": "REFERENCE_SOURCE_NOT_APPROVED"})
        host = next(entry for entry in tomllib.loads(policy.decode("utf-8"))["sources"]
                    if entry["repository"] == repository and entry["channel"] == "host-entry-v1")
        bad_pin = ("1" if host["commit"][0] == "0" else "0") + host["commit"][1:]
        self.assertEqual(resolve_fixed_reference(
            NoReader(), policy, digest, repository=repository, channel="host-entry-v1",
            policy_revision=digest, pinned_commit=bad_pin,
        ), {"status": "BLOCKED", "reason": "REFERENCE_PIN_NOT_APPROVED"})

    def test_mapper_supply_uses_only_the_fixed_host_for_verification(self):
        env = {"PATH": "/trusted/bin", "HOME": "/home/runner",
               "GITHUB_SHA": "a"*40, "GITHUB_REPOSITORY": "owner/repo",
               "GH_TOKEN": "secret", "GITHUB_TOKEN": "secret",
               "DEVFLOW_GITHUB_TOKEN": "secret", "PYTHONPATH": "/candidate",
               "GIT_CONFIG_COUNT": "1", "SYSTEMROOT": r"C:\Windows"}
        clean = native._clean_environment(env, Path("/temporary"))
        for key in ("GH_TOKEN", "GITHUB_TOKEN", "DEVFLOW_GITHUB_TOKEN",
                    "PYTHONPATH", "GIT_CONFIG_COUNT"):
            self.assertNotIn(key, clean)
        self.assertEqual(clean["PATH"], "/trusted/bin")
        self.assertEqual(clean["SYSTEMROOT"], r"C:\Windows")
        script = (ROOT / "tools/reference_verify_native.py").read_text()
        prefix, invocation = script.split('if not (staged / "devflow_mapped_read/__init__.py").is_file():')
        self.assertIn("tools/reference_host_policy.py", prefix)
        self.assertIn("tools/reference_host_stage.py", prefix)
        self.assertIn("PYTHONPATH=str(staged)", invocation)
        self.assertIn('PYTHONDONTWRITEBYTECODE="1"', invocation)
        self.assertIn('str(base / "project/src/reference-cli.ps1"), str(consumer), "verification"', invocation)

    def test_windows_native_environment_uses_fixed_executable_extensions(self):
        env = {"PATH": r"C:\trusted", "GITHUB_SHA": "a"*40,
               "GITHUB_REPOSITORY": "owner/repo", "RUNNER_OS": "Windows",
               "PATHEXT": ".EXE;.UNTRUSTED", "GH_TOKEN": "secret"}
        clean = native._clean_environment(env, Path("/temporary"))
        self.assertEqual(clean["PATHEXT"], ".COM;.EXE;.BAT;.CMD")
        self.assertNotIn("GH_TOKEN", clean)
        self.assertNotIn("PATHEXT", native._clean_environment(
            dict(env, RUNNER_OS="Linux"), Path("/temporary")))

    def test_native_engine_is_explicit_and_platform_bounded(self):
        self.assertEqual(native._engine_name("Linux", "pwsh"), "pwsh")
        self.assertEqual(native._engine_name("Windows", "pwsh"), "pwsh.exe")
        self.assertEqual(native._engine_name("Windows", "powershell"), "powershell.exe")
        for pair in (("Linux", "powershell"), ("macOS", "pwsh"), ("Windows", "cmd"),
                     ("Windows", "../pwsh"), ("Windows", ""), ("Linux", "PWSh")):
            with self.subTest(pair=pair), self.assertRaises(native.NativeVerifyError):
                native._engine_name(*pair)

    def test_host_binary_lookup_never_uses_candidate_or_relative_path(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            consumer = root / "candidate"
            trusted = root / "trusted"
            consumer.mkdir()
            trusted.mkdir()
            for directory in (consumer, trusted):
                (directory / "git.exe").write_bytes(b"fixture")
            self.assertEqual(native._host_executable("git.exe", str(trusted), (consumer,)),
                             trusted / "git.exe")
            with self.assertRaises(native.NativeVerifyError):
                native._host_executable("git.exe", os.pathsep.join((str(consumer), str(trusted))),
                                        (consumer,))
            with self.assertRaises(native.NativeVerifyError):
                native._host_executable("git.exe", "." + os.pathsep + "relative", (consumer,))

    def test_legacy_package_path_mode_preserves_default_verify(self):
        action = (ACTION / "action.yml").read_text()
        self.assertIn("default: verify", action)
        self.assertIn("if: inputs.mode != 'verify' && inputs.mode != 'dynamic-metadata'", action)
        self.assertIn("if: inputs.mode == 'verify' || inputs.mode == 'dynamic-metadata'", action)
        self.assertIn("if: inputs.mode == 'dynamic-metadata'", action)
        self.assertIn("--dynamic-metadata", action)
        self.assertIn("steps.package-path.outputs.pythonpath", action)
        self.assertIn("package-path.ps1", action)

    def test_dynamic_metadata_caller_keeps_one_job_and_immutable_dispatcher(self):
        sha = "a" * 40
        source = render_reference_metadata_caller(sha, dynamic=True).decode()
        self.assertIn("uses: kinoko34077/devflow/actions/reference-verify@" + sha, source)
        self.assertIn("mode: dynamic-metadata", source)
        self.assertIn("types: [opened, synchronize, reopened, edited]", source)
        self.assertIn("\npermissions:\n  contents: read\n\njobs:\n  pr-owner-metadata:", source)
        self.assertEqual(source.count("if: github.event.action == 'edited'"), 2)
        self.assertIn("ref: ${{ github.event.pull_request.base.sha }}", source)
        self.assertIn("persist-credentials: false", source)
        self.assertNotIn("continue-on-error", source)
        self.assertNotIn("pull_request_target", source)
        self.assertNotIn("mode: package-path", source)

    def test_package_path_native_powershell_contract(self):
        pwsh = shutil.which("pwsh")
        if not pwsh:
            self.skipTest("pwsh unavailable")
        with tempfile.TemporaryDirectory(prefix="reference package ") as tmp:
            root = Path(tmp).resolve()
            action = root / "actions/reference-verify"
            action.mkdir(parents=True)
            script = action / "package-path.ps1"
            shutil.copyfile(ACTION / script.name, script)
            package = root / "devflow_mapped_read"
            package.mkdir()
            for name in ("__init__.py", "github_pages.py"):
                (package / name).write_bytes(b"# fixture")
            output = root / "output"
            env = dict(os.environ, KNT_VERIFY_MODE="package-path",
                       KNT_VERIFY_SOURCE_SHA="a" * 40,
                       GITHUB_OUTPUT=str(output))
            def invoke(**changes):
                output.write_bytes(b"")
                return subprocess.run(
                    [pwsh, "-NoProfile", "-NonInteractive", "-File", str(script)],
                    env=dict(env, **changes), capture_output=True, text=True,
                    # Hosted runner cold-start latency is not the script contract.
                    timeout=60,
                )
            self.assertEqual(invoke().returncode, 0)
            self.assertEqual(output.read_text(), f"pythonpath={root}\n")
            for changes in ({"KNT_VERIFY_MODE": "other"}, {"KNT_VERIFY_SOURCE_SHA": "main"}):
                self.assertNotEqual(invoke(**changes).returncode, 0)
                self.assertEqual(output.read_bytes(), b"")
            (package / "github_pages.py").unlink()
            self.assertNotEqual(invoke().returncode, 0)
            self.assertEqual(output.read_bytes(), b"")

    def test_action_delegates_existing_owner_implementations(self):
        action = (ACTION / "action.yml").read_text()
        script = (ROOT / "tools/reference_verify_native.py").read_text()
        self.assertIn("using: composite", action)
        self.assertNotIn("secrets.", action)
        self.assertIn("github.action_ref", action)
        self.assertIn("inputs.verification-shell", action)
        self.assertIn("python -I -B", action)
        self.assertIn("tools/reference_host_policy.py", script)
        self.assertIn("tools/reference_host_stage.py", script)
        self.assertIn("reference-cli.ps1", script)
        self.assertIn('"--channel", "host-entry-v1"', script)
        self.assertIn('"--channel", "stable-v1"', script)
        self.assertIn("TemporaryDirectory", script)
        self.assertIn('subprocess.run(argv, cwd=temp, env=environment, input=b""', script)
        for ref in re.findall(r"uses:\s*[^@\s]+@([^\s#]+)", action):
            self.assertRegex(ref, r"^[0-9a-f]{40}$")


if __name__ == "__main__":
    unittest.main()
