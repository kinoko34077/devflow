"""Manager bridge fixtures, no native GitHub writes or model calls."""
import hashlib
import json
import tempfile
import subprocess
import unittest
from unittest.mock import Mock, patch
from pathlib import Path
from tools import pr_scope_effect as effect

HEAD, BASE, TREE, MERGE = ('a'*40, 'b'*40, 'c'*40, 'd'*40)
DIGEST = hashlib.sha256(b'current policy').hexdigest()
N, COMMENT = 123, 456
REF = f'{effect.REPO}#{N}'
OWNER = f'{effect.REPO}#1416'
LOCATOR = f'{effect.WEB}/issues/1416#issuecomment-{COMMENT}'


class EffectTests(unittest.TestCase):
    def setUp(self):
        # Synthetic manager environment even under GitHub Actions. The
        # production guard stays active; separate tests assert its refusal.
        env = {k:v for k,v in effect.os.environ.items()
               if k not in ('GITHUB_ACTIONS', 'GITHUB_EVENT_PATH', 'GITHUB_EVENT_NAME')}
        env_patch = patch.dict(effect.os.environ, env, clear=True)
        env_patch.start(); self.addCleanup(env_patch.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = patch.object(effect, "intent_dir", return_value=Path(self.tmp.name))
        p.start(); self.addCleanup(p.stop)
        self.pr = {'number': N, 'html_url': f'{effect.WEB}/pull/{N}', 'state':'open', 'merged':False,
                   'draft':False, 'head':{'sha':HEAD}, 'body':'',
                   'base':{'sha':BASE,'ref':'main','repo':{'full_name':effect.REPO}}}
        self.records = {'https://api.github.com/user':{'id':effect.ACTOR,'login':'kinoko34077'},
                        effect.API: {'full_name':effect.REPO,'default_branch':'main','private':False,
                                     'owner':{'id':effect.ACTOR},'permissions':{'push':True}},
                        f'{effect.API}/issues/760':{'number':760,'html_url':f'{effect.WEB}/issues/760','state':'open',
                                                    'user':{'id':effect.ACTOR},'body':'current policy'},
                        f'{effect.API}/pulls/{N}':self.pr,
                        f'{effect.API}/branches/main':{'name':'main','commit':{'sha':BASE},'protected':True,
                            'protection':{'enabled':True,'required_status_checks':{'enforcement_level':'everyone','contexts':['verify','pr-owner-metadata'],
                                'checks':[{'context':'verify','app_id':15368},{'context':'pr-owner-metadata','app_id':15368}]}}},
                        f'{effect.API}/git/commits/{MERGE}':{'sha':MERGE,'tree':{'sha':TREE},'parents':[{'sha':BASE}]}}
        self.graph = {'data':{'repository':{'nameWithOwner':effect.REPO,'pullRequest':{
            'number':N,'url':f'{effect.WEB}/pull/{N}','headRefOid':HEAD,
            'closingIssuesReferences':{'totalCount':0,'nodes':[],'pageInfo':{'hasNextPage':False}}}}}}
        self.writer_node = {'number':N,'url':f'{effect.WEB}/pull/{N}','headRefOid':HEAD,
            'baseRefName':'main','baseRefOid':BASE,'baseRepository':{'nameWithOwner':effect.REPO},
            'isDraft':False,'state':'OPEN','merged':False,'isInMergeQueue':False,
            'isMergeQueueEnabled':False,'autoMergeRequest':None,'mergeQueueEntry':None,
            'agentMerge':{'enrollment':None,'status':None}}
        self.writer_graph = {'data':{'repository':{'nameWithOwner':effect.REPO,'isPrivate':False,
            'owner':{'login':'kinoko34077','databaseId':effect.ACTOR},'mergeQueue':None,
            'pullRequests':{'totalCount':1,'pageInfo':{'hasNextPage':False,'endCursor':'cur'},
                            'nodes':[self.writer_node]}}}}
        self.sender = Mock(side_effect=self.merge)
        self.observation = {'status':'OBSERVED','read_only':True,'can_authorize_execution':False,
                            'canonical_pr_ref':REF,'owner_ref':OWNER,'scope_source':LOCATOR,
                            'source_observed_at':{'owner_revision':'2026-12-30T05:00:00Z'}, 'decision':{
                            'disposition':'AUTO_ADVANCE','transition':'MERGE_PR','reason_codes':(),
                            'pr_ref':REF,'pr_number':N,'expected_head_sha':HEAD,'actions':(), 'task_ref':OWNER}}

    def marker_source(self):
        packet={'task_ref':OWNER,'pr_ref':REF,'pr_head_sha':HEAD,'issue_body_sha256':DIGEST,
                'acceptance_scope':'fixture','status':'SATISFIED','evidence_refs':[], 'excluded_scopes':[],
                'evidence_ref_sha256':{},'reconciliation_facts':{}}
        body='<!-- devflow-pr-scope-acceptance -->\n```json\n'+json.dumps(packet)+'\n```'
        source={'id':COMMENT,'issue_url':f'{effect.API}/issues/1416','html_url':LOCATOR,
                'body':body,'created_at':'2026-12-30T04:00:00Z','updated_at':'2026-12-30T04:00:00Z',
                'user':{'id':effect.ACTOR,'login':'kinoko34077'}}
        self.records[f'{effect.API}/issues/comments/{COMMENT}']=source
        return source

    def observe(self, locator=LOCATOR):
        with patch.object(effect,'current_release'), patch.object(effect,'candidate_tree',return_value=TREE), \
             patch.object(effect,'_github_review_packet_with_reader',return_value=((self.pr,[],[],set()),self.get,self.graph)), \
             patch.object(effect,'evaluate'), patch.object(effect,'collect_scope_candidate',return_value=self.observation) as collector, \
             patch.object(effect,'execute_merge') as writer, patch.object(effect,'reserve_intent') as reserve:
            try:
                return effect.observe_marker(locator,DIGEST,readers=(self.get,lambda *_:self.graph),root=Path('.'))
            finally:
                self.observed_collector=collector
                writer.assert_not_called(); reserve.assert_not_called()
                self.sender.assert_not_called()

    def test_marker_intake_genuine_original_to_read_only_effect_inputs(self):
        source=self.marker_source()
        result=self.observe()
        self.assertIs(self.observed_collector.call_args.kwargs.get('selected_comment'),source)
        self.assertEqual(result['status'],'OBSERVED_MANAGER_INPUT')
        self.assertEqual(result['manager_inputs'],{'pr_number':N,'expected_head':HEAD,'expected_base':BASE,
                                                 'scope_acceptance_comment':COMMENT,'current_policy_body_sha256':DIGEST})
        self.assertTrue(result['read_only']);self.assertFalse(result['can_authorize_execution'])
        self.assertFalse(result['attempted']);self.assertFalse(result['applied'])
        self.assertFalse(effect.os.path.lexists(effect.intent_path(N,HEAD)))

    def test_marker_intake_rejects_locator_actor_edit_or_marker(self):
        source=self.marker_source()
        for bad in ('http://github.com/kinoko34077/devflow/issues/1416#issuecomment-456',
                    LOCATOR+'?x=1',LOCATOR.replace('devflow','other')):
            with self.subTest(locator=bad),self.assertRaises(effect.ScopeSourceError): self.observe(bad)
        source['updated_at']='2026-12-30T04:01:00Z'
        with self.assertRaises(effect.ScopeSourceError): self.observe()
        source['updated_at']=source['created_at'];source['user']['id']=999
        with self.assertRaises(effect.ScopeSourceError): self.observe()
        source['user']['id']=effect.ACTOR;source['body']=source['body'].replace('<!-- devflow-pr-scope-acceptance -->','other')
        with self.assertRaises(effect.ScopeSourceError): self.observe()

    def test_marker_intake_rejects_head_source_or_terminal(self):
        self.marker_source();self.pr['head']['sha']='e'*40
        with self.assertRaisesRegex(effect.Hold,'PR_TARGET_IDENTITY_CHANGED'): self.observe()
        self.pr['head']['sha']=HEAD;self.merge()
        with self.assertRaisesRegex(effect.Hold,'PR_SCOPE_ALREADY_TERMINAL'): self.observe()

    def test_marker_intake_existing_intent_or_cancellation_or_closure_blocks(self):
        self.marker_source();path=effect.intent_path(N,HEAD); path.touch()
        with self.assertRaisesRegex(effect.Hold,'PR_EFFECT_INTENT_EXISTS_READBACK_ONLY'): self.observe()
        self.assertTrue(path.exists());path.unlink()  # fixture only
        self.observation['status']='NEEDS_EVIDENCE'
        with self.assertRaisesRegex(effect.Hold,'FRESH_SCOPED_CANDIDATE_NOT_ELIGIBLE'): self.observe()
        self.observation['status']='OBSERVED';self.observation['scope_source']=LOCATOR+'x'
        with self.assertRaisesRegex(effect.Hold,'MANAGER_SCOPE_SOURCE_LOCATOR_CHANGED'): self.observe()
        self.observation['scope_source']=LOCATOR
        self.graph['data']['repository']['pullRequest']['closingIssuesReferences']['totalCount']=1
        with self.assertRaisesRegex(effect.Hold,'NATIVE_CLOSING_OWNER_RELATION'): self.observe()

    def test_marker_intake_context_and_protection_holds(self):
        self.marker_source()
        with patch.dict(effect.os.environ,{'GITHUB_EVENT_NAME':'issue_comment'}),self.assertRaises(effect.Hold): self.observe()
        self.records[f'{effect.API}/branches/main']['protection']['required_status_checks']['enforcement_level']='non_admins'
        with self.assertRaisesRegex(effect.Hold,'CURRENT_BASE_OR_NON_BYPASS_CI_UNVERIFIED'): self.observe()

    def get(self,url):
        return self.records[url]

    def merge(self,*args,**kwargs):
        self.pr.update(state='closed', merged=True, merge_commit_sha=MERGE)

    def graph_read(self, query, variables):
        return self.writer_graph if query == effect.NATIVE_WRITER_QUERY else self.graph

    def run_effect(self, **kwargs):
        with patch.object(effect,'current_release'), patch.object(effect,'candidate_tree',return_value=TREE), \
             patch.object(effect,'_github_review_packet_with_reader',return_value=((self.pr,[],[],set()),self.get,self.graph)), \
             patch.object(effect,'evaluate'), patch.object(effect,'collect_scope_candidate',return_value=self.observation):
            return effect.run(N,HEAD,BASE,COMMENT,DIGEST,readers=(self.get,self.graph_read),root=Path('.'),sender=self.sender,**kwargs)

    def test_actual_writer_guard_preintent_unknown_or_active_no_effect(self):
        import copy
        normal=copy.deepcopy(self.writer_graph)
        for state in ({'agentMerge':None},{'autoMergeRequest':{'enabledAt':'now'}}):
            with self.subTest(state=state):
                self.writer_graph=copy.deepcopy(normal)
                conn=self.writer_graph['data']['repository']['pullRequests']
                conn['nodes'].append(self.writer_node|{'number':N+1,'url':f'{effect.WEB}/pull/{N+1}'}|state)
                conn['totalCount']=2
                result=self.run_effect()
                self.assertEqual(result['status'],'NEEDS_EVIDENCE')
                self.assertFalse(result['attempted'])
                self.assertFalse(effect.os.path.lexists(effect.intent_path(N,HEAD)))
                self.sender.assert_not_called()

    def test_writer_appears_after_reserve_keeps_intent_without_native_send(self):
        import copy
        clear=copy.deepcopy(self.writer_graph)
        active=copy.deepcopy(clear)
        active['data']['repository']['pullRequests']['nodes'][0]['autoMergeRequest']={'enabledAt':'now'}
        observations=iter((clear,active))
        def graph(query,variables):
            return next(observations) if query==effect.NATIVE_WRITER_QUERY else self.graph
        with patch.object(self,'graph_read',side_effect=graph):
            result=self.run_effect()
        self.assertEqual(result['status'],'NEEDS_EVIDENCE')
        self.assertTrue(result['attempted'])
        self.assertTrue(effect.os.path.lexists(effect.intent_path(N,HEAD)))
        self.sender.assert_not_called()
        # A later clear observation does not replay a reserved PR-wide intent.
        self.run_effect()
        self.sender.assert_not_called()

    def test_pre_reserve_veto_no_intent_or_native_send(self):
        veto=Mock(return_value=False)
        result=self.run_effect(pre_reserve_guard=veto)
        self.assertEqual(result['status'],'NEEDS_EVIDENCE')
        self.assertFalse(result['attempted'])
        veto.assert_called_once_with(effect.REPO,N,HEAD)
        self.assertFalse(effect.os.path.lexists(effect.intent_path(N,HEAD)))
        self.sender.assert_not_called()

    def test_pre_reserve_unknown_and_non_boolean_hold(self):
        for veto in (Mock(side_effect=effect.Hold('cancelled')),Mock(side_effect=RuntimeError('unknown')),Mock(return_value='true')):
            with self.subTest(veto=veto):
                result=self.run_effect(pre_reserve_guard=veto)
                self.assertFalse(result['attempted'])
                self.assertFalse(effect.os.path.lexists(effect.intent_path(N,HEAD)))
                self.sender.assert_not_called()

    def test_pre_reserve_callback_cannot_override_existing_gate(self):
        veto=Mock(return_value=True)
        self.graph['data']['repository']['pullRequest']['closingIssuesReferences']['totalCount']=1
        self.assertFalse(self.run_effect(pre_reserve_guard=veto)['attempted'])
        veto.assert_not_called();self.sender.assert_not_called()

    def test_pre_reserve_true_and_native_head_changed_holds(self):
        def changed(*_):
            self.pr['head']['sha']='e'*40
            return True
        result=self.run_effect(pre_reserve_guard=changed)
        self.assertFalse(result['attempted'])
        self.assertFalse(effect.os.path.lexists(effect.intent_path(N,HEAD)))
        self.sender.assert_not_called()

    def test_pre_reserve_concurrent_native_merge_or_closure_holds(self):
        def merged(*_):
            self.merge()
            return True
        self.assertFalse(self.run_effect(pre_reserve_guard=merged)['attempted'])
        self.pr.update(state='open',merged=False)
        def closure(*_):
            self.graph['data']['repository']['pullRequest']['closingIssuesReferences']['totalCount']=1
            return True
        self.assertFalse(self.run_effect(pre_reserve_guard=closure)['attempted'])
        self.assertFalse(effect.os.path.lexists(effect.intent_path(N,HEAD)))
        self.sender.assert_not_called()

    def test_pre_reserve_true_normal_existing_effect(self):
        veto=Mock(return_value=True)
        result=self.run_effect(pre_reserve_guard=veto)
        self.assertEqual(result['status'],'MERGE_CONFIRMED')
        veto.assert_called_once_with(effect.REPO,N,HEAD)
        self.sender.assert_called_once()

    def test_actual_kernel_and_readback(self):
        result=self.run_effect()
        self.assertEqual(result['status'],'MERGE_CONFIRMED')
        self.assertEqual(result['receipt']['tree_sha'],TREE)
        self.sender.assert_called_once()
        args=self.sender.call_args.args
        self.assertIn('PUT',args)
        self.assertIn(f'repos/{effect.REPO}/pulls/{N}/merge',args)
        body=json.loads(self.sender.call_args.kwargs['input'])
        self.assertEqual(body['sha'],HEAD)
        self.assertEqual(body['merge_method'],'squash')
        for flag in ('--admin','--auto','--delete-branch'):
            self.assertNotIn(flag,args)
        recovered=self.run_effect()
        self.assertEqual(recovered['status'],'EXPECTED_MERGED_STATE_OBSERVED')
        self.assertFalse(recovered['applied']); self.assertFalse(recovered['attempted'])
        self.assertEqual(recovered['prior_effect_attribution'],'UNPROVEN')
        self.assertEqual(recovered['receipt']['merge_sha'],MERGE)
        self.sender.assert_called_once()

    def test_observation_without_candidate_holds(self):
        self.observation['decision']['expected_head_sha']='f'*40
        with self.assertRaises(effect.Hold): self.run_effect()
        self.sender.assert_not_called()

    def test_collector_hold_reason_preserved_only_for_typed_code(self):
        self.observation["status"] = "NEEDS_EVIDENCE"
        for raw, expected in (
            ("NEWER_OWNER_DECISION_UNKNOWN", "NEWER_OWNER_DECISION_UNKNOWN"),
            ("unstructured raw error: do not expose", "FRESH_SCOPED_CANDIDATE_NOT_ELIGIBLE"),
            (None, "FRESH_SCOPED_CANDIDATE_NOT_ELIGIBLE"),
        ):
            with self.subTest(reason=raw):
                self.observation["reason"] = raw
                with self.assertRaisesRegex(effect.Hold, "^" + expected + "$"):
                    self.run_effect()
                self.sender.assert_not_called()
                self.assertFalse(effect.os.path.lexists(effect.intent_path(N, HEAD)))

    def test_current_policy_revision_changed(self):
        self.records[f'{effect.API}/issues/760']['body']='changed'
        with self.assertRaises(effect.Hold): self.run_effect()
        self.sender.assert_not_called()

    def test_closing_relation_holds(self):
        self.graph['data']['repository']['pullRequest']['closingIssuesReferences']['totalCount']=1
        self.assertEqual(self.run_effect()['status'],'NEEDS_EVIDENCE')
        self.sender.assert_not_called()

    def test_admin_exemption_holds(self):
        self.records[f'{effect.API}/branches/main']['protection']['required_status_checks']['enforcement_level']='non_admins'
        self.assertEqual(self.run_effect()['status'],'NEEDS_EVIDENCE')
        self.sender.assert_not_called()

    def test_lost_response_actual_readback(self):
        def lost(*args,**kwargs):
            self.merge(*args,**kwargs)
            raise subprocess.TimeoutExpired('gh', 45)
        self.sender.side_effect=lost
        self.assertEqual(self.run_effect()['status'],'MERGE_CONFIRMED')
        self.sender.assert_called_once()

    def test_unknown_response_no_retry(self):
        self.sender.side_effect=subprocess.TimeoutExpired('gh',45)
        result=self.run_effect()
        self.assertEqual(result['status'],'NEEDS_EVIDENCE')
        self.assertTrue(result['attempted'])
        self.sender.assert_called_once()
        follow=self.run_effect()
        self.assertEqual(follow['reason'],'PR_EFFECT_INTENT_EXISTS_READBACK_ONLY')
        self.sender.assert_called_once()

    def test_postmerge_tree_mismatch(self):
        self.records[f'{effect.API}/git/commits/{MERGE}']['tree']['sha']='f'*40
        result=self.run_effect()
        self.assertEqual(result['status'],'NEEDS_EVIDENCE')
        self.assertTrue(result['attempted'])
        self.sender.assert_called_once()

    def test_existing_empty_intent_still_holds(self):
        effect.intent_path(N,HEAD).touch()
        self.assertEqual(self.run_effect()["reason"],"PR_EFFECT_INTENT_INVALID")
        self.sender.assert_not_called()

    def test_new_head_cannot_bypass_unreconciled_intent(self):
        old=effect.intent_path(N,HEAD)
        effect.reserve_intent(old,{"head_sha":HEAD})
        self.assertEqual(old,effect.intent_path(N,"e"*40))
        with self.assertRaises(effect.Hold):
            effect.reserve_intent(effect.intent_path(N,"e"*40),{"head_sha":"e"*40})
        self.assertEqual(json.loads(old.read_text())["head_sha"],HEAD)

    def test_already_merged_without_intent_is_generic(self):
        self.merge()
        result=self.run_effect()
        self.assertEqual(result['status'],'ALREADY_MERGED_OBSERVED')
        self.assertNotIn('receipt',result)
        self.sender.assert_not_called()

    def test_restart_readback_mismatch_never_claims_success(self):
        self.assertEqual(self.run_effect()['status'],'MERGE_CONFIRMED')
        self.records[f'{effect.API}/git/commits/{MERGE}']['parents']=[{'sha':'f'*40}]
        result=self.run_effect()
        self.assertEqual(result['reason'],'POSTMERGE_TREE_OR_PARENT_UNCONFIRMED')
        self.assertFalse(result['attempted']); self.assertNotIn('receipt',result)
        self.sender.assert_called_once()

    def test_restart_readback_corrupt_or_untrusted_receipt_never_claims_success(self):
        self.assertEqual(self.run_effect()['status'],'MERGE_CONFIRMED')
        path=effect.intent_path(N,HEAD)
        original=path.read_bytes()
        obj=json.loads(original)
        for key,value in [('repository','somebody/else'),('pr_number',True),('owner_ref','wrong'),
                          ('tree_sha','x'*40),('status','MERGE_CONFIRMED')]:
            with self.subTest(key=key):
                path.write_text(json.dumps({**obj,key:value}))
                self.assertEqual(self.run_effect()['reason'],'PR_EFFECT_INTENT_INVALID')
        path.write_text(original.decode().replace('"repository":', '"repository":"duplicate","repository":'))
        self.assertEqual(self.run_effect()['reason'],'PR_EFFECT_INTENT_INVALID')
        path.write_bytes(original);path.chmod(0o644)
        self.assertEqual(self.run_effect()['reason'],'PR_EFFECT_INTENT_INVALID')
        self.sender.assert_called_once()

    def test_restarted_current_new_head_preserves_old_unreconciled_intent(self):
        self.sender.side_effect=subprocess.TimeoutExpired('gh',45)
        self.run_effect()
        path=effect.intent_path(N,HEAD); original=path.read_bytes()
        self.pr['head']['sha']='e'*40
        result=effect.reconcile_intent(self.get,path,N,self.pr)
        self.assertEqual(result['reason'],'PR_EFFECT_INTENT_HEAD_CHANGED_RECONCILIATION_REQUIRED')
        self.assertEqual(path.read_bytes(),original)
        self.sender.assert_called_once()

    def test_event_context_forbidden(self):
        for key in ('GITHUB_ACTIONS', 'GITHUB_EVENT_PATH', 'GITHUB_EVENT_NAME'):
            with self.subTest(key=key), patch.dict(effect.os.environ,{key:'fake'}):
                with self.assertRaisesRegex(effect.Hold, 'MANAGER_EVENT_CONTEXT_FORBIDDEN'):
                    self.run_effect()
                self.sender.assert_not_called()

    def test_candidate_tree_proof(self):
        proof={'status':'OBSERVED','head_sha':HEAD,'base_sha':BASE,'live_base_sha':BASE,
               'candidate':{'status':'OBSERVED','kind':'SYNTHETIC_MERGE','tree_sha':TREE}}
        with patch.object(effect,'read_pr_verification',return_value=proof), patch.object(effect,'GitHubReader') as reader:
            reader.return_value.get_git_commit.return_value={'sha':HEAD,'tree':{'sha':TREE}}
            self.assertEqual(effect.candidate_tree(self.get,N,HEAD,BASE),TREE)
            proof['candidate']['tree_sha']='f'*40
            with self.assertRaises(effect.Hold): effect.candidate_tree(self.get,N,HEAD,BASE)

    def test_distinct_current_synthetic_tree_uses_common_native_evidence_not_rebase(self):
        current='f'*40
        proof={'status':'OBSERVED','head_sha':HEAD,'base_sha':BASE,'live_base_sha':BASE,
               'candidate':{'status':'OBSERVED','kind':'SYNTHETIC_MERGE','tree_sha':current}}
        evidence={'status':'OBSERVED','pr_head_sha':HEAD,'pr_base_sha':BASE,
                  'target_tree':current,'checkout_tree':current,
                  'historical_candidate_decision':{'action':'REUSE_CANDIDATE','reason':'EQUIVALENT_SUCCESS'},
                  'tested_tree':None,'can_skip_verification':False}
        producer=Mock()
        with patch.object(effect,'read_pr_verification',return_value=proof), patch.object(effect,'GitHubReader') as reader, \
             patch.object(effect,'read_reviewed_native_producer',return_value=(producer,'e'*40),create=True) as load, \
             patch.object(effect,'read_native_candidate_evidence',return_value=evidence,create=True) as observe:
            reader.return_value.get_git_commit.return_value={'sha':HEAD,'tree':{'sha':TREE}}
            self.assertEqual(effect.candidate_tree(self.get,N,HEAD,BASE,root=Path(self.tmp.name)),current)
            load.assert_called_once();observe.assert_called_once()
            for changed in ({'checkout_tree':TREE},{'pr_base_sha':MERGE},
                            {'historical_candidate_decision':{'action':'RUN'}},
                            {'status':'UNKNOWN'},{'can_skip_verification':True}):
                observe.return_value={**evidence,**changed}
                with self.assertRaises(effect.Hold):
                    effect.candidate_tree(self.get,N,HEAD,BASE,root=Path(self.tmp.name))
            proof['candidate']['tree_sha']=TREE
            observe.reset_mock();load.reset_mock()
            self.assertEqual(effect.candidate_tree(self.get,N,HEAD,BASE,root=Path(self.tmp.name)),TREE)
            observe.assert_not_called();load.assert_not_called()

    def test_common_native_writer_boundary_counts_writers_not_other_open_prs(self):
        def node(n, *, draft=False, base=BASE):
            return {'number':n,'url':f'{effect.WEB}/pull/{n}','headRefOid':HEAD,'baseRefName':'main',
                    'baseRefOid':base,'baseRepository':{'nameWithOwner':effect.REPO},
                    'isDraft':draft,'state':'OPEN','merged':False,'isInMergeQueue':False,
                    'isMergeQueueEnabled':False,'autoMergeRequest':None,'mergeQueueEntry':None,
                    'agentMerge':{'enrollment':None,'status':None}}
        def packet(rows, *, count=None, more=False, cursor=None):
            return {'data':{'repository':{'nameWithOwner':effect.REPO,'isPrivate':False,
                'owner':{'login':'kinoko34077','databaseId':effect.ACTOR},'mergeQueue':None,
                'pullRequests':{'totalCount':len(rows) if count is None else count,
                    'pageInfo':{'hasNextPage':more,'endCursor':cursor},'nodes':rows}}}}
        other=node(N+1,base=MERGE)  # unrelated stale base is not an active writer
        self.assertIs(effect.verify_no_native_integration_writer(
            lambda *_:packet([node(N),other,node(N+2,draft=True)]),N,HEAD,BASE),True)
        pages=Mock(side_effect=[packet([node(N)],count=2,more=True,cursor='next'),
                                packet([other],count=2)])
        self.assertIs(effect.verify_no_native_integration_writer(pages,N,HEAD,BASE),True)
        self.assertEqual(pages.call_args_list[1].args[1]['after'],'next')
        for changed in ({'autoMergeRequest':{'enabledAt':'now'}},{'isInMergeQueue':True},
                        {'mergeQueueEntry':{'id':'q'}},{'agentMerge':{'enrollment':{'enabled':True},'status':None}},
                        {'agentMerge':{'enrollment':None,'status':{'activeSession':{'__typename':'Session'}}}}):
            with self.assertRaisesRegex(effect.Hold,'OTHER_POTENTIAL'):
                effect.verify_no_native_integration_writer(lambda *_:packet([node(N),other|changed]),N,HEAD,BASE)
        for changed in ({'autoMergeRequest':False},{'agentMerge':None},{'isInMergeQueue':None}):
            with self.assertRaisesRegex(effect.Hold,'NATIVE_WRITER_STATE_UNKNOWN'):
                effect.verify_no_native_integration_writer(lambda *_:packet([node(N),other|changed]),N,HEAD,BASE)
        with self.assertRaises(effect.Hold):
            effect.verify_no_native_integration_writer(lambda *_:packet([other]),N,HEAD,BASE)
        with self.assertRaises(effect.Hold):
            effect.verify_no_native_integration_writer(lambda *_:packet([node(N)],count=2),N,HEAD,BASE)

if __name__=='__main__': unittest.main()
