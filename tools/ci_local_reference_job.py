"""Owner-host registration, immediate dispatch and witness for reference push CI.

One registry, reservation and execution engine: the existing AutoRunner.
Only a protected fixed policy and actual measured inputs can enter this path.
A completed runner reservation is not a witnessed result or native CI.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path

from tools import ci_local_pr_job as local, ci_local_demand as demand
from tools import ci_local_reference_push as push, ci_local_reference_runtime as runtime
from tools import local_autorunner
from tools.ci_github_evidence import ExecutionInputs
from tools.ci_verification_plan import Requirement, Observation, assess_verification


def request_id(policy, inputs):
    if type(inputs) is not ExecutionInputs or not inputs.valid():
        raise local.JobError("REFERENCE_REQUEST_INPUTS_INVALID")
    identity={"schema":"local-reference-request.v1","policy":policy.digest,
              "scope":policy.scope.digest,"inputs_sha256":local.input_identity(inputs)}
    return hashlib.sha256(runtime._json(identity)).hexdigest()


def request_spec(policy, policy_path, work_root, receipt_dir, inputs, *, cwd):
    ident=request_id(policy,inputs)
    return {"id":ident,"enabled":True,"schedule":{"type":"once"},
            "argv":["/usr/bin/systemd-run","--user","--scope","--quiet",
                    "-p","MemoryMax=1073741824","-p","TasksMax=64",
                    "-p","CPUQuota=100%","-p","RuntimeMaxSec=300","/usr/bin/python3","-B","-m",
                    "tools.ci_local_reference_job","--policy",str(policy_path),
                    "--policy-sha256",policy.digest,"--work-root",str(work_root),
                    "--receipt",str(receipt_dir/(ident+".json")),
                    "--expected-inputs-sha256",local.input_identity(inputs)],
            "cwd":str(cwd),"timeout_minutes":5}


def register_request(policy, policy_path, work_root, state_dir, receipt_dir, inputs):
    """Reference push identity differs from PR; same registry/lock/save contract.

    Keep the historical Python PR recipe file unchanged so existing fixed
    evidence does not expire merely because this separately typed route exists.
    """
    for path in (work_root,state_dir,receipt_dir):
        local._private_dir(path)
    if os.name!="posix" or os.geteuid()==0:
        raise local.JobError("REFERENCE_JOB_UNSUPPORTED_HOST")
    push.observe_prestart(policy.scope)
    spec=request_spec(policy,policy_path,work_root,receipt_dir,inputs,
                      cwd=Path(__file__).resolve().parents[1])
    ident=spec["id"]
    lock=local_autorunner.acquire(state_dir/"runner.lock")
    if lock is None:
        raise local.JobError("AUTORUNNER_BUSY")
    try:
        registry_path=state_dir/"jobs.json"
        registry=demand._object(registry_path)
        prior=[x for x in local_autorunner.jobs_from(registry_path) if x["id"]==ident]
        state_path=state_dir/"state.json"
        state=demand._object(state_path) if os.path.lexists(state_path) else {}
        if prior:
            if prior != [spec]:
                raise local.JobError("REFERENCE_REQUEST_REGISTRY_CONFLICT")
            return "ALREADY_REGISTERED",spec
        if ident in state or os.path.lexists(receipt_dir/(ident+".json")):
            raise local.JobError("REFERENCE_REQUEST_ALREADY_RESERVED")
        registry["jobs"].append(spec)
        local_autorunner.save(registry_path,registry,validate=local_autorunner.jobs_from)
        return "REQUEST_REGISTERED",spec
    finally:
        lock.close()


def _requirement(policy, inputs):
    return Requirement(policy.scope.repository,runtime.GUARANTEE,
                       {"scope_sha256":policy.scope.digest,**asdict(inputs)})


def run_job(policy, work_root, receipt, expected_inputs_sha256):
    if not local._match(local._SHA256,expected_inputs_sha256):
        raise local.JobError("REFERENCE_REQUEST_INPUTS_INVALID")
    local._private_dir(receipt.parent)
    if os.path.lexists(receipt):
        raise local.JobError("RECEIPT_ALREADY_EXISTS")
    with runtime.prepared_reference(policy,work_root) as (prepared,inputs):
        if local.input_identity(inputs)!=expected_inputs_sha256:
            raise local.JobError("REFERENCE_REQUEST_INPUTS_CHANGED")
        if receipt.name!=request_id(policy,inputs)+".json":
            raise local.JobError("REFERENCE_REQUEST_RECEIPT_MISMATCH")
        measurement=runtime.execute(policy,prepared,inputs)
    value={"schema":"local-reference-measurement.v1","guarantee":runtime.GUARANTEE,
           "scope":asdict(policy.scope),"policy_sha256":policy.digest,
           "local_execution_inputs":asdict(inputs),"measurement":measurement,
           "completed_at":datetime.now(timezone.utc).isoformat(),
           "native_ci":False,"can_authorize_merge":False,"trusted_collector":False}
    local.write_receipt(receipt,value)
    return measurement["all_steps_success"] is True


def witnessed_observation(policy,policy_path,work_root,state_dir,receipt_dir,
                         attempt,observed_sha256,*,now):
    """Only an independent external observation of this exact receipt is evidence."""
    if not all(local._match(local._SHA256,x) for x in (attempt,observed_sha256)):
        raise local.JobError("EXTERNAL_WITNESS_REQUIRED")
    for path in (state_dir,work_root,receipt_dir):
        local._private_dir(path)
    lock=local_autorunner.acquire(state_dir/"runner.lock")
    if lock is None:
        raise local.JobError("AUTORUNNER_BUSY")
    try:
        raw=demand._read(receipt_dir/(attempt+".json"))
        if hashlib.sha256(raw).hexdigest()!=observed_sha256:
            raise local.JobError("WITNESS_DIGEST_MISMATCH")
        value=json.loads(raw)
        state=demand._object(state_dir/"state.json").get(attempt)
        with local._private_open(state_dir/"jobs.json",local._MAX_JSON):
            records=[x for x in local_autorunner.jobs_from(state_dir/"jobs.json", resource_job=attempt) if x["id"]==attempt]
    finally:
        lock.close()
    if (type(state) is not dict or state.get("slot")!="once" or state.get("status")!="SUCCESS"
            or type(state.get("attempts")) is not int or state["attempts"]!=1
            or type(state.get("exit_code")) is not int or state["exit_code"]!=0 or len(records)!=1):
        raise local.JobError("WITNESS_ATTEMPT_NOT_SUCCESSFUL")
    if (type(value) is not dict or value.get("schema")!="local-reference-measurement.v1"
            or value.get("guarantee")!=runtime.GUARANTEE or value.get("scope")!=asdict(policy.scope)
            or value.get("policy_sha256")!=policy.digest
            or any(value.get(k) is not False for k in ("native_ci","can_authorize_merge","trusted_collector"))):
        raise local.JobError("WITNESS_SCOPE_MISMATCH")
    inputs=ExecutionInputs(**value["local_execution_inputs"])
    record=records[0]
    if (not inputs.valid() or inputs.tree_sha!=policy.scope.tree_sha
            or request_spec(policy,policy_path,work_root,receipt_dir,inputs,cwd=Path(record["cwd"]))!=record
            or request_id(policy,inputs)!=attempt):
        raise local.JobError("WITNESS_RESERVATION_MISMATCH")
    measurement=value["measurement"]
    if (type(measurement) is not dict or measurement.get("all_steps_success") is not True
            or type(measurement.get("exit_code")) is not int or measurement["exit_code"]!=0
            or not local._match(local._SHA256,measurement.get("output_sha256"))):
        raise local.JobError("WITNESS_MEASUREMENT_INVALID")
    steps=measurement["steps"]
    if (type(steps) is not list or len(steps)!=3
            or any(type(row) is not dict or row.get("step")!=name
                   or type(row.get("exit_code")) is not int or row["exit_code"]!=0
                   or not local._match(local._SHA256,row.get("output_sha256"))
                   for row,name in zip(steps,("doctor","setup","verify")))):
        raise local.JobError("WITNESS_STEPS_INVALID")
    completed=demand._time(value["completed_at"])
    started,finished=demand._time(state["started_at"]),demand._time(state["finished_at"])
    if not (started<=completed<=now and started<=finished<=now
            and completed.timestamp()<finished.timestamp()+1):
        raise local.JobError("WITNESS_TIME_INVALID")
    return Observation(_requirement(policy,inputs),"success",
                       "owner-host:sha256:"+observed_sha256,None)


def assess_and_register(policy,policy_path,work_root,state_dir,receipt_dir,
                        *,enqueue=False,attempt=None,observed_sha256=None,now=None):
    if (attempt is None)!=(observed_sha256 is None):
        raise local.JobError("EXTERNAL_WITNESS_REQUIRED")
    for path in (work_root,state_dir,receipt_dir):
        local._private_dir(path)
    now=datetime.now(timezone.utc) if now is None else now
    observations=() if attempt is None else (
        witnessed_observation(policy,policy_path,work_root,state_dir,receipt_dir,
                              attempt,observed_sha256,now=now),)
    with runtime.prepared_reference(policy,work_root) as (_,inputs):
        decision=assess_verification(_requirement(policy,inputs),observations,now=now)
    result={"action":decision.action,"reason":decision.reason,"guarantee":runtime.GUARANTEE,
            "request_id":request_id(policy,inputs),"inputs_sha256":local.input_identity(inputs),
            "registration":"NONE","immediate_execution":"NOT_REQUESTED",
            "native_ci":False,"can_authorize_merge":False}
    if decision.action!="RUN" or not enqueue:
        return result
    status,spec=register_request(policy,policy_path,work_root,state_dir,receipt_dir,inputs)
    try:
        immediate=demand.wake_registered_once(state_dir,spec)
    except (ValueError,TypeError,KeyError,OSError,RuntimeError):
        immediate="WAKE_UNAVAILABLE"
    return result | {"registration":status,"immediate_execution":immediate}


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--policy",type=Path,required=True)
    p.add_argument("--policy-sha256",required=True)
    p.add_argument("--work-root",type=Path,required=True)
    mode=p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--receipt",type=Path)
    mode.add_argument("--state-dir",type=Path)
    p.add_argument("--receipt-dir",type=Path)
    p.add_argument("--expected-inputs-sha256")
    p.add_argument("--enqueue-if-needed",action="store_true")
    p.add_argument("--observed-attempt")
    p.add_argument("--observed-receipt-sha256")
    args=p.parse_args(argv)
    try:
        policy=runtime.parse_policy(demand._read(args.policy,8192),args.policy_sha256)
        if args.receipt is not None:
            if (args.enqueue_if_needed or args.receipt_dir is not None
                    or args.observed_attempt is not None or args.observed_receipt_sha256 is not None):
                raise local.JobError("REFERENCE_JOB_MODE_INVALID")
            return 0 if run_job(policy,args.work_root,args.receipt,args.expected_inputs_sha256) else 1
        if args.receipt_dir is None or args.expected_inputs_sha256 is not None:
            raise local.JobError("REFERENCE_JOB_MODE_INVALID")
        result=assess_and_register(policy,args.policy,args.work_root,args.state_dir,args.receipt_dir,
                   enqueue=args.enqueue_if_needed,attempt=args.observed_attempt,
                   observed_sha256=args.observed_receipt_sha256)
        print(json.dumps(result,sort_keys=True))
        return 0
    except (ValueError,TypeError,KeyError,OSError,RuntimeError):
        # Never publish candidate output or protected path/identity diagnostics.
        print('{"action":"HOLD","reason":"REFERENCE_LOCAL_INPUT_OR_EXECUTION_UNPROVEN","native_ci":false,"can_authorize_merge":false}')
        return 2


if __name__=="__main__":
    raise SystemExit(main())
