import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

from tools.ci_local_pr_job import (
    JobError, Snapshot, _merge_base, _native_get, _runtime, _private_open,
    assemble_candidate, parse_policy, read_snapshot, write_receipt, run_job, register_request,
)
from tools.ci_local_python import LocalVerification
from tools.ci_github_evidence import ExecutionInputs

OWNER = {"id": 79015263, "login": "kinoko34077", "type": "User"}
REPO = "kinoko34077/example"
HEAD, BASE, OLD, TREE = (x * 40 for x in "abcd")


def policy_bytes(**changes):
    obj = {"schema": "local-python-pr-job.v1", "repository": REPO,
           "repository_id": 42, "private": True, "pr": 7, "head": HEAD,
           "workflow_blob": "e" * 40, "cli_module": "example.cli",
           "runtime_assets": [{"version": "3.11.18", "archive": "/private/python.tar.gz",
                               "sha256": "f" * 64}]}
    obj.update(changes)
    raw = json.dumps(obj).encode()
    return raw, hashlib.sha256(raw).hexdigest()


def policy(**changes):
    return parse_policy(*policy_bytes(**changes))


def pr_data():
    repo = {"id": 42, "full_name": REPO, "private": True, "owner": OWNER,
            "default_branch": "main"}
    return {"number": 7, "html_url": f"https://github.com/{REPO}/pull/7",
            "state": "open", "merged": False, "user": OWNER,
            "base": {"ref": "main", "sha": OLD, "repo": dict(repo)},
            "head": {"sha": HEAD, "repo": dict(repo)}}


class EntryTests(unittest.TestCase):
    def test_policy_digest_and_exact_schema(self):
        raw, digest = policy_bytes()
        self.assertEqual(parse_policy(raw, digest).head, HEAD)
        with self.assertRaisesRegex(JobError, "POLICY_DIGEST_MISMATCH"):
            parse_policy(raw, "0" * 64)
        for changes in ({"repository": "someone/example"}, {"repository": "kinoko34077/example.git"},
                        {"head": "main"}, {"pr": True}, {"command": "shell"},
                        {"runtime_assets": []}, {"cli_module": "example;ls"}):
            with self.subTest(changes=changes):
                with self.assertRaises(JobError):
                    policy(**changes)

    def test_live_base_not_stale_embedded_base(self):
        reader = Mock()
        reader.get_pull_request.return_value = pr_data()
        reader.get_branch_head.return_value = BASE
        self.assertEqual(read_snapshot(reader, policy()), Snapshot(HEAD, BASE))
        reader.get_branch_head.assert_called_once_with(REPO, "main")

    def test_drift_fork_visibility_identity_denied(self):
        for mutate in (lambda p: p["head"].update(sha=OLD),
                       lambda p: p["head"]["repo"].update(id=43),
                       lambda p: p["base"]["repo"].update(private=False),
                       lambda p: p.update(user={"id": 7, "login": "kinoko34077", "type": "User"}),
                       lambda p: p.update(state="closed"),
                       lambda p: p["base"].update(ref="other")):
            pr = pr_data()
            mutate(pr)
            reader = Mock()
            reader.get_pull_request.return_value = pr
            with self.assertRaisesRegex(JobError, "PR_SCOPE_OR_HEAD_CHANGED"):
                read_snapshot(reader, policy())
            reader.get_branch_head.assert_not_called()

    def test_exact_merge_base(self):
        get = Mock(return_value={"base_commit": {"sha": BASE}, "merge_base_commit": {"sha": OLD}})
        self.assertEqual(_merge_base(policy(), Snapshot(HEAD, BASE), get), OLD)
        get.assert_called_once_with(f"https://api.github.com/repos/{REPO}/compare/{BASE}...{HEAD}")
        get.return_value["base_commit"]["sha"] = OLD
        with self.assertRaisesRegex(JobError, "MERGE_BASE_UNVERIFIED"):
            _merge_base(policy(), Snapshot(HEAD, BASE), get)

    def test_native_get_scope(self):
        with patch("tools.ci_local_pr_job.subprocess.run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = b"{}"
            _native_get(policy(), f"https://api.github.com/repos/{REPO}/pulls/7")
            self.assertEqual(run.call_args.args[0][:6],
                             ["/usr/bin/gh", "api", "--hostname", "github.com", "--method", "GET"])
            for url in (f"https://api.github.com/repos/{REPO}/pulls/8",
                        f"https://api.github.com/repos/{REPO}/issues",
                        "https://example.com/user",
                        f"https://api.github.com/repos/{REPO}/pulls/7?x=1"):
                with self.assertRaises(ValueError):
                    _native_get(policy(), url)
            self.assertEqual(run.call_count, 1)

    @unittest.skipUnless(os.name == "posix", "Linux local job")
    def test_runtime_digest_and_exclusive_receipt(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            asset = d / "python.tar.gz"
            asset.write_bytes(b"bad archive")
            asset.chmod(0o600)
            with self.assertRaisesRegex(JobError, "RUNTIME_ASSET_DIGEST_MISMATCH"):
                _runtime(replace(policy().assets[0], archive=asset), d)
            receipt = d / "receipt.json"
            write_receipt(receipt, {"native_ci": False})
            self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(FileExistsError):
                write_receipt(receipt, {"native_ci": True})
            self.assertEqual(json.loads(receipt.read_text()), {"native_ci": False})
            asset.chmod(0o644)
            with self.assertRaisesRegex(JobError, "PRIVATE_FILE_INVALID"):
                _private_open(asset, 100)
            link = d / "link"
            link.symlink_to(asset)
            with self.assertRaises(OSError):
                _private_open(link, 100)

    @unittest.skipUnless(os.name == "posix", "Linux local job")
    def test_job_reobserves_before_receipt(self):
        p = policy()
        with tempfile.TemporaryDirectory() as td, patch(
            "tools.ci_local_pr_job.os.geteuid", return_value=1000
        ), patch("tools.ci_local_pr_job._native_get", return_value=OWNER), patch(
            "tools.ci_local_pr_job.read_snapshot", side_effect=[Snapshot(HEAD, BASE), Snapshot(HEAD, OLD)]
        ), patch("tools.ci_local_pr_job._merge_base", return_value=OLD), patch(
            "tools.ci_local_pr_job._materialize", return_value=(Path(td), Path(td), TREE)
        ), patch("tools.ci_local_pr_job._runtime", return_value=Path(td)), patch(
            "tools.ci_local_pr_job.snapshot_host_profile", return_value=Path(td)
        ), patch("tools.ci_local_pr_job._local_input_measurement",
                 return_value=ExecutionInputs(TREE, *("f"*64,)*4)), patch(
            "tools.ci_local_pr_job.run_python_verify",
            return_value=LocalVerification(TREE, p.recipe.workflow_blob, (), True),
        ):
            with self.assertRaisesRegex(JobError, "PR_CANDIDATE_CHANGED_DURING_EXECUTION"):
                run_job(p, Path(td).resolve())

    @unittest.skipUnless(os.name == "posix", "Linux local job")
    def test_job_receipt_is_not_native_or_authorizing(self):
        p = policy()
        with tempfile.TemporaryDirectory() as td, patch(
            "tools.ci_local_pr_job.os.geteuid", return_value=1000
        ), patch("tools.ci_local_pr_job._native_get", return_value=OWNER), patch(
            "tools.ci_local_pr_job.read_snapshot", return_value=Snapshot(HEAD, BASE)
        ) as read, patch("tools.ci_local_pr_job._merge_base", return_value=OLD), patch(
            "tools.ci_local_pr_job._materialize", return_value=(Path(td), Path(td), TREE)
        ), patch("tools.ci_local_pr_job._runtime", return_value=Path(td)), patch(
            "tools.ci_local_pr_job.snapshot_host_profile", return_value=Path(td)
        ), patch("tools.ci_local_pr_job._local_input_measurement",
                 return_value=ExecutionInputs(TREE, *("f"*64,)*4)), patch(
            "tools.ci_local_pr_job.run_python_verify",
            return_value=LocalVerification(TREE, p.recipe.workflow_blob, (), True),
        ):
            result = run_job(p, Path(td).resolve())
        self.assertEqual(read.call_count, 2)
        self.assertEqual((result["head"], result["base"], result["merge_base"]), (HEAD, BASE, OLD))
        self.assertEqual(result["measurement"]["tree_sha"], TREE)
        self.assertFalse(result["native_ci"])
        self.assertFalse(result["can_authorize_merge"])
        self.assertFalse(result["trusted_collector"])
        self.assertEqual(result["schema"],"local-ci-measurement.v3")
        self.assertEqual(result["local_execution_inputs"]["tree_sha"],TREE)

    @unittest.skipUnless(os.name == "posix", "Linux local job")
    def test_request_base_drift_stops_before_fetch(self):
        p = policy()
        with tempfile.TemporaryDirectory() as td, patch(
            "tools.ci_local_pr_job.os.geteuid", return_value=1000
        ), patch("tools.ci_local_pr_job._native_get", return_value=OWNER), patch(
            "tools.ci_local_pr_job.read_snapshot", return_value=Snapshot(HEAD, OLD)
        ), patch("tools.ci_local_pr_job._merge_base") as merge:
            with self.assertRaisesRegex(JobError, "REQUEST_BASE_CHANGED"):
                run_job(p, Path(td).resolve(), expected_base=BASE)
            merge.assert_not_called()

    @unittest.skipUnless(os.name == "posix" and Path("/usr/bin/systemd-run").is_file(),
                         "Linux systemd local job")
    def test_fixed_request_registration_and_dedup(self):
        p = policy()
        with tempfile.TemporaryDirectory() as td, patch(
            "tools.ci_local_pr_job.os.geteuid", return_value=1000
        ), patch("tools.ci_local_pr_job.observe_snapshot",
                 return_value=Snapshot(HEAD, BASE)) as observe:
            root=Path(td).resolve()
            registry=root/"jobs.json"
            registry.write_text(json.dumps({"schema_version":1,"jobs":[]}))
            registry.chmod(0o600)
            policy_path=root/"policy.json"
            args=(p,policy_path,root,root,root)
            self.assertEqual(register_request(*args,expected_base=BASE),"REQUEST_REGISTERED")
            before=registry.read_bytes()
            self.assertEqual(register_request(*args,expected_base=BASE),"ALREADY_REGISTERED")
            self.assertEqual(registry.read_bytes(),before)
            jobs=json.loads(before)["jobs"]
            self.assertEqual(len(jobs),1)
            job=jobs[0]
            self.assertEqual(job["schedule"],{"type":"once"})
            self.assertEqual(job["argv"][-2:],["--expected-base",BASE])
            self.assertEqual(job["timeout_minutes"],5)
            self.assertEqual(registry.stat().st_mode & 0o777,0o600)
            # A previously reserved ID cannot be recreated by registry loss.
            registry.write_text(json.dumps({"schema_version":1,"jobs":[]}))
            state=root/"state.json"
            state.write_text(json.dumps({job["id"]:{"status":"RUNNING"}}))
            state.chmod(0o600)
            with self.assertRaisesRegex(JobError,"REQUEST_ALREADY_RESERVED"):
                register_request(*args,expected_base=BASE)
            observe.return_value=Snapshot(HEAD,OLD)
            with self.assertRaisesRegex(JobError,"REQUEST_BASE_CHANGED"):
                register_request(*args,expected_base=BASE)

    @unittest.skipUnless(os.name == "posix", "Linux local job")
    def test_registration_does_not_write_when_runner_busy(self):
        p=policy()
        with tempfile.TemporaryDirectory() as td, patch(
            "tools.ci_local_pr_job.os.geteuid", return_value=1000
        ), patch("tools.ci_local_pr_job.observe_snapshot",return_value=Snapshot(HEAD,BASE)), patch(
            "tools.ci_local_pr_job.local_autorunner.acquire",return_value=None):
            root=Path(td).resolve()
            with self.assertRaisesRegex(JobError,"AUTORUNNER_BUSY"):
                register_request(p,root/"policy.json",root,root,root,expected_base=BASE)
            self.assertFalse((root/"jobs.json").exists())

    @unittest.skipUnless(os.name == "posix" and Path("/usr/bin/systemd-run").is_file(),
                         "Linux systemd local job")
    def test_runner_generated_state_private_under_normal_umask(self):
        from tools import local_autorunner
        p = policy()
        with tempfile.TemporaryDirectory() as td, patch(
            "tools.ci_local_pr_job.os.geteuid", return_value=1000
        ), patch("tools.ci_local_pr_job.observe_snapshot",
                 return_value=Snapshot(HEAD, BASE)) as observe:
            root=Path(td).resolve()
            registry=root/"jobs.json"
            state=root/"state.json"
            old_umask=os.umask(0o022)
            try:
                local_autorunner.save(registry, {"schema_version":1,"jobs":[]})
                args=(p,root/"policy.json",root,root,root)
                self.assertEqual(register_request(*args,expected_base=BASE),"REQUEST_REGISTERED")
                jobs=local_autorunner.jobs_from(registry)
                def execute(job):
                    self.assertEqual(state.stat().st_mode & 0o777,0o600)
                    self.assertEqual(json.loads(state.read_text())[job["id"]]["status"],"RUNNING")
                    return 0
                self.assertEqual(local_autorunner.dispatch(jobs,root,run=execute),0)
                self.assertEqual(state.stat().st_mode & 0o777,0o600)
                self.assertEqual(register_request(*args,expected_base=BASE),"ALREADY_REGISTERED")
                observe.return_value=Snapshot(HEAD, OLD)
                self.assertEqual(register_request(*args,expected_base=OLD),"REQUEST_REGISTERED")
                self.assertEqual(len(local_autorunner.jobs_from(registry)),2)
            finally:
                os.umask(old_umask)

    @unittest.skipUnless(os.name == "posix" and Path("/usr/bin/systemd-run").is_file(),
                         "Linux systemd local job")
    def test_repaired_recipe_is_new_request_not_replay(self):
        p=policy()
        with tempfile.TemporaryDirectory() as td, patch(
            "tools.ci_local_pr_job.os.geteuid",return_value=1000
        ), patch("tools.ci_local_pr_job.observe_snapshot",return_value=Snapshot(HEAD,BASE)), patch(
            "tools.ci_local_pr_job.measure_input_group",return_value="1"*64
        ) as recipe_digest:
            root=Path(td).resolve()
            registry=root/"jobs.json"
            registry.write_text(json.dumps({"schema_version":1,"jobs":[]}))
            registry.chmod(0o600)
            args=(p,root/"policy.json",root,root,root)
            self.assertEqual(register_request(*args,expected_base=BASE),"REQUEST_REGISTERED")
            old=json.loads(registry.read_bytes())["jobs"][0]
            self.assertIn("1"*64,old["argv"])
            self.assertEqual(register_request(*args,expected_base=BASE),"ALREADY_REGISTERED")
            recipe_digest.return_value="2"*64
            self.assertEqual(register_request(*args,expected_base=BASE),"REQUEST_REGISTERED")
            jobs=json.loads(registry.read_bytes())["jobs"]
            self.assertEqual(len(jobs),2)
            self.assertNotEqual(jobs[0]["id"],jobs[1]["id"])
            self.assertIn("2"*64,jobs[1]["argv"])

    @unittest.skipUnless(os.name == "posix", "Linux local job")
    def test_selected_execution_rechecks_origin_and_keeps_partial_receipt(self):
        from dataclasses import asdict
        from tools import ci_local_pr_job as job
        from tools.ci_local_python import StepResult
        p=policy()
        inputs=ExecutionInputs(TREE,*("f"*64,)*4)
        attempt="a"*64
        with tempfile.TemporaryDirectory() as td:
            root=Path(td).resolve()
            origin=root/(attempt+".json")
            value={"schema":"local-ci-measurement.v3","policy_sha256":p.digest,
                   "guarantee":job.guarantee(p),"repository":p.repository,
                   "repository_id":p.repository_id,"pr":p.pr,"head":p.head,
                   "native_ci":False,"can_authorize_merge":False,"trusted_collector":False,
                   "local_execution_inputs":asdict(inputs),
                   "measurement":{"all_steps_success":False,"steps":[
                       {"version":"3.11.18","step":label,"exit_code":1 if label=="unit" else 0}
                       for label in ("unit","compile","cli")]}}
            origin.write_text(json.dumps(value))
            origin.chmod(0o600)
            retry=job.RetrySelection(attempt,hashlib.sha256(origin.read_bytes()).hexdigest(),
                                     (("3.11.18","unit"),))
            digest=job.input_identity(inputs)
            with patch("tools.ci_local_pr_job.os.geteuid",return_value=1000),patch(
                "tools.ci_local_pr_job._native_get",return_value=OWNER),patch(
                "tools.ci_local_pr_job.read_snapshot",return_value=Snapshot(HEAD,BASE)),patch(
                "tools.ci_local_pr_job._merge_base",return_value=OLD),patch(
                "tools.ci_local_pr_job._materialize",return_value=(root,root,TREE)),patch(
                "tools.ci_local_pr_job._runtime",return_value=root),patch(
                "tools.ci_local_pr_job.snapshot_host_profile",return_value=root),patch(
                "tools.ci_local_pr_job._local_input_measurement",return_value=inputs),patch(
                "tools.ci_local_pr_job.native_route_inactive",return_value=True),patch(
                "tools.ci_local_pr_job.run_python_verify",return_value=LocalVerification(
                    TREE,p.recipe.workflow_blob,(StepResult("3.11.18","unit",0,"b"*64,3,1),),False)
            ) as run:
                result=run_job(p,root,expected_inputs_sha256=digest,retry=retry,retry_receipt_dir=root)
                self.assertEqual(run.call_args.kwargs["selected_steps"],retry.steps)
                self.assertEqual(result["schema"],"local-ci-selected-measurement.v1")
                self.assertTrue(result["selected_steps_success"])
                self.assertFalse(result["measurement"]["all_steps_success"])
                self.assertFalse(result["native_ci"])
                self.assertFalse(result["can_authorize_merge"])
                self.assertEqual(result["retry"],asdict(retry))
                run.return_value=LocalVerification(TREE,p.recipe.workflow_blob,
                    (StepResult("3.11.18","unit",1,"b"*64,3,1),),False)
                failed=run_job(p,root,expected_inputs_sha256=digest,retry=retry,retry_receipt_dir=root)
                self.assertFalse(failed["selected_steps_success"])
                self.assertFalse(failed["measurement"]["all_steps_success"])
                for invalid in (
                    LocalVerification(TREE,p.recipe.workflow_blob,(),False),
                    LocalVerification(TREE,p.recipe.workflow_blob,
                        (StepResult("3.11.18","compile",0,"b"*64,None,1),),False),
                    LocalVerification(TREE,p.recipe.workflow_blob,
                        (StepResult("3.11.18","unit",0,"b"*64,3,1),),True),
                ):
                    run.return_value=invalid
                    with self.assertRaisesRegex(JobError,"RETRY_MEASUREMENT_MISMATCH"):
                        run_job(p,root,expected_inputs_sha256=digest,retry=retry,retry_receipt_dir=root)
                run.reset_mock()
                for args in ({"retry":retry},{"retry_receipt_dir":root}):
                    with self.assertRaisesRegex(JobError,
                            "RETRY_PROTECTED_INPUTS_REQUIRED|RETRY_ORIGIN_WITHOUT_SELECTION"):
                        run_job(p,root,expected_inputs_sha256=digest,**args)
                # Re-pin changed bytes to isolate each semantic check from digest mismatch.
                for field,bad in (("schema","other"),("policy_sha256","0"*64),
                    ("guarantee","other"),("repository","other/repo"),
                    ("repository_id",True),("repository_id",99),("pr",99),
                    ("head",OLD),("native_ci",True),("can_authorize_merge",True),
                    ("trusted_collector",True)):
                    with self.subTest(field=field,bad=bad):
                        origin.write_text(json.dumps(dict(value,**{field:bad})))
                        pinned=replace(retry,witness_sha256=hashlib.sha256(origin.read_bytes()).hexdigest())
                        with self.assertRaisesRegex(JobError,"RETRY_ORIGIN_SCOPE_MISMATCH"):
                            run_job(p,root,expected_inputs_sha256=digest,retry=pinned,retry_receipt_dir=root)
                for measurement in (dict(value["measurement"],all_steps_success=True),
                    dict(value["measurement"],steps=[dict(row,exit_code=True) if index==0 else row
                        for index,row in enumerate(value["measurement"]["steps"])])):
                    origin.write_text(json.dumps(dict(value,measurement=measurement)))
                    pinned=replace(retry,witness_sha256=hashlib.sha256(origin.read_bytes()).hexdigest())
                    with self.assertRaisesRegex(JobError,"RETRY_ORIGIN_STEPS_MISMATCH"):
                        run_job(p,root,expected_inputs_sha256=digest,retry=pinned,retry_receipt_dir=root)
                origin.write_text(json.dumps(value))

                with self.assertRaisesRegex(JobError,"RETRY_ORIGIN_STEPS_MISMATCH"):
                    run_job(p,root,expected_inputs_sha256=digest,
                            retry=replace(retry,steps=(("3.11.18","cli"),)),retry_receipt_dir=root)
                with self.assertRaisesRegex(JobError,"RETRY_ORIGIN_SCOPE_MISMATCH"):
                    run_job(p,root,expected_inputs_sha256="c"*64,retry=retry,retry_receipt_dir=root)
                origin.write_text(json.dumps(value)+" ")
                with self.assertRaisesRegex(JobError,"RETRY_WITNESS_DIGEST_MISMATCH"):
                    run_job(p,root,expected_inputs_sha256=digest,retry=retry,retry_receipt_dir=root)
                run.assert_not_called()

    def test_selected_cli_exit_and_receipt_distinguish_success_from_failure(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from tools import ci_local_pr_job as job
        p=policy()
        with tempfile.TemporaryDirectory() as td:
            root=Path(td).resolve()
            policy_path=root/"policy.json"
            raw,digest=policy_bytes()
            policy_path.write_bytes(raw)
            policy_path.chmod(0o600)
            common=["--policy",str(policy_path),"--policy-sha256",digest,
                "--work-root",str(root),"--expected-inputs-sha256","f"*64]
            retry_args=["--retry-attempt","a"*64,"--retry-witness-sha256","b"*64,
                        "--selected-step","3.11.18:unit"]
            for success in (True,False):
                with self.subTest(success=success):
                    path=root/("success.json" if success else "failure.json")
                    result={"schema":"local-ci-selected-measurement.v1",
                        "measurement":{"all_steps_success":False},"selected_steps_success":success}
                    out=StringIO()
                    with patch.object(job,"run_job",return_value=result) as run,redirect_stdout(out):
                        code=job.main(common+["--receipt",str(path)]+retry_args)
                    self.assertEqual(code,0 if success else 1)
                    self.assertEqual(out.getvalue().strip(),
                        "LOCAL_SELECTED_STEPS_PASS" if success else "LOCAL_SELECTED_STEPS_FAILED")
                    self.assertEqual(json.loads(path.read_text()),result)
                    self.assertEqual(run.call_args.kwargs["retry"].steps,(("3.11.18","unit"),))
            with patch.object(job,"run_job") as run,redirect_stdout(StringIO()):
                for missing in (0,2,4):
                    args=retry_args[:missing]+retry_args[missing+2:]
                    self.assertEqual(job.main(common+["--receipt",str(root/"invalid.json")]+args),2)
                self.assertFalse((root/"invalid.json").exists())
                run.assert_not_called()

    def test_selected_request_is_canonical_and_bound_to_origin(self):
        from tools import ci_local_pr_job as job
        p=policy()
        with tempfile.TemporaryDirectory() as td:
            root=Path(td).resolve()
            inputs=ExecutionInputs(TREE,*("f"*64,)*4)
            args=(p,root/"policy.json",root,root)
            kw=dict(expected_base=BASE,recipe_sha256=inputs.recipe_sha256,cwd=root,
                    expected_inputs=inputs)
            retry=job.RetrySelection("1"*64,"2"*64,(("3.11.18","cli"),("3.11.18","compile")))
            spec=job.request_spec(*args,**kw,retry=retry)
            self.assertEqual(spec,job.request_spec(*args,**kw,retry=replace(retry,steps=tuple(reversed(retry.steps)))))
            self.assertNotEqual(spec["id"],job.request_spec(*args,**kw)["id"])
            self.assertNotEqual(spec["id"],job.request_spec(*args,**kw,retry=replace(retry,witness_sha256="3"*64))["id"])
            self.assertIn("3.11.18:compile",spec["argv"])
            self.assertIn("3.11.18:cli",spec["argv"])
            self.assertNotIn("3.11.18:unit",spec["argv"])
            for invalid in (replace(retry,steps=()),replace(retry,steps=(("3.11.18","unit"),)+retry.steps),
                            replace(retry,witness_sha256="bad")):
                with self.assertRaises(ValueError):
                    job.request_spec(*args,**kw,retry=invalid)
            with self.assertRaisesRegex(JobError,"RETRY_PROTECTED_INPUTS_REQUIRED"):
                job.request_spec(*args,**dict(kw,expected_inputs=None),retry=retry)

    def test_request_recipe_drift_stops_before_native_fetch(self):
        p=policy()
        with tempfile.TemporaryDirectory() as td, patch(
            "tools.ci_local_pr_job.os.geteuid",return_value=1000
        ), patch("tools.ci_local_pr_job.measure_input_group",return_value="2"*64), patch(
            "tools.ci_local_pr_job._native_get") as get:
            with self.assertRaisesRegex(JobError,"REQUEST_RECIPE_CHANGED"):
                run_job(p,Path(td).resolve(),expected_recipe_sha256="1"*64)
            get.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "Linux local job")
    def test_failure_log_private_bounded_and_exclusive(self):
        from tools.ci_local_pr_job import private_failure_sink
        with tempfile.TemporaryDirectory() as td:
            root=Path(td).resolve()
            receipt=root/"receipt.json"
            sink=private_failure_sink(receipt)
            sink("3.11.18","unit",b"private failure")
            log=root/"receipt.json.3.11.18.unit.log"
            self.assertEqual(log.read_bytes(),b"private failure")
            self.assertEqual(log.stat().st_mode & 0o777,0o600)
            with self.assertRaises(FileExistsError):
                sink("3.11.18","unit",b"overwrite")
            with self.assertRaisesRegex(JobError,"FAILURE_LOG_INVALID"):
                sink("../escape","unit",b"x")
            with self.assertRaisesRegex(JobError,"FAILURE_LOG_INVALID"):
                sink("3.11.18","other",b"x")

    @unittest.skipUnless(os.name == "posix" and Path("/usr/bin/systemd-run").is_file(),
                         "Linux systemd local job")
    def test_measured_request_identity_tracks_all_inputs_not_base(self):
        p=policy()
        original=ExecutionInputs(TREE,*("f"*64,)*4)
        with tempfile.TemporaryDirectory() as td, patch(
            "tools.ci_local_pr_job.os.geteuid",return_value=1000
        ), patch("tools.ci_local_pr_job.observe_snapshot",return_value=Snapshot(HEAD,BASE)) as obs, patch(
            "tools.ci_local_pr_job.measure_input_group",return_value=original.recipe_sha256):
            root=Path(td).resolve()
            reg=root/"jobs.json"
            reg.write_text(json.dumps({"schema_version":1,"jobs":[]}))
            reg.chmod(0o600)
            args=(p,root/"policy.json",root,root,root)
            self.assertEqual(register_request(*args,expected_base=BASE,expected_inputs=original),"REQUEST_REGISTERED")
            prior=json.loads(reg.read_bytes())["jobs"][0]
            obs.return_value=Snapshot(HEAD,OLD)
            self.assertEqual(register_request(*args,expected_base=OLD,expected_inputs=original),"ALREADY_REGISTERED")
            changed=replace(original,environment_sha256="0"*64)
            self.assertEqual(register_request(*args,expected_base=OLD,expected_inputs=changed),"REQUEST_REGISTERED")
            rows=json.loads(reg.read_bytes())["jobs"]
            self.assertEqual(len(rows),2)
            self.assertEqual(rows[0],prior)
            self.assertNotEqual(rows[0]["id"],rows[1]["id"])
            self.assertIn("--expected-inputs-sha256",rows[1]["argv"])
            self.assertNotIn("--expected-base",rows[1]["argv"])

    @unittest.skipUnless(os.name == "posix","Linux local job")
    def test_request_full_input_drift_stops_before_tests(self):
        from tools.ci_local_pr_job import input_identity
        p=policy()
        original=ExecutionInputs(TREE,*("f"*64,)*4)
        changed=replace(original,environment_sha256="0"*64)
        with tempfile.TemporaryDirectory() as td, patch(
            "tools.ci_local_pr_job.os.geteuid",return_value=1000
        ), patch("tools.ci_local_pr_job._native_get",return_value=OWNER), patch(
            "tools.ci_local_pr_job.read_snapshot",return_value=Snapshot(HEAD,BASE)
        ), patch("tools.ci_local_pr_job._merge_base",return_value=OLD),patch(
            "tools.ci_local_pr_job._materialize",return_value=(Path(td),Path(td),TREE)
        ), patch("tools.ci_local_pr_job._runtime",return_value=Path(td)),patch(
            "tools.ci_local_pr_job.snapshot_host_profile",return_value=Path(td)
        ), patch("tools.ci_local_pr_job._local_input_measurement",return_value=changed),patch(
            "tools.ci_local_pr_job.run_python_verify") as run:
            with self.assertRaisesRegex(JobError,"REQUEST_INPUTS_CHANGED"):
                run_job(p,Path(td).resolve(),expected_inputs_sha256=input_identity(original))
            run.assert_not_called()

    @unittest.skipUnless(os.name == "posix","Linux local job")
    def test_native_recovery_after_queue_stops_before_tests(self):
        from tools.ci_local_pr_job import input_identity
        p=policy()
        inputs=ExecutionInputs(TREE,*("f"*64,)*4)
        with tempfile.TemporaryDirectory() as td, patch(
            "tools.ci_local_pr_job.os.geteuid",return_value=1000
        ), patch("tools.ci_local_pr_job._native_get",return_value=OWNER), patch(
            "tools.ci_local_pr_job.read_snapshot",return_value=Snapshot(HEAD,BASE)
        ), patch("tools.ci_local_pr_job._merge_base",return_value=OLD),patch(
            "tools.ci_local_pr_job._materialize",return_value=(Path(td),Path(td),TREE)
        ), patch("tools.ci_local_pr_job._runtime",return_value=Path(td)),patch(
            "tools.ci_local_pr_job.snapshot_host_profile",return_value=Path(td)
        ), patch("tools.ci_local_pr_job._local_input_measurement",return_value=inputs),patch(
            "tools.ci_local_pr_job.native_route_inactive",return_value=False) as native,patch(
            "tools.ci_local_pr_job.run_python_verify") as run:
            with self.assertRaisesRegex(JobError,"NATIVE_ROUTE_ACTIVE_OR_UNKNOWN"):
                run_job(p,Path(td).resolve(),expected_inputs_sha256=input_identity(inputs))
            native.assert_called_once_with(p)
            run.assert_not_called()

    def test_projection_policy_is_explicit_private_and_scoped(self):
        from tools.ci_local_pr_job import guarantee
        p=policy(schema="local-python-pr-job.v2",source_roots=[".github","src","tests"])
        self.assertEqual(p.source_roots,(".github","src","tests"))
        self.assertNotEqual(guarantee(p),guarantee(policy()))
        for roots in ([],[".github","src"],[".github","src","tests","../escape"],
                      [".github","src","src","tests"],["src",".github","tests"],
                      [".github",".git","src","tests"]):
            with self.assertRaisesRegex(JobError,"PROJECTION_SCOPE_INVALID"):
                policy(schema="local-python-pr-job.v2",source_roots=roots)
        with self.assertRaisesRegex(JobError,"PROJECTION_SCOPE_INVALID"):
            policy(schema="local-python-pr-job.v2",private=False,source_roots=[".github","src","tests"])

    @unittest.skipUnless(os.name=="posix" and Path("/usr/bin/git").is_file(),"Git host")
    def test_projection_is_actual_visible_tree_not_a_diff_exception(self):
        from tools.ci_local_pr_job import _git,_object_sha,project_candidate_tree
        from tools.ci_local_python import verify_materialized_tree,LocalVerificationError
        with tempfile.TemporaryDirectory() as td:
            root=Path(td).resolve();repo=root/"git";repo.mkdir()
            _git(repo,"init","-q","--template=")
            for name,data in {".github/workflows/verify.yml":"verify", "src/example.py":"x=1",
                              "tests/test_example.py":"test", "archive/record":"v1"}.items():
                f=repo/name;f.parent.mkdir(parents=True,exist_ok=True);f.write_text(data)
            _git(repo,"add",".");full1=_object_sha(_git(repo,"write-tree"))
            roots=(".github","src","tests")
            projected=project_candidate_tree(repo,full1,roots)
            (repo/"archive/record").write_text("v2");_git(repo,"add",".")
            full2=_object_sha(_git(repo,"write-tree"))
            self.assertNotEqual(full1,full2)
            self.assertEqual(project_candidate_tree(repo,full2,roots),projected)
            source=root/"candidate";source.mkdir()
            _git(repo,"read-tree",projected);_git(repo,"checkout-index","--all","--prefix="+str(source)+"/")
            workflow=_object_sha(_git(repo,"rev-parse",projected+":.github/workflows/verify.yml"))
            verify_materialized_tree(repo,source,projected,workflow)
            self.assertFalse((source/"archive").exists())
            (source/"archive").mkdir();(source/"archive/record").write_text("v2")
            with self.assertRaises(LocalVerificationError):
                verify_materialized_tree(repo,source,projected,workflow)
            _git(repo,"read-tree",full2)
            (repo/"src/example.py").write_text("x=2");_git(repo,"add",".")
            full3=_object_sha(_git(repo,"write-tree"))
            self.assertNotEqual(project_candidate_tree(repo,full3,roots),projected)
            with self.assertRaisesRegex(JobError,"PROJECTION_ROOT_MISSING"):
                project_candidate_tree(repo,full3,(".github","missing","src","tests"))

    @unittest.skipUnless(os.name=="posix","Linux host")
    def test_projected_success_is_historical_when_base_advances(self):
        p=policy(schema="local-python-pr-job.v2",source_roots=[".github","src","tests"])
        with tempfile.TemporaryDirectory() as td, patch(
            "tools.ci_local_pr_job.os.geteuid",return_value=1000
        ),patch("tools.ci_local_pr_job._native_get",return_value=OWNER),patch(
            "tools.ci_local_pr_job.read_snapshot",side_effect=[Snapshot(HEAD,BASE),Snapshot(HEAD,OLD)]
        ),patch("tools.ci_local_pr_job._merge_base",return_value=OLD),patch(
            "tools.ci_local_pr_job._materialize",return_value=(Path(td),Path(td),TREE)
        ),patch("tools.ci_local_pr_job._runtime",return_value=Path(td)),patch(
            "tools.ci_local_pr_job.snapshot_host_profile",return_value=Path(td)
        ),patch("tools.ci_local_pr_job._local_input_measurement",return_value=ExecutionInputs(TREE,*("f"*64,)*4)),patch(
            "tools.ci_local_pr_job.run_python_verify",return_value=LocalVerification(TREE,p.recipe.workflow_blob,(),True)
        ):
            result=run_job(p,Path(td).resolve())
        self.assertEqual(result["base"],BASE)
        self.assertEqual(result["source_roots"],[".github","src","tests"])
        self.assertNotEqual(result["guarantee"],"fixed-local-stdlib-git.v1")
        self.assertFalse(result["can_authorize_merge"])

    def test_unit_only_policy_distinct_private_full_tree(self):
        from tools.ci_local_pr_job import guarantee
        from tools.ci_local_python import verification_steps
        p=policy(schema="local-python-pr-job.v3",cli_module=None)
        self.assertEqual(p.source_roots,())
        self.assertEqual([step for step,_ in verification_steps(p.recipe)],["unit"])
        self.assertNotEqual(guarantee(p),guarantee(policy()))
        for kwargs in ({"schema":"local-python-pr-job.v1","cli_module":None},
                       {"schema":"local-python-pr-job.v3","cli_module":"example.cli"},
                       {"schema":"local-python-pr-job.v3","cli_module":None,"private":False},
                       {"schema":"local-python-pr-job.v3","cli_module":None,"source_roots":["tests"]}):
            with self.assertRaises(JobError):
                policy(**kwargs)
