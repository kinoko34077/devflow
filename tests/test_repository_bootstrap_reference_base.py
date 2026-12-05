import base64
import json
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from tools.reference_seed_provider import make_reference_seed_provider

from tools import repository_bootstrap as rb
from tests.test_repository_bootstrap import request_payload
from tests.test_repository_bootstrap_executor import FakeApi, context
from tests.test_repository_bootstrap_main_protection import ProtectionApi

NAME = "kinoko34077/example-repo"
SPEC = "# Explicit Project specification\n"
# Match the admitted Base's minimal-profile manifest and the persisted
# ten-file seed. Do not declare src/ or tests/ until files exist there.
MANIFEST = {
    "schema_version": 1,
    "project": {"name": "example-repo", "type": "library"},
    "profile": "minimal",
    "runtime": {"modules": []},
    "surfaces": {
        "cli": False, "gui_windows": False, "web": False, "api": False,
        "mcp": False, "agent": False, "library": False,
    },
    "commands": {
        "setup": "", "dev": "", "test": "", "build": "", "verify": "",
        "smoke": "", "deploy": "",
    },
    "paths": {
        "docs": "docs/",
        "actions": "contracts/actions.json",
        "surfaces": "contracts/surfaces.json",
        "defaults": "defaults.json",
    },
}
DEFAULTS = {"schema_version": 1, "packs": {}}


def request(visibility="private", **overrides):
    payload = request_payload()
    payload["repository"]["visibility"] = visibility
    payload["initial_content"]["specification"] = SPEC
    payload["bootstrap"] = {
        "main_protection": "public-only-v1",
        "reference_base": {"manifest": MANIFEST, "defaults": DEFAULTS},
        **overrides,
    }
    return rb.normalize_request(payload, "[REPO CREATE] example-repo")


def fixture_seed(req, _ctx):
    # Deliberately synthetic provider, never installed or executed in GitHub.
    return {
        "AGENTS.md": "# Central entry fixture\n",
        "knt.cmd": "@rem fixture only\n",
        ".github/workflows/verify.yml": "# synthetic trusted Verify fixture\n",
        "project/project.json": json.dumps(req.reference_base["manifest"]),
        "project/defaults.json": json.dumps(req.reference_base["defaults"]),
        "project/docs/INDEX.md": "# Index\n",
        "project/docs/CURRENT_STATE.md": "# Initial state\n",
        "project/docs/SPEC.md": req.specification,
        "project/contracts/actions.json": '{"schema_version":1,"actions":[]}',
        "project/contracts/surfaces.json": '{"schema_version":1,"surfaces":{}}',
    }


class ReferenceBaseBootstrapTests(unittest.TestCase):
    def test_provider_unavailable_before_repository_creation(self):
        repo, devflow = FakeApi(), FakeApi()
        with self.assertRaises(rb.BootstrapFailure) as error:
            rb.BootstrapExecutor(repo, devflow).execute(request(), context())
        self.assertEqual(error.exception.stage, "VALIDATION")
        self.assertFalse(repo.repos)
        self.assertFalse(repo.files)

    def test_reference_adoption_and_exact_retry(self):
        repo, devflow = ProtectionApi(), FakeApi()
        executor = rb.BootstrapExecutor(repo, devflow, reference_seed_provider=fixture_seed)
        req = request()
        first = executor.execute(req, context())
        self.assertEqual(set(fixture_seed(req, context())) - {p for n, p in repo.files if n == NAME}, set())
        self.assertNotIn((NAME, "docs/SPECIFICATION.md"), repo.files)
        self.assertFalse(any(p.startswith(".kinotch/") for n, p in repo.files))
        self.assertEqual(repo.protection_calls, [])
        self.assertEqual(repo.files[(NAME, "project/docs/SPEC.md")], SPEC)
        self.assertIn("project/project.json", devflow.issues["kinoko34077/devflow"][0]["body"])
        before = dict(repo.files)
        second = executor.execute(req, context())
        self.assertEqual(repo.files, before)
        self.assertEqual(first.head_sha, second.head_sha)
        self.assertEqual(len(repo.issues[NAME]), 1)

    def test_public_protection_uses_same_seed_verify(self):
        repo, devflow = ProtectionApi(), FakeApi()
        req = request("public")
        rb.BootstrapExecutor(repo, devflow, reference_seed_provider=fixture_seed).execute(req, context())
        verify = fixture_seed(req, context())[".github/workflows/verify.yml"]
        self.assertEqual(repo.files[(NAME, ".github/workflows/verify.yml")], verify)
        self.assertEqual(repo.protection_payloads[0]["required_status_checks"]["contexts"], ["verify"])
        self.assertLess(repo.events.index(("create_file", "project/project.json")), repo.events.index(("create_file", ".github/workflows/verify.yml")))
        self.assertLess(repo.events.index(("create_file", ".github/workflows/verify.yml")), repo.events.index(("set_branch_protection", "main")))

    def test_invalid_seed_has_no_repository_side_effect(self):
        for mutation in (
            lambda f: f.update({".kinotch/copied.ps1": "forbidden"}),
            lambda f: f.pop("knt.cmd"),
            lambda f: f.pop("project/contracts/actions.json"),
            lambda f: f.update({"project/project.json": '{"project":{"name":"other"}}'}),
            lambda f: f.update({"project/docs/SPEC.md": "# Changed"}),
        ):
            with self.subTest(mutation=mutation):
                repo, devflow = FakeApi(), FakeApi()
                def provider(req, ctx):
                    files = fixture_seed(req, ctx)
                    mutation(files)
                    return files
                with self.assertRaises(rb.BootstrapFailure):
                    rb.BootstrapExecutor(repo, devflow, reference_seed_provider=provider).execute(request(), context())
                self.assertFalse(repo.repos)
                self.assertFalse(repo.files)

    def test_conflicting_existing_reference_seed_preserved(self):
        repo, devflow = ProtectionApi(), FakeApi()
        executor = rb.BootstrapExecutor(repo, devflow, reference_seed_provider=fixture_seed)
        req = request()
        executor.execute(req, context())
        repo.files[(NAME, "AGENTS.md")] = "# Custom\n"
        del repo.files[(NAME, "knt.cmd")]
        before = dict(repo.files)
        with self.assertRaises(rb.BootstrapFailure):
            executor.execute(req, context())
        self.assertEqual(repo.files, before)

    def test_legacy_never_invokes_reference_provider(self):
        repo, devflow = FakeApi(), FakeApi()
        def forbidden(*_args):
            raise AssertionError("legacy path selected reference provider")
        legacy = rb.normalize_request(request_payload(), "[REPO CREATE] example-repo")
        rb.BootstrapExecutor(repo, devflow, reference_seed_provider=forbidden).execute(legacy, context())
        self.assertNotIn((NAME, "AGENTS.md"), repo.files)

    def test_request_cannot_choose_authority_or_other_project(self):
        with self.assertRaises(rb.BootstrapError):
            request(reference_base={"manifest": MANIFEST, "defaults": DEFAULTS, "commit": "a" * 40})
        with self.assertRaises(rb.BootstrapError):
            request(reference_base={"manifest": {"project": {"name": "other"}}, "defaults": DEFAULTS})
        with self.assertRaises(rb.BootstrapError):
            request(devflow_managed=False)

class ReferenceSeedProcessProviderTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.executable = root / "pwsh"
        self.executable.touch()
        self.entry = root / "base-source" / "project" / "src" / "reference-cli.ps1"
        self.entry.parent.mkdir(parents=True)
        self.entry.touch()
        self.host_env = {"PATH": "trusted-host-fixture"}
        self.provider = make_reference_seed_provider(
            self.executable, self.entry, host_env=self.host_env, timeout_seconds=30,
        )

    def result(self, req, **overrides):
        payload = {
            "repository": "kinoko34077/kinotch-repository-base",
            "repository_id": 1380962239,
            "channel": "fixture",
            "policy_revision": "fixture",
            "commit": "a" * 40,
            "mode": "CURRENT",
            "files": fixture_seed(req, context()),
            "doctor_exit_code": 0,
            **overrides,
        }
        return subprocess.CompletedProcess([], 0, json.dumps(payload, ensure_ascii=False).encode("utf-8"), b"")

    @patch("tools.reference_seed_provider.subprocess.run")
    def test_existing_executor_accepts_only_data_from_fixed_host(self, run):
        req = replace(request(), specification="# \u65e5\u672c\r\n2026-12-01T00:00:00Z")
        run.return_value = self.result(req)
        repo, devflow = FakeApi(), FakeApi()
        rb.BootstrapExecutor(repo, devflow, reference_seed_provider=self.provider).execute(req, context())
        self.assertEqual(repo.files[(NAME, "project/docs/SPEC.md")], req.specification)
        args, kwargs = run.call_args
        self.assertEqual(args[0], [str(self.executable), "-NoProfile", "-NonInteractive", "-File", str(self.entry), "--seed"])
        self.assertFalse(kwargs["shell"])
        self.assertEqual(kwargs["cwd"], self.entry.parent)
        self.assertEqual(kwargs["env"], self.host_env)
        self.assertEqual(kwargs["timeout"], 30)
        packet = json.loads(kwargs["input"])
        self.assertEqual(set(packet), {"manifest_b64", "defaults_b64", "specification_b64"})
        decode = lambda key: base64.b64decode(packet[key]).decode("utf-8")
        self.assertEqual(json.loads(decode("manifest_b64")), req.reference_base["manifest"])
        self.assertEqual(json.loads(decode("defaults_b64")), req.reference_base["defaults"])
        self.assertEqual(decode("specification_b64"), req.specification)
        self.assertEqual(repo.files[(NAME, ".github/workflows/verify.yml")], fixture_seed(req, context())[".github/workflows/verify.yml"])

    @patch("tools.reference_seed_provider.subprocess.run")
    def test_wire_rejections_never_create_repository(self, run):
        req = request()
        invalid = (
            self.result(req, mode="OFFLINE"),
            self.result(req, doctor_exit_code=False),
            self.result(req, doctor_exit_code=1),
            self.result(req, commit="not-sha"),
            self.result(req, files={"unexpected": "content"}),
            subprocess.CompletedProcess([], 0, b"not JSON", b""),
            subprocess.CompletedProcess([], 0, b"\xff", b""),
            subprocess.CompletedProcess([], 1, b"{}", b"secret diagnostic"),
        )
        for result in invalid:
            with self.subTest(result=result):
                run.return_value = result
                repo, devflow = FakeApi(), FakeApi()
                with self.assertRaises(rb.BootstrapFailure):
                    rb.BootstrapExecutor(repo, devflow, reference_seed_provider=self.provider).execute(req, context())
                self.assertFalse(repo.repos)
                self.assertFalse(repo.files)
        for error in (subprocess.TimeoutExpired("trusted", 30), subprocess.CalledProcessError(1, "trusted", stderr=b"secret diagnostic")):
            with self.subTest(error=type(error).__name__):
                run.side_effect = error
                repo, devflow = FakeApi(), FakeApi()
                with self.assertRaises(rb.BootstrapFailure) as raised:
                    rb.BootstrapExecutor(repo, devflow, reference_seed_provider=self.provider).execute(req, context())
                self.assertNotIn("secret diagnostic", str(raised.exception))
                self.assertFalse(repo.repos)

    @patch("tools.reference_seed_provider.subprocess.run")
    def test_legacy_and_untrusted_host_configuration_do_not_invoke_process(self, run):
        legacy = rb.normalize_request(request_payload(), "[REPO CREATE] example-repo")
        rb.BootstrapExecutor(FakeApi(), FakeApi(), reference_seed_provider=self.provider).execute(legacy, context())
        with self.assertRaises(rb.BootstrapError):
            make_reference_seed_provider(self.executable, self.entry, host_env={"repository_bootstrap_token": "fixture"}, timeout_seconds=30)
        with self.assertRaises(rb.BootstrapError):
            make_reference_seed_provider(Path("relative"), self.entry, host_env={}, timeout_seconds=30)
        run.assert_not_called()
