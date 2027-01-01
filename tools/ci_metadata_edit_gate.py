"""Bounded native admission for a metadata-only PR edit (#1121).

This does not produce a code-check result or authorize a merge. A protected
caller selects the reviewed recipe; the existing native verify check remains
required. No write API, new runner, or generic execution-receipt claim.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time

# The protected caller executes this exact source with Python -I -B.
# Imports come from that source, not the consumer's working directory.
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.ci_github_evidence import (
    NativeCandidateProducer, _digest, _id, _latest_native_candidate_run,
    _object, _outcome, _run_identity, _sha, _text,
    read_native_candidate_evidence, read_pr_verification,
    read_reviewed_native_producer, NativeProducerInputError, _decode_native_object,
)
from tools.control_semantic_postmerge_event import validate_pr_owner_metadata_event
from tools.devflow_mcp_core import DevflowMCPError, GitHubReader, normalize_repository


def _observed_forward_diff(reader: GitHubReader, repository: str,
                           base: str, head: str) -> dict | None:
    """Exact immutable, complete forward GitHub compare path observation.

    This is an impact hint for metadata-only admission, not a tested tree,
    dependency equivalence or merge permission. GitHub caps compare files at
    300 and can paginate commits; unknown/truncated responses are not proof.
    """
    if not _sha(base) or not _sha(head) or base == head:
        return None
    try:
        raw = reader._read(reader._repository_url(repository, f"compare/{base}...{head}"))
    except DevflowMCPError:
        return None
    raw = _object(raw)
    commits, files, count = raw.get("commits"), raw.get("files"), raw.get("total_commits")
    if (raw.get("status") != "ahead" or raw.get("behind_by") != 0
            or type(count) is not int or count <= 0 or raw.get("ahead_by") != count
            or _object(raw.get("base_commit")).get("sha") != base
            or _object(raw.get("merge_base_commit")).get("sha") != base
            or not isinstance(commits, list) or len(commits) != count
            or _object(commits[-1]).get("sha") != head
            or any(not _sha(_object(commit).get("sha")) for commit in commits)
            or not isinstance(files, list) or not 0 < len(files) < 300):
        return None
    return {"files": files, "changed_files": len(files)}


def _independent_historical_base(reader: GitHubReader, repository: str,
                                 base: str, head: str, live_base: str) -> bool:
    # Reuse the existing conflict classifier. It rejects shared policy,
    # dependency manifests, path overlap/renames, and unknown diff inputs.
    # This is deliberately not a general source-dependency proof.
    from tools.pr_scope_source import classify_diff_scope
    return classify_diff_scope(
        _observed_forward_diff(reader, repository, base, head),
        _observed_forward_diff(reader, repository, base, live_base),
    ) == "INDEPENDENT"


def _assess_metadata_edit_admission_once(
    reader: GitHubReader, repository: str, event: dict, event_checkout_sha: str,
    producer: NativeCandidateProducer, *, now: datetime,
) -> dict:
    """Decide whether an existing required native code check may remain.

    Only a native body/title edit with an exact observed candidate and the
    latest successful reviewed native recipe qualifies. A stale embedded
    base can retain historical evidence only with proven disjoint paths;
    it is never presented as the current merge candidate.
    The live owner metadata must match the event and be valid. In-flight
    runs require reobservation, not another expensive run. A changed candidate
    or absent/failed code check requires the normal native verification route.
    This narrow historical guarantee is not equivalence of a new execution.
    """
    def result(action: str, reason: str, **details) -> dict:
        return {
            "action": action, "reason": reason,
            "can_authorize_merge": False, "can_skip_verification": False,
            "requires_native_verify": True,
            **details,
        }

    try:
        repository = normalize_repository(repository)
    except DevflowMCPError:
        return result("HOLD", "EDIT_REPOSITORY_UNPROVEN")
    if (type(producer) is not NativeCandidateProducer or not producer.valid()
            or type(event) is not dict or not _sha(event_checkout_sha)
            or not isinstance(now, datetime) or now.utcoffset() is None):
        return result("HOLD", "EDIT_REQUIREMENT_INVALID")
    repo, pr = _object(event.get("repository")), _object(event.get("pull_request"))
    base, head = _object(pr.get("base")), _object(pr.get("head"))
    if (event.get("action") != "edited" or repo.get("full_name") != repository
            or not _id(repo.get("id")) or repo["id"] != producer.repository_id
            or not _id(pr.get("number")) or event.get("number") != pr["number"]
            or not _sha(head.get("sha")) or not _sha(base.get("sha"))
            or not _text(head.get("ref"))
            or any(not _id(_object(x.get("repo")).get("id"))
                   or _object(x.get("repo")).get("id") != producer.repository_id
                   for x in (head, base))):
        return result("HOLD", "EDIT_EVENT_IDENTITY_UNPROVEN")
    changes = event.get("changes")
    if not isinstance(changes, dict) or not changes:
        return result("HOLD", "EDIT_CHANGE_SCOPE_UNKNOWN")
    if "base" in changes or base.get("ref") != producer.branch:
        return result("REQUIRE_NATIVE_RECHECK", "EDIT_BASE_CHANGED")
    if not set(changes) <= {"body", "title"}:
        return result("HOLD", "EDIT_CHANGE_SCOPE_UNKNOWN")
    metadata = validate_pr_owner_metadata_event(event, repository)
    if metadata.get("status") != "VALID":
        return result("INVALID_METADATA", metadata.get("reason", "EDIT_METADATA_INVALID"))
    expected_metadata = _digest({
        "repository": {"full_name": repository, "default_branch": repo.get("default_branch")},
        "pull_request": {"body": pr.get("body"), "base": {"ref": base["ref"]}},
    })

    evidence = read_native_candidate_evidence(
        reader, repository, pr["number"], producer, now=now, metadata_only_history=True)
    if evidence.get("status") != "OBSERVED":
        reason = evidence.get("reason", "EDIT_EVIDENCE_UNKNOWN")
        if evidence.get("native_run_outcome") in ("queued", "in_progress"):
            return result("WAIT_NATIVE", reason, native_run=evidence.get("native_run"))
        if reason in ("NATIVE_CANDIDATE_RUN_MISSING", "NATIVE_CANDIDATE_LATEST_RUN_NOT_SUCCESSFUL",
                      "NATIVE_CANDIDATE_TARGET_UNPROVEN", "NATIVE_CANDIDATE_CHECKOUT_UNPROVEN",
                      "NATIVE_CANDIDATE_PR_ASSOCIATION_MISMATCH"):
            return result("REQUIRE_NATIVE_RECHECK", reason)
        return result("HOLD", reason)
    decision = _object(evidence.get("historical_candidate_decision"))
    if decision.get("action") != "REUSE_CANDIDATE":
        return result("REQUIRE_NATIVE_RECHECK", decision.get("reason", "EDIT_EVIDENCE_NOT_EQUIVALENT"))
    if (evidence.get("pr_head_sha") != head["sha"]
            or evidence.get("pr_base_sha") != base["sha"]
            or evidence.get("pr_head_ref") != head["ref"]
            or not _sha(evidence.get("target_tree"))):
        return result("REQUIRE_NATIVE_RECHECK", "EDIT_CANDIDATE_CHANGED")
    # GitHub can regenerate its synthetic merge SHA without changing either
    # parent or the tree. An exact Git object, not SHA inequality alone,
    # determines whether the native edit still targets the same candidate.
    if evidence.get("target_sha") != event_checkout_sha:
        try:
            event_commit = reader.get_git_commit(repository, event_checkout_sha)
        except DevflowMCPError:
            return result("HOLD", "EDIT_EVENT_CHECKOUT_UNAVAILABLE")
        parents = event_commit.get("parents")
        observed = [_object(p).get("sha") for p in parents] if isinstance(parents, list) else None
        # An edit made after the base moved checks out the rebuilt merge. Its
        # tree differs by design; the disjoint-path check below covers it.
        rebuilt = (evidence.get("historical_target_only") is True
                   and observed == [evidence.get("live_base_sha"), head["sha"]])
        if (event_commit.get("sha") != event_checkout_sha
                or not rebuilt and (
                    _object(event_commit.get("tree")).get("sha") != evidence["target_tree"]
                    or observed != [base["sha"], head["sha"]])):
            return result("REQUIRE_NATIVE_RECHECK", "EDIT_CANDIDATE_CHANGED")
    historical = evidence.get("historical_target_only") is True
    historical_live_base = evidence.get("live_base_sha")
    if historical and not _independent_historical_base(
            reader, repository, base["sha"], head["sha"], historical_live_base):
        return result("REQUIRE_NATIVE_RECHECK", "EDIT_HISTORICAL_BASE_IMPACT_UNPROVEN")
    current_metadata = _object(evidence.get("metadata"))
    if (current_metadata.get("status") != "VALID"
            or current_metadata.get("input_digest") != expected_metadata):
        return result("HOLD", "EDIT_METADATA_CHANGED_DURING_READ")

    # Re-read after collecting the job/recipe evidence. This is deliberately
    # not atomic with a future merge; GitHub's separate native gate remains.
    live = read_pr_verification(reader, repository, pr["number"], include_source_identity=True,
                                include_historical_candidate=historical)
    live_source = _object(live.get("source_identity"))
    live_candidate = _object(live.get("candidate"))
    if historical:
        if (live_candidate.get("reason") != "CANDIDATE_BASE_STALE"
                or live.get("live_base_sha") != historical_live_base):
            return result("HOLD", "EDIT_CANDIDATE_CHANGED_DURING_READ")
        live_candidate = _object(live.get("historical_candidate"))
        if live_candidate.get("regenerated") is True:
            if evidence.get("regenerated_merge") is not True:
                return result("HOLD", "EDIT_CANDIDATE_CHANGED_DURING_READ")
            live_candidate = live_candidate | {
                "sha": evidence["target_sha"], "tree_sha": evidence["target_tree"]}
    live_metadata = _object(live.get("metadata"))
    if (live.get("status") != "OBSERVED" or live_candidate.get("status") != "OBSERVED"
            or live_candidate.get("tree_sha") != evidence.get("target_tree")
            or live.get("head_sha") != head["sha"] or live.get("base_sha") != base["sha"]
            or live_source.get("head_ref") != head["ref"]
            or live_source.get("base_ref") != producer.branch
            or any(live_source.get(k) != producer.repository_id
                   for k in ("head_repository_id", "base_repository_id"))):
        return result("HOLD", "EDIT_CANDIDATE_CHANGED_DURING_READ")
    if (live_metadata.get("status") != "VALID"
            or live_metadata.get("input_digest") != expected_metadata):
        return result("HOLD", "EDIT_METADATA_CHANGED_DURING_READ")
    _, latest, error = _latest_native_candidate_run(
        reader, repository, head["sha"], head["ref"], producer)
    if error is not None or latest != evidence.get("native_run"):
        return result("HOLD", "EDIT_NATIVE_RUN_CHANGED_DURING_READ")
    if historical:
        return result(
            "KEEP_NATIVE_CHECK", "HISTORICAL_NATIVE_CHECK_AND_VALID_METADATA",
            historical_target_sha=live_candidate["sha"],
            historical_target_tree=evidence["target_tree"],
            live_base_sha=historical_live_base, event_checkout_sha=event_checkout_sha,
            run_source_ref=evidence["run_source_ref"],
        )
    return result(
        "KEEP_NATIVE_CHECK", "SAME_CANDIDATE_NATIVE_CHECK_AND_VALID_METADATA",
        target_sha=live_candidate["sha"], event_checkout_sha=event_checkout_sha,
        target_tree=evidence["target_tree"],
        run_source_ref=evidence["run_source_ref"],
    )


# Poll only the already identified native run, not the entire PR inventory.
# Six reads at ten-second intervals bound additional traffic and waiting.
_NATIVE_WAIT_POLLS = 6
_NATIVE_WAIT_INTERVAL_SECONDS = 10


def assess_metadata_edit_admission(
    reader: GitHubReader, repository: str, event: dict, event_checkout_sha: str,
    producer: NativeCandidateProducer, *, now: datetime,
    wait_for_running: bool = True,
) -> dict:
    """Existing metadata-gate entry; bounded recovery for a running native CI.

    A poll is never evidence of candidate equivalence. Once the observed run
    completes, repeat the complete admission including latest-run, candidate,
    recipe and live metadata checks. Never start or rerun a workflow here.
    """
    first = _assess_metadata_edit_admission_once(
        reader, repository, event, event_checkout_sha, producer, now=now)
    if not wait_for_running or first["action"] != "WAIT_NATIVE":
        return first
    original = _object(first.get("native_run"))
    run_id = original.get("id")
    if not _id(run_id):
        return first | {"action": "HOLD", "reason": "EDIT_WAIT_RUN_ID_UNPROVEN"}
    stable = {k: v for k, v in original.items() if k not in ("status", "conclusion")}
    for _ in range(_NATIVE_WAIT_POLLS):
        time.sleep(_NATIVE_WAIT_INTERVAL_SECONDS)
        try:
            raw = reader.get_action_run(repository, run_id)
        except DevflowMCPError:
            return first | {"action": "HOLD", "reason": "EDIT_WAIT_RUN_UNAVAILABLE"}
        observed = _run_identity(raw, repository, run_id)
        if observed is None or {
            k: v for k, v in observed.items() if k not in ("status", "conclusion")
        } != stable:
            return first | {"action": "HOLD", "reason": "EDIT_WAIT_RUN_CHANGED"}
        if _outcome(observed) not in ("queued", "in_progress"):
            return _assess_metadata_edit_admission_once(
                reader, repository, event, event_checkout_sha, producer, now=now)
    return first | {"reason": "EDIT_WAIT_NATIVE_LIMIT_REACHED"}


_EVENT_LIMIT = 2 * 1024 * 1024


def native_metadata_edit_entry(reader: GitHubReader, root: Path, env: dict, *, now: datetime) -> dict:
    """Thin shared host entry; caller owns protection and source admission.

    The native pull_request event and repository's reviewed base commit select
    the exact tracked producer declaration and workflow blob. Never read a
    descriptor from the candidate checkout, PR body or mutable working tree.
    This public-read path does not add credentials or grant merge/skip rights.
    """
    def hold(reason):
        return {"action": "HOLD", "reason": reason, "can_authorize_merge": False,
                "can_skip_verification": False, "requires_native_verify": True}

    try:
        if (env.get("GITHUB_ACTIONS") != "true" or env.get("GITHUB_EVENT_NAME") != "pull_request"
                or not _sha(env.get("GITHUB_SHA")) or not root.is_absolute()
                or root.resolve(strict=True) != root or not root.is_dir()):
            return hold("EDIT_HOST_CONTEXT_UNPROVEN")
        repo = normalize_repository(env.get("GITHUB_REPOSITORY"))
        event_path = Path(env.get("GITHUB_EVENT_PATH", ""))
        if not event_path.is_absolute():
            return hold("EDIT_HOST_CONTEXT_UNPROVEN")
        with event_path.open("rb") as stream:
            raw = stream.read(_EVENT_LIMIT + 1)
        if len(raw) > _EVENT_LIMIT:
            return hold("EDIT_EVENT_UNAVAILABLE")
        event = _decode_native_object(raw)
        base = _object(_object(event.get("pull_request")).get("base"))
        if (event.get("action") != "edited"
                or _object(event.get("repository")).get("full_name") != repo
                or not _sha(base.get("sha"))):
            return hold("EDIT_EVENT_IDENTITY_UNPROVEN")
        producer, descriptor_blob = read_reviewed_native_producer(
            root, base_sha=base["sha"], repository_id=_object(event.get("repository")).get("id"),
            branch=base.get("ref"))
    except NativeProducerInputError as exc:
        return hold("EDIT_" + str(exc))
    except (OSError, ValueError, TypeError, RecursionError, DevflowMCPError, subprocess.SubprocessError):
        return hold("EDIT_PROTECTED_BASE_INPUT_UNAVAILABLE")
    decision = assess_metadata_edit_admission(
        reader, repo, event, env["GITHUB_SHA"], producer, now=now)
    return decision | {
        "base_checkout_sha": base["sha"], "producer_blob_sha": descriptor_blob,
        "workflow_blob_sha": producer.workflow_blob_sha,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-root", type=Path, required=True)
    args = parser.parse_args(argv)
    # Deliberately use the existing unauthenticated public read path. Private
    # repository read permissions are a separate caller admission boundary.
    result = native_metadata_edit_entry(
        GitHubReader(), args.base_root, dict(os.environ), now=datetime.now(timezone.utc))
    print(json.dumps(result, ensure_ascii=True, sort_keys=True))
    return 0 if result["action"] == "KEEP_NATIVE_CHECK" else 1


if __name__ == "__main__":
    raise SystemExit(main())
