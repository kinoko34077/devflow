"""Read-only collector fixtures; no GitHub side effects."""
import copy
import hashlib
import json
from datetime import datetime, timezone
import unittest
from unittest import mock
from io import StringIO
from contextlib import redirect_stdout

from tools.pr_scope_source import collect_scope_candidate
from tools import review_readiness
from tools.review_readiness import ReadinessResult

REPO = "kinoko34077/example"
OWNER = "kinoko34077/devflow"
PR = 12
ISSUE = 42
HEAD = "a" * 40
BASE = "b" * 40
NOW = datetime(2026, 12, 30, 4, 20, tzinfo=timezone.utc)
API = "https://api.github.com/repos/"
WEB = "https://github.com/"
BODY = "Current bounded scope; full Owner not accepted."


class ScopeSourceTests(unittest.TestCase):
    def fixture(self):
        owner_url = f"{WEB}{OWNER}/issues/{ISSUE}"
        actor = {"id": 79015263, "login": "kinoko34077"}
        source = {
            "task_ref": f"{OWNER}#{ISSUE}",
            "issue_body_sha256": hashlib.sha256(BODY.encode()).hexdigest(),
            "acceptance_scope": "synthetic bounded regression",
            "status": "SATISFIED",
            "evidence_refs": [owner_url + "#issuecomment-5"],
            "excluded_scopes": ["Owner completion", "production effect"],
            "evidence_ref_sha256": {owner_url+"#issuecomment-5": hashlib.sha256(b"Test evidence").hexdigest()},
            "pr_ref": f"{REPO}#{PR}", "pr_head_sha": HEAD,
            "reconciliation_facts": {"task_kind": "TRACKER",
               "acceptance_satisfied": False, "owning_blocker": False,
               "human_gate": False, "external_wait": False, "revertible": True},
        }
        pr = {"number": PR, "html_url": f"{WEB}{REPO}/pull/{PR}",
              "body": f"- Owning-Issue: {owner_url}",
              "state": "open", "draft": False, "mergeable": True,
              "head": {"sha": HEAD},
              "base": {"sha": BASE, "ref": "main",
                       "repo": {"full_name": REPO, "default_branch": "main"}}}
        def comment(number, body):
            return {"id": number, "user": actor.copy(),
                    "issue_url": f"{API}{OWNER}/issues/{ISSUE}",
                    "html_url": owner_url + f"#issuecomment-{number}",
                    "created_at": "2026-12-30T04:19:00Z",
                    "updated_at": "2026-12-30T04:19:00Z", "body": body}
        data = {
            f"{API}{OWNER}/issues/{ISSUE}": {"number": ISSUE,
                "repository_url": f"{API}{OWNER}",
                "url": f"{API}{OWNER}/issues/{ISSUE}", "html_url": owner_url,
                "user": actor.copy(), "state": "open", "body": BODY, "comments":2},
            f"{API}{OWNER}/issues/comments/7": comment(7, "Scope decision\n```json\n"+json.dumps(source)+"\n```\n"),
            f"{API}{OWNER}/issues/comments/5": comment(5, "Test evidence"),
            f"{API}{REPO}/branches/main": {"name":"main","commit":{"sha": BASE}},
            f"{API}{REPO}/branches/main/protection": {"required_status_checks":
                {"contexts":["verify"],"checks":[{"context":"verify","app_id":15368}]}},
            f"{API}{REPO}/commits/{HEAD}/check-runs?filter=latest&per_page=100&page=1":
                {"total_count":1,"check_runs":[{"id":11,"name":"verify","head_sha":HEAD,
                 "status":"completed","conclusion":"success","app":{"id":15368}}]},
            f"{API}{REPO}/pulls/{PR}": copy.deepcopy(pr),
        }
        data[f"{API}{OWNER}/issues/{ISSUE}/comments?per_page=100&page=1"] = [
            data[f"{API}{OWNER}/issues/comments/5"], data[f"{API}{OWNER}/issues/comments/7"]]
        return pr,source,data

    def thread_packet(self, *, threads=(), review_decision=None, head=HEAD):
        return {"data":{"repository":{"nameWithOwner":REPO,"pullRequest":{
            "number":PR,"url":f"{WEB}{REPO}/pull/{PR}","headRefOid":head,"reviewDecision":review_decision,
            "reviewThreads":{"nodes":list(threads),"pageInfo":{"hasNextPage":False,"endCursor":None}}}}}}

    def run_fixture(self, pr, data, **overrides):
        def getter(url):
            return copy.deepcopy(data[url])
        args=dict(repository=REPO,pr_number=PR,comment_id=7,pr=pr,
                  readiness=ReadinessResult(True,"formal source",55),
                  formal_required=True,different_required=True,get_json=getter,
                  now=NOW,clock=lambda:NOW,native_reviews=[],
                  get_graphql=lambda query,variables:self.thread_packet())
        args.update(overrides)
        return collect_scope_candidate(**args)

    def source_body(self, source, data):
        data[f"{API}{OWNER}/issues/comments/7"]["body"]="```json\n"+json.dumps(source)+"\n```"

    def test_full_ref_and_candidate_only(self):
        pr,_,data=self.fixture()
        output=self.run_fixture(pr,data)
        self.assertEqual(output["status"],"OBSERVED")
        self.assertEqual(output["canonical_pr_ref"],f"{REPO}#{PR}")
        self.assertFalse(output["can_authorize_execution"])
        self.assertEqual(output["decision"]["transition"],"MERGE_PR")
        self.assertEqual(output["decision"]["expected_head_sha"],HEAD)
        self.assertEqual(output["decision"]["pr_ref"],f"{REPO}#{PR}")
        self.assertFalse(output["decision"]["actions"])

    def test_missing_gate_context_and_edited_untrusted_source_hold(self):
        for mutation in ("gate","edited","actor","duplicate","head","issue_revision","reference","owner_relation"):
            with self.subTest(mutation=mutation):
                pr,source,data=self.fixture()
                key=f"{API}{OWNER}/issues/comments/7"
                if mutation=="gate":
                    source.pop("reconciliation_facts")
                    self.source_body(source,data)
                elif mutation=="edited":
                    data[key]["updated_at"]="2026-12-30T04:20:00Z"
                elif mutation=="actor":
                    data[key]["user"]["id"]=3
                elif mutation=="duplicate":
                    data[key]["body"]=data[key]["body"].replace('"status":','"status":"UNKNOWN","status":',1)
                elif mutation=="head":
                    source["pr_head_sha"]="c"*40
                    self.source_body(source,data)
                elif mutation=="issue_revision":
                    data[f"{API}{OWNER}/issues/{ISSUE}"]["body"] += " changed"
                elif mutation=="reference":
                    source["evidence_refs"]=["https://github.com/kinoko34077/else/issues/42#issuecomment-9"]
                    self.source_body(source,data)
                elif mutation=="owner_relation":
                    pr["body"]="- Owning-Issue: #99"
                output=self.run_fixture(pr,data)
                self.assertEqual(output["status"],"NEEDS_EVIDENCE")
                self.assertFalse(output["can_authorize_execution"])

    def test_pending_ci_human_gate_and_formal_review_not_auto_advance(self):
        pr,source,data=self.fixture()
        key=f"{API}{REPO}/commits/{HEAD}/check-runs?filter=latest&per_page=100&page=1"
        data[key]["check_runs"][0]["status"]="in_progress"
        output=self.run_fixture(pr,data)
        self.assertEqual(output["decision"]["disposition"],"WAIT_EXTERNAL")
        pr,source,data=self.fixture()
        source["reconciliation_facts"]["human_gate"]=True
        self.source_body(source,data)
        self.assertEqual(self.run_fixture(pr,data)["decision"]["disposition"],"NEEDS_HUMAN")
        pr,_,data=self.fixture()
        output=self.run_fixture(pr,data,readiness=ReadinessResult(False,"stale"))
        self.assertEqual(output["status"],"NEEDS_EVIDENCE")

    def test_no_fresh_actual_pr_or_required_app_no_candidate(self):
        pr,_,data=self.fixture()
        data[f"{API}{REPO}/pulls/{PR}"]["head"]["sha"]="c"*40
        self.assertEqual(self.run_fixture(pr,data)["status"],"NEEDS_EVIDENCE")
        pr,_,data=self.fixture()
        key=f"{API}{REPO}/commits/{HEAD}/check-runs?filter=latest&per_page=100&page=1"
        data[key]["check_runs"][0]["app"]["id"]=10
        output=self.run_fixture(pr,data)
        self.assertNotEqual(output.get("decision",{}).get("transition"),"MERGE_PR")
        self.assertFalse(output["can_authorize_execution"])


    def test_existing_cli_optional_observation_wires_same_reader(self):
        pr, _, data = self.fixture()
        pr["body"] += "\n- Formal review required: yes\n- Different reviewer required: yes"
        data[f"{API}{REPO}/pulls/{PR}"] = copy.deepcopy(pr)
        calls = []
        def read(url):
            calls.append(url)
            return copy.deepcopy(data[url])
        stream = StringIO()
        with mock.patch.object(review_readiness, "_github_review_packet_with_reader",
                               return_value=((pr, [], [], set()), read,
                                             lambda query,variables:self.thread_packet())) as packet:
            with mock.patch.object(review_readiness, "evaluate", return_value=ReadinessResult(True,"formal",55)):
                with mock.patch("sys.argv", ["review_readiness", "--repository", REPO,
                                "--pr-number", str(PR), "--scope-acceptance-comment", "7"]):
                    with redirect_stdout(stream):
                        code = review_readiness.main()
        self.assertEqual(code, 0)
        packet.assert_called_once_with(REPO, PR)
        output = json.loads(stream.getvalue())
        self.assertEqual(output["decision"]["transition"], "MERGE_PR")
        self.assertFalse(output["can_authorize_execution"])
        self.assertIn(f"{API}{OWNER}/issues/comments/7", calls)


    def test_default_live_advisory_does_not_invoke_scope_collector(self):
        pr, _, _ = self.fixture()
        stream = StringIO()
        with mock.patch.object(review_readiness, "_github_review_packet",
                               return_value=(pr, [], [], set())):
            with mock.patch.object(review_readiness, "_github_review_packet_with_reader") as scope:
                with mock.patch.object(review_readiness, "evaluate", return_value=ReadinessResult(True,"formal",55)):
                    with mock.patch("sys.argv", ["review_readiness", "--repository", REPO,
                                    "--pr-number", str(PR)]):
                        with redirect_stdout(stream):
                            code = review_readiness.main()
        self.assertEqual(code, 0)
        scope.assert_not_called()
        self.assertIn("review-readiness: PASS review_id=55", stream.getvalue())


    def append_comment(self, data, body, *, actor=79015263, number=10):
        row = copy.deepcopy(data[f"{API}{OWNER}/issues/comments/7"])
        row.update(id=number, body=body,
                   html_url=f"{WEB}{OWNER}/issues/{ISSUE}#issuecomment-{number}",
                   created_at="2026-12-30T04:19:30Z", updated_at="2026-12-30T04:19:30Z")
        row["user"]["id"] = actor
        data[f"{API}{OWNER}/issues/{ISSUE}/comments?per_page=100&page=1"].append(row)
        data[f"{API}{OWNER}/issues/{ISSUE}"]["comments"] += 1

    def test_newer_same_pr_revocation_and_unknown_trusted_comment_hold(self):
        for body_kind in ("typed_revoke","unknown"):
            with self.subTest(body_kind=body_kind):
                pr,source,data=self.fixture()
                if body_kind=="typed_revoke":
                    source["status"]="UNSATISFIED"
                    body="```json\n"+json.dumps(source)+"\n```"
                else:
                    body="Trusted new owner instruction needs assessment"
                self.append_comment(data,body)
                self.assertEqual(self.run_fixture(pr,data)["status"],"NEEDS_EVIDENCE")

    def test_newer_explicit_unrelated_scope_or_untrusted_comment_not_revocation(self):
        pr,source,data=self.fixture()
        source["pr_ref"]=f"{REPO}#13"
        source["pr_head_sha"]="d"*40
        self.append_comment(data,"```json\n"+json.dumps(source)+"\n```")
        self.append_comment(data,"Unknown untrusted content",actor=100,number=11)
        self.assertEqual(self.run_fixture(pr,data)["decision"]["transition"],"MERGE_PR")

    def test_bound_ref_body_changed_or_incomplete_mailbox_hold(self):
        pr,source,data=self.fixture()
        data[f"{API}{OWNER}/issues/comments/5"]["body"]="Changed evidence"
        self.assertEqual(self.run_fixture(pr,data)["status"],"NEEDS_EVIDENCE")
        pr,source,data=self.fixture()
        data[f"{API}{OWNER}/issues/{ISSUE}"]["comments"]+=1
        self.assertEqual(self.run_fixture(pr,data)["status"],"NEEDS_EVIDENCE")

    def test_final_owner_body_reobservation(self):
        pr,source,data=self.fixture()
        issue_url=f"{API}{OWNER}/issues/{ISSUE}"
        hits=0
        def getter(url):
            nonlocal hits
            value=copy.deepcopy(data[url])
            if url==issue_url:
                hits+=1
                if hits>1:
                    value["body"]+=" revised"
            return value
        output=self.run_fixture(pr,data,get_json=getter)
        self.assertEqual(output["status"],"NEEDS_EVIDENCE")
        self.assertEqual(hits,2)


    def test_natural_review_finding_request_changes_not_cleared_by_other_comment(self):
        # Existing readiness can return ready for latest clean managed COMMENT
        # despite another reviewer's older unresolved native request changes.
        pr,_,data=self.fixture()
        from tests.test_review_readiness import pr_body, review
        pr["body"] += "\n" + pr_body(different_required="yes")
        data[f"{API}{REPO}/pulls/{PR}"] = copy.deepcopy(pr)
        reviews=[
            {"id":1,"user":{"id":20},"state":"CHANGES_REQUESTED","submitted_at":"2026-12-30T04:18:00Z",
             "commit_id":HEAD,"body":"needs changes"},
            {**review(review_id=2, reviewer_system="Claude Code", reviewer_model="Sonnet"),
             "user":{"id":21},"submitted_at":"2026-12-30T04:19:00Z"},
        ]
        readiness=review_readiness.evaluate(pr,reviews)
        self.assertTrue(readiness.ready)  # Reproduce the P2 native readiness gap.
        result=self.run_fixture(pr,data,native_reviews=reviews,readiness=readiness)
        self.assertEqual(result["decision"]["disposition"],"NO_ACTION")
        self.assertIn("REQUEST_CHANGES", result["decision"]["reason_codes"])
        # Only a later decisive approval from the same reviewer supersedes.
        reviews.append({"id":3,"user":{"id":20},"state":"APPROVED","submitted_at":"2026-12-30T04:19:30Z"})
        self.assertEqual(self.run_fixture(pr,data,native_reviews=reviews,readiness=readiness)["decision"]["transition"],"MERGE_PR")

    def test_unresolved_threads_or_missing_graphql_never_assume_no_blockers(self):
        pr,_,data=self.fixture()
        for result in (
            self.thread_packet(threads=[{"id":"T1","isResolved":False}]),
            self.thread_packet(head="c"*40),
            {"errors":[{}]},
        ):
            with self.subTest(result=result):
                output=self.run_fixture(pr,data,get_graphql=lambda query,variables:result)
                self.assertEqual(output["status"],"NEEDS_EVIDENCE")
                self.assertFalse(output["can_authorize_execution"])
        output=self.run_fixture(pr,data,get_graphql=lambda query,variables:self.thread_packet(review_decision="CHANGES_REQUESTED"))
        self.assertEqual(output["decision"]["disposition"],"NO_ACTION")
        self.assertTrue(output["native_review_blockers"]["request_changes"])
        partial=self.thread_packet()
        partial["data"]["repository"]["pullRequest"]["reviewThreads"]["pageInfo"]["hasNextPage"]=True
        self.assertEqual(self.run_fixture(pr,data,get_graphql=lambda q,v:partial)["status"],"NEEDS_EVIDENCE")
        self.assertEqual(self.run_fixture(pr,data,native_reviews=[{"state":"CHANGES_REQUESTED"}])["status"],"NEEDS_EVIDENCE")
