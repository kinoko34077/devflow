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
import re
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
    parse_native_candidate_request, read_native_candidate_evidence, read_pr_verification,
)
from tools.control_semantic_postmerge_event import validate_pr_owner_metadata_event
from tools.marker_json import _reject_duplicate_json_keys
from tools.devflow_mcp_core import DevflowMCPError, GitHubReader, normalize_repository


def _assess_metadata_edit_admission_once(
    reader: GitHubReader, repository: str, event: dict, event_checkout_sha: str,
    producer: NativeCandidateProducer, *, now: datetime,
) -> dict:
    """Decide whether an existing required native code check may remain.

    Only a native body/title edit with an unchanged, currently observed
    candidate and the latest successful reviewed native recipe qualifies.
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
        reader, repository, pr["number"], producer, now=now)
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
        if (event_commit.get("sha") != event_checkout_sha
                or _object(event_commit.get("tree")).get("sha") != evidence["target_tree"]
                or not isinstance(parents, list)
                or [_object(p).get("sha") for p in parents] != [base["sha"], head["sha"]]):
            return result("REQUIRE_NATIVE_RECHECK", "EDIT_CANDIDATE_CHANGED")
    current_metadata = _object(evidence.get("metadata"))
    if (current_metadata.get("status") != "VALID"
            or current_metadata.get("input_digest") != expected_metadata):
        return result("HOLD", "EDIT_METADATA_CHANGED_DURING_READ")

    # Re-read after collecting the job/recipe evidence. This is deliberately
    # not atomic with a future merge; GitHub's separate native gate remains.
    live = read_pr_verification(reader, repository, pr["number"], include_source_identity=True)
    live_source = _object(live.get("source_identity"))
    live_candidate = _object(live.get("candidate"))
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


# Repository-specific data, read from the caller's protected base Git object.
# No consumer-specific judgment implementation or API scope is embedded here.
_PRODUCER_PATH = ".devflow/native-ci-producer.json"
_RECIPE_PATH = re.compile(r"\.github/workflows/[A-Za-z0-9_-][A-Za-z0-9_.-]*\.ya?ml\Z")
_EVENT_LIMIT = 2 * 1024 * 1024
_PRODUCER_LIMIT = 64 * 1024


def _decode_object(raw: bytes) -> dict:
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
        event = _decode_object(raw)
        base = _object(_object(event.get("pull_request")).get("base"))
        if (event.get("action") != "edited"
                or _object(event.get("repository")).get("full_name") != repo
                or not _sha(base.get("sha"))):
            return hold("EDIT_EVENT_IDENTITY_UNPROVEN")
        checkout = _git_base(root, "rev-parse", "--verify", "HEAD").decode("ascii").strip()
        top = Path(_git_base(root, "rev-parse", "--show-toplevel").decode("utf-8").strip()).resolve()
        if checkout != base["sha"] or top != root:
            return hold("EDIT_BASE_CHECKOUT_UNPROVEN")
        descriptor_blob = _git_blob(root, _PRODUCER_PATH)
        size = int(_git_base(root, "cat-file", "-s", descriptor_blob).strip())
        if not 0 < size <= _PRODUCER_LIMIT:
            return hold("EDIT_PRODUCER_DECLARATION_INVALID")
        descriptor = _decode_object(_git_base(root, "cat-file", "blob", descriptor_blob))
        fields = set(NativeCandidateProducer.__dataclass_fields__) - {"workflow_blob_sha"}
        if set(descriptor) != fields:
            return hold("EDIT_PRODUCER_DECLARATION_INVALID")
        path = descriptor.get("workflow_path")
        if type(path) is not str or _RECIPE_PATH.fullmatch(path) is None:
            return hold("EDIT_PRODUCER_DECLARATION_INVALID")
        blob = _git_blob(root, path)
        producer = parse_native_candidate_request({"producer": descriptor | {"workflow_blob_sha": blob}})
        if (producer.branch != base.get("ref")
                or producer.repository_id != _object(event.get("repository")).get("id")):
            return hold("EDIT_PRODUCER_DECLARATION_INVALID")
    except (OSError, ValueError, TypeError, RecursionError, DevflowMCPError, subprocess.SubprocessError):
        return hold("EDIT_PROTECTED_BASE_INPUT_UNAVAILABLE")
    decision = assess_metadata_edit_admission(
        reader, repo, event, env["GITHUB_SHA"], producer, now=now)
    return decision | {
        "base_checkout_sha": checkout, "producer_blob_sha": descriptor_blob,
        "workflow_blob_sha": blob,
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
