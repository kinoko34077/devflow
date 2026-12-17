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
        write(self.root/"state.json",{ident:{"slot":"once","status":"SUCCESS","attempts":1,
            "exit_code":0,"started_at":"2026-12-05T11:00:00+00:00","finished_at":"2026-12-05T11:00:01+00:00"}})
        write(path,value)
        sha=hashlib.sha256(path.read_bytes()).hexdigest()
        args=(p,self.policy_path,self.root,self.root,self.root,ident,sha)
        self.assertEqual(demand.witnessed_receipt(*args,now=self.now).inputs,self.inputs)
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
