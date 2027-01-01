"""No-network first-PR lifecycle, using the existing immutable writer core."""
import copy
import hashlib
import json
from datetime import datetime, timezone
import unittest
import zipfile
from dataclasses import replace
from unittest.mock import patch

from tools.generated_artifact_packager import package_generated_bytes
from tools.generated_artifact_pr_bootstrap import (
    AcceptedNativeResult, BootstrapRecipe, NativeEvidenceBinding, NativeOwnerObservation,
    PrimaryEvidenceBinding, PrimaryOwnerObservation, plan_accepted_primary_pr,
    read_accepted_native_result, plan_accepted_native_pr, plan_new_pr,
    _execute_admitted_new_pr, materialize_retained_text_candidate,
)
from tools.generated_artifact_writer import WritebackRejected
from tools.generated_artifact_contract import ArtifactRejected
from tests.test_generated_artifact_contract import fixture
from tests.test_generated_artifact_writer import FakeGitHub, HEAD, ROOT, DIST, NEW_TREE, NEW_HEAD


class BootstrapFake(FakeGitHub):
    def __init__(self, files):
        super().__init__(files)
        self.main = HEAD
        self.main_protected = True
        self.private = True
        self.ref = None
        self.prs = []
        self.lost_pr_response = False
        self.fail_pr = False
        self.move_after_commit = False

    def get(self, path):
        if path == "":
            return {"id": 7, "full_name": self.repository, "private": self.private,
                    "visibility": "private" if self.private else "public", "default_branch": "main"}
        if path == "/branches/main":
            return {"name":"main", "protected":self.main_protected, "commit":{"sha":self.main}}
        if path.startswith("/git/matching-refs/"):
            return [self.ref] if self.ref else []
        if path.startswith("/pulls?"):
            return self.prs
        if path.startswith("/branches/"):
            return {"name":self.ref["ref"].removeprefix("refs/heads/"),
                    "protected":False, "commit":{"sha":self.ref["object"]["sha"]}}
        if path == "/git/trees/" + ROOT:
            return {"truncated":False, "tree":[{"path":"dist","type":"tree","mode":"040000","sha":DIST}]}
        if path == "/git/trees/" + NEW_TREE:
            return {"truncated":False, "tree":[{"path":"dist","type":"tree","mode":"040000","sha":"1"*40}]}
        if path in ("/git/trees/"+DIST, "/git/trees/"+"1"*40):
            entries = self.first_blob_shas if path.endswith(DIST) else self.new_entries
            return {"truncated":False, "tree":[{"path":p.split("/")[1], "type":"blob","mode":"100644","sha":sha}
                                              for p,sha in sorted(entries.items())]}
        return super().get(path)

    def post(self, path, payload):
        if path == "/git/refs":
            self.calls.append(("POST",path))
            if self.ref:
                raise WritebackRejected("ref already exists")
            self.ref = {"ref":payload["ref"], "object":{"sha":payload["sha"]}}
            return copy.deepcopy(self.ref)
        if path == "/pulls":
            self.calls.append(("POST",path))
            if self.fail_pr:
                raise WritebackRejected("PR creation failed")
            if self.prs:
                raise WritebackRejected("duplicate PR")
            repo = {"id":7,"full_name":self.repository}
            self.prs = [{"number":1,"state":"open",
                         "head":{"ref":payload["head"],"sha":self.ref["object"]["sha"],"repo":repo},
                         "base":{"ref":payload["base"],"sha":self.main,"repo":repo},
                         "body":payload["body"]}]
            if self.lost_pr_response:
                raise WritebackRejected("response lost")
            return copy.deepcopy(self.prs[0])
        result = super().post(path,payload)
        if path == "/git/commits" and self.move_after_commit:
            self.main = "9"*40
        return result

    def patch(self, path, payload):
        raise AssertionError("bootstrap may not update any ref")


class RetainedTextCandidateTests(unittest.TestCase):
    def setUp(self):
        self.paths = ["a.py", "b.py"]
        self.limits = {"max_files": 2, "max_file_bytes": 1000,
                       "max_total_bytes": 2000, "max_archive_bytes": 4000,
                       "max_expansion_ratio": 10}
        self.base = {"a.py": b"x = 1\r\ny = 1\r\n", "b.py": b"keep = True\n"}

    def edit(self, **changes):
        return {"path": "a.py",
                "before_sha256": hashlib.sha256(self.base["a.py"]).hexdigest(),
                "before": "x = 1", "after": "x = 2", **changes}

    def retained(self, *edits):
        return json.dumps({"summary": "s", "edits": list(edits)}).encode("utf-8")

    def run_adapter(self, raw, **changes):
        digests = {"prompt_sha256": "a"*64,
                   "result_sha256": hashlib.sha256(raw).hexdigest(), **changes}
        return materialize_retained_text_candidate(
            self.paths, self.limits, self.base, raw, **digests)

    def test_returns_all_candidates_and_preserves_originals(self):
        original = dict(self.base)
        got = self.run_adapter(self.retained(self.edit()))
        self.assertEqual(got["candidate_bytes"], {
            "a.py": b"x = 2\r\ny = 1\r\n", "b.py": b"keep = True\n"})
        self.assertEqual(got["changed_paths"], ("a.py",))
        self.assertEqual(self.base, original)

    def test_rejects_digest_and_non_strict_json(self):
        good = self.retained(self.edit())
        for changes in ({"result_sha256": "0"*64}, {"prompt_sha256": "bad"}):
            with self.subTest(changes=changes), self.assertRaises(WritebackRejected):
                self.run_adapter(good, **changes)
        for raw in (b"not json", b"[]", good.decode("utf-8").encode("utf-16"),
                    b'{"summary":"s","summary":"t","edits":[]}'):
            with self.subTest(raw=raw), self.assertRaises(WritebackRejected):
                self.run_adapter(raw)

    def test_rejects_unknown_ambiguous_and_unchanged_edits(self):
        for edits in ((self.edit(path="c.py"),), (self.edit(before=" = 1"),),
                      (self.edit(after="x = 1"),), ()):
            with self.subTest(edits=edits), self.assertRaises(ArtifactRejected):
                self.run_adapter(self.retained(*edits))


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        policy, _, _, blobs = fixture()
        self.recipe = BootstrapRecipe("kinoko34077/example",7,True,"fixture",54,
                                     tuple(sorted(blobs)),policy["limits"])
        self.api = BootstrapFake(blobs)
        self.files,self.archive = package_generated_bytes(list(self.recipe.paths),self.recipe.limits,blobs)

    def plan(self):
        return plan_new_pr(self.api,self.recipe,HEAD,self.files,self.archive)

    def execute(self):
        return _execute_admitted_new_pr(self.api,self.recipe,HEAD,self.files,self.archive)

    def native_result(self, **changes):
        result = AcceptedNativeResult(
            repository=self.recipe.repository, repository_id=self.recipe.repository_id,
            owning_issue=self.recipe.owning_issue, source_head=HEAD,
            attempt_id="11111111-2222-4333-8444-555555555555",
            terminal_status="done", attempt_status="succeeded",
            changed_bytes=dict(self.api.files),
            accepted_sha256={f["path"]: f["sha256"] for f in self.files},
            oracle_receipt_sha256="a"*64, acceptance_receipt_sha256="b"*64,
            prior_observation="ABSENT",
        )
        return replace(result, **changes)

    def native_plan(self, result):
        return plan_accepted_native_pr(
            self.api, self.recipe, HEAD, "11111111-2222-4333-8444-555555555555",
            read_accepted_result=lambda locator: result,
        )

    def test_accepted_native_bytes_reuse_readonly_plan(self):
        result = self.native_result()
        got = self.native_plan(result)
        self.assertEqual(got, {
            **self.plan(), "native_attempt_id": result.attempt_id,
            "oracle_receipt_sha256": "a"*64, "acceptance_receipt_sha256": "b"*64,
        })
        self.assertFalse(got["writer_authorized"])
        self.assertFalse(got["writes_performed"])
        self.assertEqual(self.api.mutation_count, 0)

    def owner_observation(self):
        # These are no-network fixtures, not a native acceptance record.
        base = {p: b"old source" for p in self.recipe.paths}
        retained = dict(self.api.files)
        base["immutable.py"] = retained["immutable.py"] = b"fixed support"
        hashes = {p: hashlib.sha256(b).hexdigest() for p, b in retained.items()}
        original_hashes = {p: hashlib.sha256(b).hexdigest() for p, b in base.items()}
        attempt = self.native_result().attempt_id
        key = "sha256:" + "a"*64
        terminal = {"attempt_id": attempt, "status": "done", "execution_status": "succeeded",
                    "attempt_status": "succeeded", "card_id": "card", "run_id": "run", "session": "session"}
        snapshot = {"key": key, "head": HEAD, "source_hashes": hashes, "receipt": {
            "status": "RETAINED_NATIVE_SOURCE_SNAPSHOT_ONLY", "identity": terminal,
            "effects": 0, "can_authorize_execution": False, "changed_paths": sorted(self.recipe.paths),
            "source_hashes": hashes, "prior_receipt_sha256": {"attempt": "c"*64}}}
        snapraw = json.dumps(snapshot).encode()
        accepted = tuple(sorted((p, hashes[p]) for p in self.recipe.paths))
        binding = NativeEvidenceBinding(self.recipe.repository, self.recipe.repository_id,
            self.recipe.owning_issue, self.recipe.recipe_id, HEAD, attempt,
            hashlib.sha256(snapraw).hexdigest(), accepted)
        image = "localhost/example@sha256:" + "d"*64
        oracle = json.dumps({"passed": True, "test_count": 12, "exit": 0,
            "output_sha256": "e"*64, "image": image, "network_none": True,
            "read_only": True, "credential_mounts": False}).encode()
        now = datetime(2026, 12, 31, 0, 0, tzinfo=timezone.utc)
        acceptance = json.dumps({"task_ref": f"{self.recipe.repository}#{self.recipe.owning_issue}",
            "issue_body_sha256": "f"*64, "issue_read_at": "2026-12-31T00:00:00Z",
            "acceptance_scope": "exact verified attempt and recipe files",
            "status": "SATISFIED", "source_verified": True, "source_complete": True,
            "decision_authorized": True, "evidence_refs": [
            f"https://github.com/{self.recipe.repository}/issues/{self.recipe.owning_issue}#issuecomment-1"],
            "excluded_scopes": ["writer authority"]}).encode()
        return NativeOwnerObservation(
            key, original_hashes, terminal, snapraw, retained,
            binding, oracle, image, binding, acceptance, hashlib.sha256(oracle).hexdigest(),
            "f"*64, binding, "ABSENT"), now

    def primary_observation(self):
        # Synthetic fixture of the primary Owner schema; not real acceptance.
        old, now = self.owner_observation()
        key, attempt = old.stable_key, "1"*64
        locator = {"stable_key": key, "can_execute": False,
                   **{k: "2"*64 for k in ("proposal_sha256", "scope_sha256",
                       "source_task_sha256", "oracle_support_manifest_sha256")}}
        hashes = {p: hashlib.sha256(raw).hexdigest()
                  for p, raw in old.retained_bytes.items()}
        accepted = {p: hashes[p] for p in self.recipe.paths}
        modules = ("tests.test_generated_artifact_pr_bootstrap",)
        snap = {
            "status": "PRIMARY_RETAINED_CANDIDATE_OWNER_ARTIFACT_RETAINED",
            "stable_key": key, "source_head": HEAD, "locator": locator,
            "source_url": "https://github.com/kinoko34077/example/issues/54#issuecomment-1",
            "source_sha256": "3"*64, "card_id": "card-primary",
            "result_sha256": "4"*64, "prompt_sha256": "5"*64,
            "attempt_sha256": attempt, "original_sha256": old.source_sha256,
            "snapshot_sha256": hashes, "candidate_sha256": accepted,
            "changed_paths": sorted(self.recipe.paths),
            "candidate_archive_sha256": hashlib.sha256(self.archive).hexdigest(),
            "oracle_modules": list(modules), "effects": 0, "quality_accepted": False,
            "can_execute": False, "can_publish": False, "can_authorize_execution": False,
        }
        raw = json.dumps(snap).encode()
        binding = PrimaryEvidenceBinding(self.recipe.repository, self.recipe.repository_id,
            self.recipe.owning_issue, self.recipe.recipe_id, HEAD, key, attempt,
            hashlib.sha256(raw).hexdigest(), tuple(sorted(accepted.items())))
        oracle = json.dumps({**json.loads(old.oracle_bytes), "key": key, "head": HEAD,
            "attempt_sha256": attempt, "snapshot_sha256": binding.snapshot_sha256,
            "oracle_modules": list(modules)}).encode()
        observed = PrimaryOwnerObservation(key, snap["source_url"], "3"*64,
            old.source_sha256, locator, snap["card_id"], "4"*64, "5"*64, modules,
            raw, old.retained_bytes, binding, oracle, old.expected_oracle_image,
            binding, old.acceptance_bytes, hashlib.sha256(oracle).hexdigest(),
            old.observed_issue_body_sha256, binding, "ABSENT")
        return observed, now

    def primary_plan(self, observed, now, locator="1"*64):
        return plan_accepted_primary_pr(self.api, self.recipe, HEAD, locator,
            read_verified_owner=lambda _: observed, now=now)

    def test_primary_owner_real_schema_reuses_readonly_plan(self):
        observed, now = self.primary_observation()
        with (patch("tools.generated_artifact_pr_bootstrap.package_generated_bytes",
                    wraps=package_generated_bytes) as package,
              patch("zipfile.ZipFile", wraps=zipfile.ZipFile) as zip_open):
            got = self.primary_plan(observed, now)
        self.assertEqual(package.call_count, 1)
        self.assertEqual(sum(call.args[1] == "r" for call in zip_open.call_args_list), 1)
        self.assertEqual(got, {**self.plan(), "primary_attempt_sha256": "1"*64,
            "oracle_receipt_sha256": hashlib.sha256(observed.oracle_bytes).hexdigest(),
            "acceptance_receipt_sha256": hashlib.sha256(observed.acceptance_bytes).hexdigest()})
        self.assertEqual(self.api.mutation_count, 0)

    def test_primary_owner_rejects_wrong_or_unbound_source(self):
        observed, now = self.primary_observation()
        for changes in ({"effects": False}, {"quality_accepted": True},
                        {"can_publish": True}, {"changed_paths": []},
                        {"attempt_sha256": "9"*64}, {"candidate_archive_sha256": "9"*64},
                        {"locator": {**observed.locator, "can_execute": True}}):
            snapshot = json.dumps({**json.loads(observed.snapshot_bytes), **changes}).encode()
            with self.subTest(changes=changes), self.assertRaises(WritebackRejected):
                self.primary_plan(replace(observed, snapshot_bytes=snapshot), now)
        for alternative in (None, {"accepted": True}, self.owner_observation()[0],
            replace(observed, source_sha256="0"*64),
            replace(observed, retained_bytes={**observed.retained_bytes, "immutable.py": b"changed"}),
            replace(observed, prior_binding=replace(observed.prior_binding, recipe_id="wrong")),
            replace(observed, acceptance_binding=replace(observed.acceptance_binding, attempt_sha256="9"*64)),
            replace(observed, observed_issue_body_sha256="9"*64),
            replace(observed, prior_observation="UNKNOWN")):
            with self.subTest(alternative=type(alternative).__name__), self.assertRaises(WritebackRejected):
                self.primary_plan(alternative, now)
        for changes in ({"passed": False}, {"attempt_sha256": "9"*64},
                        {"oracle_modules": []}, {"snapshot_sha256": "9"*64},
                        {"network_none": False}, {"credential_mounts": True}):
            oracle = json.dumps({**json.loads(observed.oracle_bytes), **changes}).encode()
            with self.subTest(changes=changes), self.assertRaises(WritebackRejected):
                self.primary_plan(replace(observed, oracle_bytes=oracle,
                    acceptance_oracle_sha256=hashlib.sha256(oracle).hexdigest()), now)
        with self.assertRaises(WritebackRejected):
            self.primary_plan(observed, now, self.native_result().attempt_id)
        self.assertEqual(self.api.mutation_count, 0)

    def test_primary_owner_prior_replay_and_current_main(self):
        observed, now = self.primary_observation()
        self.execute()
        n = self.api.mutation_count
        with self.assertRaises(WritebackRejected):
            self.primary_plan(observed, now)
        replay = replace(observed, prior_observation="VERIFIED_REPLAY", prior_pr_number=1)
        self.assertEqual(self.primary_plan(replay, now)["status"], "NO_OP_REPLAY")
        with self.assertRaises(WritebackRejected):
            self.primary_plan(replace(replay, prior_pr_number=2), now)
        self.api.main = "9"*40
        with self.assertRaises(WritebackRejected):
            self.primary_plan(replay, now)
        self.assertEqual(self.api.mutation_count, n)

    def test_owner_adapter_validates_exact_bytes_then_reuses_existing_planner(self):
        observed, now = self.owner_observation()
        result = read_accepted_native_result(self.recipe, HEAD, self.native_result().attempt_id,
                    read_verified_owner=lambda _: observed, now=now)
        self.assertEqual(result.changed_bytes, self.api.files)
        self.assertEqual(result.oracle_receipt_sha256, hashlib.sha256(observed.oracle_bytes).hexdigest())
        self.assertEqual(result.acceptance_receipt_sha256, hashlib.sha256(observed.acceptance_bytes).hexdigest())
        plan = self.native_plan(result)
        self.assertEqual(plan["status"], "CREATE_BRANCH")
        self.assertFalse(plan["writer_authorized"])
        self.assertEqual(self.api.mutation_count, 0)

    def test_owner_adapter_rejects_unbound_or_changed_evidence(self):
        observed, now = self.owner_observation()
        attempt = self.native_result().attempt_id
        oracle = json.loads(observed.oracle_bytes)
        oracle["passed"] = False
        bad_oracle = json.dumps(oracle).encode()
        rejected = [
            None, True, {"accepted": True},
            replace(observed, terminal_identity={**observed.terminal_identity, "status": "blocked"}),
            replace(observed, retained_bytes={**observed.retained_bytes, "immutable.py": b"changed"}),
            replace(observed, retained_bytes={**observed.retained_bytes, self.recipe.paths[0]: b"tampered"}),
            replace(observed, snapshot_bytes=observed.snapshot_bytes + b" "),
            replace(observed, oracle_binding=replace(observed.oracle_binding, attempt_id="wrong")),
            replace(observed, acceptance_binding=replace(observed.acceptance_binding, source_head="9"*40)),
            replace(observed, prior_binding=replace(observed.prior_binding, recipe_id="wrong")),
            replace(observed, oracle_bytes=bad_oracle,
                    acceptance_oracle_sha256=hashlib.sha256(bad_oracle).hexdigest()),
            replace(observed, acceptance_oracle_sha256="0"*64),
            replace(observed, expected_oracle_image="other@sha256:" + "0"*64),
            replace(observed, acceptance_bytes=b'{"status":"SATISFIED"}'),
            replace(observed, observed_issue_body_sha256="9"*64),
            replace(observed, prior_observation="UNKNOWN"),
            replace(observed, snapshot_bytes=b'{"head":"a","head":"b"}'),
        ]
        for v in rejected:
            with self.subTest(type=type(v).__name__), self.assertRaises(WritebackRejected):
                read_accepted_native_result(self.recipe, HEAD, attempt,
                         read_verified_owner=lambda _: v, now=now)
        self.assertEqual(self.api.mutation_count, 0)

    def test_owner_adapter_preserves_exact_prior_pr_observation(self):
        observed, now = self.owner_observation()
        self.execute()
        n = self.api.mutation_count
        accepted = read_accepted_native_result(self.recipe, HEAD, self.native_result().attempt_id,
                    read_verified_owner=lambda _: replace(observed, prior_observation="VERIFIED_REPLAY", prior_pr_number=1),
                    now=now)
        self.assertEqual(self.native_plan(accepted)["status"], "NO_OP_REPLAY")
        self.assertEqual(self.api.mutation_count, n)

    def test_invalid_native_base_rejected_before_owner_or_api_reads(self):
        def unexpected_read(locator):
            self.fail("invalid base must not reach the trusted reader")
        for base in (None, "main", "a"*39, "A"*40, "z"*40):
            with self.subTest(base=base), self.assertRaises(WritebackRejected):
                plan_accepted_native_pr(
                    object(), self.recipe, base,
                    "11111111-2222-4333-8444-555555555555",
                    read_accepted_result=unexpected_read,
                )

    def test_native_unverified_or_wrong_binding_has_no_plan(self):
        for result in (None, True, {"status": "done", "accepted": True},
                       self.native_result(terminal_status="blocked"),
                       self.native_result(attempt_status="failed"),
                       self.native_result(owning_issue=55),
                       self.native_result(repository="kinoko34077/other"),
                       self.native_result(repository_id=8),
                       self.native_result(repository_id=True),
                       self.native_result(owning_issue=True),
                       self.native_result(source_head="9"*40),
                       self.native_result(attempt_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"),
                       self.native_result(changed_bytes={}),
                       self.native_result(accepted_sha256={}),
                       self.native_result(accepted_sha256={
                           path: "0"*64 for path in self.api.files}),
                       self.native_result(changed_bytes={
                           **self.api.files, "extra/unlisted.txt": b"x"}),
                       self.native_result(changed_bytes={
                           path: raw for path, raw in list(self.api.files.items())[1:]}),
                       self.native_result(changed_bytes={
                           path: "text" for path in self.api.files}),
                       self.native_result(prior_observation="ABSENT", prior_pr_number=1),
                       self.native_result(prior_observation="VERIFIED_REPLAY",
                                          prior_pr_number=0),
                       self.native_result(prior_observation="VERIFIED_REPLAY",
                                          prior_pr_number=True),
                       self.native_result(oracle_receipt_sha256=""),
                       self.native_result(acceptance_receipt_sha256=""),
                       self.native_result(prior_observation="UNKNOWN")):
            with self.subTest(result=type(result).__name__):
                with self.assertRaises(WritebackRejected):
                    self.native_plan(result)
        self.assertEqual(self.api.mutation_count, 0)

    def test_native_attempt_locator_must_be_canonical_lowercase_uuid(self):
        for locator in ("", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeee",
                        "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeeg",
                        "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE", None, 1):
            # The owner result echoes the locator, so only the format check can reject it.
            result = self.native_result(attempt_id=locator)
            with self.subTest(locator=locator):
                with self.assertRaises(WritebackRejected):
                    plan_accepted_native_pr(
                        self.api, self.recipe, HEAD, locator,
                        read_accepted_result=lambda _locator, r=result: r)
        self.assertEqual(self.api.mutation_count, 0)

    def test_native_prior_effect_requires_exact_verified_replay(self):
        self.execute()
        n = self.api.mutation_count
        with self.assertRaises(WritebackRejected):
            self.native_plan(self.native_result())
        with self.assertRaises(WritebackRejected):
            self.native_plan(self.native_result(prior_observation="VERIFIED_REPLAY", prior_pr_number=2))
        got = self.native_plan(self.native_result(prior_observation="VERIFIED_REPLAY", prior_pr_number=1))
        self.assertEqual(got["status"], "NO_OP_REPLAY")
        self.assertEqual(got["pr_number"], 1)
        self.assertFalse(got["writer_authorized"])
        self.assertFalse(got["writes_performed"])
        self.assertEqual(self.api.mutation_count, n)

    def test_native_uncorrelated_existing_branch_has_no_plan(self):
        self.api.fail_pr = True
        with self.assertRaises(WritebackRejected):
            self.execute()
        self.assertEqual(self.plan()["status"], "CREATE_PR")
        n = self.api.mutation_count
        with self.assertRaises(WritebackRejected):
            self.native_plan(self.native_result())
        self.assertEqual(self.api.mutation_count, n)

    def test_native_no_meaningful_change_or_missing_prior_pr_has_no_plan(self):
        with self.assertRaises(WritebackRejected):
            self.native_plan(self.native_result(prior_observation="VERIFIED_REPLAY", prior_pr_number=1))
        self.api.first_blob_shas = {p: hashlib.sha1(v).hexdigest()
                                    for p,v in self.api.files.items()}
        self.api.objects.update({self.api.first_blob_shas[p]:v for p,v in self.api.files.items()})
        with self.assertRaises(WritebackRejected):
            self.native_plan(self.native_result())
        self.assertEqual(self.api.mutation_count, 0)

    def test_dry_run_and_create_then_exact_replay(self):
        self.assertEqual(self.plan()["status"],"CREATE_BRANCH")
        self.assertFalse(self.plan()["writer_authorized"])
        self.assertEqual(self.api.mutation_count,0)
        self.assertEqual(self.execute()["status"],"PR_CREATED")
        self.assertIn("Owning-Issue: #54", self.api.prs[0]["body"])
        self.assertIn("- Formal review required: yes", self.api.prs[0]["body"])
        n=self.api.mutation_count
        self.assertEqual(self.execute()["status"],"NO_OP_REPLAY")
        self.assertEqual(self.api.mutation_count,n)

    def test_resume_ref_created_but_pr_failed(self):
        self.api.fail_pr=True
        with self.assertRaises(WritebackRejected):
            self.execute()
        self.api.fail_pr=False
        self.assertEqual(self.plan()["status"],"CREATE_PR")
        n=self.api.mutation_count
        self.assertEqual(self.execute()["status"],"PR_CREATED")
        self.assertEqual(self.api.mutation_count,n+1)

    def test_lost_pr_response_resumes_without_duplicate(self):
        self.api.lost_pr_response=True
        with self.assertRaises(WritebackRejected):
            self.execute()
        n=self.api.mutation_count
        self.assertEqual(self.execute()["status"],"NO_OP_REPLAY")
        self.assertEqual(self.api.mutation_count,n)

    def test_unprotected_public_and_stale_main_fail_before_write(self):
        for attr,value in (("main_protected",False),("private",False),("main","9"*40)):
            with self.subTest(attr=attr):
                old=getattr(self.api,attr)
                setattr(self.api,attr,value)
                with self.assertRaises(WritebackRejected):
                    self.execute()
                self.assertEqual(self.api.mutation_count,0)
                setattr(self.api,attr,old)

    def test_main_moves_after_commit_no_ref_or_pr(self):
        self.api.move_after_commit=True
        with self.assertRaises(WritebackRejected):
            self.execute()
        self.assertIsNone(self.api.ref)
        self.assertEqual(self.api.prs,[])

    def test_mismatched_ref_and_closed_pr_fail_without_more_writes(self):
        self.execute()
        n=self.api.mutation_count
        self.api.prs[0]["state"]="closed"
        with self.assertRaises(WritebackRejected):
            self.execute()
        self.api.prs[0]["state"]="open"
        self.api.extra_diff=True
        with self.assertRaises(WritebackRejected):
            self.execute()
        self.assertEqual(self.api.mutation_count,n)

    def test_stale_pr_base_rejected_without_mutation(self):
        self.execute()
        n = self.api.mutation_count
        self.api.prs[0]["base"]["sha"] = "9"*40
        with self.assertRaises(WritebackRejected):
            self.execute()
        self.assertEqual(self.api.mutation_count,n)

    def test_tampered_archive_rejected_before_writes(self):
        bad = copy.deepcopy(self.files)
        bad[0]["sha256"] = "0"*64
        with patch("tools.generated_artifact_pr_bootstrap._read_files") as read_files:
            with self.assertRaises(ArtifactRejected):
                _execute_admitted_new_pr(self.api,self.recipe,HEAD,bad,self.archive)
            read_files.assert_not_called()
        self.assertEqual(self.api.mutation_count,0)

    def test_manifest_and_limits_changes_during_reads_reject(self):
        for kind in ("manifest", "limits"):
            with self.subTest(kind=kind):
                self.setUp()
                original = self.api.get

                def changing(path):
                    if path == "/git/trees/" + ROOT:
                        if kind == "manifest":
                            self.files[0]["sha256"] = "0" * 64
                        else:
                            self.recipe.limits["max_total_bytes"] = 1
                    return original(path)

                with patch.object(self.api, "get", side_effect=changing):
                    with self.assertRaises(ArtifactRejected):
                        self.plan()
                self.assertEqual(self.api.mutation_count, 0)

    def test_manifest_reordering_during_reads_preserves_receipt(self):
        expected = self.plan()
        original = self.api.get

        def reorder(path):
            if path == "/git/trees/" + ROOT:
                self.files.reverse()
            return original(path)

        with patch.object(self.api, "get", side_effect=reorder):
            self.assertEqual(self.plan(), expected)
        self.assertEqual(self.api.mutation_count, 0)

    def test_unchanged_source_requires_no_branch(self):
        self.api.first_blob_shas = {p: hashlib.sha1(v).hexdigest()
                                    for p,v in self.api.files.items()}
        self.api.objects.update({self.api.first_blob_shas[p]:v for p,v in self.api.files.items()})
        self.assertEqual(self.plan()["status"],"NO_OP")
        self.assertEqual(self.execute()["status"],"NO_OP")
        self.assertEqual(self.api.mutation_count,0)

    def test_branch_collision(self):
        self.api.ref={"ref":"refs/heads/unrelated","object":{"sha":NEW_HEAD}}
        with self.assertRaises(WritebackRejected):
            self.execute()
        self.assertEqual(self.api.mutation_count,0)

if __name__ == "__main__":
    unittest.main()
