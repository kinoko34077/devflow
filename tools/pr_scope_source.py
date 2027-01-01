"""Bounded authenticated read-only source observation for the existing PR reconciler."""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import re
import subprocess
from typing import Any, Callable
from urllib.parse import quote

from devflow_mapped_read.github_pages import iter_list_pages

from tools import github_issue_trust, kaep_mailbox_codec
from tools.control_semantic_postmerge_event import validate_pr_owner_metadata_event
from tools.devflow_mcp_core import DevflowMCPError, verify_observed_issue_identity
from tools.development_reconciler import evaluate_pr
from tools.marker_json import parse_json_object_block

_API = "https://api.github.com/repos/"
_WEB = "https://github.com/"
_REPO = re.compile(r"kinoko34077/[A-Za-z0-9_.-]+\Z")
_SHA = re.compile(r"[0-9a-f]{40}\Z")
_BODY_SHA = re.compile(r"[0-9a-f]{64}\Z")
_PR_REF = re.compile(r"kinoko34077/[A-Za-z0-9_.-]+#[1-9][0-9]*\Z")
SCOPE_EVENT_MARKER = "<!-- devflow-pr-scope-acceptance -->"
_EVENT_REPOSITORY = "kinoko34077/devflow"
_SOURCE_FIELDS = {
    "task_ref", "issue_body_sha256", "acceptance_scope", "status",
    "evidence_refs", "excluded_scopes", "pr_ref", "pr_head_sha",
    "reconciliation_facts", "evidence_ref_sha256",
}
_GATE_FIELDS = {"task_kind", "acceptance_satisfied", "owning_blocker",
                "human_gate", "external_wait", "revertible"}


# GitHub's PR files listing stops at 3000 entries.
_MAX_PR_FILES = 3000
_FILE_STATUSES = {"added", "removed", "modified", "renamed", "copied", "changed", "unchanged"}
_POLICY_ROOTS = {".github", ".devflow"}
_POLICY_NAMES = {"agents.md", "claude.md", "review.md", "pyproject.toml",
                 "setup.py", "setup.cfg", "requirements.txt", "requirements-dev.txt",
                 "poetry.lock", "uv.lock", "pipfile", "pipfile.lock",
                 ".gitmodules", ".gitattributes"}


class ScopeSourceError(ValueError):
    pass


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise ScopeSourceError(reason)


def _path_parts(path: Any) -> tuple[str, ...] | None:
    if not isinstance(path, str) or any(ord(c) < 32 or c == "\\" for c in path):
        return None
    parts = tuple(path.casefold().split("/"))
    return None if any(part in ("", ".", "..") for part in parts) else parts


def _diff_paths(diff: Any) -> set[tuple[str, ...]] | None:
    """Every path a complete PR files listing touches, or None if unusable."""
    if not isinstance(diff, dict):
        return None
    files, count = diff.get("files"), diff.get("changed_files")
    if (not isinstance(files, list) or type(count) is not int
            or not 0 < count < _MAX_PR_FILES or len(files) != count):
        return None
    paths, names = set(), set()
    for row in files:
        if not isinstance(row, dict):
            return None
        status, name = row.get("status"), row.get("filename")
        if not isinstance(status, str) or status not in _FILE_STATUSES:
            return None
        moved = status in ("renamed", "copied")
        if moved != ("previous_filename" in row) or not isinstance(name, str) or name in names:
            return None
        names.add(name)
        for path in (name, row["previous_filename"]) if moved else (name,):
            parts = _path_parts(path)
            if parts is None:
                return None
            paths.add(parts)
    return paths


def classify_diff_scope(left: Any, right: Any) -> str:
    """Compare two PR diffs: "INDEPENDENT", "OVERLAP" or "UNKNOWN".

    Each side is {"files": <GitHub PR files rows>, "changed_files": <PR count>}.
    Equal or parent/child paths overlap, a rename or copy counts both paths,
    and a change to shared policy overlaps everything. "INDEPENDENT" is about
    paths only: it grants nothing and does not replace the base, check and
    review evaluation made right before integration.
    """
    mine, theirs = _diff_paths(left), _diff_paths(right)
    if mine is None or theirs is None:
        return "UNKNOWN"
    return _classify_paths(mine, theirs, policy_changes=mine | theirs)


def _classify_paths(left, right, *, policy_changes) -> str:
    if any(path[0] in _POLICY_ROOTS or path[-1] in _POLICY_NAMES for path in policy_changes):
        return "OVERLAP"
    for one, other in ((left, right), (right, left)):
        if any(path[:size] in other for path in one for size in range(1, len(path) + 1)):
            return "OVERLAP"
    return "INDEPENDENT"


def classify_source_scope(scope_paths: Any, diff: Any) -> str:
    """Compare an observed source dependency closure to one complete PR diff.

    Reading a shared policy file alone does not globally conflict with changes.
    A change to any shared policy/toolchain file does. This is path observation
    only, not authority; identity, freshness and Claim remain caller obligations.
    """
    if not isinstance(scope_paths, list) or not scope_paths:
        return "UNKNOWN"
    scope, names = set(), set()
    for path in scope_paths:
        parts = _path_parts(path)
        if parts is None or path in names:
            return "UNKNOWN"
        names.add(path)
        scope.add(parts)
    changed = _diff_paths(diff)
    if changed is None:
        return "UNKNOWN"
    return _classify_paths(scope, changed, policy_changes=changed)


def _comment_identity(comment: dict, repo: str, owner: int, number: int) -> None:
    _require(isinstance(comment, dict) and type(comment.get("id")) is int
             and comment["id"] == number
             and comment.get("issue_url") == f"{_API}{repo}/issues/{owner}"
             and comment.get("html_url") == f"{_WEB}{repo}/issues/{owner}#issuecomment-{number}",
             "SCOPE_COMMENT_IDENTITY_UNVERIFIED")


def _comment(get_json, repo: str, owner: int, number: int) -> dict:
    comment = get_json(f"{_API}{repo}/issues/comments/{number}")
    _comment_identity(comment, repo, owner, number)
    _require(github_issue_trust.is_trusted_issue_author(comment), "SCOPE_COMMENT_ACTOR_UNVERIFIED")
    return comment


def _time(value: Any) -> datetime:
    _require(isinstance(value, str), "COMMENT_TIME_UNVERIFIED")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    _require(parsed.tzinfo is not None, "COMMENT_TIME_UNVERIFIED")
    return parsed


def _typed_source(comment: dict) -> dict | None:
    return parse_json_object_block("\n" + str(comment.get("body") or "") + "\n",
                                   "\n```json\n", "\n```\n", label="PR scope decision")


def _resolve_marked_comment(current: dict, issue_number: int) -> tuple[int, str]:
    _require(isinstance(current.get("body"), str)
             and current["body"].startswith(SCOPE_EVENT_MARKER + "\n")
             and isinstance(current.get("created_at"), str)
             and current.get("created_at") == current.get("updated_at"),
             "SCOPE_MARKER_OR_ORIGINAL_REVISION_UNVERIFIED")
    source = _typed_source(current)
    _require(isinstance(source, dict) and set(source) == _SOURCE_FIELDS
             and source["task_ref"] == f"{_EVENT_REPOSITORY}#{issue_number}"
             and isinstance(source["pr_ref"], str)
             and re.fullmatch(re.escape(_EVENT_REPOSITORY) + r"#[1-9][0-9]*", source["pr_ref"]) is not None
             and isinstance(source["pr_head_sha"], str) and _SHA.fullmatch(source["pr_head_sha"]) is not None,
             "SCOPE_EVENT_SOURCE_REF_UNVERIFIED")
    return int(source["pr_ref"].rsplit("#", 1)[1]), source["pr_head_sha"]


def locate_manager_scope_marker(locator: str, get_json: Callable[[str], Any]) -> tuple[int, int, str, dict]:
    """Resolve a locator, not a notification body, to the current typed original.

    No event context, actor authority or effect permission is inferred from a
    URL. The caller reuses this original comment within the same observation;
    the collector still rebinds it to the complete current Owner mailbox.
    """
    match = re.fullmatch(re.escape(f"{_WEB}{_EVENT_REPOSITORY}/issues/")
                         + r"([1-9][0-9]*)#issuecomment-([1-9][0-9]*)", locator) if isinstance(locator, str) else None
    _require(match is not None, "MANAGER_SCOPE_MARKER_LOCATOR_INVALID")
    issue_number, comment_id = map(int, match.groups())
    current = _comment(get_json, _EVENT_REPOSITORY, issue_number, comment_id)
    number, head = _resolve_marked_comment(current, issue_number)
    return number, comment_id, head, current


def locate_scope_event(event: Any, env: dict[str, str],
                       get_json: Callable[[str], Any]) -> tuple[str, int, int, dict]:
    """Locate only a trusted explicit newly-created public same-repo decision.

    The event does not grant source authority; re-read the actual original
    comment, then the normal collector verifies the canonical Owner relation.
    """
    _require(isinstance(event, dict) and env.get("GITHUB_EVENT_NAME") == "issue_comment"
             and env.get("GITHUB_REPOSITORY") == _EVENT_REPOSITORY
             and env.get("GITHUB_ACTOR_ID") == "79015263"
             and env.get("GITHUB_ACTOR") == "kinoko34077"
             and env.get("GITHUB_TRIGGERING_ACTOR") == "kinoko34077"
             and event.get("action") == "created", "SCOPE_EVENT_ACTOR_OR_ACTION_UNVERIFIED")
    repo = event.get("repository") or {}
    issue, comment = event.get("issue") or {}, event.get("comment") or {}
    _require(isinstance(repo, dict) and repo.get("full_name") == _EVENT_REPOSITORY
             and repo.get("private") is False
             and isinstance(issue, dict) and isinstance(comment, dict)
             and issue.get("pull_request") is None
             and github_issue_trust.is_trusted_issue_author(issue)
             and github_issue_trust.is_trusted_issue_author(comment)
             and github_issue_trust.is_trusted_issue_author({"user": event.get("sender")})
             and type(issue.get("number")) is int and issue["number"] > 0
             and issue.get("html_url") == f"{_WEB}{_EVENT_REPOSITORY}/issues/{issue['number']}"
             and type(comment.get("id")) is int and comment["id"] > 0
             and isinstance(comment.get("body"), str)
             and comment["body"].startswith(SCOPE_EVENT_MARKER + "\n"),
             "SCOPE_EVENT_IDENTITY_OR_MARKER_UNVERIFIED")
    issue_number, comment_id = issue["number"], comment["id"]
    _comment_identity(comment, _EVENT_REPOSITORY, issue_number, comment_id)
    current = _comment(get_json, _EVENT_REPOSITORY, issue_number, comment_id)
    _require(current.get("body") == comment["body"]
             and current.get("created_at") == current.get("updated_at"),
             "SCOPE_EVENT_ORIGINAL_CHANGED")
    number, _ = _resolve_marked_comment(current, issue_number)
    return _EVENT_REPOSITORY, number, comment_id, current


def _valid_gates(gates: Any) -> bool:
    return (isinstance(gates, dict) and set(gates) == _GATE_FIELDS
            and gates["task_kind"] in ("FINITE", "TRACKER", "REPOSITORY_CONTROL")
            and gates["acceptance_satisfied"] is False
            and all(type(gates[key]) is bool for key in _GATE_FIELDS - {"task_kind"}))


def _complete_mailbox(get_json, repo: str, owner: int, count: int) -> dict[int, dict]:
    """Use the native Owner count and complete bounded page progression."""
    _require(type(count) is int and count > 0, "OWNER_MAILBOX_COUNT_UNVERIFIED")
    rows = {}
    pages = iter_list_pages(
        lambda page: (get_json(f"{_API}{repo}/issues/{owner}/comments?per_page=100&page={page}"), None),
        per_page=100, max_pages=count // 100 + 1)
    exhausted = False
    for page in pages:
        for row in page.rows:
            _require(isinstance(row, dict) and type(row.get("id")) is int
                     and row["id"] > 0 and row["id"] not in rows, "OWNER_MAILBOX_IDENTITY_DRIFT")
            _comment_identity(row, repo, owner, row["id"])
            rows[row["id"]] = row
        exhausted = not page.has_next
    _require(exhausted and len(rows) == count, "OWNER_MAILBOX_INCOMPLETE")
    return rows


def _evidence_only_progress_ids(rows: dict, task_ref: str) -> set[int]:
    """Recognize canonical correlated reference-only observations once.

    This is neither a decision nor evidence verification. Arbitrary text
    (including transport-adjacent prose) remains potentially authoritative.
    """
    codec = kaep_mailbox_codec
    mail = {}
    keys = set()
    try:
        for entry in rows.values():
            if not (github_issue_trust.is_trusted_issue_author(entry)
                    and codec.has_kaep_marker(entry.get("body"))):
                continue
            msg = codec.decode_comment(entry["body"], task_ref=task_ref)
            if msg["message_id"] in mail or msg["idempotency_key"] in keys:
                return set()
            original = (entry["created_at"] == entry["updated_at"]
                        and codec.encode_comment(msg) == entry["body"])
            mail[msg["message_id"]] = entry, msg, original
            keys.add(msg["idempotency_key"])
    except (codec.InvalidMessage, KeyError, TypeError, ValueError):
        return set()
    eligible = set()
    for row, msg, original in mail.values():
        refs = msg["evidence_refs"]
        if not (original and msg["kind"] == "PROGRESS" and msg["intent"] == "REPORT"
                and msg["scope"]["effect"] == "READ_ONLY" and refs
                and msg["payload"]["text"] == "\n".join(refs)):
            continue
        # Direct canonical root request; no inferred intermediary.
        parent_row, parent, parent_original = mail.get(msg["in_reply_to"], (None, None, False))
        if not (parent_original
                and (_time(parent_row["created_at"]), parent_row["id"])
                    < (_time(row["created_at"]), row["id"])
                and parent["kind"] == "REQUEST" and parent["in_reply_to"] is None
                and parent["intent"] in ("PING", "ANALYZE", "REPORT")
                and parent["scope"] == msg["scope"]):
            continue
        try:
            codec.verify_reply_chain([parent, msg])
        except codec.InvalidMessage:
            continue
        eligible.add(row["id"])
    return eligible


_SESSION_RECORD = re.compile(
    r"\A\s*(?:#{1,6} Execution Session Record[ \t]*\r?\n\s*)?Execution-Session-ID:[ \t]*\S")


def _is_unrelated_session_record(body: Any, pr_ref: str, head: str) -> bool:
    """A Session Record that never names this PR cannot change its decision.

    Session Records are short-lived worker context, never Owner authority
    (AGENTS.md). Every other kind of later comment still holds.
    """
    if not isinstance(body, str) or _SESSION_RECORD.match(body) is None:
        return False
    number = pr_ref.rsplit("#", 1)[-1]
    named = rf"(?i)(?:#|/pull/|\bPR[ \t]*#?)0*{re.escape(number)}(?!\d)|{re.escape(head[:7])}"
    return re.search(named, body) is None


def _reconcile_mailbox(rows: dict, decision: dict, *, task_ref: str, pr_ref: str,
                       digest: str, refs: dict[int, tuple[str, str]], now: datetime,
                       head: str) -> None:
    selected_id = decision["id"]
    current = rows.get(selected_id)
    _require(isinstance(current, dict) and github_issue_trust.is_trusted_issue_author(current)
             and all(current.get(key) == decision.get(key) for key in ("body", "created_at", "updated_at")),
             "SCOPE_DECISION_CHANGED_DURING_READ")
    selected_at = _time(decision["created_at"])
    for number, (url, expected_hash) in refs.items():
        ref = rows.get(number)
        _require(isinstance(ref, dict) and github_issue_trust.is_trusted_issue_author(ref)
                 and ref.get("html_url") == url and isinstance(ref.get("body"), str)
                 and hashlib.sha256(ref["body"].encode()).hexdigest() == expected_hash
                 and (_time(ref.get("created_at")), number) < (selected_at, selected_id)
                 and _time(ref.get("created_at")) <= _time(ref.get("updated_at")) <= selected_at,
                 "SCOPE_EVIDENCE_REF_REVISION_UNVERIFIED")
    progress_ids = None
    for number, row in rows.items():
        if number == selected_id or number in refs or not github_issue_trust.is_trusted_issue_author(row):
            continue
        created, updated = _time(row.get("created_at")), _time(row.get("updated_at"))
        _require(created <= updated <= now, "OWNER_COMMENT_TIME_UNVERIFIED")
        newer = ((created, number) > (selected_at, selected_id)
                 or updated > selected_at or (updated == selected_at and updated > created))
        if not newer:
            continue
        # A strictly reference-only KAEP observation is not a decision.
        if kaep_mailbox_codec.has_kaep_marker(row.get("body")):
            if progress_ids is None:
                progress_ids = _evidence_only_progress_ids(rows, task_ref)
            if number in progress_ids:
                continue
        if _is_unrelated_session_record(row.get("body"), pr_ref, head):
            continue
        # A later explicit, separate PR decision with no broader blocker can
        # be ignored. Unknown prose, edits and same-PR decisions cannot.
        other = _typed_source(row)
        _require(isinstance(other, dict) and set(other) == _SOURCE_FIELDS
                 and created == updated and other["task_ref"] == task_ref
                 and other["issue_body_sha256"] == digest
                 and isinstance(other["pr_ref"], str) and _PR_REF.fullmatch(other["pr_ref"]) is not None
                 and isinstance(other["pr_head_sha"], str) and _SHA.fullmatch(other["pr_head_sha"]) is not None
                 and isinstance(other["status"], str) and other["status"] in ("SATISFIED", "UNSATISFIED", "UNKNOWN")
                 and isinstance(other["acceptance_scope"], str) and bool(other["acceptance_scope"].strip())
                 and isinstance(other["evidence_refs"], list) and all(isinstance(ref, str) for ref in other["evidence_refs"])
                 and isinstance(other["evidence_ref_sha256"], dict)
                 and set(other["evidence_ref_sha256"]) == set(other["evidence_refs"])
                 and all(isinstance(value, str) and _BODY_SHA.fullmatch(value) is not None
                         for value in other["evidence_ref_sha256"].values())
                 and isinstance(other["excluded_scopes"], list)
                 and all(isinstance(value, str) and value.strip() for value in other["excluded_scopes"])
                 and _valid_gates(other["reconciliation_facts"]),
                 "NEWER_OWNER_DECISION_UNKNOWN")
        _require(other["pr_ref"] != pr_ref, "NEWER_SCOPE_DECISION_EXISTS")
        other_gates = other["reconciliation_facts"]
        _require(not any(other_gates[key] for key in ("owning_blocker", "human_gate", "external_wait")),
                 "NEWER_OWNER_BLOCKER_OBSERVED")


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


def _required_checks(get_json, repository: str, branch_snapshot: dict, head: str) -> tuple[str, list[str]]:
    # The ordinary Contents-read branch endpoint supplies current base and
    # native protection contexts/app IDs in the same response. Do not demand
    # a separate Administration-read protection endpoint.
    protection = branch_snapshot.get("protection") or {}
    required = protection.get("required_status_checks") or {}
    _require(branch_snapshot.get("protected") is True and protection.get("enabled") is True
             and required.get("enforcement_level") in ("everyone", "non_admins"),
             "REQUIRED_BRANCH_PROTECTION_UNVERIFIED")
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
    _require(len(runs) == total and all(type(run.get("id")) is int and run["id"] > 0 for run in runs)
             and len({run["id"] for run in runs}) == len(runs), "CHECK_RUN_SOURCE_INCOMPLETE")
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


_REVIEW_THREADS_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    nameWithOwner
    pullRequest(number: $number) {
      number url headRefOid reviewDecision
      reviewThreads(first: 100, after: $cursor) {
        nodes { id isResolved }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""


def _native_review_blockers(native_reviews: list[dict], get_graphql, repository: str,
                            pr_number: int, head: str) -> tuple[bool, bool]:
    """Distinguish outstanding native review state from formal readiness."""
    _require(isinstance(native_reviews, list), "NATIVE_REVIEWS_UNVERIFIED")
    latest: dict[int, tuple[tuple[datetime, int], str]] = {}
    for review in native_reviews:
        _require(isinstance(review, dict) and review.get("state") in
                 ("COMMENTED", "PENDING", "DISMISSED", "APPROVED", "CHANGES_REQUESTED"),
                 "NATIVE_REVIEW_STATE_UNVERIFIED")
        state = review["state"]
        if state not in ("APPROVED", "CHANGES_REQUESTED"):
            # A comment by another reviewer cannot clear a request. A
            # dismissed review is itself no longer a decisive submission.
            continue
        actor = (review.get("user") or {}).get("id")
        review_id = review.get("id")
        _require(type(actor) is int and actor > 0 and type(review_id) is int and review_id > 0,
                 "NATIVE_REVIEW_ACTOR_UNVERIFIED")
        order = (_time(review.get("submitted_at")), review_id)
        previous = latest.get(actor)
        if previous is None or order > previous[0]:
            latest[actor] = (order, state)
    requests = any(state == "CHANGES_REQUESTED" for _, state in latest.values())
    owner, name = repository.split("/", 1)
    cursor, seen_cursors, seen_threads = None, set(), set()
    decisions, unresolved = set(), False
    for _ in range(20):
        result = get_graphql(_REVIEW_THREADS_QUERY,
                             {"owner": owner, "name": name, "number": pr_number, "cursor": cursor})
        _require(isinstance(result, dict) and not result.get("errors"), "REVIEW_THREADS_UNAVAILABLE")
        source = (result.get("data") or {}).get("repository") or {}
        pull = source.get("pullRequest") or {}
        _require(source.get("nameWithOwner") == repository and type(pull.get("number")) is int
                 and pull["number"] == pr_number and pull.get("url") == f"{_WEB}{repository}/pull/{pr_number}"
                 and pull.get("headRefOid") == head and "reviewDecision" in pull
                 and pull["reviewDecision"] in (None, "APPROVED", "CHANGES_REQUESTED", "REVIEW_REQUIRED"),
                 "REVIEW_THREADS_IDENTITY_UNVERIFIED")
        decisions.add(pull["reviewDecision"])
        _require(len(decisions) == 1, "NATIVE_REVIEW_DECISION_CHANGED")
        threads = pull.get("reviewThreads") or {}
        page = threads.get("pageInfo") or {}
        nodes = threads.get("nodes")
        _require(isinstance(nodes, list) and type(page.get("hasNextPage")) is bool,
                 "REVIEW_THREADS_INCOMPLETE")
        for node in nodes:
            _require(isinstance(node, dict) and isinstance(node.get("id"), str) and node["id"]
                     and node["id"] not in seen_threads and type(node.get("isResolved")) is bool,
                     "REVIEW_THREAD_STATE_UNVERIFIED")
            seen_threads.add(node["id"])
            unresolved |= not node["isResolved"]
        if not page["hasNextPage"]:
            return requests or "CHANGES_REQUESTED" in decisions, unresolved
        cursor = page.get("endCursor")
        _require(isinstance(cursor, str) and cursor and cursor not in seen_cursors,
                 "REVIEW_THREADS_INCOMPLETE")
        seen_cursors.add(cursor)
    raise ScopeSourceError("REVIEW_THREADS_INCOMPLETE")


def collect_scope_candidate(*, repository: str, pr_number: int, comment_id: int,
                            pr: dict[str, Any], readiness: Any, formal_required: bool,
                            different_required: bool, get_json: Callable[[str], Any],
                            native_reviews: list[dict], get_graphql: Callable[[str, dict[str, Any]], Any],
                            now: datetime, clock: Callable[[], datetime] | None = None,
                            selected_comment: dict | None = None) -> dict[str, Any]:
    """Observe explicit scoped decision and native evidence, never execute a transition.

    Trust is limited to the canonical Owner account's declared scoped facts;
    this is not cryptographic human approval or semantic acceptance inference.
    """
    clock = clock or (lambda: datetime.now(timezone.utc))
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
        request_changes, unresolved_threads = _native_review_blockers(
            native_reviews, get_graphql, repository, pr_number, head)
        output["native_review_blockers"] = {"request_changes": request_changes,
                                             "unresolved_threads": unresolved_threads}
        # Native readiness alone is not proof of blocker resolution. With no
        # explicit classification of unresolved threads, fail closed rather
        # than invent a non-blocking finding.
        _require(not unresolved_threads, "UNRESOLVED_REVIEW_THREADS_NEED_ASSESSMENT")
        thread_observed_at = clock()
        if selected_comment is None:
            decision_comment = _comment(get_json, owner_repo, owner_number, comment_id)
        else:
            _comment_identity(selected_comment, owner_repo, owner_number, comment_id)
            _require(github_issue_trust.is_trusted_issue_author(selected_comment),
                     "SCOPE_COMMENT_ACTOR_UNVERIFIED")
            decision_comment = selected_comment
        created = decision_comment.get("created_at")
        _require(isinstance(created, str) and created == decision_comment.get("updated_at")
                 and _time(created) <= now,
                 "SCOPE_DECISION_EDIT_HISTORY_UNVERIFIED")
        source = _typed_source(decision_comment)
        _require(isinstance(source, dict) and set(source) == _SOURCE_FIELDS,
                 "SCOPE_TYPED_DECISION_MISSING_OR_INVALID")
        _require(source["task_ref"] == task_ref and source["pr_ref"] == output["canonical_pr_ref"]
                 and source["pr_head_sha"] == head, "SCOPE_DECISION_IDENTITY_MISMATCH")
        gates = source.pop("reconciliation_facts")
        _require(_valid_gates(gates), "PARTIAL_SCOPE_GATE_FACTS_UNVERIFIED")
        ref_hashes = source.pop("evidence_ref_sha256")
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
        _require(isinstance(ref_hashes, dict) and set(ref_hashes) == set(refs)
                 and all(isinstance(value, str) and _BODY_SHA.fullmatch(value) is not None
                         for value in ref_hashes.values()), "SCOPE_EVIDENCE_REF_HASHES_INVALID")
        prefix = f"{_WEB}{owner_repo}/issues/{owner_number}#issuecomment-"
        bound_refs = {}
        for ref in refs:
            _require(ref.startswith(prefix) and re.fullmatch(r"[1-9][0-9]*", ref[len(prefix):]) is not None
                     and int(ref[len(prefix):]) != comment_id, "SCOPE_EVIDENCE_REF_NOT_OWNER")
            bound_refs[int(ref[len(prefix):])] = (ref, ref_hashes[ref])
        live_base = get_json(f"{_API}{repository}/branches/{quote(branch, safe='')}")
        _require(live_base.get("name") == branch and (live_base.get("commit") or {}).get("sha") == base,
                 "PR_BASE_STALE")
        branch_at = clock()
        checks, required_checks = _required_checks(get_json, repository, live_base, head)
        checks_at = clock()
        fresh_pr = get_json(f"{_API}{repository}/pulls/{pr_number}")
        _require(_pr_identity(fresh_pr, repository, pr_number) == (head, base, branch, body),
                 "PR_EVIDENCE_CHANGED_DURING_READ")
        pr_at = clock()
        mailbox = _complete_mailbox(get_json, owner_repo, owner_number, issue.get("comments"))
        mailbox_at = clock()
        _reconcile_mailbox(mailbox, decision_comment, task_ref=task_ref,
                           pr_ref=output["canonical_pr_ref"], digest=digest,
                           refs=bound_refs, now=mailbox_at, head=head)
        current_issue = get_json(f"{_API}{owner_repo}/issues/{owner_number}")
        verify_observed_issue_identity(current_issue, owner_repo, owner_number)
        owner_at = clock()
        _require(github_issue_trust.is_trusted_issue_author(current_issue)
                 and current_issue.get("state") == "open" and current_issue.get("body") == issue["body"]
                 and current_issue.get("comments") == len(mailbox), "OWNER_CHANGED_DURING_READ")
        # The source is a trusted explicit bounded decision, not a human
        # approval, and the observation cannot grant effect authority.
        packet = {**source, "issue_read_at": owner_at.isoformat(),
                  "source_verified": True, "source_complete": True, "decision_authorized": True}
        evidence = {**gates, "task_ref": task_ref, "task_open": True,
                    "pr_number": pr_number, "pr_state": "OPEN", "pr_head_sha": head,
                    "expected_head_sha": head, "checks": checks, "formal_review": "PASS",
                    "different_reviewer_required": different_required, "different_reviewer": "PASS",
                    "request_changes": request_changes, "blocking_finding": unresolved_threads, "mergeable": True,
                    "current_state_changed": False, "control_changed": False, "evidence_complete": True}
        decision = evaluate_pr(evidence, scope_acceptance_evidence=packet,
                               observed_issue_body_sha256=digest,
                               observed_pr_ref=output["canonical_pr_ref"], now=owner_at)
        _require(decision.transition != "MERGE_PR" or decision.pr_ref == output["canonical_pr_ref"],
                 "PR_TRANSITION_REF_UNVERIFIED")
        return {**output, "status": "NEEDS_EVIDENCE" if decision.disposition == "NEEDS_EVIDENCE" else "OBSERVED",
                "owner_ref": task_ref, "owner_body_sha256": digest,
                "scope_source": decision_comment["html_url"], "observed_at": owner_at.isoformat(),
                "source_observed_at": {"review": now.isoformat(), "native_review_threads": thread_observed_at.isoformat(),
                                       "branch_protection": branch_at.isoformat(), "checks": checks_at.isoformat(),
                                       "pr": pr_at.isoformat(), "owner_mailbox": mailbox_at.isoformat(),
                                       "owner_revision": owner_at.isoformat()},
                "review_id": readiness.matched_review_id, "required_checks": required_checks,
                "decision": asdict(decision)}
    except ScopeSourceError as exc:
        return {**output, "reason": str(exc)}
    except (DevflowMCPError, ValueError, OSError, subprocess.SubprocessError, KeyError,
            TypeError, AttributeError, RecursionError):
        return {**output, "reason": "SCOPE_SOURCE_UNAVAILABLE_OR_INVALID"}
