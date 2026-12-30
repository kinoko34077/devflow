"""Bounded authenticated read-only source observation for the existing PR reconciler."""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import re
import subprocess
from typing import Any, Callable
from urllib.parse import quote

from tools import github_issue_trust
from tools.control_semantic_postmerge_event import validate_pr_owner_metadata_event
from tools.devflow_mcp_core import DevflowMCPError, verify_observed_issue_identity
from tools.development_reconciler import evaluate_pr
from tools.marker_json import parse_json_object_block

_API = "https://api.github.com/repos/"
_WEB = "https://github.com/"
_REPO = re.compile(r"kinoko34077/[A-Za-z0-9_.-]+\Z")
_SHA = re.compile(r"[0-9a-f]{40}\Z")
_SOURCE_FIELDS = {
    "task_ref", "issue_body_sha256", "acceptance_scope", "status",
    "evidence_refs", "excluded_scopes", "pr_ref", "pr_head_sha",
    "reconciliation_facts",
}
_GATE_FIELDS = {"task_kind", "acceptance_satisfied", "owning_blocker",
                "human_gate", "external_wait", "revertible"}


class ScopeSourceError(ValueError):
    pass


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise ScopeSourceError(reason)


def _comment(get_json, repo: str, owner: int, number: int) -> dict:
    comment = get_json(f"{_API}{repo}/issues/comments/{number}")
    _require(isinstance(comment, dict) and type(comment.get("id")) is int
             and comment["id"] == number
             and comment.get("issue_url") == f"{_API}{repo}/issues/{owner}"
             and comment.get("html_url") == f"{_WEB}{repo}/issues/{owner}#issuecomment-{number}"
             and github_issue_trust.is_trusted_issue_author(comment),
             "SCOPE_COMMENT_IDENTITY_OR_ACTOR_UNVERIFIED")
    return comment


def _pr_identity(pr: dict, repository: str, number: int) -> tuple:
    base, head = pr.get("base") or {}, pr.get("head") or {}
    base_repo = base.get("repo") or {}
    _require(type(pr.get("number")) is int and pr["number"] == number
             and pr.get("html_url") == f"{_WEB}{repository}/pull/{number}"
             and base_repo.get("full_name") == repository
             and isinstance(base.get("ref"), str) and base.get("ref") == base_repo.get("default_branch")
             and isinstance(base.get("sha"), str) and _SHA.fullmatch(base["sha"]) is not None
             and isinstance(head.get("sha"), str) and _SHA.fullmatch(head["sha"]) is not None
             and pr.get("state") == "open" and pr.get("draft") is False
             and pr.get("mergeable") is True and isinstance(pr.get("body"), str),
             "PR_CURRENT_IDENTITY_OR_STATE_UNVERIFIED")
    return head["sha"], base["sha"], base["ref"], pr["body"]


def _required_checks(get_json, repository: str, branch: str, head: str) -> tuple[str, list[str]]:
    branch_url = f"{_API}{repository}/branches/{quote(branch, safe='')}"
    protection = get_json(branch_url + "/protection")
    required = (protection.get("required_status_checks") or {})
    contexts, checks = required.get("contexts"), required.get("checks")
    _require(isinstance(contexts, list) and contexts
             and all(isinstance(x, str) and x for x in contexts)
             and len(set(contexts)) == len(contexts) and isinstance(checks, list),
             "REQUIRED_CHECKS_UNVERIFIED")
    mapping = {}
    for check in checks:
        _require(isinstance(check, dict) and isinstance(check.get("context"), str)
                 and check["context"] not in mapping and type(check.get("app_id")) is int
                 and check["app_id"] > 0, "REQUIRED_CHECK_APP_UNVERIFIED")
        mapping[check["context"]] = check["app_id"]
    _require(set(mapping) == set(contexts), "REQUIRED_CHECKS_UNVERIFIED")
    runs, total = [], None
    for page in range(1, 21):
        response = get_json(f"{_API}{repository}/commits/{head}/check-runs?filter=latest&per_page=100&page={page}")
        batch, count = response.get("check_runs"), response.get("total_count")
        _require(isinstance(batch, list) and all(isinstance(x, dict) for x in batch)
                 and type(count) is int and count >= 0
                 and (total is None or total == count), "CHECK_RUN_SOURCE_INCOMPLETE")
        total = count
        runs.extend(batch)
        if len(runs) >= count:
            break
        _require(len(batch) == 100, "CHECK_RUN_SOURCE_INCOMPLETE")
    _require(len(runs) == total, "CHECK_RUN_SOURCE_INCOMPLETE")
    statuses = []
    for name, app_id in mapping.items():
        matching = [run for run in runs if run.get("name") == name
                    and (run.get("app") or {}).get("id") == app_id
                    and run.get("head_sha") == head]
        if len(matching) != 1:
            statuses.append("MISSING")
        elif matching[0].get("status") in ("queued", "in_progress", "waiting", "requested", "pending"):
            statuses.append("PENDING")
        elif matching[0].get("status") != "completed":
            statuses.append("MISSING")
        elif matching[0].get("conclusion") != "success":
            statuses.append("FAIL")
        else:
            statuses.append("PASS")
    status = next((value for value in ("MISSING", "FAIL", "PENDING")
                   if value in statuses), "PASS")
    return status, sorted(mapping)


def collect_scope_candidate(*, repository: str, pr_number: int, comment_id: int,
                            pr: dict[str, Any], readiness: Any, formal_required: bool,
                            different_required: bool, get_json: Callable[[str], Any],
                            now: datetime) -> dict[str, Any]:
    """Observe explicit scoped decision and native evidence, never execute a transition.

    Trust is limited to the canonical Owner account's declared scoped facts;
    this is not cryptographic human approval or semantic acceptance inference.
    """
    output = {"status": "NEEDS_EVIDENCE", "can_authorize_execution": False,
              "read_only": True, "canonical_pr_ref": None}
    try:
        _require(isinstance(repository, str) and _REPO.fullmatch(repository) is not None
                 and type(pr_number) is int and pr_number > 0
                 and type(comment_id) is int and comment_id > 0
                 and isinstance(now, datetime) and now.tzinfo is not None,
                 "SCOPE_REQUEST_INVALID")
        output["canonical_pr_ref"] = f"{repository}#{pr_number}"
        head, base, branch, body = _pr_identity(pr, repository, pr_number)
        metadata = validate_pr_owner_metadata_event(
            {"repository": {"full_name": repository, "default_branch": branch},
             "pull_request": pr}, repository, include_subject=True)
        _require(metadata.get("status") == "VALID" and metadata.get("reason") == "OWNER_DECLARATION_PRESENT",
                 "NON_CLOSING_OWNER_RELATION_UNVERIFIED")
        task_ref = metadata["subject"]
        owner_repo, owner_number = task_ref.rsplit("#", 1)
        owner_number = int(owner_number)
        _require(_REPO.fullmatch(owner_repo) is not None, "OWNER_REPOSITORY_UNVERIFIED")
        _require(formal_required is True and type(different_required) is bool
                 and readiness.ready is True and type(readiness.matched_review_id) is int,
                 "FORMAL_REVIEW_NOT_ESTABLISHED")
        decision_comment = _comment(get_json, owner_repo, owner_number, comment_id)
        created = decision_comment.get("created_at")
        _require(isinstance(created, str) and created == decision_comment.get("updated_at")
                 and datetime.fromisoformat(created.replace("Z", "+00:00")) <= now,
                 "SCOPE_DECISION_EDIT_HISTORY_UNVERIFIED")
        source = parse_json_object_block("\n" + str(decision_comment.get("body") or "") + "\n",
                                         "\n```json\n", "\n```\n", label="PR scope decision")
        _require(isinstance(source, dict) and set(source) == _SOURCE_FIELDS,
                 "SCOPE_TYPED_DECISION_MISSING_OR_INVALID")
        _require(source["task_ref"] == task_ref and source["pr_ref"] == output["canonical_pr_ref"]
                 and source["pr_head_sha"] == head, "SCOPE_DECISION_IDENTITY_MISMATCH")
        gates = source.pop("reconciliation_facts")
        _require(isinstance(gates, dict) and set(gates) == _GATE_FIELDS
                 and gates["task_kind"] in ("FINITE", "TRACKER", "REPOSITORY_CONTROL")
                 and gates["acceptance_satisfied"] is False
                 and all(type(gates[key]) is bool for key in _GATE_FIELDS - {"task_kind"}),
                 "PARTIAL_SCOPE_GATE_FACTS_UNVERIFIED")
        issue = get_json(f"{_API}{owner_repo}/issues/{owner_number}")
        verify_observed_issue_identity(issue, owner_repo, owner_number)
        _require(github_issue_trust.is_trusted_issue_author(issue) and isinstance(issue.get("body"), str)
                 and issue.get("state") == "open", "OWNER_CURRENT_SOURCE_UNVERIFIED")
        digest = hashlib.sha256(issue["body"].encode()).hexdigest()
        _require(digest == source["issue_body_sha256"], "STALE_OWNING_ISSUE_REVISION")
        refs = source["evidence_refs"]
        _require(isinstance(refs, list) and 1 <= len(refs) <= 8
                 and all(isinstance(ref, str) for ref in refs)
                 and len(set(refs)) == len(refs), "SCOPE_EVIDENCE_REFS_INVALID")
        prefix = f"{_WEB}{owner_repo}/issues/{owner_number}#issuecomment-"
        for ref in refs:
            _require(ref.startswith(prefix) and re.fullmatch(r"[1-9][0-9]*", ref[len(prefix):]) is not None
                     and int(ref[len(prefix):]) != comment_id, "SCOPE_EVIDENCE_REF_NOT_OWNER")
            _comment(get_json, owner_repo, owner_number, int(ref[len(prefix):]))
        checks, required_checks = _required_checks(get_json, repository, branch, head)
        live_base = get_json(f"{_API}{repository}/branches/{quote(branch, safe='')}")
        _require(live_base.get("name") == branch and (live_base.get("commit") or {}).get("sha") == base,
                 "PR_BASE_STALE")
        fresh_pr = get_json(f"{_API}{repository}/pulls/{pr_number}")
        _require(_pr_identity(fresh_pr, repository, pr_number) == (head, base, branch, body),
                 "PR_EVIDENCE_CHANGED_DURING_READ")
        # The source is a trusted explicit bounded decision, not a human
        # approval, and the observation cannot grant effect authority.
        packet = {**source, "issue_read_at": now.isoformat(),
                  "source_verified": True, "source_complete": True, "decision_authorized": True}
        evidence = {**gates, "task_ref": task_ref, "task_open": True,
                    "pr_number": pr_number, "pr_state": "OPEN", "pr_head_sha": head,
                    "expected_head_sha": head, "checks": checks, "formal_review": "PASS",
                    "different_reviewer_required": different_required, "different_reviewer": "PASS",
                    "request_changes": False, "blocking_finding": False, "mergeable": True,
                    "current_state_changed": False, "control_changed": False, "evidence_complete": True}
        decision = evaluate_pr(evidence, scope_acceptance_evidence=packet,
                               observed_issue_body_sha256=digest,
                               observed_pr_ref=output["canonical_pr_ref"], now=now)
        return {**output, "status": "NEEDS_EVIDENCE" if decision.disposition == "NEEDS_EVIDENCE" else "OBSERVED",
                "owner_ref": task_ref, "owner_body_sha256": digest,
                "scope_source": decision_comment["html_url"], "observed_at": now.isoformat(),
                "review_id": readiness.matched_review_id, "required_checks": required_checks,
                "decision": asdict(decision)}
    except ScopeSourceError as exc:
        return {**output, "reason": str(exc)}
    except (DevflowMCPError, ValueError, OSError, subprocess.SubprocessError, KeyError,
            TypeError, AttributeError, RecursionError):
        return {**output, "reason": "SCOPE_SOURCE_UNAVAILABLE_OR_INVALID"}
