"""B6 RT4 read-only union of published source locators and live GitHub changes.

Already-active agents can check both older indexed roots and newly updated
KAEP Issues in one bounded strict original-Issue validation pass. Never a
complete work queue, model wake signal or execution authorization.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any, Callable

from tools import kaep_live_candidate_cli as cached
from tools import kaep_live_delta_view as delta
from tools import kaep_public_locator_cli as public_locator
from tools import kaep_issue_search_view as strict
from tools.kaep_agent_api_projection import project_agent_view
from tools.kaep_link_validation import owner_comment_url, owner_issue_url
from tools.kaep_mailbox_codec import (
    InvalidMessage, MARKER, MESSAGE_ID, RECIPIENTS, fail,
)
from tools.kaep_repository_validation import REPOSITORY, valid_owner_repository_offset

MAX_SOURCES = 40
MAX_PUBLIC_MARKER_BYTES = 2_000_000
MAX_PUBLIC_MARKERS = 5000


MAX_PREVIOUS_REPORT_BYTES = 2_000_000
MAX_PREVIOUS_ROWS = 5000
_DEFAULT_INDEX_REPOSITORY = "kinoko34077/devflow"


def _validated_previous_report(
    data: dict[str, Any], *, recipient: str, repositories: list[str],
) -> tuple[set[tuple[str, int]], dict[tuple[str, int, int, str], dict[str, str]], bool]:
    """Admit *locators* and self-reported old state, NEVER prior authority.

    Every candidate is fetched again through the existing original-Issue
    verification pipeline. This is not an authenticated or durable cursor.
    """
    if (type(data) is not dict
            or data.get("schema_version") != "kaep.live-union-check.v0.1"
            or data.get("status") not in ("BOUNDED_UNION_READ", "PARTIAL_UNKNOWN")
            or data.get("recipient") != recipient
            or data.get("repositories_checked") != repositories
            or data.get("read_only") is not True
            or data.get("has_unknown_work") is not True
            or data.get("complete_source_universe") is not False
            or data.get("can_authorize_execution") is not False
            or data.get("recipient_pickup_proven") is not False
            or type(data.get("source_candidates")) is not list
            or not len(data["source_candidates"]) <= MAX_SOURCES
            or type(data.get("live_rows")) is not list
            or len(data["live_rows"]) > MAX_PREVIOUS_ROWS):
        fail("INVALID_PREVIOUS_UNION_REPORT")
    sources: set[tuple[str, int]] = set()
    for row in data["source_candidates"]:
        if type(row) is not dict:
            fail("INVALID_PREVIOUS_SOURCE")
        repo, number = row.get("repository"), row.get("issue_number")
        if (type(repo) is not str or not REPOSITORY.fullmatch(repo)
                or repo not in repositories or type(number) is not int
                or number <= 0 or row.get("issue_url")
                != owner_issue_url(repo, number)
                or row.get("grants_work_authority") is not False
                or (repo, number) in sources):
            fail("INVALID_PREVIOUS_SOURCE")
        sources.add((repo, number))
    old: dict[tuple[str, int, int, str], dict[str, str]] = {}
    for row in data["live_rows"]:
        if type(row) is not dict:
            fail("INVALID_PREVIOUS_ROOT")
        repo, issue, cid, mid = (
            row.get("repository"), row.get("issue_number"),
            row.get("source_comment_id"), row.get("message_id"),
        )
        key = (repo, issue, cid, mid)
        if (type(repo) is not str or type(issue) is not int
                or (repo, issue) not in sources
                or type(cid) is not int or cid <= 0
                or type(mid) is not str or MESSAGE_ID.fullmatch(mid) is None
                or row.get("recipient") != recipient
                or row.get("issue_url") != owner_issue_url(repo, issue)
                or row.get("source_url") !=
                   owner_comment_url(repo, issue, cid)
                or row.get("issue_state") not in ("open", "closed")
                or type(row.get("reply_observation")) is not str
                or key in old):
            fail("INVALID_PREVIOUS_ROOT")
        old[key] = {
            "issue_state": row["issue_state"],
            "reply_observation": row["reply_observation"],
        }
    return sources, old, data["status"] == "PARTIAL_UNKNOWN"

def _validated_public_marker_hints(data: dict[str, Any]) -> tuple[set[tuple[str, int]], bool]:
    """Untrusted public-owner marker candidate *locations*, not messages.

    Source content is never trusted as routing, recipient, actor or authority.
    """
    if (type(data) is not dict
            or data.get("schema_version") not in (
                "kaep.public-marker-incremental.v0.1",
                "kaep.public-marker-locators.v0.1")
            or data.get("status") not in (
                "BOUNDED_INCREMENTAL_BASELINE", "BOUNDED_INCREMENTAL_READ",
                "BOUNDED_PUBLIC_MARKER_READ", "PARTIAL_UNKNOWN")
            or data.get("owner") != "kinoko34077"
            or data.get("public_only") is not True
            or data.get("can_authorize_execution") is not False
            or data.get("complete_source_universe") is not False
            or type(data.get("locators")) is not list
            or len(data["locators"]) > MAX_PUBLIC_MARKERS):
        fail("INVALID_MARKER_SOURCE")
    found: set[tuple[str, int]] = set()
    for row in data["locators"]:
        if type(row) is not dict:
            fail("INVALID_MARKER_LOCATOR")
        repo, number, cid = (
            row.get("repository"), row.get("issue_number"), row.get("comment_id"))
        if (type(repo) is not str or not REPOSITORY.fullmatch(repo)
                or type(number) is not int or number <= 0
                or type(cid) is not int or cid <= 0
                or row.get("locator") != f"{repo.split('/', 1)[1]}#{number}@{cid}"
                or row.get("source_url") !=
                  owner_comment_url(repo, number, cid)
                or row.get("strict_source_validated") is not False
                or row.get("is_authoritative_assignment") is not False):
            fail("INVALID_MARKER_LOCATOR")
        found.add((repo, number))
    return found, data["status"] == "PARTIAL_UNKNOWN"


def _recent_issue_keys(
    repo: str, comments: list[dict[str, Any]],
) -> list[tuple[str, int]]:
    """Untrusted markers supply ordered locators ONLY. Strict codec runs afterwards."""
    if type(comments) is not list or len(comments) > delta.MAX_WINDOW * delta.MAX_UPDATED_PAGES:
        fail("INVALID_LIVE_WINDOW")
    return [
        (repo, number)
        for number in delta.recent_issue_numbers(
            repo, comments, locator_error="INVALID_LIVE_ISSUE_LOCATOR",
            comment_error="INVALID_LIVE_COMMENT")
    ]


def _collect_recent_source_hints(
    repositories: list[str], *,
    recent_read: Callable[..., list[dict[str, Any]]], since: str | None,
) -> tuple[
    list[tuple[str, int]], dict[str, int], dict[str, int], list[dict[str, str]]
]:
    """Interpret bounded updated-comment windows as untrusted source *hints*.

    Keep pagination uncertainty and warning ordering at this boundary.
    This function never validates original sources or grants a work assignment.
    """
    recent_sources: list[tuple[str, int]] = []
    counts: dict[str, int] = {}
    updated_pages_read: dict[str, int] = {}
    warnings: list[dict[str, str]] = []
    for repo in repositories:
        try:
            raw = recent_read(repo, since=since)
        except InvalidMessage as exc:
            if str(exc) not in ("LIVE_GITHUB_READ_FAILED", "LIVE_GITHUB_UNAVAILABLE"):
                raise
            # A failed hint lane is not a successfully observed empty window.
            warnings.append({"repository": repo,
                             "reason_code": "RECENT_WINDOW_SOURCE_UNAVAILABLE"})
            continue
        if type(raw) is dict:
            comments = raw.get("comments")
            truncated = raw.get("truncated")
            page_count = raw.get("read_pages")
            overlap = raw.get("page_boundary_overlap_count")
            page_limit = raw.get("page_limit")
            if (type(comments) is not list
                    or type(truncated) is not bool
                    or type(page_count) is not int or not 1 <= page_count <= delta.MAX_UPDATED_PAGES
                    or type(page_limit) is not int or page_count > page_limit
                    or page_limit > delta.MAX_UPDATED_PAGES
                    or type(overlap) is not int or overlap < 0
                    or len(comments) > page_count * delta.MAX_WINDOW):
                fail("INVALID_UPDATED_PAGE_RESULT")
            if overlap:
                warnings.append({"repository": repo, "reason_code": "UPDATED_PAGE_BOUNDARY_OVERLAP"})
        else:
            comments = raw
            if type(comments) is not list or len(comments) > delta.MAX_WINDOW:
                fail("INVALID_LIVE_WINDOW")
            truncated = len(comments) == delta.MAX_WINDOW
            page_count = 1
        counts[repo] = len(comments)
        updated_pages_read[repo] = page_count
        recent_sources.extend(_recent_issue_keys(repo, comments))
        if truncated:
            warnings.append({"repository": repo, "reason_code": "RECENT_WINDOW_TRUNCATED"})
    return recent_sources, counts, updated_pages_read, warnings


def _owner_recent_search() -> dict[str, Any]:
    # Existing bounded authenticated GET search, not a repository crawler.
    return strict._gh_json(
        "/search/issues",
        query='user:kinoko34077 is:public is:issue is:open '
              '"kaep:message:v0.2" in:comments sort:updated-desc',
    )


def _owner_public_repository(repository: str) -> dict[str, Any]:
    if not REPOSITORY.fullmatch(repository):
        fail("INVALID_REPOSITORY")
    return strict._gh_json("/repos/" + repository)


def _discover_owner_recent_sources(
    base_repositories: list[str], *,
    search_read: Callable[[], dict[str, Any]],
    repository_read: Callable[[str], dict[str, Any]],
    repository_offset: int | None = None,
) -> tuple[list[str], list[tuple[str, int]], list[dict[str, str]], int | None]:
    """Select bounded public-owner locators; never trust search as a mailbox.

    Existing scope is retained. At most the available repository slots are
    verified through the shared public-owner numeric identity check. An
    unavailable discovery lane must not erase known-scope observations.
    """
    warnings = [{"repository": base_repositories[0],
                 "reason_code": "OWNER_PUBLIC_SEARCH_BOUNDED"}]
    try:
        result = search_read()
        if (type(result) is not dict or type(result.get("items")) is not list
                or len(result["items"]) > strict.SEARCH_PAGE_SIZE
                or type(result.get("total_count")) is not int
                or result["total_count"] < len(result["items"])
                or type(result.get("incomplete_results")) is not bool):
            fail("INVALID_OWNER_SEARCH_RESULT")
        ordered: list[tuple[str, int]] = []
        for item in result["items"]:
            url = item.get("html_url") if type(item) is dict else None
            match = strict.URL.fullmatch(url) if type(url) is str else None
            if (match is None or "pull_request" in item
                    or item.get("state") != "open"
                    or item.get("repository_url") !=
                        "https://api.github.com/repos/" + match.group(1)):
                fail("INVALID_OWNER_SEARCH_LOCATOR")
            key = (match.group(1), int(match.group(2)))
            if key not in ordered:
                ordered.append(key)
        if result["incomplete_results"] or result["total_count"] > len(result["items"]):
            warnings.append({"repository": base_repositories[0],
                             "reason_code": "OWNER_PUBLIC_SEARCH_PAGE_PARTIAL"})
    except (InvalidMessage, OSError, ValueError, TypeError):
        warnings.append({"repository": base_repositories[0],
                         "reason_code": "OWNER_PUBLIC_SEARCH_UNAVAILABLE"})
        return [], [], warnings, None

    extra_candidates = list(dict.fromkeys(
        repo for repo, _ in ordered if repo not in base_repositories
    ))
    slots = delta.MAX_REPOSITORIES - len(base_repositories)
    # The ordinary newest-first path is unchanged. Explicit continuation
    # sorts only this finite search page; no unverified repo names leave it.
    if repository_offset is None:
        attempted = extra_candidates[:slots]
        next_offset = None
    else:
        attempted = sorted(extra_candidates)[repository_offset:repository_offset + slots]
        end = repository_offset + len(attempted)
        next_offset = end if attempted and end < len(extra_candidates) else None
    selected = []
    for repo in attempted:
        try:
            verified = public_locator._validated_public_repository_page(
                [repository_read(repo)])
            if verified != [repo]:
                fail("OWNER_SEARCH_REPOSITORY_MISMATCH")
        except (InvalidMessage, OSError, ValueError, TypeError):
            warnings.append({"repository": base_repositories[0],
                             "reason_code": "OWNER_PUBLIC_REPOSITORY_UNVERIFIED"})
            continue
        selected.append(repo)
    if len(extra_candidates) > len(selected):
        warnings.append({"repository": base_repositories[0],
                         "reason_code": "OWNER_PUBLIC_SEARCH_SCOPE_PARTIAL"})
    allowed = set(base_repositories) | set(selected)
    return selected, [key for key in ordered if key[0] in allowed], warnings, next_offset


def _source_origin(
    repo: str, number: int, *,
    indexed_sources: set[tuple[str, int]],
    recent_sources: set[tuple[str, int]],
    marker_in_scope: set[tuple[str, int]],
    owner_search_sources: frozenset[tuple[str, int]] = frozenset(),
) -> str:
    """Choose the same precedence for verified roots and locator candidates.

    A provenance label is descriptive only: no trust, coverage or authority.
    """
    key = (repo, number)
    if key in indexed_sources and key in recent_sources:
        return "BOTH"
    if key in indexed_sources:
        return "INDEXED_SOURCE"
    if key in recent_sources:
        return "LATEST_COMMENT_SOURCE"
    if key in marker_in_scope:
        return "INCREMENTAL_MARKER_SOURCE"
    if key in owner_search_sources:
        return "OWNER_PUBLIC_SEARCH_SOURCE"
    return "PREVIOUS_REPORT_SOURCE"


def _build_source_candidate_ledger(
    sources: list[tuple[str, int]], *, verified_rows: list[dict[str, Any]],
    source_errors: list[Any], indexed_sources: set[tuple[str, int]],
    recent_sources: set[tuple[str, int]],
    marker_in_scope: set[tuple[str, int]],
    owner_search_sources: frozenset[tuple[str, int]] = frozenset(),
) -> list[dict[str, Any]]:
    """Show every bounded locator, without claiming a delivered assignment.

    Candidate visibility and uncertainty are a display contract separate from
    recipient root verification: a source with no matching roots still appears.
    Global source uncertainty dominates issue-specific observations.
    """
    roots_by_issue: dict[tuple[str, int], int] = {}
    for row in verified_rows:
        key = (row["repository"], row["issue_number"])
        roots_by_issue[key] = roots_by_issue.get(key, 0) + 1
    failed_issues = {
        err.get("owning_issue") for err in source_errors
        if type(err) is dict and type(err.get("owning_issue")) is str
    }
    global_unknown = any(
        type(err) is not dict or not err.get("owning_issue")
        for err in source_errors
    )
    candidates = []
    for repo, number in sources:
        source_url = owner_issue_url(repo, number)
        count = roots_by_issue.get((repo, number), 0)
        suspect = global_unknown or source_url in failed_issues
        candidates.append({
            "repository": repo,
            "issue_number": number,
            "issue_url": source_url,
            "incremental_marker_observed": (repo, number) in marker_in_scope,
            "origin": _source_origin(
                repo, number, indexed_sources=indexed_sources,
                recent_sources=recent_sources, marker_in_scope=marker_in_scope,
                owner_search_sources=owner_search_sources,
            ),
            "matching_recipient_roots": count,
            "source_observation": (
                "SOURCE_VALIDATION_UNKNOWN" if suspect else
                "ACCEPTED_RECIPIENT_ROOTS" if count else
                "NO_ACCEPTED_RECIPIENT_ROOT_OBSERVED"
            ),
            "grants_work_authority": False,
        })
    return candidates


def _project_verified_union_rows(
    current_by_key: dict[tuple[str, int, int, str], dict[str, Any]], *,
    indexed_by_key: dict[tuple[str, int, int, str], dict[str, Any]],
    prior_rows: dict[tuple[str, int, int, str], dict[str, str]],
    recipient: str,
    indexed_sources: set[tuple[str, int]],
    recent_sources: set[tuple[str, int]],
    marker_in_scope: set[tuple[str, int]],
    owner_search_sources: frozenset[tuple[str, int]] = frozenset(),
) -> tuple[list[dict[str, Any]], int, int]:
    """Project strict verified roots and compare two different baselines.

    A search-index snapshot may omit earlier state/observation fields, while
    a validated previous report supplies both. Do not unify their semantics.
    No Issue read, mailbox decode, authority decision or report status here.
    """
    out_rows: list[dict[str, Any]] = []
    state_changes = 0
    previous_changes = 0
    for key, row in sorted(current_by_key.items()):
        repo, number = key[:2]
        old = indexed_by_key.get(key)
        changed = bool(old and (
            (old.get("issue_state") is not None and old["issue_state"] != row["issue_state"])
            or (old.get("reply_observation") is not None
                and old["reply_observation"] != row["reply_observation"])))
        state_changes += changed
        previous = prior_rows.get(key)
        changed_previous = bool(previous and (
            previous["issue_state"] != row["issue_state"]
            or previous["reply_observation"] != row["reply_observation"]))
        previous_changes += changed_previous
        out_rows.append({
            "changed_from_previous_report": changed_previous,
            "repository": repo, "issue_number": number,
            "issue_url": row["issue_url"], "source_url": row["source_url"],
            "source_comment_id": row["source_comment_id"],
            "message_id": row["message_id"],
            "recipient": recipient,
            "issue_state": row["issue_state"],
            "reply_observation": row["reply_observation"],
            "source_validation": row["source_validation"],
            "head_freshness": "NOT_REVALIDATED",
            **({"expected_head": row["expected_head"]}
               if "expected_head" in row else {}),
            "incremental_marker_observed": (repo, number) in marker_in_scope,
            "source_origin": _source_origin(
                repo, number, indexed_sources=indexed_sources,
                recent_sources=recent_sources, marker_in_scope=marker_in_scope,
                owner_search_sources=owner_search_sources,
            ),
            "changed_from_snapshot": changed,
            "index_presence": "INDEXED_AND_LIVE" if old else "LIVE_ORIGINAL_ONLY",
        })
    return out_rows, state_changes, previous_changes


def fetch_optional_index() -> dict[str, Any] | None:
    """The remote Pages locator is optional, never a source of authority."""
    try:
        return cached.fetch_public_json()
    except InvalidMessage:
        return None


def read_union(
    snapshot: dict[str, Any] | None, *, recipient: str,
    optional_index: bool = False,
    recent_read: Callable[..., list[dict[str, Any]]] = delta.read_repository_recent,
    issue_read: Callable[[str, int], dict[str, Any]] = strict.fetch_issue,
    comments_read: Callable[[str, int], str] = strict.fetch_gh_pages,
    since: str | None = None,
    additional_repositories: tuple[str, ...] = (),
    public_marker_discovery: dict[str, Any] | None = None,
    previous_report: dict[str, Any] | None = None,
    scoped_repository: str | None = None,
    source_offset: int | None = None,
    discover_public_repositories: bool = False,
    owner_repository_offset: int | None = None,
    owner_continuation_only: bool = False,
    owner_search_read: Callable[[], dict[str, Any]] = _owner_recent_search,
    public_repository_read: Callable[[str], dict[str, Any]] = _owner_public_repository,
) -> dict[str, Any]:
    """Recheck one deduplicated cohort in canonical original sources.

    No latest-comment window can establish a complete history: old, entirely
    unindexed roots and Issue-only changes remain unknown.
    """
    if recipient not in RECIPIENTS:
        fail("INVALID_RECIPIENT")
    if source_offset is not None and (
        type(source_offset) is not int or source_offset < 0
    ):
        fail("INVALID_SOURCE_OFFSET")
    if source_offset is not None and previous_report is not None:
        # Prior snapshots are not a page-stable cursor: never compare root
        # absence across independently selected source batches.
        fail("PAGED_PREVIOUS_REPORT_UNSUPPORTED")
    if owner_repository_offset is not None and (
        not discover_public_repositories
        or not valid_owner_repository_offset(owner_repository_offset)
    ):
        fail("INVALID_OWNER_REPOSITORY_OFFSET")
    if type(owner_continuation_only) is not bool or (
        owner_continuation_only and (
            not discover_public_repositories or owner_repository_offset is None
            or owner_repository_offset == 0
        )
    ):
        fail("INVALID_OWNER_CONTINUATION_ONLY")
    if type(discover_public_repositories) is not bool or (
        discover_public_repositories and (
            scoped_repository is not None or additional_repositories
            or previous_report is not None or public_marker_discovery is not None
            or source_offset is not None
        )
    ):
        fail("INVALID_OWNER_PUBLIC_DISCOVERY_SCOPE")
    if type(optional_index) is not bool:
        fail("INVALID_OPTIONAL_INDEX")
    try:
        info = cached.validate_index(snapshot)
    except InvalidMessage:
        if not optional_index:
            raise
        # No fabricated snapshot or scope from a rejected remote index.
        snapshot = None
        info = {"snapshot_age_seconds": None, "snapshot_stale": None,
                "candidate_row_count": None}
    index_repositories = (snapshot["repositories"] if snapshot is not None
                          else [_DEFAULT_INDEX_REPOSITORY])
    index_rows = snapshot["rows"] if snapshot is not None else []
    # Optional Workspace consumer scope is a strict subset of a fully validated
    # public snapshot (or one explicitly requested extra repo). No other
    # repository's original Issue is read or returned.
    if scoped_repository is not None and (
        type(scoped_repository) is not str
        or not REPOSITORY.fullmatch(scoped_repository)
        or additional_repositories
        or public_marker_discovery is not None
        or previous_report is not None
    ):
        fail("INVALID_SCOPED_REPOSITORY")
    # Extra repositories are an explicit caller-selected scope, never
    # discovered or authorized by untrusted public index rows.
    if (type(additional_repositories) is not tuple
            or any(type(r) is not str or not REPOSITORY.fullmatch(r)
                   for r in additional_repositories)
            or len(additional_repositories) != len(set(additional_repositories))
            or any(r in index_repositories for r in additional_repositories)
            or len(index_repositories) + len(additional_repositories)
               > delta.MAX_REPOSITORIES):
        fail("INVALID_ADDITIONAL_REPOSITORY_SET")
    if scoped_repository is None:
        repos = list(index_repositories) + list(additional_repositories)
        effective_additional = list(additional_repositories)
    else:
        repos = [scoped_repository]
        effective_additional = (
            [scoped_repository] if scoped_repository not in index_repositories
            else []
        )
    owner_ordered: list[tuple[str, int]] = []
    owner_warnings: list[dict[str, str]] = []
    discovered_repositories: list[str] = []
    owner_next_offset = None
    skipped_base_repositories: list[str] = []
    if discover_public_repositories:
        discovered_repositories, owner_ordered, owner_warnings, owner_next_offset = (
            _discover_owner_recent_sources(
                repos, search_read=owner_search_read,
                repository_read=public_repository_read,
                repository_offset=owner_repository_offset,
            )
        )
        if owner_continuation_only and discovered_repositories:
            # Retain the base only as a discovery exclusion/slot anchor.
            # No previous observations are reused or represented as fresh.
            skipped_base_repositories = repos
            repos = list(discovered_repositories)
            owner_ordered = [key for key in owner_ordered if key[0] in repos]
        else:
            # Preserve useful known-scope observations on failed/empty discovery.
            repos.extend(discovered_repositories)
    owner_search_sources = frozenset(owner_ordered)
    if public_marker_discovery is None:
        public_marker_keys: set[tuple[str, int]] = set()
        marker_partial = False
    else:
        public_marker_keys, marker_partial = _validated_public_marker_hints(
            public_marker_discovery)
    marker_in_scope = public_marker_keys.intersection(
        {(repo, issue) for repo, issue in public_marker_keys if repo in repos})
    marker_out_of_scope = public_marker_keys - marker_in_scope
    if previous_report is None:
        prior_source_keys: set[tuple[str, int]] = set()
        prior_rows: dict[tuple[str, int, int, str], dict[str, str]] = {}
        previous_partial = False
    else:
        prior_source_keys, prior_rows, previous_partial = _validated_previous_report(
            previous_report, recipient=recipient, repositories=repos)
    indexed_rows = [
        r for r in index_rows
        if r["recipient"] == recipient and r["repository"] in repos
    ]
    indexed_sources = {(r["repository"], r["issue_number"]) for r in indexed_rows}
    indexed_by_key = {
        (r["repository"], r["issue_number"], r["source_comment_id"], r["message_id"]): r
        for r in indexed_rows
    }
    ordered_recent_sources, counts, updated_pages_read, warnings = (
        _collect_recent_source_hints(
            repos, recent_read=recent_read, since=since,
        )
    )

    if snapshot is None:
        warnings.insert(0, {"repository": repos[0],
                            "reason_code": "PUBLIC_INDEX_UNAVAILABLE"})
    warnings.extend(owner_warnings)
    recent_sources = set(ordered_recent_sources)
    all_candidate_sources = sorted(
        indexed_sources | recent_sources | marker_in_scope | prior_source_keys
        | owner_search_sources
    )
    # CLI default and explicit offset retain their existing contracts. A
    # scoped Workspace read can still use the bounded original-source budget
    # rather than dropping the whole indexed cohort when the union overflows.
    if source_offset is None:
        if len(all_candidate_sources) > MAX_SOURCES:
            if scoped_repository is None and not discover_public_repositories:
                fail("UNION_SOURCE_LIMIT")
            # Recent search and comment locators have discovery priority,
            # never authority. The selected cohort is not a stable offset.
            priority = list(dict.fromkeys(owner_ordered + ordered_recent_sources))
            remaining = [key for key in all_candidate_sources if key not in priority]
            all_sources = (priority + remaining)[:MAX_SOURCES]
            warnings.append({
                "repository": scoped_repository or repos[0],
                "reason_code": "UNION_SOURCE_LIMIT_PARTIAL",
            })
        else:
            all_sources = all_candidate_sources
        batch_offset = 0
        # Recent-first selection is not a stable offset into the sorted set.
        next_source_offset = None
    else:
        if source_offset > len(all_candidate_sources):
            fail("INVALID_SOURCE_OFFSET")
        batch_offset = source_offset
        all_sources = all_candidate_sources[
            source_offset:source_offset + MAX_SOURCES
        ]
        next_source_offset = (
            source_offset + len(all_sources)
            if source_offset + len(all_sources) < len(all_candidate_sources)
            else None
        )
    locators: dict[str, dict[str, Any]] = {}
    for repo in repos:
        subset = [
            {"html_url": owner_issue_url(r, issue)}
            for r, issue in all_sources if r == repo
        ]
        locators[repo] = {
            "items": subset, "total_count": len(subset),
            "incomplete_results": False,
        }
    verified = strict.build_search_list(
        repos, locators, fetch_original_issue=issue_read,
        fetch_comments=comments_read, expected_actor="kinoko34077",
        recipient=recipient, max_candidates=MAX_SOURCES,
        source_workers=2,
        include_expected_head=scoped_repository is not None,
    )
    current_by_key = {
        (r["repository"], r["issue_number"], r["source_comment_id"], r["message_id"]): r
        for r in verified["rows"]
    }
    out_rows, state_changes, previous_changes = _project_verified_union_rows(
        current_by_key,
        indexed_by_key=indexed_by_key, prior_rows=prior_rows,
        recipient=recipient, indexed_sources=indexed_sources,
        recent_sources=recent_sources, marker_in_scope=marker_in_scope,
        owner_search_sources=owner_search_sources,
    )
    candidates = _build_source_candidate_ledger(
        all_sources, verified_rows=out_rows,
        source_errors=verified["errors"],
        indexed_sources=indexed_sources, recent_sources=recent_sources,
        marker_in_scope=marker_in_scope,
        owner_search_sources=owner_search_sources,
    )

    # Unselected indexed roots were not read in this batch; never classify
    # them as missing from the canonical source.
    selected_sources = set(all_sources)
    removed = {
        key for key in indexed_by_key
        if key[:2] in selected_sources and key not in current_by_key
    }
    missing_previous = set(prior_rows) - set(current_by_key)
    partial = bool(
        snapshot is None or snapshot["status"] != "BOUNDED_SEARCH_READ"
        or verified["status"] != "BOUNDED_SEARCH_READ"
        or verified["errors"] or warnings or removed
        or marker_partial or bool(marker_out_of_scope)
        or previous_partial or bool(missing_previous)
        or source_offset is not None
    )
    return {
        "schema_version": "kaep.live-union-check.v0.1",
        "status": "PARTIAL_UNKNOWN" if partial else "BOUNDED_UNION_READ",
        "kind": "REQUEST_TIME_ORIGINAL_ISSUE_UNION",
        "recipient": recipient, "observed_at": verified["observed_at"],
        "snapshot_observed_at": snapshot["observed_at"] if snapshot is not None else None,
        "index_status": "AVAILABLE" if snapshot is not None else "UNAVAILABLE",
        "repositories_checked": list(repos),
        "explicit_additional_repositories": effective_additional,
        **({
            "discovered_additional_repositories": discovered_repositories,
            "owner_public_search_issue_count": len(owner_search_sources),
        } if discover_public_repositories else {}),
        "repository_scope_proven_complete": False,
        **({"owner_base_repositories_skipped": skipped_base_repositories}
           if skipped_base_repositories else {}),
        **({
            "owner_repository_offset": owner_repository_offset,
            "owner_repository_next_offset": owner_next_offset,
            "owner_repository_batch_snapshot_stable": False,
        } if owner_repository_offset is not None else {}),
        **info,
        "recent_comments_observed": counts,
        "updated_comment_pages_read": updated_pages_read,
        "window_limit_per_repository": delta.MAX_WINDOW,
        "indexed_issue_count": len(indexed_sources),
        "indexed_issue_count_in_batch": len(indexed_sources & selected_sources),
        "recent_marker_issue_count": len(recent_sources),
        "recent_marker_issue_count_in_batch": len(recent_sources & selected_sources),
        "source_issue_count": len(all_sources),
        "source_candidate_total_count": len(all_candidate_sources),
        "source_batch_offset": batch_offset,
        "source_next_offset": next_source_offset,
        "source_batch_explicit": source_offset is not None,
        "source_candidates_not_checked": len(all_candidate_sources) - len(all_sources),
        "source_batch_snapshot_stable": False,
        "public_marker_discovery_used": public_marker_discovery is not None,
        "public_marker_issue_count_in_scope": len(marker_in_scope),
        "public_marker_issue_count_out_of_scope": len(marker_out_of_scope),
        "public_marker_source_partial": marker_partial,
        "public_marker_source_untrusted": True,
        "previous_report_used": previous_report is not None,
        "previous_report_source_count": len(prior_source_keys),
        "previous_report_partial": previous_partial,
        "previous_report_state_or_reply_changes": previous_changes,
        "previous_report_roots_missing_live": len(missing_previous),
        "new_source_issue_count_vs_previous": len(set(all_sources) - prior_source_keys)
            if previous_report is not None else 0,
        "previous_report_state_comparison_untrusted": True,
        "source_candidates": candidates,
        "live_original_roots": len(out_rows),
        "new_unindexed_source_issues": len(recent_sources - indexed_sources),
        "new_in_originals": len(set(current_by_key) - set(indexed_by_key)),
        "state_or_reply_changes_from_snapshot": state_changes,
        "cached_rows_not_verified_live": len(removed),
        "live_rows": out_rows,
        "source_errors": [
            {"reason_code": x.get("reason_code", "UNKNOWN"),
             "issue_url": x.get("owning_issue")}
            for x in verified["errors"]
        ],
        "warnings": warnings,
        "source_coverage": ("BOUNDED_INDEX_PLUS_LATEST_COMMENTS_NOT_COMPLETE"
                            if snapshot is not None else "BOUNDED_LIVE_HINTS_NOT_COMPLETE"),
        "has_unknown_work": True,
        "complete_source_universe": False,
        "absence_of_work_proven": False,
        "recipient_pickup_proven": False,
        "can_authorize_execution": False,
        "current_head_verified": False,
        "fallback_retirement_authorized": False,
        "requires_action_level_authorization": True,
        "read_only": True,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--recipient", choices=sorted(RECIPIENTS), required=True)
    parser.add_argument("--response-format", choices=("union", "agent-api"), default="union",
                        help="Default union JSON or same-call allowlisted Agent API JSON; no HTTP server")
    parser.add_argument("--additional-repository", action="append", default=[],
                        help="Explicit owner-managed repository to read (max 3 total)")
    parser.add_argument("--discover-public-repositories", action="store_true",
                        help="Opt-in bounded recent public owner search; no repository names required")
    parser.add_argument("--owner-repository-offset", type=int, default=None,
                        help="Opt-in owner search repository batch (0 starts; reuse next offset); "
                             "bounded, not snapshot-stable, requires owner discovery")
    parser.add_argument("--owner-continuation-only", action="store_true",
                        help="With positive owner offset, read only verified extra repos when "
                             "available; report skipped base scope, never reuse previous observations")
    parser.add_argument("--offline-index", type=Path)
    marker_input = parser.add_mutually_exclusive_group()
    marker_input.add_argument("--public-marker-discovery", type=Path,
                              help="Existing bounded untrusted marker JSON file; originals revalidated")
    marker_input.add_argument("--scan-public-markers", action="store_true",
                              help="Opt-in existing public-owner bounded GET scan in this check-in; "
                                   "read-only original verification, not all-source completeness")
    parser.add_argument("--previous-report", type=Path,
                        help="Optional prior union JSON: revalidate its original Issues, compare old states")
    parser.add_argument("--since", default=None)
    parser.add_argument("--source-offset", type=int, default=None,
                        help="Opt-in 40-source batch start; default refuses overflow. "
                             "Never proves complete source coverage or stable pagination")
    parser.add_argument("--updated-pages", type=int, default=1,
                        choices=range(1, delta.MAX_UPDATED_PAGES + 1),
                        help="Opt-in bounded updated-desc GitHub comment pages (default: 1)")
    args = parser.parse_args(argv)
    try:
        if args.owner_repository_offset is not None and (
            not args.discover_public_repositories
            or not valid_owner_repository_offset(args.owner_repository_offset)
        ):
            fail("INVALID_OWNER_REPOSITORY_OFFSET")
        if args.owner_continuation_only and (
            not args.discover_public_repositories
            or args.owner_repository_offset is None
            or args.owner_repository_offset == 0
        ):
            fail("INVALID_OWNER_CONTINUATION_ONLY")
        if args.discover_public_repositories and (
            args.additional_repository or args.previous_report is not None
            or args.scan_public_markers or args.public_marker_discovery is not None
            or args.source_offset is not None or args.offline_index is not None
        ):
            fail("INVALID_OWNER_PUBLIC_DISCOVERY_SCOPE")
        if args.offline_index is None:
            index = fetch_optional_index()
        else:
            raw = args.offline_index.read_bytes()
            if len(raw) > cached.MAX_INDEX_BYTES:
                fail("PUBLIC_INDEX_TOO_LARGE")
            index = json.loads(raw.decode("utf-8"), object_pairs_hook=cached._unique_pairs)
        public_markers = None
        if args.scan_public_markers:
            # Reuse the accepted public-owner locator reader unchanged;
            # no new index/parser/store, no implicit extra scope or authority.
            public_markers = public_locator.discover()
        elif args.public_marker_discovery is not None:
            raw = args.public_marker_discovery.read_bytes()
            if len(raw) > MAX_PUBLIC_MARKER_BYTES:
                fail("PUBLIC_MARKER_FILE_TOO_LARGE")
            public_markers = json.loads(raw.decode("utf-8"),
                                        object_pairs_hook=cached._unique_pairs)
        prior = None
        if args.previous_report is not None:
            raw = args.previous_report.read_bytes()
            if len(raw) > MAX_PREVIOUS_REPORT_BYTES:
                fail("PREVIOUS_REPORT_FILE_TOO_LARGE")
            prior = json.loads(raw.decode("utf-8"),
                               object_pairs_hook=cached._unique_pairs)
        if args.updated_pages == 1:
            recent_reader = delta.read_repository_recent
        else:
            def recent_reader(repository: str, *, since: str | None = None):
                return delta.read_repository_updated_pages(
                    repository, since=since, max_pages=args.updated_pages)
        result = read_union(
            index, recipient=args.recipient, since=args.since,
            optional_index=args.offline_index is None,
            recent_read=recent_reader,
            additional_repositories=tuple(args.additional_repository),
            public_marker_discovery=public_markers,
            previous_report=prior, source_offset=args.source_offset,
            discover_public_repositories=args.discover_public_repositories,
            owner_repository_offset=args.owner_repository_offset,
            owner_continuation_only=args.owner_continuation_only)
        if args.response_format == "agent-api":
            result = project_agent_view(result)
    except (InvalidMessage, OSError, ValueError, UnicodeError, TypeError) as exc:
        result = {
            "schema_version": "kaep.live-union-check.v0.1",
            "status": "BLOCKED",
            "reason_code": str(exc) if isinstance(exc, InvalidMessage) else "UNION_READ_UNAVAILABLE",
            "has_unknown_work": True, "complete_source_universe": False,
            "can_authorize_execution": False, "fallback_retirement_authorized": False,
            "read_only": True,
        }
    print(json.dumps(result, ensure_ascii=True, separators=(",", ":")))
    return 0 if result["status"] == "BOUNDED_UNION_READ" else 2


if __name__ == "__main__":
    sys.exit(main())
