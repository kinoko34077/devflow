"""Fixed push identity, native inactivity, and exact source admission tests."""
from dataclasses import asdict, replace
import hashlib
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from tools import ci_local_reference_push as push
from tools import ci_local_pr_job as local
from tools.reference_host_stage import render_reference_verify_caller


def fixture():
    workflow = render_reference_verify_caller("a"*40)
    blob = hashlib.sha1(b"blob " + str(len(workflow)).encode("ascii") + b"\0" + workflow).hexdigest()
    data = dict(schema="local-reference-push-scope.v1", repository="kinoko34077/synthetic",
                repository_id=123, private=True, head="b"*40, parent="c"*40,
                tree_sha="d"*40, workflow_blob=blob, workflow_id=456, run_id=789,
                run_attempt=1, job_id=987, caller_commit="a"*40,
                caller_policy_sha256="e"*64)
    raw = json.dumps(data, sort_keys=True).encode()
    return push.parse_scope(raw,hashlib.sha256(raw).hexdigest()), workflow, data


class ReferencePushTests(unittest.TestCase):
    def test_policy_identity_and_closed_schema(self):
        scope, _, data = fixture()
        self.assertTrue(scope.private)
        for change in ({"private":False}, {"repository":"other/repo"},
                       {"run_id":True}, {"head":"main"}, {"parent":scope.head},
                       {"workflow_blob":"bad"}, {"pr":1}, {"command":"arbitrary"}):
            raw=json.dumps(dict(data, **change)).encode()
            with self.subTest(change=change), self.assertRaises(local.JobError):
                push.parse_scope(raw,hashlib.sha256(raw).hexdigest())
        with self.assertRaises(local.JobError):
            push.parse_scope(json.dumps(data).encode(),"0"*64)

    def test_exact_approved_caller_and_generated_workflow(self):
        scope, workflow, _ = fixture()
        decision=dict(status="RESOLVED",mode="CURRENT",repository="kinoko34077/devflow",
            repository_id=1385584542,channel="native-verify-v1",commit=scope.caller_commit,
            policy_revision=scope.caller_policy_sha256,tree_sha="f"*40)
        with patch.object(push,"resolve_fixed_reference",return_value=decision) as resolve:
            self.assertEqual(push.approved_workflow(scope,object(),b"policy"),workflow)
            self.assertEqual(resolve.call_args.kwargs["pinned_commit"],scope.caller_commit)
            with self.assertRaisesRegex(local.JobError,"WORKFLOW_NOT_EQUIVALENT"):
                push.approved_workflow(replace(scope,workflow_blob="1"*40),object(),b"policy")
        for change in ({"mode":"OFFLINE"},{"status":"BLOCKED"},{"commit":"1"*40},
                       {"repository_id":True},{"tree_sha":"bad"}):
            with patch.object(push,"resolve_fixed_reference",return_value=dict(decision,**change)), \
                    self.assertRaisesRegex(local.JobError,"CALLER_NOT_ADMITTED"):
                push.approved_workflow(scope,object(),b"policy")

    def observations(self, scope):
        owner={"login":"kinoko34077","id":79015263,"type":"User"}
        repo={"full_name":scope.repository,"id":scope.repository_id,"private":True,
              "owner":owner,"default_branch":"main"}
        run={"id":scope.run_id,"workflow_id":scope.workflow_id,"run_number":1,
             "run_attempt":1,"head_sha":scope.head,"head_branch":"main",
             "event":"push","path":".github/workflows/verify.yml","repository":repo,
             "head_repository":repo,"status":"completed","conclusion":"failure"}
        row={"id":scope.job_id,"name":"verify","run_id":scope.run_id,
             "run_attempt":1,"head_sha":scope.head,"status":"completed",
             "conclusion":"failure","runner_id":0,"runner_name":"","steps":[]}
        return owner, repo, run, row

    def observe(self, scope, *, run_change=None, row_change=None, second_head=None, extra=False):
        owner,repo,run,row=self.observations(scope)
        run.update(run_change or {})
        row.update(row_change or {})
        calls=[]
        def get(endpoint):
            calls.append(endpoint)
            if endpoint=="user": return owner
            if endpoint.endswith("/branches/main"):
                count=sum(x.endswith("/branches/main") for x in calls)
                return {"commit":{"sha":second_head if count>1 and second_head else scope.head}}
            if "/git/commits/" in endpoint:
                return {"sha":scope.head,"tree":{"sha":scope.tree_sha},"parents":[{"sha":scope.parent}]}
            if "/workflows/" in endpoint:
                rows=[run,dict(run,id=1234,run_number=2,status="queued")] if extra else [run]
                return {"workflow_runs":rows,"total_count":len(rows)}
            if "/jobs?" in endpoint: return {"jobs":[row],"total_count":1}
            if endpoint=="repos/"+scope.repository: return repo
            raise AssertionError(endpoint)
        with patch.object(local,"_native_json",side_effect=get):
            result=push.observe_prestart(scope)
        self.assertEqual(sum("/workflows/" in c for c in calls),2)
        return result

    def test_current_exact_push_and_native_recovery_refusal(self):
        scope,_,_=fixture()
        self.assertEqual(self.observe(scope),scope)
        for change in ({"event":"pull_request"},{"head_branch":"other"},{"status":"queued"},
                       {"conclusion":"success"},{"run_attempt":2},{"workflow_id":999}):
            with self.subTest(change=change), self.assertRaises(local.JobError):
                self.observe(scope,run_change=change)
        for change in ({"steps":[{"name":"unit"}]},{"runner_id":5},{"runner_name":"host"},
                       {"name":"another"},{"conclusion":"cancelled"},{"run_attempt":2}):
            with self.subTest(change=change), self.assertRaises(local.JobError):
                self.observe(scope,row_change=change)
        with self.assertRaisesRegex(local.JobError,"DRIFT"):
            self.observe(scope,second_head="1"*40)
        with self.assertRaises(local.JobError):
            self.observe(scope,extra=True)

    def test_no_fabricated_pr_and_owner_scope(self):
        scope,_,_=fixture()
        with patch.object(local,"_native_json",return_value={"login":"other","id":42,"type":"User"}), \
                self.assertRaisesRegex(local.JobError,"OWNER_UNPROVEN"):
            push.observe_prestart(scope)
