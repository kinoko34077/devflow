"""Initial candidate preparation is non-authoritative, read-only and fail closed."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from tools import maintenance_supply as ms
from tools.maintenance_sync_check import canonical_body_sha256, withdraw_candidate_projection
from scripts import maintenance_audit as cli

OWNER = "kinoko34077"
ACTOR = {"id": 79015263, "login": OWNER}
NOW = "2026-12-27T18:00:00Z"
PROTECTED = {
    "GITHUB_ACTIONS":"true","GITHUB_EVENT_NAME":"workflow_dispatch",
    "GITHUB_REPOSITORY":"kinoko34077/devflow","GITHUB_REF":"refs/heads/main",
    "GITHUB_ACTOR_ID":"79015263","GITHUB_ACTOR":"kinoko34077",
    "GITHUB_TRIGGERING_ACTOR":"kinoko34077",
}


def fixture(repo_name="frequency-warp-vst", n=392, control_number=500,
            machine_task=True):
    repository = OWNER + "/" + repo_name
    body = "Bounded source work. No publication or permission changes."
    if machine_task:
        body += ("\n<!-- DEVFLOW_REPOSITORY_ISSUE_METADATA_V1_BEGIN -->\n"
                 + json.dumps({"schema_version": 1, "record_role": "TASK",
                 "type": "FEATURE", "work_status": "WORK_ORDER_READY",
                 "scope_ready": True, "requires_user_confirmation": False,
                 "external_wait": False})
                 + "\n<!-- DEVFLOW_REPOSITORY_ISSUE_METADATA_V1_END -->")
    owner = {"number": n, "html_url": f"https://github.com/{repository}/issues/{n}",
             "state": "open", "user": ACTOR.copy(), "body": body}
    cbody = (f"## Repository\n\n`{repository}`\n\n## Work Status\n\n"
             "`WORK_ORDER_READY`\n\n## Repository State\n\n`ACTIVE`\n\n"
             "## Next Action\n\nBounded implementation.\n")
    control_ref = f"{OWNER}/devflow#{control_number}"
    control = {"repository": repository, "control_ref": control_ref,
               "repository_state": "ACTIVE", "work_status": "WORK_ORDER_READY",
               "trusted": True, "observed_at": NOW, "fresh_until":"2026-12-27T19:00:00Z",
               "publisher_execution_attempt_id":"publisher-a",
               "human_gate": False, "reviewer_gate": False, "external_wait":False,
               "security_gate": False, "branch":"main", "head_sha":"a"*40}
    review = {"repository":repository, "control_ref":control_ref,
              "task_ref":f"{repository}#{n}", "owner_body_sha256":canonical_body_sha256(body),
              "control_body_sha256":canonical_body_sha256(cbody),
              "control_manual_sha256":ms.control_manual_sha256(cbody,repository,control_ref),
              "work_class":"implementation", "required_capabilities":["node","tests"],
              "required_environment":["linux"], "conflict_keys":["repo:"+repository],
              "dependency_ready":True, "conflict_clear":True, "human_gate":False,
              "reviewer_gate":False, "external_wait":False, "security_gate":False,
              "reviewed_at":NOW, "review_ref":"https://github.com/kinoko34077/devflow/issues/209#issuecomment-1",
              "reviewed_scope":"bounded implementation", "reviewer_attempt_id":"review-a", "fee_boundary":"NO_ADDITIONAL_COST",
              "risk":"LOW", "branch":"main", "head_sha":"a"*40,
              "admission_basis":"MACHINE_TASK", "owner_approval_ref":None,
              "owner_approval_body_sha256":None,
              "scope_ready":True, "blocked":False, "requires_user_confirmation":False,
              "source_evidence":{"observed_at":NOW,
                  "owner_comments_sha256":"sha256:"+__import__("hashlib").sha256(b"[]").hexdigest(),
                  "open_pull_requests_sha256":"sha256:"+__import__("hashlib").sha256(b"[]").hexdigest(),
                  "dependencies":[]}}
    repo = {"full_name": repository, "private":False, "visibility":"public",
            "archived":False, "disabled":False, "owner":ACTOR.copy(), "default_branch":"main", "id":1416615773}
    return dict(review=review, repository_snapshot=repo, owner_issue=owner,
                control_body=cbody, control_snapshot=control)

class InitialSupplyTests(unittest.TestCase):
    def test_fw_machine_task_builds_non_authoritative_existing_projection(self):
        f = fixture()
        result = ms.prepare_initial_owner_supply(**f)
        self.assertEqual(result["status"], "DRAFT_NOT_PUBLISHED")
        self.assertFalse(result["applied"])
        self.assertFalse(result["authority_granted"])
        body = result["proposed_control_body"]
        self.assertTrue(body.startswith(f["control_body"]))
        self.assertEqual(ms.extract_existing_admission(body, repository=f["review"]["repository"],
            control_ref=f["review"]["control_ref"], task_ref=f["review"]["task_ref"]),
            result["supply"]["admission"])
        self.assertTrue(ms.published_by_attempt(result["supply"], "publisher-a"))
        self.assertFalse(ms.published_by_attempt(result["supply"], "consumer-b"))
        self.assertEqual(result["supply"]["portfolio"]["required_capabilities"], ["node", "tests"])
        self.assertEqual(result["supply"]["portfolio"]["required_environment"], ["linux"])

    def test_manual_digest_stable_only_for_known_generated_projections(self):
        f=fixture()
        result=ms.prepare_initial_owner_supply(**f,review_body_sha256="sha256:"+"1"*64)
        expected=f["review"]["control_manual_sha256"]
        digest=lambda body:ms.control_manual_sha256(body,f["review"]["repository"],f["review"]["control_ref"])
        self.assertEqual(digest(result["proposed_control_body"]),expected)
        bad_cache="<!-- DEVFLOW_REPOSITORY_PROJECTION_V1_BEGIN -->\n## Next Action\n\n[HUMAN_GATE]\n<!-- DEVFLOW_REPOSITORY_PROJECTION_V1_END -->"
        with self.assertRaises(ValueError):
            digest(f["control_body"]+"\n\n"+bad_cache)
        self.assertNotEqual(digest(f["control_body"].replace("WORK_ORDER_READY","BLOCKED")),expected)
        self.assertNotEqual(digest(f["control_body"]+"\n<!-- UNKNOWN -->"),expected)
        self.assertNotEqual(digest(f["control_body"].replace("## Next Action\n\n","## Next Action\n\n\n")),expected)
        f["control_body"]+="Changed manual gate"
        f["review"]["control_body_sha256"]=canonical_body_sha256(f["control_body"])
        with self.assertRaisesRegex(ValueError,"digest mismatch"):
            ms.prepare_initial_owner_supply(**f)
        with self.assertRaises(ValueError):
            digest(f["control_body"]+ms.CANDIDATE_BEGIN)

    def test_bound_candidate_is_atomic_and_old_parser_refuses(self):
        f=fixture()
        plan=ms.prepare_initial_owner_supply(**f, review_body_sha256="sha256:"+"1"*64)
        self.assertIsNotNone(plan["initial_binding"])
        self.assertIn("initial_review_binding",plan["proposed_control_body"])
        self.assertEqual(plan["initial_binding"]["admission_sha256"],
                         ms._canonical_hash(plan["supply"]["admission"]))
        with self.assertRaisesRegex(ValueError,"unsupported"):
            ms.extract_existing_admission(plan["proposed_control_body"],
                repository=f["review"]["repository"],control_ref=f["review"]["control_ref"],
                task_ref=f["review"]["task_ref"])
        with self.assertRaisesRegex(ValueError,"retirement"):
            ms.reconcile_control_projection_body(plan["proposed_control_body"],None,
                                                 task_ref=f["review"]["task_ref"])

    def test_reciprocal_origin_survives_either_single_side_removal(self):
        f = fixture()
        review = f["review"]
        plan = ms.prepare_initial_owner_supply(**f, review_body_sha256="sha256:"+"1"*64)
        body = plan["proposed_control_body"]
        projection_args = dict(repository=review["repository"], control_ref=review["control_ref"])
        task = review["task_ref"]
        portfolio, start, end = ms._parse_projection_block(
            body, start_marker=ms.PORTFOLIO_BEGIN, end_marker=ms.PORTFOLIO_END,
            schema_version=ms.PORTFOLIO_SCHEMA_VERSION, array_key="entries", **projection_args)
        entry = portfolio["entries"][0]
        self.assertEqual(entry["initial_publication_id"], plan["initial_binding"]["publication_id"])
        self.assertEqual(plan["initial_binding"]["portfolio_sha256"], ms._canonical_hash(entry))
        self.assertEqual(plan["supply"]["portfolio"], entry)
        # Candidate-only or portfolio-only removal must never be accepted by
        # ordinary republish/withdraw. Neither partial edit changes other text.
        candidate, cstart, cend = ms._parse_projection_block(
            body, start_marker=ms.CANDIDATE_BEGIN, end_marker=ms.CANDIDATE_END,
            schema_version=ms.ADMISSION_SCHEMA_VERSION, array_key="candidates", **projection_args)
        del candidate["candidates"][0]["initial_review_binding"]
        candidate_stripped = ms._replace_projection_payload(body, start=cstart, end=cend, value=candidate)
        del entry["initial_publication_id"]
        portfolio_stripped = ms._replace_projection_payload(body, start=start, end=end, value=portfolio)
        for partial in (candidate_stripped, portfolio_stripped):
            with self.subTest(partial=partial), self.assertRaises(ValueError):
                ms.extract_existing_admission(partial, task_ref=task, **projection_args)
            with self.assertRaisesRegex(ValueError, "retirement"):
                ms.reconcile_control_projection_body(partial, None, task_ref=task)
            with self.assertRaisesRegex(ValueError, "retirement"):
                ms.reconcile_catalog_maintenance_projection_body(partial, None, task_ref=task)
            with self.assertRaisesRegex(ValueError, "retirement"):
                withdraw_candidate_projection(partial, repository=review["repository"], task_ref=task)

    def test_rtr_legacy_is_not_promoted_even_with_review(self):
        f = fixture("reverb-time-remapping", 48, 1192, False)
        with self.assertRaisesRegex(ms.MaintenanceSupplyError, "legacy owner"):
            ms.prepare_initial_owner_supply(**f)

    def test_legacy_requires_separate_source_bound_review(self):
        f=fixture("reverb-time-remapping",48,1192,False)
        f["review"]["admission_basis"]="LEGACY_REVIEWED"
        f["review"]["owner_approval_ref"]="https://github.com/kinoko34077/devflow/issues/209#issuecomment-2"
        f["review"]["owner_approval_body_sha256"]="sha256:"+"2"*64
        result=ms.prepare_initial_owner_supply(**f)
        self.assertEqual(result["status"],"DRAFT_NOT_PUBLISHED")
        self.assertTrue(result["effect_blocked"])
        f["review"]["owner_approval_ref"]=f["review"]["review_ref"]
        with self.assertRaises(ValueError):
            ms.prepare_initial_owner_supply(**f)

    def test_rejects_unknown_or_active_gates_and_mismatched_digest(self):
        for field, value in (("human_gate",True), ("reviewer_gate",None),
            ("external_wait",True), ("security_gate",True), ("dependency_ready",False),
            ("conflict_clear",None), ("owner_body_sha256","sha256:"+"0"*64),
            ("control_body_sha256","sha256:"+"0"*64), ("required_capabilities",[]),
            ("required_environment",[]), ("reviewed_at","2026-12-27T16:00:00Z"),
            ("head_sha","b"*40),("branch","other"),("fee_boundary",None),("risk",None),
            ("review_ref","unknown"),("reviewed_scope","")):
            f = fixture()
            f["review"][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                ms.prepare_initial_owner_supply(**f)

    def test_different_owner_private_archive_and_conflict_rejected(self):
        for field, value in (("private",True), ("visibility","private"),
            ("archived",True), ("disabled",True), ("owner",{"id":1,"login":OWNER})):
            f=fixture()
            f["repository_snapshot"][field]=value
            with self.subTest(field=field), self.assertRaises(ValueError):
                ms.prepare_initial_owner_supply(**f)
        f=fixture()
        f["review"]["conflict_keys"]=[]
        with self.assertRaises(ValueError):
            ms.prepare_initial_owner_supply(**f)
        f=fixture()
        f["owner_issue"]["user"]={"id":1, "login":OWNER}
        with self.assertRaises(ValueError):
            ms.prepare_initial_owner_supply(**f)

    def test_existing_or_partial_markers_never_replaced(self):
        for marker in (ms.CANDIDATE_BEGIN, ms.CANDIDATE_END, ms.PORTFOLIO_BEGIN,
                       ms.PORTFOLIO_END, ms.CANDIDATE_BEGIN+"\n"+ms.CANDIDATE_END):
            f=fixture()
            f["control_body"]+=marker
            f["review"]["control_body_sha256"]=canonical_body_sha256(f["control_body"])
            with self.subTest(marker=marker), self.assertRaises(ValueError):
                ms.prepare_initial_owner_supply(**f)

    def test_explicit_empty_projections_allow_next_reviewed_candidate(self):
        f=fixture()
        repo=f["review"]["repository"]
        ctl=f["review"]["control_ref"]
        c={"schema_version":1,"source_ref":ctl,"repository":repo,"candidates":[]}
        p={"schema_version":ms.PORTFOLIO_SCHEMA_VERSION,"source_ref":ctl,"repository":repo,"entries":[]}
        def with_blocks(c,p):
            g=fixture()
            g["control_body"] += ("\n"+ms.CANDIDATE_BEGIN+"\n"+json.dumps(c)+"\n"+ms.CANDIDATE_END+
                                  "\nKEEP THIS MANUAL TEXT\n"+ms.PORTFOLIO_BEGIN+"\n"+json.dumps(p)+"\n"+ms.PORTFOLIO_END)
            g["review"]["control_body_sha256"]=canonical_body_sha256(g["control_body"])
            g["review"]["control_manual_sha256"]=ms.control_manual_sha256(g["control_body"],repo,ctl)
            return g
        result=ms.prepare_initial_owner_supply(**with_blocks(c,p))
        self.assertIn("KEEP THIS MANUAL TEXT",result["proposed_control_body"])
        self.assertEqual(result["proposed_control_body"].count(ms.CANDIDATE_BEGIN),1)
        for altered_c,altered_p in ((dict(c,candidates=[{"task":"different"}]),p),
                                    (c,dict(p,entries=[{"task":"different"}])),
                                    (dict(c,source_ref="wrong"),p),
                                    (c,dict(p,schema_version="wrong")),
                                    (dict(c,schema_version=True),p),
                                    (dict(c,schema_version=1.0),p)):
            with self.subTest(c=altered_c,p=altered_p),self.assertRaises(ValueError):
                ms.prepare_initial_owner_supply(**with_blocks(altered_c,altered_p))
        duplicate=with_blocks(c,p)
        duplicate["control_body"]=duplicate["control_body"].replace('"candidates": []','"candidates": [{"fake": 1}], "candidates": []')
        duplicate["review"]["control_body_sha256"]=canonical_body_sha256(duplicate["control_body"])
        with self.assertRaises(ValueError):
            ms.prepare_initial_owner_supply(**duplicate)

    def test_blocked_repo_and_bad_machine_metadata_rejected(self):
        f=fixture()
        f["control_snapshot"]["work_status"]="BLOCKED"
        with self.assertRaises(ValueError):
            ms.prepare_initial_owner_supply(**f)
        for key, old, new in (("scope_ready", "true", "false"),
                               ("external_wait", "false", "true"),
                               ("requires_user_confirmation", "false", "true")):
            f=fixture()
            f["owner_issue"]["body"]=f["owner_issue"]["body"].replace(f'"{key}": {old}', f'"{key}": {new}')
            f["review"]["owner_body_sha256"]=canonical_body_sha256(f["owner_issue"]["body"])
            with self.subTest(key=key), self.assertRaises(ValueError):
                ms.prepare_initial_owner_supply(**f)

    def test_nonimplementation_phase_and_existing_implementation_ref_rejected(self):
        for fields in [{"next_action_tag":tag} for tag in ("RELEASE","WAIT","REVIEW","USER_DECISION","MERGE")] + [{"implementation_ref":"https://github.com/kinoko34077/frequency-warp-vst/pull/1"}]:
            f=fixture()
            b=f["owner_issue"]["body"]
            d=json.loads(b.split("<!-- DEVFLOW_REPOSITORY_ISSUE_METADATA_V1_BEGIN -->",1)[1].split("<!-- DEVFLOW_REPOSITORY_ISSUE_METADATA_V1_END -->",1)[0])
            d.update(fields)
            f["owner_issue"]["body"]=b.split("<!-- DEVFLOW_REPOSITORY_ISSUE_METADATA_V1_BEGIN -->")[0]+"<!-- DEVFLOW_REPOSITORY_ISSUE_METADATA_V1_BEGIN -->\n"+json.dumps(d)+"\n<!-- DEVFLOW_REPOSITORY_ISSUE_METADATA_V1_END -->"
            f["review"]["owner_body_sha256"]=canonical_body_sha256(f["owner_issue"]["body"])
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                ms.prepare_initial_owner_supply(**f)

    def test_receipt_requires_exact_numeric_author_id_unedited_comment(self):
        f=fixture()
        payload=dict(f["review"])
        del payload["review_ref"]
        receipt={"id":1, "html_url":f["review"]["review_ref"],
                 "issue_url":"https://api.github.com/repos/kinoko34077/devflow/issues/209",
                 "user":ACTOR.copy(), "created_at":NOW, "updated_at":NOW,
                 "body":"<!-- devflow-initial-supply-review:v1 -->\n"+json.dumps(payload)}
        class Transport:
            def get_json(self,path):
                return receipt
        self.assertEqual(cli._initial_review_receipt(Transport(),1),(f["review"],canonical_body_sha256(receipt["body"])))
        for key,value in (("user",{"id":1,"login":OWNER}),("updated_at","2026-12-27T18:01:00Z"),
                          ("id",2),("body","approved"),("issue_url","wrong")):
            old=receipt[key]
            receipt[key]=value
            with self.subTest(key=key), self.assertRaises(ValueError):
                cli._initial_review_receipt(Transport(),1)
            receipt[key]=old

    def test_protected_publish_is_separate_attempt_and_exact_recheck(self):
        import argparse
        f=fixture()
        receipt_sha="sha256:"+"1"*64
        plan=ms.prepare_initial_owner_supply(**f,review_body_sha256=receipt_sha)
        review=f["review"]
        plan["journal_before_raw_sha256"]=cli.journal.raw_digest(f["control_body"])
        args=argparse.Namespace(apply=True, token_env="TEST", initial_review_comment=1,
              repository=review["repository"], control=500, owner=review["task_ref"],
              work_class="implementation", attempt_id="publisher-a", output=None)
        class Transport:
            def __init__(self): self.effects=[]; self.body=None
            def update_issue_body(self,repo,number,sha,body,**kw):
                self.effects.append((repo,number,sha,kw))
                self.body=body
                return True
            def get_issue(self,*a): return {"body":self.body}
            def post_supply_transition(self,body):
                self.effects.append(body)
                return True
        class Service:
            def __init__(self,transport): pass
            def is_repository_control_trusted(self,*a): return True
        protected={
            "GITHUB_ACTIONS":"true","GITHUB_EVENT_NAME":"workflow_dispatch",
            "GITHUB_REPOSITORY":"kinoko34077/devflow","GITHUB_REF":"refs/heads/main",
            "GITHUB_ACTOR_ID":"79015263","GITHUB_ACTOR":"kinoko34077",
            "GITHUB_TRIGGERING_ACTOR":"kinoko34077"}
        transport=Transport()
        with patch.dict("os.environ",{},clear=True), self.assertRaises(ValueError):
            cli._publish_initial_supply(args)
        with patch.object(cli,"INITIAL_SUPPLY_CONSUMER_ACCEPTED",False), patch.dict("os.environ",protected,clear=True), patch.object(cli,"_token_from_env",return_value="fixture"), patch.object(cli,"_SyncCheckGitHubTransport",return_value=transport), patch.object(cli,"_initial_review_receipt",return_value=(review,receipt_sha)), patch.object(cli,"_collect_initial_supply_plan",return_value=plan), self.assertRaisesRegex(ValueError,"HOLD"):
            cli._publish_initial_supply(args)
        with patch.dict("os.environ",protected,clear=True), patch.object(cli,"INITIAL_SUPPLY_CONSUMER_ACCEPTED",True), patch.object(cli,"INITIAL_SUPPLY_JOURNAL_ACCEPTED",True), patch.object(cli,"_initial_review_receipt",return_value=(review,receipt_sha)), patch.object(cli,"_collect_initial_supply_plan",side_effect=ValueError("stale")), self.assertRaisesRegex(ValueError,"stale"):
            cli._apply_initial_supply_verified(transport,args,review,receipt_sha)
        self.assertEqual(transport.effects,[])
        with patch.object(cli,"INITIAL_SUPPLY_CONSUMER_ACCEPTED",True), patch.object(cli,"INITIAL_SUPPLY_JOURNAL_ACCEPTED",True), patch.dict("os.environ",protected,clear=True), patch.object(cli,"_initial_review_receipt") as reread:
            wrong = argparse.Namespace(**{**vars(args),"control":501})
            with self.assertRaisesRegex(ValueError,"target mismatch"):
                cli._apply_initial_supply_verified(transport,wrong,review,receipt_sha)
            reread.assert_not_called()
        self.assertEqual(transport.effects,[])
        with patch.object(cli,"INITIAL_SUPPLY_CONSUMER_ACCEPTED",True), patch.object(cli,"INITIAL_SUPPLY_JOURNAL_ACCEPTED",True), patch.dict("os.environ",protected,clear=True), patch.object(cli,"_token_from_env",return_value="fixture"), patch.object(cli,"_SyncCheckGitHubTransport",return_value=transport), patch.object(cli,"_initial_review_receipt",return_value=(review,receipt_sha)), patch.object(cli,"_collect_initial_supply_plan",return_value=plan) as collect, patch.object(cli.devflow_mcp_core,"DevflowService",Service), patch.object(cli,"_journal_begin"), patch.object(cli,"_journal_assert_pending"), patch.object(cli,"_journal_terminal_observed",return_value=True), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli._publish_supply(args),0)
        self.assertEqual(collect.call_count,3)
        self.assertEqual(len(transport.effects),2)
        self.assertEqual(transport.effects[0][-1], {"expected_control_repository":review["repository"], "allow_initial_bootstrap_control":True, "expected_initial_raw_sha256":plan["journal_before_raw_sha256"],
            "initial_publish_clock":{"reviewed_at":review["reviewed_at"],"observed_at":plan["supply"]["portfolio"]["observed_at"],
                                     "fresh_until":plan["supply"]["portfolio"]["fresh_until"]}})
        self.assertIn("publisher-a",transport.effects[1])
        self.assertFalse(json.loads(out.getvalue())["authority_granted"])

    def test_derived_control_writer_trust_requires_unique_identity_and_sections(self):
        f=fixture()
        number=500
        issue={"user":{"id":41898282,"login":"github-actions[bot]"},"body":f["control_body"]}
        class Service:
            def __init__(self,transport): pass
            def is_repository_control_trusted(self, issue, repo): return True
            def get_repository_control(self, repo):
                return {"issue_number":number,"sections":cli.devflow_mcp_core.parse_sections(f["control_body"])}
        with patch.object(cli.devflow_mcp_core,"DevflowService",Service):
            self.assertTrue(cli._control_source_trusted(None,issue,f["review"]["repository"],number))
            self.assertFalse(cli._control_source_trusted(None,issue,f["review"]["repository"],number+1))
            issue["body"]+="\n## Other\nChanged"
            self.assertFalse(cli._control_source_trusted(None,issue,f["review"]["repository"],number))

    def test_ordinary_control_paths_reject_bootstrap_author(self):
        f = fixture()
        repo = f["review"]["repository"]
        issue = {"number":500, "title":"[REPO] frequency-warp-vst",
                 "state":"open", "updated_at":NOW, "body":f["control_body"],
                 "user":{"id":41898282,"login":"github-actions[bot]"}}
        transport = object.__new__(cli._SyncCheckGitHubTransport)
        transport.get_issue = Mock(return_value=issue)
        transport._opener = Mock(side_effect=AssertionError("unexpected native write"))
        with patch.object(cli, "_control_source_trusted", return_value=True) as derived:
            with self.assertRaisesRegex(ValueError, "trusted open canonical"):
                transport.get_control(repo, f["review"]["control_ref"])
            with self.assertRaisesRegex(ValueError, "trusted open canonical"):
                cli._control_supply_snapshot(transport, repo, f["review"]["control_ref"],
                    owner_ref=f["review"]["task_ref"], observed_at=NOW, attempt_id="a")
            self.assertFalse(transport.update_issue_body(
                OWNER+"/devflow",500,canonical_body_sha256(issue["body"]),issue["body"],
                expected_control_repository=repo))
            derived.assert_not_called()
        transport._opener.assert_not_called()

    def test_derived_writer_is_opt_in_and_protected(self):
        f = fixture()
        repo = f["review"]["repository"]
        body = f["control_body"]
        issue = {"number":500, "title":"[REPO] frequency-warp-vst",
                 "state":"open", "updated_at":NOW, "body":body,
                 "user":{"id":41898282,"login":"github-actions[bot]"}}
        transport = object.__new__(cli._SyncCheckGitHubTransport)
        transport.get_issue = Mock(return_value=issue)
        transport._opener = Mock(side_effect=AssertionError("unexpected native write"))
        class Service:
            trusted = True
            number = 500
            sections = cli.devflow_mcp_core.parse_sections(body)
            def __init__(self,transport): pass
            def is_repository_control_trusted(self, issue, repo): return self.trusted
            def get_repository_control(self,repo):
                return {"issue_number":self.number,"sections":self.sections}
        def write(digest=None, **kw):
            return transport.update_issue_body(OWNER+"/devflow",500,
                digest or canonical_body_sha256(body), body,
                expected_control_repository=repo, allow_initial_bootstrap_control=True,
                expected_initial_raw_sha256=cli.journal.raw_digest(body), **kw)
        with patch.object(cli.devflow_mcp_core,"DevflowService",Service), patch.dict("os.environ",PROTECTED,clear=True):
            for gate in ("INITIAL_SUPPLY_CONSUMER_ACCEPTED","INITIAL_SUPPLY_RETIREMENT_ACCEPTED","INITIAL_SUPPLY_JOURNAL_ACCEPTED"):
                with patch.object(cli,gate,False):
                    self.assertFalse(write())
            transport.get_issue.assert_not_called()
            with patch.object(cli,"INITIAL_SUPPLY_CONSUMER_ACCEPTED",True), patch.object(cli,"INITIAL_SUPPLY_JOURNAL_ACCEPTED",True):
                self.assertTrue(write())
                self.assertFalse(write("sha256:"+"f"*64))
                Service.trusted = False
                self.assertFalse(write())
                Service.trusted = True
                Service.number = 501
                self.assertFalse(write())
                Service.number = 500
                Service.sections = {}
                self.assertFalse(write())
                Service.sections = cli.devflow_mcp_core.parse_sections(body)
                with patch.dict("os.environ",{"GITHUB_ACTOR_ID":"1"}):
                    self.assertFalse(write())
                self.assertFalse(transport.update_issue_body(OWNER+"/devflow",500,
                    canonical_body_sha256(body),body,allow_initial_bootstrap_control=True))
        transport._opener.assert_not_called()

    def test_initial_boundary_risk_attempt_and_freshness(self):
        for risk in ("LOW","MEDIUM","HIGH","CRITICAL"):
            f=fixture("reverb-time-remapping",48,1192,False)
            f["review"].update(admission_basis="LEGACY_REVIEWED",
                owner_approval_ref="https://github.com/kinoko34077/devflow/issues/209#issuecomment-2",
                owner_approval_body_sha256="sha256:"+"2"*64,risk=risk)
            with self.subTest(risk=risk):
                if risk in {"LOW","MEDIUM"}:
                    self.assertEqual(ms.prepare_initial_owner_supply(**f)["status"],"DRAFT_NOT_PUBLISHED")
                else:
                    with self.assertRaises(ValueError):
                        ms.prepare_initial_owner_supply(**f)
        f=fixture()
        f["review"]["reviewer_attempt_id"]=f["control_snapshot"]["publisher_execution_attempt_id"]
        with self.assertRaises(ValueError):
            ms.prepare_initial_owner_supply(**f)
        for observed,allowed in (("2026-12-27T18:59:59Z",True),("2026-12-27T19:00:01Z",False)):
            f=fixture()
            f["control_snapshot"].update(observed_at=observed,fresh_until="2026-12-27T20:00:00Z")
            if allowed:
                self.assertEqual(ms.prepare_initial_owner_supply(**f)["supply"]["portfolio"]["fresh_until"],"2026-12-27T19:00:00Z")
            else:
                with self.assertRaises(ValueError):
                    ms.prepare_initial_owner_supply(**f)
        f=fixture()
        f["control_snapshot"]["fresh_until"]="2026-12-27T18:30:00Z"
        self.assertEqual(ms.prepare_initial_owner_supply(**f)["supply"]["portfolio"]["fresh_until"],"2026-12-27T18:30:00Z")
        f=fixture()
        f["owner_issue"]["body"]=f["owner_issue"]["body"].replace(
            '"scope_ready": true','"work_order_ref": "https://github.com/kinoko34077/devflow/issues/209", "scope_ready": true')
        f["review"]["owner_body_sha256"]=canonical_body_sha256(f["owner_issue"]["body"])
        with self.assertRaisesRegex(ValueError, "Work Order provenance"):
            ms.prepare_initial_owner_supply(**f)


    def test_receipt_time_window_and_actor_are_independent_boundaries(self):
        f=fixture()
        payload=dict(f["review"])
        del payload["review_ref"]
        transport=Mock()
        for created,allowed in (("2026-12-27T17:59:59Z",False),
            ("2026-12-27T18:05:00Z",True),("2026-12-27T18:05:01Z",False)):
            receipt={"id":1, "html_url":f["review"]["review_ref"],
                "issue_url":"https://api.github.com/repos/kinoko34077/devflow/issues/209",
                "user":ACTOR.copy(), "created_at":created, "updated_at":created,
                "body":"<!-- devflow-initial-supply-review:v1 -->\n"+json.dumps(payload)}
            transport.get_json.return_value=receipt
            if allowed:
                cli._initial_review_receipt(transport,1)
            else:
                with self.assertRaisesRegex(ValueError, "time mismatch"):
                    cli._initial_review_receipt(transport,1)
        import argparse
        args=argparse.Namespace(apply=True)
        for key in PROTECTED:
            with self.subTest(key=key), patch.dict("os.environ",{**PROTECTED,key:"wrong"},clear=True), patch.object(cli,"INITIAL_SUPPLY_CONSUMER_ACCEPTED",True), patch.object(cli,"INITIAL_SUPPLY_JOURNAL_ACCEPTED",True), patch.object(cli,"_initial_review_receipt") as reread:
                with self.assertRaisesRegex(ValueError, "protected publish workflow"):
                    cli._publish_initial_supply(args)
                with self.assertRaisesRegex(ValueError, "protected publish workflow"):
                    cli._apply_initial_supply_verified(transport,args,f["review"],"sha256:"+"a"*64)
                reread.assert_not_called()

    def test_source_evidence_exact_subset_sort_and_partial_denial(self):
        f=fixture()
        repo=f["review"]["repository"]
        iurl=f"https://api.github.com/repos/{repo}/issues/392"
        c1={"id":10,"user":{"id":79015263},"issue_url":iurl,
            "created_at":NOW,"updated_at":NOW,"body":"a\n"}
        c2=dict(c1,id=9,body="b")
        p1={"number":1,"user":{"id":79015263},"created_at":NOW,"updated_at":NOW,
            "state":"open","draft":True,"title":"Draft PR","body":None,"head":{"sha":"b"*40},
            "base":{"sha":"a"*40,"repo":{"full_name":repo}}}
        class Fake:
            link=None
            def _request(self,path):
                return ([c1,c2] if "/comments?" in path else [p1],
                        {"Link":self.link} if self.link else {})
        transport=Fake()
        with patch.object(cli,"_utc_now",return_value=NOW):
            out=cli._initial_source_evidence(transport,None,repo,392,[])
            expected=[{"id":9,"user_id":79015263,"created_at":NOW,"updated_at":NOW,"body":"b"},
                      {"id":10,"user_id":79015263,"created_at":NOW,"updated_at":NOW,"body":"a\n"}]
            self.assertEqual(out["owner_comments_sha256"],ms._canonical_hash(expected))
            c1["body"]="a changed"
            self.assertNotEqual(cli._initial_source_evidence(transport,None,repo,392,[])["owner_comments_sha256"],
                                out["owner_comments_sha256"])
            transport.link='<https://api.github.com/example?page=2>; rel="next"'
            with self.assertRaisesRegex(ValueError,"incomplete"):
                cli._initial_source_evidence(transport,None,repo,392,[])

    def test_comments_paginate_fixed_target_and_cap(self):
        class Fake:
            def __init__(self): self.paths=[]
            def _request(self,path):
                self.paths.append(path)
                if len(self.paths)==1:
                    return [{}]*100,{"Link":'<https://api.github.com/repositories/1416615773/issues/1/comments?per_page=100&page=2>; rel="next"'}
                return [{}],{"Link":'<https://api.github.com/other?page=1>; rel="prev"'}
        transport=Fake()
        rows=cli._bounded_initial_page(transport,"/repos/kinoko34077/r/issues/1/comments?per_page=100",max_pages=5,repository_id=1416615773)
        self.assertEqual(len(rows),101)
        self.assertEqual(transport.paths[-1],"/repos/kinoko34077/r/issues/1/comments?per_page=100&page=2")
        with self.assertRaises(ValueError):
            cli._bounded_initial_page(Fake(),"/repos/kinoko34077/r/issues/1/comments?per_page=100")
        with self.assertRaisesRegex(ValueError,"target mismatch"):
            cli._bounded_initial_page(Fake(),"/repos/kinoko34077/r/issues/1/comments?per_page=100",max_pages=5,repository_id=42)

    def test_review_source_timestamp_and_dependency_must_be_exact(self):
        for evidence in ({"observed_at":"2026-12-27T17:54:59Z"}, {"dependencies":[{"repository":"other/r","number":1,"state":"open","body_sha256":"sha256:"+"a"*64}]},
                         {"owner_comments_sha256":"bad"}):
            f=fixture()
            f["review"]["source_evidence"].update(evidence)
            with self.subTest(evidence=evidence),self.assertRaises(ValueError):
                ms.prepare_initial_owner_supply(**f)

    def test_cli_read_only_entry_uses_live_identity_and_no_mutation(self):
        f=fixture()
        review=f["review"]
        repo=review["repository"]
        ctl_number=500
        raw_ctl={"number":ctl_number, "html_url":f"https://github.com/{OWNER}/devflow/issues/{ctl_number}",
                 "title":"[REPO] frequency-warp-vst","state":"open","body":f["control_body"]}
        class FakeTransport:
            def __init__(self, token): pass
            def get_issue(self, repository, n):
                return raw_ctl if repository==OWNER+"/devflow" else f["owner_issue"]
            def get_repository(self, repository):
                return f["repository_snapshot"]
            def get_json(self, path):
                return {"ref":"refs/heads/main","object":{"sha":"a"*40}}
            def _request(self,path):
                return [],{}
        class FakeService:
            def __init__(self, transport): pass
            def get_repository_control(self, repository):
                return {"issue_number":ctl_number,"sections":cli.devflow_mcp_core.parse_sections(f["control_body"], reject_duplicates=True)}
            def is_repository_control_trusted(self, issue, repository):
                return True
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"review.json"
            path.write_text(json.dumps(review))
            out=io.StringIO()
            with patch.object(cli,"GitHubReadTransport",FakeTransport), patch.object(
                cli.devflow_mcp_core,"DevflowService",FakeService), patch.object(
                cli,"_token_from_env",return_value="test-value"), patch.object(cli,"_utc_now",return_value=NOW), contextlib.redirect_stdout(out):
                rc=cli.main(["plan-initial-supply","--review",str(path),"--attempt-id","publisher-a"])
            self.assertEqual(rc,0,out.getvalue())
            self.assertEqual(json.loads(out.getvalue())["status"],"DRAFT_NOT_PUBLISHED")
            before=json.loads(out.getvalue())
            with patch.object(cli.devflow_mcp_core,"DevflowService",FakeService),patch.object(cli,"_utc_now",return_value="2026-12-27T18:00:01Z"):
                after=cli._collect_initial_supply_plan(FakeTransport("fixture"),review,"publisher-a",plan_observed_at=NOW)
                self.assertEqual(after["proposed_control_body"],before["proposed_control_body"])
            with patch.object(cli.devflow_mcp_core,"DevflowService",FakeService),patch.object(cli,"_utc_now",return_value="2026-12-27T19:00:01Z"):
                with self.assertRaisesRegex(ValueError,"freshness unavailable"):
                    cli._collect_initial_supply_plan(FakeTransport("fixture"),review,"publisher-a",plan_observed_at=NOW)

class InitialRetirementTests(unittest.TestCase):
    def inputs(self, *, legacy=False):
        f=fixture("reverb-time-remapping",48,1192,False) if legacy else fixture()
        r=f["review"]
        if legacy:
            r.update(admission_basis="LEGACY_REVIEWED",
                owner_approval_ref="https://github.com/kinoko34077/devflow/issues/209#issuecomment-2",
                owner_approval_body_sha256="sha256:"+"2"*64)
        digest="sha256:"+"1"*64
        plan=ms.prepare_initial_owner_supply(**f,review_body_sha256=digest)
        b=plan["initial_binding"]
        transition={"task":r["task_ref"],"control_ref":r["control_ref"],"publication_id":b["publication_id"],
            "publisher_execution_attempt_id":b["publisher_execution_attempt_id"],
            "binding_sha256":plan["binding_sha256"],"review_ref":r["review_ref"]}
        return dict(control_body=plan["proposed_control_body"], repository=r["repository"],
            control_ref=r["control_ref"], task_ref=r["task_ref"], review=r, review_body_sha256=digest,
            transition=transition, retirer_attempt_id="retire-a", observed_at="2026-12-28T12:00:00Z")

    def test_expired_historical_pair_retired_without_rewriting_manual(self):
        for legacy in (False, True):
            g=self.inputs(legacy=legacy)
            original=g["control_body"]+"\n## Current changed manual source\n\nHEAD advanced; issue closed.\n"
            g["control_body"]=original
            plan=ms.prepare_initial_owner_retirement(**g)
            self.assertFalse(plan["authority_granted"])
            self.assertFalse(plan["applied"])
            self.assertTrue(plan["effect_blocked"])
            self.assertEqual(plan["expected_control_body_sha256"],canonical_body_sha256(original))
            edited=plan["proposed_control_body"]
            # Non-target bytes must exactly survive, not just normalized digest.
            def outside(body):
                import re
                for start,end in ((ms.CANDIDATE_BEGIN,ms.CANDIDATE_END),(ms.PORTFOLIO_BEGIN,ms.PORTFOLIO_END)):
                    body=re.sub(re.escape(start)+r".*?"+re.escape(end),start+end,body,flags=re.S)
                return body
            self.assertEqual(outside(edited),outside(original))
            self.assertEqual(ms.extract_existing_admission(edited,repository=g["repository"],
                control_ref=g["control_ref"],task_ref=g["task_ref"]),None)
            self.assertNotIn("initial_publication_id",edited)
            with self.assertRaises(ValueError):
                ms.prepare_initial_owner_retirement(**{**g,"control_body":edited})

    def test_retirement_rejects_partial_tamper_attempt_and_receipt_mismatch(self):
        for key,value in (("retirer_attempt_id","publisher-a"),("review_body_sha256","sha256:"+"3"*64),
            ("transition",{}),("observed_at","2026-12-27T17:00:00Z")):
            g=self.inputs()
            with self.subTest(key=key),self.assertRaises(ValueError):
                ms.prepare_initial_owner_retirement(**{**g,key:value})
        g=self.inputs()
        original=g["control_body"]
        for marker,end,key,field in ((ms.CANDIDATE_BEGIN,ms.CANDIDATE_END,"candidates","initial_review_binding"),
                                   (ms.PORTFOLIO_BEGIN,ms.PORTFOLIO_END,"entries","initial_publication_id")):
            start=original.index(marker)+len(marker); stop=original.index(end)
            outer=json.loads(original[start:stop]);outer[key][0].pop(field)
            partial=original[:start]+"\n"+json.dumps(outer)+"\n"+original[stop:]
            with self.subTest(field=field),self.assertRaises(ValueError):
                ms.prepare_initial_owner_retirement(**{**g,"control_body":partial})
            # Duplicate envelope entries must be rejected independently.
            duplicate=json.loads(original[start:stop]); duplicate[key].append(duplicate[key][0])
            with self.assertRaises(ValueError):
                ms.prepare_initial_owner_retirement(**{**g,"control_body":original[:start]+"\n"+json.dumps(duplicate)+"\n"+original[stop:]})
        with self.assertRaises(ValueError):
            ms.prepare_initial_owner_retirement(**{**g,"control_body":original.replace('"scope_ready": true','"scope_ready": 1',1)})
        with self.assertRaises(ValueError):
            ms.reconcile_control_projection_body(original,None,task_ref=g["task_ref"])

    def test_retirement_live_receipt_transition_and_changed_owner(self):
        import argparse
        f=fixture()
        r=f["review"]; payload={k:v for k,v in r.items() if k!="review_ref"}
        receipt_body="<!-- devflow-initial-supply-review:v1 -->\n"+json.dumps(payload)
        plan=ms.prepare_initial_owner_supply(**f,review_body_sha256=canonical_body_sha256(receipt_body))
        transition={"task":r["task_ref"],"control_ref":r["control_ref"],"publication_id":plan["supply"]["publication_id"],
            "publisher_execution_attempt_id":"publisher-a","binding_sha256":plan["binding_sha256"],"review_ref":r["review_ref"]}
        def comment(number,body):
            return {"id":number,"html_url":f"https://github.com/kinoko34077/devflow/issues/209#issuecomment-{number}",
                "issue_url":"https://api.github.com/repos/kinoko34077/devflow/issues/209","user":ACTOR.copy(),
                "created_at":NOW,"updated_at":NOW,"body":body}
        receipt=comment(1,receipt_body)
        published=comment(4,"<!-- devflow-initial-supply-transition:v1 -->\n"+json.dumps(transition))
        current_body=plan["proposed_control_body"]+"\n## Current Changed Manual\n\nOwner changed.\n"
        current={"number":500,"html_url":"https://github.com/kinoko34077/devflow/issues/500",
            "title":"[REPO] frequency-warp-vst","state":"open","body":current_body}
        owner={**f["owner_issue"],"state":"closed","body":"New owner body. Different from reviewed."}
        transport=Mock()
        transport.get_json.side_effect=lambda path:receipt if path.endswith("/1") else published
        transport.get_issue.side_effect=lambda repo,number:current if number==500 else owner
        transport.get_repository.return_value=f["repository_snapshot"]
        args=argparse.Namespace(repository=r["repository"], control=500,owner=r["task_ref"],
            work_class="implementation",initial_review_comment=1,initial_transition_comment=4,attempt_id="retire-a")
        with patch.object(cli.devflow_mcp_core,"DevflowService") as svc, patch.object(cli,"_initial_retirement_runtime",return_value=NOW) as runtime, patch.object(cli,"_utc_now",return_value="2026-12-28T12:00:00Z"):
            svc.return_value.get_repository_control.return_value={"issue_number":500,
                "sections":cli.devflow_mcp_core.parse_sections(current_body,reject_duplicates=True)}
            svc.return_value.is_repository_control_trusted.return_value=True
            result=cli._collect_initial_retirement_plan(transport,args)
            self.assertIn("Owner changed.",result["proposed_control_body"])
            self.assertFalse(result["applied"])
            self.assertEqual(transport.get_json.call_count,2) # no current HEAD re-admission
            for bad in ({"updated_at":"2026-12-27T18:00:01Z"},{"user":{"id":1,"login":OWNER}},{"body":"partial transition"}):
                saved=published.copy()
                published.update(bad)
                with self.assertRaises(ValueError):
                    cli._collect_initial_retirement_plan(transport,args)
                published.clear();published.update(saved)
            self.assertEqual(runtime.call_count,1)
            svc.return_value.is_repository_control_trusted.return_value=False
            with self.assertRaisesRegex(ValueError,"Control trust"):
                cli._collect_initial_retirement_plan(transport,args)
            transport.update_issue_body.assert_not_called()

    def test_retirement_runtime_dependency_unavailable_holds(self):
        with patch.object(cli.devflow_mcp_core,"load_coordinator_state",side_effect=ImportError):
            with self.assertRaisesRegex(ValueError,"runtime unavailable or unknown"):
                cli._initial_retirement_runtime("kinoko34077/frequency-warp-vst","kinoko34077/frequency-warp-vst#392")

    def test_retirement_persisted_runtime_blocks_related_claim(self):
        try:
            from execution_coordinator.model import Claim,CoordinatorState,Role
            from execution_coordinator.query import StateReadResult
        except ImportError:
            self.skipTest("optional canonical EC package unavailable")
        from datetime import datetime,timezone,timedelta
        repo="kinoko34077/frequency-warp-vst"; task=repo+"#392"
        now=datetime.now(timezone.utc)
        at=(now-timedelta(minutes=1)).isoformat().replace("+00:00","Z")
        def state(claims):
            return StateReadResult(CoordinatorState(claims=claims),at)
        with patch.object(cli.devflow_mcp_core,"load_coordinator_state",return_value=state({})) as read:
            self.assertEqual(cli._initial_retirement_runtime(repo,task),at)
            self.assertEqual(read.call_args.args[0]._token,"")
            self.assertEqual(read.call_args.kwargs,{"require_persisted_snapshot":True})
            # An empty runtime state with future metadata cannot be admitted.
            read.return_value=StateReadResult(CoordinatorState(),
                (now+timedelta(minutes=5)).isoformat().replace("+00:00","Z"))
            with self.assertRaisesRegex(ValueError,"runtime unavailable or unknown"):
                cli._initial_retirement_runtime(repo,task)
            # Each separate source of relatedness blocks, even for unswept leases.
            for task_ref,keys in ((task,()),(repo+"#999",()),("kinoko34077/else#2",("repo:"+repo,)),
                    ("kinoko34077/else#2",("component:"+repo+":ui",)),
                    ("kinoko34077/else#2",("path-group:"+repo+":src",))):
                read.return_value=state({"claim":Claim("claim",1,task_ref,Role.IMPLEMENTER,"worker",
                    keys,now,now,now,now-timedelta(seconds=1))})
                with self.subTest(task=task_ref), self.assertRaisesRegex(ValueError,"related Claim"):
                    cli._initial_retirement_runtime(repo,task)

    def test_retirement_each_flag_and_protected_actor_is_independently_required(self):
        import argparse
        args=argparse.Namespace(apply=True)
        flags=("INITIAL_SUPPLY_RETIREMENT_ACCEPTED","INITIAL_SUPPLY_CONSUMER_ACCEPTED",
               "INITIAL_SUPPLY_JOURNAL_ACCEPTED")
        transport=Mock()
        # A single False must block even when the other two gates pass.
        for blocked in flags:
            with self.subTest(blocked=blocked), contextlib.ExitStack() as stack:
                for flag in flags:
                    stack.enter_context(patch.object(cli,flag,flag!=blocked))
                stack.enter_context(patch.dict("os.environ",PROTECTED,clear=True))
                collect=stack.enter_context(patch.object(cli,"_collect_initial_retirement_plan",
                    side_effect=AssertionError("incorrectly reached effect preparation")))
                with self.assertRaisesRegex(ValueError,"HOLD"):
                    cli._apply_initial_retirement_verified(transport,args)
                collect.assert_not_called()
        # Actor context is a separate condition, as is the strict bool apply.
        with contextlib.ExitStack() as stack:
            for flag in flags:
                stack.enter_context(patch.object(cli,flag,True))
            collect=stack.enter_context(patch.object(cli,"_collect_initial_retirement_plan",
                side_effect=AssertionError("incorrectly reached effect preparation")))
            for key in PROTECTED:
                with self.subTest(key=key),patch.dict("os.environ",{**PROTECTED,key:"wrong"},clear=True):
                    with self.assertRaisesRegex(ValueError,"protected publish workflow"):
                        cli._apply_initial_retirement_verified(transport,args)
            for value in (False,1,"true"):
                with self.subTest(apply=value),patch.dict("os.environ",PROTECTED,clear=True):
                    with self.assertRaisesRegex(ValueError,"protected publish workflow"):
                        cli._apply_initial_retirement_verified(transport,argparse.Namespace(apply=value))
            collect.assert_not_called()
        transport.assert_not_called()
        transport.update_issue_body.assert_not_called()
        transport.post_supply_transition.assert_not_called()

    def test_retirement_exact_opt_in_and_post_readback_are_required(self):
        import argparse
        g=self.inputs()
        plan=ms.prepare_initial_owner_retirement(**g)
        plan.update(review_ref=g["review"]["review_ref"],journal_before_raw_sha256=cli.journal.raw_digest(g["control_body"]))
        args=argparse.Namespace(apply=True,control=500,repository=g["repository"],
            owner=g["task_ref"],attempt_id=g["retirer_attempt_id"],output=None)
        for body_matches, trusted in ((False,True),(True,False)):
            with self.subTest(body_matches=body_matches,trusted=trusted),contextlib.ExitStack() as stack:
                transport=Mock()
                transport.update_issue_body.return_value=True
                transport.get_issue.return_value={"body":plan["proposed_control_body"] if body_matches else "drift"}
                stack.enter_context(patch.dict("os.environ",PROTECTED,clear=True))
                for flag in ("INITIAL_SUPPLY_RETIREMENT_ACCEPTED","INITIAL_SUPPLY_CONSUMER_ACCEPTED","INITIAL_SUPPLY_JOURNAL_ACCEPTED"):
                    stack.enter_context(patch.object(cli,flag,True))
                stack.enter_context(patch.object(cli,"_collect_initial_retirement_plan",return_value=plan))
                stack.enter_context(patch.object(cli,"_journal_begin"))
                stack.enter_context(patch.object(cli,"_journal_assert_pending"))
                service=stack.enter_context(patch.object(cli.devflow_mcp_core,"DevflowService"))
                service.return_value.is_repository_control_trusted.return_value=trusted
                with self.assertRaisesRegex(ValueError,"readback mismatch; reconcile HOLD"):
                    cli._apply_initial_retirement_verified(transport,args)
                transport.update_issue_body.assert_called_once_with("kinoko34077/devflow",500,
                    plan["expected_control_body_sha256"],plan["proposed_control_body"],
                    expected_control_repository=g["repository"],allow_initial_bootstrap_control=True,
                    expected_initial_raw_sha256=plan["journal_before_raw_sha256"])
                transport.post_supply_transition.assert_not_called()

    def test_retirement_adapter_denies_and_cas_failure_has_no_transition(self):
        import argparse
        g=self.inputs()
        plan=ms.prepare_initial_owner_retirement(**g)
        plan["review_ref"]=g["review"]["review_ref"]
        plan["journal_before_raw_sha256"]=cli.journal.raw_digest(g["control_body"])
        args=argparse.Namespace(apply=True,control=500,repository=g["repository"],
                owner=g["task_ref"],attempt_id=g["retirer_attempt_id"],output=None)
        transport=Mock()
        with patch.dict("os.environ",PROTECTED,clear=True),patch.object(cli,"_collect_initial_retirement_plan",return_value=plan) as collect, patch.object(cli,"_journal_begin"), patch.object(cli,"_journal_assert_pending"):
            with patch.object(cli,"INITIAL_SUPPLY_RETIREMENT_ACCEPTED",False), self.assertRaisesRegex(ValueError,"HOLD"):
                cli._apply_initial_retirement_verified(transport,args)
            collect.assert_not_called()
            transport.update_issue_body.assert_not_called()
            with patch.object(cli,"INITIAL_SUPPLY_CONSUMER_ACCEPTED",True), patch.object(cli,"INITIAL_SUPPLY_JOURNAL_ACCEPTED",True),patch.object(cli,"INITIAL_SUPPLY_RETIREMENT_ACCEPTED",True):
                transport.update_issue_body.return_value=False
                with self.assertRaisesRegex(ValueError,"changed before"):
                    cli._apply_initial_retirement_verified(transport,args)
                transport.post_supply_transition.assert_not_called()
                transport.update_issue_body.return_value=True
                transport.get_issue.return_value={"body":plan["proposed_control_body"]}
                transport.post_supply_transition.return_value=False
                with patch.object(cli.devflow_mcp_core,"DevflowService") as service, contextlib.redirect_stdout(io.StringIO()) as out:
                    service.return_value.is_repository_control_trusted.return_value=True
                    call=argparse.Namespace(**{**vars(args),"initial_review_comment":1,
                        "initial_transition_comment":4,"token_env":"TEST"})
                    with patch.object(cli,"_token_from_env",return_value="fixture"), patch.object(cli,"_SyncCheckGitHubTransport",return_value=transport):
                        self.assertEqual(cli._publish_supply(call),2)
                self.assertEqual(json.loads(out.getvalue())["status"],"RETIREMENT_RECONCILE_HOLD")
                self.assertFalse(json.loads(out.getvalue())["authority_granted"])
                self.assertEqual(transport.post_supply_transition.call_count,1)


if __name__=="__main__":
    unittest.main()
