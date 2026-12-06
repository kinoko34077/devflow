"""Central Base candidate preparation never changes an active policy."""
import hashlib
import json
from pathlib import Path
import tempfile
import tomllib
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from tools.devflow_mcp_core import GitHubReader, DevflowMCPError
from tools.reference_policy_candidate import main, propose_base_update

BASE = "kinoko34077/kinotch-repository-base"
HEAD, TREE = "c"*40, "d"*40
BASE_ID = 1380962239
JOBS = ["verify (windows-latest, pwsh)", "verify (ubuntu-latest, pwsh)",
        "verify (windows-latest, powershell)"]


def fixture_policy():
    def row(repo, rid, channel, commit, tree, workflow, path, jobs):
        return (f'\n[[sources]]\nrepository = "{repo}"\nrepository_id = {rid}\n'
                f'channel = "{channel}"\ncommit = "{commit}"\ntree_sha = "{tree}"\n'
                f'branch = "main"\nworkflow_id = {workflow}\nworkflow_path = "{path}"\n'
                f'required_jobs = {json.dumps(jobs)}\n')
    return ("schema_version = 1\n"
            + row(BASE, BASE_ID, "stable-v1", "a"*40, "1"*40, 13,
                  ".github/workflows/verify.yml", JOBS)
            + row(BASE, BASE_ID, "host-entry-v1", "b"*40, "2"*40, 13,
                  ".github/workflows/verify.yml", JOBS)
            + row("kinoko34077/devflow", 1385584542, "native-verify-v1", "f"*40,
                  "e"*40, 14, ".github/workflows/project-sync-tests.yml",
                  ["verify", "mcp-stdio-python311"])).encode()


class ReferencePolicyCandidateTests(unittest.TestCase):
    def setUp(self):
        self.policy = fixture_policy()
        self.heads = [HEAD, HEAD]
        self.tree = TREE
        repo = {"full_name": BASE, "id": BASE_ID}
        self.run = {"id": 42, "workflow_id": 13, "run_attempt": 1,
                    "head_sha": HEAD, "repository": repo, "head_repository": repo,
                    "head_branch": "main", "event": "push",
                    "path": ".github/workflows/verify.yml", "status": "completed",
                    "conclusion": "success", "pull_requests": []}
        self.jobs = [{"id": 101+i, "run_id": 42, "run_attempt": 1,
                      "head_sha": HEAD, "name": name, "status": "completed",
                      "conclusion": "success"} for i, name in enumerate(JOBS)]
        self.calls = []
        self.reader = GitHubReader(transport=self.get)

    def get(self, url, headers):
        path = urlsplit(url).path
        self.calls.append(path)
        prefix = f"/repos/{BASE}/"
        self.assertTrue(path.startswith(prefix))
        suffix = path.removeprefix(prefix)
        if suffix == "branches/main":
            return {"name": "main", "commit": {"sha": self.heads.pop(0)}}
        if suffix == f"git/commits/{HEAD}":
            return {"sha": HEAD, "tree": {"sha": self.tree}}
        if suffix == "actions/workflows/13/runs":
            return {"total_count": 1, "workflow_runs": [self.run]}
        if suffix == "actions/runs/42/jobs":
            return {"total_count": len(self.jobs), "jobs": self.jobs}
        if suffix == "actions/runs/42":
            return self.run
        raise DevflowMCPError("unexpected read")

    def propose(self, policy=None, digest=None):
        raw = self.policy if policy is None else policy
        return propose_base_update(self.reader, raw,
            hashlib.sha256(raw).hexdigest() if digest is None else digest)

    def test_same_native_guarantee_observed_once_and_other_entry_preserved(self):
        r = self.propose()
        self.assertEqual(r["status"], "CANDIDATE", r)
        self.assertFalse(r["can_authorize_execution"])
        self.assertTrue(r["requires_source_revalidation"])
        self.assertEqual(r["policy_sha256"], hashlib.sha256(r["policy"].encode()).hexdigest())
        before, after = tomllib.loads(self.policy.decode()), tomllib.loads(r["policy"])
        self.assertEqual(after["sources"][2], before["sources"][2])
        self.assertEqual(r["policy"].split("[[sources]]")[-1],
                         self.policy.decode().split("[[sources]]")[-1])
        for index in (0, 1):
            expected = dict(before["sources"][index], commit=HEAD, tree_sha=TREE)
            self.assertEqual(after["sources"][index], expected)
        self.assertEqual(self.calls.count(f"/repos/{BASE}/actions/workflows/13/runs"), 1)
        self.assertEqual(self.calls.count(f"/repos/{BASE}/branches/main"), 2)

    def test_bad_digest_duplicate_and_different_guarantees_stop_before_read(self):
        for raw, digest in (
                (self.policy, "0"*64),
                (self.policy.replace(b'channel = "host-entry-v1"',
                                     b'channel = "stable-v1"'), None),
                (self.policy.replace(b"workflow_id = 13", b"workflow_id = 15", 1), None)):
            with self.subTest(raw=raw[:70]):
                self.assertEqual(self.propose(raw, digest)["status"], "HOLD")
        self.assertEqual(self.calls, [])

    def test_unchanged_pin_does_not_start_repeated_native_reads(self):
        raw = self.policy.replace(b"a"*40, HEAD.encode()).replace(b"b"*40, HEAD.encode())
        r = self.propose(raw)
        self.assertEqual(r["status"], "UNCHANGED")
        self.assertFalse(r["can_authorize_execution"])
        self.assertNotIn("policy", r)
        self.assertEqual(self.calls, [f"/repos/{BASE}/branches/main"])

    def test_all_entries_validated_before_unchanged_or_candidate_observation(self):
        for baseline in (self.policy, self.policy.replace(b"a"*40, HEAD.encode()).replace(b"b"*40, HEAD.encode())):
            other = baseline[baseline.rindex(b"[[sources]]"):]
            for raw in (
                    baseline.replace(b'required_jobs = ["verify", "mcp-stdio-python311"]',
                                     b'required_jobs = []'),
                    baseline.replace(b"repository_id = 1385584542", b"repository_id = true"),
                    baseline + b"\nunknown = true\n",
                    baseline + b"\n" + other,
                    baseline.replace(b"repository_id = 1380962239", b"repository_id = true"),
                    baseline.replace(b'schema_version = 1', b'schema_version = true')):
                with self.subTest(raw=raw[-120:]):
                    result = self.propose(raw)
                    self.assertEqual(result["status"], "HOLD")
                    self.assertEqual(result["reason"], "BASELINE_INVALID")
                    self.assertFalse(result["can_authorize_execution"])
                    self.assertEqual(self.calls, [])
                    self.assertNotIn("policy", result)

    def test_native_failure_and_missing_job_do_not_return_policy(self):
        self.run["conclusion"] = "failure"
        r = self.propose()
        self.assertEqual(r["status"], "HOLD")
        self.assertNotIn("policy", r)
        self.run["conclusion"] = "success"
        self.jobs.pop()
        self.heads = [HEAD, HEAD]
        r = self.propose()
        self.assertEqual(r["status"], "HOLD")
        self.assertNotIn("policy", r)

    def test_main_drift_blocks_proposal_after_evidence(self):
        self.heads = [HEAD, "9"*40]
        r = self.propose()
        self.assertEqual(r["reason"], "BASE_HEAD_CHANGED")
        self.assertNotIn("policy", r)

    def test_unsupported_layout_cannot_silently_change_other_fields(self):
        raw = self.policy.replace(b'commit = "a', b"commit = 'a", 1)
        # Single-quoted TOML is valid but not the canonical update format.
        raw = raw.replace(b"a"*40 + b'"\n', b"a"*40 + b"'\n", 1)
        r = self.propose(raw)
        self.assertEqual(r["status"], "HOLD")
        self.assertNotIn("policy", r)

    def test_cli_read_only_candidate_and_no_output_files(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name).resolve()
            path = directory/"policy.toml"
            path.write_bytes(self.policy)
            with patch("tools.reference_policy_candidate.GitHubReader.from_env",
                       return_value=self.reader), patch("builtins.print") as output:
                self.assertEqual(main(["--approved-policy", str(path), "--approved-digest",
                                       hashlib.sha256(self.policy).hexdigest()]), 0)
            value = json.loads(output.call_args.args[0])
            self.assertEqual(value["status"], "CANDIDATE")
            self.assertFalse(value["can_authorize_execution"])
            self.assertEqual(list(directory.iterdir()), [path])
            self.assertEqual(path.read_bytes(), self.policy)


if __name__ == "__main__":
    unittest.main()
