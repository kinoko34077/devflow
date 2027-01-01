import copy
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from tools.ci_github_evidence import (
    ExecutionInputs, ExecutionMeasurementError, FixedSourceRequirement, TrustedExecutionReceipt,
    TrustedLocalExecutionReceipt, assess_local_execution_verification,
    measure_execution_input_files, bind_execution_source_scope,
    read_execution_verification, read_fixed_source_verification,
    read_pr_verification, read_run_verification, read_run_artifact_observation,
    ArtifactProducer, read_retained_artifact_candidate,
    NativeCandidateProducer, read_native_candidate_evidence,
)
from tools.devflow_mcp_core import GitHubReader, DevflowMCPError

REPO = "kinoko34077/testapp"
HEAD = "a" * 40
BASE = "b" * 40
MERGE = "c" * 40
TREE = "d" * 40
PR = {
    "number": 7, "html_url": f"https://github.com/{REPO}/pull/7",
    "state": "open", "merged": False, "merge_commit_sha": MERGE,
    "body": "- Owning-Issue: #1",
    "head": {"sha": HEAD}, "base": {
        "sha": BASE, "ref": "main", "repo": {"full_name": REPO, "default_branch": "main"},
    },
}
COMMIT = {"sha": MERGE, "tree": {"sha": TREE},
          "parents": [{"sha": BASE}, {"sha": HEAD}]}
RUN = {"id": 42, "workflow_id": 13, "run_attempt": 2, "head_sha": HEAD,
       "repository": {"full_name": REPO}, "path": ".github/workflows/ci.yml",
       "event": "pull_request", "status": "completed", "conclusion": "success",
       "pull_requests": [], "head_commit": {"id": HEAD, "tree_id": "e" * 40}}
JOB = {"id": 10, "run_id": 42, "run_attempt": 1, "head_sha": HEAD,
       "name": "verify", "status": "completed", "conclusion": "success"}


class ReaderFixture:
    def __init__(self):
        self.pr = copy.deepcopy(PR)
        self.commit = copy.deepcopy(COMMIT)
        self.branch = {"name": "main", "commit": {"sha": BASE}}
        self.run = copy.deepcopy(RUN)
        self.jobs = {"total_count": 1, "jobs": [copy.deepcopy(JOB)]}
        self.calls = []
        self.run_reads = 0
        self.changed_run = None
        self.workflow_runs = None
        self.failed = set()
        self.reader = GitHubReader(transport=self.get)

    def get(self, url, headers):
        path = urlsplit(url).path
        self.calls.append(path)
        if path in self.failed:
            raise DevflowMCPError("read failed")
        suffix = path.removeprefix("/repos/" + REPO + "/")
        if suffix == "pulls/7":
            return self.pr
        if suffix == "git/commits/" + MERGE:
            return self.commit
        if suffix == "branches/main":
            return self.branch
        if suffix == "actions/workflows/13/runs":
            self.fixed_query = urlsplit(url).query
            return (self.workflow_runs if self.workflow_runs is not None
                    else {"total_count": 1, "workflow_runs": [self.run]})
        if suffix == "actions/runs/42/jobs":
            self.query = urlsplit(url).query
            return self.jobs
        if suffix == "actions/runs/42":
            self.run_reads += 1
            return self.changed_run if self.run_reads > 1 and self.changed_run is not None else self.run
        raise AssertionError(path)

    def read_pr(self):
        return read_pr_verification(self.reader, REPO, 7)

    def read_run(self):
        return read_run_verification(self.reader, REPO, 42)


class NativeEvidenceTests(unittest.TestCase):
    def test_live_metadata_and_candidate_are_separate(self):
        f = ReaderFixture()
        result = f.read_pr()
        self.assertEqual(result["metadata"]["status"], "VALID")
        self.assertEqual(result["candidate"]["tree_sha"], TREE)
        self.assertEqual(result["candidate"]["kind"], "SYNTHETIC_MERGE")
        self.assertIsNone(result["tested_tree"])
        self.assertEqual(len(f.calls), 3)
        self.assertEqual(result["live_base_sha"], BASE)
        original_digest = result["metadata"]["input_digest"]
        f.pr["body"] = "unrelated text"
        edited = f.read_pr()
        self.assertEqual(edited["metadata"]["status"], "INVALID")
        self.assertNotEqual(edited["metadata"]["input_digest"], original_digest)
        self.assertEqual(edited["candidate"], result["candidate"])

    def test_wrong_candidate_parent_cannot_prove_tree(self):
        f = ReaderFixture()
        f.commit["parents"][0]["sha"] = "f" * 40
        r = f.read_pr()
        self.assertEqual(r["candidate"]["reason"], "CANDIDATE_PARENT_MISMATCH")
        self.assertEqual(r["metadata"]["status"], "VALID")

    def test_stale_pr_snapshot_and_matching_merge_parents_are_not_current(self):
        f = ReaderFixture()
        f.branch["commit"]["sha"] = "f" * 40
        r = f.read_pr()
        self.assertEqual(r["candidate"]["reason"], "CANDIDATE_BASE_STALE")
        self.assertEqual(r["live_base_sha"], "f" * 40)
        self.assertEqual(r["metadata"]["status"], "VALID")
        self.assertNotIn("tree_sha", r["candidate"])
        self.assertIsNone(r["tested_tree"])
        self.assertEqual(len(f.calls), 3)

    def test_live_base_unavailable_or_wrong_identity_keeps_metadata(self):
        for branch in ({"name": "other", "commit": {"sha": BASE}},
                       {"name": "main", "commit": {"sha": "bad"}},
                       {"name": "main", "commit": None}, None):
            with self.subTest(branch=branch):
                f = ReaderFixture()
                f.branch = branch
                r = f.read_pr()
                self.assertEqual(r["candidate"]["reason"], "LIVE_BASE_HEAD_UNAVAILABLE")
                self.assertEqual(r["metadata"]["status"], "VALID")
        f = ReaderFixture()
        f.failed.add(f"/repos/{REPO}/branches/main")
        self.assertEqual(f.read_pr()["candidate"]["reason"], "LIVE_BASE_HEAD_UNAVAILABLE")

    def test_branch_name_is_not_a_path_or_tag_alias(self):
        f = ReaderFixture()
        for name in ("../main", "a/../main", "/main", "main/", "", "a//b", "a?b"):
            with self.subTest(name=name), self.assertRaises(DevflowMCPError):
                f.reader.get_branch_head(REPO, name)
        self.assertEqual(f.calls, [])

    def test_branch_with_slash_is_one_encoded_parameter(self):
        observed = []
        def transport(url, headers):
            observed.append(urlsplit(url).path)
            return {"name": "release/v1", "commit": {"sha": BASE}}
        self.assertEqual(GitHubReader(transport=transport).get_branch_head(
            REPO, "release/v1"), BASE)
        self.assertEqual(observed, [f"/repos/{REPO}/branches/release%2Fv1"])

    def test_candidate_failure_preserves_metadata(self):
        f = ReaderFixture()
        f.failed.add(f"/repos/{REPO}/git/commits/{MERGE}")
        r = f.read_pr()
        self.assertEqual(r["candidate"]["status"], "UNKNOWN")
        self.assertEqual(r["metadata"]["status"], "VALID")

    def test_merged_commit_is_not_synthetic(self):
        f = ReaderFixture()
        f.pr.update(state="closed", merged=True)
        f.commit["parents"] = [{"sha": BASE}]
        f.failed.add(f"/repos/{REPO}/branches/main")
        r = f.read_pr()
        self.assertEqual(len(f.calls), 2)
        self.assertEqual(r["candidate"]["kind"], "MERGED_COMMIT")
        self.assertIsNone(r["tested_tree"])

    def test_wrong_pr_repository_rejected(self):
        f = ReaderFixture()
        f.pr["base"]["repo"]["full_name"] = "other/repo"
        self.assertEqual(f.read_pr()["reason"], "PR_IDENTITY_UNPROVEN")
        self.assertEqual(len(f.calls), 1)

    def test_native_run_success_does_not_bind_actual_checkout(self):
        f = ReaderFixture()
        r = f.read_run()
        self.assertEqual(r["native_run_decision"]["action"], "REUSE_CANDIDATE")
        self.assertEqual(r["jobs"][0]["native_decision"]["action"], "REUSE_CANDIDATE")
        self.assertEqual(r["jobs"][0]["attempt"], 1)
        self.assertEqual(r["event_head_tree"], "e" * 40)
        self.assertIsNone(r["tested_tree"])
        self.assertEqual(r["code_equivalence"]["status"], "UNKNOWN")
        self.assertIn("filter=latest", f.query)
        self.assertEqual(len(f.calls), 3)

    def test_current_attempt_drift(self):
        f = ReaderFixture()
        f.changed_run = dict(f.run, run_attempt=3)
        r = f.read_run()
        self.assertEqual(r["reason"], "RUN_CHANGED_DURING_READ")
        self.assertNotIn("native_run_decision", r)
        self.assertEqual(r["jobs"], [])

    def test_non_success_and_active_are_not_success(self):
        for status, conclusion, action in (
            ("completed", "failure", "RUN"), ("completed", "skipped", "RUN"),
            ("completed", "cancelled", "RUN"), ("in_progress", None, "WAIT"),
        ):
            with self.subTest(status=status, conclusion=conclusion):
                f = ReaderFixture()
                f.run.update(status=status, conclusion=conclusion)
                f.jobs["jobs"][0].update(status=status, conclusion=conclusion)
                r = f.read_run()
                self.assertEqual(r["native_run_decision"]["action"], action)
                self.assertEqual(r["jobs"][0]["native_decision"]["action"], action)

    def test_invalid_and_partial_job_inventory(self):
        for changes in ({"total_count": 2}, {"total_count": True}, {"jobs": None}):
            with self.subTest(changes=changes):
                f = ReaderFixture()
                f.jobs.update(changes)
                r = f.read_run()
                self.assertEqual(r["status"], "PARTIAL")
                self.assertEqual(r["job_coverage"], "UNKNOWN")
                self.assertEqual(r["jobs"], [])
        for changes in ({"head_sha": BASE}, {"run_id": 43}, {"run_attempt": 3}):
            f = ReaderFixture()
            f.jobs["jobs"][0].update(changes)
            r = f.read_run()
            self.assertEqual(r["reason"], "JOB_IDENTITY_UNPROVEN")
            self.assertEqual(r["jobs"], [])

    def test_duplicate_job_id_rejected_but_distinct_matrix_jobs_allowed(self):
        f = ReaderFixture()
        f.jobs["total_count"] = 2
        f.jobs["jobs"].append(copy.deepcopy(JOB))
        self.assertEqual(f.read_run()["reason"], "JOB_IDENTITY_UNPROVEN")
        f.jobs["jobs"][1]["id"] = 11
        self.assertEqual(len(f.read_run()["jobs"]), 2)

    def test_read_failure_is_local(self):
        f = ReaderFixture()
        f.failed.add(f"/repos/{REPO}/actions/runs/42/jobs")
        r = f.read_run()
        self.assertEqual(r["status"], "PARTIAL")
        self.assertEqual(r["run"]["id"], 42)
        self.assertNotIn("native_run_decision", r)

    def test_invalid_identifiers_no_read(self):
        f = ReaderFixture()
        for value in (0, True, "42", -1):
            with self.assertRaises(DevflowMCPError):
                f.reader.get_action_run(REPO, value)
            with self.assertRaises(DevflowMCPError):
                f.reader.get_pull_request(REPO, value)
            with self.assertRaises(DevflowMCPError):
                f.reader.get_latest_action_jobs(REPO, value)
        with self.assertRaises(DevflowMCPError):
            f.reader.get_git_commit(REPO, "../main")
        self.assertEqual(f.calls, [])


class ExecutionInputMeasurementTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.groups = {}
        for group in ("recipe", "environment", "dependencies", "policy"):
            path = self.root / group
            path.write_bytes(group.encode("ascii"))
            self.groups[group] = {group: path}

    def measure(self):
        return measure_execution_input_files(TREE, **self.groups)

    def test_measured_policy_binds_canonical_source_scope(self):
        baseline = self.measure()
        def scoped(paths):
            return measure_execution_input_files(TREE, **self.groups, source_scope_paths=paths)
        result = scoped(("src",))
        self.assertEqual(result, replace(baseline, policy_sha256=bind_execution_source_scope(
            baseline.policy_sha256, ("src",))))
        self.assertNotEqual(result.policy_sha256, baseline.policy_sha256)
        self.assertEqual(result, scoped(("src/child", "src", "src")))
        self.assertNotEqual(result.policy_sha256, scoped(("src/child",)).policy_sha256)
        self.groups["policy"]["policy"].write_bytes(b"changed policy")
        self.assertNotEqual(result.policy_sha256, scoped(("src",)).policy_sha256)
        for paths in ((), ("../src",), ("C:/src",)):
            with self.subTest(paths=paths), self.assertRaises(ExecutionMeasurementError):
                scoped(paths)

    def test_actual_file_bytes_and_logical_names_determine_identity(self):
        initial = self.measure()
        self.assertTrue(initial.valid())
        dep = self.groups["dependencies"]["dependencies"]
        moved = self.root / "other-location"
        moved.write_bytes(dep.read_bytes())
        moved.chmod(dep.stat().st_mode & 0o777)
        self.groups["dependencies"]["dependencies"] = moved
        self.assertEqual(initial, self.measure())
        moved.write_bytes(b"Dependencies")  # same size, different actual bytes
        changed = self.measure()
        self.assertNotEqual(changed.dependencies_sha256, initial.dependencies_sha256)
        self.assertEqual(changed.recipe_sha256, initial.recipe_sha256)
        self.assertEqual(changed.environment_sha256, initial.environment_sha256)
        self.assertEqual(changed.policy_sha256, initial.policy_sha256)
        moved.write_bytes(dep.read_bytes())
        self.groups["dependencies"] = {"renamed-input": moved}
        self.assertNotEqual(self.measure().dependencies_sha256, initial.dependencies_sha256)

    def test_each_group_changes_independently_and_order_is_irrelevant(self):
        initial = self.measure()
        for group, files in self.groups.items():
            path = files[group]
            raw = path.read_bytes()
            path.write_bytes(raw + b"!")
            with self.subTest(group=group):
                self.assertEqual(self.measure(), replace(
                    initial, **{group + "_sha256": getattr(self.measure(), group + "_sha256")}
                ))
                self.assertNotEqual(self.measure(), initial)
            path.write_bytes(raw)
        files = self.groups["recipe"]
        files["second"] = self.groups["policy"]["policy"]
        first = self.measure()
        self.groups["recipe"] = dict(reversed(list(files.items())))
        self.assertEqual(self.measure(), first)

    @unittest.skipUnless(os.name == "posix", "POSIX file mode semantics")
    def test_executable_mode_changes_identity(self):
        original = self.measure()
        path = self.groups["recipe"]["recipe"]
        path.chmod((path.stat().st_mode & 0o777) ^ 0o100)
        self.assertNotEqual(self.measure().recipe_sha256, original.recipe_sha256)

    def test_missing_relative_directory_and_empty_input_are_rejected(self):
        for invalid in ({}, {" ": self.root / "recipe"},
                        {"file": Path("relative")}, {"file": self.root},
                        {"file": self.root / "missing"}):
            self.groups["recipe"] = invalid
            with self.subTest(invalid=invalid), self.assertRaises(ExecutionMeasurementError):
                self.measure()
        with self.assertRaises(ExecutionMeasurementError):
            measure_execution_input_files("invalid", **self.groups)

    @unittest.skipUnless(os.name == "posix", "portable symlink creation")
    def test_symlink_is_not_a_measured_regular_file(self):
        link = self.root / "link"
        link.symlink_to(self.root / "recipe")
        self.groups["recipe"] = {"file": link}
        with self.assertRaises(ExecutionMeasurementError):
            self.measure()

    def test_file_identity_change_during_measurement_is_rejected(self):
        actual = (self.root / "recipe").stat()
        other = (self.root / "policy").stat()
        with patch("tools.ci_github_evidence.os.fstat", side_effect=[actual, other]):
            with self.assertRaisesRegex(ExecutionMeasurementError, "EXECUTION_INPUT_CHANGED"):
                self.measure()


class ExecutionEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.f = ReaderFixture()
        self.now = datetime(2026, 11, 25, tzinfo=timezone.utc)
        self.inputs = ExecutionInputs(TREE, "1" * 64, "2" * 64, "3" * 64, "4" * 64)
        # The fixture stands in for a protected collector. The REST event head
        # deliberately differs from the actual tested checkout.
        self.receipt = TrustedExecutionReceipt(
            REPO, "code-verification", 42, 13, RUN["path"], RUN["event"],
            HEAD, 10, "verify", 1, MERGE, self.inputs,
            "trusted-host:fixture", self.now + timedelta(hours=1),
        )

    def read(self, required=None, receipt="default", outcome_scope="workflow"):
        return read_execution_verification(
            self.f.reader, REPO, "code-verification",
            self.inputs if required is None else required,
            self.receipt if receipt == "default" else receipt, now=self.now,
            outcome_scope=outcome_scope,
        )

    def test_exact_job_and_actual_checkout_bind_measured_identity(self):
        result = self.read()
        self.assertEqual(result["status"], "OBSERVED")
        self.assertEqual(result["tested_tree"], TREE)
        self.assertEqual(result["checkout_sha"], MERGE)
        self.assertEqual(result["decision"]["action"], "REUSE_CANDIDATE")
        self.assertTrue(result["requires_source_revalidation"])
        self.assertEqual(len(self.f.calls), 4)

    def read_scoped(self, *, required=None, receipt="default", source_blob="e" * 40,
                    target_blob="e" * 40, target_tree="f" * 40, truncated=False,
                    paths=("src",), target_sha=BASE, policy_digest="4" * 64):
        scoped_inputs = replace(self.inputs, policy_sha256=bind_execution_source_scope(
            "4" * 64, ("src",)))
        required = replace(scoped_inputs, tree_sha="f" * 40) if required is None else required
        receipt = replace(self.receipt, inputs=scoped_inputs) if receipt == "default" else receipt
        commits = {
            MERGE: {"sha": MERGE, "tree": {"sha": TREE}},
            BASE: {"sha": BASE, "tree": {"sha": target_tree}},
        }

        def get_commit(repository, sha):
            return commits[sha]

        def get_tree(repository, sha):
            blob = source_blob if sha == TREE else target_blob
            return {"sha": sha, "truncated": truncated, "tree": [
                {"path": "src", "mode": "040000", "type": "tree", "sha": blob},
            ]}

        with patch.object(self.f.reader, "get_git_commit", side_effect=get_commit), \
                patch.object(self.f.reader, "get_git_tree", side_effect=get_tree):
            return read_execution_verification(
                self.f.reader, REPO, "code-verification", required, receipt,
                now=self.now, source_scope_paths=paths, target_checkout_sha=target_sha,
                source_scope_policy_sha256=policy_digest,
            )

    def test_scoped_identity_reuses_only_closed_source_dimension(self):
        result = self.read_scoped()
        self.assertEqual(result["decision"]["action"], "REUSE_CANDIDATE")
        self.assertEqual(result["tested_tree"], TREE)
        self.assertEqual(result["target_tree"], "f" * 40)
        self.assertEqual(result["target_scope_sha256"], result["tested_scope_sha256"])
        self.assertFalse(result["can_skip_verification"])
        self.assertEqual(self.read_scoped(target_blob="a" * 40)["decision"]["action"], "RUN")
        # Without explicit protected scope, whole-tree mismatch remains RUN.
        self.assertEqual(self.read(required=replace(self.inputs, tree_sha="f" * 40))
                         ["decision"]["action"], "RUN")

    def test_scoped_identity_preserves_other_dimensions_and_native_result(self):
        scoped = replace(self.inputs, policy_sha256=bind_execution_source_scope(
            "4" * 64, ("src",)))
        for field in ("recipe_sha256", "environment_sha256", "dependencies_sha256"):
            with self.subTest(field=field):
                required = replace(scoped, tree_sha="f" * 40, **{field: "9" * 64})
                self.assertEqual(self.read_scoped(required=required)["decision"]["action"], "RUN")
        self.assertEqual(self.read_scoped(receipt=self.receipt)["decision"]["action"], "RUN")
        self.assertEqual(self.read_scoped(receipt=replace(self.receipt, inputs=scoped, valid_until=self.now))
                         ["decision"]["action"], "RUN")
        self.f.jobs["jobs"][0]["conclusion"] = "failure"
        self.assertEqual(self.read_scoped()["decision"]["action"], "RUN")

    def test_scope_policy_binding_uses_canonical_paths(self):
        digest = "4" * 64
        self.assertEqual(bind_execution_source_scope(digest, ("src",)),
                         bind_execution_source_scope(digest, ("src/child", "src", "src")))
        self.assertNotEqual(bind_execution_source_scope(digest, ("src",)),
                            bind_execution_source_scope(digest, ("src/child",)))
        self.assertEqual(self.read_scoped(paths=("src/child", "src"))["decision"]["action"],
                         "REUSE_CANDIDATE")
        for status_pair in (("UNKNOWN", "OBSERVED"), ("OBSERVED", "UNKNOWN")):
            with self.subTest(status_pair=status_pair), patch(
                    "tools.ci_github_evidence.read_scoped_tree_identity",
                    side_effect=[{"status": status_pair[0], "tree_sha": TREE,
                                  "scope_sha256": "1"*64},
                                 {"status": status_pair[1], "tree_sha": "f"*40,
                                  "scope_sha256": "1"*64}]):
                self.assertEqual(self.read_scoped()["reason"], "EXECUTION_SOURCE_SCOPE_UNPROVEN")

    def test_scoped_identity_fails_closed_on_unknown_or_unbound_evidence(self):
        for changes, reason in (
            ({"paths": ()}, "EXECUTION_SOURCE_SCOPE_INVALID"),
            ({"target_sha": None}, "EXECUTION_SOURCE_SCOPE_INVALID"),
            ({"paths": ("../src",)}, "EXECUTION_SOURCE_SCOPE_INVALID"),
            ({"paths": ("src/child",)}, "EXECUTION_SOURCE_SCOPE_POLICY_MISMATCH"),
            ({"policy_digest": "9" * 64}, "EXECUTION_SOURCE_SCOPE_POLICY_MISMATCH"),
            ({"policy_digest": None}, "EXECUTION_SOURCE_SCOPE_INVALID"),
            ({"truncated": True}, "EXECUTION_SOURCE_SCOPE_UNPROVEN"),
            ({"target_tree": "a" * 40}, "EXECUTION_TARGET_TREE_MISMATCH"),
            ({"receipt": replace(self.receipt, inputs=replace(self.inputs, tree_sha="a" * 40))},
             "EXECUTION_CHECKOUT_TREE_MISMATCH"),
            ({"receipt": None}, "TRUSTED_EXECUTION_RECEIPT_UNAVAILABLE"),
        ):
            with self.subTest(changes=changes):
                result = self.read_scoped(**changes)
                self.assertEqual(result["reason"], reason)
                self.assertEqual(result["decision"]["action"], "HOLD")
                self.assertIsNone(result["tested_tree"])

    def test_absent_or_untyped_receipt_is_not_inferred_from_success(self):
        for receipt in (None, {"run_id": 42, "tested_tree": TREE}):
            result = self.read(receipt=receipt)
            self.assertEqual(result["status"], "UNKNOWN")
            self.assertIsNone(result["tested_tree"])
            self.assertEqual(result["decision"]["action"], "HOLD")
        self.assertEqual(self.f.calls, [])

    def test_all_code_input_dimensions_must_match(self):
        for field, value in (
            ("tree_sha", "f" * 40), ("recipe_sha256", "f" * 64),
            ("environment_sha256", "f" * 64), ("dependencies_sha256", "f" * 64),
            ("policy_sha256", "f" * 64),
        ):
            with self.subTest(field=field):
                result = self.read(required=replace(self.inputs, **{field: value}))
                self.assertEqual(result["decision"]["action"], "RUN")
                self.assertEqual(result["tested_tree"], TREE)
        self.assertEqual(self.read(required=replace(self.inputs, recipe_sha256="unknown"))
                         ["status"], "UNKNOWN")

    def test_invalid_or_mismatched_run_job_or_guarantee_cannot_bind(self):
        for changes in (
            {"repository": "other/repo"}, {"guarantee": "metadata"},
            {"job_id": True}, {"job_id": 99}, {"job_attempt": 2},
            {"job_name": "different"}, {"workflow_id": 14},
            {"event_head_sha": BASE}, {"workflow_path": "other.yml"},
            {"event": "push"}, {"source_ref": ""}, {"checkout_sha": "../main"},
        ):
            with self.subTest(changes=changes):
                r = self.read(receipt=replace(self.receipt, **changes))
                self.assertEqual(r["status"], "UNKNOWN")
                self.assertIsNone(r["tested_tree"])
                self.assertEqual(r["decision"]["action"], "HOLD")

    def test_native_commit_tree_must_match_receipt_not_event_head(self):
        self.f.commit["tree"]["sha"] = "f" * 40
        r = self.read()
        self.assertEqual(r["reason"], "EXECUTION_CHECKOUT_TREE_MISMATCH")
        self.assertIsNone(r["tested_tree"])

    def test_missing_commit_or_partial_latest_attempt_is_unknown(self):
        self.f.failed.add(f"/repos/{REPO}/git/commits/{MERGE}")
        self.assertEqual(self.read()["reason"], "EXECUTION_CHECKOUT_UNAVAILABLE")
        self.f.failed.clear()
        self.f.jobs["total_count"] = 2
        self.assertEqual(self.read()["reason"], "NATIVE_EXECUTION_EVIDENCE_UNKNOWN")

    def test_expiry_and_native_nonsuccess_do_not_reuse(self):
        self.assertEqual(self.read(receipt=replace(self.receipt, valid_until=self.now))
                         ["decision"]["action"], "RUN")
        for status, conclusion, action in (
            ("completed", "failure", "RUN"), ("completed", "skipped", "RUN"),
            ("completed", "cancelled", "RUN"), ("in_progress", None, "WAIT"),
        ):
            with self.subTest(status=status, conclusion=conclusion):
                self.f.jobs["jobs"][0].update(status=status, conclusion=conclusion)
                self.assertEqual(self.read()["decision"]["action"], action)
        self.f.jobs["jobs"][0].update(status="completed", conclusion="success")
        self.f.run.update(status="completed", conclusion="failure")
        self.assertEqual(self.read()["decision"]["action"], "RUN")



    def test_independent_success_survives_other_job_failure_or_interruption(self):
        receipt = replace(self.receipt, outcome_scope="independent_job")
        for status, conclusion in (
            ("completed", "failure"), ("completed", "cancelled"),
            ("completed", "timed_out"), ("in_progress", None),
        ):
            with self.subTest(status=status, conclusion=conclusion):
                self.f.run.update(status=status, conclusion=conclusion)
                result = self.read(receipt=receipt, outcome_scope="independent_job")
                self.assertEqual(result["decision"]["action"], "REUSE_CANDIDATE")
                self.assertEqual(result["native_job_outcome"], "success")
                self.assertEqual(result["native_run_outcome"], conclusion or status)
                self.assertEqual(result["outcome_scope"], "independent_job")
                self.assertFalse(result["can_skip_verification"])
                self.assertFalse(result["can_authorize_merge"])
                self.assertTrue(result["requires_source_revalidation"])
                self.assertNotEqual(self.read()["decision"]["action"], "REUSE_CANDIDATE")

    def test_independence_requires_both_trusted_sides(self):
        independent = replace(self.receipt, outcome_scope="independent_job")
        for required_scope, receipt, reason in (
            ("independent_job", self.receipt, "EXECUTION_OUTCOME_SCOPE_MISMATCH"),
            ("workflow", independent, "EXECUTION_OUTCOME_SCOPE_MISMATCH"),
            ("independent_job", replace(self.receipt, outcome_scope=True),
             "EXECUTION_OUTCOME_SCOPE_MISMATCH"),
            ("unknown", self.receipt, "EXECUTION_OUTCOME_SCOPE_INVALID"),
            (True, independent, "EXECUTION_OUTCOME_SCOPE_INVALID"),
            ("independent_job", None, "TRUSTED_EXECUTION_RECEIPT_UNAVAILABLE"),
        ):
            with self.subTest(required_scope=required_scope, receipt=receipt):
                result = self.read(receipt=receipt, outcome_scope=required_scope)
                self.assertEqual(result["reason"], reason)
                self.assertEqual(result["decision"]["action"], "HOLD")
                self.assertIsNone(result["tested_tree"])
        self.assertEqual(self.f.calls, [])

    def test_independent_job_never_reuses_unsuccessful_or_unproven_result(self):
        receipt = replace(self.receipt, outcome_scope="independent_job")
        self.f.run.update(status="completed", conclusion="failure")
        for conclusion in ("failure", "cancelled", "skipped", "timed_out", "neutral", None):
            with self.subTest(conclusion=conclusion):
                self.f.jobs["jobs"][0].update(status="completed", conclusion=conclusion)
                self.assertEqual(self.read(receipt=receipt, outcome_scope="independent_job")
                                 ["decision"]["action"], "RUN")
        self.f.jobs["jobs"][0].update(status="in_progress", conclusion=None)
        self.assertEqual(self.read(receipt=receipt, outcome_scope="independent_job")
                         ["decision"]["action"], "RUN")
        self.f.run.update(status="in_progress", conclusion=None)
        self.assertEqual(self.read(receipt=receipt, outcome_scope="independent_job")
                         ["decision"]["action"], "WAIT")
        self.f.jobs["jobs"][0].update(status="completed", conclusion="success")
        for status, conclusion in (("queued", None), ("unknown", None),
                                   ("completed", None), ("completed", "unexpected")):
            with self.subTest(status=status, conclusion=conclusion):
                self.f.run.update(status=status, conclusion=conclusion)
                self.assertEqual(self.read(receipt=receipt, outcome_scope="independent_job")
                                 ["decision"]["action"], "RUN")

    def test_independent_job_preserves_identity_freshness_and_latest_attempt(self):
        receipt = replace(self.receipt, outcome_scope="independent_job")
        self.f.run.update(status="completed", conclusion="failure")
        for field, value in (("tree_sha", "f" * 40), ("recipe_sha256", "f" * 64),
                             ("environment_sha256", "f" * 64), ("dependencies_sha256", "f" * 64),
                             ("policy_sha256", "f" * 64)):
            with self.subTest(field=field):
                result = self.read(required=replace(self.inputs, **{field: value}),
                                   receipt=receipt, outcome_scope="independent_job")
                self.assertEqual(result["decision"]["action"], "RUN")
        self.assertEqual(self.read(receipt=replace(receipt, valid_until=self.now),
                                   outcome_scope="independent_job")["decision"]["action"], "RUN")
        self.assertEqual(self.read(receipt=replace(receipt, job_attempt=2),
                                   outcome_scope="independent_job")["decision"]["action"], "HOLD")
        self.f.jobs["total_count"] = 2
        self.assertEqual(self.read(receipt=receipt, outcome_scope="independent_job")
                         ["decision"]["action"], "HOLD")


class LocalExecutionEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026,12,5,tzinfo=timezone.utc)
        self.inputs = ExecutionInputs(TREE, *("a"*64,"b"*64,"c"*64,"d"*64))
        self.receipt = TrustedLocalExecutionReceipt(
            REPO,1234,7,"fixed-local-python",HEAD,BASE,self.inputs,
            "success","protected-local:attempt-1",self.now+timedelta(hours=1),
        )

    def assess(self, receipt, **changes):
        args = dict(repository=REPO,repository_id=1234,pr_number=7,
                    guarantee="fixed-local-python",required=self.inputs,
                    receipt=receipt,now=self.now)
        args.update(changes)
        return assess_local_execution_verification(**args)

    def test_same_complete_inputs_reuse_candidate_not_native_authority(self):
        result=self.assess(self.receipt)
        self.assertEqual(result["decision"]["action"],"REUSE_CANDIDATE")
        self.assertEqual(result["tested_tree"],TREE)
        self.assertFalse(result["native_ci"])
        self.assertFalse(result["can_authorize_merge"])
        self.assertTrue(result["requires_source_revalidation"])
        # A different historical commit identifier alone is not the identity
        # of a guarantee when the protected current inputs remain equal.
        self.assertEqual(self.assess(replace(self.receipt,head_sha=MERGE))["decision"]["action"],
                         "REUSE_CANDIDATE")

    def test_missing_raw_or_wrong_scope_holds(self):
        for receipt in (None, {"trusted_collector":True,"measurement":{"all_steps_success":True}},
                        replace(self.receipt,repository_id=1235),
                        replace(self.receipt,pr_number=8),
                        replace(self.receipt,guarantee="different"),
                        replace(self.receipt,head_sha="main"),
                        replace(self.receipt,outcome="skipped")):
            with self.subTest(receipt=receipt):
                result=self.assess(receipt)
                self.assertEqual(result["decision"]["action"],"HOLD")
                self.assertFalse(result["can_authorize_merge"])

    def test_each_relevant_input_change_failure_expiry_needs_verification(self):
        for field in ("tree_sha","recipe_sha256","environment_sha256",
                      "dependencies_sha256","policy_sha256"):
            length=40 if field=="tree_sha" else 64
            changed=replace(self.inputs,**{field:"f"*length})
            self.assertEqual(self.assess(self.receipt,required=changed)["decision"]["action"],"RUN")
        for receipt in (replace(self.receipt,outcome="failure"),
                        replace(self.receipt,valid_until=self.now)):
            self.assertEqual(self.assess(receipt)["decision"]["action"],"RUN")


class FixedSourceEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.f = ReaderFixture()
        self.f.run.update(
            head_sha=MERGE, event="push", head_branch="main",
            repository={"full_name": REPO, "id": 1234},
            head_repository={"full_name": REPO, "id": 1234},
        )
        self.f.jobs["jobs"][0]["head_sha"] = MERGE
        self.required = FixedSourceRequirement(
            REPO, 1234, "stable", "policy-1", MERGE, "main", 13,
            RUN["path"], ("verify",),
        )

    def read(self, required=None):
        return read_fixed_source_verification(
            self.f.reader, self.required if required is None else required,
        )

    def test_fixed_native_success_distinct_from_code_equivalence_and_authority(self):
        r = self.read()
        self.assertEqual(r["status"], "NATIVE_SOURCE_CANDIDATE")
        self.assertEqual(r["tree_sha"], TREE)
        self.assertEqual(r["commit"], MERGE)
        self.assertEqual(r["repository_id"], 1234)
        self.assertEqual(r["channel"], "stable")
        self.assertEqual(r["policy_revision"], "policy-1")
        self.assertEqual(r["run_id"], 42)
        self.assertEqual(len(r["job_source_refs"]), 1)
        self.assertFalse(r["can_authorize_execution"])
        self.assertIsNone(r["tested_tree"])
        self.assertTrue(r["requires_source_revalidation"])
        self.assertEqual(self.f.calls, [
            f"/repos/{REPO}/actions/workflows/13/runs",
            f"/repos/{REPO}/actions/runs/42/jobs",
            f"/repos/{REPO}/actions/runs/42",
            f"/repos/{REPO}/git/commits/{MERGE}",
        ])
        self.assertIn("head_sha=" + MERGE, self.f.fixed_query)
        self.assertIn("event=push", self.f.fixed_query)
        self.assertIn("branch=main", self.f.fixed_query)

    def test_invalid_requirements_stop_before_read(self):
        for changes in (
            {"repository_id": True}, {"commit": "main"}, {"workflow_id": 0},
            {"channel": ""}, {"policy_revision": ""}, {"branch": ""},
            {"required_jobs": ()}, {"required_jobs": ("verify", "verify")},
            {"required_jobs": "verify"},
        ):
            with self.subTest(changes=changes):
                self.assertEqual(self.read(replace(self.required, **changes))["status"], "UNKNOWN")
        self.assertEqual(self.f.calls, [])

    def test_native_lookup_must_be_complete_and_unique(self):
        for packet in (
            {"total_count": 0, "workflow_runs": []},
            {"total_count": 2, "workflow_runs": [self.f.run]},
            {"total_count": 2, "workflow_runs": [self.f.run, self.f.run]},
            {"total_count": True, "workflow_runs": [self.f.run]},
        ):
            self.f.workflow_runs = packet
            self.assertEqual(self.read()["reason"], "FIXED_SOURCE_RUN_NOT_UNIQUE")

    def test_wrong_repo_id_head_branch_workflow_event_or_commit_rejected(self):
        original = copy.deepcopy(self.f.run)
        for changes in (
            {"repository": {"full_name": REPO, "id": 1235}},
            {"head_repository": {"id": 1235}},
            {"repository": {"full_name": REPO, "id": 1234.0}},
            {"head_repository": {"id": 1234.0}},
            {"head_branch": "feature"}, {"head_sha": HEAD},
            {"workflow_id": 99}, {"event": "pull_request"}, {"path": "other.yml"},
        ):
            with self.subTest(changes=changes):
                self.f.run = original | changes
                self.assertEqual(self.read()["reason"], "FIXED_SOURCE_RUN_IDENTITY_UNPROVEN")

    def test_partial_latest_jobs_or_run_drift_is_not_success(self):
        self.f.workflow_runs = {"total_count": 1, "workflow_runs": [copy.deepcopy(self.f.run)]}
        self.f.run["run_attempt"] = 3
        self.assertEqual(self.read()["reason"], "FIXED_SOURCE_RUN_CHANGED_OR_INCOMPLETE")
        self.f.workflow_runs = None
        self.f.jobs["total_count"] = 2
        self.assertEqual(self.read()["reason"], "FIXED_SOURCE_RUN_CHANGED_OR_INCOMPLETE")

    def test_final_exact_run_read_is_required(self):
        self.f.failed.add(f"/repos/{REPO}/actions/runs/42")
        result = self.read()
        self.assertEqual(result["status"], "UNKNOWN")
        self.assertEqual(result["reason"], "FIXED_SOURCE_RUN_CHANGED_OR_INCOMPLETE")
        self.assertEqual(self.f.calls, [
            f"/repos/{REPO}/actions/workflows/13/runs",
            f"/repos/{REPO}/actions/runs/42/jobs",
            f"/repos/{REPO}/actions/runs/42",
        ])

    def test_missing_duplicate_or_unsuccessful_required_job(self):
        self.assertEqual(self.read(replace(self.required, required_jobs=("missing",)))
                         ["reason"], "FIXED_SOURCE_REQUIRED_JOB_NOT_UNIQUE")
        self.f.jobs["jobs"][0]["conclusion"] = "skipped"
        self.assertEqual(self.read()["status"], "NOT_SUCCESSFUL")
        self.f.jobs["jobs"][0]["conclusion"] = "success"
        self.f.jobs["jobs"].append(dict(self.f.jobs["jobs"][0], id=11))
        self.f.jobs["total_count"] = 2
        self.assertEqual(self.read()["reason"], "FIXED_SOURCE_REQUIRED_JOB_NOT_UNIQUE")

    def test_nonsuccessful_run_and_missing_tree_do_not_qualify(self):
        self.f.run["conclusion"] = "failure"
        self.assertEqual(self.read()["status"], "NOT_SUCCESSFUL")
        self.f.run["conclusion"] = "success"
        self.f.commit["tree"]["sha"] = None
        self.assertEqual(self.read()["reason"], "FIXED_SOURCE_TREE_UNPROVEN")


class HostFixedPolicyTests(unittest.TestCase):
    def setUp(self):
        import hashlib
        from tools.reference_host_policy import resolve_fixed_reference
        self.resolve = resolve_fixed_reference
        self.hashlib = hashlib
        self.f = ReaderFixture()
        self.f.run.update(
            head_sha=MERGE, event="push", head_branch="main",
            repository={"full_name": REPO, "id": 1234},
            head_repository={"full_name": REPO, "id": 1234},
        )
        self.f.jobs["jobs"][0]["head_sha"] = MERGE
        self.policy = f"""schema_version = 1

[[sources]]
repository = "{REPO}"
repository_id = 1234
channel = "stable"
commit = "{MERGE}"
tree_sha = "{TREE}"
branch = "main"
workflow_id = 13
workflow_path = "{RUN['path']}"
required_jobs = ["verify"]
""".encode("utf-8")
        self.digest = self.hashlib.sha256(self.policy).hexdigest()

    def read(self, policy=None, digest=None, **changes):
        params = dict(repository=REPO, channel="stable", policy_revision=self.digest,
                      pinned_commit="")
        params.update(changes)
        return self.resolve(
            self.f.reader, self.policy if policy is None else policy,
            self.digest if digest is None else digest, **params,
        )

    def read_changed_policy(self, policy):
        digest = self.hashlib.sha256(policy).hexdigest()
        return self.read(policy, digest, policy_revision=digest)

    def test_approved_fixed_policy_selects_default_or_matching_pin(self):
        for pin in ("", MERGE):
            result = self.read(pinned_commit=pin)
            self.assertEqual(result["status"], "RESOLVED")
            self.assertEqual(result["mode"], "CURRENT")
            self.assertEqual(result["repository"], REPO)
            self.assertEqual(result["repository_id"], 1234)
            self.assertEqual(result["policy_revision"], self.digest)
            self.assertEqual(result["commit"], MERGE)
            self.assertEqual(result["tree_sha"], TREE)
            self.assertTrue(result["requires_source_revalidation"])
        self.assertEqual(len(self.f.calls), 8)

    def test_policy_identity_and_request_scope_rejected_before_read(self):
        cases = [
            self.read(self.policy + b"\n"),
            self.read(digest="0" * 64),
            self.read(policy_revision="0" * 64),
            self.read(repository="other/repo"),
            self.read(channel="preview"),
            self.read(pinned_commit=HEAD),
            self.read(pinned_commit="main"),
        ]
        for result in cases:
            self.assertEqual(result["status"], "BLOCKED")
            self.assertNotIn("mode", result)
        self.assertEqual(self.f.calls, [])

    def test_bad_policy_schema_and_duplicate_source_fail_before_read(self):
        for raw in (
            self.policy.replace(b"schema_version = 1", b"schema_version = true"),
            self.policy.replace(b"repository_id = 1234", b"repository_id = 1234.0"),
            self.policy.replace(b'channel = "stable"', b'channel = "stable"\nchannel = "other"'),
            self.policy + b'\nunknown = "bad"\n',
            self.policy.replace(b'required_jobs = ["verify"]', b'required_jobs = []'),
            self.policy.replace(b'required_jobs = ["verify"]', b'required_jobs = [["verify"]]'),
            self.policy + self.policy[self.policy.index(b"[[sources]]"):],
            b"\xff",
        ):
            with self.subTest(raw=raw[:70]):
                self.assertEqual(self.read_changed_policy(raw)["status"], "BLOCKED")
        self.assertEqual(self.f.calls, [])

    def test_matching_native_success_cannot_substitute_for_policy_tree(self):
        policy = self.policy.replace(TREE.encode(), b"f" * 40)
        result = self.read_changed_policy(policy)
        self.assertEqual(result, {"status": "BLOCKED", "reason": "REFERENCE_TREE_MISMATCH"})

    def test_native_failure_or_unavailable_never_falls_back_offline(self):
        self.f.run["conclusion"] = "failure"
        self.assertEqual(self.read(), {"status": "BLOCKED", "reason": "REFERENCE_NATIVE_EVIDENCE_UNAVAILABLE"})
        self.f.run["conclusion"] = "success"
        self.f.workflow_runs = {"total_count": 0, "workflow_runs": []}
        self.assertEqual(self.read(), {"status": "BLOCKED", "reason": "REFERENCE_NATIVE_EVIDENCE_UNAVAILABLE"})

    def test_direct_isolated_cli_rejects_unapproved_pin_and_bad_digest(self):
        import json
        from pathlib import Path
        import subprocess
        import sys
        import tempfile
        script = Path(__file__).resolve().parents[1] / "tools/reference_host_policy.py"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "policy.toml"
            path.write_bytes(self.policy)
            args = [sys.executable, "-I", "-B", str(script),
                    "--host-policy", str(path), "--approved-digest", self.digest,
                    "--repository", REPO, "--channel", "stable",
                    "--policy-revision", self.digest]
            result = subprocess.run(args + ["--pin", HEAD], cwd=tmp, capture_output=True,
                                    text=True, check=False, timeout=20)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(json.loads(result.stdout), {"status": "BLOCKED", "reason": "REFERENCE_PIN_NOT_APPROVED"})
            path.write_bytes(self.policy + b"\n")
            result = subprocess.run(args, cwd=tmp, capture_output=True, text=True,
                                    check=False, timeout=20)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(json.loads(result.stdout), {"status": "BLOCKED", "reason": "HOST_POLICY_IDENTITY_MISMATCH"})



class NativeArtifactObservationTests(unittest.TestCase):
    def setUp(self):
        self.f = ReaderFixture()
        self.f.run.update(repository={"full_name": REPO, "id": 100},
                          head_repository={"full_name": REPO, "id": 100},
                          head_branch="feature")
        self.now = datetime(2026, 12, 9, tzinfo=timezone.utc)
        self.artifact = {
            "id": 51, "name": "github-pages", "size_in_bytes": 123,
            "expired": False, "expires_at": "2026-12-10T00:00:00Z",
            "digest": "sha256:" + "1" * 64,
            "workflow_run": {"id": 42, "repository_id": 100,
                             "head_repository_id": 100, "head_branch": "feature",
                             "head_sha": HEAD},
        }
        self.packet = {"total_count": 1, "artifacts": [self.artifact]}
        def transport(url, headers):
            if urlsplit(url).path.endswith("/actions/runs/42/artifacts"):
                self.f.calls.append(urlsplit(url).path)
                self.query = urlsplit(url).query
                return self.packet
            return self.f.get(url, headers)
        self.reader = GitHubReader(transport=transport)

    def observe(self):
        return read_run_artifact_observation(self.reader, REPO, 42, "github-pages", now=self.now)

    def test_native_metadata_is_not_reuse_or_publication_authority(self):
        result = self.observe()
        self.assertEqual(result["status"], "OBSERVED")
        self.assertEqual(result["artifact"]["id"], 51)
        self.assertEqual(result["artifact"]["digest"], self.artifact["digest"])
        self.assertIn("name=github-pages", self.query)
        self.assertIsNone(result["tested_tree"])
        self.assertFalse(result["can_skip_verification"])
        self.assertFalse(result["can_authorize_publication"])
        self.assertTrue(result["requires_source_revalidation"])

    def test_duplicate_or_partial_artifact_page_is_unknown(self):
        self.packet["total_count"] = 2
        self.assertEqual(self.observe()["reason"], "ARTIFACT_NOT_UNIQUE_OR_UNAVAILABLE")

    def test_wrong_native_run_or_repository_is_rejected(self):
        for key, value in (("id", 43), ("repository_id", 200),
                           ("head_repository_id", 200), ("head_sha", BASE),
                           ("head_branch", "other")):
            with self.subTest(key=key):
                original = self.artifact["workflow_run"][key]
                self.artifact["workflow_run"][key] = value
                self.assertEqual(self.observe()["reason"], "ARTIFACT_NATIVE_IDENTITY_MISMATCH")
                self.artifact["workflow_run"][key] = original

    def test_missing_digest_and_expired_artifact_rejected(self):
        digest = self.artifact.pop("digest")
        self.assertEqual(self.observe()["reason"], "ARTIFACT_DIGEST_UNAVAILABLE")
        self.artifact["digest"] = digest
        self.artifact["expires_at"] = "2026-12-09T00:00:00Z"
        self.assertEqual(self.observe()["reason"], "ARTIFACT_EXPIRED_OR_EXPIRY_UNKNOWN")

    def test_failed_run_never_reuses_artifact(self):
        self.f.run["conclusion"] = "failure"
        self.assertEqual(self.observe()["reason"], "ARTIFACT_RUN_NOT_SUCCESSFUL")
        self.assertNotIn(f"/repos/{REPO}/actions/runs/42/artifacts", self.f.calls)

    def test_changed_run_after_artifact_read_rejected(self):
        original = self.reader.get_action_run
        def get_run(repository, run_id):
            run = original(repository, run_id)
            return dict(run, run_attempt=3) if self.f.run_reads >= 3 else run
        with patch.object(self.reader, "get_action_run", side_effect=get_run):
            self.assertEqual(self.observe()["reason"], "ARTIFACT_RUN_CHANGED_DURING_READ")



class RetainedArtifactCandidateTests(unittest.TestCase):
    def setUp(self):
        self.fixture = NativeArtifactObservationTests()
        self.fixture.setUp()
        f = self.fixture.f
        f.pr["head"].update(ref=f.run["head_branch"], repo={"id": 100})
        f.pr["base"]["repo"]["id"] = 100
        f.jobs["jobs"][0].update(run_attempt=2, steps=[
            {"name": "checkout " + MERGE, "number": 2,
             "status": "completed", "conclusion": "success"},
            {"name": "upload " + MERGE, "number": 38,
             "status": "completed", "conclusion": "success",
             "started_at": "2026-12-08T23:58:00Z",
             "completed_at": "2026-12-08T23:59:00Z"},
        ])
        self.fixture.artifact["created_at"] = "2026-12-08T23:58:59Z"
        f.run["pull_requests"] = [{
            "number": 7, "head": {"sha": HEAD, "repo": {"id": 100}},
            "base": {"sha": BASE, "ref": "main", "repo": {"id": 100}},
        }]
        self.blob = "9" * 40
        self.target = "8" * 40
        self.target_tree = TREE
        self.producer = ArtifactProducer(100, "main", 13, RUN["path"], self.blob,
                                         "verify", "checkout ", "upload ", "github-pages")
        def transport(url, headers):
            path = urlsplit(url).path
            if path.endswith("/contents/" + RUN["path"]):
                self.assertEqual(urlsplit(url).query, "ref=" + MERGE)
                return {"type": "file", "sha": self.blob, "content": "YQ=="}
            if path.endswith("/git/commits/" + self.target):
                return {"sha": self.target, "tree": {"sha": self.target_tree},
                        "parents": [{"sha": BASE}]}
            if path.endswith("/actions/runs/42/artifacts"):
                return self.fixture.packet
            return f.get(url, headers)
        self.reader = GitHubReader(transport=transport)

    def observe(self, target=MERGE):
        return read_retained_artifact_candidate(
            self.reader, REPO, 7, target, 42, self.producer, now=self.fixture.now)

    def merged(self):
        f = self.fixture.f
        f.pr.update(state="closed", merged=True, merge_commit_sha=self.target)
        f.branch["commit"]["sha"] = self.target

    def test_exact_open_candidate_is_observation_only(self):
        r = self.observe()
        self.assertEqual(r["decision"]["action"], "REUSE_CANDIDATE")
        self.assertEqual(r["candidate_kind"], "SYNTHETIC_MERGE")
        self.assertEqual(r["source_tree"], TREE)
        self.assertFalse(r["can_skip_verification"])
        self.assertFalse(r["can_authorize_publication"])

    def test_different_merge_sha_same_tree_reuses_saved_output(self):
        self.merged()
        r = self.observe(self.target)
        self.assertEqual(r["decision"]["action"], "REUSE_CANDIDATE")
        self.assertEqual(r["candidate_kind"], "MERGED_COMMIT")
        self.assertEqual(r["artifact"]["id"], 51)
        self.assertNotEqual(r["target_sha"], r["checkout_sha"])


    def test_merged_pr_native_association_can_disappear(self):
        self.merged()
        self.fixture.f.run["pull_requests"] = []
        r = self.observe(self.target)
        self.assertEqual(r["decision"]["action"], "REUSE_CANDIDATE")
        self.assertEqual(r["pr_association_source"], "MERGED_PR_SOURCE_IDENTITY")
        self.assertFalse(r["can_skip_verification"])
        self.assertFalse(r["can_authorize_publication"])

    def test_missing_association_only_for_exact_merged_source(self):
        f = self.fixture.f
        f.run["pull_requests"] = []
        self.assertEqual(self.observe()["reason"], "ARTIFACT_PR_ASSOCIATION_UNPROVEN")
        self.merged()
        for invalid in (None, {}, [{"number": 8}]):
            with self.subTest(invalid=invalid):
                f.run["pull_requests"] = invalid
                self.assertEqual(self.observe(self.target)["reason"], "ARTIFACT_PR_ASSOCIATION_UNPROVEN")
        f.run["pull_requests"] = []
        for key, value in (("ref", "different"), ("repo", {"id": 200}), ("repo", {"id": True})):
            with self.subTest(key=key, value=value):
                original = f.pr["head"][key]
                f.pr["head"][key] = value
                self.assertEqual(self.observe(self.target)["reason"], "ARTIFACT_PR_SOURCE_IDENTITY_MISMATCH")
                f.pr["head"][key] = original
        f.commit["parents"][0]["sha"] = "f" * 40
        self.assertEqual(self.observe(self.target)["reason"], "ARTIFACT_CHECKOUT_UNPROVEN")
        f.commit["parents"][0]["sha"] = BASE
        self.target_tree = "7" * 40
        self.assertEqual(self.observe(self.target)["decision"]["action"], "RUN")

    def test_different_tree_or_recipe_does_not_reuse(self):
        self.merged()
        self.target_tree = "7" * 40
        self.assertEqual(self.observe(self.target)["decision"]["action"], "RUN")
        self.target_tree = TREE
        self.blob = "6" * 40
        self.assertEqual(self.observe(self.target)["decision"]["action"], "RUN")

    def test_wrong_pr_or_fork_is_rejected(self):
        f = self.fixture.f
        f.run["pull_requests"][0]["number"] = 8
        self.assertEqual(self.observe()["reason"], "ARTIFACT_PR_ASSOCIATION_UNPROVEN")
        f.run["pull_requests"][0]["number"] = 7
        f.run["head_repository"]["id"] = 200
        self.fixture.artifact["workflow_run"]["head_repository_id"] = 200
        self.assertEqual(self.observe()["reason"], "ARTIFACT_PRODUCER_RUN_MISMATCH")

    def test_checkout_and_upload_must_match_and_succeed(self):
        upload = self.fixture.f.jobs["jobs"][0]["steps"][1]
        upload["name"] = "upload " + BASE
        self.assertEqual(self.observe()["reason"], "ARTIFACT_CHECKOUT_UPLOAD_MISMATCH")
        upload["name"] = "upload " + MERGE
        upload["conclusion"] = "skipped"
        self.assertEqual(self.observe()["reason"], "ARTIFACT_PRODUCER_STEPS_UNPROVEN")

    def test_prior_attempt_or_outside_upload_window_rejected(self):
        job = self.fixture.f.jobs["jobs"][0]
        job["run_attempt"] = 1
        self.assertEqual(self.observe()["reason"], "ARTIFACT_PRODUCER_JOB_UNPROVEN")
        job["run_attempt"] = 2
        self.fixture.artifact["created_at"] = "2026-12-08T23:57:59Z"
        self.assertEqual(self.observe()["reason"], "ARTIFACT_UPLOAD_ATTEMPT_UNPROVEN")

    def test_merged_target_must_still_be_current(self):
        self.merged()
        self.fixture.f.branch["commit"]["sha"] = BASE
        self.assertEqual(self.observe(self.target)["reason"], "ARTIFACT_TARGET_NOT_CURRENT")


class NativeCandidateEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.f = ReaderFixture()
        f = self.f
        f.pr["head"].update(ref="feature", repo={"id": 100})
        f.pr["base"]["repo"]["id"] = 100
        f.run.update(repository={"full_name": REPO, "id": 100},
                     head_repository={"id": 100}, head_branch="feature", run_number=9)
        self.prefix = "Confirm candidate checkout "
        f.jobs["jobs"][0].update(run_attempt=2, steps=[
            {"name": self.prefix + MERGE, "number": 3, "status": "completed", "conclusion": "success"},
            {"name": "Unit tests", "number": 7, "status": "completed", "conclusion": "success"},
            {"name": "Compile check", "number": 8, "status": "completed", "conclusion": "success"},
        ])
        other = dict(f.jobs["jobs"][0], id=11, name="mcp-stdio")
        other["steps"] = [copy.deepcopy(other["steps"][0]),
                          {"name": "MCP tests", "number": 6, "status": "completed", "conclusion": "success"}]
        f.jobs = {"total_count": 2, "jobs": [f.jobs["jobs"][0], other]}
        self.blob = "9" * 40
        self.producer = NativeCandidateProducer(
            100, "main", 13, RUN["path"], self.blob, self.prefix,
            (("verify", ("Unit tests", "Compile check")), ("mcp-stdio", ("MCP tests",))))
        self.other_sha = "8" * 40
        self.other_commit = {"sha": self.other_sha, "tree": {"sha": TREE},
                             "parents": [{"sha": BASE}, {"sha": HEAD}]}

        def transport(url, headers):
            path = urlsplit(url).path
            if path.endswith("/contents/" + RUN["path"]):
                return {"type": "file", "sha": self.blob, "content": "YQ=="}
            if path.endswith("/git/commits/" + self.other_sha):
                return self.other_commit
            return f.get(url, headers)
        self.reader = GitHubReader(transport=transport)

    def observe(self):
        return read_native_candidate_evidence(
            self.reader, REPO, 7, self.producer, now=datetime.now(timezone.utc))

    def test_same_checkout_both_jobs_empty_association_is_historical_only(self):
        r = self.observe()
        self.assertEqual(r["historical_candidate_decision"]["action"], "REUSE_CANDIDATE")
        self.assertEqual(r["checkout_tree"], TREE)
        self.assertIsNone(r["tested_tree"])
        self.assertEqual(r["code_equivalence"]["status"], "UNKNOWN")
        self.assertFalse(r["can_skip_verification"])
        self.assertEqual(len(r["job_source_refs"]), 2)

    def test_latest_failure_or_active_does_not_fall_back_to_old_success(self):
        f = self.f
        for status, conclusion in (("completed", "failure"), ("in_progress", None)):
            with self.subTest(status=status):
                new = dict(f.run, id=43, run_number=10, status=status, conclusion=conclusion)
                f.workflow_runs = {"total_count": 2, "workflow_runs": [f.run, new]}
                self.assertEqual(self.observe()["reason"], "NATIVE_CANDIDATE_LATEST_RUN_NOT_SUCCESSFUL")

    def test_incomplete_or_ambiguous_run_list_is_not_success(self):
        f = self.f
        for rows, count in (([f.run], 2), ([f.run, dict(f.run, id=43)], 2)):
            with self.subTest(count=count, size=len(rows)):
                f.workflow_runs = {"total_count": count, "workflow_runs": rows}
                self.assertEqual(self.observe()["historical_candidate_decision"]["action"], "HOLD")

    def test_different_checkout_sha_requires_matching_parents_and_tree(self):
        for job in self.f.jobs["jobs"]:
            job["steps"][0]["name"] = self.prefix + self.other_sha
        self.assertEqual(self.observe()["historical_candidate_decision"]["action"], "REUSE_CANDIDATE")
        self.other_commit["tree"]["sha"] = "7" * 40
        self.assertEqual(self.observe()["historical_candidate_decision"]["action"], "RUN")
        self.other_commit["parents"][0]["sha"] = "6" * 40
        self.assertEqual(self.observe()["reason"], "NATIVE_CANDIDATE_CHECKOUT_UNPROVEN")

    def test_recipe_mismatch_is_not_equivalent(self):
        self.blob = "7" * 40
        self.assertEqual(self.observe()["historical_candidate_decision"]["action"], "RUN")

    def test_failed_or_skipped_or_missing_required_step_is_not_success(self):
        step = self.f.jobs["jobs"][0]["steps"][1]
        for conclusion in ("failure", "skipped", None):
            with self.subTest(conclusion=conclusion):
                step["conclusion"] = conclusion
                self.assertEqual(self.observe()["reason"], "NATIVE_CANDIDATE_REQUIRED_STEPS_UNPROVEN")
        self.f.jobs["jobs"][0]["steps"].pop(1)
        self.assertEqual(self.observe()["reason"], "NATIVE_CANDIDATE_REQUIRED_STEPS_UNPROVEN")

    def test_both_jobs_must_confirm_same_checkout(self):
        self.f.jobs["jobs"][1]["steps"][0]["name"] = self.prefix + self.other_sha
        self.assertEqual(self.observe()["reason"], "NATIVE_CANDIDATE_CHECKOUT_MISMATCH")

    def test_retarget_stale_or_conflicting_association_is_not_success(self):
        f = self.f
        f.pr["base"]["ref"] = "release"
        self.assertEqual(self.observe()["reason"], "NATIVE_CANDIDATE_TARGET_UNPROVEN")
        f.pr["base"]["ref"] = "main"
        f.branch["commit"]["sha"] = "7" * 40
        self.assertEqual(self.observe()["reason"], "NATIVE_CANDIDATE_TARGET_UNPROVEN")
        f.branch["commit"]["sha"] = BASE
        f.run["pull_requests"] = [{"number": 8}]
        self.assertEqual(self.observe()["reason"], "NATIVE_CANDIDATE_PR_ASSOCIATION_UNPROVEN")

    def test_fork_wrong_recipe_source_or_native_job_failure_is_not_success(self):
        f = self.f
        f.run["head_repository"]["id"] = 200
        self.assertEqual(self.observe()["reason"], "NATIVE_CANDIDATE_RUN_IDENTITY_MISMATCH")
        f.run["head_repository"]["id"] = 100
        f.jobs["jobs"][1]["conclusion"] = "failure"
        self.assertEqual(self.observe()["reason"], "NATIVE_CANDIDATE_REQUIRED_JOB_UNPROVEN")


class MetadataEditAdmissionTests(unittest.TestCase):
    def setUp(self):
        NativeCandidateEvidenceTests.setUp(self)
        self.f.pr["body"] = "- Owning-Issue: #1121"
        self.event = {
            "action": "edited", "number": 7,
            "repository": {"full_name": REPO, "id": 100, "default_branch": "main"},
            "pull_request": copy.deepcopy(self.f.pr),
            "changes": {"body": {"from": "previous body"}},
        }

    def admit(self, event_checkout=MERGE, *, wait_for_running=False):
        from tools.ci_metadata_edit_gate import assess_metadata_edit_admission
        return assess_metadata_edit_admission(
            self.reader, REPO, self.event, event_checkout, self.producer,
            now=datetime.now(timezone.utc), wait_for_running=wait_for_running)

    def test_body_and_title_edits_keep_only_the_existing_native_check(self):
        for changes in ({"body": {"from": ""}}, {"title": {"from": "old"}},
                        {"body": {"from": ""}, "title": {"from": "old"}}):
            with self.subTest(changes=changes):
                self.event["changes"] = changes
                r = self.admit()
                self.assertEqual(r["action"], "KEEP_NATIVE_CHECK")
                self.assertFalse(r["can_skip_verification"])
                self.assertFalse(r["can_authorize_merge"])
                self.assertTrue(r["requires_native_verify"])

    def test_regenerated_synthetic_sha_is_checked_by_tree_and_parents(self):
        r = self.admit(self.other_sha)
        self.assertEqual(r["action"], "KEEP_NATIVE_CHECK")
        self.assertEqual(r["target_sha"], MERGE)
        self.assertEqual(r["event_checkout_sha"], self.other_sha)
        self.other_commit["tree"]["sha"] = "7" * 40
        self.assertEqual(self.admit(self.other_sha)["action"], "REQUIRE_NATIVE_RECHECK")
        self.other_commit["tree"]["sha"] = TREE
        self.other_commit["parents"][0]["sha"] = "6" * 40
        self.assertEqual(self.admit(self.other_sha)["action"], "REQUIRE_NATIVE_RECHECK")

    def test_retarget_requires_normal_native_verification(self):
        self.event["changes"] = {"base": {"ref": {"from": "other"}}}
        self.assertEqual(self.admit()["action"], "REQUIRE_NATIVE_RECHECK")

    def test_unknown_edit_scope_and_fork_are_held(self):
        self.event["changes"] = {"unknown": {}}
        self.assertEqual(self.admit()["action"], "HOLD")
        self.event["changes"] = {"body": {"from": ""}}
        self.event["pull_request"]["head"]["repo"]["id"] = 200
        self.assertEqual(self.admit()["action"], "HOLD")

    def test_invalid_event_and_changed_live_metadata_are_not_admitted(self):
        self.event["pull_request"]["body"] = ""
        self.assertEqual(self.admit()["action"], "INVALID_METADATA")
        self.event["pull_request"]["body"] = self.f.pr["body"]
        self.f.pr["body"] = "- Owning-Issue: #1122"
        self.assertEqual(self.admit()["reason"], "EDIT_METADATA_CHANGED_DURING_READ")

    def test_pending_run_is_not_success_and_not_a_new_run_request(self):
        self.f.run.update(status="in_progress", conclusion=None)
        self.assertEqual(self.admit()["action"], "WAIT_NATIVE")

    def test_normal_edit_does_not_poll(self):
        with patch("tools.ci_metadata_edit_gate.time.sleep") as sleep:
            self.assertEqual(self.admit(wait_for_running=True)["action"], "KEEP_NATIVE_CHECK")
        sleep.assert_not_called()

    def test_wait_completes_then_rechecks_full_native_evidence(self):
        self.f.run.update(status="in_progress", conclusion=None)
        def complete(_seconds):
            self.f.run.update(status="completed", conclusion="success")
        with patch("tools.ci_metadata_edit_gate.time.sleep", side_effect=complete) as sleep:
            r = self.admit(wait_for_running=True)
        self.assertEqual(r["action"], "KEEP_NATIVE_CHECK")
        sleep.assert_called_once_with(10)
        self.assertGreaterEqual(self.f.calls.count(f"/repos/{REPO}/pulls/7"), 3)
        self.assertFalse(r["can_skip_verification"])

    def test_wait_never_accepts_changed_metadata_or_failed_run(self):
        self.f.run.update(status="in_progress", conclusion=None)
        def change(_seconds):
            self.f.run.update(status="completed", conclusion="success")
            self.f.pr["body"] = "- Owning-Issue: #1122"
        with patch("tools.ci_metadata_edit_gate.time.sleep", side_effect=change):
            self.assertEqual(self.admit(wait_for_running=True)["reason"],
                             "EDIT_METADATA_CHANGED_DURING_READ")
        self.f.pr["body"] = self.event["pull_request"]["body"]
        self.f.run.update(status="in_progress", conclusion=None)
        def fail(_seconds):
            self.f.run.update(status="completed", conclusion="failure")
        with patch("tools.ci_metadata_edit_gate.time.sleep", side_effect=fail):
            self.assertEqual(self.admit(wait_for_running=True)["action"], "REQUIRE_NATIVE_RECHECK")

    def test_wait_is_bounded_and_does_not_repeat_inventory(self):
        self.f.run.update(status="in_progress", conclusion=None)
        with patch("tools.ci_metadata_edit_gate.time.sleep") as sleep:
            r = self.admit(wait_for_running=True)
        self.assertEqual(r["action"], "WAIT_NATIVE")
        self.assertEqual(r["reason"], "EDIT_WAIT_NATIVE_LIMIT_REACHED")
        self.assertEqual(sleep.call_count, 6)
        self.assertEqual(self.f.calls.count(f"/repos/{REPO}/actions/runs/42"), 6)
        self.assertEqual(self.f.calls.count(f"/repos/{REPO}/actions/workflows/13/runs"), 1)

    def test_wait_run_identity_or_read_failure_is_held(self):
        self.f.run.update(status="in_progress", conclusion=None)
        def change_attempt(_seconds):
            self.f.run["run_attempt"] += 1
        with patch("tools.ci_metadata_edit_gate.time.sleep", side_effect=change_attempt):
            self.assertEqual(self.admit(wait_for_running=True)["reason"], "EDIT_WAIT_RUN_CHANGED")
        self.f.failed.add(f"/repos/{REPO}/actions/runs/42")
        with patch("tools.ci_metadata_edit_gate.time.sleep"):
            self.assertEqual(self.admit(wait_for_running=True)["reason"], "EDIT_WAIT_RUN_UNAVAILABLE")

    def test_failed_run_requires_normal_native_verification(self):
        self.f.run.update(status="completed", conclusion="failure")
        self.assertEqual(self.admit()["action"], "REQUIRE_NATIVE_RECHECK")

    def historical_fixture(self):
        live_base = "6" * 40
        self.f.branch["commit"]["sha"] = live_base
        def compare(head, path):
            return {"status": "ahead", "behind_by": 0, "ahead_by": 1,
                    "total_commits": 1, "base_commit": {"sha": BASE},
                    "merge_base_commit": {"sha": BASE}, "commits": [{"sha": head}],
                    "files": [{"filename": path, "status": "modified"}]}
        rows = {HEAD: compare(HEAD, "tools/packager.py"),
                live_base: compare(live_base, "tools/codex_adapter.py")}
        transport = self.reader._transport
        def get(url, headers):
            suffix = urlsplit(url).path
            if "/compare/" in suffix:
                return rows[suffix.rsplit("...", 1)[1]]
            return transport(url, headers)
        self.reader = GitHubReader(transport=get)
        return live_base, rows

    def test_stale_disjoint_base_keeps_historical_metadata_only(self):
        live_base, _ = self.historical_fixture()
        r = self.admit()
        self.assertEqual(r["action"], "KEEP_NATIVE_CHECK")
        self.assertEqual(r["reason"], "HISTORICAL_NATIVE_CHECK_AND_VALID_METADATA")
        self.assertEqual(r["historical_target_sha"], MERGE)
        self.assertEqual(r["live_base_sha"], live_base)
        self.assertNotIn("target_sha", r)
        self.assertFalse(r["can_skip_verification"])
        self.assertFalse(r["can_authorize_merge"])
        self.assertTrue(r["requires_native_verify"])
        # Other entry points still have no current candidate.
        current = read_pr_verification(self.reader, REPO, 7)
        self.assertEqual(current["candidate"]["reason"], "CANDIDATE_BASE_STALE")
        self.assertNotIn("historical_candidate", current)
        self.assertEqual(read_native_candidate_evidence(
            self.reader, REPO, 7, self.producer, now=datetime.now(timezone.utc)
        )["reason"], "NATIVE_CANDIDATE_TARGET_UNPROVEN")

    def test_rebuilt_merge_on_moved_base_uses_the_run_checkout(self):
        live_base, rows = self.historical_fixture()
        # GitHub rebuilt the PR merge ref on the new base; base.sha stayed old.
        self.other_commit.update(tree={"sha": "7" * 40},
                                 parents=[{"sha": live_base}, {"sha": HEAD}])
        inner = self.reader._transport
        def get(url, headers):
            path = urlsplit(url).path
            if path.endswith("/git/commits/" + MERGE):
                return self.run_commit
            return inner(url, headers)
        self.run_commit = inner(f"https://api.github.com/repos/{REPO}/git/commits/{MERGE}", {})
        self.f.pr["merge_commit_sha"] = self.other_sha
        self.reader = GitHubReader(transport=get)
        r = self.admit(self.other_sha)
        self.assertEqual(r["reason"], "HISTORICAL_NATIVE_CHECK_AND_VALID_METADATA")
        self.assertEqual(r["historical_target_sha"], MERGE)
        rows[live_base]["files"][0]["filename"] = "tools/packager.py"
        self.assertEqual(self.admit(self.other_sha)["reason"],
                         "EDIT_HISTORICAL_BASE_IMPACT_UNPROVEN")
        # A run checkout that is not base+head proves nothing.
        self.run_commit = copy.deepcopy(self.run_commit)
        self.run_commit["parents"][0]["sha"] = "5" * 40
        self.assertEqual(self.admit(self.other_sha)["action"], "REQUIRE_NATIVE_RECHECK")

    def test_stale_overlap_shared_policy_or_incomplete_diff_fails(self):
        live_base, rows = self.historical_fixture()
        patch = rows[live_base]
        original = copy.deepcopy(patch)
        for changed in ("tools/packager.py", ".github/workflows/verify.yml", "requirements.txt"):
            with self.subTest(changed=changed):
                patch["files"][0]["filename"] = changed
                self.assertEqual(self.admit()["reason"], "EDIT_HISTORICAL_BASE_IMPACT_UNPROVEN")
        for key, value in (("status", "diverged"), ("total_commits", 2),
                           ("files", [{"filename": "unrelated"}] * 300),
                           ("merge_base_commit", {"sha": "3" * 40})):
            with self.subTest(key=key):
                rows[live_base] = copy.deepcopy(original)
                rows[live_base][key] = value
                self.assertEqual(self.admit()["reason"], "EDIT_HISTORICAL_BASE_IMPACT_UNPROVEN")

    def test_historical_base_change_during_collection_is_held(self):
        live_base, _ = self.historical_fixture()
        original_transport = self.reader._transport
        def get(url, headers):
            result = original_transport(url, headers)
            if "/compare/" in url and url.endswith(live_base):
                self.f.branch["commit"]["sha"] = "5" * 40
            return result
        self.reader = GitHubReader(transport=get)
        self.assertEqual(self.admit()["reason"], "EDIT_CANDIDATE_CHANGED_DURING_READ")

    def test_historical_compare_read_failure_is_not_admitted(self):
        self.historical_fixture()
        original_transport = self.reader._transport
        def get(url, headers):
            if "/compare/" in url:
                raise DevflowMCPError("not available")
            return original_transport(url, headers)
        self.reader = GitHubReader(transport=get)
        self.assertEqual(self.admit()["reason"], "EDIT_HISTORICAL_BASE_IMPACT_UNPROVEN")

    def test_stale_head_metadata_or_native_recipe_change_does_not_keep(self):
        self.historical_fixture()
        self.event["pull_request"]["head"]["sha"] = "4" * 40
        self.assertEqual(self.admit()["action"], "REQUIRE_NATIVE_RECHECK")
        self.event["pull_request"]["head"]["sha"] = HEAD
        self.f.pr["body"] = "- Owning-Issue: #1122"
        self.assertEqual(self.admit()["reason"], "EDIT_METADATA_CHANGED_DURING_READ")
        self.f.pr["body"] = self.event["pull_request"]["body"]
        self.blob = "7" * 40
        self.assertEqual(self.admit()["action"], "REQUIRE_NATIVE_RECHECK")

    def test_changed_candidate_or_recipe_never_keeps_check(self):
        self.event["pull_request"]["base"]["sha"] = "7" * 40
        self.assertEqual(self.admit()["action"], "REQUIRE_NATIVE_RECHECK")
        self.event["pull_request"]["base"]["sha"] = BASE
        self.blob = "7" * 40
        self.assertEqual(self.admit()["action"], "REQUIRE_NATIVE_RECHECK")


if __name__ == "__main__":
    unittest.main()
