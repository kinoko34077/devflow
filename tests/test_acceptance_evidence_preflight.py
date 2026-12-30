import hashlib
import unittest
from datetime import datetime, timezone

from tools.acceptance_evidence_preflight import (
    acceptance_preflight,
    outcome_observation_preflight,
)
from tools.development_reconciler import evaluate_pr, execute_merge, execute_post_merge
from tests.test_development_reconciler import base

TASK = "kinoko34077/devflow#798"
BODY = "Current owning Issue body: local MCP accepted; Inbox completeness excluded"
SHA = hashlib.sha256(BODY.encode()).hexdigest()


def proof(**overrides):
    value = {
        "task_ref": TASK, "issue_body_sha256": SHA,
        "issue_read_at": "2026-10-27T00:00:00Z",
        "acceptance_scope": "bounded Windows local MCP availability",
        "status": "SATISFIED", "source_verified": True,
        "source_complete": True, "decision_authorized": True,
        "evidence_refs": ["https://github.com/kinoko34077/devflow/issues/531#issuecomment-6366311495"],
        "excluded_scopes": ["global Inbox completeness", "original historical failure cause"],
    }
    value.update(overrides)
    return value


class AcceptanceEvidenceTests(unittest.TestCase):
    def check(self, value):
        return acceptance_preflight(value, task_ref=TASK, observed_issue_body_sha256=SHA, now=datetime(2026, 10, 27, 0, 5, tzinfo=timezone.utc))

    def test_bounded_current_issue_acceptance_passes_without_overclaim(self):
        result = self.check(proof())
        self.assertEqual(result["status"], "VERIFIED_SCOPE_DECISION")
        self.assertTrue(result["scope_acceptance_satisfied"])
        self.assertFalse(result["acceptance_satisfied"])
        self.assertEqual(result["excluded_scopes"], ("global Inbox completeness", "original historical failure cause"))

    def test_older_pr_claim_cannot_override_current_issue_revision(self):
        result = self.check(proof(issue_body_sha256="a"*64))
        self.assertEqual(result["reason"], "STALE_OWNING_ISSUE_REVISION")
        self.assertFalse(result["evidence_complete"])

    def test_merge_and_ci_alone_do_not_attest_success(self):
        for patch in ({"decision_authorized": False}, {"source_verified": False},
                      {"source_complete": False}, {"evidence_refs": []},
                      {"status": "UNKNOWN"}, {"task_ref": "kinoko34077/devflow#799"}):
            with self.subTest(patch=patch):
                result = self.check(proof(**patch))
                self.assertFalse(result["evidence_complete"])
                self.assertFalse(result["acceptance_satisfied"])

    def test_rejected_scope_is_not_positive_acceptance(self):
        result = self.check(proof(status="UNSATISFIED"))
        self.assertTrue(result["evidence_complete"])
        self.assertFalse(result["scope_acceptance_satisfied"])
        self.assertFalse(result["acceptance_satisfied"])

    def test_scoped_satisfied_never_closes_whole_task(self):
        result = self.check(proof())
        self.assertTrue(result["evidence_complete"])
        self.assertFalse(result["acceptance_satisfied"])

    def test_rejects_old_freshness_and_unanchored_or_duplicate_refs(self):
        for p in ({"issue_read_at": "2026-10-26T23:00:00Z"},
                  {"issue_read_at": "invalid"},
                  {"evidence_refs": ["https://github.com/kinoko34077/devflow/issues/531"]},
                  {"evidence_refs": ["https://github.com/kinoko34077/other/issues/531?x=1"]},
                  {"evidence_refs": ["https://github.com/kinoko34077/devflow/issues/531#issuecomment-1"] * 2}):
            with self.subTest(p=p):
                self.assertFalse(self.check(proof(**p))["evidence_complete"])

    def test_untrusted_or_incomplete_proof_cannot_trigger_existing_reconciler(self):
        result = self.check(proof())
        pr = {
            "task_ref": TASK, "task_kind": "FINITE", "task_open": True,
            "acceptance_satisfied": result["acceptance_satisfied"],
            "pr_number": 799, "pr_state": "MERGED", "pr_head_sha": "a"*40,
            "expected_head_sha": "a"*40, "checks": "PASS", "formal_review": "PASS",
            "different_reviewer_required": False, "different_reviewer": "PASS",
            "request_changes": False, "blocking_finding": False, "owning_blocker": False,
            "human_gate": False, "external_wait": False, "mergeable": True,
            "revertible": True, "current_state_changed": True,
            "control_changed": True, "evidence_complete": result["evidence_complete"],
        }
        decision = evaluate_pr(pr)
        self.assertEqual(decision.disposition, "NO_ACTION")
        self.assertIsNone(decision.transition)


class PRScopeEvidenceTests(unittest.TestCase):
    # Entirely synthetic positive packet: no live acceptance or action.
    PR_REF = "kinoko34077/devflow#799"
    HEAD = "a" * 40
    NOW = datetime(2026, 10, 27, 0, 5, tzinfo=timezone.utc)

    def typed(self, **overrides):
        return proof(pr_ref=self.PR_REF, pr_head_sha=self.HEAD, **overrides)

    def assess(self, packet, **overrides):
        args = dict(task_ref=TASK, observed_issue_body_sha256=SHA,
                    now=self.NOW, observed_pr_ref=self.PR_REF,
                    observed_pr_head_sha=self.HEAD)
        args.update(overrides)
        return acceptance_preflight(packet, **args)

    def decision(self, packet, *, state="OPEN", **overrides):
        evidence = base(task_ref=TASK, pr_number=799, pr_state=state,
                        pr_head_sha=self.HEAD, expected_head_sha=self.HEAD,
                        acceptance_satisfied=False)
        evidence.update(overrides)
        return evaluate_pr(evidence, scope_acceptance_evidence=packet,
                           observed_issue_body_sha256=SHA,
                           observed_pr_ref=self.PR_REF, now=self.NOW)

    def test_typed_merge_is_bound_to_exact_repository_before_transport(self):
        decision = self.decision(self.typed())
        self.assertEqual(decision.pr_ref, self.PR_REF)

        class Transport:
            def __init__(self):
                self.reads, self.merges = [], []
            def get_pr(inner, repo, number):
                inner.reads.append((repo, number))
                return {"state": "open", "head_sha": self.HEAD, "merged": bool(inner.merges)}
            def merge_pr(inner, repo, number, head):
                inner.merges.append((repo, number, head))
                return True

        wrong = Transport()
        result = execute_merge(decision, wrong, "kinoko34077/other")
        self.assertFalse(result.applied)
        self.assertEqual(result.disposition, "NEEDS_EVIDENCE")
        self.assertEqual((wrong.reads, wrong.merges), ([], []))
        right = Transport()
        self.assertTrue(execute_merge(decision, right, "kinoko34077/devflow").applied)
        self.assertEqual(right.merges, [("kinoko34077/devflow", 799, self.HEAD)])

    def test_typed_post_merge_requires_exact_reobserved_pr_ref(self):
        decision = self.decision(self.typed(), state="MERGED", acceptance_satisfied=True)
        self.assertEqual(decision.pr_ref, self.PR_REF)

        class Transport:
            def __init__(self, ref):
                self.ref, self.writes = ref, []
            def get_reconciliation_state(inner, task, number):
                return dict(task_ref=task, pr_number=number, pr_head_sha=self.HEAD,
                            pr_merged=True, acceptance_satisfied=True, human_gate=False,
                            external_wait=False, owning_blocker=False, pr_ref=inner.ref)
            def close_task(inner, task):
                inner.writes.append(task)
                return True
            def update_current_state(inner, task):
                return False
            def update_control(inner, task):
                return False

        for ref in (None, "kinoko34077/other#799"):
            wrong = Transport(ref)
            self.assertEqual(execute_post_merge(decision, wrong).disposition, "NEEDS_EVIDENCE")
            self.assertEqual(wrong.writes, [])
        right = Transport(self.PR_REF)
        self.assertTrue(execute_post_merge(decision, right).applied)
        self.assertEqual(right.writes, [TASK])

    def test_exact_typed_scope_projects_only_pr_acceptance(self):
        result = self.assess(self.typed())
        self.assertTrue(result["pr_scope_acceptance_satisfied"])
        self.assertFalse(result["acceptance_satisfied"])
        self.assertEqual((result["pr_ref"], result["pr_head_sha"]),
                         (self.PR_REF, self.HEAD))
        self.assertEqual(self.decision(self.typed()).transition, "MERGE_PR")
        merged = self.decision(self.typed(), state="MERGED")
        self.assertEqual(merged.disposition, "NO_ACTION")
        self.assertNotIn("CLOSE_OWNING_TASK", merged.actions)

    def test_binding_and_existing_provenance_fail_closed(self):
        cases = (
            proof(), # legacy owner-only scope packet cannot be reused for PR
            {**self.typed(), "pr_ref": "kinoko34077/other#799"},
            {**self.typed(), "pr_head_sha": "b" * 40},
            {**self.typed(), "issue_body_sha256": "b" * 64},
            {**self.typed(), "decision_authorized": False},
            {**self.typed(), "source_verified": False},
            {**self.typed(), "source_complete": False},
            {**self.typed(), "status": "UNKNOWN"},
            {**self.typed(), "status": []},
            {**self.typed(), "source_verified": "true"},
        )
        for packet in cases:
            with self.subTest(packet=packet):
                result = self.assess(packet)
                self.assertFalse(result["evidence_complete"])
                self.assertNotIn("pr_scope_acceptance_satisfied", result)
                self.assertEqual(self.decision(packet).disposition, "NEEDS_EVIDENCE")

    def test_explicit_negative_and_independent_pr_gates(self):
        negative = self.typed(status="UNSATISFIED")
        self.assertFalse(self.assess(negative)["pr_scope_acceptance_satisfied"])
        self.assertEqual(self.decision(negative).disposition, "NO_ACTION")
        for overrides, expected in (
            ({"formal_review": "STALE"}, "NEEDS_EVIDENCE"),
            ({"checks": "PENDING"}, "WAIT_EXTERNAL"),
            ({"human_gate": True}, "NEEDS_HUMAN"),
            ({"pr_number": 800}, "NEEDS_EVIDENCE"),
            ({"pr_scope_acceptance_satisfied": True}, "NEEDS_EVIDENCE"),
        ):
            with self.subTest(overrides=overrides):
                self.assertEqual(self.decision(self.typed(), **overrides).disposition,
                                 expected)

    def test_bound_packet_without_independent_observed_pr_is_not_legacy(self):
        result = acceptance_preflight(self.typed(), task_ref=TASK,
                      observed_issue_body_sha256=SHA, now=self.NOW)
        self.assertFalse(result["evidence_complete"])

    def test_real_partial_pr_prose_cannot_be_promoted_to_typed_decision(self):
        # Actual #127 merged, #84 OPEN; owner body hash observed 2026-12-30.
        # Owner comments 8209100904/8209251538 are free text, not typed input.
        head = "5539c142e0231c27cdb6d519c2c78149238e5216"
        evidence = base(task_ref="kinoko34077/Micro-Chordbot#84", pr_number=127,
                        pr_head_sha=head, expected_head_sha=head,
                        pr_state="MERGED", acceptance_satisfied=False)
        decision = evaluate_pr(evidence,
            observed_issue_body_sha256="82c541f6d28768fffa417fc20f2feae771f6b733520c5b69d364705012df2288",
            observed_pr_ref="kinoko34077/Micro-Chordbot#127",
            scope_acceptance_evidence=None,
            now=datetime(2026, 12, 30, 4, 12, tzinfo=timezone.utc))
        self.assertEqual(decision.disposition, "NEEDS_EVIDENCE")
        self.assertIsNone(decision.transition)
        self.assertFalse(decision.actions)


class OutcomeObservationPreflightTests(unittest.TestCase):
    TASK = "kinoko34077/devflow#839"
    CURRENT_SHA = "b" * 64
    COMMENT = "https://github.com/kinoko34077/japanese-orthography/issues/310#issuecomment-6106750343"

    def packet(self, **overrides):
        value = {
            "task_ref": self.TASK,
            "issue_body_sha256": self.CURRENT_SHA,
            "required_surface": "PUBLIC_BROWSER",
            "required_target": "git:f38d562edfda0bbaefaa3e1b6d71ccb078c26364",
            "observed_surface": "PUBLIC_BROWSER",
            "observed_target": "git:f38d562edfda0bbaefaa3e1b6d71ccb078c26364",
            "observed_result": "SUCCESS",
            "evidence_refs": [self.COMMENT],
        }
        value.update(overrides)
        return value

    def assess(self, packet):
        return outcome_observation_preflight(
            packet,
            task_ref=self.TASK,
            observed_issue_body_sha256=self.CURRENT_SHA,
        )

    def test_aligned_public_browser_artifact_is_only_declared_consistent(self):
        result = self.assess(self.packet())
        self.assertEqual(result["status"], "DECLARED_ALIGNED")
        self.assertTrue(result["packet_complete"])
        self.assertEqual(result["observed_result"], "SUCCESS")
        self.assertEqual(result["source_verification"], "NOT_PERFORMED")
        self.assertFalse(result["acceptance_satisfied"])
        self.assertFalse(result["can_authorize_execution"])

    def test_fixture_observation_cannot_substitute_for_public_browser_surface(self):
        result = self.assess(self.packet(observed_surface="FIXTURE_PARITY"))
        self.assertEqual(result["status"], "DECLARED_MISMATCH")
        self.assertEqual(result["reason"], "SURFACE_MISMATCH")
        self.assertEqual(result["observed_result"], "SUCCESS")
        self.assertFalse(result["acceptance_satisfied"])

    def test_artifact_revision_mismatch_is_reported_separately(self):
        result = self.assess(self.packet(observed_target="git:ccb788aeeda0c5dee1e37b57aa1e8a26f7bb4769"))
        self.assertEqual(result["status"], "DECLARED_MISMATCH")
        self.assertEqual(result["reason"], "TARGET_MISMATCH")

    def test_failure_and_valid_negative_are_preserved_without_becoming_acceptance(self):
        for observed_result in ("FAILURE", "VALID_NEGATIVE"):
            with self.subTest(observed_result=observed_result):
                result = self.assess(self.packet(observed_result=observed_result))
                self.assertEqual(result["status"], "DECLARED_ALIGNED")
                self.assertEqual(result["observed_result"], observed_result)
                self.assertFalse(result["acceptance_satisfied"])

    def test_unknown_target_preserves_reported_failure_but_stays_unknown(self):
        result = self.assess(self.packet(observed_target=None, observed_result="FAILURE"))
        self.assertEqual(result["status"], "UNKNOWN")
        self.assertEqual(result["reason"], "TARGET_IDENTITY_UNKNOWN")
        self.assertEqual(result["observed_result"], "FAILURE")
        self.assertFalse(result["packet_complete"])

    def test_live_gesture_ime_report_remains_physical_failure_with_unknown_ipa(self):
        report = {
            "task_ref": "kinoko34077/gesture-ime#203",
            "issue_body_sha256": "c" * 64,
            "required_surface": "PHYSICAL_RUNTIME",
            "required_target": "installed-ipa:identified-build",
            "observed_surface": "PHYSICAL_RUNTIME",
            "observed_target": None,
            "observed_result": "FAILURE",
            "evidence_refs": [
                "https://github.com/kinoko34077/gesture-ime/issues/203#issuecomment-6116020441",
            ],
        }
        result = outcome_observation_preflight(
            report, task_ref="kinoko34077/gesture-ime#203",
            observed_issue_body_sha256="c" * 64,
        )
        self.assertEqual(result["status"], "UNKNOWN")
        self.assertEqual(result["reason"], "TARGET_IDENTITY_UNKNOWN")
        self.assertEqual(result["observed_result"], "FAILURE")
        self.assertFalse(result["acceptance_satisfied"])

    def test_missing_evidence_stays_needs_evidence(self):
        result = self.assess(self.packet(evidence_refs=[]))
        self.assertEqual(result["status"], "NEEDS_EVIDENCE")
        self.assertEqual(result["reason"], "EVIDENCE_REFERENCE_MISSING")

    def test_stale_issue_body_and_wrong_task_cannot_be_reconciled(self):
        for patch, reason in (
            ({"issue_body_sha256": "c" * 64}, "STALE_OWNING_ISSUE_REVISION"),
            ({"task_ref": "kinoko34077/devflow#840"}, "TASK_REF_MISMATCH"),
        ):
            with self.subTest(patch=patch):
                result = self.assess(self.packet(**patch))
                self.assertEqual(result["status"], "NEEDS_EVIDENCE")
                self.assertEqual(result["reason"], reason)
                self.assertFalse(result["acceptance_satisfied"])

    def test_unknown_and_not_run_are_distinct_from_failure(self):
        for result_value, expected_status in (("UNKNOWN", "UNKNOWN"), ("NOT_RUN", "NOT_RUN")):
            with self.subTest(result_value=result_value):
                result = self.assess(self.packet(observed_result=result_value, evidence_refs=[]))
                self.assertEqual(result["status"], expected_status)
                self.assertEqual(result["observed_result"], result_value)
                self.assertFalse(result["acceptance_satisfied"])

    def test_invalid_or_unanchored_reference_is_not_evidence(self):
        for ref in ("https://github.com/kinoko34077/japanese-orthography/issues/310",
                    "https://example.com/evidence"):
            with self.subTest(ref=ref):
                result = self.assess(self.packet(evidence_refs=[ref]))
                self.assertEqual(result["status"], "NEEDS_EVIDENCE")
                self.assertEqual(result["reason"], "EVIDENCE_REFERENCE_INVALID")

    def test_untrusted_json_types_return_needs_evidence_without_crashing(self):
        for patch in (
            {"observed_result": []},
            {"evidence_refs": [{}]},
            {"required_surface": ["PUBLIC_BROWSER"]},
            {"observed_target": {"sha": "f38d562"}},
        ):
            with self.subTest(patch=patch):
                result = self.assess(self.packet(**patch))
                self.assertEqual(result["status"], "NEEDS_EVIDENCE")
                self.assertFalse(result["acceptance_satisfied"])


if __name__ == "__main__":
    unittest.main()
