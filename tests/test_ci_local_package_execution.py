"""Package-dependent verification is a distinct measured local guarantee."""
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools import ci_local_pr_job as job
from tools import ci_local_python as runner
from tools.ci_local_package import FixedPackage, _blob_sha
from tests.test_ci_local_pr_job import policy, TREE
from tests import test_ci_local_python as fixture

PIN = "a" * 40
SOURCE = "schema_version = 1\n"


def package_policy(**changes):
    fields = dict(schema="local-python-pr-job.v4", source_roots=[],
                  package_commit=PIN, package_policy=SOURCE)
    fields.update(changes)
    return policy(**fields)


def staged(root):
    root.mkdir(mode=0o700)
    inner = root / "devflow_mapped_read"
    inner.mkdir(mode=0o700)
    blobs = []
    for name in ("__init__.py", "github_pages.py"):
        payload = b"# fixture\n"
        path = inner / name
        path.write_bytes(payload)
        path.chmod(0o400)
        blobs.append((name, _blob_sha(payload)))
    return FixedPackage(root, PIN, "b" * 40, tuple(blobs))


class PackagePolicyTests(unittest.TestCase):
    def test_explicit_distinct_guarantee_and_private_scope(self):
        p = package_policy()
        self.assertEqual(p.package_commit, PIN)
        self.assertEqual(p.package_policy, SOURCE.encode())
        self.assertNotEqual(job.guarantee(p), job.guarantee(policy()))
        q = package_policy(source_roots=[".github", "src", "tests"])
        self.assertNotEqual(job.guarantee(p), job.guarantee(q))
        for fields in ({"private": False}, {"package_commit": "main"},
                       {"package_policy": ""}, {"cli_module": None},
                       {"source_roots": ["src", "tests"]},
                       {"source_roots": [".github", "src", "tests", "tests"]}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                package_policy(**fields)

    def test_protected_policy_passed_to_existing_resolver(self):
        p = package_policy()
        with patch.object(job, "stage_fixed_package") as stage, patch.object(
                job, "_package_native_get", return_value={"verified": True}) as get:
            job._stage_policy_package(p, Path("/protected"))
            reader = stage.call_args.args[0]
            self.assertEqual(reader._read("https://api.github.com/repos/kinoko34077/devflow/git/commits/" + PIN),
                             {"verified": True})
            self.assertEqual(get.call_args.args[0], PIN)
            self.assertEqual(stage.call_args.kwargs["approved_policy"], SOURCE.encode())
            self.assertEqual(stage.call_args.kwargs["approved_digest"],
                             hashlib.sha256(SOURCE.encode()).hexdigest())
            self.assertEqual(stage.call_args.kwargs["commit"], PIN)
            self.assertIsNone(job._stage_policy_package(policy(), Path("/protected")))
            self.assertEqual(stage.call_count, 1)

    def test_public_source_reads_reuse_existing_authenticated_gh_get(self):
        prefix = "https://api.github.com/repos/kinoko34077/devflow/"
        valid = ["actions/workflows/123/runs?head_sha=" + PIN + "&event=push&branch=main&per_page=100",
                 "actions/runs/456/jobs?filter=latest&per_page=100",
                 "actions/runs/456", "git/commits/" + PIN]
        with patch.object(job.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = b"{}"
            for suffix in valid:
                self.assertEqual(job._package_native_get(PIN, prefix + suffix), {})
                self.assertEqual(run.call_args.args[0],
                    ["/usr/bin/gh", "api", "--hostname", "github.com", "--method", "GET",
                     "-H", "Accept: application/vnd.github+json",
                     "repos/kinoko34077/devflow/" + suffix])
            for url in [prefix + "issues", prefix + "git/commits/" + "b"*40,
                        prefix + "actions/runs/456?extra=1",
                        prefix + valid[0].replace(PIN, "b"*40),
                        prefix + valid[0] + "&head_sha=" + PIN,
                        prefix + valid[1].replace("latest", "all"),
                        prefix.replace("devflow/", "private/") + valid[2],
                        "https://example.com/" + valid[2]]:
                with self.subTest(url=url), self.assertRaises(ValueError):
                    job._package_native_get(PIN, url)
            self.assertEqual(run.call_count, len(valid))
            run.return_value.returncode = 1
            with self.assertRaisesRegex(job.JobError, "NATIVE_READ_UNAVAILABLE"):
                job._package_native_get(PIN, prefix + valid[2])

    @unittest.skipUnless(os.name == "posix", "local host")
    def test_measured_dependency_and_mutation(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            pkg = staged(root / "pkg")
            with patch.object(job, "host_profile_files", return_value={}), patch.object(
                    job, "measure_execution_input_files") as measure, patch.object(
                    Path, "resolve", autospec=True, side_effect=lambda p, **kw: p):
                job._local_input_measurement(TREE, package_policy(), root, root, pkg)
                deps = measure.call_args.kwargs["dependencies"]
                self.assertEqual(set(deps), {"verified-archives",
                    "fixed-package/devflow_mapped_read/__init__.py",
                    "fixed-package/devflow_mapped_read/github_pages.py"})
                self.assertIn("package", measure.call_args.kwargs["recipe"])
                path = pkg.root / "devflow_mapped_read/github_pages.py"
                path.chmod(0o600)
                path.write_bytes(b"changed")
                path.chmod(0o400)
                with self.assertRaises(ValueError):
                    job._local_input_measurement(TREE, package_policy(), root, root, pkg)
                with self.assertRaisesRegex(job.JobError, "PACKAGE_INPUT_MISMATCH"):
                    job._local_input_measurement(TREE, policy(), root, root, pkg)


@unittest.skipUnless(os.name == "posix" and Path("/usr/bin/git").is_file(), "Linux host")
class PackageMountTests(unittest.TestCase):
    # Reuse the existing exact Git-tree/runtime fixture without copying setup.
    setUp = fixture.LocalVerifyTests.setUp

    def test_unit_only_read_only_mount(self):
        pkg = staged(self.source.parent / "pkg")
        with patch.object(runner.os, "geteuid", return_value=1000), patch.object(
                runner, "_run", side_effect=[(0,b"3.11.18\n",1),
                (0,b"Ran 1 test in 0.1s\n",2),(0,b"",3),(0,b"",4)]) as run:
            result = runner.run_python_verify(self.repo,self.source,self.tree,self.recipe,
                     {"3.11.18": self.runtime},host_root=self.host,fixed_package=pkg)
        self.assertTrue(result.all_steps_success)
        for i, call in enumerate(run.call_args_list):
            args = call.args[0]
            self.assertEqual("/fixed-package" in args, i == 1)
            self.assertEqual(args[args.index("PYTHONPATH")+1],
                             "/candidate/src:/fixed-package" if i == 1 else "/candidate/src")
            if i == 1:
                mount = args.index("/fixed-package")
                self.assertEqual(args[mount-2:mount], ["--ro-bind",str(pkg.root)])
                self.assertIn("PYTHONDONTWRITEBYTECODE",args)
            self.assertIn("--unshare-all",args)
            self.assertIn("--clearenv",args)
