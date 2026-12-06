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


def push_module():
    return runtime.push
