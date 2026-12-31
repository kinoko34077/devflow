from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
import hashlib
import json
import os
import tempfile
import unittest
from unittest.mock import patch
from tools import ci_local_demand as demand
from tools.ci_github_evidence import ExecutionInputs, TrustedLocalExecutionReceipt
from tools.ci_local_pr_job import Snapshot, JobError
from tests.test_ci_local_pr_job import policy, HEAD, BASE, TREE


@unittest.skipUnless(os.name=="posix" and Path("/usr/bin/systemd-run").is_file(),"Linux host")
class DemandTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name).resolve()
        self.p=policy()
        self.policy_path=self.root/"policy.json"
        self.inputs=ExecutionInputs(TREE,*("f"*64,)*4)
        self.now=datetime(2026,12,5,12,tzinfo=timezone.utc)
        self.receipt=TrustedLocalExecutionReceipt(self.p.repository,self.p.repository_id,
            self.p.pr,demand._GUARANTEE,HEAD,BASE,self.inputs,"success","witness",None)
        self.args=(self.p,self.policy_path,self.root,self.root,self.root,"a"*64,"b"*64)

    def test_equivalent_skips_registration_even_when_requested(self):
        with patch.object(demand,"witnessed_receipt",return_value=self.receipt), patch.object(
            demand,"current_inputs",return_value=(Snapshot(HEAD,BASE),self.inputs)), patch.object(
            demand.job,"register_request") as reg, patch.object(demand.job,"native_route_inactive") as native:
            result=demand.assess_and_register(*self.args,enqueue=True,now=self.now)
            self.assertEqual(result["action"],"REUSE_CANDIDATE")
            reg.assert_not_called()
            native.assert_not_called()

    def test_changed_inputs_require_current_native_state_and_explicit_enqueue(self):
        changed=replace(self.inputs,tree_sha="a"*40)
        with patch.object(demand,"witnessed_receipt",return_value=self.receipt), patch.object(
            demand,"current_inputs",return_value=(Snapshot(HEAD,BASE),changed)), patch.object(
            demand.job,"register_request",return_value="REQUEST_REGISTERED") as reg, patch.object(
            demand.job,"native_route_inactive",return_value=False) as native, patch.object(
            demand,"wake_registered_once",return_value="COMPLETED_SUCCESS") as wake:
            result=demand.assess_and_register(*self.args,now=self.now)
            self.assertEqual(result["action"],"RUN")
            self.assertEqual(result["changed_inputs"],["tree_sha"])
            native.assert_not_called()
            self.assertEqual(demand.assess_and_register(*self.args,enqueue=True,now=self.now)["registration_reason"],"NATIVE_ROUTE_ACTIVE_OR_UNKNOWN")
            reg.assert_not_called()
            native.return_value=True
            result=demand.assess_and_register(*self.args,enqueue=True,now=self.now)
            self.assertEqual(result["registration"],"REQUEST_REGISTERED")
            self.assertEqual(result["immediate_execution"],"COMPLETED_SUCCESS")
            wake.assert_called_once()
            reg.assert_called_once_with(self.p,self.policy_path,self.root,self.root,self.root,expected_base=BASE,expected_inputs=changed)

    def test_missing_or_invalid_witness_never_measures_or_enqueues(self):
        with patch.object(demand,"witnessed_receipt",side_effect=JobError("WITNESS_DIGEST_MISMATCH")),patch.object(
            demand,"current_inputs") as measure,patch.object(demand.job,"register_request") as reg:
            with self.assertRaises(JobError):
                demand.assess_and_register(*self.args,enqueue=True,now=self.now)
            measure.assert_not_called()
            reg.assert_not_called()

    def test_actual_private_witness_record_and_tamper(self):
        import dataclasses
        from tools import ci_local_pr_job as job
        p=self.p
        digest=self.inputs.recipe_sha256
        ident=hashlib.sha256(json.dumps({"schema":"local-ci-request.v2","policy":p.digest,
            "recipe_sha256":digest,"repository":p.repository,"pr":p.pr,"head":HEAD,"base":BASE},
            sort_keys=True,separators=(",",":")).encode("ascii")).hexdigest()
        path=self.root/(ident+".json")
        value={"schema":"local-ci-measurement.v3","guarantee":demand._GUARANTEE,
            "repository":p.repository,"repository_id":p.repository_id,"pr":p.pr,
            "head":HEAD,"base":BASE,"merge_base":BASE,"policy_sha256":p.digest,
            "runtime_archives":{a.version:a.sha256 for a in p.assets},
            "completed_at":"2026-12-05T11:00:01.500+00:00",
            "local_execution_inputs":dataclasses.asdict(self.inputs),
            "native_ci":False,"can_authorize_merge":False,"trusted_collector":False,
            "measurement":{"tree_sha":TREE,"workflow_blob":p.recipe.workflow_blob,
                "native_ci":False,"can_authorize_merge":False,"all_steps_success":True,
                "steps":[{"version":v,"step":s,"exit_code":0,"output_sha256":"a"*64,
                           "tests":1 if s=="unit" else None} for v in p.recipe.versions
                           for s in ("unit","compile","cli")]}}
        def write(path,obj):
            path.write_text(json.dumps(obj))
            path.chmod(0o600)
        write(self.root/"jobs.json",{"schema_version":1,"jobs":[]})
        with patch.object(job,"observe_snapshot",return_value=Snapshot(HEAD,BASE)), patch.object(
            job,"measure_input_group",return_value=digest),patch.object(job.os,"geteuid",return_value=1000):
            job.register_request(p,self.policy_path,self.root,self.root,self.root,expected_base=BASE)
        registry = json.loads((self.root/"jobs.json").read_text())
        registry["jobs"].append(dict(registry["jobs"][0], id="old-completed", cwd=str(self.root/"removed")))
        write(self.root/"jobs.json", registry)
        with self.assertRaises(ValueError):
            demand.local_autorunner.jobs_from(self.root/"jobs.json")
        write(self.root/"state.json",{ident:{"slot":"once","status":"SUCCESS","attempts":1,
            "exit_code":0,"started_at":"2026-12-05T11:00:00+00:00","finished_at":"2026-12-05T11:00:01+00:00"}})
        write(path,value)
        sha=hashlib.sha256(path.read_bytes()).hexdigest()
        args=(p,self.policy_path,self.root,self.root,self.root,ident,sha)
        self.assertEqual(demand.witnessed_receipt(*args,now=self.now).inputs,self.inputs)
        target = registry["jobs"][0]
        original_cwd = target["cwd"]
        target["cwd"] = str(self.root/"missing-target")
        write(self.root/"jobs.json", registry)
        with self.assertRaises(ValueError):
            demand.witnessed_receipt(*args,now=self.now)
        target["cwd"] = original_cwd
        write(self.root/"jobs.json", registry)
        value["measurement"]["steps"][0]["exit_code"]=1
        write(path,value)
        with self.assertRaisesRegex(JobError,"WITNESS_DIGEST_MISMATCH"):
            demand.witnessed_receipt(*args,now=self.now)
        with self.assertRaisesRegex(JobError,"WITNESS_STEPS_INVALID"):
            demand.witnessed_receipt(*args[:-1],hashlib.sha256(path.read_bytes()).hexdigest(),now=self.now)

    def test_completed_failed_suite_step_plan_uses_same_witness_and_current_inputs(self):
        import dataclasses
        from tools import ci_local_pr_job as job
        from contextlib import redirect_stdout
        import io

        spec=job.request_spec(self.p,self.policy_path,self.root,self.root,
                              expected_base=BASE,recipe_sha256=self.inputs.recipe_sha256,
                              cwd=self.root,expected_inputs=self.inputs)
        attempt=spec["id"]
        path=self.root/(attempt+".json")
        steps=[{"version":v,"step":label,"exit_code":1 if label=="unit" else 0,
                "output_sha256":"a"*64,"tests":1 if label=="unit" else None}
               for v in self.p.recipe.versions for label,_ in demand.verification_steps(self.p.recipe)]
        value={"schema":"local-ci-measurement.v3","guarantee":demand._GUARANTEE,
            "repository":self.p.repository,"repository_id":self.p.repository_id,"pr":self.p.pr,
            "head":HEAD,"base":BASE,"merge_base":BASE,"policy_sha256":self.p.digest,
            "runtime_archives":{a.version:a.sha256 for a in self.p.assets},
            "completed_at":"2026-12-05T11:00:01.500+00:00",
            "local_execution_inputs":dataclasses.asdict(self.inputs),
            "native_ci":False,"can_authorize_merge":False,"trusted_collector":False,
            "measurement":{"tree_sha":TREE,"workflow_blob":self.p.recipe.workflow_blob,
                "native_ci":False,"can_authorize_merge":False,"all_steps_success":False,
                "steps":steps}}
        state={"slot":"once","status":"FAILED","attempts":1,"exit_code":1,
               "started_at":"2026-12-05T11:00:00+00:00","finished_at":"2026-12-05T11:00:01+00:00"}
        def write(path,obj):
            path.write_text(json.dumps(obj))
            path.chmod(0o600)
        write(self.root/"jobs.json",{"schema_version":1,"jobs":[spec]})
        write(self.root/"state.json",{attempt:state})
        write(path,value)
        digest=lambda: hashlib.sha256(path.read_bytes()).hexdigest()
        args=(self.p,self.policy_path,self.root,self.root,self.root,attempt,digest())
        with self.assertRaisesRegex(JobError,"WITNESS_ATTEMPT_NOT_SUCCESSFUL"):
            demand.witnessed_receipt(*args,now=self.now)
        with patch.object(demand,"current_inputs",return_value=(Snapshot(HEAD,BASE),self.inputs)) as measure, patch.object(
                demand.job,"register_request") as reg, patch.object(demand.job,"parse_policy",return_value=self.p):
            result=demand.assess_witnessed_steps(*args,now=self.now)
            self.assertEqual(result["suite"]["action"],"RUN")
            self.assertEqual([s["action"] for s in result["steps"]],
                ["RUN" if s["step"]=="unit" else "REUSE_CANDIDATE" for s in steps])
            self.assertEqual(len({s["guarantee"] for s in result["steps"]}),len(steps))
            self.assertFalse(result["can_skip_verification"])
            self.assertFalse(result["can_authorize_merge"])
            self.assertEqual(result["registration"],"NONE")
            measure.assert_called_once()
            write(self.policy_path,{})
            output=io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(demand.main(["--policy",str(self.policy_path),
                    "--policy-sha256",self.p.digest,"--state-dir",str(self.root),
                    "--work-root",str(self.root),"--receipt-dir",str(self.root),
                    "--observed-attempt",attempt,"--observed-receipt-sha256",digest(),
                    "--step-plan"]),0)
            self.assertEqual(json.loads(output.getvalue())["steps"][0]["action"],"RUN")
            measure.return_value=(Snapshot(HEAD,BASE),replace(self.inputs,tree_sha="a"*40))
            changed=demand.assess_witnessed_steps(*args,now=self.now)
            self.assertEqual(changed["changed_inputs"],["tree_sha"])
            self.assertTrue(all(s["action"]=="RUN" for s in changed["steps"]))
            reg.assert_not_called()

        # A second, independently pinned receipt is usable only for its
        # exact linked failed steps. Keep the original suite failure visible.
        retry=job.RetrySelection(attempt,digest(),tuple((s["version"],s["step"]) for s in steps if s["exit_code"]))
        selected_spec=job.request_spec(self.p,self.policy_path,self.root,self.root,
            expected_base=BASE,recipe_sha256=self.inputs.recipe_sha256,cwd=self.root,
            expected_inputs=self.inputs,retry=retry)
        selected_id=selected_spec["id"]
        selected_path=self.root/(selected_id+".json")
        selected=dict(value,schema="local-ci-selected-measurement.v1",retry=dataclasses.asdict(retry),
            selected_steps_success=True,completed_at="2026-12-05T11:00:03.500+00:00",
            measurement=dict(value["measurement"],steps=[dict(s,exit_code=0) for s in steps if s["exit_code"]]))
        selected_state=dict(state,status="SUCCESS",exit_code=0,
            started_at="2026-12-05T11:00:02+00:00",finished_at="2026-12-05T11:00:03+00:00")
        states={attempt:state,selected_id:selected_state}
        write(self.root/"jobs.json",{"schema_version":1,"jobs":[spec,selected_spec]})
        write(self.root/"state.json",states)
        def selected_digest():
            return hashlib.sha256(selected_path.read_bytes()).hexdigest()
        write(selected_path,selected)
        def composed():
            return demand.assess_witnessed_steps(*args,now=self.now,
                selected_attempt=selected_id,selected_sha256=selected_digest())
        with patch.object(demand,"current_inputs",return_value=(Snapshot(HEAD,BASE),self.inputs)) as measure,patch.object(
                job,"register_request") as reg,patch.object(job,"parse_policy",return_value=self.p):
            combined=composed()
            self.assertTrue(combined["all_required_steps_have_reusable_evidence"])
            self.assertEqual(combined["suite"]["action"],"RUN")
            self.assertEqual(combined["selected_execution"]["outcome"],"success")
            self.assertFalse(combined["can_skip_verification"])
            self.assertFalse(combined["can_authorize_merge"])
            for row in combined["steps"]:
                self.assertEqual(row["action"],"REUSE_CANDIDATE")
                expected=selected_digest() if row["step"]=="unit" else digest()
                self.assertTrue(any(expected in ref for ref in row["evidence_refs"]))
            measure.assert_called_once()
            output=io.StringIO()
            argv=["--policy",str(self.policy_path),"--policy-sha256",self.p.digest,
                  "--state-dir",str(self.root),"--work-root",str(self.root),"--receipt-dir",str(self.root),
                  "--observed-attempt",attempt,"--observed-receipt-sha256",digest(),
                  "--selected-attempt",selected_id,"--selected-receipt-sha256",selected_digest()]
            with redirect_stdout(output):
                self.assertEqual(demand.main(argv+["--step-plan"]),0)
            self.assertTrue(json.loads(output.getvalue())["all_required_steps_have_reusable_evidence"])
            with redirect_stdout(io.StringIO()):
                self.assertEqual(demand.main(argv+["--retry-missing"]),2)
                self.assertEqual(demand.main(argv[:-2]+["--step-plan"]),2)
            measure.return_value=(Snapshot(HEAD,BASE),replace(self.inputs,tree_sha="a"*40))
            changed=composed()
            self.assertFalse(changed["all_required_steps_have_reusable_evidence"])
            self.assertTrue(all(row["action"]=="RUN" for row in changed["steps"]))
            measure.return_value=(Snapshot(HEAD,BASE),self.inputs)
            failed=dict(selected,selected_steps_success=False,measurement=dict(selected["measurement"],
                steps=[dict(s,exit_code=1) for s in selected["measurement"]["steps"]]))
            write(self.root/"state.json",dict(states,**{selected_id:dict(selected_state,status="FAILED",exit_code=1)}))
            write(selected_path,failed)
            combined=composed()
            self.assertFalse(combined["all_required_steps_have_reusable_evidence"])
            self.assertEqual(combined["steps"][0]["action"],"RUN")
            self.assertEqual(combined["selected_execution"]["outcome"],"failure")
            reg.assert_not_called()
        write(self.root/"state.json",states)
        with patch.object(demand,"current_inputs") as measure:
            for bad in (dict(selected,retry=dict(dataclasses.asdict(retry),witness_sha256="0"*64)),
                        dict(selected,selected_steps_success=False),
                        dict(selected,schema="local-ci-measurement.v3"),
                        dict(selected,measurement=dict(selected["measurement"],all_steps_success=True)),
                        dict(selected,measurement=dict(selected["measurement"],steps=[])),
                        dict(selected,local_execution_inputs=dataclasses.asdict(replace(self.inputs,tree_sha="a"*40)))):
                with self.subTest(bad=bad):
                    write(selected_path,bad)
                    with self.assertRaises(JobError):
                        composed()
            write(selected_path,selected)
            with self.assertRaisesRegex(JobError,"WITNESS_DIGEST_MISMATCH"):
                demand.assess_witnessed_steps(*args,now=self.now,
                    selected_attempt=selected_id,selected_sha256="0"*64)
            write(self.root/"jobs.json",{"schema_version":1,"jobs":[spec]})
            with self.assertRaises(JobError):
                composed()
            measure.assert_not_called()
        write(self.root/"state.json",{attempt:state})

        # A generic failure, timeout or incomplete matrix never grants
        # per-step evidence, even when some entries claim success.
        with patch.object(demand,"current_inputs") as measure:
            for status,code in (("FAILED",2),("FAILED",124),("RUNNING",1),("SUCCESS",0)):
                with self.subTest(status=status,code=code):
                    write(self.root/"state.json",{attempt:dict(state,status=status,exit_code=code)})
                    with self.assertRaises(JobError):
                        demand.assess_witnessed_steps(*args,now=self.now)
            write(self.root/"state.json",{attempt:state})
            for rows in (steps[:-1],list(reversed(steps)),[dict(s,exit_code=0) for s in steps]):
                with self.subTest(rows=rows):
                    value["measurement"]["steps"]=rows
                    write(path,value)
                    with self.assertRaisesRegex(JobError,"WITNESS_STEPS_INVALID"):
                        demand.assess_witnessed_steps(*args[:-1],digest(),now=self.now)
            with self.assertRaisesRegex(JobError,"WITNESS_DIGEST_MISMATCH"):
                demand.assess_witnessed_steps(*args,now=self.now)
            measure.assert_not_called()

    def test_native_candidate_observes_exact_pr_parents_and_current_branch(self):
        from tests.test_ci_local_pr_job import pr_data, OLD
        data=pr_data()
        data["base"]["sha"]=BASE
        data["merge_commit_sha"]="e"*40
        candidate={"sha":"e"*40,"tree":{"sha":TREE},"parents":[{"sha":BASE},{"sha":HEAD}]}
        branch={"name":"main","commit":{"sha":BASE}}
        def read(policy,url,headers=None):
            if url.endswith(f"/pulls/{self.p.pr}"):
                return data
            if url.endswith("/branches/main"):
                return branch
            raise AssertionError("unexpected URL")
        with patch.object(demand.job,"_native_get",side_effect=read),patch.object(
            demand.job,"_native_json",return_value=candidate) as git:
            result=demand._read_candidate(self.p,Snapshot(HEAD,BASE))
            self.assertEqual(result["tree_sha"],TREE)
            self.assertEqual(result["kind"],"SYNTHETIC_MERGE")
            self.assertEqual(result["sha"],candidate["sha"])
            git.assert_called_once_with(f"repos/{self.p.repository}/git/commits/"+candidate["sha"])
            for parents in ([{"sha":OLD},{"sha":HEAD}],[{"sha":HEAD},{"sha":BASE}]):
                git.return_value=dict(candidate,parents=parents)
                self.assertEqual(demand._read_candidate(self.p,Snapshot(HEAD,BASE))["status"],"UNKNOWN")
            git.reset_mock()
            data["base"]["sha"]=OLD
            self.assertEqual(demand._read_candidate(self.p,Snapshot(HEAD,BASE))["status"],"STALE")
            git.assert_not_called()
            data["base"]["sha"]=BASE
            data["merge_commit_sha"]=None
            self.assertEqual(demand._read_candidate(self.p,Snapshot(HEAD,BASE))["status"],"UNKNOWN")
            git.assert_not_called()
            branch["commit"]["sha"]=OLD
            with self.assertRaisesRegex(JobError,"CURRENT_CANDIDATE_CHANGED"):
                demand._read_candidate(self.p,Snapshot(HEAD,BASE))

    def test_bound_candidate_requires_full_tree_and_projection(self):
        snap=Snapshot(HEAD,BASE)
        with patch.object(demand,"_read_candidate") as read,patch.object(
            demand.job,"_git") as git,patch.object(demand.job,"project_candidate_tree") as project:
            result=demand._bind_candidate(self.p,snap,self.root,BASE,TREE)
            self.assertEqual(result["tree_sha"],TREE)
            self.assertEqual(result["kind"],"LOCAL_MERGE_TREE")
            self.assertEqual(result["base_sha"],BASE)
            git.assert_not_called()
            projected=replace(self.p,source_roots=(".github","src","tests"))
            git.return_value=(TREE+"\n").encode()
            project.return_value="f"*40
            result=demand._bind_candidate(projected,snap,self.root,BASE,"f"*40)
            self.assertEqual(result["measured_tree"],"f"*40)
            self.assertEqual(result["tree_sha"],TREE)
            with self.assertRaisesRegex(JobError,"CURRENT_CANDIDATE_PROJECTION_MISMATCH"):
                demand._bind_candidate(projected,snap,self.root,BASE,"0"*40)
            read.assert_not_called()

    def test_native_protection_requires_positive_current_unprotected_branch(self):
        import json
        from subprocess import CompletedProcess
        snap=Snapshot(HEAD,BASE)
        row={"name":"main","commit":{"sha":BASE},"protected":False}
        branch=dict(row,protection={"enabled":False,"required_status_checks":
                    {"enforcement_level":"off","contexts":[],"checks":[]}})
        def response(rows,code=0):
            return CompletedProcess([],code,json.dumps({"branches":rows}).encode(),b"")
        with patch.object(demand.job,"_native_get",return_value=branch) as get,patch.object(
                demand.subprocess,"run",return_value=response([row])) as run:
            self.assertEqual(demand._native_protection(self.p,snap),"OBSERVED_NO_PROTECTION")
            self.assertIn(f"repos/{self.p.repository}/branches?protected=false&per_page=100&page=1",
                          run.call_args.args[0])
            self.assertIn("GET",run.call_args.args[0])
            for bad in (dict(branch,protected=True),dict(branch,protected=None),
                        dict(branch,commit={"sha":HEAD}),dict(branch,protection={"enabled":True}),
                        dict(branch,protection={"required_status_checks":{"contexts":["verify"]}}),
                        dict(branch,protection={"required_status_checks":{"enforcement_level":"everyone"}})):
                get.return_value=bad
                run.reset_mock()
                self.assertEqual(demand._native_protection(self.p,snap),"PROTECTED_OR_UNKNOWN")
                run.assert_not_called()
            get.return_value=branch
            for rows,code,expected in (([],0,"UNPROTECTED_MAIN_UNPROVEN"),
                    (None,0,"BRANCH_LIST_UNAVAILABLE"),([row],1,"BRANCH_LIST_UNAVAILABLE"),
                    ([dict(row,protected=True)],0,"BRANCH_LIST_UNAVAILABLE"),
                    ([dict(row,commit={"sha":HEAD})],0,"BRANCH_LIST_STALE"),
                    ([row,row],0,"BRANCH_LIST_AMBIGUOUS"),
                    ([dict(row,name="other")],0,"UNPROTECTED_MAIN_UNPROVEN")):
                run.return_value=response(rows,code)
                self.assertEqual(demand._native_protection(self.p,snap),expected)
            full=[dict(row,name=f"branch-{i}") for i in range(100)]
            run.reset_mock()
            run.side_effect=[response(full),response([row])]
            self.assertEqual(demand._native_protection(self.p,snap),"OBSERVED_NO_PROTECTION")
            self.assertEqual(run.call_count,2)
            self.assertIn(f"repos/{self.p.repository}/branches?protected=false&per_page=100&page=2",
                          run.call_args.args[0])
            run.reset_mock()
            run.side_effect=[response(full)]*10
            self.assertEqual(demand._native_protection(self.p,snap),"UNPROTECTED_MAIN_UNPROVEN")
            self.assertEqual(run.call_count,10)

    def test_native_history_preserves_prior_started_failures_and_rejects_incomplete_reads(self):
        from tests.test_ci_local_pr_job import pr_data
        repo=pr_data()["base"]["repo"]
        run={"id":1,"run_number":1,"run_attempt":2,"head_sha":HEAD,"event":"pull_request",
             "path":".github/workflows/verify.yml","repository":repo,"status":"completed","conclusion":"failure"}
        packet={"total_count":1,"workflow_runs":[run]}
        refused={"id":11,"run_id":1,"run_attempt":1,"head_sha":HEAD,"status":"completed",
                 "conclusion":"failure","runner_id":0,"runner_name":None,"steps":[]}
        latest=dict(refused,id=12,run_attempt=2)
        rows={"total_count":2,"jobs":[refused,latest]}
        def read(policy,suffix):
            return rows if "/jobs?" in suffix else packet
        with patch.object(demand.job,"_native_read",side_effect=read) as api,patch.object(
                demand.job,"native_route_inactive",return_value=True) as guard:
            self.assertEqual(demand._native_history(self.p)[0],"OBSERVED_PRE_START_REFUSAL")
            self.assertIn("filter=all",str(api.call_args_list))
            for bad in (dict(refused,runner_id=7),dict(refused,runner_name="runner"),
                        dict(refused,steps=[{"status":"completed","conclusion":"failure"}]),
                        dict(refused,steps=None)):
                with self.subTest(bad=bad):
                    rows["jobs"][0]=bad
                    self.assertEqual(demand._native_history(self.p),("PRIOR_EXECUTION_UNRESOLVED",None))
            rows["jobs"][0]=refused
            rows["total_count"]=3
            self.assertEqual(demand._native_history(self.p),("HISTORY_UNKNOWN",None))
            rows["total_count"]=1
            rows["jobs"]=[latest]
            self.assertEqual(demand._native_history(self.p),("HISTORY_UNKNOWN",None))
            rows.update(total_count=2,jobs=[refused,latest])
            for malformed in (dict(packet,total_count=2),
                              dict(packet,workflow_runs=[dict(run,run_attempt=101)]),
                              {"total_count":2,"workflow_runs":[run,dict(run,id=2)]},
                              {"total_count":2,"workflow_runs":[run,dict(run,run_number=2)]}):
                with patch.object(demand.job,"_native_read",return_value=malformed):
                    self.assertEqual(demand._native_history(self.p),("HISTORY_UNKNOWN",None))
            for conclusion in ("success","cancelled"):
                with patch.object(demand.job,"_native_read",return_value=dict(packet,
                        workflow_runs=[dict(run,conclusion=conclusion)])):
                    self.assertEqual(demand._native_history(self.p),("ACTIVE_OR_UNKNOWN",None))
            with patch.object(demand.job,"_native_read",side_effect=[packet,rows,dict(packet,total_count=2)]):
                self.assertEqual(demand._native_history(self.p),("HISTORY_CHANGED",None))
            single=dict(packet,workflow_runs=[dict(run,run_attempt=1)])
            with patch.object(demand.job,"_native_read",return_value=single) as single_read:
                self.assertEqual(demand._native_history(self.p)[0],"OBSERVED_PRE_START_REFUSAL")
                self.assertEqual(single_read.call_count,2)
            guard.return_value=False
            self.assertEqual(demand._native_history(self.p),("ACTIVE_OR_UNKNOWN",None))

    def test_operational_preflight_is_read_only_and_holds_unknown_or_missing(self):
        candidate={"kind":"LOCAL_MERGE_TREE","tree_sha":TREE}
        native_candidate={"status":"OBSERVED","kind":"SYNTHETIC_MERGE","sha":"e"*40,"tree_sha":TREE}
        row={"action":"REUSE_CANDIDATE"}
        plan={"steps":[row],"candidate":candidate,"registration":"NONE","native_ci":False,
              "can_skip_verification":False,"can_authorize_merge":False,"requires_source_revalidation":True}
        snap=Snapshot(HEAD,BASE)
        packet={"workflow_runs":[]}
        def planned(*args,**kwargs):
            self.assertTrue(kwargs["bind_candidate"])
            return snap,self.inputs,dict(plan)
        with patch.object(demand.job,"observe_snapshot",return_value=snap),patch.object(
            demand,"_step_plan",side_effect=planned) as measure,patch.object(
            demand,"_native_history",return_value=("OBSERVED_PRE_START_REFUSAL",("fixed",packet))) as native,patch.object(
            demand.job,"_native_read",return_value=packet) as api,patch.object(
            demand,"_native_protection",return_value="OBSERVED_NO_PROTECTION") as protection,patch.object(
            demand,"_read_candidate",return_value=native_candidate) as read,patch.object(
            demand.job,"register_request") as reg:
            result=demand.operational_preflight(*self.args,now=self.now)
            self.assertEqual(result["operational_verification"],"RECIPE_EVIDENCE_CANDIDATE")
            self.assertFalse(result["can_authorize_merge"])
            self.assertFalse(result["can_skip_verification"])
            self.assertTrue(result["requires_operational_admission"])
            self.assertTrue(result["requires_source_revalidation"])
            with patch.object(demand.job,"observe_snapshot") as observe:
                with self.assertRaisesRegex(JobError,"PRIVATE_FIXED_ROUTE_REQUIRED"):
                    demand.operational_preflight(replace(self.p,private=False),*self.args[1:],now=self.now)
                observe.assert_not_called()
            with patch.object(demand.job,"observe_snapshot",return_value=Snapshot(HEAD,"f"*40)):
                self.assertEqual(demand.operational_preflight(*self.args,now=self.now)["operational_reason"],
                                 "CURRENT_CANDIDATE_CHANGED")
            read.return_value={"status":"STALE"}
            result=demand.operational_preflight(*self.args,now=self.now)
            self.assertEqual(result["operational_reason"],"NATIVE_CANDIDATE_FRESHNESS_UNPROVEN")
            self.assertTrue(result["all_required_recipe_steps_have_reusable_evidence"])
            self.assertEqual(result["candidate"]["tree_sha"],TREE)
            read.return_value=dict(native_candidate,tree_sha="f"*40)
            self.assertEqual(demand.operational_preflight(*self.args,now=self.now)["operational_reason"],
                             "CURRENT_CANDIDATE_TREE_MISMATCH")
            read.return_value=native_candidate
            api.return_value={"workflow_runs":[{}]}
            self.assertEqual(demand.operational_preflight(*self.args,now=self.now)["native_route"],"HISTORY_CHANGED")
            api.return_value=packet
            protection.side_effect=["OBSERVED_NO_PROTECTION","PROTECTED_OR_UNKNOWN"]
            self.assertEqual(demand.operational_preflight(*self.args,now=self.now)["operational_verification"],"HOLD")
            protection.side_effect=None
            # The candidate was valid when read, then changed during the
            # final native observations. A successful receipt cannot admit it.
            protection.return_value="OBSERVED_NO_PROTECTION"
            with patch.object(demand.job,"observe_snapshot",side_effect=[snap,Snapshot(HEAD,"f"*40)]):
                changed=demand.operational_preflight(*self.args,now=self.now)
                self.assertEqual(changed["operational_verification"],"HOLD")
                self.assertEqual(changed["operational_reason"],"CURRENT_CANDIDATE_CHANGED")
                self.assertFalse(changed["can_authorize_merge"])
            with patch.object(demand.job,"observe_snapshot",side_effect=[snap,JobError("PR_SCOPE_OR_HEAD_CHANGED")]):
                with self.assertRaisesRegex(JobError,"PR_SCOPE_OR_HEAD_CHANGED"):
                    demand.operational_preflight(*self.args,now=self.now)
            protection.return_value="BRANCH_LIST_UNAVAILABLE"
            measure.reset_mock()
            native.reset_mock()
            self.assertEqual(demand.operational_preflight(*self.args,now=self.now)["operational_verification"],"HOLD")
            measure.assert_not_called()
            native.assert_not_called()
            protection.return_value="OBSERVED_NO_PROTECTION"
            native.return_value=("ACTIVE_OR_UNKNOWN",None)
            self.assertEqual(demand.operational_preflight(*self.args,now=self.now)["operational_reason"],
                             "NATIVE_NON_EXECUTION_UNPROVEN")
            measure.assert_not_called()
            native.return_value=("OBSERVED_PRE_START_REFUSAL",("fixed",packet))
            plan["steps"]=[{"action":"RUN"}]
            read.reset_mock()
            self.assertEqual(demand.operational_preflight(*self.args,now=self.now)["operational_reason"],
                             "REQUIRED_RECIPE_STEPS_UNFULFILLED")
            read.assert_not_called()
            reg.assert_not_called()


    def test_operational_preflight_cli_exit_status_and_no_registration(self):
        from contextlib import redirect_stdout
        from io import StringIO
        argv=["--policy",str(self.policy_path),"--policy-sha256",self.p.digest,
              "--state-dir",str(self.root),"--work-root",str(self.root),"--receipt-dir",str(self.root),
              "--observed-attempt","a"*64,"--observed-receipt-sha256","b"*64,
              "--operational-preflight"]
        with patch.object(demand,"_read",return_value=b"policy"),patch.object(
                demand.job,"parse_policy",return_value=self.p),patch.object(
                demand,"operational_preflight") as preflight,patch.object(
                demand.job,"register_request") as reg:
            for status,expected in (("HOLD",2),("RECIPE_EVIDENCE_CANDIDATE",0)):
                value={"operational_verification":status,"registration":"NONE",
                       "native_ci":False,"can_authorize_merge":False}
                preflight.return_value=value
                out=StringIO()
                with redirect_stdout(out):
                    self.assertEqual(demand.main(argv),expected)
                self.assertEqual(json.loads(out.getvalue()),value)
            preflight.side_effect=JobError("fixture")
            with redirect_stdout(StringIO()):
                self.assertEqual(demand.main(argv),2)
            reg.assert_not_called()

    def test_fixed_checkout_verifies_actual_bytes_not_index_or_status(self):
        import subprocess
        root=self.root/"fixed"
        root.mkdir(mode=0o700)
        def git(*args):
            return subprocess.check_output(["/usr/bin/git","-C",str(root),*args])
        git("init","-q","--template=")
        path=root/"module.py"; path.write_text("x = 1\n")
        (root/".gitignore").write_text("ignored.py\n")
        git("add",".")
        git("-c","user.name=fixture","-c","user.email=fixture@invalid","commit","-qm","fixture")
        pin=git("rev-parse","HEAD").decode().strip()
        record={"cwd":str(root)}
        self.assertEqual(demand._verify_fixed_checkout(record,pin),root)
        # A checkout made under umask 002 may have group-write bits, but
        # external users cannot traverse the canonical owner-only root.
        # Preserve actual modes (part of the measured recipe), not chmod.
        path.chmod(0o664)
        self.assertEqual(demand._verify_fixed_checkout(record,pin),root)
        self.assertEqual(path.stat().st_mode & 0o777,0o664)
        root.chmod(0o770)
        try:
            with self.assertRaises(JobError):
                demand._verify_fixed_checkout(record,pin)
        finally:
            root.chmod(0o700)
        alias=self.root/"alias.py"
        os.link(path,alias)
        try:
            with self.assertRaises(JobError):
                demand._verify_fixed_checkout(record,pin)
        finally:
            alias.unlink()
        with self.assertRaises(JobError):
            demand._verify_fixed_checkout(record,"0"*40)
        git("update-index","--assume-unchanged","module.py")
        path.write_text("x = 2\n")
        with self.assertRaises(JobError):
            demand._verify_fixed_checkout(record,pin)
        path.write_text("x = 1\n")
        (root/"ignored.py").write_text("raise RuntimeError\n")
        with self.assertRaises(JobError):
            demand._verify_fixed_checkout(record,pin)
        (root/"ignored.py").unlink()
        path.unlink()
        path.symlink_to(root/".gitignore")
        with self.assertRaises(JobError):
            demand._verify_fixed_checkout(record,pin)

    def test_fixed_measurement_is_isolated_read_only_and_strict(self):
        from dataclasses import asdict
        from subprocess import CompletedProcess
        pin="e"*40
        snapshot=Snapshot(HEAD,BASE)
        payload={"snapshot":asdict(snapshot),"inputs":asdict(self.inputs)}
        record={"cwd":str(self.root)}
        with patch.object(demand,"_verify_fixed_checkout",return_value=self.root) as verify,patch.object(
                demand.subprocess,"run",return_value=CompletedProcess([],0,json.dumps(payload).encode(),b"")) as run:
            self.assertEqual(demand._measure_fixed_inputs(self.p,self.policy_path,self.root,record,pin),
                             (snapshot,self.inputs))
            self.assertEqual(verify.call_count,2)
            argv=run.call_args.args[0]
            self.assertEqual(argv[:4],["/usr/bin/python3","-I","-B","-c"])
            self.assertIn("demand.current_inputs",argv[4])
            self.assertNotIn("enqueue",argv[4])
            self.assertEqual(run.call_args.kwargs["cwd"],self.root)
            for bad in (dict(payload,extra=True),dict(payload,snapshot={"head":"0"*40,"base":BASE}),
                        dict(payload,inputs=dict(payload["inputs"],recipe_sha256="bad"))):
                run.return_value=CompletedProcess([],0,json.dumps(bad).encode(),b"")
                with self.assertRaises(JobError):
                    demand._measure_fixed_inputs(self.p,self.policy_path,self.root,record,pin)
            run.return_value=CompletedProcess([],2,b"{}",b"private error")
            with self.assertRaises(JobError):
                demand._measure_fixed_inputs(self.p,self.policy_path,self.root,record,pin)
            verify.side_effect=JobError("FIXED_RECIPE_SOURCE_MISMATCH")
            run.reset_mock()
            with self.assertRaises(JobError):
                demand._measure_fixed_inputs(self.p,self.policy_path,self.root,record,pin)
            run.assert_not_called()

    def test_fixed_preflight_uses_current_comparator_and_never_registers(self):
        p=policy(schema="local-python-pr-job.v3",cli_module=None)
        receipt=replace(self.receipt,guarantee=demand.job.guarantee(p))
        args=(p,*self.args[1:])
        pin="e"*40
        snap=Snapshot(HEAD,BASE)
        record={"cwd":str(self.root)}
        steps=((p.recipe.versions[0],"unit",0),)
        with patch.object(demand,"_witnessed_measurement",return_value=(receipt,steps,record)) as witness,patch.object(
                demand,"_measure_fixed_inputs",return_value=(snap,self.inputs)) as fixed,patch.object(
                demand,"current_inputs") as current,patch.object(demand.job,"register_request") as reg,patch.object(
                demand.job,"observe_snapshot",return_value=snap),patch.object(
                demand,"_native_protection",return_value="OBSERVED_NO_PROTECTION"),patch.object(
                demand,"_native_history",return_value=("OBSERVED_PRE_START_REFUSAL",("fixed",{}))),patch.object(
                demand.job,"_native_read",return_value={}),patch.object(
                demand,"_read_candidate",return_value={"status":"OBSERVED","tree_sha":TREE}):
            result=demand.operational_preflight(*args,now=self.now,approved_recipe_commit=pin)
            self.assertEqual(result["operational_verification"],"RECIPE_EVIDENCE_CANDIDATE")
            self.assertEqual(result["approved_recipe_commit"],pin)
            self.assertEqual(result["changed_inputs"],[])
            self.assertFalse(result["can_authorize_merge"])
            self.assertTrue(witness.call_args.kwargs["include_record"])
            fixed.assert_called_once_with(p,self.policy_path,self.root,record,pin)
            fixed.return_value=(snap,replace(self.inputs,environment_sha256="0"*64))
            changed=demand.operational_preflight(*args,now=self.now,approved_recipe_commit=pin)
            self.assertEqual(changed["operational_reason"],"REQUIRED_RECIPE_STEPS_UNFULFILLED")
            self.assertEqual(changed["changed_inputs"],["environment_sha256"])
            fixed.return_value=(Snapshot(HEAD,"0"*40),self.inputs)
            stale=demand.operational_preflight(*args,now=self.now,approved_recipe_commit=pin)
            self.assertEqual(stale["operational_reason"],"CURRENT_CANDIDATE_CHANGED")
            for bad in ({"approved_recipe_commit":"main"},{"approved_recipe_commit":pin,"selected_attempt":"a"*64}):
                with self.assertRaises(JobError):
                    demand.operational_preflight(*args,now=self.now,**bad)
            with self.assertRaises(JobError):
                demand.operational_preflight(*self.args,now=self.now,approved_recipe_commit=pin)
            current.assert_not_called()
            reg.assert_not_called()

    def test_fixed_pin_cli_is_preflight_only(self):
        from contextlib import redirect_stdout
        from io import StringIO
        argv=["--policy",str(self.policy_path),"--policy-sha256",self.p.digest,
              "--state-dir",str(self.root),"--work-root",str(self.root),"--receipt-dir",str(self.root),
              "--observed-attempt","a"*64,"--observed-receipt-sha256","b"*64,
              "--approved-recipe-commit","e"*40]
        with patch.object(demand,"_read",return_value=b"policy"),patch.object(
                demand.job,"parse_policy",return_value=self.p),patch.object(
                demand,"assess_and_register") as assess,patch.object(
                demand,"operational_preflight",return_value={"operational_verification":"RECIPE_EVIDENCE_CANDIDATE"}) as preflight:
            for mode in ([],["--enqueue-if-needed"],["--retry-missing"],["--step-plan"]):
                with redirect_stdout(StringIO()):
                    self.assertEqual(demand.main(argv+mode),2)
            assess.assert_not_called()
            preflight.assert_not_called()
            with redirect_stdout(StringIO()):
                self.assertEqual(demand.main(argv+["--operational-preflight"]),0)
            self.assertEqual(preflight.call_args.kwargs["approved_recipe_commit"],"e"*40)

    def test_cli_lock_contention_is_actionable_without_leaking_other_errors(self):
        from contextlib import redirect_stdout
        from io import StringIO
        argv=["--policy",str(self.policy_path),"--policy-sha256",self.p.digest,
              "--state-dir",str(self.root),"--work-root",str(self.root),"--receipt-dir",str(self.root),
              "--observed-attempt","a"*64,"--observed-receipt-sha256","b"*64]
        fallback="LOCAL_EVIDENCE_OR_CURRENT_INPUT_UNPROVEN"
        cases=((JobError("AUTORUNNER_BUSY"),"AUTORUNNER_BUSY"),
               (JobError("private detail"),fallback),
               (JobError("AUTORUNNER_BUSY","private detail"),fallback),
               (ValueError("AUTORUNNER_BUSY"),fallback),
               (OSError("private detail"),fallback))
        with patch.object(demand,"_read",return_value=b"policy"),patch.object(
                demand.job,"parse_policy",return_value=self.p),patch.object(
                demand,"assess_and_register") as assess,patch.object(
                demand,"operational_preflight") as preflight:
            for mode,call in (("--enqueue-if-needed",assess),("--operational-preflight",preflight)):
                for error,reason in cases:
                    with self.subTest(mode=mode,reason=reason,error=type(error).__name__):
                        call.side_effect=error
                        out=StringIO()
                        with redirect_stdout(out):
                            self.assertEqual(demand.main(argv+[mode]),2)
                        self.assertEqual(json.loads(out.getvalue()),{"action":"HOLD","reason":reason,
                            "registration":"NONE","native_ci":False,"can_authorize_merge":False})
                        self.assertNotIn("private detail",out.getvalue())

    def test_retry_missing_uses_existing_registration_and_only_missing_steps(self):
        from tools import ci_local_pr_job as job
        result={"suite":{"action":"RUN"},"steps":[
            {"version":"3.11.18","step":"unit","action":"RUN"},
            {"version":"3.11.18","step":"compile","action":"REUSE_CANDIDATE"},
            {"version":"3.11.18","step":"cli","action":"REUSE_CANDIDATE"}],
            "changed_inputs":[],"registration":"NONE","can_authorize_merge":False}
        with patch.object(demand,"_step_plan",return_value=(Snapshot(HEAD,BASE),self.inputs,result)) as plan,patch.object(
            job,"native_route_inactive",return_value=True) as native,patch.object(
            job,"register_request",return_value="REQUEST_REGISTERED") as reg,patch.object(
            demand,"wake_registered_once",return_value="COMPLETED_SUCCESS") as wake:
            value=demand.retry_missing_steps(*self.args,now=self.now)
            retry=reg.call_args.kwargs["retry"]
            self.assertEqual(retry,job.RetrySelection("a"*64,"b"*64,(("3.11.18","unit"),)))
            self.assertEqual(reg.call_args.kwargs["expected_inputs"],self.inputs)
            self.assertEqual(value["selected_attempt"],wake.call_args.args[1]["id"])
            self.assertEqual(value["suite"]["action"],"RUN")
            self.assertFalse(value["can_authorize_merge"])
            reg.reset_mock()
            wake.reset_mock()
            native.return_value=False
            self.assertEqual(demand.retry_missing_steps(*self.args,now=self.now)["registration_reason"],
                             "NATIVE_ROUTE_ACTIVE_OR_UNKNOWN")
            reg.assert_not_called()
            native.return_value=True
            plan.return_value=(Snapshot(HEAD,BASE),self.inputs,dict(result,changed_inputs=["tree_sha"]))
            self.assertEqual(demand.retry_missing_steps(*self.args,now=self.now)["registration_reason"],
                             "PARTIAL_EQUIVALENT_WITNESS_REQUIRED")
            reg.assert_not_called()
            wake.assert_not_called()
            for actions,expected in (
                (("REUSE_CANDIDATE",)*3,"NONE"),
                (("RUN",)*3,"HOLD"),
                (("RUN","WAIT","REUSE_CANDIDATE"),"HOLD"),
            ):
                plan.return_value=(Snapshot(HEAD,BASE),self.inputs,dict(result,changed_inputs=[],
                    steps=[dict(row,action=action) for row,action in zip(result["steps"],actions)]))
                self.assertEqual(demand.retry_missing_steps(*self.args,now=self.now)["registration"],expected)
                reg.assert_not_called()
                wake.assert_not_called()

    def test_native_route_recovered_started_or_incomplete_holds(self):
        from tests.test_ci_local_pr_job import OWNER
        repo={"id":self.p.repository_id,"full_name":self.p.repository,"private":True,"owner":OWNER}
        run={"id":11,"run_number":1,"run_attempt":1,"head_sha":HEAD,"event":"pull_request",
             "path":".github/workflows/verify.yml","repository":repo,"status":"completed","conclusion":"failure"}
        packet={"total_count":1,"workflow_runs":[run]}
        row={"id":22,"run_id":11,"head_sha":HEAD,"run_attempt":1,"status":"completed",
             "conclusion":"failure","runner_id":None,"runner_name":"","steps":[]}
        jobs={"total_count":1,"jobs":[row]}
        with patch.object(demand.job,"_native_read",side_effect=[packet,jobs,packet]):
            self.assertTrue(demand.job.native_route_inactive(self.p))
        for altered in (dict(packet,total_count=2),
                        dict(packet,workflow_runs=[dict(run,status="in_progress")]),
                        dict(packet,workflow_runs=[dict(run,conclusion="success")])):
            with patch.object(demand.job,"_native_read",return_value=altered):
                self.assertFalse(demand.job.native_route_inactive(self.p))
        with patch.object(demand.job,"_native_read",side_effect=[packet,dict(jobs,jobs=[dict(row,runner_id=1,steps=[{}])])]):
            self.assertFalse(demand.job.native_route_inactive(self.p))
        with patch.object(demand.job,"_native_read",side_effect=[packet,jobs,dict(packet,total_count=2)]):
            self.assertFalse(demand.job.native_route_inactive(self.p))

    def test_projected_current_read_revalidates_actual_new_tree_not_base_sha(self):
        from tools.ci_local_pr_job import RuntimeAsset
        p=policy(schema="local-python-pr-job.v2",source_roots=[".github","src","tests"])
        asset=self.root/"python.tar.gz";asset.write_bytes(b"runtime");asset.chmod(0o600)
        p=replace(p,assets=(RuntimeAsset(p.assets[0].version,asset,hashlib.sha256(b"runtime").hexdigest()),))
        newer=Snapshot(HEAD,"d"*40)
        with patch.object(demand.job,"observe_snapshot",side_effect=[Snapshot(HEAD,BASE),newer,newer]),patch.object(
            demand.job,"_merge_base",return_value=BASE),patch.object(demand.job,"_materialize",
            return_value=(self.root,self.root,TREE)) as materialize,patch.object(
            demand,"verify_materialized_tree"),patch.object(demand,"snapshot_host_profile",return_value=self.root),patch.object(
            demand.job,"_local_input_measurement",return_value=self.inputs):
            snapshot,inputs=demand.current_inputs(p,self.root)
            self.assertEqual((snapshot,inputs),(newer,self.inputs))
            self.assertEqual(materialize.call_count,2)
        with patch.object(demand.job,"observe_snapshot",side_effect=[Snapshot(HEAD,BASE),newer]),patch.object(
            demand.job,"_merge_base",return_value=BASE),patch.object(demand.job,"_materialize",
            side_effect=[(self.root,self.root,TREE),(self.root,self.root,"a"*40)]),patch.object(
            demand,"verify_materialized_tree"),patch.object(demand,"snapshot_host_profile",return_value=self.root),patch.object(
            demand.job,"_local_input_measurement",return_value=self.inputs):
            with self.assertRaisesRegex(JobError,"REQUEST_CANDIDATE_CHANGED"):
                demand.current_inputs(p,self.root)

    def test_immediate_once_targets_registered_job_and_does_not_replay(self):
        import sys
        ident="sample"
        spec={"id":ident,"enabled":True,"schedule":{"type":"once"},
              "argv":[sys.executable,"-c","from pathlib import Path; p=Path('effect'); p.write_text(p.read_text()+'x' if p.exists() else 'x')"],
              "cwd":str(self.root),"timeout_minutes":1}
        registry=self.root/"jobs.json"
        registry.write_text(json.dumps({"schema_version":1,"jobs":[spec,dict(spec,id="other")]}))
        registry.chmod(0o600)
        lock=demand.local_autorunner.acquire(self.root/"runner.lock")
        try:
            self.assertEqual(demand.wake_registered_once(self.root,spec),"PENDING_OR_BUSY")
            self.assertFalse((self.root/"effect").exists())
        finally:
            lock.close()
        from contextlib import redirect_stdout
        import io
        output=io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(demand.wake_registered_once(self.root,spec),"COMPLETED_SUCCESS")
            self.assertEqual(demand.wake_registered_once(self.root,spec),"COMPLETED_SUCCESS")
        self.assertEqual(output.getvalue(),"")
        self.assertEqual((self.root/"effect").read_text(),"x")
        self.assertNotIn("other",json.loads((self.root/"state.json").read_text()))
        with self.assertRaisesRegex(JobError,"REGISTRY_MISMATCH"):
            demand.wake_registered_once(self.root,dict(spec,argv=[sys.executable,"-V"]))
        with self.assertRaisesRegex(JobError,"NOT_ONCE"):
            demand.wake_registered_once(self.root,dict(spec,schedule={"type":"interval","minutes":5}))

    def test_immediate_state_classification_never_promotes_incomplete_execution(self):
        import sys
        spec={"id":"sample","enabled":True,"schedule":{"type":"once"},
              "argv":[sys.executable,"-V"],"cwd":str(self.root),"timeout_minutes":1}
        registry=self.root/"jobs.json"
        registry.write_text(json.dumps({"schema_version":1,"jobs":[spec]}))
        registry.chmod(0o600)
        path=self.root/"state.json"
        base={"slot":"once","attempts":1,"status":"SUCCESS","exit_code":0}
        cases=[
            (dict(base,status="FAILED",exit_code=7),"COMPLETED_FAILURE"),
            (dict(base,status="RUNNING",exit_code=None),"RESERVED_OR_RUNNING"),
            (dict(base,exit_code=7),"RESERVED_OR_RUNNING"),
            (dict(base,exit_code=False),"RESERVED_OR_RUNNING"),
            (dict(base,slot="wrong"),"RESERVATION_UNKNOWN"),
            (dict(base,attempts=2),"RESERVATION_UNKNOWN"),
            (dict(base,attempts=True),"RESERVATION_UNKNOWN"),
            ("wrong","RESERVATION_UNKNOWN"),
        ]
        with patch.object(demand.local_autorunner,"dispatch") as dispatch:
            for state,expected in cases:
                with self.subTest(state=state):
                    path.write_text(json.dumps({"sample":state}))
                    path.chmod(0o600)
                    self.assertEqual(demand.wake_registered_once(self.root,spec),expected)
            self.assertEqual(dispatch.call_count,len(cases))

    def test_immediate_registration_status_and_wake_failure_are_distinct(self):
        changed=replace(self.inputs,tree_sha="a"*40)
        with patch.object(demand,"witnessed_receipt",return_value=self.receipt), patch.object(
            demand,"current_inputs",return_value=(Snapshot(HEAD,BASE),changed)), patch.object(
            demand.job,"native_route_inactive",return_value=True), patch.object(
            demand.job,"register_request") as reg, patch.object(demand,"wake_registered_once") as wake:
            result=demand.assess_and_register(*self.args,now=self.now)
            self.assertEqual(result["immediate_execution"],"NOT_REQUESTED")
            reg.assert_not_called()
            for status in ("HOLD","REQUEST_REJECTED"):
                reg.return_value=status
                result=demand.assess_and_register(*self.args,enqueue=True,now=self.now)
                self.assertEqual(result["registration"],status)
                self.assertEqual(result["immediate_execution"],"NOT_REQUESTED")
            wake.assert_not_called()
            reg.return_value="ALREADY_REGISTERED"
            wake.return_value="PENDING_OR_BUSY"
            result=demand.assess_and_register(*self.args,enqueue=True,now=self.now)
            self.assertEqual(result["registration"],"ALREADY_REGISTERED")
            self.assertEqual(result["immediate_execution"],"PENDING_OR_BUSY")
            wake.assert_called_once()
            reg.return_value="REQUEST_REGISTERED"
            wake.side_effect=JobError("fixture")
            result=demand.assess_and_register(*self.args,enqueue=True,now=self.now)
            self.assertEqual(result["registration"],"REQUEST_REGISTERED")
            self.assertEqual(result["immediate_execution"],"WAKE_UNAVAILABLE")
            self.assertFalse(result["native_ci"])
            self.assertFalse(result["can_authorize_merge"])
