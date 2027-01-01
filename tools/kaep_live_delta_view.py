"""On-demand KAEP live change candidates from GitHub Issue comments.

No GitHub Search index, Pages build, write, polling timer or extra host.
The latest comment window is NOT a full Issue universe. Reuse the existing
original-Issue validator; preserve unknown/fallback for every result.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from typing import Any, Callable

from tools import kaep_issue_search_view as search
from tools.kaep_link_validation import API_ISSUE_URL, owner_issue_url
from tools.kaep_mailbox_codec import ACTOR_LOGIN, InvalidMessage, MARKER, has_kaep_marker
from tools.kaep_repository_validation import REPOSITORY
from devflow_mapped_read import MappedReadError, parse_utc_timestamp
from devflow_mapped_read.github_pages import RepositoryIssueQuery, iter_list_pages, observe_page

MAX_REPOSITORIES = 3
MAX_WINDOW = 100
MAX_UPDATED_PAGES = 3
MAX_BYTES = 2_000_000
MAX_SOURCE_ISSUES = 40
# Compatibility name retained for union/public readers; the low-level link
# validator owns the API locator pattern.
API_ISSUE = API_ISSUE_URL


def _error(code: str) -> None:
    raise InvalidMessage(code)


def read_repository_recent(repository: str, *, since: str | None = None,
                           page: int = 1) -> list[dict[str, Any]]:
    """Read latest issue comments using the REST updated index, not Search."""
    if type(repository) is not str or not REPOSITORY.fullmatch(repository):
        _error("INVALID_REPOSITORY")
    if type(page) is not int or not 1 <= page <= MAX_UPDATED_PAGES:
        _error("INVALID_UPDATED_PAGE")
    if since is not None:
        try:
            parsed = parse_utc_timestamp(since, seconds_only=True)
        except MappedReadError as exc:
            raise InvalidMessage("INVALID_SINCE") from exc
        if parsed.year < 2020:
            _error("INVALID_SINCE")
    try:
        path = RepositoryIssueQuery(repository, "issue_comment", per_page=MAX_WINDOW,
            sort="updated", direction="desc", native_since=since).path(page)
    except MappedReadError as exc:
        raise InvalidMessage("INVALID_REPOSITORY") from exc
    try:
        result = subprocess.run(
            ["gh", "api", "-H", "Accept: application/vnd.github+json", path],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InvalidMessage("LIVE_GITHUB_UNAVAILABLE") from exc
    if result.returncode != 0 or len(result.stdout.encode("utf-8")) > MAX_BYTES:
        _error("LIVE_GITHUB_READ_FAILED")
    try:
        obj = json.loads(result.stdout)
    except (ValueError, UnicodeError) as exc:
        raise InvalidMessage("LIVE_INVALID_JSON") from exc
    try:
        return observe_page(page, obj, per_page=MAX_WINDOW).rows
    except MappedReadError as exc:
        raise InvalidMessage("LIVE_INVALID_COMMENT_PAGE") from exc


def read_repository_updated_pages(
    repository: str, *, since: str | None = None,
    max_pages: int = 2,
) -> dict[str, Any]:
    """GET bounded updated-desc comment pages without silent overflow.

    Caller still must revalidate original Issues and keep full-universe UNKNOWN.
    """
    if type(max_pages) is not int or not 1 <= max_pages <= MAX_UPDATED_PAGES:
        _error("INVALID_UPDATED_PAGE_LIMIT")
    all_comments: list[dict[str, Any]] = []
    comment_ids: set[int] = set()
    overlaps = 0
    page_count = 0
    truncated = False
    try:
        for observed in iter_list_pages(
                lambda page: (read_repository_recent(repository, since=since, page=page), None),
                per_page=MAX_WINDOW, max_pages=max_pages):
            page, entries = observed.number, observed.rows
            page_count += 1
            for comment in entries:
                if type(comment) is not dict or type(comment.get("id")) is not int or comment["id"] <= 0:
                    _error("INVALID_UPDATED_COMMENT")
                if comment["id"] in comment_ids:
                    overlaps += 1
                    continue
                comment_ids.add(comment["id"])
                all_comments.append(comment)
            if not observed.has_next:
                break
            if page == max_pages:
                truncated = True
    except MappedReadError as exc:
        raise InvalidMessage("LIVE_INVALID_COMMENT_PAGE") from exc
    return {
        "comments": all_comments,
        "truncated": truncated,
        "read_pages": page_count,
        "page_boundary_overlap_count": overlaps,
        "page_limit": max_pages,
    }


def recent_issue_numbers(
    repository: str, comments: list[dict[str, Any]], *,
    locator_error: str, comment_error: str = "LIVE_INVALID_COMMENT",
) -> list[int]:
    """Validate every observed row; markers yield ordered unique locators only.

    The caller retains its own window budget and legacy locator-error code.
    Neither a marker nor its author grants authority: the original Issue and
    full mailbox must still pass the existing strict verifier.
    """
    numbers: dict[int, None] = {}
    for entry in comments:
        if type(entry) is not dict:
            _error(comment_error)
        body, author, url, cid = (
            entry.get("body"), entry.get("user"),
            entry.get("issue_url"), entry.get("id"),
        )
        if (type(body) is not str or type(author) is not dict
                or type(author.get("login")) is not str
                or type(cid) is not int or cid <= 0):
            _error(comment_error)
        match = API_ISSUE.fullmatch(url) if type(url) is str else None
        if match is None or match.group(1) != repository:
            _error(locator_error)
        if has_kaep_marker(body):
            numbers[int(match.group(2))] = None
    return list(numbers)


def read_live_candidates(
    repositories: list[str], *, recipient: str, expected_actor: str,
    recent_read: Callable[..., list[dict[str, Any]]] = read_repository_recent,
    issue_read: Callable[[str, int], dict[str, Any]] = search.fetch_issue,
    comments_read: Callable[[str, int], str] = search.fetch_gh_pages,
    since: str | None = None,
    include_expected_head: bool = False,
) -> dict[str, Any]:
    """One live REST comment-window read per repo plus canonical source reads.

    This is a change *candidate window*, not a complete mailbox, claim or
    proof of all current pending work. No persisted cursors or side effects.
    """
    if (type(repositories) is not list or not 1 <= len(repositories) <= MAX_REPOSITORIES
            or len(set(repositories)) != len(repositories)
            or any(type(r) is not str or not REPOSITORY.fullmatch(r) for r in repositories)
            or recipient not in ("all",) + search.RECIPIENTS
            or type(expected_actor) is not str
            or not ACTOR_LOGIN.fullmatch(expected_actor)):
        _error("INVALID_LIVE_FILTER")

    source_results: dict[str, dict[str, Any]] = {}
    warnings: list[dict[str, str]] = []
    counts: dict[str, int] = {}
    for repo in repositories:
        comments = recent_read(repo, since=since)
        if type(comments) is not list or len(comments) > MAX_WINDOW:
            _error("LIVE_INVALID_COMMENT_PAGE")
        counts[repo] = len(comments)
        if len(comments) == MAX_WINDOW:
            warnings.append({"repository": repo, "reason_code": "RECENT_WINDOW_TRUNCATED"})
        issues = {
            num: {"html_url": owner_issue_url(repo, num)}
            for num in recent_issue_numbers(
                repo, comments, locator_error="LIVE_SOURCE_LOCATOR_MISMATCH")
        }
        source_results[repo] = {
            "items": list(issues.values()),
            "total_count": len(issues),
            "incomplete_results": False,
        }

    result = search.build_search_list(
        repositories, source_results, fetch_original_issue=issue_read,
        fetch_comments=comments_read, expected_actor=expected_actor,
        recipient=recipient, max_candidates=MAX_SOURCE_ISSUES,
        include_expected_head=include_expected_head,
    )
    result["schema_version"] = "kaep.live-recent-candidates.v0.1"
    result["kind"] = "REQUEST_TIME_LIVE_GITHUB_READ"
    result["source_coverage"] = "RECENT_COMMENT_WINDOW_NOT_COMPLETE"
    result["observation_basis"] = "GITHUB_REPOSITORY_ISSUE_COMMENTS_UPDATED_DESC"
    result["recent_comments_observed"] = counts
    result["window_limit_per_repository"] = MAX_WINDOW
    result["since"] = since
    result["fresh_for_observed_sources"] = (result["status"] == "BOUNDED_SEARCH_READ" and not warnings)
    result["has_unknown_work"] = True
    result["complete_source_universe"] = False
    result["can_authorize_execution"] = False
    result["fallback_retirement_authorized"] = False
    result["requires_live_original_issue_revalidation"] = True
    result["absence_of_work_proven"] = False
    result["warnings"] = warnings
    if warnings or result["status"] != "BOUNDED_SEARCH_READ":
        result["status"] = "PARTIAL_UNKNOWN"
    else:
        # A successful bounded current read does not imply global inventory.
        result["status"] = "LIVE_WINDOW_READ"
    return result


# Only these end a request; ACK, BLOCKED, conflicts and unsettled cancellations stay listed.
ANSWERED = frozenset((
    "ANSWER_OBSERVED", "REVIEW_FEEDBACK_OBSERVED", "IMPLEMENTATION_RESULT_OBSERVED",
    "CANCEL_ACK_OBSERVED", "IMPLEMENTATION_CANCEL_ACK_OBSERVED",
))


def pending_lines(output: dict[str, Any]) -> list[str]:
    """One line per unanswered row, newest first, then the coverage line.

    A compact projection of the same observation: it adds no authority, and the
    trailing line keeps partial/blocked reads from looking like "no work".
    """
    rows = sorted(
        (r for r in output.get("rows", []) if r["reply_observation"] not in ANSWERED),
        key=lambda r: r["source_comment_id"], reverse=True)
    lines = [search.machine_json({key: r[key] for key in (
        "repository", "issue_number", "source_comment_id", "intent",
        "reply_observation")}) for r in rows]
    lines.append(search.machine_json({
        "status": output["status"], "pending_observed": len(rows),
        "has_unknown_work": output["has_unknown_work"],
        **({"reason_code": output["reason_code"]} if "reason_code" in output else {}),
    }))
    return lines


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--repository", action="append", required=True)
    p.add_argument("--recipient", choices=("all",) + search.RECIPIENTS, required=True)
    p.add_argument("--expect-source-actor", default="kinoko34077")
    p.add_argument("--since", default=None, help="ISO 8601 UTC lower boundary")
    p.add_argument("--pending-brief", action="store_true",
                   help="One JSON line per unanswered request, then the read status")
    args = p.parse_args(argv)
    try:
        output = read_live_candidates(
            args.repository, recipient=args.recipient,
            expected_actor=args.expect_source_actor, since=args.since,
        )
    except (InvalidMessage, ValueError, TypeError, OSError, UnicodeError) as exc:
        reason = str(exc) if isinstance(exc, InvalidMessage) else "LIVE_SOURCE_UNAVAILABLE"
        output = {
            "schema_version": "kaep.live-recent-candidates.v0.1",
            "status": "BLOCKED", "reason_code": reason,
            "has_unknown_work": True, "complete_source_universe": False,
            "can_authorize_execution": False,
        }
    if args.pending_brief:
        print("\n".join(pending_lines(output)))
    else:
        print(search.machine_json(output))
    # Both live-window partial and hard failures remain nonzero, but emit JSON.
    return 0 if output["status"] == "LIVE_WINDOW_READ" else 2


if __name__ == "__main__":
    sys.exit(main())
