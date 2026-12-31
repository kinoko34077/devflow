"""Reference local recipe policy, bounded execution result and once evidence."""
from contextlib import contextmanager
from dataclasses import asdict, replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools import ci_local_reference_job as job, ci_local_reference_runtime as runtime
from tools import ci_local_pr_job as local
from tools.ci_github_evidence import ExecutionInputs
from tests.test_ci_local_reference_push import fixture


def policy(root):
    scope,_,data=fixture()
    obj={"schema":"local-reference-job.v1","scope":data,
         "python":{"version":"3.12.16","archive":str(root/"python.tar.gz"),"sha256":"a"*64},
         "powershell":{"version":"7.6.10","archive":str(root/"pwsh.tar.gz"),"sha256":"b"*64}}
    raw=runtime._json(obj)
    return runtime.parse_policy(raw,hashlib.sha256(raw).hexdigest()),obj


def result_fixture():
    meta={"repository":"kinoko34077/kinotch-repository-base","repository_id":1380962239,
          "channel":"stable-v1","policy_revision":"e"*64,"commit":"c"*40,"mode":"CURRENT"}
    data=dict(meta,reused=False,exit_code=0,
              steps=[{"command":name,"commit":meta["commit"],"mode":"CURRENT","exit_code":0,
                      "output":["fixture"]} for name in ("doctor","setup","verify")])
    return meta,data


class ReferenceRuntimeTests(unittest.TestCase):
    def test_result_requires_exact_complete_zero_steps(self):
        meta,data=result_fixture()
        good=runtime.summarize_result(runtime._json(data),0,meta)
        self.assertTrue(good["all_steps_success"])
        self.assertEqual([x["step"] for x in good["steps"]],["doctor","setup","verify"])
        self.assertNotIn("fixture",json.dumps(good))
        for changes in ({"steps":data["steps"][:2]},{"reused":True},{"commit":"d"*40},
                        {"steps":[dict(data["steps"][0],exit_code=False),*data["steps"][1:]]},
                        {"steps":[dict(data["steps"][0],output="bad"),*data["steps"][1:]]}):
            with self.subTest(changes=changes):
                self.assertFalse(runtime.summarize_result(runtime._json(dict(data,**changes)),0,meta)["all_steps_success"])
        failed=dict(data,steps=[dict(data["steps"][0],exit_code=7)],exit_code=7)
        summary=runtime.summarize_result(runtime._json(failed),7,meta)
        self.assertFalse(summary["all_steps_success"])
        self.assertEqual(summary["steps"][0]["exit_code"],7)

    def test_policy_rejects_runtime_or_scope_drift(self):
        with tempfile.TemporaryDirectory() as n:
            root=Path(n).resolve();p,obj=policy(root)
            self.assertEqual(p.powershell.version,"7.6.10")
            for change in ({"powershell":dict(obj["powershell"],version="latest")},
                           {"python":dict(obj["python"],archive="relative.tar.gz")},
                           {"scope":dict(obj["scope"],pr=1)},{"command":"free-form"}):
                raw=runtime._json(dict(obj,**change))
                with self.subTest(change=change),self.assertRaises(local.JobError):
                    runtime.parse_policy(raw,hashlib.sha256(raw).hexdigest())

    @unittest.skipUnless(os.name=="posix" and Path("/usr/bin/git").is_file(),"Linux Git")
    def test_public_raw_tree_ignores_checkout_eol_filters(self):
        from tools import ci_local_package as pkg
        with tempfile.TemporaryDirectory() as n:
            root=Path(n).resolve();repo=root/"repo";repo.mkdir()
            pkg._git(repo,"init","-q","--template=")
            (repo/".gitattributes").write_bytes(b"*.ps1 text eol=crlf\n")
            (repo/"script.ps1").write_bytes(b"Write-Output 1\n")
            (repo/".github/workflows").mkdir(parents=True)
            (repo/".github/workflows/verify.yml").write_bytes(b"name: verify\n")
            pkg._git(repo,"add",".")
            pkg._git(repo,"-c","user.name=Fixture","-c","user.email=fixture@example.invalid",
                     "commit","-q","-m","fixture")
            commit=local._object_sha(pkg._git(repo,"rev-parse","HEAD"))
            tree=local._object_sha(pkg._git(repo,"rev-parse","HEAD^{tree}"))
            dest=root/"raw"
            runtime._public_tree(repo,commit,tree,dest)
            self.assertEqual((dest/"script.ps1").read_bytes(),b"Write-Output 1\n")
            self.assertEqual((dest/"script.ps1").stat().st_mode&0o777,0o400)

    def test_icu_selection_requires_complete_soname_set(self):
        with tempfile.TemporaryDirectory() as n:
            lib=Path(n)
            for prefix in ("libicuuc","libicui18n","libicudata"):
                (lib/(prefix+".so.74")).write_bytes(b"fixture")
            (lib/"libicuuc.so.78").write_bytes(b"incomplete")
            self.assertEqual(runtime._icu_libraries(lib),
                             ("libicuuc.so.74","libicui18n.so.74","libicudata.so.74"))
            (lib/"libicudata.so.74").unlink()
            with self.assertRaisesRegex(local.JobError,"REFERENCE_HOST_ICU_UNAVAILABLE"):
                runtime._icu_libraries(lib)

    def test_sandbox_reuses_isolation_with_fixed_readonly_mounts(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as n:
            root=Path(n).resolve();stable=root/"stable";stable.mkdir();(stable/".kinotch").mkdir()
            prepared=SimpleNamespace(candidate=root/"candidate",host_root=root/"host",etc=root/"etc",
                host=root/"base",mapper=SimpleNamespace(root=root/"mapper"),driver=root/"driver",stable=stable)
            argv=runtime.sandbox(prepared,root/"python",root/"pwsh")
            self.assertIn("--unshare-all",argv);self.assertIn("--clearenv",argv)
            self.assertNotIn("--as=1073741824:1073741824",argv)
            self.assertNotIn("--bind",argv)
            for dest in ("/candidate","/runtime","/pwsh","/base-source","/devflow-source","/snapshot/.kinotch"):
                self.assertIn(dest,[argv[i+2] for i,a in enumerate(argv) if a=="--ro-bind"])
            self.assertEqual(argv[-5:],["/pwsh/pwsh","-NoProfile","-NonInteractive","-File","/driver/verify.ps1"])


@unittest.skipUnless(os.name=="posix" and Path("/usr/bin/systemd-run").is_file(),"Linux host")
class ReferenceRegistrationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name).resolve()
        self.p,_=policy(self.root)
        self.path=self.root/"policy.json"
        self.inputs=ExecutionInputs(self.p.scope.tree_sha,*("f"*64,)*4)
        self.args=(self.p,self.path,self.root,self.root,self.root)
        self.now=datetime(2026,12,6,12,tzinfo=timezone.utc)
        self.write("jobs.json",{"schema_version":1,"jobs":[]})

    def write(self,name,value):
        path=self.root/name
        path.write_text(json.dumps(value));path.chmod(0o600)
        return path

    def test_same_exact_once_registration_and_identity_drift(self):
        with patch.object(push_module(),"observe_prestart",return_value=self.p.scope), \
                patch.object(local.os,"geteuid",return_value=1000):
            first,spec=job.register_request(*self.args,self.inputs)
            again,same=job.register_request(*self.args,self.inputs)
        self.assertEqual((first,again),("REQUEST_REGISTERED","ALREADY_REGISTERED"))
        self.assertEqual(spec,same)
        self.assertEqual(len(json.loads((self.root/"jobs.json").read_text())["jobs"]),1)
        self.assertEqual(spec["schedule"],{"type":"once"})
        self.assertIn("tools.ci_local_reference_job",spec["argv"])
        self.assertNotEqual(job.request_id(self.p,self.inputs),job.request_id(self.p,replace(self.inputs,dependencies_sha256="a"*64)))

    def test_witness_requires_reservation_digest_and_steps(self):
        with patch.object(push_module(),"observe_prestart",return_value=self.p.scope), \
                patch.object(local.os,"geteuid",return_value=1000):
            _,spec=job.register_request(*self.args,self.inputs)
        registry = json.loads((self.root/"jobs.json").read_text())
        registry["jobs"].append(dict(spec, id="old-completed", cwd=str(self.root/"removed")))
        self.write("jobs.json", registry)
        with self.assertRaises(ValueError):
            job.local_autorunner.jobs_from(self.root/"jobs.json")
        ident=spec["id"]
        self.write("state.json",{ident:{"slot":"once","status":"SUCCESS","attempts":1,"exit_code":0,
                   "started_at":"2026-12-06T11:00:00+00:00","finished_at":"2026-12-06T11:00:01+00:00"}})
        meta,data=result_fixture()
        measurement=runtime.summarize_result(runtime._json(data),0,meta)
        value={"schema":"local-reference-measurement.v1","guarantee":runtime.GUARANTEE,
               "scope":asdict(self.p.scope),"policy_sha256":self.p.digest,
               "local_execution_inputs":asdict(self.inputs),"measurement":measurement,
               "completed_at":"2026-12-06T11:00:01+00:00","native_ci":False,
               "can_authorize_merge":False,"trusted_collector":False}
        receipt=self.write(ident+".json",value)
        sha=hashlib.sha256(receipt.read_bytes()).hexdigest()
        observation=job.witnessed_observation(*self.args,ident,sha,now=self.now)
        self.assertEqual(observation.requirement,job._requirement(self.p,self.inputs))
        target = registry["jobs"][0]
        original_cwd = target["cwd"]
        target["cwd"] = str(self.root/"missing-target")
        self.write("jobs.json", registry)
        with self.assertRaises(ValueError):
            job.witnessed_observation(*self.args,ident,sha,now=self.now)
        target["cwd"] = original_cwd
        self.write("jobs.json", registry)
        with self.assertRaisesRegex(local.JobError,"WITNESS_DIGEST_MISMATCH"):
            job.witnessed_observation(*self.args,ident,"0"*64,now=self.now)
        value["measurement"]["steps"][2]["exit_code"]=1
        self.write(ident+".json",value)
        with self.assertRaisesRegex(local.JobError,"WITNESS_STEPS_INVALID"):
            job.witnessed_observation(*self.args,ident,hashlib.sha256(receipt.read_bytes()).hexdigest(),now=self.now)

    def test_first_admitted_request_immediate_and_reuse_no_registration(self):
        @contextmanager
        def prepared(*args):
            yield None,self.inputs
        spec=job.request_spec(self.p,self.path,self.root,self.root,self.inputs,cwd=self.root)
        with patch.object(runtime,"prepared_reference",prepared), \
                patch.object(job,"register_request",return_value=("REQUEST_REGISTERED",spec)) as reg, \
                patch.object(job.demand,"wake_registered_once",return_value="COMPLETED_SUCCESS") as wake:
            result=job.assess_and_register(*self.args,now=self.now)
            self.assertEqual(result["registration"],"NONE");reg.assert_not_called()
            result=job.assess_and_register(*self.args,enqueue=True,now=self.now)
            self.assertEqual(result["immediate_execution"],"COMPLETED_SUCCESS")
            wake.assert_called_once_with(self.root,spec)
            observation=job.Observation(job._requirement(self.p,self.inputs),"success","independent-fixture",None)
            with patch.object(job,"witnessed_observation",return_value=observation):
                result=job.assess_and_register(*self.args,enqueue=True,attempt="a"*64,observed_sha256="b"*64,now=self.now)
            self.assertEqual(result["action"],"REUSE_CANDIDATE");self.assertEqual(result["registration"],"NONE")
            self.assertEqual(reg.call_count,1)


    def test_reservation_conflict_and_orphan_are_not_requeued(self):
        ident=job.request_id(self.p,self.inputs)
        with patch.object(push_module(),"observe_prestart",return_value=self.p.scope), \
                patch.object(local.os,"geteuid",return_value=1000):
            for name,value in (("state.json",{ident:{"slot":"once"}}),(ident+".json",{})):
                path=self.write(name,value)
                with self.assertRaisesRegex(local.JobError,"REFERENCE_REQUEST_ALREADY_RESERVED"):
                    job.register_request(*self.args,self.inputs)
                self.assertEqual(json.loads((self.root/"jobs.json").read_text())["jobs"],[])
                path.unlink()
            _,spec=job.register_request(*self.args,self.inputs)
            self.write("jobs.json",{"schema_version":1,"jobs":[dict(spec,timeout_minutes=4)]})
            before=(self.root/"jobs.json").read_bytes()
            with self.assertRaisesRegex(local.JobError,"REFERENCE_REQUEST_REGISTRY_CONFLICT"):
                job.register_request(*self.args,self.inputs)
            self.assertEqual((self.root/"jobs.json").read_bytes(),before)

    def test_run_job_refuses_existing_receipt_and_identity_drift(self):
        @contextmanager
        def prepared(*args):
            yield None,self.inputs
        ident=job.request_id(self.p,self.inputs)
        receipt=self.root/(ident+".json")
        digest=local.input_identity(self.inputs)
        with patch.object(runtime,"prepared_reference",prepared), \
                patch.object(runtime,"execute") as execute:
            receipt.write_text("existing")
            with self.assertRaisesRegex(local.JobError,"RECEIPT_ALREADY_EXISTS"):
                job.run_job(self.p,self.root,receipt,digest)
            self.assertEqual(receipt.read_text(),"existing")
            receipt.unlink()
            with self.assertRaisesRegex(local.JobError,"REFERENCE_REQUEST_INPUTS_CHANGED"):
                job.run_job(self.p,self.root,receipt,"0"*64)
            with self.assertRaisesRegex(local.JobError,"REFERENCE_REQUEST_RECEIPT_MISMATCH"):
                job.run_job(self.p,self.root,self.root/("a"*64+".json"),digest)
            execute.assert_not_called()
            self.assertFalse(receipt.exists())

    def test_witness_rejects_invalid_evidence_even_with_matching_digest(self):
        from copy import deepcopy
        with patch.object(push_module(),"observe_prestart",return_value=self.p.scope), \
                patch.object(local.os,"geteuid",return_value=1000):
            _,spec=job.register_request(*self.args,self.inputs)
        ident=spec["id"]
        state={"slot":"once","status":"SUCCESS","attempts":1,"exit_code":0,
               "started_at":"2026-12-06T11:00:00+00:00","finished_at":"2026-12-06T11:00:01+00:00"}
        meta,data=result_fixture()
        original={"schema":"local-reference-measurement.v1","guarantee":runtime.GUARANTEE,
                  "scope":asdict(self.p.scope),"policy_sha256":self.p.digest,
                  "local_execution_inputs":asdict(self.inputs),
                  "measurement":runtime.summarize_result(runtime._json(data),0,meta),
                  "completed_at":"2026-12-06T11:00:01+00:00",
                  "native_ci":False,"can_authorize_merge":False,"trusted_collector":False}
        self.write("state.json",{ident:state})
        for field in ("native_ci","can_authorize_merge","trusted_collector"):
            changed=dict(original,**{field:True})
            receipt=self.write(ident+".json",changed)
            with self.subTest(field=field),self.assertRaisesRegex(local.JobError,"WITNESS_SCOPE_MISMATCH"):
                job.witnessed_observation(*self.args,ident,hashlib.sha256(receipt.read_bytes()).hexdigest(),now=self.now)
        changes=(
            ("local_execution_inputs","tree_sha","a"*40,"WITNESS_RESERVATION_MISMATCH"),
            ("local_execution_inputs","recipe_sha256","a"*64,"WITNESS_RESERVATION_MISMATCH"),
            ("measurement","all_steps_success",False,"WITNESS_MEASUREMENT_INVALID"),
            ("measurement","exit_code",1,"WITNESS_MEASUREMENT_INVALID"),
            ("measurement","output_sha256","bad","WITNESS_MEASUREMENT_INVALID"),
        )
        for group,field,value,error in changes:
            changed=deepcopy(original)
            changed[group][field]=value
            receipt=self.write(ident+".json",changed)
            with self.subTest(field=field),self.assertRaisesRegex(local.JobError,error):
                job.witnessed_observation(*self.args,ident,hashlib.sha256(receipt.read_bytes()).hexdigest(),now=self.now)
        changed=deepcopy(original)
        changed["measurement"]["steps"][0]["step"]="verify"
        receipt=self.write(ident+".json",changed)
        with self.assertRaisesRegex(local.JobError,"WITNESS_STEPS_INVALID"):
            job.witnessed_observation(*self.args,ident,hashlib.sha256(receipt.read_bytes()).hexdigest(),now=self.now)
        receipt=self.write(ident+".json",dict(original,completed_at="2026-12-06T10:59:59+00:00"))
        with self.assertRaisesRegex(local.JobError,"WITNESS_TIME_INVALID"):
            job.witnessed_observation(*self.args,ident,hashlib.sha256(receipt.read_bytes()).hexdigest(),now=self.now)
        receipt=self.write(ident+".json",original)
        for change in ({"status":"FAILED"},{"attempts":2},{"exit_code":1},{"slot":"other"}):
            self.write("state.json",{ident:dict(state,**change)})
            with self.subTest(change=change),self.assertRaisesRegex(local.JobError,"WITNESS_ATTEMPT_NOT_SUCCESSFUL"):
                job.witnessed_observation(*self.args,ident,hashlib.sha256(receipt.read_bytes()).hexdigest(),now=self.now)


def push_module():
    return runtime.push


class ReferenceBoundaryRegressionTests(unittest.TestCase):
    def test_result_rejects_inconsistent_exit_order_and_oversize(self):
        meta,data=result_fixture()
        rows=data["steps"]
        cases=(
            (dict(data,exit_code=7),0),
            (dict(data,steps=[rows[1],rows[0],rows[2]]),0),
            (dict(data,steps=[dict(rows[0],exit_code=7),*rows[1:]]),0),
            (dict(data,steps=[*rows[:2],dict(rows[2],exit_code=7)]),0),
            (dict(data,steps=[dict(rows[0],mode="OFFLINE"),*rows[1:]]),0),
            (dict(data,steps=[dict(rows[0],commit="d"*40),*rows[1:]]),0),
        )
        for payload,code in cases:
            with self.subTest(payload=payload,code=code):
                result=runtime.summarize_result(runtime._json(payload),code,meta)
                self.assertFalse(result["all_steps_success"])
                self.assertEqual(result["steps"],[])
                self.assertEqual(result["exit_code"],125)
        raw=runtime._json(data)
        with patch.object(runtime,"_MAX_OUTPUT",len(raw)-1):
            self.assertFalse(runtime.summarize_result(raw,0,meta)["all_steps_success"])
        for index in range(3):
            failed=dict(data,exit_code=7,steps=[*rows[:index],dict(rows[index],exit_code=7)])
            result=runtime.summarize_result(runtime._json(failed),7,meta)
            self.assertFalse(result["all_steps_success"])
            self.assertEqual(len(result["steps"]),index+1)
            self.assertEqual(result["steps"][-1]["exit_code"],7)

    def test_execution_rechecks_inputs_and_native_before_and_after(self):
        from types import SimpleNamespace
        import subprocess
        with tempfile.TemporaryDirectory() as n:
            root=Path(n).resolve()
            p,_=policy(root)
            inputs=ExecutionInputs(p.scope.tree_sha,*("f"*64,)*4)
            drift=replace(inputs,dependencies_sha256="a"*64)
            meta,data=result_fixture()
            prepared=SimpleNamespace(directory=root,stable_decision=meta)
            def run(*args,**kwargs):
                kwargs["stdout"].write(runtime._json(data))
                self.assertEqual(kwargs["timeout"],120)
                self.assertEqual(kwargs["env"],{"PATH":"/usr/bin"})
                self.assertEqual(kwargs["stdin"],subprocess.DEVNULL)
                return SimpleNamespace(returncode=0)
            for measurements,expected_calls in (((drift,),0),((inputs,drift),1)):
                with self.subTest(measurements=measurements), \
                        patch.object(local,"_runtime",return_value=root), \
                        patch.object(runtime,"_powershell",return_value=root), \
                        patch.object(runtime,"measure",side_effect=measurements), \
                        patch.object(runtime.push,"observe_prestart") as observe, \
                        patch.object(runtime,"sandbox",return_value=["fixture"]), \
                        patch.object(runtime.subprocess,"run",side_effect=run) as invoke:
                    with self.assertRaisesRegex(local.JobError,"REFERENCE_INPUTS_CHANGED"):
                        runtime.execute(p,prepared,inputs)
                    self.assertEqual(invoke.call_count,expected_calls)
                    self.assertEqual(observe.call_count,expected_calls)
            for error,code in ((None,0),(subprocess.TimeoutExpired("fixture",120),124),
                               (OSError("fixture"),125)):
                with self.subTest(code=code), \
                        patch.object(local,"_runtime",return_value=root), \
                        patch.object(runtime,"_powershell",return_value=root), \
                        patch.object(runtime,"measure",return_value=inputs) as measure, \
                        patch.object(runtime.push,"observe_prestart") as observe, \
                        patch.object(runtime,"sandbox",return_value=["fixture"]), \
                        patch.object(runtime.subprocess,"run",side_effect=error or run):
                    result=runtime.execute(p,prepared,inputs)
                    self.assertEqual(result["exit_code"],code)
                    self.assertIs(result["all_steps_success"],code==0)
                    self.assertEqual(measure.call_count,2)
                    self.assertEqual(observe.call_count,2)

    def test_policy_digest_and_public_read_boundary(self):
        with tempfile.TemporaryDirectory() as n:
            _,obj=policy(Path(n).resolve())
            with self.assertRaisesRegex(local.JobError,"REFERENCE_JOB_POLICY_IDENTITY_MISMATCH"):
                runtime.parse_policy(runtime._json(obj),"0"*64)
        for url in ("http://api.github.com/repos/kinoko34077/devflow/actions/runs/1",
                    "https://example.invalid/repos/kinoko34077/devflow/actions/runs/1",
                    "https://api.github.com/repos/other/devflow/actions/runs/1",
                    "https://api.github.com/repos/kinoko34077/devflow/actions/runs/1#fragment"):
            with self.subTest(url=url),patch.object(local,"_native_json") as read:
                with self.assertRaisesRegex(local.JobError,"REFERENCE_PUBLIC_READ_SCOPE_DENIED"):
                    runtime._public_get(url)
                read.assert_not_called()

    def test_raw_tree_rejects_unsafe_entry_and_changed_blob(self):
        tree="a"*40
        payload=b"ok"
        sha=hashlib.sha1(b"blob 2\0"+payload).hexdigest()
        for mode,name,size,body,error in (
            ("120000","link",2,payload,"REFERENCE_TREE_ENTRY_UNSUPPORTED"),
            ("160000","submodule",2,payload,"REFERENCE_TREE_ENTRY_UNSUPPORTED"),
            ("100644",".git/config",2,payload,"REFERENCE_TREE_ENTRY_UNSUPPORTED"),
            ("100644","../escape",2,payload,"REFERENCE_TREE_ENTRY_UNSUPPORTED"),
            ("100644","file",32*1024**2+1,payload,"REFERENCE_TREE_SIZE_UNSUPPORTED"),
            ("100644","file",2,b"no","REFERENCE_TREE_BLOB_CHANGED"),
        ):
            with self.subTest(mode=mode,name=name,error=error),tempfile.TemporaryDirectory() as n:
                source=Path(n).resolve()
                def git(repo,*args):
                    if args==("cat-file","-t",tree): return b"tree\n"
                    if args==("ls-tree","-rz",tree):
                        return (f"{mode} blob {sha}\t{name}").encode()+b"\0"
                    if args==("cat-file","-s",sha): return str(size).encode()
                    if args==("cat-file","blob",sha): return body
                    raise AssertionError(args)
                with patch.object(local,"_private_dir"), \
                        patch.object(runtime.push,"verify_materialized_tree") as verify:
                    with self.assertRaisesRegex(local.JobError,error):
                        runtime.push.materialize_exact_tree(git,source,source,tree,"b"*40)
                    verify.assert_not_called()
                self.assertEqual(list(source.iterdir()),[])
        with tempfile.TemporaryDirectory() as n:
            source=Path(n).resolve()
            (source/"existing").write_text("fixture")
            with patch.object(local,"_private_dir"), \
                    patch.object(runtime.push,"verify_materialized_tree") as verify:
                with self.assertRaisesRegex(local.JobError,"REFERENCE_TREE_DESTINATION_INVALID"):
                    runtime.push.materialize_exact_tree(None,source,source,tree,"b"*40)
                verify.assert_not_called()
