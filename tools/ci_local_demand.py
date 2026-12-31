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
import os
from pathlib import Path
import stat
import tempfile
import subprocess

from tools import ci_local_pr_job as job
from tools import local_autorunner
from tools.ci_github_evidence import (
    ExecutionInputs, TrustedLocalExecutionReceipt, assess_local_execution_verification,
    read_pr_verification,
)
from tools.devflow_mcp_core import GitHubReader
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
                           retry: job.RetrySelection | None = None, include_record=False):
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
            records = [item for item in local_autorunner.jobs_from(state_dir / "jobs.json", resource_job=attempt)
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
    receipt = TrustedLocalExecutionReceipt(
        policy.repository, policy.repository_id, policy.pr,
        job.guarantee(policy) if retry is None else job.guarantee(policy)+":selected",
        value["head"], value["base"], inputs, "success" if successful else "failure",
        "owner-host:sha256:"+observed_sha256, None,
    )
    result = (receipt, tuple((s["version"], s["step"], s["exit_code"]) for s in steps))
    return (*result, record) if include_record else result


def witnessed_receipt(policy: job.Policy, policy_path: Path, state_dir: Path,
                      work_root: Path, receipt_dir: Path, attempt: str,
                      observed_sha256: str, *, now: datetime) -> TrustedLocalExecutionReceipt:
    """Preserve the existing whole-suite success-only witness contract."""
    receipt, _ = _witnessed_measurement(
        policy, policy_path, state_dir, work_root, receipt_dir, attempt, observed_sha256,
        now=now,
    )
    return receipt


def _verify_fixed_checkout(record, approved_commit):
    """Locate an already registered protected checkout; the caller owns approval.

    The historical reservation supplies a locator, never source selection.
    Compare actual checkout bytes to the separately selected Git commit, not
    the index or a clean-status assertion. Candidate files cannot select it.
    """
    if not job._match(job._SHA, approved_commit):
        raise job.JobError("FIXED_RECIPE_PIN_REQUIRED")
    root = job._private_dir(Path(record["cwd"]))
    if ((root / ".git").is_symlink() or not (root / ".git").is_dir()
            or job._git(root, "rev-parse", "HEAD").strip() != approved_commit.encode("ascii")
            or job._git(root, "rev-parse", "--show-toplevel").rstrip(b"\n") != os.fsencode(root)):
        raise job.JobError("FIXED_RECIPE_SOURCE_MISMATCH")
    expected = {}
    for entry in job._git(root, "ls-tree", "-rz", "--full-tree", approved_commit).split(b"\0"):
        if not entry:
            continue
        meta, name = entry.split(b"\t", 1)
        mode, kind, sha = meta.split()
        relative = Path(os.fsdecode(name))
        if (kind != b"blob" or mode not in (b"100644", b"100755")
                or not job._match(job._SHA, sha.decode("ascii"))
                or relative.is_absolute() or ".." in relative.parts or ".git" in relative.parts
                or b"\n" in name or b"\r" in name or name.startswith(b'"')
                or relative in expected):
            raise job.JobError("FIXED_RECIPE_TREE_UNSUPPORTED")
        expected[relative] = (mode, sha)
    observed = set()
    def walk_error(error):
        raise error
    for folder, dirs, files in os.walk(root, followlinks=False, onerror=walk_error):
        if Path(folder) == root:
            dirs.remove(".git")
        for name in dirs:
            if (Path(folder) / name).is_symlink():
                raise job.JobError("FIXED_RECIPE_SOURCE_MISMATCH")
        for name in files:
            path = Path(folder) / name
            relative = path.relative_to(root)
            info = path.lstat()
            mode = b"100755" if info.st_mode & stat.S_IXUSR else b"100644"
            # The canonical owner-only root is the path access boundary.
            # Reject aliases/foreign owners and check actual bytes and Git
            # executable mode; do not require chmod of the protected files.
            # Their full mode remains part of the fixed recipe fingerprint.
            if (relative not in expected or mode != expected[relative][0]
                    or not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_nlink != 1):
                raise job.JobError("FIXED_RECIPE_SOURCE_MISMATCH")
            observed.add(relative)
    if not expected or observed != set(expected):
        raise job.JobError("FIXED_RECIPE_SOURCE_MISMATCH")
    # One native Git byte-hash operation; no filter, index refresh or checkout.
    paths = sorted(expected)
    actual = job._git(root, "hash-object", "--no-filters", "--stdin-paths",
                      input_bytes=b"".join(os.fsencode(p) + b"\n" for p in paths)).splitlines()
    if actual != [expected[p][1] for p in paths]:
        raise job.JobError("FIXED_RECIPE_SOURCE_MISMATCH")
    return root


def _measure_fixed_inputs(policy, policy_path, work_root, record, approved_commit):
    """Call the approved version's existing read-only measurement, not its runner.

    The protected local caller must independently select the currently
    approved commit. A receipt, registry entry or native CI success cannot
    establish that approval. This retains the existing owner-host trust model;
    a compromised host or arbitrary same-UID process is outside that model.
    """
    job._private_dir(work_root)
    code = """import dataclasses, json, sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
from tools import ci_local_demand as demand, ci_local_pr_job as job
policy = job.parse_policy(demand._read(Path(sys.argv[1]), 8192), sys.argv[2])
snapshot, inputs = demand.current_inputs(policy, Path(sys.argv[3]))
print(json.dumps({'snapshot': dataclasses.asdict(snapshot), 'inputs': dataclasses.asdict(inputs)}))
"""
    try:
        root = _verify_fixed_checkout(record, approved_commit)
        proc = subprocess.run(
            ["/usr/bin/python3", "-I", "-B", "-c", code, str(policy_path), policy.digest, str(work_root)],
            cwd=root, env=job._host_env(), stdin=subprocess.DEVNULL,
            capture_output=True, timeout=180, check=False,
        )
        if proc.returncode or len(proc.stdout) > job._MAX_JSON:
            raise job.JobError("FIXED_RECIPE_MEASUREMENT_UNPROVEN")
        value = parse_json_object(proc.stdout.decode("utf-8"), max_bytes=job._MAX_JSON)
        if set(value) != {"snapshot", "inputs"}:
            raise job.JobError("FIXED_RECIPE_MEASUREMENT_UNPROVEN")
        snapshot = job.Snapshot(**value["snapshot"])
        inputs = ExecutionInputs(**value["inputs"])
        if (snapshot.head != policy.head or not job._match(job._SHA, snapshot.base)
                or not inputs.valid() or _verify_fixed_checkout(record, approved_commit) != root):
            raise job.JobError("FIXED_RECIPE_MEASUREMENT_UNPROVEN")
    except subprocess.SubprocessError:
        raise job.JobError("FIXED_RECIPE_MEASUREMENT_UNPROVEN") from None
    return snapshot, inputs


def _step_plan(policy, policy_path, work_root, state_dir, receipt_dir,
               attempt, observed_sha256, *, now=None,
               selected_attempt=None, selected_sha256=None, bind_candidate=False,
               approved_recipe_commit=None):
    """Read-only plan for the existing fixed sandbox matrix.

    Each version/step has a fresh sandbox and no output dependency on other
    steps. Reuse that fixed recipe contract, not arbitrary workflow steps.
    All measured input dimensions remain mandatory for each guarantee. A
    changed input conservatively invalidates each affected comparison here;
    this is not an authority to skip tests, register retries or pass CI.
    """
    now = datetime.now(timezone.utc) if now is None else now
    if approved_recipe_commit is not None and (
            not bind_candidate or not policy.private or policy.source_roots
            or policy.package_commit is not None or policy.recipe.cli_module is not None
            or selected_attempt is not None or selected_sha256 is not None
            or not job._match(job._SHA, approved_recipe_commit)):
        raise job.JobError("FIXED_RECIPE_PREFLIGHT_SCOPE_REQUIRED")
    witnessed = _witnessed_measurement(
        policy, policy_path, state_dir, work_root, receipt_dir, attempt, observed_sha256,
        now=now, allow_failed_suite=True,
        **({"include_record": True} if approved_recipe_commit is not None else {}),
    )
    receipt, steps = witnessed[:2]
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
    candidate = None
    if approved_recipe_commit is not None:
        snapshot, required = _measure_fixed_inputs(
            policy, policy_path, work_root, witnessed[2], approved_recipe_commit)
        # Only the full-tree unit-only route is admitted for this adapter.
        candidate = {"kind":"LOCAL_MERGE_TREE","head_sha":snapshot.head,"base_sha":snapshot.base,
                     "tree_sha":required.tree_sha,"measured_tree":required.tree_sha,"source_roots":[]}
    elif bind_candidate:
        snapshot, required, candidate = current_inputs(policy, work_root, bind_candidate=True)
    else:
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
            **({} if candidate is None else {"candidate": candidate}),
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


def _read_candidate(policy, snapshot):
    """Keep native candidate freshness separate from the current local tree."""
    pr_url=f"https://api.github.com/repos/{policy.repository}/pulls/{policy.pr}"
    initial=job._native_get(policy,pr_url)
    sha=initial.get("merge_commit_sha")
    endpoint=f"repos/{policy.repository}/git/commits/{sha}" if job._match(job._SHA,sha) else None

    def get(url, headers=None):
        if url==pr_url:
            return initial
        if endpoint is not None and url=="https://api.github.com/"+endpoint:
            return job._native_json(endpoint)
        return job._native_get(policy,url,headers)

    reader=GitHubReader(transport=get)
    if job.read_snapshot(reader,policy)!=snapshot:
        raise job.JobError("CURRENT_CANDIDATE_CHANGED")
    if job._obj(initial.get("base")).get("sha")!=snapshot.base:
        return {"status":"STALE","reason":"CANDIDATE_BASE_STALE"}
    if endpoint is None:
        return {"status":"UNKNOWN","reason":"CURRENT_CANDIDATE_UNAVAILABLE"}
    observation=read_pr_verification(reader,policy.repository,policy.pr)
    candidate=observation.get("candidate",{})
    if (observation.get("status")!="OBSERVED" or observation.get("head_sha")!=snapshot.head
            or observation.get("base_sha")!=snapshot.base
            or candidate.get("status")!="OBSERVED" or candidate.get("kind")!="SYNTHETIC_MERGE"
            or candidate.get("sha")!=sha or not job._match(job._SHA,candidate.get("tree_sha"))):
        return {"status":"UNKNOWN","reason":"CURRENT_CANDIDATE_UNPROVEN"}
    return candidate


def _bind_candidate(policy, snapshot, git_repo, ancestor, measured_tree):
    # The measured projection and full integration candidate have distinct
    # identities. Recompute only the inexpensive full Git merge-tree for a
    # projected recipe; never materialize extra paths or run tests again.
    full_tree=measured_tree
    if policy.source_roots:
        full_tree=job._object_sha(job._git(git_repo,"merge-tree","--write-tree",
            "--merge-base="+ancestor,snapshot.base,snapshot.head))
        if job.project_candidate_tree(git_repo,full_tree,policy.source_roots)!=measured_tree:
            raise job.JobError("CURRENT_CANDIDATE_PROJECTION_MISMATCH")
    return {"kind":"LOCAL_MERGE_TREE","head_sha":snapshot.head,"base_sha":snapshot.base,
            "tree_sha":full_tree,"measured_tree":measured_tree,
            "source_roots":list(policy.source_roots)}


def _native_protection(policy, snapshot):
    """Read positive, current unprotected-branch evidence via GitHub's branch API.

    The protected filter includes branch protection and rulesets. Detailed
    rules endpoints can be plan-restricted; a denied read is not evidence.
    Require both the exact branch and a positive filtered-list observation.
    Bound pagination; a missing row is unknown, never an absence proof.
    """
    branch=job._native_get(policy,f"https://api.github.com/repos/{policy.repository}/branches/main")
    if (branch.get("name")!="main" or job._obj(branch.get("commit")).get("sha")!=snapshot.base
            or branch.get("protected") is not False):
        return "PROTECTED_OR_UNKNOWN"
    protection=branch.get("protection")
    if protection is not None:
        if type(protection) is not dict or ("enabled" in protection and protection["enabled"] is not False):
            return "PROTECTED_OR_UNKNOWN"
        checks=protection.get("required_status_checks")
        if checks is not None and (type(checks) is not dict
                or checks.get("enforcement_level","off")!="off"
                or checks.get("contexts",[])!=[] or checks.get("checks",[])!=[]):
            return "PROTECTED_OR_UNKNOWN"
    for page in range(1,11):
        endpoint=f"repos/{policy.repository}/branches?protected=false&per_page=100&page={page}"
        try:
            proc=subprocess.run([job._GH,"api","--hostname","github.com","--method","GET",
                "-H","Accept: application/vnd.github+json",endpoint,"--jq","{branches: .}"],
                env=job._host_env(),stdin=subprocess.DEVNULL,capture_output=True,timeout=30,check=False)
            if proc.returncode or len(proc.stdout)>job._MAX_JSON:
                return "BRANCH_LIST_UNAVAILABLE"
            rows=parse_json_object(proc.stdout.decode("utf-8"),max_bytes=job._MAX_JSON).get("branches")
        except (ValueError,OSError,RuntimeError,subprocess.SubprocessError):
            return "BRANCH_LIST_UNAVAILABLE"
        if (type(rows) is not list or len(rows)>100
                or any(type(row) is not dict or type(row.get("name")) is not str
                       or not row["name"] or row.get("protected") is not False
                       or not job._match(job._SHA,job._obj(row.get("commit")).get("sha"))
                       for row in rows)):
            return "BRANCH_LIST_UNAVAILABLE"
        if len({row["name"] for row in rows})!=len(rows):
            return "BRANCH_LIST_AMBIGUOUS"
        matches=[row for row in rows if row["name"]=="main"]
        if matches:
            return ("OBSERVED_NO_PROTECTION" if matches[0]["commit"]["sha"]==snapshot.base
                    else "BRANCH_LIST_STALE")
        if len(rows)<100:
            return "UNPROTECTED_MAIN_UNPROVEN"
    return "UNPROTECTED_MAIN_UNPROVEN"

def _native_history(policy):
    """Reuse the existing current-route guard; reject unresolved historical executions.

    Earlier actual failures are not erased by a new launch refusal. Inspect
    only the same fixed workflow/head and all attempts of earlier runs.
    Unknown/truncated history stays HOLD. No new execution or status write.
    """
    suffix=f"actions/workflows/verify.yml/runs?head_sha={policy.head}&event=pull_request&per_page=100"
    try:
        packet=job._native_read(policy,suffix)
        if not job.native_route_inactive(policy):
            return "ACTIVE_OR_UNKNOWN",None
        runs=packet.get("workflow_runs")
        if (type(runs) is not list or not runs or type(packet.get("total_count")) is not int
                or packet["total_count"]!=len(runs) or len(runs)>100
                or any(type(run) is not dict or not job._positive(run.get("id"))
                       or not job._positive(run.get("run_number"))
                       or not job._positive(run.get("run_attempt")) or run["run_attempt"]>100
                       or run.get("head_sha")!=policy.head or run.get("event")!="pull_request"
                       or run.get("path")!=".github/workflows/verify.yml"
                       or not job._repo_matches(run.get("repository"),policy)
                       or run.get("status")!="completed"
                       or run.get("conclusion") not in ("success","failure","cancelled") for run in runs)
                or len({run["id"] for run in runs})!=len(runs)
                or len({run["run_number"] for run in runs})!=len(runs)):
            return "HISTORY_UNKNOWN",None
        latest=max(runs,key=lambda run:run["run_number"])
        if latest["conclusion"]!="failure":
            return "ACTIVE_OR_UNKNOWN",None
        for run in runs:
            # The existing guard already verifies the sole current attempt.
            if run is latest and run["run_attempt"]==1:
                continue
            jobs=job._native_read(policy,f"actions/runs/{run['id']}/jobs?filter=all&per_page=100")
            rows=jobs.get("jobs")
            if (type(rows) is not list or not rows or type(jobs.get("total_count")) is not int
                    or jobs["total_count"]!=len(rows) or len(rows)>100
                    or any(type(row) is not dict or not job._positive(row.get("id"))
                           or row.get("run_id")!=run["id"] or row.get("head_sha")!=policy.head
                           or not job._positive(row.get("run_attempt"))
                           or row["run_attempt"]>run["run_attempt"]
                           or row.get("status")!="completed" for row in rows)
                    or len({row["id"] for row in rows})!=len(rows)
                    or {row["run_attempt"] for row in rows}!=set(range(1,run["run_attempt"]+1))):
                return "HISTORY_UNKNOWN",None
            for row in rows:
                steps=row.get("steps")
                if (row.get("conclusion")=="success" and type(steps) is list and steps
                        and all(type(step) is dict and step.get("status")=="completed"
                                and step.get("conclusion") in ("success","skipped") for step in steps)):
                    continue
                if (row.get("conclusion") in ("failure","cancelled")
                        and "runner_id" in row and row["runner_id"] in (None,0)
                        and "runner_name" in row and row["runner_name"] in (None,"")
                        and steps==[]):
                    continue
                return "PRIOR_EXECUTION_UNRESOLVED",None
        if job._native_read(policy,suffix)!=packet:
            return "HISTORY_CHANGED",None
        return "OBSERVED_PRE_START_REFUSAL",(suffix,packet)
    except (ValueError,TypeError,KeyError,OSError,RuntimeError,subprocess.SubprocessError):
        return "HISTORY_UNKNOWN",None


def operational_preflight(policy,policy_path,work_root,state_dir,receipt_dir,
                          attempt,observed_sha256,*,now=None,
                          selected_attempt=None,selected_sha256=None,approved_recipe_commit=None):
    """Read-only prerequisite evidence; no admission, check or merge grant."""
    if not policy.private:
        raise job.JobError("PRIVATE_FIXED_ROUTE_REQUIRED")
    result={"operational_verification":"HOLD","native_protection":"NOT_OBSERVED",
            "native_route":"NOT_OBSERVED","requires_operational_admission":True,
            "requires_source_revalidation":True,"registration":"NONE","native_ci":False,
            "can_skip_verification":False,"can_authorize_merge":False}
    # Cheap disqualifiers precede Git materialization and archive hashing.
    initial=job.observe_snapshot(policy)
    protection=_native_protection(policy,initial)
    result["native_protection"]=protection
    if protection!="OBSERVED_NO_PROTECTION":
        return result | {"operational_reason":"NATIVE_PROTECTION_OR_RULES_UNPROVEN"}
    native,history=_native_history(policy)
    result["native_route"]=native
    if history is None:
        return result | {"operational_reason":"NATIVE_NON_EXECUTION_UNPROVEN"}
    snapshot,_,plan=_step_plan(policy,policy_path,work_root,state_dir,receipt_dir,
        attempt,observed_sha256,now=now,selected_attempt=selected_attempt,
        selected_sha256=selected_sha256,bind_candidate=True,
        **({"approved_recipe_commit":approved_recipe_commit} if approved_recipe_commit is not None else {}))
    result=plan | result
    if approved_recipe_commit is not None:
        result["approved_recipe_commit"] = approved_recipe_commit
    if snapshot!=initial:
        return result | {"operational_reason":"CURRENT_CANDIDATE_CHANGED"}
    if not result["steps"] or not all(row["action"]=="REUSE_CANDIDATE" for row in result["steps"]):
        return result | {"operational_reason":"REQUIRED_RECIPE_STEPS_UNFULFILLED"}
    result["all_required_recipe_steps_have_reusable_evidence"]=True
    current=_read_candidate(policy,snapshot)
    result["native_candidate"]=current
    if current["status"]!="OBSERVED":
        return result | {"operational_reason":"NATIVE_CANDIDATE_FRESHNESS_UNPROVEN"}
    if current["tree_sha"]!=result["candidate"]["tree_sha"]:
        return result | {"operational_reason":"CURRENT_CANDIDATE_TREE_MISMATCH"}
    if job._native_read(policy,history[0])!=history[1]:
        return result | {"native_route":"HISTORY_CHANGED","operational_reason":"NATIVE_NON_EXECUTION_UNPROVEN"}
    protection=_native_protection(policy,snapshot)
    result["native_protection"]=protection
    if protection!="OBSERVED_NO_PROTECTION":
        return result | {"operational_reason":"NATIVE_PROTECTION_OR_RULES_UNPROVEN"}
    # A PR head can change while the final history/protection requests run.
    # Reuse the authoritative snapshot read; this is not an atomic merge grant.
    if job.observe_snapshot(policy)!=snapshot:
        return result | {"operational_reason":"CURRENT_CANDIDATE_CHANGED"}
    return result | {"operational_verification":"RECIPE_EVIDENCE_CANDIDATE",
                     "operational_reason":"CURRENT_FIXED_RECIPE_AND_NATIVE_OBSERVATIONS"}


def current_inputs(policy: job.Policy, work_root: Path, *, bind_candidate=False):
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
            git_repo,ancestor=new_git,new_ancestor
        if bind_candidate:
            return before,inputs,_bind_candidate(policy,before,git_repo,ancestor,tree)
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
    parser.add_argument("--approved-recipe-commit",
                        help="Independently owner-approved fixed execution commit; preflight only")
    mode=parser.add_mutually_exclusive_group()
    mode.add_argument("--enqueue-if-needed",action="store_true")
    mode.add_argument("--step-plan",action="store_true",
                      help="Read witnessed fixed matrix step decisions without registration")
    mode.add_argument("--retry-missing",action="store_true",
                      help="Protected one-shot retry of missing steps from an equivalent failed suite")
    mode.add_argument("--operational-preflight",action="store_true",
                      help="Read-only candidate and native protection observations; no merge grant")
    args=parser.parse_args(argv)
    try:
        policy=job.parse_policy(_read(args.policy,8192),args.policy_sha256)
        if (args.selected_attempt is not None or args.selected_receipt_sha256 is not None) and (
                not (args.step_plan or args.operational_preflight)
                or args.selected_attempt is None or args.selected_receipt_sha256 is None):
            raise job.JobError("SELECTED_WITNESS_READ_ONLY_REQUIRED")
        if args.approved_recipe_commit is not None and not args.operational_preflight:
            raise job.JobError("FIXED_RECIPE_PREFLIGHT_SCOPE_REQUIRED")
        if args.operational_preflight:
            result=operational_preflight(policy,args.policy,args.work_root,args.state_dir,
                args.receipt_dir,args.observed_attempt,args.observed_receipt_sha256,
                selected_attempt=args.selected_attempt,selected_sha256=args.selected_receipt_sha256,
                **({"approved_recipe_commit":args.approved_recipe_commit}
                   if args.approved_recipe_commit is not None else {}))
        elif args.step_plan:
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
        return 0 if (result.get("registration")!="HOLD"
                     and result.get("operational_verification")!="HOLD") else 2
    except (ValueError,TypeError,KeyError,OSError,RuntimeError) as exc:
        # Preserve the existing fail-closed response. Only the known lock
        # contention code is safe and actionable; never emit exception text.
        reason = ("AUTORUNNER_BUSY" if type(exc) is job.JobError
                  and exc.args == ("AUTORUNNER_BUSY",)
                  else "LOCAL_EVIDENCE_OR_CURRENT_INPUT_UNPROVEN")
        print(json.dumps({"action":"HOLD","reason":reason,"registration":"NONE",
                          "native_ci":False,"can_authorize_merge":False},sort_keys=True))
        return 2


if __name__=="__main__":
    raise SystemExit(main())
