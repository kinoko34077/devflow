"""Effect-free journal fixtures and positive/negative lifecycle boundaries."""
import json
import copy
from contextlib import ExitStack
import argparse
import io
import unittest
from unittest.mock import Mock, patch
from tools import initial_supply_journal as j
from scripts import maintenance_audit as cli

NOW="2026-12-27T18:00:00Z"
CONTROL="kinoko34077/devflow#500"
TASK="kinoko34077/frequency-warp-vst#392"
REF="https://github.com/kinoko34077/devflow/issues/209#issuecomment-1"


def intent(action="PUBLISH", attempt="publisher", publisher="publisher", before="empty", after="paired"):
    return j.intent_for(action=action,task=TASK,control_ref=CONTROL,publication_id="sha256:"+"a"*64,
        binding_sha256="sha256:"+"b"*64,publisher_attempt=publisher,operation_attempt=attempt,
        review_ref=REF,before_raw_sha256=j.raw_digest(before),after_raw_sha256=j.raw_digest(after))


def comment(number,body):
    return {"id":number,"html_url":f"https://github.com/kinoko34077/devflow/issues/209#issuecomment-{number}",
            "issue_url":"https://api.github.com/repos/kinoko34077/devflow/issues/209",
            "user":{"id":79015263,"login":"kinoko34077"},"body":body,"created_at":NOW,"updated_at":NOW}


def intent_comment(number,value):
    return comment(number,j.render_intent(value))


def terminal(number,value):
    marker,payload=j.terminal_for(value)
    return comment(number,marker+"\n"+json.dumps(payload))


def read(rows):
    return j.parse_history(rows,control_ref=CONTROL,now=NOW)


class JournalTests(unittest.TestCase):
    def test_completed_publish_and_retire_allow_new_attempt(self):
        publish=intent()
        retire=intent("RETIRE","retirer",before="paired",after="empty")
        items=[intent_comment(2,publish),terminal(3,publish),intent_comment(4,retire),terminal(5,retire)]
        state=read(items)
        self.assertEqual(state["pending"],[])
        self.assertIsNone(state["active_publication"])
        with self.assertRaises(ValueError):
            # A completed publish is not a retirement, even if the live pair is empty.
            read(items[:2]+[intent_comment(4,intent(attempt="new",publisher="new"))])
        self.assertEqual(read(items+[intent_comment(6,intent(attempt="new",publisher="new"))])["pending"],
                         [intent(attempt="new",publisher="new")["operation_id"]])

    def test_missing_terminal_and_wrong_or_duplicate_evidence_hold(self):
        value=intent(); start=intent_comment(2,value)
        self.assertEqual(read([start])["pending"],[value["operation_id"]])
        for rows in ([terminal(3,value)],[start,intent_comment(3,value)],
            [start,terminal(3,value),terminal(4,value)],
            [start,{**terminal(3,value),"updated_at":"2026-12-27T18:00:01Z"}],
            [{**start,"user":{"id":1,"login":"kinoko34077"}}],
            [start,terminal(3,intent(attempt="wrong",publisher="wrong"))],
            [start,intent_comment(3,intent("RETIRE","retirer",before="paired",after="empty"))]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                read(rows)
        self.assertEqual(j.reconcile_observation(value,"empty",canonical_control_verified=True),
            "HOLD_BEFORE_MATCH_NOT_PROOF_OF_NO_EFFECT")
        self.assertEqual(j.reconcile_observation(value,"paired",canonical_control_verified=True),
            "AFTER_MATCH_RECONCILIATION_EVIDENCE_ONLY")
        self.assertEqual(j.reconcile_observation(value,"unknown",canonical_control_verified=True),"HOLD_RAW_DRIFT")
        self.assertEqual(j.reconcile_observation(value,"paired",canonical_control_verified=False),"HOLD_CONTROL_UNKNOWN")

    def test_journal_begin_pending_or_lost_report_does_not_repost(self):
        transport=Mock(); value=intent()
        with patch.object(cli,"_journal_history",return_value=read([intent_comment(2,value)])):
            with self.assertRaisesRegex(ValueError,"unresolved"):
                cli._journal_begin(transport,intent(attempt="new",publisher="new"))
            transport.post_supply_transition.assert_not_called()
        with patch.object(cli,"_journal_history",return_value=read([])):
            transport.post_supply_transition.return_value=False
            with self.assertRaisesRegex(ValueError,"write unknown"):
                cli._journal_begin(transport,value)
            self.assertEqual(transport.post_supply_transition.call_count,1)
        transport.reset_mock()
        transport.post_supply_transition.return_value=True
        with patch.object(cli,"_journal_history",side_effect=[read([]),read([intent_comment(2,value)])]):
            cli._journal_begin(transport,value)
        self.assertEqual(transport.post_supply_transition.call_count,1)

    def test_completed_attempt_cannot_be_reused_and_unknown_history_cannot_post(self):
        publish=intent()
        retire=intent("RETIRE","retirer",before="paired",after="empty")
        completed=[intent_comment(2,publish),terminal(3,publish),intent_comment(4,retire),terminal(5,retire)]
        reuse=intent(attempt="publisher",publisher="publisher",before="different",after="new-pair")
        self.assertNotEqual(reuse["operation_id"],publish["operation_id"])
        transport=Mock()
        with patch.object(cli,"_journal_history",return_value=read(completed)):
            with self.assertRaisesRegex(ValueError,"prior attempt"):
                cli._journal_begin(transport,reuse)
        for rows,reason in (
            ([terminal(3,publish)],"unmatched or duplicate terminal"),
            ([intent_comment(2,publish),terminal(3,publish),terminal(4,publish)],"unmatched or duplicate terminal"),
            ([intent_comment(2,publish),{**terminal(3,publish),"updated_at":"2026-12-27T18:00:01Z"}],"identity or edit invalid"),
            ([{**intent_comment(2,publish),"user":{"id":1,"login":"kinoko34077"}}],"identity or edit invalid"),
            ([intent_comment(2,publish),intent_comment(3,reuse)],"duplicate or overlapping intent"),
            ([comment(2,"<!-- devflow-initial-supply-unknown:v1 -->")],"marker unknown"),
            ([comment(2,j.INTENT+"\n{broken")],"payload malformed"),
        ):
            with self.subTest(reason=reason), patch.object(cli,"_journal_history",side_effect=lambda *a: read(rows)):
                with self.assertRaisesRegex(ValueError,reason):
                    cli._journal_begin(transport,retire)
        transport.post_supply_transition.assert_not_called()
        transport.update_issue_body.assert_not_called()

    def test_publish_receipt_or_intent_drift_holds_before_patch(self):
        from tests.test_maintenance_initial_supply import fixture,PROTECTED
        from tools import maintenance_supply as ms
        f=fixture(); review=f["review"]; digest="sha256:"+"1"*64
        plan=ms.prepare_initial_owner_supply(**f,review_body_sha256=digest)
        plan["journal_before_raw_sha256"]=j.raw_digest(f["control_body"])
        call=argparse.Namespace(apply=True,repository=review["repository"],control=500,owner=review["task_ref"],
            work_class="implementation",initial_review_comment=1,attempt_id="publisher-a",output=None)
        for case,reason in (("receipt","intent receipt changed"),("plan","intent live plan changed"),
                            ("pending","intent readback unknown")):
            with self.subTest(case=case), ExitStack() as stack:
                transport=Mock(); rows=[]
                def native_post(body):
                    if case!="pending":
                        rows.append(comment(2,body))
                    return True
                transport.post_supply_transition.side_effect=native_post
                changed_plan=copy.deepcopy(plan)
                changed_plan["journal_before_raw_sha256"]="sha256:"+"d"*64
                stack.enter_context(patch.dict("os.environ",PROTECTED,clear=True))
                stack.enter_context(patch.object(cli,"_initial_review_receipt",side_effect=[(review,digest),
                    (review,"sha256:"+"f"*64) if case=="receipt" else (review,digest)]))
                stack.enter_context(patch.object(cli,"_collect_initial_supply_plan",side_effect=[plan,changed_plan if case=="plan" else plan]))
                stack.enter_context(patch.object(cli,"_journal_history",side_effect=lambda *a: read(rows)))
                with self.assertRaisesRegex(ValueError,reason):
                    cli._apply_initial_supply_verified(transport,call,review,digest)
                self.assertEqual(1,transport.post_supply_transition.call_count)
                self.assertTrue(transport.post_supply_transition.call_args.args[0].startswith(j.INTENT))
                transport.update_issue_body.assert_not_called()

    def test_publish_terminal_post_success_without_exact_readback_remains_hold(self):
        from tests.test_maintenance_initial_supply import fixture,PROTECTED
        from tools import maintenance_supply as ms
        f=fixture(); review=f["review"]; digest="sha256:"+"1"*64
        plan=ms.prepare_initial_owner_supply(**f,review_body_sha256=digest)
        plan["journal_before_raw_sha256"]=j.raw_digest(f["control_body"])
        call=argparse.Namespace(apply=True,repository=review["repository"],control=500,owner=review["task_ref"],
            work_class="implementation",initial_review_comment=1,attempt_id="publisher-a",output=None)
        transport=Mock(); rows=[]
        def post_without_terminal_readback(body):
            if body.startswith(j.INTENT):
                rows.append(comment(2,body))
            return True
        transport.post_supply_transition.side_effect=post_without_terminal_readback
        transport.update_issue_body.return_value=True
        transport.get_issue.return_value={"body":plan["proposed_control_body"]}
        with patch.dict("os.environ",PROTECTED,clear=True), patch.object(cli,"_initial_review_receipt",return_value=(review,digest)), patch.object(cli,"_collect_initial_supply_plan",return_value=plan), patch.object(cli,"_journal_history",side_effect=lambda *a:read(rows)), patch.object(cli.devflow_mcp_core,"DevflowService") as svc, patch.object(cli,"_write") as output:
            svc.return_value.is_repository_control_trusted.return_value=True
            self.assertEqual(2,cli._apply_initial_supply_verified(transport,call,review,digest))
            self.assertEqual("PUBLICATION_RECONCILE_HOLD",output.call_args.args[0]["status"])
            self.assertFalse(output.call_args.args[0]["transition_recorded"])
            with self.assertRaisesRegex(ValueError,"unresolved"):
                cli._apply_initial_supply_verified(transport,call,review,digest)
        self.assertEqual(1,transport.update_issue_body.call_count)
        self.assertEqual(2,transport.post_supply_transition.call_count)
        self.assertEqual(1,len(read(rows)["pending"]))

    def test_existing_transition_schema_not_changed(self):
        marker,payload=j.terminal_for(intent())
        self.assertEqual(marker,j.PUBLISHED)
        self.assertEqual(set(payload),{"task","control_ref","publication_id",
            "binding_sha256","publisher_execution_attempt_id","review_ref"})
        marker,payload=j.terminal_for(intent("RETIRE","retirer",before="paired",after="empty"))
        self.assertEqual(marker,j.RETIRED)
        self.assertIs(payload["authority_granted"],False)

    def test_publish_lost_terminal_never_repatches(self):
        import argparse,contextlib,io
        from tests.test_maintenance_initial_supply import fixture,PROTECTED
        from tools import maintenance_supply as ms
        f=fixture(); review=f["review"]; digest="sha256:"+"1"*64
        plan=ms.prepare_initial_owner_supply(**f,review_body_sha256=digest)
        plan["journal_before_raw_sha256"]=j.raw_digest(f["control_body"])
        args=argparse.Namespace(apply=True,repository=review["repository"],control=500,owner=review["task_ref"],
            work_class="implementation",initial_review_comment=1,attempt_id="publisher-a",output=None)
        transport=Mock(); rows=[]
        def append_or_lose(body):
            if body.startswith(j.INTENT):
                rows.append(comment(2,body))
                return True
            return False
        transport.post_supply_transition.side_effect=append_or_lose
        transport.update_issue_body.return_value=True
        transport.get_issue.return_value={"body":plan["proposed_control_body"]}
        with patch.dict("os.environ",PROTECTED,clear=True),patch.object(cli,"INITIAL_SUPPLY_CONSUMER_ACCEPTED",True),                patch.object(cli,"INITIAL_SUPPLY_JOURNAL_ACCEPTED",True),                patch.object(cli,"_initial_review_receipt",return_value=(review,digest)),                patch.object(cli,"_collect_initial_supply_plan",return_value=plan) as collect,                patch.object(cli,"_journal_history",side_effect=lambda *a: read(rows)),                patch.object(cli.devflow_mcp_core,"DevflowService") as service, contextlib.redirect_stdout(io.StringIO()) as out:
            service.return_value.is_repository_control_trusted.return_value=True
            self.assertEqual(cli._apply_initial_supply_verified(transport,args,review,digest),2)
            initial_result=json.loads(out.getvalue())
            self.assertEqual(initial_result["status"],"PUBLICATION_RECONCILE_HOLD")
            self.assertFalse(initial_result["authority_granted"])
            self.assertEqual(collect.call_count,2)
            self.assertEqual(collect.call_args.kwargs["plan_observed_at"],plan["supply"]["portfolio"]["observed_at"])
            # Even a different attempt after a lost terminal sees pending history.
            second=argparse.Namespace(**{**vars(args),"attempt_id":"publisher-b"})
            with self.assertRaisesRegex(ValueError,"unresolved"):
                cli._apply_initial_supply_verified(transport,second,review,digest)
        self.assertEqual(transport.update_issue_body.call_count,1)
        self.assertEqual(transport.post_supply_transition.call_count,2)
        self.assertEqual(len(read(rows)["pending"]),1)

    def test_retirement_lost_terminal_blocks_new_publication(self):
        import argparse,contextlib,io
        from tests.test_maintenance_initial_supply import fixture,PROTECTED,InitialRetirementTests
        from tools import maintenance_supply as ms
        g=InitialRetirementTests().inputs()
        plan=ms.prepare_initial_owner_retirement(**g)
        plan["review_ref"]=g["review"]["review_ref"]
        plan["journal_before_raw_sha256"]=j.raw_digest(g["control_body"])
        args=argparse.Namespace(apply=True,repository=g["repository"],control=500,owner=g["task_ref"],
            work_class="implementation",attempt_id=g["retirer_attempt_id"],output=None)
        published=j.intent_for(action="PUBLISH",task=args.owner,control_ref=CONTROL,
            publication_id=plan["publication_id"],binding_sha256=plan["binding_sha256"],
            publisher_attempt=plan["publisher_execution_attempt_id"],operation_attempt=plan["publisher_execution_attempt_id"],
            review_ref=plan["review_ref"],before_raw_sha256=j.raw_digest(fixture()["control_body"]),
            after_raw_sha256=j.raw_digest(g["control_body"]))
        rows=[intent_comment(2,published),terminal(3,published)]
        transport=Mock()
        def append_or_lose(body):
            if body.startswith(j.INTENT):
                rows.append(comment(4,body))
                return True
            return False
        transport.post_supply_transition.side_effect=append_or_lose
        transport.update_issue_body.return_value=True
        transport.get_issue.return_value={"body":plan["proposed_control_body"]}
        with patch.dict("os.environ",PROTECTED,clear=True),patch.object(cli,"INITIAL_SUPPLY_CONSUMER_ACCEPTED",True),                patch.object(cli,"INITIAL_SUPPLY_RETIREMENT_ACCEPTED",True),patch.object(cli,"INITIAL_SUPPLY_JOURNAL_ACCEPTED",True),                patch.object(cli,"_collect_initial_retirement_plan",return_value=plan),                patch.object(cli,"_journal_history",side_effect=lambda *a: read(rows)),                patch.object(cli.devflow_mcp_core,"DevflowService") as service,contextlib.redirect_stdout(io.StringIO()) as out:
            service.return_value.is_repository_control_trusted.return_value=True
            self.assertEqual(cli._apply_initial_retirement_verified(transport,args),2)
            self.assertEqual(json.loads(out.getvalue())["status"],"RETIREMENT_RECONCILE_HOLD")
            with self.assertRaisesRegex(ValueError,"unresolved"):
                cli._journal_begin(transport,intent(attempt="future-publisher",publisher="future-publisher"))
        self.assertEqual(transport.update_issue_body.call_count,1)
        self.assertEqual(transport.post_supply_transition.call_count,2)
        self.assertEqual(len(read(rows)["pending"]),1)

    def test_last_native_get_before_patch_enforces_publication_clock(self):
        from tools.maintenance_sync_check import canonical_body_sha256
        from tests.test_maintenance_initial_supply import PROTECTED, fixture, ACTOR
        f=fixture(); repo=f["review"]["repository"]
        body=f["control_body"]
        issue={"number":500,"state":"open","updated_at":NOW,"title":"[REPO] frequency-warp-vst",
            "body":body,"user":ACTOR.copy()}
        transport=object.__new__(cli._SyncCheckGitHubTransport)
        transport.get_issue=Mock(return_value=issue)
        transport._url=Mock(return_value="https://api.github.com/repos/kinoko34077/devflow/issues/500")
        transport._token="fixture-only"
        transport._timeout=1
        transport._opener=Mock()
        transport._opener.return_value.__enter__=Mock(return_value=Mock(read=Mock(return_value=b"{}")))
        transport._opener.return_value.__exit__=Mock(return_value=False)
        delta=body+"changed"
        cases=[
            ({"reviewed_at":"2026-12-27T17:00:00Z","observed_at":"2026-12-27T17:59:59Z",
              "fresh_until":"2026-12-27T18:30:00Z"},NOW,False), # review expiry
            ({"reviewed_at":"2026-12-27T17:59:00Z","observed_at":"2026-12-27T17:59:59Z",
              "fresh_until":NOW},NOW,False), # plan expiry
            ({"reviewed_at":"2026-12-27T17:50:00Z","observed_at":"2026-12-27T17:55:00Z",
              "fresh_until":"2026-12-27T18:30:00Z"},NOW,False), # short window boundary
            ({"reviewed_at":"2026-12-27T17:59:00Z","observed_at":"2026-12-27T17:59:59Z",
              "fresh_until":"2026-12-27T18:30:00Z"},NOW,True),
        ]
        with patch.dict("os.environ",PROTECTED,clear=True),patch.object(cli,"INITIAL_SUPPLY_CONSUMER_ACCEPTED",True),                patch.object(cli,"INITIAL_SUPPLY_JOURNAL_ACCEPTED",True):
            for clock,now,expected in cases:
                with self.subTest(clock=clock,expected=expected), patch.object(cli,"_utc_now",return_value=now):
                    transport.get_issue.reset_mock()
                    transport._opener.reset_mock()
                    self.assertEqual(transport.update_issue_body("kinoko34077/devflow",500,canonical_body_sha256(body),
                        delta,expected_control_repository=repo,allow_initial_bootstrap_control=True,
                        expected_initial_raw_sha256=j.raw_digest(body),initial_publish_clock=clock),expected)
                    self.assertEqual(transport.get_issue.call_count,1)
                    self.assertEqual(transport._opener.call_count,int(expected))
            # Canonically equivalent newlines must still fail the last raw CAS.
            transport._opener.reset_mock()
            transport.get_issue.return_value={**issue,"body":body.replace("\n","\r\n")}
            self.assertEqual(canonical_body_sha256(body),canonical_body_sha256(transport.get_issue.return_value["body"]))
            self.assertFalse(transport.update_issue_body("kinoko34077/devflow",500,canonical_body_sha256(body),
                delta,expected_control_repository=repo,allow_initial_bootstrap_control=True,
                expected_initial_raw_sha256=j.raw_digest(body)))
            transport._opener.assert_not_called()
            transport.get_issue.return_value=issue
            # An expired historical retirement still has no publication timer.
            with patch.object(cli,"_utc_now",return_value="2026-12-28T00:00:00Z"):
                transport._opener.reset_mock()
                self.assertTrue(transport.update_issue_body("kinoko34077/devflow",500,canonical_body_sha256(body),
                    delta,expected_control_repository=repo,allow_initial_bootstrap_control=True,
                    expected_initial_raw_sha256=j.raw_digest(body)))
                transport._opener.assert_called_once()

    def test_raw_digest_not_lf_normalized(self):
        self.assertNotEqual(j.raw_digest("a\n"),j.raw_digest("a\r\n"))
        with self.assertRaises(ValueError):
            read([comment(n,"ordinary") for n in range(1,502)])


if __name__=="__main__":
    unittest.main()
