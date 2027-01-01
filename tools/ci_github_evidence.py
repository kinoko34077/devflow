"""Source-scoped, read-only GitHub CI observations for #1121.

Native run/job status and PR candidate identity are distinct observations.
Neither a PR head SHA nor a success conclusion proves a particular checkout,
test recipe, resolved environment or historical PR body. No merge/skip grant.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from typing import Any

from tools.ci_verification_plan import Observation, Requirement, assess_verification
from tools.control_semantic_postmerge_event import validate_pr_owner_metadata_event
from tools.devflow_mcp_core import DevflowMCPError, GitHubReader, normalize_repository
from tools.marker_json import _reject_duplicate_json_keys

_SHA = re.compile(r"[0-9a-f]{40}\Z")


def _sha(value: object) -> bool:
    return isinstance(value, str) and _SHA.fullmatch(value) is not None


def _id(value: object) -> bool:
    return type(value) is int and value > 0


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _repo(value: object, expected: str) -> bool:
    name = _object(value).get("full_name")
    return isinstance(name, str) and name.casefold() == expected.casefold()


def _read_failure(reason: str) -> dict:
    return {"status": "UNKNOWN", "reason": reason}


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=True, sort_keys=True,
                                     separators=(",", ":")).encode("ascii")).hexdigest()


def read_pr_verification(reader: GitHubReader, repository: str, number: int,
                         *, include_source_identity: bool = False,
                         include_historical_candidate: bool = False) -> dict:
    """Recheck current metadata cheaply; read the candidate tree separately."""
    repository = normalize_repository(repository)
    try:
        pr = reader.get_pull_request(repository, number)
    except DevflowMCPError:
        return _read_failure("PR_READ_UNAVAILABLE")
    base = _object(pr.get("base"))
    head = _object(pr.get("head"))
    base_repo = _object(base.get("repo"))
    ref = f"https://github.com/{repository}/pull/{number}"
    if (not _id(pr.get("number")) or pr["number"] != number
            or pr.get("html_url") != ref or not _repo(base_repo, repository)
            or not _sha(base.get("sha")) or not _sha(head.get("sha"))):
        return _read_failure("PR_IDENTITY_UNPROVEN")

    # This evaluates today's PR body, not a previous event's metadata.
    body = pr.get("body")
    default_branch = base_repo.get("default_branch")
    if (body is not None and not isinstance(body, str)) or not _text(base.get("ref")) or not _text(default_branch):
        metadata = _read_failure("PR_METADATA_INPUT_UNKNOWN")
    else:
        event = {
            "repository": {"full_name": repository, "default_branch": default_branch},
            "pull_request": {"body": body, "base": {"ref": base["ref"]}},
        }
        metadata = validate_pr_owner_metadata_event(event, repository)
        metadata["input_digest"] = _digest(event)
        metadata["source_ref"] = ref

    result = {
        "status": "OBSERVED",
        "source_ref": ref,
        "repository": repository,
        "pr_number": number,
        "head_sha": head["sha"],
        "base_sha": base["sha"],
        "metadata": metadata,
        "candidate": _read_failure("CANDIDATE_IDENTITY_UNPROVEN"),
        "tested_tree": None,
        "requires_source_revalidation": True,
    }
    if include_source_identity:
        result["source_identity"] = {
            "head_ref": head.get("ref"), "head_repository_id": _object(head.get("repo")).get("id"),
            "base_ref": base.get("ref"), "base_repository_id": base_repo.get("id"),
        }
    merged = pr.get("merged")
    state = pr.get("state")
    candidate_sha = pr.get("merge_commit_sha")
    kind = ("MERGED_COMMIT" if state == "closed" and merged is True
            else "SYNTHETIC_MERGE" if state == "open" and merged is False else None)
    if kind is None or not _sha(candidate_sha):
        return result
    try:
        commit = reader.get_git_commit(repository, candidate_sha)
    except DevflowMCPError:
        result["candidate"] = _read_failure("CANDIDATE_READ_UNAVAILABLE")
        return result
    tree = _object(commit.get("tree")).get("sha")
    if commit.get("sha") != candidate_sha or not _sha(tree):
        return result
    if kind == "SYNTHETIC_MERGE":
        parents = commit.get("parents")
        if (not isinstance(parents, list) or
                [_object(parent).get("sha") for parent in parents] != [base["sha"], head["sha"]]):
            result["candidate"] = _read_failure("CANDIDATE_PARENT_MISMATCH")
            # After main advances GitHub can rebuild the merge ref on the new
            # base while the PR still reports the old one. The old tree is then
            # only known from the native run's own checkout.
            if (include_historical_candidate and isinstance(parents, list) and len(parents) == 2
                    and _object(parents[1]).get("sha") == head["sha"]):
                try:
                    live_base = reader.get_branch_head(repository, base.get("ref"))
                except DevflowMCPError:
                    return result
                if live_base != base["sha"] and _object(parents[0]).get("sha") == live_base:
                    result["live_base_sha"] = live_base
                    result["candidate"] = _read_failure("CANDIDATE_BASE_STALE")
                    result["historical_candidate"] = {
                        "status": "OBSERVED", "kind": kind, "regenerated": True}
            return result
        # GitHub's PR base snapshot and merge ref can both be stale after
        # main advances. Compare the actual target branch before presenting
        # a synthetic candidate as current; do not refresh a historical merge.
        try:
            live_base = reader.get_branch_head(repository, base.get("ref"))
        except DevflowMCPError:
            result["candidate"] = _read_failure("LIVE_BASE_HEAD_UNAVAILABLE")
            return result
        result["live_base_sha"] = live_base
        if live_base != base["sha"]:
            result["candidate"] = _read_failure("CANDIDATE_BASE_STALE")
            if include_historical_candidate and _sha(live_base):
                # The exact old synthetic tree is historical only. Never
                # present it under candidate (the current-merge observation).
                result["historical_candidate"] = {
                    "status": "OBSERVED", "kind": kind, "sha": candidate_sha,
                    "tree_sha": tree,
                    "source_ref": f"https://github.com/{repository}/commit/{candidate_sha}",
                }
            return result
    result["candidate"] = {
        "status": "OBSERVED", "kind": kind, "sha": candidate_sha, "tree_sha": tree,
        "source_ref": f"https://github.com/{repository}/commit/{candidate_sha}",
    }
    return result


def _canonical_source_scope(paths: tuple[str, ...]) -> tuple[str, ...] | None:
    def valid_path(path: object) -> bool:
        return isinstance(path, str) and bool(path) and (
            path == "." or (
                not any(ord(c) < 32 or ord(c) == 127 or c == "\\" for c in path)
                and all(part not in ("", ".", "..") for part in path.split("/"))
                and re.match(r"^[A-Za-z]:", path) is None
            )
        )

    if type(paths) is not tuple or not paths or not all(valid_path(path) for path in paths):
        return None
    selected = []
    for path in sorted(set(paths)):
        if "." in selected or any(path.startswith(parent + "/") for parent in selected):
            continue
        selected.append(path)
    return (".",) if "." in selected else tuple(selected)


def bind_execution_source_scope(policy_sha256: str, paths: tuple[str, ...]) -> str:
    """Bind measured protected policy bytes to its canonical source scope.

    Both the collector and the requirement owner must measure the underlying
    policy independently. This hash is not receipt authentication or proof
    that the selected scope is complete.
    """
    selected = _canonical_source_scope(paths)
    if (selected is None or not isinstance(policy_sha256, str)
            or re.fullmatch(r"[0-9a-f]{64}", policy_sha256) is None):
        raise ValueError("EXECUTION_SOURCE_SCOPE_INVALID")
    return _digest({"schema": "execution-scoped-policy.v1",
                    "policy_sha256": policy_sha256, "paths": selected})


def read_scoped_tree_identity(reader: GitHubReader, repository: str, commit_sha: str,
                              paths: tuple[str, ...]) -> dict:
    """Observe an owner-selected, closed source scope from exact Git objects.

    A subtree SHA already identifies all descendants: never traverse them
    merely to compare unchanged content. Missing paths are distinct from
    present paths; an incomplete or invalid tree is unknown, never absent.
    A caller must establish that the scope covers all relevant source inputs
    (including indirect dependencies) and separately measure the recipe,
    environment, dependency, policy and trusted execution receipt. This is
    only a source identity, not a verified or authorized skip.
    """
    def unknown(reason: str) -> dict:
        return _read_failure(reason) | {
            "scope_sha256": None, "can_skip_verification": False,
            "requires_source_revalidation": True,
        }

    selected = _canonical_source_scope(paths)
    if not _sha(commit_sha) or selected is None:
        return unknown("SOURCE_SCOPE_INVALID")
    repository = normalize_repository(repository)
    try:
        commit = reader.get_git_commit(repository, commit_sha)
    except DevflowMCPError:
        return unknown("SOURCE_SCOPE_COMMIT_UNAVAILABLE")
    root = _object(commit.get("tree")).get("sha")
    if commit.get("sha") != commit_sha or not _sha(root):
        return unknown("SOURCE_SCOPE_TREE_UNPROVEN")

    mode_types = {"040000": "tree", "100644": "blob", "100755": "blob",
                  "120000": "blob", "160000": "commit"}
    cache = {}

    def tree_entries(sha: str) -> dict:
        if sha not in cache:
            raw = reader.get_git_tree(repository, sha)
            rows = raw.get("tree")
            if raw.get("sha") != sha or raw.get("truncated") is not False or not isinstance(rows, list):
                raise ValueError("incomplete Git tree")
            entries = {}
            for row in rows:
                row = _object(row)
                name, mode, kind, oid = (row.get(k) for k in ("path", "mode", "type", "sha"))
                if (not isinstance(name, str) or not name or "/" in name or chr(0) in name
                        or name in (".", "..") or name in entries
                        or not isinstance(mode, str) or mode not in mode_types
                        or mode_types[mode] != kind or not _sha(oid)):
                    raise ValueError("invalid Git tree entry")
                entries[name] = {"mode": mode, "type": kind, "sha": oid}
            cache[sha] = entries
        return cache[sha]

    observations = []
    try:
        for path in selected:
            if path == ".":
                observations.append({"path": path, "present": True,
                                     "mode": "040000", "type": "tree", "sha": root})
                continue
            node = root
            parts = path.split("/")
            for i, part in enumerate(parts):
                entry = tree_entries(node).get(part)
                if entry is None:
                    observations.append({"path": path, "present": False})
                    break
                if i == len(parts) - 1:
                    observations.append({"path": path, "present": True, **entry})
                    break
                if entry["type"] != "tree":
                    # A file/symlink/gitlink is not a directory. Preserve this
                    # distinct known obstruction rather than treating it as a
                    # missing path or following it into external content.
                    observations.append({"path": path, "present": False,
                                         "blocked_by": "/".join(parts[:i + 1]), **entry})
                    break
                node = entry["sha"]
    except (DevflowMCPError, ValueError):
        return unknown("SOURCE_SCOPE_ENTRIES_UNAVAILABLE")
    return {
        "status": "OBSERVED", "repository": repository, "commit_sha": commit_sha,
        "tree_sha": root, "entries": observations,
        "scope_sha256": _digest(observations),
        "can_skip_verification": False, "requires_source_revalidation": True,
    }


def _run_identity(run: dict, repository: str, run_id: int) -> dict | None:
    if (not _id(run.get("id")) or run["id"] != run_id
            or not _repo(run.get("repository"), repository)
            or not _id(run.get("workflow_id")) or not _id(run.get("run_attempt"))
            or not _sha(run.get("head_sha")) or not _text(run.get("path"))
            or not _text(run.get("event")) or not _text(run.get("status"))):
        return None
    # Identity is limited to this native record, not the execution environment.
    repository_id = _object(run.get("repository")).get("id")
    head_repository_id = _object(run.get("head_repository")).get("id")
    return {key: run[key] for key in (
        "id", "workflow_id", "run_attempt", "head_sha", "path", "event", "status",
    )} | {
        "conclusion": run.get("conclusion"),
        "repository_id": repository_id if _id(repository_id) else None,
        "head_repository_id": head_repository_id if _id(head_repository_id) else None,
        "head_branch": run.get("head_branch"),
    }


def _outcome(record: dict) -> str:
    status = record.get("status")
    if status == "completed":
        conclusion = record.get("conclusion")
        return conclusion if _text(conclusion) else "unknown"
    return status if status in ("queued", "in_progress") else "unknown"


def _native_decision(repository: str, guarantee: str, identity: dict, outcome: str,
                     source_ref: str, now: datetime) -> dict:
    requirement = Requirement(repository, guarantee, {k: str(v) for k, v in identity.items()})
    return asdict(assess_verification(
        requirement, (Observation(requirement, outcome, source_ref, None),), now=now,
    ))


def read_run_verification(reader: GitHubReader, repository: str, run_id: int,
                          *, include_steps: bool = False) -> dict:
    """Observe one run and its current job attempts without claiming code equivalence."""
    repository = normalize_repository(repository)
    try:
        run = reader.get_action_run(repository, run_id)
    except DevflowMCPError:
        return _read_failure("RUN_READ_UNAVAILABLE")
    identity = _run_identity(run, repository, run_id)
    if identity is None:
        return _read_failure("RUN_IDENTITY_UNPROVEN")
    return _read_run_jobs(reader, repository, run_id, run, identity, include_steps=include_steps)


def _read_run_jobs(reader: GitHubReader, repository: str, run_id: int,
                   run: dict, identity: dict, *, include_steps: bool = False) -> dict:
    """Use a validated native run observation; re-read the exact run after jobs."""
    source = f"https://github.com/{repository}/actions/runs/{run_id}"
    result = {
        "status": "OBSERVED",
        "repository": repository,
        "source_ref": source,
        "run": identity,
        "event_head_tree": None,
        "tested_tree": None,
        "code_equivalence": _read_failure("EXECUTION_IDENTITY_UNPROVEN"),
        "jobs": [],
        "job_coverage": "UNKNOWN",
        "requires_source_revalidation": True,
    }
    head_commit = _object(run.get("head_commit"))
    if head_commit.get("id") == identity["head_sha"] and _sha(head_commit.get("tree_id")):
        result["event_head_tree"] = head_commit["tree_id"]
    try:
        packet = reader.get_latest_action_jobs(repository, run_id)
        # Resolve the current attempt across the non-atomic jobs read.
        current = reader.get_action_run(repository, run_id)
    except DevflowMCPError:
        result["status"] = "PARTIAL"
        result["reason"] = "JOB_OR_REVALIDATION_READ_UNAVAILABLE"
        return result
    if _run_identity(current, repository, run_id) != identity:
        result["status"] = "PARTIAL"
        result["reason"] = "RUN_CHANGED_DURING_READ"
        return result

    now = datetime.now(timezone.utc)
    run_key = {k: identity[k] for k in ("id", "workflow_id", "run_attempt", "head_sha", "path", "event")}
    result["native_run_decision"] = _native_decision(
        repository, "native-workflow-run-result", run_key, _outcome(run), source, now,
    )
    jobs = packet.get("jobs")
    count = packet.get("total_count")
    if not isinstance(jobs, list) or type(count) is not int or count < len(jobs):
        result["status"] = "PARTIAL"
        result["reason"] = "JOB_PACKET_INVALID"
        return result
    if count != len(jobs):
        # One bounded page is not a complete latest-job inventory.
        result["status"] = "PARTIAL"
        result["reason"] = "JOB_PAGE_INCOMPLETE"
        return result

    seen = set()
    rows = []
    for job in jobs:
        job = _object(job)
        job_id = job.get("id")
        attempt = job.get("run_attempt")
        if (not _id(job_id) or job_id in seen or type(job.get("run_id")) is not int
                or job["run_id"] != run_id or job.get("head_sha") != identity["head_sha"]
                or not _id(attempt) or attempt > identity["run_attempt"]
                or not _text(job.get("name")) or not _text(job.get("status"))):
            result["status"] = "PARTIAL"
            result["reason"] = "JOB_IDENTITY_UNPROVEN"
            return result
        seen.add(job_id)
        job_source = f"{source}/job/{job_id}"
        rows.append({
            "id": job_id, "name": job["name"], "attempt": attempt,
            "status": job["status"], "conclusion": job.get("conclusion"),
            "source_ref": job_source,
            "native_decision": _native_decision(
                repository, "native-workflow-job-result",
                run_key | {"job_id": job_id, "job_attempt": attempt},
                _outcome(job), job_source, now,
            ),
        })
        if include_steps:
            rows[-1]["steps"] = job.get("steps")
    result["jobs"] = rows
    if include_steps:
        result["pull_requests"] = run.get("pull_requests")
    result["job_coverage"] = "COMPLETE_PAGE"
    return result



def read_run_artifact_observation(
    reader: GitHubReader, repository: str, run_id: int, name: str, *, now: datetime,
    include_steps: bool = False,
) -> dict:
    """Observe one current native artifact without inferring tested bytes or job provenance.

    Artifact metadata identifies a run, not the creating job/attempt or checkout.
    A protected consumer must independently bind those, authenticate the reviewed
    producer recipe, verify the downloaded bytes and current target inputs, and
    enforce its existing publication gate. This is not a reuse/skip receipt.
    """
    def unknown(reason: str) -> dict:
        return {
            "status": "UNKNOWN", "reason": reason, "artifact": None,
            "tested_tree": None, "can_skip_verification": False,
            "can_authorize_publication": False, "requires_source_revalidation": True,
        }

    if (not _id(run_id) or not _text(name) or not isinstance(now, datetime)
            or now.utcoffset() is None):
        return unknown("ARTIFACT_LOOKUP_IDENTITY_INVALID")
    repository = normalize_repository(repository)
    native = read_run_verification(reader, repository, run_id, include_steps=include_steps)
    if native.get("status") != "OBSERVED" or native.get("job_coverage") != "COMPLETE_PAGE":
        return unknown("ARTIFACT_RUN_EVIDENCE_UNKNOWN")
    run = native["run"]
    if _outcome(run) != "success":
        return unknown("ARTIFACT_RUN_NOT_SUCCESSFUL")
    if (not _id(run["repository_id"]) or not _id(run["head_repository_id"])
            or not _text(run["head_branch"])):
        return unknown("ARTIFACT_RUN_IDENTITY_UNKNOWN")
    try:
        packet = reader.get_action_run_artifacts(repository, run_id, name)
        current = reader.get_action_run(repository, run_id)
    except DevflowMCPError:
        return unknown("ARTIFACT_READ_UNAVAILABLE")
    if (_run_identity(current, repository, run_id) != run
            or (include_steps and current.get("pull_requests") != native.get("pull_requests"))):
        return unknown("ARTIFACT_RUN_CHANGED_DURING_READ")
    records = packet.get("artifacts")
    count = packet.get("total_count")
    if type(count) is not int or count != 1 or not isinstance(records, list) or len(records) != 1:
        return unknown("ARTIFACT_NOT_UNIQUE_OR_UNAVAILABLE")
    artifact = _object(records[0])
    owner = _object(artifact.get("workflow_run"))
    if (not _id(artifact.get("id")) or artifact.get("name") != name
            or not _id(artifact.get("size_in_bytes"))
            or any(not _id(owner.get(key)) for key in ("id", "repository_id", "head_repository_id"))
            or (owner["id"], owner["repository_id"], owner["head_repository_id"],
                owner.get("head_branch"), owner.get("head_sha")) != (
                run_id, run["repository_id"], run["head_repository_id"],
                run["head_branch"], run["head_sha"])):
        return unknown("ARTIFACT_NATIVE_IDENTITY_MISMATCH")
    digest = artifact.get("digest")
    if not isinstance(digest, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is None:
        return unknown("ARTIFACT_DIGEST_UNAVAILABLE")
    expiry = artifact.get("expires_at")
    try:
        expires = datetime.fromisoformat(expiry.replace("Z", "+00:00")) if isinstance(expiry, str) else None
    except ValueError:
        expires = None
    if (artifact.get("expired") is not False or expires is None
            or expires.utcoffset() is None or expires <= now):
        return unknown("ARTIFACT_EXPIRED_OR_EXPIRY_UNKNOWN")
    return {
        "status": "OBSERVED", "reason": "NATIVE_ARTIFACT_METADATA_ONLY",
        "repository": repository, "run": run,
        "artifact": {
            "id": artifact["id"], "name": name, "digest": digest,
            "size_in_bytes": artifact["size_in_bytes"], "expires_at": expiry,
            "created_at": artifact.get("created_at"),
            "source_ref": f"https://github.com/{repository}/actions/runs/{run_id}/artifacts/{artifact['id']}",
        },
        "tested_tree": None, "can_skip_verification": False,
        "can_authorize_publication": False, "requires_source_revalidation": True,
    } | ({"jobs": native["jobs"], "pull_requests": native.get("pull_requests")} if include_steps else {})


@dataclass(frozen=True)
class ArtifactProducer:
    """Approved producer recipe supplied by a protected caller, never PR JSON.

    The policy owner verifies the recipe actually tests the saved site, uses
    the explicit event checkout and has a single intended artifact producer.
    A workflow blob hash by itself does not constitute that approval.
    """
    repository_id: int
    branch: str
    workflow_id: int
    workflow_path: str
    workflow_blob_sha: str
    job_name: str
    checkout_prefix: str
    upload_prefix: str
    artifact_name: str

    def valid(self) -> bool:
        return (_id(self.repository_id) and _id(self.workflow_id)
                and _sha(self.workflow_blob_sha)
                and all(_text(v) for v in (self.branch, self.workflow_path, self.job_name,
                                           self.checkout_prefix, self.upload_prefix, self.artifact_name))
                and self.checkout_prefix != self.upload_prefix)


def parse_retained_artifact_request(packet: object) -> tuple[str, ArtifactProducer]:
    """Parse caller-declared inputs for an advisory read, not policy admission."""
    if type(packet) is not dict or set(packet) != {"target_sha", "producer"} or not _sha(packet["target_sha"]):
        raise ValueError("INVALID_CI_ARTIFACT_REQUEST")
    raw = packet["producer"]
    if type(raw) is not dict or set(raw) != set(ArtifactProducer.__dataclass_fields__):
        raise ValueError("INVALID_CI_ARTIFACT_REQUEST")
    producer = ArtifactProducer(**raw)
    if not producer.valid():
        raise ValueError("INVALID_CI_ARTIFACT_REQUEST")
    return packet["target_sha"], producer


def _native_time(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else None
    except ValueError:
        return None
    return parsed if parsed is not None and parsed.utcoffset() is not None else None


def read_retained_artifact_candidate(
    reader: GitHubReader, repository: str, pr_number: int, target_sha: str,
    run_id: int, producer: ArtifactProducer, *, now: datetime,
) -> dict:
    """Compare a saved artifact's source tree with an exact target candidate.

    This reuses native evidence and the existing guarantee comparator; it
    never grants a skip, merge or deployment. A protected consumer must
    authenticate producer approval, preserve formal review/native gates,
    verify the downloaded bytes against the returned digest, and revalidate
    the current target before use. Open PRs are observation-only.
    """
    def unknown(reason: str) -> dict:
        return {
            "status": "UNKNOWN", "reason": reason, "artifact": None,
            "decision": {"action": "HOLD", "reason": reason, "evidence_refs": ()},
            "can_skip_verification": False, "can_authorize_publication": False,
            "requires_source_revalidation": True,
        }

    if (not isinstance(producer, ArtifactProducer) or not _id(pr_number)
            or not _id(run_id) or not _sha(target_sha)
            or not producer.valid()
            or not isinstance(now, datetime) or now.utcoffset() is None):
        return unknown("ARTIFACT_PRODUCER_REQUIREMENT_INVALID")
    repository = normalize_repository(repository)
    pr = read_pr_verification(reader, repository, pr_number, include_source_identity=True)
    candidate = _object(pr.get("candidate"))
    if (pr.get("status") != "OBSERVED" or candidate.get("status") != "OBSERVED"
            or candidate.get("sha") != target_sha or not _sha(candidate.get("tree_sha"))):
        return unknown("ARTIFACT_TARGET_UNPROVEN")
    if candidate["kind"] == "MERGED_COMMIT":
        try:
            if reader.get_branch_head(repository, producer.branch) != target_sha:
                return unknown("ARTIFACT_TARGET_NOT_CURRENT")
        except DevflowMCPError:
            return unknown("ARTIFACT_TARGET_HEAD_UNAVAILABLE")

    saved = read_run_artifact_observation(reader, repository, run_id,
                                          producer.artifact_name, now=now, include_steps=True)
    if saved.get("status") != "OBSERVED":
        return unknown(saved.get("reason", "ARTIFACT_EVIDENCE_UNKNOWN"))
    run = saved["run"]
    if (run["event"], run["repository_id"], run["head_repository_id"],
            run["head_sha"], run["workflow_id"], run["path"]) != (
            "pull_request", producer.repository_id, producer.repository_id,
            pr["head_sha"], producer.workflow_id, producer.workflow_path):
        return unknown("ARTIFACT_PRODUCER_RUN_MISMATCH")
    source = _object(pr.get("source_identity"))
    if (source.get("head_ref") != run["head_branch"]
            or source.get("base_ref") != producer.branch
            or any(not _id(source.get(k)) or source[k] != producer.repository_id
                   for k in ("head_repository_id", "base_repository_id"))):
        return unknown("ARTIFACT_PR_SOURCE_IDENTITY_MISMATCH")
    associations = saved.get("pull_requests")
    if associations == [] and candidate["kind"] == "MERGED_COMMIT":
        # GitHub can remove the run's PR association after merge. Do not
        # re-run tests for that metadata change alone. The canonical merged
        # PR, exact same-repository head/ref, historical base and checkout
        # parents below still bind the retained output to the target tree.
        # Unknown/malformed or contradictory associations never use this path.
        historical_base = pr["base_sha"]
        association_source = "MERGED_PR_SOURCE_IDENTITY"
    else:
        links = [x for x in associations if isinstance(x, dict) and x.get("number") == pr_number] if isinstance(associations, list) else []
        if len(links) != 1:
            return unknown("ARTIFACT_PR_ASSOCIATION_UNPROVEN")
        head, base = _object(links[0].get("head")), _object(links[0].get("base"))
        if (head.get("sha") != run["head_sha"] or base.get("ref") != producer.branch
                or not _sha(base.get("sha"))
                or any(not _id(_object(x.get("repo")).get("id"))
                       or _object(x.get("repo")).get("id") != producer.repository_id for x in (head, base))):
            return unknown("ARTIFACT_PR_ASSOCIATION_MISMATCH")
        historical_base = base["sha"]
        association_source = "RUN_PR_ASSOCIATION"
    jobs = [job for job in saved["jobs"] if job["name"] == producer.job_name]
    if (len(jobs) != 1 or jobs[0]["attempt"] != run["run_attempt"]
            or _outcome(jobs[0]) != "success" or not isinstance(jobs[0].get("steps"), list)):
        return unknown("ARTIFACT_PRODUCER_JOB_UNPROVEN")
    job = jobs[0]
    steps = [_object(step) for step in job["steps"]]
    checkout = [step for step in steps if str(step.get("name", "")).startswith(producer.checkout_prefix)]
    upload = [step for step in steps if str(step.get("name", "")).startswith(producer.upload_prefix)]
    if (len(checkout) != 1 or len(upload) != 1
            or any(_outcome(step) != "success" or not _id(step.get("number"))
                   for step in (checkout[0], upload[0]))
            or checkout[0]["number"] >= upload[0]["number"]):
        return unknown("ARTIFACT_PRODUCER_STEPS_UNPROVEN")
    checkout_sha = checkout[0]["name"][len(producer.checkout_prefix):]
    if not _sha(checkout_sha) or upload[0]["name"] != producer.upload_prefix + checkout_sha:
        return unknown("ARTIFACT_CHECKOUT_UPLOAD_MISMATCH")
    artifact = saved["artifact"]
    start, end, created = map(_native_time, (
        upload[0].get("started_at"), upload[0].get("completed_at"), artifact["created_at"]))
    if start is None or end is None or created is None or not start <= created <= end:
        return unknown("ARTIFACT_UPLOAD_ATTEMPT_UNPROVEN")
    try:
        if candidate["kind"] == "SYNTHETIC_MERGE" and checkout_sha == target_sha:
            tree = candidate["tree_sha"]
            parents = [pr["base_sha"], pr["head_sha"]]
        else:
            commit = reader.get_git_commit(repository, checkout_sha)
            tree = _object(commit.get("tree")).get("sha")
            raw_parents = commit.get("parents")
            parents = [_object(p).get("sha") for p in raw_parents] if isinstance(raw_parents, list) else []
            if commit.get("sha") != checkout_sha:
                return unknown("ARTIFACT_CHECKOUT_UNPROVEN")
        if not _sha(tree) or parents != [historical_base, run["head_sha"]]:
            return unknown("ARTIFACT_CHECKOUT_UNPROVEN")
        workflow = reader.get_file(repository, producer.workflow_path, ref=checkout_sha)
    except DevflowMCPError:
        return unknown("ARTIFACT_CHECKOUT_OR_RECIPE_UNAVAILABLE")
    if not workflow or not _sha(workflow.get("sha")):
        return unknown("ARTIFACT_RECIPE_UNPROVEN")
    # Compare just the saved-output guarantee, not a new execution environment.
    guarantee = "retained-artifact:" + producer.artifact_name
    required = Requirement(repository, guarantee, {
        "tree_sha": candidate["tree_sha"], "workflow_blob_sha": producer.workflow_blob_sha})
    observed = Requirement(repository, guarantee, {
        "tree_sha": tree, "workflow_blob_sha": workflow["sha"]})
    decision = assess_verification(required, (
        Observation(observed, "success", artifact["source_ref"], _native_time(artifact["expires_at"])),
    ), now=now)
    return {
        "status": "OBSERVED", "candidate_kind": candidate["kind"],
        "pr_association_source": association_source,
        "target_sha": target_sha, "target_tree": candidate["tree_sha"],
        "checkout_sha": checkout_sha, "source_tree": tree,
        "artifact": artifact, "job_source_ref": job["source_ref"],
        "decision": asdict(decision),
        "can_skip_verification": False, "can_authorize_publication": False,
        "requires_source_revalidation": True,
    }


@dataclass(frozen=True)
class NativeCandidateProducer:
    """Reviewed native recipe selected by the trusted policy owner.

    This identifies only the historical candidate-check observation, not
    the full execution environment or an authenticated execution receipt.
    """
    repository_id: int
    branch: str
    workflow_id: int
    workflow_path: str
    workflow_blob_sha: str
    checkout_prefix: str
    required_jobs: tuple[tuple[str, tuple[str, ...]], ...]

    def valid(self) -> bool:
        if (not _id(self.repository_id) or not _id(self.workflow_id)
                or not _sha(self.workflow_blob_sha)
                or not all(_text(v) for v in (
                    self.branch, self.workflow_path, self.checkout_prefix))
                or type(self.required_jobs) is not tuple or not self.required_jobs):
            return False
        names = set()
        for entry in self.required_jobs:
            if type(entry) is not tuple or len(entry) != 2:
                return False
            name, steps = entry
            if (not _text(name) or name in names or type(steps) is not tuple
                    or not steps or not all(_text(step) for step in steps)
                    or len(set(steps)) != len(steps)
                    or any(step.startswith(self.checkout_prefix) for step in steps)):
                return False
            names.add(name)
        return True


def parse_native_candidate_request(packet: object) -> NativeCandidateProducer:
    """Parse a declared read-only producer, not evidence of its approval."""
    if type(packet) is not dict or set(packet) != {"producer"}:
        raise ValueError("INVALID_CI_CANDIDATE_REQUEST")
    raw = packet["producer"]
    if type(raw) is not dict or set(raw) != set(NativeCandidateProducer.__dataclass_fields__):
        raise ValueError("INVALID_CI_CANDIDATE_REQUEST")
    jobs = raw["required_jobs"]
    if (type(jobs) is not list or not jobs or
            any(type(job) is not list or len(job) != 2 or type(job[1]) is not list
                for job in jobs)):
        raise ValueError("INVALID_CI_CANDIDATE_REQUEST")
    producer = NativeCandidateProducer(**(raw | {
        "required_jobs": tuple((job[0], tuple(job[1])) for job in jobs),
    }))
    if not producer.valid():
        raise ValueError("INVALID_CI_CANDIDATE_REQUEST")
    return producer


# Repository-specific data, read from the caller's protected base Git object.
# No consumer-specific judgment implementation or API scope is embedded here.
_PRODUCER_PATH = ".devflow/native-ci-producer.json"
_RECIPE_PATH = re.compile(r"\.github/workflows/[A-Za-z0-9_-][A-Za-z0-9_.-]*\.ya?ml\Z")
_PRODUCER_LIMIT = 64 * 1024


def _decode_native_object(raw: bytes) -> dict:
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=lambda pairs:
                       _reject_duplicate_json_keys(pairs, label="native admission"))
    if type(value) is not dict:
        raise ValueError("Invalid native admission object")
    return value


def _git_base(root: Path, *args: str) -> bytes:
    # Read-only Git object inspection; ignore caller Git directory overrides.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_TERMINAL_PROMPT="0")
    return subprocess.check_output(
        ["git", "--no-replace-objects", "-C", str(root), *args],
        env=env, stderr=subprocess.DEVNULL, timeout=10,
    )


def _git_blob(root: Path, path: str) -> str:
    blob = _git_base(root, "rev-parse", "--verify", "HEAD:" + path).decode("ascii").strip()
    if not _sha(blob) or _git_base(root, "cat-file", "-t", blob).strip() != b"blob":
        raise ValueError("Tracked native recipe blob unavailable")
    return blob


class NativeProducerInputError(ValueError):
    """Fixed read-only protected-base source refusal reason."""


def read_reviewed_native_producer(root: Path, *, base_sha: str, repository_id: int,
                                  branch: str) -> tuple[NativeCandidateProducer, str]:
    """Read the one reviewed native producer descriptor/recipe from base Git.

    Both the native metadata gate and authorized management observation use
    this same loader. A caller must separately establish base authority.
    Neither the working checkout contents nor PR input selects the recipe.
    """
    try:
        if (not isinstance(root, Path) or not root.is_absolute()
                or root.resolve(strict=True) != root or not root.is_dir()
                or not _sha(base_sha) or not _id(repository_id) or not _text(branch)):
            raise NativeProducerInputError("BASE_CHECKOUT_UNPROVEN")
        checkout = _git_base(root, "rev-parse", "--verify", "HEAD").decode("ascii").strip()
        top = Path(_git_base(root, "rev-parse", "--show-toplevel").decode("utf-8").strip()).resolve()
        if checkout != base_sha or top != root:
            raise NativeProducerInputError("BASE_CHECKOUT_UNPROVEN")
        descriptor_blob = _git_blob(root, _PRODUCER_PATH)
        size = int(_git_base(root, "cat-file", "-s", descriptor_blob).strip())
        if not 0 < size <= _PRODUCER_LIMIT:
            raise NativeProducerInputError("PRODUCER_DECLARATION_INVALID")
        descriptor = _decode_native_object(_git_base(root, "cat-file", "blob", descriptor_blob))
        if set(descriptor) != set(NativeCandidateProducer.__dataclass_fields__) - {"workflow_blob_sha"}:
            raise NativeProducerInputError("PRODUCER_DECLARATION_INVALID")
        path = descriptor.get("workflow_path")
        if type(path) is not str or _RECIPE_PATH.fullmatch(path) is None:
            raise NativeProducerInputError("PRODUCER_DECLARATION_INVALID")
        blob = _git_blob(root, path)
        producer = parse_native_candidate_request({"producer": descriptor | {"workflow_blob_sha": blob}})
        if producer.branch != branch or producer.repository_id != repository_id:
            raise NativeProducerInputError("PRODUCER_DECLARATION_INVALID")
        return producer, descriptor_blob
    except NativeProducerInputError:
        raise
    except (OSError, ValueError, TypeError, RecursionError, DevflowMCPError, subprocess.SubprocessError) as exc:
        raise NativeProducerInputError("PROTECTED_BASE_INPUT_UNAVAILABLE") from exc


def _latest_native_candidate_run(
    reader: GitHubReader, repository: str, head_sha: str, head_ref: str,
    producer: NativeCandidateProducer,
) -> tuple[dict | None, dict | None, str | None]:
    """Resolve the latest complete native run inventory without a stale fallback."""
    try:
        packet = reader.get_fixed_pr_workflow_runs(
            repository, producer.workflow_id, head_sha, head_ref)
    except DevflowMCPError:
        return None, None, "NATIVE_CANDIDATE_RUNS_UNAVAILABLE"
    rows = packet.get("workflow_runs")
    count = packet.get("total_count")
    if type(count) is not int or not isinstance(rows, list) or count != len(rows):
        return None, None, "NATIVE_CANDIDATE_RUNS_INCOMPLETE"
    if not rows:
        return None, None, "NATIVE_CANDIDATE_RUN_MISSING"
    numbered = {}
    for raw in rows:
        raw = _object(raw)
        run_id, sequence = raw.get("id"), raw.get("run_number")
        identity = _run_identity(raw, repository, run_id)
        if (identity is None or not _id(sequence) or sequence in numbered
                or (identity["event"], identity["repository_id"],
                    identity["head_repository_id"], identity["head_sha"],
                    identity["head_branch"], identity["workflow_id"], identity["path"]) != (
                    "pull_request", producer.repository_id, producer.repository_id,
                    head_sha, head_ref, producer.workflow_id,
                    producer.workflow_path)):
            return None, None, "NATIVE_CANDIDATE_RUN_IDENTITY_MISMATCH"
        numbered[sequence] = (raw, identity)
    raw, identity = numbered[max(numbered)]
    return raw, identity, None


def read_native_candidate_evidence(
    reader: GitHubReader, repository: str, pr_number: int,
    producer: NativeCandidateProducer, *, now: datetime,
    metadata_only_history: bool = False,
) -> dict:
    """Observe the latest native code-check run for a live same-repo PR.

    A reviewed recipe must explicitly bind its native checkout marker to the
    actual checkout and execute the named checks after it. We do not infer a
    tested tree from the PR head or a green check. This narrower observation
    does not authenticate a general execution receipt, measure dependencies
    or environment, establish freshness policy, or authorize skipping CI.
    """
    def unknown(reason: str) -> dict:
        return {
            "status": "UNKNOWN", "reason": reason, "tested_tree": None,
            "historical_candidate_decision": {
                "action": "HOLD", "reason": reason, "evidence_refs": ()},
            "code_equivalence": _read_failure("EXECUTION_IDENTITY_UNPROVEN"),
            "can_skip_verification": False, "requires_source_revalidation": True,
        }

    if (type(producer) is not NativeCandidateProducer or not producer.valid()
            or not _id(pr_number) or not isinstance(now, datetime)
            or now.utcoffset() is None):
        return unknown("NATIVE_CANDIDATE_REQUIREMENT_INVALID")
    repository = normalize_repository(repository)
    pr = read_pr_verification(reader, repository, pr_number, include_source_identity=True,
                              include_historical_candidate=metadata_only_history)
    candidate = _object(pr.get("candidate"))
    historical = metadata_only_history and candidate.get("reason") == "CANDIDATE_BASE_STALE"
    if historical:
        candidate = _object(pr.get("historical_candidate"))
    source = _object(pr.get("source_identity"))
    if (pr.get("status") != "OBSERVED" or candidate.get("status") != "OBSERVED"
            or candidate.get("kind") != "SYNTHETIC_MERGE"
            or not _text(source.get("head_ref")) or source.get("base_ref") != producer.branch
            or any(not _id(source.get(key)) or source[key] != producer.repository_id
                   for key in ("head_repository_id", "base_repository_id"))):
        return unknown("NATIVE_CANDIDATE_TARGET_UNPROVEN")
    raw, identity, reason = _latest_native_candidate_run(
        reader, repository, pr["head_sha"], source["head_ref"], producer)
    if reason is not None:
        return unknown(reason)
    # Do not select an older success when the latest run failed or is active.
    if _outcome(identity) != "success":
        return unknown("NATIVE_CANDIDATE_LATEST_RUN_NOT_SUCCESSFUL") | {
            "native_run_outcome": _outcome(identity),
            "native_run": identity,
        }
    native = _read_run_jobs(
        reader, repository, identity["id"], raw, identity, include_steps=True)
    if native.get("status") != "OBSERVED" or native.get("job_coverage") != "COMPLETE_PAGE":
        return unknown("NATIVE_CANDIDATE_JOBS_UNPROVEN")

    # GitHub sometimes returns [] for PR association even before merge.
    # In that case require exact live base/head parents and same repo/ref.
    # Nonempty contradictory or malformed associations never use this fallback.
    associations = native.get("pull_requests")
    if associations != []:
        links = [x for x in associations if isinstance(x, dict)
                 and x.get("number") == pr_number] if isinstance(associations, list) else []
        if len(links) != 1:
            return unknown("NATIVE_CANDIDATE_PR_ASSOCIATION_UNPROVEN")
        linked_head, linked_base = _object(links[0].get("head")), _object(links[0].get("base"))
        if (linked_head.get("sha") != pr["head_sha"]
                or linked_base.get("sha") != pr["base_sha"]
                or linked_base.get("ref") != producer.branch
                or any(not _id(_object(x.get("repo")).get("id"))
                       or _object(x.get("repo")).get("id") != producer.repository_id
                       for x in (linked_head, linked_base))):
            return unknown("NATIVE_CANDIDATE_PR_ASSOCIATION_MISMATCH")

    checkouts = set()
    job_refs = []
    for name, required_steps in producer.required_jobs:
        jobs = [job for job in native["jobs"] if job["name"] == name]
        if len(jobs) != 1 or _outcome(jobs[0]) != "success":
            return unknown("NATIVE_CANDIDATE_REQUIRED_JOB_UNPROVEN")
        job = jobs[0]
        if not isinstance(job.get("steps"), list):
            return unknown("NATIVE_CANDIDATE_REQUIRED_STEPS_UNPROVEN")
        steps = [_object(step) for step in job["steps"]]
        markers = [step for step in steps if isinstance(step.get("name"), str)
                   and step["name"].startswith(producer.checkout_prefix)]
        if len(markers) != 1 or _outcome(markers[0]) != "success" or not _id(markers[0].get("number")):
            return unknown("NATIVE_CANDIDATE_CHECKOUT_UNPROVEN")
        marker = markers[0]
        checkout = marker["name"][len(producer.checkout_prefix):]
        if not _sha(checkout):
            return unknown("NATIVE_CANDIDATE_CHECKOUT_UNPROVEN")
        for required_step in required_steps:
            checks = [step for step in steps if step.get("name") == required_step]
            if (len(checks) != 1 or _outcome(checks[0]) != "success"
                    or not _id(checks[0].get("number"))
                    or checks[0]["number"] <= marker["number"]):
                return unknown("NATIVE_CANDIDATE_REQUIRED_STEPS_UNPROVEN")
        checkouts.add(checkout)
        job_refs.append(job["source_ref"])
    if len(checkouts) != 1:
        return unknown("NATIVE_CANDIDATE_CHECKOUT_MISMATCH")
    checkout_sha = next(iter(checkouts))
    regenerated = candidate.get("regenerated") is True
    try:
        if not regenerated and checkout_sha == candidate["sha"]:
            tree = candidate["tree_sha"]
        else:
            commit = reader.get_git_commit(repository, checkout_sha)
            parents = commit.get("parents")
            tree = _object(commit.get("tree")).get("sha")
            if (commit.get("sha") != checkout_sha or not _sha(tree)
                    or not isinstance(parents, list)
                    or [_object(p).get("sha") for p in parents] != [pr["base_sha"], pr["head_sha"]]):
                return unknown("NATIVE_CANDIDATE_CHECKOUT_UNPROVEN")
            if regenerated:
                # Parents were just checked against the PR's own base and head.
                candidate = {"sha": checkout_sha, "tree_sha": tree}
        workflow = reader.get_file(repository, producer.workflow_path, ref=checkout_sha)
    except DevflowMCPError:
        return unknown("NATIVE_CANDIDATE_CHECKOUT_OR_RECIPE_UNAVAILABLE")
    if not workflow or not _sha(workflow.get("sha")):
        return unknown("NATIVE_CANDIDATE_RECIPE_UNPROVEN")

    guarantee = "historical-native-candidate-checks:" + str(producer.workflow_id)
    required = Requirement(repository, guarantee, {
        "tree_sha": candidate["tree_sha"], "workflow_blob_sha": producer.workflow_blob_sha})
    observed = Requirement(repository, guarantee, {
        "tree_sha": tree, "workflow_blob_sha": workflow["sha"]})
    decision = assess_verification(required, (
        Observation(observed, "success", native["source_ref"], None),
    ), now=now)
    return {
        "status": "OBSERVED", "target_sha": candidate["sha"],
        "pr_head_sha": pr["head_sha"], "pr_base_sha": pr["base_sha"],
        "pr_head_ref": source["head_ref"], "metadata": pr["metadata"],
        "native_run": identity,
        "target_tree": candidate["tree_sha"], "checkout_sha": checkout_sha,
        "checkout_tree": tree, "tested_tree": None,
        "run_source_ref": native["source_ref"], "job_source_refs": tuple(job_refs),
        "historical_candidate_decision": asdict(decision),
        "code_equivalence": _read_failure("EXECUTION_IDENTITY_UNPROVEN"),
        "can_skip_verification": False, "requires_source_revalidation": True,
        **({"historical_target_only": True, "live_base_sha": pr.get("live_base_sha"),
            "regenerated_merge": regenerated}
           if historical else {}),
    }


def read_declared_native_candidate_evidence(
    reader: GitHubReader, repository: str, pr_number: int,
    producer: NativeCandidateProducer, *, now: datetime,
) -> dict:
    """Public read surface for an unapproved declaration; never an admission."""
    return read_native_candidate_evidence(
        reader, repository, pr_number, producer, now=now,
    ) | {"producer_approval_verified": False, "can_authorize_execution": False,
         "can_authorize_merge": False}


def read_native_ci_observation(
    reader: GitHubReader, repository: str, *,
    pr_number: int | None = None, run_id: int | None = None,
) -> dict:
    """Shared CLI/MCP read-only observation, never a receipt or skip grant."""
    if _id(pr_number) and run_id is None:
        result = read_pr_verification(reader, repository, pr_number)
    elif _id(run_id) and pr_number is None:
        result = read_run_verification(reader, repository, run_id)
    else:
        raise ValueError("INVALID_CI_TARGET")
    return result | {
        "can_authorize_execution": False, "can_skip_verification": False,
        "requires_source_revalidation": True,
    }


# This is a specific code-execution identity, not a mandatory dimension set
# for metadata or external-state guarantees. Only a trusted host may supply
# these measurements; a PR artifact, log line or user JSON is not a receipt.
@dataclass(frozen=True)
class ExecutionInputs:
    tree_sha: str
    recipe_sha256: str
    environment_sha256: str
    dependencies_sha256: str
    policy_sha256: str

    def valid(self) -> bool:
        return _sha(self.tree_sha) and all(
            isinstance(v, str) and re.fullmatch(r"[0-9a-f]{64}", v)
            for v in (self.recipe_sha256, self.environment_sha256,
                      self.dependencies_sha256, self.policy_sha256)
        )


class ExecutionMeasurementError(ValueError):
    """A protected input could not be measured; no usable identity."""


def _file_stat_identity(info: os.stat_result) -> tuple:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns)


def measure_input_group(files: dict[str, Path]) -> str:
    """Measure owner-selected regular files by logical name, not host path.

    The caller owns the complete input set and protects it against concurrent
    mutation and redirection. These checks are not an isolation mechanism.
    """
    if (type(files) is not dict or not files
            or not all(_text(name) and isinstance(path, Path)
                       for name, path in files.items())):
        raise ExecutionMeasurementError("EXECUTION_INPUT_GROUP_INVALID")
    entries = {}
    for name, path in sorted(files.items()):
        try:
            if not path.is_absolute() or path.resolve(strict=True) != path:
                raise ExecutionMeasurementError("EXECUTION_INPUT_PATH_NOT_CANONICAL")
            initial = path.lstat()
            if not stat.S_ISREG(initial.st_mode):
                raise ExecutionMeasurementError("EXECUTION_INPUT_NOT_REGULAR_FILE")
            digest = hashlib.sha256()
            size = 0
            # Only an independently protected host may supply these paths.
            with path.open("rb") as stream:
                if _file_stat_identity(os.fstat(stream.fileno())) != _file_stat_identity(initial):
                    raise ExecutionMeasurementError("EXECUTION_INPUT_CHANGED")
                while chunk := stream.read(1024 * 1024):
                    digest.update(chunk)
                    size += len(chunk)
                final = os.fstat(stream.fileno())
            if (size != initial.st_size
                    or _file_stat_identity(final) != _file_stat_identity(initial)
                    or _file_stat_identity(path.lstat()) != _file_stat_identity(initial)):
                raise ExecutionMeasurementError("EXECUTION_INPUT_CHANGED")
        except (OSError, RuntimeError) as error:
            raise ExecutionMeasurementError("EXECUTION_INPUT_UNAVAILABLE") from error
        entries[name] = {
            "sha256": digest.hexdigest(), "size": size,
            "mode": stat.S_IMODE(initial.st_mode),
        }
    return _digest({"schema": "execution-input-files.v1", "files": entries})


def measure_execution_input_files(
    tree_sha: str, *, recipe: dict[str, Path], environment: dict[str, Path],
    dependencies: dict[str, Path], policy: dict[str, Path],
    source_scope_paths: tuple[str, ...] | None = None,
) -> ExecutionInputs:
    """Measure actual bytes for the four complete, protected input groups.

    The owner independently verifies the tested checkout tree and selects
    every relevant file, including runtime/command/config inputs represented
    by protected manifests if necessary. No dependency discovery, checkout
    proof, execution, receipt authentication or skip authorization here.
    Missing or unmeasurable groups fail rather than producing a partial hash.
    """
    if not _sha(tree_sha):
        raise ExecutionMeasurementError("EXECUTION_TREE_IDENTITY_INVALID")
    policy_digest = measure_input_group(policy)
    if source_scope_paths is not None:
        try:
            policy_digest = bind_execution_source_scope(policy_digest, source_scope_paths)
        except ValueError as exc:
            raise ExecutionMeasurementError("EXECUTION_SOURCE_SCOPE_INVALID") from exc
    return ExecutionInputs(
        tree_sha, measure_input_group(recipe), measure_input_group(environment),
        measure_input_group(dependencies), policy_digest,
    )


@dataclass(frozen=True)
class TrustedExecutionReceipt:
    repository: str
    guarantee: str
    run_id: int
    workflow_id: int
    workflow_path: str
    event: str
    event_head_sha: str
    job_id: int
    job_name: str
    job_attempt: int
    checkout_sha: str
    inputs: ExecutionInputs
    source_ref: str
    valid_until: datetime | None
    # Asserted only by the authenticated collector under measured policy.
    outcome_scope: str = "workflow"


def read_execution_verification(
    reader: GitHubReader, repository: str, guarantee: str,
    required: ExecutionInputs, receipt: TrustedExecutionReceipt | None,
    *, now: datetime, source_scope_paths: tuple[str, ...] | None = None,
    target_checkout_sha: str | None = None,
    source_scope_policy_sha256: str | None = None,
    outcome_scope: str = "workflow",
) -> dict:
    """Bind trusted, measured execution inputs to a current native job.

    This is an internal adapter, not a receipt authentication mechanism.
    The protected collector must measure the actual tested bytes, recipe,
    resolved environment/dependencies and policy, bind them to the job,
    establish freshness and authenticate its receipt before calling here.
    None means no such evidence exists. No public JSON/CLI receipt input.
    A matching Git commit alone cannot establish what a job executed.

    Whole-tree identity is the default. Only an independently protected policy
    owner may select a closed source scope, bound into the measured policy
    digest via bind_execution_source_scope. Supply the underlying measured
    policy digest and exact target checkout together with that scope. Both
    Git trees are independently bound to their full measured identities;
    only the source dimension is projected. Recipe, environment, dependencies,
    policy, native outcome and freshness remain mandatory. Scope closure,
    generated/external inputs and receipt authentication are not inferred here.

    Workflow success remains the default. Only an independently protected
    requirement owner and authenticated collector may both select
    "independent_job" under the measured policy when the entire guarantee is
    closed within that job, including its prerequisites, outputs and relevant
    post-steps. A job name, native success or caller-supplied JSON does not
    establish independence. The workflow result remains separate; neither
    scope grants a skip, native check or merge.
    """
    repository = normalize_repository(repository)

    def unknown(reason: str) -> dict:
        return {
            "status": "UNKNOWN", "reason": reason, "tested_tree": None,
            "decision": {"action": "HOLD", "reason": reason, "evidence_refs": ()},
            "requires_source_revalidation": True,
        }

    if (not isinstance(required, ExecutionInputs) or not required.valid()
            or not _text(guarantee) or not isinstance(now, datetime)
            or now.utcoffset() is None):
        return unknown("EXECUTION_REQUIREMENT_UNKNOWN")
    if type(outcome_scope) is not str or outcome_scope not in ("workflow", "independent_job"):
        return unknown("EXECUTION_OUTCOME_SCOPE_INVALID")
    scoped = any(value is not None for value in (
        source_scope_paths, target_checkout_sha, source_scope_policy_sha256))
    if scoped:
        if not _sha(target_checkout_sha):
            return unknown("EXECUTION_SOURCE_SCOPE_INVALID")
        try:
            bound_policy = bind_execution_source_scope(
                source_scope_policy_sha256, source_scope_paths)
        except ValueError:
            return unknown("EXECUTION_SOURCE_SCOPE_INVALID")
        if required.policy_sha256 != bound_policy:
            return unknown("EXECUTION_SOURCE_SCOPE_POLICY_MISMATCH")
    if receipt is None:
        return unknown("TRUSTED_EXECUTION_RECEIPT_UNAVAILABLE")
    if (not isinstance(receipt, TrustedExecutionReceipt)
            or receipt.repository != repository or receipt.guarantee != guarantee
            or not all(_id(v) for v in (receipt.run_id, receipt.workflow_id,
                                      receipt.job_id, receipt.job_attempt))
            or not all(_text(v) for v in (receipt.workflow_path, receipt.event,
                                          receipt.job_name, receipt.source_ref))
            or not _sha(receipt.event_head_sha) or not _sha(receipt.checkout_sha)
            or not isinstance(receipt.inputs, ExecutionInputs) or not receipt.inputs.valid()
            or (receipt.valid_until is not None and (
                not isinstance(receipt.valid_until, datetime)
                or receipt.valid_until.utcoffset() is None))):
        return unknown("EXECUTION_RECEIPT_INVALID")
    if type(receipt.outcome_scope) is not str or receipt.outcome_scope != outcome_scope:
        return unknown("EXECUTION_OUTCOME_SCOPE_MISMATCH")
    native = read_run_verification(reader, repository, receipt.run_id)
    if native.get("status") != "OBSERVED" or native.get("job_coverage") != "COMPLETE_PAGE":
        return unknown("NATIVE_EXECUTION_EVIDENCE_UNKNOWN")
    run = native["run"]
    if (run["workflow_id"], run["path"], run["event"], run["head_sha"]) != (
            receipt.workflow_id, receipt.workflow_path, receipt.event, receipt.event_head_sha):
        return unknown("EXECUTION_RUN_IDENTITY_MISMATCH")
    jobs = [job for job in native["jobs"] if job["id"] == receipt.job_id]
    if (len(jobs) != 1 or jobs[0]["name"] != receipt.job_name
            or jobs[0]["attempt"] != receipt.job_attempt):
        return unknown("EXECUTION_JOB_IDENTITY_MISMATCH")
    job = jobs[0]
    required_dimensions = asdict(required)
    observed_dimensions = asdict(receipt.inputs)
    scope_evidence = {}
    if scoped:
        observed = read_scoped_tree_identity(reader, repository, receipt.checkout_sha,
                                             source_scope_paths)
        target = read_scoped_tree_identity(reader, repository, target_checkout_sha,
                                           source_scope_paths)
        if observed.get("status") != "OBSERVED" or target.get("status") != "OBSERVED":
            return unknown("EXECUTION_SOURCE_SCOPE_UNPROVEN")
        if observed["tree_sha"] != receipt.inputs.tree_sha:
            return unknown("EXECUTION_CHECKOUT_TREE_MISMATCH")
        if target["tree_sha"] != required.tree_sha:
            return unknown("EXECUTION_TARGET_TREE_MISMATCH")
        # Preserve the actual full-tree provenance; replace only the source
        # dimension used for this protected guarantee's equivalence decision.
        required_dimensions.pop("tree_sha")
        observed_dimensions.pop("tree_sha")
        required_dimensions["source_scope_sha256"] = target["scope_sha256"]
        observed_dimensions["source_scope_sha256"] = observed["scope_sha256"]
        scope_evidence = {
            "target_checkout_sha": target_checkout_sha,
            "target_tree": target["tree_sha"],
            "target_scope_sha256": target["scope_sha256"],
            "tested_scope_sha256": observed["scope_sha256"],
            "can_skip_verification": False,
        }
    else:
        try:
            commit = reader.get_git_commit(repository, receipt.checkout_sha)
        except DevflowMCPError:
            return unknown("EXECUTION_CHECKOUT_UNAVAILABLE")
        if (commit.get("sha") != receipt.checkout_sha
                or _object(commit.get("tree")).get("sha") != receipt.inputs.tree_sha):
            return unknown("EXECUTION_CHECKOUT_TREE_MISMATCH")

    # Do not let an unrelated job invalidate a closed, independently proven
    # guarantee. Retain the existing conservative workflow contract by default.
    run_outcome, job_outcome = _outcome(run), _outcome(job)
    outcome = job_outcome if run_outcome == "success" else run_outcome
    if outcome_scope == "independent_job":
        # A queued rerun or an unknown/inconsistent lifecycle is not proof of
        # the current job's result. Cancellation/failure elsewhere does not
        # revoke a completed successful independent job.
        if ((run["status"] == "completed"
             and run_outcome in ("success", "failure", "cancelled", "timed_out")
             and job["status"] == "completed")
                or (run["status"] == "in_progress"
                    and job["status"] in ("queued", "in_progress", "completed"))):
            outcome = job_outcome
        else:
            outcome = "unknown"
    # The guarantee still requires all measured dimensions and current evidence.
    required_identity = Requirement(repository, guarantee, required_dimensions)
    observed_identity = Requirement(repository, guarantee, observed_dimensions)
    decision = assess_verification(
        required_identity,
        (Observation(observed_identity, outcome, job["source_ref"], receipt.valid_until),),
        now=now,
    )
    return {
        "status": "OBSERVED", "tested_tree": receipt.inputs.tree_sha,
        "checkout_sha": receipt.checkout_sha, "job_source_ref": job["source_ref"],
        "receipt_source_ref": receipt.source_ref, "decision": asdict(decision),
        "outcome_scope": outcome_scope, "native_run_outcome": run_outcome,
        "native_job_outcome": job_outcome,
        "can_skip_verification": False, "can_authorize_merge": False,
        "requires_source_revalidation": True,
    } | scope_evidence


@dataclass(frozen=True)
class TrustedLocalExecutionReceipt:
    """Internal evidence from an independently authenticated protected collector.

    Construct only after verifying the actual local execution, immutable policy,
    source tree, full input measurement and receipt provenance. A Python type,
    a host filename or a candidate-written JSON record does not authenticate it.
    LocalVerification/local-ci-measurement.v2 are not this trusted type.
    """
    repository: str
    repository_id: int
    pr_number: int
    guarantee: str
    head_sha: str
    base_sha: str
    inputs: ExecutionInputs
    outcome: str
    source_ref: str
    valid_until: datetime | None


def assess_local_execution_verification(
    repository: str, repository_id: int, pr_number: int, guarantee: str,
    required: ExecutionInputs, receipt: TrustedLocalExecutionReceipt | None,
    *, now: datetime,
) -> dict:
    """Compare authenticated local evidence without fabricating a native run.

    The protected caller establishes the current required inputs and approval
    scope, authenticates the local collector and resolves the current attempt.
    The receipt's head/base are provenance, not a substitute for actual tree
    identity or the complete input comparison. Never expose this as a raw
    receipt-ingestion API. Native required checks, formal Review, merge and
    policy admission remain separate, even if the comparator suggests reuse.
    """
    def unknown(reason: str) -> dict:
        return {
            "status": "UNKNOWN", "reason": reason, "tested_tree": None,
            "decision": {"action": "HOLD", "reason": reason, "evidence_refs": ()},
            "native_ci": False, "can_authorize_merge": False,
            "requires_source_revalidation": True,
        }

    try:
        repository = normalize_repository(repository)
    except DevflowMCPError:
        return unknown("EXECUTION_REQUIREMENT_UNKNOWN")
    if (not _id(repository_id) or not _id(pr_number) or not _text(guarantee)
            or type(required) is not ExecutionInputs or not required.valid()
            or not isinstance(now, datetime) or now.utcoffset() is None):
        return unknown("EXECUTION_REQUIREMENT_UNKNOWN")
    if receipt is None:
        return unknown("TRUSTED_LOCAL_RECEIPT_UNAVAILABLE")
    if (type(receipt) is not TrustedLocalExecutionReceipt
            or receipt.repository != repository or receipt.repository_id != repository_id
            or not _id(receipt.repository_id) or not _id(receipt.pr_number)
            or receipt.pr_number != pr_number or receipt.guarantee != guarantee
            or not _sha(receipt.head_sha) or not _sha(receipt.base_sha)
            or type(receipt.inputs) is not ExecutionInputs or not receipt.inputs.valid()
            or receipt.outcome not in ("success", "failure")
            or not _text(receipt.source_ref)
            or (receipt.valid_until is not None and (
                not isinstance(receipt.valid_until, datetime)
                or receipt.valid_until.utcoffset() is None))):
        return unknown("LOCAL_EXECUTION_RECEIPT_INVALID")
    required_identity = Requirement(repository, guarantee, asdict(required))
    observed_identity = Requirement(repository, guarantee, asdict(receipt.inputs))
    decision = assess_verification(required_identity, (
        Observation(observed_identity, receipt.outcome, receipt.source_ref,
                    receipt.valid_until),
    ), now=now)
    return {
        "status": "OBSERVED", "tested_tree": receipt.inputs.tree_sha,
        "head_sha": receipt.head_sha, "base_sha": receipt.base_sha,
        "receipt_source_ref": receipt.source_ref, "decision": asdict(decision),
        "native_ci": False, "can_authorize_merge": False,
        "requires_source_revalidation": True,
    }


@dataclass(frozen=True)
class FixedSourceRequirement:
    """Explicit pin selected by the trusted policy owner, not a client request."""
    repository: str
    repository_id: int
    channel: str
    policy_revision: str
    commit: str
    branch: str
    workflow_id: int
    workflow_path: str
    required_jobs: tuple[str, ...]


def valid_fixed_source_requirement(required: object) -> bool:
    """Shared structural validation for native observation and host policy."""
    if (not isinstance(required, FixedSourceRequirement)
            or not _text(required.repository) or not _id(required.repository_id)
            or not all(_text(v) for v in (required.channel, required.policy_revision,
                                         required.branch, required.workflow_path))
            or not _sha(required.commit) or not _id(required.workflow_id)
            or not isinstance(required.required_jobs, tuple) or not required.required_jobs
            or not all(_text(v) for v in required.required_jobs)
            or len(set(required.required_jobs)) != len(required.required_jobs)):
        return False
    try:
        return normalize_repository(required.repository) == required.repository
    except DevflowMCPError:
        return False


def read_fixed_source_verification(
    reader: GitHubReader, required: FixedSourceRequirement,
) -> dict:
    """Observe exact native push evidence for an already selected fixed source.

    No candidate search across revisions, checkout, trust-policy approval,
    cache promotion, execution grant or test-equivalence claim. The host
    separately authenticates its policy and authorizes the selected revision.
    """
    def result(status: str, reason: str, **evidence) -> dict:
        return {
            "status": status, "reason": reason,
            "can_authorize_execution": False, "tested_tree": None,
            "requires_source_revalidation": True, **evidence,
        }

    if not valid_fixed_source_requirement(required):
        return result("UNKNOWN", "FIXED_SOURCE_REQUIREMENT_INVALID")
    try:
        repository = normalize_repository(required.repository)
        packet = reader.get_fixed_push_workflow_runs(
            repository, required.workflow_id, required.commit, required.branch,
        )
    except DevflowMCPError:
        return result("UNKNOWN", "FIXED_SOURCE_RUN_LOOKUP_UNAVAILABLE")
    records = packet.get("workflow_runs")
    count = packet.get("total_count")
    if type(count) is not int or count != 1 or not isinstance(records, list) or len(records) != 1:
        return result("UNKNOWN", "FIXED_SOURCE_RUN_NOT_UNIQUE")
    record = _object(records[0])
    run_id = record.get("id")
    if not _id(run_id):
        return result("UNKNOWN", "FIXED_SOURCE_RUN_IDENTITY_UNPROVEN")
    identity = _run_identity(record, repository, run_id)
    if identity is None or (
        identity["repository_id"], identity["head_repository_id"], identity["head_branch"],
        identity["head_sha"], identity["workflow_id"], identity["path"], identity["event"]
    ) != (
        required.repository_id, required.repository_id, required.branch,
        required.commit, required.workflow_id, required.workflow_path, "push"
    ):
        return result("UNKNOWN", "FIXED_SOURCE_RUN_IDENTITY_UNPROVEN")
    # The unique, identity-checked workflow listing is already a native
    # observation. Reuse it, retaining the exact run GET after latest jobs.
    native = _read_run_jobs(reader, repository, run_id, record, identity)
    if (native.get("status") != "OBSERVED" or native.get("job_coverage") != "COMPLETE_PAGE"
            or native.get("run") != identity):
        return result("UNKNOWN", "FIXED_SOURCE_RUN_CHANGED_OR_INCOMPLETE")
    evidence = {"source_ref": native["source_ref"], "run_id": run_id,
                "run_attempt": identity["run_attempt"], "commit": required.commit}
    if _outcome(identity) != "success":
        return result("NOT_SUCCESSFUL", "FIXED_SOURCE_RUN_NOT_SUCCESSFUL", **evidence)
    job_refs = []
    for name in required.required_jobs:
        matches = [job for job in native["jobs"] if job["name"] == name]
        if len(matches) != 1:
            return result("UNKNOWN", "FIXED_SOURCE_REQUIRED_JOB_NOT_UNIQUE", **evidence)
        if _outcome(matches[0]) != "success":
            return result("NOT_SUCCESSFUL", "FIXED_SOURCE_REQUIRED_JOB_NOT_SUCCESSFUL", **evidence)
        job_refs.append(matches[0]["source_ref"])
    try:
        commit = reader.get_git_commit(repository, required.commit)
    except DevflowMCPError:
        return result("UNKNOWN", "FIXED_SOURCE_COMMIT_UNAVAILABLE", **evidence)
    tree = _object(commit.get("tree")).get("sha")
    if commit.get("sha") != required.commit or not _sha(tree):
        return result("UNKNOWN", "FIXED_SOURCE_TREE_UNPROVEN", **evidence)
    return result(
        "NATIVE_SOURCE_CANDIDATE", "EXACT_PUSH_AND_REQUIRED_JOBS_SUCCESS",
        repository=repository, repository_id=required.repository_id,
        channel=required.channel, policy_revision=required.policy_revision,
        tree_sha=tree, job_source_refs=tuple(job_refs), **evidence,
    )
