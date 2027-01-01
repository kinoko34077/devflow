"""Read-only collector fixtures; no GitHub side effects."""
import copy
import hashlib
import json
from datetime import datetime, timezone
import unittest
import os
import tempfile
from pathlib import Path
from unittest import mock
from io import StringIO
from contextlib import redirect_stdout

from tools.pr_scope_source import classify_diff_scope, classify_source_scope, collect_scope_candidate, locate_scope_event, ScopeSourceError, SCOPE_EVENT_MARKER
from tools import review_readiness, kaep_mailbox_codec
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
            f"{API}{REPO}/branches/main": {"name":"main","commit":{"sha": BASE},"protected":True,
                "protection":{"enabled":True,"required_status_checks":{
                    "enforcement_level":"everyone","contexts":["verify"],
                    "checks":[{"context":"verify","app_id":15368}]}}},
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

    def test_newer_session_record_holds_only_when_it_names_this_pr(self):
        record = "Execution-Session-ID: other-work\nStatus: RUNNING\n\nScope: unrelated work; STOP there."
        cases = (
            (record, "OBSERVED"),
            ("### Execution Session Record\n\n" + record, "OBSERVED"),
            (record + f" See #{PR}0.", "OBSERVED"),
            (record + f" Hold #{PR}.", "NEEDS_EVIDENCE"),
            (record + f" {WEB}{REPO}/pull/{PR}", "NEEDS_EVIDENCE"),
            (record + f" head {HEAD[:8]}", "NEEDS_EVIDENCE"),
            ("Notes first.\n" + record, "NEEDS_EVIDENCE"),
        )
        for body, expected in cases:
            with self.subTest(body=body):
                pr, _, data = self.fixture()
                self.append_comment(data, body)
                self.assertEqual(self.run_fixture(pr, data)["status"], expected)

    def test_newer_canonical_evidence_only_progress_not_owner_decision(self):
        for variant in ("exact", "stop", "edited", "foreign", "missing_parent",
                        "write_parent", "duplicate_parent", "edited_parent", "untrusted_parent",
                        "surrounding", "non_report",
                        "cancel"):
            with self.subTest(variant=variant):
                pr, _, data = self.fixture()
                parent = {"schema_version":"kaep.message.v0.2", "exchange_id":"ex_progress",
                          "message_id":"msg_progress_request", "in_reply_to":None,
                          "task_ref":f"{OWNER}#{ISSUE}", "recipient":"coordinator", "kind":"REQUEST",
                          "intent":"ANALYZE", "idempotency_key":"progress-request",
                          "scope":{"repository":OWNER,"expected_head":None,"effect":"READ_ONLY"},
                          "payload":{"text":"Observe current source."}, "evidence_refs":[]}
                refs=[f"{WEB}{OWNER}/actions/runs/456"]
                report = {**parent,"message_id":"msg_progress_report","in_reply_to":parent["message_id"],
                          "recipient":"chatgpt","kind":"PROGRESS","intent":"REPORT",
                          "idempotency_key":"progress-report","payload":{"text":"\n".join(refs)},
                          "evidence_refs":refs}
                if variant=="foreign": report["exchange_id"]="ex_other"
                if variant=="missing_parent": report["in_reply_to"]="msg_missing"
                if variant=="write_parent": parent["scope"]={**parent["scope"],"effect":"WRITE_INTENT"}
                if variant=="stop": report["payload"]={"text":"STOP. Cancel the merge."}
                if variant=="non_report": report["intent"]="ANALYZE"
                if variant=="cancel": report["kind"]="CANCEL_ACK";report["intent"]="CANCEL"
                self.append_comment(data,kaep_mailbox_codec.encode_comment(parent),number=6)
                rows=data[f"{API}{OWNER}/issues/{ISSUE}/comments?per_page=100&page=1"]
                rows[-1]["created_at"]=rows[-1]["updated_at"]="2026-12-30T04:18:00Z"
                if variant=="edited_parent": rows[-1]["updated_at"]="2026-12-30T04:18:01Z"
                if variant=="untrusted_parent": rows[-1]["user"]["id"]=100
                if variant=="duplicate_parent":
                    self.append_comment(data,kaep_mailbox_codec.encode_comment(parent),number=4)
                    rows[-1]["created_at"]=rows[-1]["updated_at"]="2026-12-30T04:18:00Z"
                body=kaep_mailbox_codec.encode_comment(report)
                if variant=="surrounding": body+="\nSTOP"
                self.append_comment(data,body,number=10)
                if variant=="edited": rows[-1]["updated_at"]="2026-12-30T04:19:40Z"
                result=self.run_fixture(pr,data)
                if variant=="exact":
                    self.assertEqual(result["status"],"OBSERVED")
                    self.assertFalse(result["can_authorize_execution"])
                else:
                    self.assertEqual(result["status"],"NEEDS_EVIDENCE")

    def test_bound_ref_body_changed_or_incomplete_mailbox_hold(self):
        pr,source,data=self.fixture()
        data[f"{API}{OWNER}/issues/comments/5"]["body"]="Changed evidence"
        self.assertEqual(self.run_fixture(pr,data)["status"],"NEEDS_EVIDENCE")
        pr,source,data=self.fixture()
        data[f"{API}{OWNER}/issues/{ISSUE}"]["comments"]+=1
        self.assertEqual(self.run_fixture(pr,data)["status"],"NEEDS_EVIDENCE")

    def test_selected_original_reuses_comment_read_but_rebinds_current_mailbox(self):
        pr, _, data = self.fixture()
        locator = f"{API}{OWNER}/issues/comments/7"
        selected = copy.deepcopy(data[locator])
        calls = []

        def getter(url):
            calls.append(url)
            return copy.deepcopy(data[url])

        output = self.run_fixture(pr, data, get_json=getter, selected_comment=selected)
        self.assertEqual(output["status"], "OBSERVED")
        self.assertNotIn(locator, calls)
        self.assertIn(f"{API}{OWNER}/issues/{ISSUE}/comments?per_page=100&page=1", calls)

        # Reusing the earlier exact original never authorizes a changed mailbox.
        data[locator]["body"] += " changed"
        output = self.run_fixture(pr, data, get_json=getter, selected_comment=selected)
        self.assertEqual(output["status"], "NEEDS_EVIDENCE")
        self.assertEqual(output["reason"], "SCOPE_DECISION_CHANGED_DURING_READ")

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


    def event_fixture(self):
        repo=OWNER
        actor={"id":79015263,"login":"kinoko34077"}
        issue={"number":ISSUE,"user":actor,"html_url":f"{WEB}{repo}/issues/{ISSUE}"}
        comment={"id":7,"user":actor,"issue_url":f"{API}{repo}/issues/{ISSUE}",
                 "html_url":f"{WEB}{repo}/issues/{ISSUE}#issuecomment-7",
                 "created_at":"2026-12-30T04:19:00Z","updated_at":"2026-12-30T04:19:00Z",
                 "body":SCOPE_EVENT_MARKER+"\n```json\n"+json.dumps({
                    **self.fixture()[1],"pr_ref":f"{repo}#{PR}"})+"\n```"}
        event={"action":"created","repository":{"full_name":repo,"private":False},
               "issue":issue,"comment":comment,"sender":actor}
        env={"GITHUB_EVENT_NAME":"issue_comment","GITHUB_REPOSITORY":repo,"GITHUB_ACTOR_ID":"79015263",
             "GITHUB_ACTOR":"kinoko34077","GITHUB_TRIGGERING_ACTOR":"kinoko34077"}
        return event,env,comment

    def test_event_locator_authenticates_fixed_owner_marker_and_ref(self):
        event,env,comment=self.event_fixture()
        calls=[]
        def get(url):
            calls.append(url)
            return copy.deepcopy(comment)
        result=locate_scope_event(event,env,get)
        self.assertEqual(result[:3],(OWNER,PR,7))
        self.assertEqual(calls,[f"{API}{OWNER}/issues/comments/7"])

    def test_untrusted_or_nonmatching_event_rejected_without_source_read(self):
        for alteration in ("actor","issue_owner","sender","marker","edited","repo","private"):
            with self.subTest(alteration=alteration):
                event,env,comment=self.event_fixture()
                if alteration=="actor":
                    env["GITHUB_ACTOR_ID"]="3"
                elif alteration=="issue_owner":
                    event["issue"]["user"]={"id":3,"login":"other"}
                elif alteration=="sender":
                    event["sender"]={"id":3,"login":"other"}
                elif alteration=="marker":
                    event["comment"]["body"]="ordinary text"
                elif alteration=="edited":
                    event["action"]="edited"
                elif alteration=="repo":
                    event["repository"]["full_name"]="other/repo"
                elif alteration=="private":
                    event["repository"]["private"]=True
                with self.assertRaises(ScopeSourceError):
                    locate_scope_event(event,env,lambda url:self.fail("unauthorized read"))

    def test_event_locator_rejects_cross_repo_or_current_comment_drift(self):
        event,env,comment=self.event_fixture()
        altered=copy.deepcopy(comment)
        altered["body"]=altered["body"].replace(f'{OWNER}#{PR}',f'{REPO}#{PR}')
        event["comment"]=altered
        with self.assertRaises(ScopeSourceError):
            locate_scope_event(event,env,lambda url:altered)
        event,env,comment=self.event_fixture()
        altered=copy.deepcopy(comment)
        altered["body"]+=" changed"
        with self.assertRaises(ScopeSourceError):
            locate_scope_event(event,env,lambda url:altered)


    def test_event_cli_uses_one_selected_source_read_and_branch_protection_no_admin_read(self):
        pr,_,data=self.fixture()
        # Convert the fixture to the same public devflow-repo event route.
        data=json.loads(json.dumps(data).replace(REPO,OWNER))
        pr=json.loads(json.dumps(pr).replace(REPO,OWNER))
        pr["body"] += "\n- Formal review required: yes\n- Different reviewer required: yes"
        data[f"{API}{OWNER}/pulls/{PR}"]=copy.deepcopy(pr)
        selected=data[f"{API}{OWNER}/issues/comments/7"]
        selected["body"]=SCOPE_EVENT_MARKER+"\n"+selected["body"]
        for row in data[f"{API}{OWNER}/issues/{ISSUE}/comments?per_page=100&page=1"]:
            if row["id"]==7:
                row["body"]=selected["body"]
        event,env,_=self.event_fixture()
        event["comment"]=copy.deepcopy(selected)
        calls=[]
        def read(url):
            calls.append(url)
            return copy.deepcopy(data[url])
        graph=lambda q,v:json.loads(json.dumps(self.thread_packet()).replace(REPO,OWNER))
        stream=StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"event.json"
            path.write_text(json.dumps(event))
            with mock.patch.dict(os.environ,{**env,"GITHUB_EVENT_PATH":str(path)},clear=True):
                with mock.patch.object(review_readiness,"_github_source_readers",return_value=(read,graph)):
                    with mock.patch.object(review_readiness,"_github_review_packet_with_reader",
                                           return_value=((pr,[],[],set()), read,graph)) as packet:
                        with mock.patch.object(review_readiness,"evaluate",return_value=ReadinessResult(True,"formal",55)):
                            with mock.patch("sys.argv",["review_readiness","--scope-acceptance-event"]):
                                with redirect_stdout(stream):
                                    code=review_readiness.main()
        self.assertEqual(code,0)
        packet.assert_called_once_with(OWNER,PR,readers=(read,graph))
        output=json.loads(stream.getvalue())
        self.assertEqual(output["entry"],"trusted_owner_issue_comment")
        self.assertEqual(output["decision"]["transition"],"MERGE_PR")
        self.assertFalse(output["can_authorize_execution"])
        self.assertEqual(calls.count(f"{API}{OWNER}/issues/comments/7"),1)
        self.assertEqual(calls.count(f"{API}{OWNER}/branches/main"),1)
        self.assertFalse(any(url.endswith("/protection") for url in calls))

    def test_branch_snapshot_missing_app_or_protection_holds(self):
        for key in ("protection","checks"):
            with self.subTest(key=key):
                pr,_,data=self.fixture()
                branch=data[f"{API}{REPO}/branches/main"]
                if key=="protection":
                    branch.pop("protection")
                else:
                    branch["protection"]["required_status_checks"].pop("checks")
                self.assertEqual(self.run_fixture(pr,data)["status"],"NEEDS_EVIDENCE")

    def test_existing_workflow_event_keeps_permissions_and_fixed_read_command(self):
        workflow=(Path(__file__).resolve().parents[1]/".github/workflows/review-readiness.yml").read_text()
        self.assertIn("permissions:\n  contents: read\n  pull-requests: read\n  issues: read\n",workflow)
        self.assertNotIn("checks: read",workflow)
        self.assertNotIn(": write",workflow)
        job=workflow.split("  scope-source-observation:",1)[1]
        for guard in ("github.event.action == 'created'", "github.event.issue.pull_request == null",
                      "github.event.comment.user.id == 79015263","github.event.sender.id == 79015263",
                      "github.event.repository.private == false",SCOPE_EVENT_MARKER):
            self.assertIn(guard,job)
        self.assertIn("run: python -B -m tools.review_readiness --scope-acceptance-event",job)
        self.assertNotIn("run: ${{",job)


class DiffScopeTests(unittest.TestCase):
    @staticmethod
    def diff(*rows, count=None):
        files = [row if isinstance(row, dict) else {"filename": row, "status": "modified"}
                 for row in rows]
        return {"files": files, "changed_files": len(files) if count is None else count}

    def check(self, expected, left, right):
        self.assertEqual(classify_diff_scope(left, right), expected)
        self.assertEqual(classify_diff_scope(right, left), expected)

    def test_only_disjoint_paths_are_independent(self):
        self.check("INDEPENDENT", self.diff("tools/a.py", "docs/a.md"),
                   self.diff("tools/b.py", "tools/a.py.bak"))
        for left, right in (("tools/a.py", "tools/a.py"), ("tools/a", "tools/a/b.py"),
                            ("Tools/A.py", "tools/a.py")):
            self.check("OVERLAP", self.diff(left), self.diff(right))

    def test_rename_and_copy_cover_both_paths(self):
        for status in ("renamed", "copied"):
            moved = self.diff({"filename": "new.py", "previous_filename": "old.py",
                               "status": status})
            for path in ("old.py", "new.py"):
                self.check("OVERLAP", moved, self.diff(path))

    def test_shared_policy_change_is_never_independent(self):
        for path in ("AGENTS.md", "sub/CLAUDE.md", ".github/workflows/x.yml",
                     ".devflow/WORKFLOW.yaml"):
            self.check("OVERLAP", self.diff(path), self.diff("tools/b.py"))

    def test_incomplete_or_invalid_diff_is_unknown(self):
        good = self.diff("tools/b.py")
        bad = [None, {}, self.diff(), self.diff("a.py", count=2),
               self.diff("a.py", count=True), self.diff("a.py", "a.py"),
               self.diff(*(f"f{n}" for n in range(3000))),
               self.diff("../a.py"), self.diff("/a.py"), self.diff("a//b"), self.diff("a\\b"),
               self.diff({"filename": "a.py"}),
               self.diff({"filename": "a.py", "status": []}),
               self.diff({"filename": "a.py", "status": "renamed"}),
               self.diff({"filename": "a.py", "status": "modified",
                          "previous_filename": "b.py"})]
        for value in bad:
            with self.subTest(value=str(value)[:80]):
                self.check("UNKNOWN", value, good)

    def test_source_scope_dependency_does_not_turn_all_prs_into_policy_changes(self):
        scope = [".devflow/WORKFLOW.yaml", "AGENTS.md", "tools/a.py"]
        self.assertEqual(classify_source_scope(scope, self.diff("tools/b.py")), "INDEPENDENT")
        for changed in ("tools/A.py", ".devflow/WORKFLOW.yaml", "sub/requirements.txt",
                        "pyproject.toml", "deps/Pipfile.lock", ".gitmodules", ".gitattributes"):
            self.assertEqual(classify_source_scope(scope, self.diff(changed)), "OVERLAP")
            self.check("OVERLAP", self.diff("tools/a.py"), self.diff(changed))

    def test_source_scope_invalid_or_incomplete_is_unknown(self):
        good = self.diff("b.py")
        for scope in (None, [], ["../a"], ["a", "a"], ["a\nb"], [None]):
            self.assertEqual(classify_source_scope(scope, good), "UNKNOWN")
        for bad in (None, self.diff("b.py", count=2), self.diff("bad\tpath")):
            self.assertEqual(classify_source_scope(["a.py"], bad), "UNKNOWN")
            self.check("UNKNOWN", self.diff("a.py"), bad)
        renamed = self.diff({"filename": "b.py", "previous_filename": "old/a.py",
                             "status": "renamed"})
        self.assertEqual(classify_source_scope(["old"], renamed), "OVERLAP")
