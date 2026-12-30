import unittest
from tools.development_reconciler import evaluate_pr

def base(**changes):
    facts = dict(task_ref="o/r#1", task_kind="FINITE", task_open=True,
                 acceptance_satisfied=True, pr_number=7, pr_state="OPEN",
                 pr_head_sha="a"*40, expected_head_sha="a"*40,
                 checks="PASS", formal_review="PASS", different_reviewer_required=False,
                 different_reviewer="MISSING", request_changes=False, blocking_finding=False,
                 owning_blocker=False, human_gate=False, external_wait=False, mergeable=True,
                 revertible=True, current_state_changed=False, control_changed=False,
                 evidence_complete=True)
    facts.update(changes)
    return facts

class BooleanFacts(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(evaluate_pr(base()).transition, "MERGE_PR")
    def test_unknown_mergeability(self):
        self.assertEqual(evaluate_pr(base(mergeable=None)).disposition, "NEEDS_EVIDENCE")
    def test_invalid_boolean_facts(self):
        fields = ("task_open", "acceptance_satisfied", "evidence_complete", "human_gate",
                  "revertible", "external_wait", "request_changes", "blocking_finding",
                  "different_reviewer_required", "owning_blocker", "mergeable",
                  "current_state_changed", "control_changed")
        for state in ("OPEN", "MERGED"):
            for field in fields:
                for value in ("false", 1, 0, None):
                    if field == "mergeable" and value is None:
                        continue
                    with self.subTest(state=state, field=field, value=value):
                        d = evaluate_pr(base(pr_state=state, **{field: value}))
                        self.assertEqual(d.disposition, "NEEDS_EVIDENCE")
