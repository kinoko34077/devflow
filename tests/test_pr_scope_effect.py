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
        self.sender = Mock(side_effect=self.merge)
        self.observation = {'status':'OBSERVED','read_only':True,'can_authorize_execution':False,
                            'canonical_pr_ref':REF,'owner_ref':OWNER,'decision':{
                            'disposition':'AUTO_ADVANCE','transition':'MERGE_PR','reason_codes':(),
                            'pr_ref':REF,'pr_number':N,'expected_head_sha':HEAD,'actions':(), 'task_ref':OWNER}}

    def get(self,url):
        return self.records[url]

    def merge(self,*args,**kwargs):
        self.pr.update(state='closed', merged=True, merge_commit_sha=MERGE)

    def run_effect(self):
        with patch.object(effect,'current_release'), patch.object(effect,'candidate_tree',return_value=TREE), \
             patch.object(effect,'_github_review_packet_with_reader',return_value=((self.pr,[],[],set()),self.get,self.graph)), \
             patch.object(effect,'evaluate'), patch.object(effect,'collect_scope_candidate',return_value=self.observation):
            return effect.run(N,HEAD,BASE,COMMENT,DIGEST,readers=(self.get,lambda *_:self.graph),root=Path('.'),sender=self.sender)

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

if __name__=='__main__': unittest.main()
