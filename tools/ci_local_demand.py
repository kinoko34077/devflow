"""Owner-host on-demand CI admission; no polling, credentials or native Check writes.

The caller must independently authenticate the existing host/collector and pin
the receipt SHA256 from its observed execution, NOT hash a newly found file and
call that authentication. This is a bounded owner-host trust model: candidate
code is isolated, but a compromised host or arbitrary same-UID process is NOT
independently attested. No raw remote request or receipt is an authority.
"""
from __future__ import annotations

import argparse
from contextlib import redirect_stdout
from dataclasses import replace
import io
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import tempfile

from tools import ci_local_pr_job as job
from tools import local_autorunner
from tools.ci_github_evidence import (
    ExecutionInputs, TrustedLocalExecutionReceipt, assess_local_execution_verification,
)
from tools.ci_local_python import snapshot_host_profile, verify_materialized_tree, verification_steps
from tools.safe_dispatch_contract import parse_json_object

_GUARANTEE = job._FULL_GUARANTEE


def _read(path: Path, limit: int = job._MAX_JSON) -> bytes:
    with job._private_open(path, limit) as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise job.JobError("PRIVATE_INPUT_TOO_LARGE")
    return raw


def _object(path: Path) -> dict:
    return parse_json_object(_read(path).decode("utf-8"), max_bytes=job._MAX_JSON)


def _time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.utcoffset() is None:
        raise job.JobError("WITNESS_TIME_INVALID")
    return parsed


def _witnessed_measurement(policy: job.Policy, policy_path: Path, state_dir: Path,
                           work_root: Path, receipt_dir: Path, attempt: str,
                           observed_sha256: str, *, now: datetime,
                           allow_failed_suite: bool = False,
                           retry: job.RetrySelection | None = None):
    """Validate the same protected witness before considering any step.

    Exit 1 is the fixed job entry's fully measured, unsuccessful suite.
    Exit 2, interrupted attempts and partial receipts establish no evidence.
    The independent caller must authenticate the host and witness digest.
    """
    if not all(job._match(job._SHA256, value) for value in (attempt, observed_sha256)):
        raise job.JobError("EXTERNAL_WITNESS_REQUIRED")
    for path in (state_dir, work_root, receipt_dir):
        job._private_dir(path)
    path = receipt_dir / (attempt + ".json")
    lock = local_autorunner.acquire(state_dir / "runner.lock")
    if lock is None:
        raise job.JobError("AUTORUNNER_BUSY")
    try:
        raw = _read(path)
        if hashlib.sha256(raw).hexdigest() != observed_sha256:
            raise job.JobError("WITNESS_DIGEST_MISMATCH")
        value = parse_json_object(raw.decode("utf-8"), max_bytes=job._MAX_JSON)
        state = _object(state_dir / "state.json").get(attempt)
        with job._private_open(state_dir / "jobs.json", job._MAX_JSON):
            records = [item for item in local_autorunner.jobs_from(state_dir / "jobs.json")
                       if item["id"] == attempt]
    finally:
        lock.close()
    permitted = (("SUCCESS", 0), ("FAILED", 1)) if allow_failed_suite else (("SUCCESS", 0),)
    if (type(state) is not dict or state.get("slot") != "once"
            or type(state.get("attempts")) is not int or state["attempts"] != 1
            or type(state.get("exit_code")) is not int
            or (state.get("status"), state["exit_code"]) not in permitted
            or len(records) != 1):
        raise job.JobError("WITNESS_ATTEMPT_NOT_SUCCESSFUL")
    successful = state["exit_code"] == 0
    schema = "local-ci-measurement.v3"
    if retry is not None:
        retry = job.validated_retry(policy, retry)
        schema = "local-ci-selected-measurement.v1"
        expected_retry = {"attempt":retry.attempt,"witness_sha256":retry.witness_sha256,
                          "steps":[list(pair) for pair in retry.steps]}
        if (value.get("retry") != expected_retry or attempt == retry.attempt
                or value.get("selected_steps_success") is not successful):
            raise job.JobError("WITNESS_SELECTED_ORIGIN_MISMATCH")
    if (value.get("schema") != schema
            or value.get("guarantee") != job.guarantee(policy)
            or (value.get("source_roots", []) != list(policy.source_roots))
            or value.get("repository") != policy.repository
            or type(value.get("repository_id")) is not int
            or value["repository_id"] != policy.repository_id
            or type(value.get("pr")) is not int or value["pr"] != policy.pr
            or value.get("head") != policy.head
            or not job._match(job._SHA, value.get("base"))
            or not job._match(job._SHA, value.get("merge_base"))
            or value.get("policy_sha256") != policy.digest
            or value.get("runtime_archives") != {a.version:a.sha256 for a in policy.assets}
            or any(value.get(k) is not False for k in
                   ("native_ci","can_authorize_merge","trusted_collector"))):
        raise job.JobError("WITNESS_SCOPE_MISMATCH")
    inputs = ExecutionInputs(**value["local_execution_inputs"])
    if not inputs.valid():
        raise job.JobError("WITNESS_INPUT_INVALID")
    # The existing registration owner also reconstructs historical v2
    # reservations. Do not maintain a second argv or identity definition.
    record = records[0]
    specs = [job.request_spec(policy, policy_path, work_root, receipt_dir,
             expected_base=value["base"], recipe_sha256=inputs.recipe_sha256,
             cwd=Path(record["cwd"]), expected_inputs=expected,
             **({"retry":retry} if retry is not None else {}))
             for expected in ((inputs,) if retry is not None else (None, inputs))]
    if record not in specs or record["id"] != attempt:
        raise job.JobError("WITNESS_RESERVATION_MISMATCH")
    measurement = value["measurement"]
    if (type(measurement) is not dict
            or measurement.get("all_steps_success") is not (successful if retry is None else False)
            or measurement.get("tree_sha") != inputs.tree_sha
            or measurement.get("workflow_blob") != policy.recipe.workflow_blob
            or measurement.get("native_ci") is not False
            or measurement.get("can_authorize_merge") is not False):
        raise job.JobError("WITNESS_MEASUREMENT_INVALID")
    steps = measurement["steps"]
    expected = ([(v, step) for v in policy.recipe.versions
                 for step, _ in verification_steps(policy.recipe)]
                if retry is None else retry.steps)
    if (type(steps) is not list or len(steps) != len(expected)
            or any(type(s) is not dict or (s.get("version"),s.get("step")) != pair
                   or type(s.get("exit_code")) is not int
                   or not job._match(job._SHA256, s.get("output_sha256"))
                   or (pair[1]=="unit" and s["exit_code"] == 0 and not job._positive(s.get("tests")))
                   for s,pair in zip(steps,expected))
            or all(s["exit_code"] == 0 for s in steps) != successful):
        raise job.JobError("WITNESS_STEPS_INVALID")
    completed = _time(value["completed_at"])
    # AutoRunner records second-resolution timestamps. Completion can be
    # within that final second; do not misclassify the same invocation.
    started, finished = _time(state["started_at"]), _time(state["finished_at"])
    if not (started <= completed <= now and started <= finished <= now
            and completed.timestamp() < finished.timestamp()+1):
        raise job.JobError("WITNESS_TIME_INVALID")
    return TrustedLocalExecutionReceipt(
        policy.repository, policy.repository_id, policy.pr,
        job.guarantee(policy) if retry is None else job.guarantee(policy)+":selected",
        value["head"], value["base"], inputs, "success" if successful else "failure",
        "owner-host:sha256:"+observed_sha256, None,
    ), tuple((s["version"], s["step"], s["exit_code"]) for s in steps)


def witnessed_receipt(policy: job.Policy, policy_path: Path, state_dir: Path,
                      work_root: Path, receipt_dir: Path, attempt: str,
                      observed_sha256: str, *, now: datetime) -> TrustedLocalExecutionReceipt:
    """Preserve the existing whole-suite success-only witness contract."""
    receipt, _ = _witnessed_measurement(
        policy, policy_path, state_dir, work_root, receipt_dir, attempt, observed_sha256,
        now=now,
    )
    return receipt


def _step_plan(policy, policy_path, work_root, state_dir, receipt_dir,
               attempt, observed_sha256, *, now=None,
               selected_attempt=None, selected_sha256=None):
    """Read-only plan for the existing fixed sandbox matrix.

    Each version/step has a fresh sandbox and no output dependency on other
    steps. Reuse that fixed recipe contract, not arbitrary workflow steps.
    All measured input dimensions remain mandatory for each guarantee. A
    changed input conservatively invalidates each affected comparison here;
    this is not an authority to skip tests, register retries or pass CI.
    """
    now = datetime.now(timezone.utc) if now is None else now
    receipt, steps = _witnessed_measurement(
        policy, policy_path, state_dir, work_root, receipt_dir, attempt, observed_sha256,
        now=now, allow_failed_suite=True,
    )
    selected = None
    replacements = {}
    if (selected_attempt is None) != (selected_sha256 is None):
        raise job.JobError("SELECTED_EXTERNAL_WITNESS_REQUIRED")
    if selected_attempt is not None:
        retry = job.validated_retry(policy, job.RetrySelection(
            attempt, observed_sha256, tuple((v,label) for v,label,code in steps if code != 0)))
        selected, selected_steps = _witnessed_measurement(
            policy, policy_path, state_dir, work_root, receipt_dir,
            selected_attempt, selected_sha256, now=now, allow_failed_suite=True, retry=retry)
        if selected.inputs != receipt.inputs:
            raise job.JobError("SELECTED_WITNESS_INPUTS_MISMATCH")
        replacements = {(v,label):code for v,label,code in selected_steps}
    snapshot, required = current_inputs(policy, work_root)

    def decision(evidence):
        return assess_local_execution_verification(
            policy.repository, policy.repository_id, policy.pr, evidence.guarantee,
            required, evidence, now=now,
        )["decision"]

    rows = []
    for version, label, code in steps:
        # Only the explicitly linked retry may supersede its own failed step.
        # Keep original successful evidence and whole-suite outcome unchanged.
        source = selected if (version,label) in replacements else receipt
        code = replacements.get((version,label),code)
        evidence = replace(source, guarantee=f"{receipt.guarantee}:step:{version}:{label}",
                           outcome="success" if code == 0 else "failure",
                           source_ref=f"{source.source_ref}#{version}/{label}")
        rows.append({"version": version, "step": label, "outcome": evidence.outcome,
                     "guarantee": evidence.guarantee, **decision(evidence)})
    return snapshot, required, {"suite": decision(receipt), "steps": rows,
            **({} if selected is None else {
                "selected_execution": {"outcome":selected.outcome,"source_ref":selected.source_ref},
                "all_required_steps_have_reusable_evidence":
                    all(row["action"] == "REUSE_CANDIDATE" for row in rows)}),
            "changed_inputs": [k for k in vars(required)
                               if getattr(required, k) != getattr(receipt.inputs, k)],
            "registration": "NONE", "native_ci": False,
            "can_skip_verification": False, "can_authorize_merge": False,
            "requires_source_revalidation": True}


def assess_witnessed_steps(policy, policy_path, work_root, state_dir, receipt_dir,
                           attempt, observed_sha256, *, now=None,
                           selected_attempt=None, selected_sha256=None):
    return _step_plan(policy, policy_path, work_root, state_dir, receipt_dir,
                      attempt, observed_sha256, now=now,
                      selected_attempt=selected_attempt, selected_sha256=selected_sha256)[2]


def retry_missing_steps(policy, policy_path, work_root, state_dir, receipt_dir,
                        attempt, observed_sha256, *, now=None):
    """Explicit protected one-shot retry, never an aggregate suite pass."""
    snapshot, required, result = _step_plan(
        policy, policy_path, work_root, state_dir, receipt_dir, attempt, observed_sha256, now=now)
    rows = result["steps"]
    missing = tuple((row["version"], row["step"]) for row in rows if row["action"] == "RUN")
    result["immediate_execution"] = "NOT_REQUESTED"
    if not missing and all(row["action"] == "REUSE_CANDIDATE" for row in rows):
        return result
    if (result["changed_inputs"] or not missing or len(missing) == len(rows)
            or any(row["action"] not in ("RUN", "REUSE_CANDIDATE") for row in rows)):
        return result | {"registration":"HOLD", "registration_reason":"PARTIAL_EQUIVALENT_WITNESS_REQUIRED"}
    retry = job.RetrySelection(attempt, observed_sha256, missing)
    return _register_and_wake(policy,policy_path,work_root,state_dir,receipt_dir,
                              snapshot,required,result,retry=retry)


def current_inputs(policy: job.Policy, work_root: Path):
    """Recompute only identity, not the test suite or extracted runtime."""
    job._private_dir(work_root)
    before = job.observe_snapshot(policy)
    get = lambda url, headers=None: job._native_get(policy, url, headers)
    ancestor = job._merge_base(policy, before, get)
    with tempfile.TemporaryDirectory(prefix="local-ci-inputs-",dir=work_root) as name:
        directory=Path(name)
        git_repo,source,tree=job._materialize(policy,before,ancestor,directory)
        verify_materialized_tree(git_repo,source,tree,policy.recipe.workflow_blob)
        for asset in policy.assets:
            with job._private_open(asset.archive,job._MAX_ARCHIVE) as stream:
                if hashlib.file_digest(stream,"sha256").hexdigest()!=asset.sha256:
                    raise job.JobError("RUNTIME_ASSET_DIGEST_MISMATCH")
        host=snapshot_host_profile(directory/"host-profile")
        fixed_package=job._stage_policy_package(policy,directory)
        inputs=job._local_input_measurement(tree,policy,host,directory,fixed_package)
        after=job.observe_snapshot(policy)
        if before != after:
            if not policy.source_roots or before.head != after.head:
                raise job.JobError("REQUEST_CANDIDATE_CHANGED")
            # One bounded revalidation, not a loop. Measure the actual newer
            # projection and require equality and a stable observation.
            # All other inputs were already measured; only the immutable Git
            # tree identity can differ across this source observation.
            refresh=directory/"refresh"
            refresh.mkdir()
            new_ancestor=job._merge_base(policy,after,get)
            new_git,new_source,new_tree=job._materialize(policy,after,new_ancestor,refresh)
            verify_materialized_tree(new_git,new_source,new_tree,policy.recipe.workflow_blob)
            if new_tree != tree or after != job.observe_snapshot(policy):
                raise job.JobError("REQUEST_CANDIDATE_CHANGED")
            before=after
    return before,inputs


def wake_registered_once(state_dir: Path, expected: dict) -> str:
    """Immediately offer one exact, already registered request to AutoRunner.

    Registration has released the common lock. The same dispatch/reservation
    path as a periodic tick prevents duplicate execution. BUSY is not a
    successful execution: keep the durable request for the next recovery tick.
    Only the protected caller may supply the expected fixed record.
    Dispatch is synchronous up to the registered job timeout; callers must
    budget that duration. A BUSY request remains available to the timer.
    """
    job._private_dir(state_dir)
    ident = expected["id"]
    if expected.get("schedule") != {"type": "once"} or expected.get("enabled") is not True:
        raise job.JobError("IMMEDIATE_REQUEST_NOT_ONCE")
    registry = state_dir / "jobs.json"
    with job._private_open(registry, job._MAX_JSON):
        records = [r for r in local_autorunner.jobs_from(registry) if r["id"] == ident]
    if records != [expected]:
        raise job.JobError("IMMEDIATE_REQUEST_REGISTRY_MISMATCH")
    # No force, no new ID, no separate executor, no other due jobs.
    # Preserve the demand CLI's single JSON response; dispatch diagnostics
    # are internal and the durable runner state is the execution observation.
    with redirect_stdout(io.StringIO()):
        local_autorunner.dispatch(records, state_dir, only=ident)
    state_path = state_dir / "state.json"
    if not state_path.exists():
        return "PENDING_OR_BUSY"
    state = _object(state_path).get(ident)
    if state is None:
        return "PENDING_OR_BUSY"
    if type(state) is not dict or state.get("slot") != "once" or type(state.get("attempts")) is not int or state["attempts"] != 1:
        return "RESERVATION_UNKNOWN"
    if state.get("status") == "SUCCESS" and type(state.get("exit_code")) is int and state["exit_code"] == 0:
        return "COMPLETED_SUCCESS"
    if state.get("status") == "FAILED":
        return "COMPLETED_FAILURE"
    return "RESERVED_OR_RUNNING"


def assess_and_register(policy,policy_path,work_root,state_dir,receipt_dir,
                        attempt,observed_sha256,*,enqueue=False,now=None):
    """Single approved caller invocation with immediate dispatch after registration. No recurring observer or scheduler.

    Only a witnessed receipt and actual current input measurement enter the
    common comparator. For a RUN candidate, an explicit protected caller
    must select the already approved fixed local route. Current native work
    must not be active, successful or have started tests. This is not automatic
    account-wide fallback routing or a claim about the current billing quota.
    """
    now=datetime.now(timezone.utc) if now is None else now
    receipt=witnessed_receipt(policy,policy_path,state_dir,work_root,receipt_dir,
                              attempt,observed_sha256,now=now)
    snapshot,required=current_inputs(policy,work_root)
    decision=assess_local_execution_verification(
        policy.repository,policy.repository_id,policy.pr,job.guarantee(policy),required,receipt,
        now=now)["decision"]
    action=decision["action"]
    result={"action":action,"reason":decision["reason"],"registration":"NONE","immediate_execution":"NOT_REQUESTED",
            "changed_inputs":[k for k in vars(required)
                              if getattr(required,k)!=getattr(receipt.inputs,k)],
            "native_ci":False,"can_authorize_merge":False}
    if action!="RUN" or not enqueue:
        return result
    return _register_and_wake(policy,policy_path,work_root,state_dir,receipt_dir,
                              snapshot,required,result)


def _register_and_wake(policy,policy_path,work_root,state_dir,receipt_dir,
                       snapshot,required,result,*,retry=None):
    if not policy.private:
        return result | {"registration":"HOLD","registration_reason":"PRIVATE_FIXED_ROUTE_REQUIRED"}
    if not job.native_route_inactive(policy):
        return result | {"registration":"HOLD","registration_reason":"NATIVE_ROUTE_ACTIVE_OR_UNKNOWN"}
    # Registration is explicit owner-host operation, not authorized by the
    # comparator. The existing entry rechecks the current base and, at actual
    # execution, checks the full input identity and current native route.
    status=job.register_request(policy,policy_path,work_root,state_dir,receipt_dir,
                                expected_base=snapshot.base,expected_inputs=required,
                                **({"retry": retry} if retry is not None else {}))
    if status not in ("REQUEST_REGISTERED", "ALREADY_REGISTERED"):
        return result | {"registration":status}
    expected=job.request_spec(policy,policy_path,work_root,receipt_dir,
                              expected_base=snapshot.base,recipe_sha256=required.recipe_sha256,
                              cwd=Path(job.__file__).resolve().parents[1],expected_inputs=required,
                              **({"retry": retry} if retry is not None else {}))
    try:
        immediate=wake_registered_once(state_dir,expected)
    except (ValueError,TypeError,KeyError,OSError,RuntimeError):
        # The registration is durable even if the immediate wake fails.
        # Report it distinctly; never enqueue a fresh identity to retry.
        immediate="WAKE_UNAVAILABLE"
    return result | {"registration":status,"immediate_execution":immediate,
                     **({"selected_attempt":expected["id"]} if retry is not None else {})}


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ("policy","state-dir","work-root","receipt-dir"):
        parser.add_argument("--"+name,type=Path,required=True)
    parser.add_argument("--policy-sha256",required=True)
    parser.add_argument("--observed-attempt",required=True)
    parser.add_argument("--observed-receipt-sha256",required=True)
    parser.add_argument("--selected-attempt")
    parser.add_argument("--selected-receipt-sha256")
    mode=parser.add_mutually_exclusive_group()
    mode.add_argument("--enqueue-if-needed",action="store_true")
    mode.add_argument("--step-plan",action="store_true",
                      help="Read witnessed fixed matrix step decisions without registration")
    mode.add_argument("--retry-missing",action="store_true",
                      help="Protected one-shot retry of missing steps from an equivalent failed suite")
    args=parser.parse_args(argv)
    try:
        policy=job.parse_policy(_read(args.policy,8192),args.policy_sha256)
        if (args.selected_attempt is not None or args.selected_receipt_sha256 is not None) and (
                not args.step_plan or args.selected_attempt is None or args.selected_receipt_sha256 is None):
            raise job.JobError("SELECTED_WITNESS_READ_ONLY_REQUIRED")
        if args.step_plan:
            result=assess_witnessed_steps(policy,args.policy,args.work_root,args.state_dir,
                                          args.receipt_dir,args.observed_attempt,args.observed_receipt_sha256,
                                          selected_attempt=args.selected_attempt,
                                          selected_sha256=args.selected_receipt_sha256)
        elif args.retry_missing:
            result=retry_missing_steps(policy,args.policy,args.work_root,args.state_dir,
                                       args.receipt_dir,args.observed_attempt,args.observed_receipt_sha256)
        else:
            result=assess_and_register(policy,args.policy,args.work_root,args.state_dir,
                                       args.receipt_dir,args.observed_attempt,args.observed_receipt_sha256,
                                       enqueue=args.enqueue_if_needed)
        print(json.dumps(result,sort_keys=True))
        return 0 if result.get("registration")!="HOLD" else 2
    except (ValueError,TypeError,KeyError,OSError,RuntimeError):
        print('{"action":"HOLD","reason":"LOCAL_EVIDENCE_OR_CURRENT_INPUT_UNPROVEN","registration":"NONE","native_ci":false,"can_authorize_merge":false}')
        return 2


if __name__=="__main__":
    raise SystemExit(main())
