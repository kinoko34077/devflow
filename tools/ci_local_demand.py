"""Owner-host on-demand CI admission; no polling, credentials or native Check writes.

The caller must independently authenticate the existing host/collector and pin
the receipt SHA256 from its observed execution, NOT hash a newly found file and
call that authentication. This is a bounded owner-host trust model: candidate
code is isolated, but a compromised host or arbitrary same-UID process is NOT
independently attested. No raw remote request or receipt is an authority.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

from tools import ci_local_pr_job as job
from tools import local_autorunner
from tools.ci_github_evidence import (
    ExecutionInputs, TrustedLocalExecutionReceipt, assess_local_execution_verification,
)
from tools.ci_local_python import snapshot_host_profile, verify_materialized_tree
from tools.private_ci_billing_mcp_read import get_configured_billing_observation
from tools.safe_dispatch_contract import parse_json_object

_GUARANTEE = "fixed-local-stdlib-git.v1"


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


def witnessed_receipt(policy: job.Policy, policy_path: Path, state_dir: Path,
                      work_root: Path, receipt_dir: Path, attempt: str,
                      observed_sha256: str, *, now: datetime) -> TrustedLocalExecutionReceipt:
    """Read an independently pinned successful observation; never self-attest.

    Historical head/base remain provenance. No current guarantee is inferred
    until the independently measured current inputs are compared below.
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
    if (type(state) is not dict or state.get("slot") != "once"
            or state.get("status") != "SUCCESS" or type(state.get("attempts")) is not int
            or state["attempts"] != 1 or type(state.get("exit_code")) is not int
            or state["exit_code"] != 0 or len(records) != 1):
        raise job.JobError("WITNESS_ATTEMPT_NOT_SUCCESSFUL")
    if (value.get("schema") != "local-ci-measurement.v3"
            or value.get("guarantee") != _GUARANTEE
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
             cwd=Path(record["cwd"]), expected_inputs=expected)
             for expected in (None, inputs)]
    if record not in specs or record["id"] != attempt:
        raise job.JobError("WITNESS_RESERVATION_MISMATCH")
    measurement = value["measurement"]
    if (type(measurement) is not dict or measurement.get("all_steps_success") is not True
            or measurement.get("tree_sha") != inputs.tree_sha
            or measurement.get("workflow_blob") != policy.recipe.workflow_blob
            or measurement.get("native_ci") is not False
            or measurement.get("can_authorize_merge") is not False):
        raise job.JobError("WITNESS_MEASUREMENT_INVALID")
    steps = measurement["steps"]
    expected = [(v, step) for v in policy.recipe.versions for step in ("unit","compile","cli")]
    if (type(steps) is not list or len(steps) != len(expected)
            or any(type(s) is not dict or (s.get("version"),s.get("step")) != pair
                   or type(s.get("exit_code")) is not int or s["exit_code"] != 0
                   or not job._match(job._SHA256, s.get("output_sha256"))
                   or (pair[1]=="unit" and not job._positive(s.get("tests")))
                   for s,pair in zip(steps,expected))):
        raise job.JobError("WITNESS_STEPS_INVALID")
    completed = _time(value["completed_at"])
    # AutoRunner records second-resolution timestamps. Completion can be
    # within that final second; do not misclassify the same invocation.
    started, finished = _time(state["started_at"]), _time(state["finished_at"])
    if not (started <= completed <= now and started <= finished <= now
            and completed.timestamp() < finished.timestamp()+1):
        raise job.JobError("WITNESS_TIME_INVALID")
    return TrustedLocalExecutionReceipt(
        policy.repository, policy.repository_id, policy.pr, _GUARANTEE,
        value["head"], value["base"], inputs, "success",
        "owner-host:sha256:"+observed_sha256, None,
    )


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
        inputs=job._local_input_measurement(tree,policy,host,directory)
        if before!=job.observe_snapshot(policy):
            raise job.JobError("REQUEST_CANDIDATE_CHANGED")
    return before,inputs


def _native_read(policy: job.Policy, suffix: str) -> dict:
    """Read-only native status, with fixed suffixes built below, not request URLs."""
    proc=subprocess.run(
        ["/usr/bin/gh","api","--hostname","github.com","--method","GET",
         "-H","Accept: application/vnd.github+json",f"repos/{policy.repository}/{suffix}"],
        env=job._host_env(),stdin=subprocess.DEVNULL,capture_output=True,
        timeout=30,check=False)
    if proc.returncode or len(proc.stdout)>job._MAX_JSON:
        raise job.JobError("NATIVE_CI_STATUS_UNAVAILABLE")
    return parse_json_object(proc.stdout.decode("utf-8"),max_bytes=job._MAX_JSON)


def native_route_inactive(policy: job.Policy) -> bool:
    """Do not start fallback over an active/successful or started native test.

    Current billing UI is a separate prerequisite. Historical launch state
    alone is not proof that the billing block is still in force.
    """
    suffix=f"actions/workflows/verify.yml/runs?head_sha={policy.head}&event=pull_request&per_page=100"
    try:
        packet=_native_read(policy,suffix)
        runs=packet.get("workflow_runs")
        if (type(runs) is not list or not runs
                or type(packet.get("total_count")) is not int or packet["total_count"]!=len(runs)):
            return False
        if any(type(r) is not dict or r.get("head_sha")!=policy.head
               or r.get("event")!="pull_request" or r.get("path")!=".github/workflows/verify.yml"
               or not job._repo_matches(r.get("repository"),policy)
               or not job._positive(r.get("id")) or not job._positive(r.get("run_number"))
               or not job._positive(r.get("run_attempt"))
               or r.get("status")!="completed"
               for r in runs):
            return False
        latest=max(runs,key=lambda r:r["run_number"])
        if latest.get("conclusion")!="failure":
            return False
        ident=latest["id"]
        jobs=_native_read(policy,f"actions/runs/{ident}/jobs?filter=latest&per_page=100")
        rows=jobs.get("jobs")
        if (type(rows) is not list or not rows or type(jobs.get("total_count")) is not int
                or jobs["total_count"]!=len(rows)):
            return False
        if any(type(r) is not dict or not job._positive(r.get("id"))
               or r.get("run_id")!=ident or r.get("head_sha")!=policy.head
               or r.get("run_attempt")!=latest["run_attempt"]
               or r.get("status")!="completed" or r.get("conclusion") not in ("failure","cancelled")
               or "runner_id" not in r or r["runner_id"] not in (None,0)
               or "runner_name" not in r or r["runner_name"] not in (None,"")
               or r.get("steps")!=[]
               for r in rows) or not any(r["conclusion"]=="failure" for r in rows):
            return False
        # Re-list the current head after jobs to detect a recovery/new attempt.
        return _native_read(policy,suffix)==packet
    except (ValueError,TypeError,KeyError,OSError,RuntimeError,subprocess.SubprocessError):
        return False


def assess_and_register(policy,policy_path,work_root,state_dir,receipt_dir,
                        attempt,observed_sha256,*,enqueue=False,now=None):
    """Single approved caller invocation. No recurring observer or scheduler.

    Only a witnessed receipt and actual current input measurement enter the
    common comparator. For a RUN candidate, an explicit protected caller
    must select the already approved local route and a fresh blocked billing
    observation must exist. The UI observation itself never grants authority.
    """
    now=datetime.now(timezone.utc) if now is None else now
    receipt=witnessed_receipt(policy,policy_path,state_dir,work_root,receipt_dir,
                              attempt,observed_sha256,now=now)
    snapshot,required=current_inputs(policy,work_root)
    decision=assess_local_execution_verification(
        policy.repository,policy.repository_id,policy.pr,_GUARANTEE,required,receipt,
        now=now)["decision"]
    action=decision["action"]
    result={"action":action,"reason":decision["reason"],"registration":"NONE",
            "changed_inputs":[k for k in vars(required)
                              if getattr(required,k)!=getattr(receipt.inputs,k)],
            "native_ci":False,"can_authorize_merge":False}
    if action!="RUN" or not enqueue:
        return result
    if not policy.private:
        return result | {"registration":"HOLD","registration_reason":"PRIVATE_FIXED_ROUTE_REQUIRED"}
    observation=get_configured_billing_observation(now_utc=datetime.now(timezone.utc))
    if observation.get("status")!="INCLUDED_COMPUTE_AT_OR_ABOVE_LIMIT_AND_BUDGET_BLOCKED":
        return result | {"registration":"HOLD","registration_reason":"CURRENT_FALLBACK_ROUTE_UNPROVEN"}
    if not native_route_inactive(policy):
        return result | {"registration":"HOLD","registration_reason":"NATIVE_ROUTE_ACTIVE_OR_UNKNOWN"}
    # Registration is explicit owner-host operation, not authorized by the
    # comparator or the UI. The existing entry rechecks the current base.
    status=job.register_request(policy,policy_path,work_root,state_dir,receipt_dir,
                                expected_base=snapshot.base,expected_inputs=required)
    return result | {"registration":status}


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ("policy","state-dir","work-root","receipt-dir"):
        parser.add_argument("--"+name,type=Path,required=True)
    parser.add_argument("--policy-sha256",required=True)
    parser.add_argument("--observed-attempt",required=True)
    parser.add_argument("--observed-receipt-sha256",required=True)
    parser.add_argument("--enqueue-if-needed",action="store_true")
    args=parser.parse_args(argv)
    try:
        policy=job.parse_policy(_read(args.policy,8192),args.policy_sha256)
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
