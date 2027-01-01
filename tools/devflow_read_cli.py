"""Read-only Devflow Goal Context, bootstrap, work view and Agent Inbox without MCP tool registration.

Uses the same live Devflow service as the stdio MCP server. Does not schedule,
claim, mutate GitHub state or treat incomplete data as an empty work inventory.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import sys
from typing import Any

from tools import agent_inbox
from tools.ci_github_evidence import (
    parse_retained_artifact_request, read_native_ci_observation, read_retained_artifact_candidate,
    parse_native_candidate_request, read_declared_native_candidate_evidence,
)
from tools.devflow_mcp_core import DevflowMCPError, default_service, normalize_repository
from tools.devflow_read_errors import SAFE_READ_FAILURE_CODES, SAFE_ARGUMENT_FAILURE_CODES, failure_reason_code
from tools.native_owner_work_view import observe_native_owner_work_view
from tools.goal_plan_assessment import PlanAssessmentError, assess_plan, parse_plan_json
from tools.mapped_github_read import github_source_maps
from devflow_mapped_read import BATCH_SCHEMA, read_mapped, read_mapped_batch

OPERATIONS = (
    "issue-recent", "portfolio", "human-portfolio", "bootstrap", "work-view", "native-owner-work-view", "scoped-task", "inbox", "workspace", "issue-goal-context",
    "assess-issue-plan", "assess-outcome-observation", "mapped-read",
    "ci-pr-evidence", "ci-run-evidence", "ci-artifact-evidence", "ci-candidate-evidence",
)
MAX_INBOX_LIMIT = agent_inbox.MAX_INBOX_TASKS
CI_OPERATIONS = frozenset({"ci-pr-evidence", "ci-run-evidence", "ci-artifact-evidence", "ci-candidate-evidence"})


def _validate_ci_target(operation, repository, pr_number, run_id):
    if operation not in CI_OPERATIONS:
        if pr_number is not None or run_id is not None:
            raise ValueError("CI_TARGET_ON_OTHER_OPERATION")
        return None
    if type(repository) is not str or not repository.strip():
        raise ValueError("INVALID_REPOSITORY")
    repo = normalize_repository(repository)
    if operation == "ci-artifact-evidence":
        if any(type(v) is not int or v < 1 for v in (pr_number, run_id)):
            raise ValueError("INVALID_CI_TARGET")
        return repo, pr_number
    target, other = (pr_number, run_id) if operation in ("ci-pr-evidence", "ci-candidate-evidence") else (run_id, pr_number)
    if type(target) is not int or target < 1 or other is not None:
        raise ValueError("INVALID_CI_TARGET")
    return repo, target


def _compact_recent(window: dict[str, Any]) -> dict[str, Any]:
    """Newest first, ahead of the Issue body, without REST metadata.

    Terminal output is truncated from the end, and a raw window put the newest
    comments last behind several times their size in unused fields.
    """
    comments = [
        {
            **{key: row.get(key) for key in ("id", "created_at", "updated_at", "html_url")},
            "user": {key: (row.get("user") or {}).get(key) for key in ("id", "login")},
            "body": row.get("body"),
        }
        for row in reversed(window["comments"])
    ]
    rest = {key: value for key, value in window.items() if key not in ("comments", "issue")}
    return {**rest, "comments_order": "newest_first", "comments": comments, "issue": window["issue"]}


def read_operation(
    service: Any, *, operation: str, repository: str | None = None,
    recipient: str = "codex", limit: int = MAX_INBOX_LIMIT, offset: int = 0,
    work_status: str | None = None, issue_number: int | None = None,
    plan: dict[str, Any] | None = None,
    outcome: dict[str, Any] | None = None,
    include_recent_kaep: bool = False,
    include_published_supply: bool = False,
    mapped_request: dict[str, Any] | None = None,
    allowed_repositories: list[str] | None = None,
    pr_number: int | None = None, run_id: int | None = None,
    artifact_request: dict[str, Any] | None = None,
    candidate_request: dict[str, Any] | None = None,
) -> Any:
    """Delegate directly to the accepted, read-only MCP core implementation."""
    ci_target = _validate_ci_target(operation, repository, pr_number, run_id)
    if candidate_request is not None and operation != "ci-candidate-evidence":
        raise ValueError("CI_OPTIONS_CONFLICT")
    if artifact_request is not None and operation != "ci-artifact-evidence":
        raise ValueError("CI_OPTIONS_CONFLICT")
    if ci_target is not None:
        if (recipient != "codex" or limit != MAX_INBOX_LIMIT or offset != 0
                or work_status is not None or issue_number is not None
                or plan is not None or outcome is not None
                or include_recent_kaep is not False or include_published_supply is not False
                or mapped_request is not None or allowed_repositories is not None):
            raise ValueError("CI_OPTIONS_CONFLICT")
        if operation == "ci-artifact-evidence":
            target_sha, producer = parse_retained_artifact_request(artifact_request)
            return read_retained_artifact_candidate(
                service.reader, ci_target[0], pr_number, target_sha, run_id,
                producer, now=datetime.now(timezone.utc),
            ) | {"producer_approval_verified": False, "can_authorize_execution": False}
        if operation == "ci-candidate-evidence":
            producer = parse_native_candidate_request(candidate_request)
            return read_declared_native_candidate_evidence(
                service.reader, ci_target[0], pr_number, producer, now=datetime.now(timezone.utc),
            )
        return read_native_ci_observation(
            service.reader, ci_target[0], pr_number=pr_number, run_id=run_id,
        )
    if operation == "issue-recent":
        if (type(repository) is not str or not repository.strip()
                or type(issue_number) is not int or issue_number < 1):
            raise ValueError("INVALID_ISSUE_NUMBER")
        if (recipient != "codex" or type(limit) is not int or not 1 <= limit <= 100
                or offset != 0 or work_status is not None or plan is not None or outcome is not None
                or include_recent_kaep is not False or include_published_supply is not False
                or mapped_request is not None or allowed_repositories is not None):
            raise ValueError("INVALID_RECENT_DISCOVERY_OPTION")
        return _compact_recent(service.reader.read_recent_issue(repository, issue_number, limit=limit))
    if operation == "mapped-read":
        if (repository is not None or recipient != "codex" or limit != MAX_INBOX_LIMIT
                or offset != 0 or work_status is not None or issue_number is not None
                or plan is not None or outcome is not None
                or include_recent_kaep is not False or include_published_supply is not False):
            raise ValueError("MAPPED_READ_OPTIONS_CONFLICT")
        if type(mapped_request) is not dict or type(allowed_repositories) is not list or not allowed_repositories:
            raise ValueError("MAPPED_READ_REQUEST_OR_SCOPE_REQUIRED")
        read = (read_mapped_batch if mapped_request.get("schema_version") == BATCH_SCHEMA
                else read_mapped)
        return read(mapped_request, sources=github_source_maps(service.reader),
                    allowed_repositories=allowed_repositories)
    if mapped_request is not None or allowed_repositories is not None:
        raise ValueError("MAPPED_READ_OPTIONS_ON_OTHER_OPERATION")
    if operation == "portfolio":
        if repository is not None:
            raise ValueError("REPOSITORY_ON_PORTFOLIO_OPERATION")
        if (recipient != "codex" or limit != MAX_INBOX_LIMIT or offset != 0
                or work_status is not None):
            raise ValueError("INBOX_OPTIONS_ON_NON_INBOX_OPERATION")
    elif type(repository) is not str or not repository.strip():
        raise ValueError("INVALID_REPOSITORY")
    if plan is not None and operation != "assess-issue-plan":
        raise ValueError("PLAN_ON_NON_ASSESSMENT_OPERATION")
    if outcome is not None and operation != "assess-outcome-observation":
        raise ValueError("OUTCOME_ON_NON_ASSESSMENT_OPERATION")
    if type(include_recent_kaep) is not bool or (include_recent_kaep and operation != "workspace"):
        raise ValueError("INVALID_RECENT_DISCOVERY_OPTION")
    if type(include_published_supply) is not bool or (include_published_supply and operation != "workspace"):
        raise ValueError("INVALID_SUPPLY_OBSERVATION_OPTION")
    if operation in {"scoped-task", "issue-goal-context", "assess-issue-plan", "assess-outcome-observation"}:
        if type(issue_number) is not int or issue_number < 1:
            raise ValueError("INVALID_ISSUE_NUMBER")
        if operation == "assess-issue-plan" and plan is None:
            return assess_plan({}, plan)
    elif issue_number is not None:
        raise ValueError("ISSUE_NUMBER_ON_NON_ISSUE_OPERATION")
    elif plan is not None:
        raise ValueError("PLAN_ON_NON_ASSESSMENT_OPERATION")
    if operation == "portfolio":
        return service.get_portfolio_projection()
    if operation == "human-portfolio":
        return service.get_human_portfolio(repository)
    if operation == "bootstrap":
        return service.bootstrap_repository(repository)
    if operation == "work-view":
        return service.get_repository_work_view(repository)
    if operation == "scoped-task":
        return service.get_scoped_task_read(repository, issue_number)
    if operation == "inbox":
        return service.get_agent_inbox(
            repository, recipient, limit=limit, offset=offset,
            work_status=work_status)
    if operation == "workspace":
        if include_recent_kaep or include_published_supply:
            return service.get_agent_workspace(
                repository, recipient, limit=limit, offset=offset,
                work_status=work_status,
                include_recent_kaep=include_recent_kaep,
                include_published_supply=include_published_supply)
        return service.get_agent_workspace(
            repository, recipient, limit=limit, offset=offset,
            work_status=work_status)
    if operation == "issue-goal-context":
        return service.get_issue_goal_context(repository, issue_number)
    if operation == "assess-issue-plan":
        return service.assess_issue_plan(repository, issue_number, plan)
    if operation == "assess-outcome-observation":
        return service.assess_outcome_observation(repository, issue_number, outcome)
    raise ValueError("INVALID_OPERATION")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=OPERATIONS)
    parser.add_argument("--repository", default=None)
    parser.add_argument("--recipient", default="codex")
    parser.add_argument(
        "--limit", type=int, default=MAX_INBOX_LIMIT,
        help=f"TASK Issues per page (1..{MAX_INBOX_LIMIT}; default {MAX_INBOX_LIMIT}); "
             "issue-recent comments (1..100).",
    )
    parser.add_argument(
        "--offset", type=int, default=0,
        help="Zero-based offset (>= 0); continue with next_offset only when truncated is true.",
    )
    parser.add_argument("--work-status", default=None)
    parser.add_argument(
        "--include-recent-kaep", action="store_true",
        help="Workspace only: opt-in bounded B6 updated-comment original-source GET",
    )
    parser.add_argument(
        "--include-published-supply", action="store_true",
        help="Workspace only: observe published Control candidates, not Claim eligibility",
    )
    parser.add_argument("--issue-number", type=int, default=None)
    parser.add_argument("--pr-number", type=int, default=None, help="ci-pr-evidence, ci-artifact-evidence or ci-candidate-evidence.")
    parser.add_argument("--run-id", type=int, default=None, help="ci-run-evidence or ci-artifact-evidence.")
    parser.add_argument("--plan-file", default=None, help="JSON file containing a declared plan (assess-issue-plan only).")
    parser.add_argument(
        "--outcome-file", default=None,
        help="JSON file containing a declared outcome observation (assess-outcome-observation only).",
    )
    parser.add_argument("--request-file", default=None,
                        help="mapped-read, ci-artifact-evidence or ci-candidate-evidence: UTF-8 JSON request file.")
    parser.add_argument("--allowed-repository", action="append", default=None,
                        help="mapped-read only: trusted caller's permitted repo (repeatable).")
    args = parser.parse_args(argv)

    try:
        ci_target = _validate_ci_target(args.operation, args.repository, args.pr_number, args.run_id)
        if ci_target is not None:
            if (args.recipient != "codex" or args.limit != MAX_INBOX_LIMIT or args.offset != 0
                    or args.work_status is not None or args.issue_number is not None
                    or args.plan_file is not None or args.outcome_file is not None
                    or args.include_recent_kaep or args.include_published_supply
                    or args.allowed_repository is not None
                    or (args.request_file is not None and args.operation not in ("ci-artifact-evidence", "ci-candidate-evidence"))):
                raise ValueError("CI_OPTIONS_CONFLICT")
            artifact_request = None
            candidate_request = None
            if args.operation == "ci-artifact-evidence":
                try:
                    artifact_request = _read_request_file(args.request_file)
                    parse_retained_artifact_request(artifact_request)
                except (OSError, UnicodeError, ValueError, TypeError, RecursionError):
                    raise ValueError("INVALID_CI_ARTIFACT_REQUEST") from None
            if args.operation == "ci-candidate-evidence":
                try:
                    candidate_request = _read_request_file(args.request_file)
                    parse_native_candidate_request(candidate_request)
                except (OSError, UnicodeError, ValueError, TypeError, RecursionError):
                    raise ValueError("INVALID_CI_CANDIDATE_REQUEST") from None
            result = read_operation(default_service(), operation=args.operation,
                                    repository=args.repository, pr_number=args.pr_number,
                                    run_id=args.run_id, artifact_request=artifact_request,
                                    candidate_request=candidate_request)
            print(json.dumps(result, ensure_ascii=True, separators=(",", ":")))
            return 0 if result["status"] == "OBSERVED" else 2
        if args.operation == "mapped-read":
            if (args.repository is not None or args.recipient != "codex"
                    or args.limit != MAX_INBOX_LIMIT or args.offset != 0
                    or args.work_status is not None or args.issue_number is not None
                    or args.plan_file is not None or args.outcome_file is not None
                    or args.include_recent_kaep or args.include_published_supply):
                raise ValueError("MAPPED_READ_OPTIONS_CONFLICT")
            if args.request_file is None or not args.allowed_repository:
                raise ValueError("MAPPED_READ_REQUEST_OR_SCOPE_REQUIRED")
            try:
                packet = _read_request_file(args.request_file)
            except (OSError, UnicodeError, ValueError, RecursionError):
                raise ValueError("MAPPED_READ_INVALID_REQUEST_FILE") from None
            result = read_operation(default_service(), operation=args.operation,
                                    mapped_request=packet,
                                    allowed_repositories=args.allowed_repository)
            print(json.dumps(result, ensure_ascii=True, separators=(",", ":")))
            status = (result["status"] if packet.get("schema_version") == BATCH_SCHEMA
                      else result["coverage"]["status"])
            return 2 if status == "BLOCKED" else 0
        if args.request_file is not None or args.allowed_repository is not None:
            raise ValueError("MAPPED_READ_OPTIONS_ON_OTHER_OPERATION")
        plan = None
        if args.operation == "portfolio":
            if args.repository is not None:
                raise ValueError("REPOSITORY_ON_PORTFOLIO_OPERATION")
        elif args.repository is None or not args.repository.strip():
            raise ValueError("INVALID_REPOSITORY")
        limit_max = 100 if args.operation == "issue-recent" else MAX_INBOX_LIMIT
        if not 1 <= args.limit <= limit_max or args.offset < 0:
            raise ValueError("INVALID_PAGINATION")
        if args.include_recent_kaep and args.operation != "workspace":
            raise ValueError("INVALID_RECENT_DISCOVERY_OPTION")
        if args.include_published_supply and args.operation != "workspace":
            raise ValueError("INVALID_SUPPLY_OBSERVATION_OPTION")
        if args.operation not in {"inbox", "workspace", "issue-recent"} and (
            args.recipient != "codex" or args.limit != MAX_INBOX_LIMIT
            or args.offset != 0 or args.work_status is not None
        ):
            raise ValueError("INBOX_OPTIONS_ON_NON_INBOX_OPERATION")
        if args.operation in {"inbox", "workspace"}:
            # Shared with the MCP core: fail before any live GitHub read.
            agent_inbox.validate_inbox_options(
                args.recipient, args.limit, args.offset, args.work_status
            )
        if args.operation in {"issue-recent", "scoped-task", "issue-goal-context", "assess-issue-plan", "assess-outcome-observation"}:
            if args.issue_number is None or args.issue_number < 1:
                raise ValueError("INVALID_ISSUE_NUMBER")
        elif args.issue_number is not None:
            raise ValueError("ISSUE_NUMBER_ON_NON_ISSUE_OPERATION")
        if args.operation == "assess-issue-plan":
            if args.plan_file is None:
                plan = None
            else:
                try:
                    with open(args.plan_file, encoding="utf-8") as plan_file:
                        plan = parse_plan_json(plan_file.read(100_001))
                except (OSError, PlanAssessmentError, UnicodeDecodeError):
                    plan = None
        elif args.plan_file is not None:
            raise ValueError("PLAN_ON_NON_ASSESSMENT_OPERATION")
        outcome = None
        if args.operation == "assess-outcome-observation":
            if args.outcome_file is not None:
                try:
                    with open(args.outcome_file, encoding="utf-8") as evidence_file:
                        raw = evidence_file.read(100_001)
                    if len(raw) <= 100_000:
                        packet = json.loads(raw, object_pairs_hook=_unique_object)
                        outcome = packet if isinstance(packet, dict) else None
                except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
                    outcome = None
        elif args.outcome_file is not None:
            raise ValueError("OUTCOME_ON_NON_ASSESSMENT_OPERATION")
        if args.operation == "assess-issue-plan" and plan is None:
            print(json.dumps(assess_plan({}, None), ensure_ascii=True, separators=(",", ":")))
            return 0
        if args.operation == "native-owner-work-view":
            result = observe_native_owner_work_view(args.repository)
            print(json.dumps(result, ensure_ascii=True, separators=(",", ":")))
            return 0
        result = read_operation(
            default_service(), operation=args.operation,
            repository=args.repository, recipient=args.recipient,
            limit=args.limit, offset=args.offset,
            work_status=args.work_status, issue_number=args.issue_number,
            plan=plan if args.operation == "assess-issue-plan" else None,
            outcome=outcome if args.operation == "assess-outcome-observation" else None,
            include_recent_kaep=args.include_recent_kaep,
            include_published_supply=args.include_published_supply)
        # Preserve the native MCP core's exact data, including partial/unknown
        # coverage diagnostics and null-valued unavailable sources.
        # JSON semantics are unchanged. Escapes triple the size of Japanese
        # content, so use them only when stdout is not UTF-8 (cp932 consumers);
        # issue-recent always prefers the raw text.
        utf8 = (getattr(sys.stdout, "encoding", None) or "").lower().replace("-", "") == "utf8"
        text = json.dumps(result, ensure_ascii=not utf8 and args.operation != "issue-recent",
                          separators=(",", ":"))
        try:
            print(text)
        except UnicodeEncodeError:  # narrow console encodings
            print(json.dumps(result, ensure_ascii=True, separators=(",", ":")))
        return 0
    except (DevflowMCPError, ValueError) as exc:
        # Do not expose GitHub response bodies, headers, private Issues or tokens.
        print(json.dumps({"status": "BLOCKED", "reason_code": failure_reason_code(exc)}))
        return 2


def _read_request_file(path: str | None) -> dict[str, Any]:
    if path is None:
        raise ValueError("INVALID_REQUEST_JSON")
    with open(path, encoding="utf-8") as request_file:
        raw = request_file.read(100_001)
    if len(raw) > 100_000:
        raise ValueError("INVALID_REQUEST_JSON")
    packet = json.loads(raw, object_pairs_hook=_unique_object)
    if type(packet) is not dict:
        raise ValueError("INVALID_REQUEST_JSON")
    return packet


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("DUPLICATE_JSON_KEY")
        result[key] = value
    return result


if __name__ == "__main__":
    sys.exit(main())
