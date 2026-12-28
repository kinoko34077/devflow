"""Effect-free initial publication routing and terminal-only reconciliation."""
import argparse
from contextlib import ExitStack
import json
import os
import unittest
from unittest.mock import Mock, patch

from scripts import maintenance_audit as cli
from tests.test_initial_supply_journal import intent, intent_comment, read
from tests.test_maintenance_initial_supply import PROTECTED, ACTOR

FLAGS=("INITIAL_SUPPLY_CONSUMER_ACCEPTED","INITIAL_SUPPLY_RETIREMENT_ACCEPTED","INITIAL_SUPPLY_JOURNAL_ACCEPTED")
AFTER="AFTER_MATCH_RECONCILIATION_EVIDENCE_ONLY"
BEFORE="HOLD_BEFORE_MATCH_NOT_PROOF_OF_NO_EFFECT"
DRIFT="HOLD_RAW_DRIFT"
RECORDED="TERMINAL_ALREADY_RECORDED"

def args(value=None,**kw):
    v=value or intent()
    return argparse.Namespace(**{"repository":"kinoko34077/frequency-warp-vst","control":500,
        "owner":v["task"],"work_class":"implementation","attempt_id":v["operation_execution_attempt_id"],
        "token_env":"FIXTURE","apply":False,"output":None,"initial_review_comment":None,
        "initial_transition_comment":None,"initial_reconcile_operation_id":None,**kw})

class InitialSupplyWiringTests(unittest.TestCase):
    def test_producer_flags_accepted(self):
        for gate in FLAGS:
            self.assertIs(getattr(cli,gate),True)

    def test_accepted_producer_flags_do_not_admit_ec_execution(self):
        required=os.environ.get("DEVFLOW_REQUIRE_INITIAL_EC_PIN") == "1"
        try:
            from execution_coordinator import bootstrap_pickup
        except ImportError:
            if required:
                self.fail("mandatory initial-publication EC pin unavailable")
            self.skipTest("initial-publication EC pin not present")
        if not hasattr(bootstrap_pickup,"INITIAL_REVIEW_EXECUTION_ACCEPTED"):
            if required:
                self.fail("mandatory EC pin has no initial-review execution gate")
            self.skipTest("legacy MCP dependency predates initial-review gate")
        self.assertIs(bootstrap_pickup.INITIAL_REVIEW_EXECUTION_ACCEPTED,False)

    def test_exact_routes_and_exclusivity(self):
        routes=("_publish_initial_supply","_publish_initial_retirement","_reconcile_initial_supply")
        for opts,expected in (({"initial_review_comment":1},routes[0]),
            ({"initial_review_comment":1,"initial_transition_comment":2},routes[1]),
            ({"initial_reconcile_operation_id":intent()["operation_id"]},routes[2])):
            with ExitStack() as stack:
                mocks={r:stack.enter_context(patch.object(cli,r,return_value=17)) for r in routes}
                call=args(**opts)
                self.assertEqual(17,cli._publish_supply(call))
                for name,m in mocks.items():
                    if name==expected: m.assert_called_once_with(call)
                    else: m.assert_not_called()
        for opts in ({"initial_transition_comment":2},
                     {"initial_review_comment":1,"initial_reconcile_operation_id":"x"},
                     {"initial_transition_comment":2,"initial_reconcile_operation_id":"x"}):
            with patch.object(cli,"_token_from_env") as token:
                with self.assertRaises(ValueError): cli._publish_supply(args(**opts))
                token.assert_not_called()

    def test_retirement_plan_and_reconciliation_observation_read_only(self):
        call=args(initial_review_comment=1,initial_transition_comment=2)
        with patch.object(cli,"_token_from_env",return_value="fixture"), patch.object(cli,"GitHubReadTransport") as reader, patch.object(cli,"_collect_initial_retirement_plan",return_value={"applied":False}) as plan, patch.object(cli,"_SyncCheckGitHubTransport") as writer, patch.object(cli,"_write"):
            self.assertEqual(0,cli._publish_initial_retirement(call))
            plan.assert_called_once_with(reader.return_value,call)
            writer.assert_not_called()
        v=intent()
        with patch.object(cli,"_token_from_env") as token, patch.object(cli,"GitHubReadTransport") as reader, patch.object(cli,"_initial_reconciliation_plan",return_value=(v,AFTER)), patch.object(cli,"_write") as output:
            self.assertEqual(0,cli._reconcile_initial_supply(args(v,initial_reconcile_operation_id=v["operation_id"])))
            reader.assert_called_once_with(token="")
            token.assert_not_called()
            self.assertEqual(AFTER,output.call_args.args[0]["status"])

    def test_reconciliation_plan_requires_exact_target_and_trusted_body(self):
        v=intent(); call=args(v,initial_reconcile_operation_id=v["operation_id"])
        transport=Mock()
        transport.get_repository.return_value={"full_name":call.repository,"private":False,"visibility":"public","owner":ACTOR}
        body={"number":500,"state":"open","html_url":"https://github.com/kinoko34077/devflow/issues/500",
              "title":"[REPO] frequency-warp-vst","body":"paired"}
        with patch.object(cli,"_journal_history",return_value=read([intent_comment(2,v)])), patch.object(cli.devflow_mcp_core,"DevflowService") as service, patch.object(cli.devflow_mcp_core,"parse_sections",return_value={}):
            svc=service.return_value
            svc.get_repository_control.return_value={"issue_number":500,"sections":{}}
            svc.is_repository_control_trusted.return_value=True
            for raw,state in (("paired",AFTER),("empty",BEFORE),("unknown",DRIFT)):
                transport.get_issue.return_value={**body,"body":raw}
                self.assertEqual((v,state),cli._initial_reconciliation_plan(transport,call))
            transport.get_issue.return_value=body
            svc.is_repository_control_trusted.return_value=False
            with self.assertRaisesRegex(ValueError,"canonical Control unknown"):
                cli._initial_reconciliation_plan(transport,call)
            call.attempt_id="wrong"
            with self.assertRaisesRegex(ValueError,"target mismatch"):
                cli._initial_reconciliation_plan(transport,call)
        transport.post_supply_transition.assert_not_called()
        transport.update_issue_body.assert_not_called()

    def test_terminal_only_after_and_other_results_hold(self):
        for action in ("PUBLISH","RETIRE"):
            v=intent() if action=="PUBLISH" else intent("RETIRE","retirer",before="paired",after="empty")
            call=args(v,apply=True,initial_reconcile_operation_id=v["operation_id"])
            for mode in (AFTER,BEFORE,DRIFT,RECORDED,"changed","post-lost","terminal-race","runtime-unknown"):
                if mode=="runtime-unknown" and action=="PUBLISH": continue
                with self.subTest(action=action,mode=mode), ExitStack() as stack:
                    stack.enter_context(patch.dict("os.environ",PROTECTED,clear=True))
                    for name in FLAGS: stack.enter_context(patch.object(cli,name,True))
                    stack.enter_context(patch.object(cli,"_token_from_env",return_value="fixture"))
                    transport=stack.enter_context(patch.object(cli,"_SyncCheckGitHubTransport")).return_value
                    transport.post_supply_transition.return_value=mode!="post-lost"
                    initial=mode if mode in (BEFORE,DRIFT,RECORDED) else AFTER
                    fresh=DRIFT if mode=="changed" else RECORDED if mode=="terminal-race" else initial
                    stack.enter_context(patch.object(cli,"_initial_reconciliation_plan",side_effect=[(v,initial),(v,fresh)]))
                    runtime=stack.enter_context(patch.object(cli,"_initial_retirement_runtime",side_effect=ValueError("UNKNOWN") if mode=="runtime-unknown" else None))
                    stack.enter_context(patch.object(cli,"_journal_terminal_observed",return_value=True))
                    stack.enter_context(patch.object(cli,"_write"))
                    if mode in ("changed","runtime-unknown"):
                        with self.assertRaises(ValueError): cli._reconcile_initial_supply(call)
                    else:
                        self.assertEqual(2 if mode in (BEFORE,DRIFT,"post-lost") else 0,cli._reconcile_initial_supply(call))
                    if mode in (AFTER,"post-lost"):
                        marker,payload=cli.journal.terminal_for(v)
                        sent=transport.post_supply_transition.call_args.args[0]
                        self.assertEqual(marker,sent.splitlines()[0])
                        self.assertEqual(payload,json.loads(sent.splitlines()[1]))
                        if action=="RETIRE": runtime.assert_called_once_with(call.repository,call.owner)
                    else: transport.post_supply_transition.assert_not_called()
                    self.assertLessEqual(transport.post_supply_transition.call_count,1)
                    transport.update_issue_body.assert_not_called()

    def test_internal_publication_requires_all_three_gates_before_effect(self):
        for gate in FLAGS:
            with ExitStack() as stack:
                stack.enter_context(patch.dict("os.environ",PROTECTED,clear=True))
                for name in FLAGS: stack.enter_context(patch.object(cli,name,name!=gate))
                transport=Mock()
                begin=stack.enter_context(patch.object(cli,"_journal_begin"))
                receipt=stack.enter_context(patch.object(cli,"_initial_review_receipt"))
                with self.assertRaisesRegex(ValueError,"HOLD"):
                    cli._apply_initial_supply_verified(transport,args(apply=True),{},"sha256:"+"a"*64)
                begin.assert_not_called()
                receipt.assert_not_called()
                transport.update_issue_body.assert_not_called()
                transport.post_supply_transition.assert_not_called()

    def test_each_gate_and_actor_required_before_writer_token(self):
        for route in (cli._publish_initial_supply,cli._publish_initial_retirement,cli._reconcile_initial_supply):
            for gate in (*FLAGS,"actor"):
                with ExitStack() as stack:
                    stack.enter_context(patch.dict("os.environ",PROTECTED if gate!="actor" else {},clear=True))
                    for name in FLAGS: stack.enter_context(patch.object(cli,name,name!=gate))
                    token=stack.enter_context(patch.object(cli,"_token_from_env"))
                    with self.assertRaises(ValueError): route(args(apply=True))
                    token.assert_not_called()
