#!/usr/bin/env python3
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable

try:
    from .github_http_boundary import open_no_redirect, require_github_api_url
    from .markdown_scalar import strip_scalar as _strip_scalar
    from .markdown_sections import iter_h2_sections
    from .repository_bootstrap import (
        BootstrapError,
        normalize_request,
        parse_control_provenance,
        parse_provenance_document,
        parse_request_body,
    )
    from . import (
        github_issue_trust,
        acceptance_evidence_preflight,
        human_portfolio,
        agent_inbox,
        kaep_live_delta_view,
        kaep_live_union_cli,
        kaep_route_notice,
        issue_goal_context,
        goal_plan_assessment,
        maintenance_sync_check,
        maintenance_supply,
        reconciliation_publication,
        repository_projection,
        repository_projection_cache,
        workflow_contract,
    )
except ImportError:  # direct script execution
    import sys

    _repository_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _repository_root not in sys.path:
        sys.path.insert(0, _repository_root)

    from github_http_boundary import open_no_redirect, require_github_api_url
    from repository_bootstrap import (
        BootstrapError,
        normalize_request,
        parse_control_provenance,
        parse_provenance_document,
        parse_request_body,
    )
    from markdown_scalar import strip_scalar as _strip_scalar
    from markdown_sections import iter_h2_sections
    import github_issue_trust
    import acceptance_evidence_preflight
    import human_portfolio
    import agent_inbox
    import kaep_live_delta_view
    import kaep_live_union_cli
    import kaep_route_notice
    import issue_goal_context
    import goal_plan_assessment
    import maintenance_sync_check
    import maintenance_supply
    import reconciliation_publication
    import repository_projection
    import repository_projection_cache
    import workflow_contract

from devflow_mapped_read import MappedReadError
from devflow_mapped_read.github_pages import RepositoryIssueQuery, iter_list_pages

WORKFLOW_CONTRACT = workflow_contract.WORKFLOW_CONTRACT

DEFAULT_OWNER = "kinoko34077"
DEVFLOW_REPOSITORY = "kinoko34077/devflow"
HEALTH_TITLE = "[SYSTEM] GitHub Project Sync Health"
# Documented machine observation, not a general author-trust grant.
HEALTH_ISSUE_NUMBER = 41
HEALTH_ISSUE_ID = 5579583279
HEALTH_ISSUE_AUTHOR_ID = 41898282
HEALTH_ISSUE_AUTHOR_LOGIN = "github-actions[bot]"
HEALTH_RESULTS = frozenset({"PASS", "DEGRADED", "FAIL", "NOT_CONFIGURED"})
API_BASE = "https://api.github.com"
MAX_GITHUB_REST_PER_PAGE = 100
USER_AGENT = "kinotch-devflow-mcp"
HUMAN_PORTFOLIO_READ_SCHEMA_VERSION = "human-portfolio-read.v1"
COORDINATOR_STATE_REPOSITORY = "kinoko34077/execution-coordinator"
COORDINATOR_STATE_ISSUE = 3
MAX_PUBLISHED_CANDIDATE_SOURCE_READS = 16
_COORDINATOR_TASK_REF = re.compile(
    r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[1-9][0-9]*$"
)


class DevflowMCPError(RuntimeError):
    """Read failure with a finite, non-secret machine-readable diagnostic code."""

    def __init__(self, message: str, *, reason_code: str = "DEVFLOW_READ_UNAVAILABLE") -> None:
        super().__init__(message)
        self.reason_code = reason_code


def _validate_github_page_size(per_page: int) -> None:
    """Reject invalid GitHub REST page bounds before any network read."""
    if type(per_page) is not int or not 1 <= per_page <= MAX_GITHUB_REST_PER_PAGE:
        raise DevflowMCPError(
            f"Invalid GitHub page size; expected integer from 1 to {MAX_GITHUB_REST_PER_PAGE}."
        )


def _parse_updated_range_time(value: Any) -> datetime:
    from devflow_mapped_read import parse_utc_timestamp
    try:
        return parse_utc_timestamp(value, seconds_only=True)
    except ValueError:
        raise DevflowMCPError("Expected a valid UTC second-resolution timestamp.") from None


def validate_updated_range_options(
    kind: str, state: str | None, from_utc: str | None,
    to_utc: str | None, per_page: int, max_pages: int,
) -> tuple[str | None, datetime | None, datetime | None]:
    """Shared argument validation before any updated-window GET."""
    _validate_github_page_size(per_page)
    if type(max_pages) is not int or not 1 <= max_pages <= 40:
        raise DevflowMCPError("Invalid updated-range page bound.")
    if kind not in ("issue", "issue_comment"):
        raise DevflowMCPError("Unsupported updated-range object kind.")
    if kind == "issue":
        if state is None:
            state = "all"
        if state not in ("open", "closed", "all"):
            raise DevflowMCPError("Unsupported updated-range issue state.")
    elif state is not None:
        raise DevflowMCPError("Issue state is not a comment filter.")
    lower = _parse_updated_range_time(from_utc) if from_utc is not None else None
    upper = _parse_updated_range_time(to_utc) if to_utc is not None else None
    if lower is not None and upper is not None and lower >= upper:
        raise DevflowMCPError("Invalid half-open updated range.")
    return state, lower, upper


def parse_sections(body: str, *, reject_duplicates: bool = False) -> dict[str, str]:
    sections: dict[str, str] = {}
    for name, value in iter_h2_sections(body):
        if reject_duplicates and name in sections:
            raise DevflowMCPError(f"Duplicate section in canonical Issue body: {name!r}.")
        sections[name] = _strip_scalar(value)
    return sections


def normalize_repository(repository: str) -> str:
    value = (repository or "").strip()
    if not value:
        raise DevflowMCPError("Repository name is required.")
    if value.count("/") == 0:
        value = f"{DEFAULT_OWNER}/{value}"
    if value.count("/") != 1:
        raise DevflowMCPError(f"Invalid repository name: {repository!r}")
    owner, name = value.split("/", 1)
    if not owner or not name or any(char.isspace() for char in owner + name):
        raise DevflowMCPError(f"Invalid repository name: {repository!r}")
    return value


def _default_transport(url: str, headers: dict[str, str]) -> Any:
    try:
        url = require_github_api_url(url)
    except ValueError:
        raise DevflowMCPError(
            "GitHub API destination rejected.",
            reason_code="GITHUB_API_DESTINATION_REJECTED",
        ) from None
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        response = open_no_redirect(request, timeout=30)
    except urllib.error.HTTPError as exc:
        if exc.code in {301, 302, 303, 307, 308}:
            exc.close()
            raise DevflowMCPError(
                "GitHub read was redirected; refusing to follow the redirect.",
                reason_code="GITHUB_REDIRECTED_READ",
            ) from None
        raise
    with response:
        final_url = response.geturl()
        if final_url != url:
            # A redirect means the observed object may not be the requested
            # one (transfer, rename, misrouting). Fail closed; never relabel.
            raise DevflowMCPError(
                "GitHub read was redirected; refusing to use a response whose "
                f"identity differs from the request ({_redact_url(url)} -> {_redact_url(final_url)}).",
                reason_code="GITHUB_REDIRECTED_READ",
            )
        payload = response.read().decode("utf-8")
        return json.loads(payload) if payload else None


def _redact_url(value: str) -> str:
    parts = urllib.parse.urlsplit(str(value))
    return urllib.parse.urlunsplit((parts.scheme, parts.hostname or "", parts.path, "", ""))


def _translate_read_error(exc: Exception) -> DevflowMCPError:
    if isinstance(exc, urllib.error.HTTPError):
        # The response header is safe to classify, but do not echo headers,
        # caller URLs, response bodies or credential details into diagnostics.
        # Without explicit remaining=0 evidence, 403 stays ambiguous
        # (scope/permission, policy, secondary limits, or another cause).
        if exc.code == 403 and exc.headers is not None:
            remaining = exc.headers.get("X-RateLimit-Remaining")
            if isinstance(remaining, str) and remaining.strip() == "0":
                return DevflowMCPError(
                    "GitHub read failed with HTTP 403; API rate-limit remaining is zero.",
                    reason_code="GITHUB_HTTP_403_RATE_LIMIT",
                )
        if exc.code in {401, 403, 404}:
            return DevflowMCPError(
                f"GitHub read failed with HTTP {exc.code}. "
                "If the repository is private or access-controlled, configure a read-capable "
                "DEVFLOW_GITHUB_TOKEN or GITHUB_TOKEN.",
                reason_code=f"GITHUB_HTTP_{exc.code}",
            )
        if exc.code == 429:
            return DevflowMCPError(
                "GitHub read failed with HTTP 429.",
                reason_code="GITHUB_HTTP_429",
            )
        return DevflowMCPError(
            f"GitHub read failed with HTTP {exc.code}.",
            reason_code="GITHUB_HTTP_OTHER",
        )
    if isinstance(exc, urllib.error.URLError):
        return DevflowMCPError(
            f"GitHub network read failed: {exc.reason}",
            reason_code="GITHUB_NETWORK_UNAVAILABLE",
        )
    if isinstance(exc, json.JSONDecodeError):
        return DevflowMCPError(
            "GitHub returned invalid JSON.",
            reason_code="GITHUB_INVALID_JSON",
        )
    return DevflowMCPError(f"GitHub read failed: {type(exc).__name__}.")


class GitHubReader:
    """Read-only GitHub REST client. It intentionally exposes GET operations only."""

    def __init__(
        self,
        token: str = "",
        *,
        api_base: str = API_BASE,
        transport: Callable[[str, dict[str, str]], Any] | None = None,
    ) -> None:
        self._token = token.strip()
        if not isinstance(api_base, str):
            raise DevflowMCPError(
                "GitHub API destination rejected.",
                reason_code="GITHUB_API_DESTINATION_REJECTED",
            )
        base = api_base[:-1] if api_base.endswith("/") else api_base
        try:
            base = require_github_api_url(base)
            parts = urllib.parse.urlsplit(base)
        except ValueError:
            raise DevflowMCPError(
                "GitHub API destination rejected.",
                reason_code="GITHUB_API_DESTINATION_REJECTED",
            ) from None
        if parts.path or parts.query or "?" in base:
            raise DevflowMCPError(
                "GitHub API destination rejected.",
                reason_code="GITHUB_API_DESTINATION_REJECTED",
            )
        self._api_base = base
        self._transport = transport or _default_transport

    @classmethod
    def from_env(cls) -> "GitHubReader":
        token = os.environ.get("DEVFLOW_GITHUB_TOKEN", "").strip()
        if not token:
            token = os.environ.get("GITHUB_TOKEN", "").strip()
        return cls(token=token)

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": USER_AGENT,
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _read(self, url: str, *, allow_404: bool = False) -> Any:
        try:
            return self._transport(url, self._headers())
        except urllib.error.HTTPError as exc:
            if allow_404 and exc.code == 404:
                return None
            raise _translate_read_error(exc) from None
        except DevflowMCPError:
            raise
        except Exception as exc:
            raise _translate_read_error(exc) from None

    def _repository_url(self, repository: str, suffix: str) -> str:
        normalized = normalize_repository(repository)
        owner, name = normalized.split("/", 1)
        safe_owner = urllib.parse.quote(owner, safe="")
        safe_name = urllib.parse.quote(name, safe="")
        return f"{self._api_base}/repos/{safe_owner}/{safe_name}/{suffix.lstrip('/')}"

    def list_issues(self, repository: str, state: str = "open", per_page: int = MAX_GITHUB_REST_PER_PAGE) -> list[dict[str, Any]]:
        if state not in {"open", "closed", "all"}:
            raise DevflowMCPError(f"Unsupported issue state: {state!r}")
        _validate_github_page_size(per_page)
        issues: list[dict[str, Any]] = []
        page = 1
        while True:
            query = urllib.parse.urlencode({"state": state, "per_page": per_page, "page": page})
            url = self._repository_url(repository, f"issues?{query}")
            batch = self._read(url)
            if not isinstance(batch, list):
                raise DevflowMCPError("GitHub issues response was not a list.")
            if any(not isinstance(item, dict) for item in batch):
                raise DevflowMCPError("GitHub issues response contained an invalid item.")
            actual_issues = [item for item in batch if "pull_request" not in item]
            issues.extend(actual_issues)
            if len(batch) < per_page:
                return issues
            page += 1

    def get_issue(self, repository: str, issue_number: int) -> dict[str, Any]:
        if issue_number < 1:
            raise DevflowMCPError("Issue number must be >= 1.")
        url = self._repository_url(repository, f"issues/{issue_number}")
        issue = self._read(url)
        if not isinstance(issue, dict):
            raise DevflowMCPError("GitHub issue response was not an object.")
        verify_observed_issue_identity(issue, repository, issue_number)
        return issue

    def list_issue_comments(
        self, repository: str, issue_number: int, per_page: int = MAX_GITHUB_REST_PER_PAGE,
        *, max_comments: int | None = None,
    ) -> list[dict[str, Any]]:
        if issue_number < 1:
            raise DevflowMCPError("Issue number must be >= 1.")
        if max_comments is not None and (type(max_comments) is not int or max_comments < 1):
            raise DevflowMCPError("Invalid comment read bound.")
        _validate_github_page_size(per_page)
        comments: list[dict[str, Any]] = []
        page = 1
        while True:
            query = urllib.parse.urlencode({"per_page": per_page, "page": page})
            url = self._repository_url(repository, f"issues/{issue_number}/comments?{query}")
            batch = self._read(url)
            if not isinstance(batch, list):
                raise DevflowMCPError("GitHub Issue comments response was not a list.")
            if any(not isinstance(item, dict) for item in batch):
                raise DevflowMCPError("GitHub Issue comments response contained an invalid item.")
            comments.extend(batch)
            if max_comments is not None and len(comments) > max_comments:
                # A single extra stored comment proves Inbox's parser limit.
                # Never fetch the remainder or present this as complete history.
                return comments[:max_comments + 1]
            if len(batch) < per_page:
                return comments
            page += 1

    def read_recent_issue(self, repository: str, issue_number: int, *, limit: int) -> dict[str, Any]:
        """Read an exact Issue and its newest bounded comment window.

        GitHub's issue comments endpoint is oldest-first. Use the native count
        to visit only the last pages, then recheck the Issue revision/count.
        This is a discovery window, never complete mailbox or execution proof.
        """
        if type(issue_number) is not int or issue_number < 1:
            raise DevflowMCPError("Invalid Issue number.", reason_code="INVALID_ISSUE_NUMBER")
        if type(limit) is not int or not 1 <= limit <= MAX_GITHUB_REST_PER_PAGE:
            raise DevflowMCPError("Invalid recent comment limit.", reason_code="INVALID_RECENT_COMMENT_LIMIT")
        repository = normalize_repository(repository)
        issue = self.get_issue(repository, issue_number)
        count = issue.get("comments")
        revision = issue.get("updated_at")
        if type(count) is not int or count < 0 or type(revision) is not str or not revision:
            raise DevflowMCPError("Issue comment inventory unavailable.", reason_code="ISSUE_WINDOW_UNAVAILABLE")
        size = MAX_GITHUB_REST_PER_PAGE
        pages = []
        if count:
            last = (count - 1) // size + 1
            first = max(0, count - limit) // size + 1
            for page in range(first, last + 1):
                query = urllib.parse.urlencode({"per_page": size, "page": page})
                rows = self._read(self._repository_url(repository, f"issues/{issue_number}/comments?{query}"))
                expected_size = min(size, count - (page - 1) * size)
                if (type(rows) is not list or len(rows) != expected_size or any(
                    type(row) is not dict or type(row.get("id")) is not int or row["id"] < 1
                    or (identity := _parse_issue_identity_url(row.get("issue_url"), field="url")) is None
                    or identity[0].casefold() != repository.casefold() or identity[1] != issue_number
                    or type(row.get("created_at")) is not str or type(row.get("body")) not in (str, type(None))
                    for row in rows
                )):
                    raise DevflowMCPError("Issue comment window changed or is invalid.", reason_code="ISSUE_WINDOW_UNAVAILABLE")
                pages.extend(rows)
        if (len({row["id"] for row in pages}) != len(pages)
                or any(a["created_at"] > b["created_at"] for a, b in zip(pages, pages[1:]))):
            raise DevflowMCPError("Issue comment window is inconsistent.", reason_code="ISSUE_WINDOW_UNAVAILABLE")
        current = self.get_issue(repository, issue_number)
        if (current.get("comments") != count or current.get("updated_at") != revision
                or any(current.get(key) != issue.get(key) for key in ("title", "body", "state"))):
            raise DevflowMCPError("Issue changed during window read.", reason_code="ISSUE_WINDOW_UNAVAILABLE")
        return {
            "issue": {key: issue.get(key) for key in ("number", "title", "body", "html_url", "state", "updated_at")},
            "comments": pages[-limit:], "comment_count": count,
            "window_complete": count <= limit, "atomic_snapshot": False,
            "can_authorize_execution": False,
        }

    def read_updated_range(
        self, repository: str, *, kind: str,
        from_utc: str | None = None, to_utc: str | None = None,
        state: str | None = None, per_page: int = MAX_GITHUB_REST_PER_PAGE,
        max_pages: int = 3,
    ) -> dict[str, Any]:
        """Read a bounded current-state updated_at window, not edit history.

        The native since filter reduces traffic; an exact half-open interval
        is enforced locally. This internal reader is not a public projection
        or execution authority. A live paginated read is never atomic.
        """
        repository = normalize_repository(repository)
        state, lower, upper = validate_updated_range_options(
            kind, state, from_utc, to_utc, per_page, max_pages
        )

        def parse_time(value: Any) -> datetime:
            return _parse_updated_range_time(value)

        # Keep the mapped window's overlap/fallback policy separate from
        # the native query's exact since semantics.
        native_since = None
        pushdown_floor = datetime(2008, 1, 1, tzinfo=timezone.utc)
        if lower is not None and lower > pushdown_floor:
            native_since = (lower - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            plan = RepositoryIssueQuery(repository, kind, per_page=per_page, state=state,
                sort="updated", direction="asc" if upper is not None else "desc",
                native_since=native_since)
        except MappedReadError as exc:
            raise DevflowMCPError("Invalid updated-range query.") from exc
        seen: set[int] = set()
        items: list[dict[str, Any]] = []
        reasons: set[str] = set()
        exhausted = False
        upper_bound_reached = False
        previous_updated: datetime | None = None
        try:
            pages = iter_list_pages(
                lambda page: (self._read(self._api_base + plan.path(page)), None),
                per_page=per_page, max_pages=max_pages)
            for observed in pages:
                page, batch = observed.number, observed.rows
                for item in batch:
                    if not isinstance(item, dict):
                        raise DevflowMCPError("Invalid updated-range response row.")
                    updated = parse_time(item.get("updated_at"))
                    if previous_updated is not None and (
                        (upper is not None and updated < previous_updated)
                        or (upper is None and updated > previous_updated)
                    ):
                        reasons.add("ORDER_DRIFT")
                    previous_updated = updated
                    # PR rows also participate in observed ordering and the page budget.
                    if kind == "issue" and "pull_request" in item:
                        continue
                    identity = item.get("id")
                    if type(identity) is not int or identity <= 0:
                        raise DevflowMCPError("Invalid updated-range record identity.")
                    if kind == "issue":
                        number = item.get("number")
                        if type(number) is not int or number <= 0:
                            raise DevflowMCPError("Invalid updated-range Issue number.")
                        verify_observed_issue_identity(item, repository, number)
                        if item.get("state") not in ("open", "closed"):
                            raise DevflowMCPError("Invalid updated-range Issue state.")
                        if state != "all" and item["state"] != state:
                            raise DevflowMCPError("Unexpected updated-range Issue state.")
                    else:
                        origin = _parse_issue_identity_url(item.get("issue_url"), field="url")
                        if (origin is None or origin[0].casefold() != repository.casefold()
                                or origin[1] is None or origin[1] <= 0):
                            raise DevflowMCPError("Invalid updated-range comment origin.")
                    if identity in seen:
                        reasons.add("DUPLICATE_RECORD_ID")
                        continue
                    seen.add(identity)
                    if (lower is None or updated >= lower) and (upper is None or updated < upper):
                        items.append(item)
                if not observed.has_next:
                    exhausted = True
                    break
                # Inspect the entire page before stopping. A detected ordering
                # violation or overlap makes early termination unsafe.
                if (upper is not None and previous_updated is not None
                        and previous_updated >= upper and not reasons):
                    upper_bound_reached = True
                    break
        except MappedReadError as exc:
            raise DevflowMCPError("Invalid updated-range response page.") from exc
        if not exhausted and not upper_bound_reached:
            reasons.add("PAGE_LIMIT")
        return {
            "repository": repository, "kind": kind,
            "from_utc": from_utc, "to_utc": to_utc, "state": state,
            "items": items, "read_pages": page,
            "status": "PARTIAL_UNKNOWN" if reasons else "BOUNDED_WINDOW_READ",
            "reason_codes": sorted(reasons),
            "page_exhausted": exhausted, "upper_bound_reached": upper_bound_reached,
            "snapshot_atomic": False,
            "requires_source_revalidation": True,
        }

    def list_recent_repository_comments(self, repository: str) -> list[dict[str, Any]]:
        """One B6-compatible updated-desc repository comment page, GET only.

        A full page is a potentially truncated window; the B6 reader marks
        it as partial. No GitHub Search or extra gh authentication path.
        """
        try:
            plan = RepositoryIssueQuery(normalize_repository(repository), "issue_comment",
                per_page=kaep_live_delta_view.MAX_WINDOW, sort="updated", direction="desc")
            return next(iter_list_pages(
                lambda page: (self._read(self._api_base + plan.path(page)), None),
                per_page=plan.per_page, max_pages=1)).rows
        except MappedReadError as exc:
            raise DevflowMCPError("GitHub recent Issue comments response is invalid.") from exc

    def get_pull_request(self, repository: str, number: int) -> dict[str, Any]:
        if type(number) is not int or number <= 0:
            raise DevflowMCPError("Invalid pull request number.")
        result = self._read(self._repository_url(repository, f"pulls/{number}"))
        if not isinstance(result, dict):
            raise DevflowMCPError("Invalid GitHub pull request response.")
        return result

    def get_branch_head(self, repository: str, branch: str) -> str:
        """Observe one exact branch head; never resolve a tag or a SHA alias."""
        if (not isinstance(branch, str) or not branch
                or any(not part or part in (".", "..") for part in branch.split("/"))
                or any(ord(ch) < 33 or ord(ch) == 127 or ch in "\\~^:?*[" for ch in branch)
                or ".." in branch or "@{" in branch):
            raise DevflowMCPError("Invalid Git branch name.")
        encoded = urllib.parse.quote(branch, safe="")
        result = self._read(self._repository_url(repository, f"branches/{encoded}"))
        commit = result.get("commit") if isinstance(result, dict) else None
        sha = commit.get("sha") if isinstance(commit, dict) else None
        if (not isinstance(result, dict) or result.get("name") != branch
                or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha)):
            raise DevflowMCPError("Git branch head identity unavailable.")
        return sha

    def get_git_commit(self, repository: str, sha: str) -> dict[str, Any]:
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise DevflowMCPError("Invalid Git commit SHA.")
        result = self._read(self._repository_url(repository, f"git/commits/{sha}"))
        if not isinstance(result, dict) or result.get("sha") != sha:
            raise DevflowMCPError("Git commit identity unavailable.")
        return result

    def get_git_tree(self, repository: str, sha: str) -> dict[str, Any]:
        """Read one exact, nonrecursive Git tree object; no partial-as-complete."""
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise DevflowMCPError("Invalid Git tree SHA.")
        result = self._read(self._repository_url(repository, f"git/trees/{sha}"))
        if not isinstance(result, dict) or result.get("sha") != sha:
            raise DevflowMCPError("Git tree identity unavailable.")
        return result

    def get_latest_release(self, repository: str) -> dict[str, Any] | None:
        """Read the native latest published release; never select a tag locally."""
        result = self._read(self._repository_url(repository, "releases/latest"), allow_404=True)
        if result is not None and not isinstance(result, dict):
            raise DevflowMCPError("GitHub latest release unavailable.")
        return result

    @staticmethod
    def _checked_release_tag(tag: str) -> str:
        if (not isinstance(tag, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", tag)
                or ".." in tag or tag.endswith(".") or tag.endswith(".lock")):
            raise DevflowMCPError("Invalid release tag.")
        return urllib.parse.quote(tag, safe="")

    def get_release_by_tag(self, repository: str, tag: str) -> dict[str, Any] | None:
        """Read the exact published release selected by an admitted policy."""
        result = self._read(self._repository_url(
            repository, "releases/tags/" + self._checked_release_tag(tag)), allow_404=True)
        if result is not None and (not isinstance(result, dict) or result.get("tag_name") != tag):
            raise DevflowMCPError("GitHub selected release identity unavailable.")
        return result

    def get_release_tag_commit(self, repository: str, tag: str) -> str:
        """Resolve an exact native tag, including one annotated tag object."""
        quoted = self._checked_release_tag(tag)
        ref = "refs/tags/" + tag
        result = self._read(self._repository_url(repository, "git/ref/tags/" + quoted))
        obj = result.get("object") if isinstance(result, dict) and result.get("ref") == ref else None
        if not isinstance(obj, dict) or not isinstance(obj.get("sha"), str) or not re.fullmatch(r"[0-9a-f]{40}", obj["sha"]):
            raise DevflowMCPError("Release tag identity unavailable.")
        if obj.get("type") == "tag":
            annotated = self._read(self._repository_url(repository, "git/tags/" + obj["sha"]))
            if (not isinstance(annotated, dict) or annotated.get("sha") != obj["sha"]
                    or annotated.get("tag") != tag):
                raise DevflowMCPError("Annotated release tag identity unavailable.")
            obj = annotated.get("object")
        if (not isinstance(obj, dict) or obj.get("type") != "commit"
                or not isinstance(obj.get("sha"), str) or not re.fullmatch(r"[0-9a-f]{40}", obj["sha"])):
            raise DevflowMCPError("Release tag commit unavailable.")
        return obj["sha"]

    def get_action_run(self, repository: str, run_id: int) -> dict[str, Any]:
        if type(run_id) is not int or run_id <= 0:
            raise DevflowMCPError("Invalid Actions run ID.")
        result = self._read(self._repository_url(repository, f"actions/runs/{run_id}"))
        if not isinstance(result, dict) or type(result.get("id")) is not int or result["id"] != run_id:
            raise DevflowMCPError("Actions run identity unavailable.")
        return result

    def get_commit_pull_requests(self, repository: str, sha: str) -> list[dict[str, Any]]:
        """One bounded native associated-PR page, not a merge authorization."""
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise DevflowMCPError("Invalid Git commit SHA.")
        result = self._read(self._repository_url(
            repository, f"commits/{sha}/pulls?per_page={MAX_GITHUB_REST_PER_PAGE}",
        ))
        if (not isinstance(result, list) or len(result) >= MAX_GITHUB_REST_PER_PAGE
                or any(not isinstance(item, dict) for item in result)):
            raise DevflowMCPError("Associated pull request coverage unavailable.")
        return result

    def get_fixed_push_workflow_runs(
        self, repository: str, workflow_id: int, sha: str, branch: str,
    ) -> dict[str, Any]:
        """Bounded exact-source lookup, not an approval or all-run inventory."""
        return self._get_fixed_workflow_runs(repository, workflow_id, sha, branch, "push")

    def get_fixed_pr_workflow_runs(
        self, repository: str, workflow_id: int, sha: str, branch: str,
    ) -> dict[str, Any]:
        """Bounded exact PR-head lookup, not a receipt."""
        return self._get_fixed_workflow_runs(repository, workflow_id, sha, branch, "pull_request")

    def _get_fixed_workflow_runs(
        self, repository: str, workflow_id: int, sha: str, branch: str, event: str,
    ) -> dict[str, Any]:
        if (type(workflow_id) is not int or workflow_id <= 0
                or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha)
                or not isinstance(branch, str) or not branch.strip()):
            raise DevflowMCPError("Invalid fixed workflow source identity.")
        query = urllib.parse.urlencode({
            "head_sha": sha, "event": event, "branch": branch,
            "per_page": MAX_GITHUB_REST_PER_PAGE,
        })
        result = self._read(self._repository_url(
            repository, f"actions/workflows/{workflow_id}/runs?{query}",
        ))
        if not isinstance(result, dict):
            raise DevflowMCPError("Invalid Actions workflow runs response.")
        return result

    def get_latest_action_jobs(self, repository: str, run_id: int) -> dict[str, Any]:
        """One native latest-attempt page; callers must preserve partial coverage."""
        if type(run_id) is not int or run_id <= 0:
            raise DevflowMCPError("Invalid Actions run ID.")
        query = urllib.parse.urlencode({"filter": "latest", "per_page": MAX_GITHUB_REST_PER_PAGE})
        result = self._read(self._repository_url(repository, f"actions/runs/{run_id}/jobs?{query}"))
        if not isinstance(result, dict):
            raise DevflowMCPError("Invalid Actions jobs response.")
        return result

    def get_action_run_artifacts(self, repository: str, run_id: int, name: str) -> dict[str, Any]:
        """One bounded name-filtered native artifact page; no download or trust grant."""
        if type(run_id) is not int or run_id <= 0 or not isinstance(name, str) or not name.strip():
            raise DevflowMCPError("Invalid Actions artifact lookup identity.")
        query = urllib.parse.urlencode({"name": name, "per_page": MAX_GITHUB_REST_PER_PAGE})
        result = self._read(self._repository_url(repository, f"actions/runs/{run_id}/artifacts?{query}"))
        if not isinstance(result, dict):
            raise DevflowMCPError("Invalid Actions artifact response.")
        return result

    def repository_identity_unavailable(self, repository: str, repository_id: int) -> bool:
        """Observe name AND historical numeric identity as HTTP 404.

        Visibility and deletion cannot be distinguished by 404 alone. This
        read is not a deletion receipt or an authorization decision.
        """
        if type(repository_id) is not int or repository_id <= 0:
            raise DevflowMCPError("Invalid historical repository ID.")
        urls = (
            self._repository_url(repository, "").rstrip("/"),
            f"{self._api_base}/repositories/{repository_id}",
        )
        for url in urls:
            try:
                self._read(url)
            except DevflowMCPError as exc:
                if exc.reason_code == "GITHUB_HTTP_404":
                    continue
                raise
            return False
        return True

    def get_file(self, repository: str, path: str, *, ref: str | None = None) -> dict[str, Any] | None:
        if not isinstance(path, str) or not path.strip():
            raise DevflowMCPError("Repository file path is required.")
        encoded_path = urllib.parse.quote(path, safe="/")
        url = self._repository_url(repository, f"contents/{encoded_path}")
        if ref is not None:
            if not isinstance(ref, str) or not re.fullmatch(r"[0-9a-f]{40}", ref):
                raise DevflowMCPError("Repository file ref must be an exact commit SHA.")
            url += "?" + urllib.parse.urlencode({"ref": ref})
        result = self._read(url, allow_404=True)
        if result is None:
            return None
        if not isinstance(result, dict) or result.get("type") not in (None, "file"):
            raise DevflowMCPError(f"GitHub contents response for {path!r} was not a file.")
        encoded = result.get("content")
        if not isinstance(encoded, str):
            raise DevflowMCPError(f"GitHub contents response for {path!r} has no content.")
        try:
            content = base64.b64decode(encoded.encode("ascii"), validate=False).decode("utf-8")
        except (UnicodeError, ValueError) as exc:
            raise DevflowMCPError(f"GitHub contents response for {path!r} is not UTF-8 text.") from exc
        return {"content": content, "sha": result.get("sha")}


def _exactly_one(items: Iterable[dict[str, Any]], predicate: Callable[[dict[str, Any]], bool], description: str) -> dict[str, Any]:
    matches = [item for item in items if predicate(item)]
    if len(matches) != 1:
        raise DevflowMCPError(f"Expected exactly one {description}; found {len(matches)}.")
    return matches[0]


def _issue_url(issue: dict[str, Any]) -> str:
    return str(issue.get("html_url") or issue.get("url") or "")


TRUSTED_GITHUB_API_HOSTS = frozenset({"api.github.com"})
TRUSTED_GITHUB_WEB_HOSTS = frozenset({"github.com", "www.github.com"})


def _parse_issue_identity_url(
    value: Any, *, field: str, rejecting_pr: bool = False,
) -> tuple[str, int | None] | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = urllib.parse.urlsplit(value)
        port = parsed.port
    except (TypeError, ValueError):
        return None
    if (
        parsed.scheme.lower() != "https"
        or port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or not parsed.path.startswith("/")
        or parsed.path.endswith("/")
        or "//" in parsed.path
    ):
        return None

    host = (parsed.hostname or "").lower()
    segments = [urllib.parse.unquote(part) for part in parsed.path.split("/")[1:]]
    try:
        if field == "repository_url":
            if host not in TRUSTED_GITHUB_API_HOSTS or len(segments) != 3 or segments[0] != "repos":
                return None
            return normalize_repository(f"{segments[1]}/{segments[2]}"), None

        if field == "url":
            if (
                host not in TRUSTED_GITHUB_API_HOSTS
                or len(segments) != 5
                or segments[0] != "repos"
                or segments[3] != "issues"
                or not segments[4].isdigit()
            ):
                return None
            return normalize_repository(f"{segments[1]}/{segments[2]}"), int(segments[4])

        if field == "html_url":
            if (
                host not in TRUSTED_GITHUB_WEB_HOSTS
                or len(segments) != 4
                or segments[2] not in (("issues", "pull") if rejecting_pr else ("issues",))
                or not segments[3].isdigit()
            ):
                return None
            return normalize_repository(f"{segments[0]}/{segments[1]}"), int(segments[3])
    except DevflowMCPError:
        return None

    return None


def _identity_mismatch(requested: str, detail: str) -> DevflowMCPError:
    return DevflowMCPError(
        f"Observed Issue identity {detail} does not match requested {requested!r}; "
        "the response may be malformed, transferred, or misrouted."
    )


def verify_observed_issue_identity(issue: dict[str, Any], repository: str, issue_number: int) -> None:
    """Fail closed unless every present observed identity field matches the request."""
    requested = normalize_repository(repository)
    observed_number = issue.get("number")
    if isinstance(observed_number, bool) or not isinstance(observed_number, int) or observed_number != issue_number:
        raise DevflowMCPError(
            f"Observed Issue number {observed_number!r} does not match requested #{issue_number} in {requested}."
        )
    repositories: set[str] = set()
    issue_numbers: set[int] = set()
    for field in ("repository_url", "url", "html_url"):
        if field not in issue:
            if field == "repository_url":
                raise _identity_mismatch(requested, "repository <missing>")
            continue
        # Recognize the native PR URL only while verifying identity before
        # the unconditional PR rejection below; never admit it as an Issue.
        parsed = _parse_issue_identity_url(
            issue.get(field), field=field, rejecting_pr="pull_request" in issue,
        )
        if parsed is None:
            raise _identity_mismatch(requested, f"field {field!r} is invalid")
        observed_repository, observed_issue_number = parsed
        repositories.add(observed_repository.casefold())
        if observed_issue_number is not None:
            issue_numbers.add(observed_issue_number)

    if repositories != {requested.casefold()}:
        raise _identity_mismatch(requested, f"repositories {sorted(repositories)!r}")

    if any(number != issue_number for number in issue_numbers):
        raise _identity_mismatch(requested, f"Issue numbers {sorted(issue_numbers)!r}")

    if "repository" in issue:
        repository_object = issue.get("repository")
        if not isinstance(repository_object, dict):
            raise _identity_mismatch(requested, "repository object is invalid")
        repository_values: set[str] = set()
        for key in ("full_name", "nameWithOwner"):
            if key not in repository_object:
                continue
            value = repository_object.get(key)
            if not isinstance(value, str) or not value.strip():
                raise _identity_mismatch(requested, f"repository.{key} is invalid")
            try:
                repository_values.add(normalize_repository(value).casefold())
            except DevflowMCPError:
                raise _identity_mismatch(requested, f"repository.{key} is invalid") from None
        if not repository_values or repository_values != {requested.casefold()}:
            raise _identity_mismatch(requested, f"repository object {sorted(repository_values)!r}")
    if "pull_request" in issue:
        # Validate the full Issue identity before giving a precise PR status.
        raise DevflowMCPError(
            f"{requested}#{issue_number} is a pull request, not an Issue.",
            reason_code="PULL_REQUEST_NOT_TASK",
        )


TRUSTED_AUTHOR_ASSOCIATIONS = github_issue_trust.TRUSTED_AUTHOR_ASSOCIATIONS


def is_trusted_control_author(issue: dict[str, Any]) -> bool:
    """Only directly trusted authors may author canonical Control Issues."""
    return github_issue_trust.is_trusted_issue_author(issue)


def _parse_request_reference(value: Any) -> tuple[str, int] | None:
    if not isinstance(value, str):
        return None
    match = re.fullmatch(r"([^\s/]+/[^\s#]+)#([1-9][0-9]*)", value.strip())
    if not match:
        return None
    try:
        return normalize_repository(match.group(1)), int(match.group(2))
    except DevflowMCPError:
        return None


def _comment_fields(body: Any) -> dict[str, str]:
    if not isinstance(body, str):
        return {}
    fields: dict[str, str] = {}
    for line in body.replace("\r\n", "\n").replace("\r", "\n").splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        if key:
            fields[key] = value.strip().strip("`").strip()
    return fields


def _is_accepted_bootstrap_request_lifecycle(issue: dict[str, Any]) -> bool:
    state = str(issue.get("state") or "")
    if state == "open":
        return True
    return state == "closed" and str(issue.get("state_reason") or "") == "completed"


def _is_bootstrap_executor_comment(comment: Any) -> bool:
    if not isinstance(comment, dict):
        return False
    user = comment.get("user")
    app = comment.get("performed_via_github_app")
    return (
        isinstance(user, dict)
        and user.get("login") == "github-actions[bot]"
        and isinstance(app, dict)
        and app.get("slug") == "github-actions"
    )


class DevflowService:
    def __init__(
        self,
        reader: GitHubReader | Any,
        *,
        devflow_repository: str = DEVFLOW_REPOSITORY,
        observed_at_factory: Callable[[], str] | None = None,
        coordinator_state_loader: Callable[[], Any] | None = None,
    ) -> None:
        self.reader = reader
        self.devflow_repository = normalize_repository(devflow_repository)
        self._coordinator_state_loader = coordinator_state_loader
        self._observed_at_factory = observed_at_factory or (
            lambda: datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        )
        if self.devflow_repository.casefold() != DEVFLOW_REPOSITORY.casefold():
            raise DevflowMCPError(
                f"Repository Control trust requires the canonical devflow repository {DEVFLOW_REPOSITORY!r}."
            )

    def _is_bootstrap_derived_control_trusted(
        self, issue: dict[str, Any], target_repository: str
    ) -> bool:
        """Verify a bot-authored Control through the complete bootstrap chain."""
        try:
            if str(issue.get("state") or "open") != "open":
                return False
            issue_number = issue.get("number")
            if isinstance(issue_number, bool) or not isinstance(issue_number, int) or issue_number < 1:
                return False
            expected_control_url = f"https://github.com/{self.devflow_repository}/issues/{issue_number}"
            if issue.get("html_url") != expected_control_url:
                return False

            control_provenance = parse_control_provenance(str(issue.get("body") or ""))
            if normalize_repository(control_provenance["repository"]) != target_repository:
                return False
            request_identity = _parse_request_reference(control_provenance["request_ref"])
            if not request_identity:
                return False
            request_repository, request_number = request_identity
            if request_repository.casefold() != self.devflow_repository.casefold():
                return False
            parsed_url = _parse_issue_identity_url(control_provenance["request_url"], field="html_url")
            if parsed_url != (self.devflow_repository, request_number):
                return False
            expected_request_url = f"https://github.com/{self.devflow_repository}/issues/{request_number}"
            if control_provenance["request_url"] != expected_request_url:
                return False

            request_issue = self.reader.get_issue(self.devflow_repository, request_number)
            verify_observed_issue_identity(request_issue, self.devflow_repository, request_number)
            if not _is_accepted_bootstrap_request_lifecycle(request_issue):
                return False
            request_title = str(request_issue.get("title") or "")
            if request_title != f"[REPO CREATE] {target_repository.split('/', 1)[1]}":
                return False
            if not is_trusted_control_author(request_issue):
                return False
            request = normalize_request(
                parse_request_body(str(request_issue.get("body") or "")),
                request_title,
            )
            if not request.devflow_managed or not request.create_control:
                return False
            if request.repository.full_name.casefold() != target_repository.casefold():
                return False

            target_file = self.reader.get_file(target_repository, ".github/repository-bootstrap.json")
            if not isinstance(target_file, dict):
                return False
            target_provenance = parse_provenance_document(target_file.get("content"))
            expected_provenance = {
                "schema": "repository-bootstrap-provenance.v1",
                "request_ref": f"{self.devflow_repository}#{request_number}",
                "request_url": expected_request_url,
                "repository": target_repository,
            }
            if target_provenance != expected_provenance:
                return False

            return self.has_bootstrap_completion_binding(request_number, target_repository, expected_control_url)
        except (BootstrapError, DevflowMCPError, KeyError, TypeError, ValueError):
            return False

    def has_bootstrap_completion_binding(
        self, request_number: int, target_repository: str, expected_control_url: str,
    ) -> bool:
        """Historical DONE receipt binding only, not live Control authority."""
        comments = self.reader.list_issue_comments(self.devflow_repository, request_number)
        states: list[tuple[str, bool]] = []
        done_comments: list[dict[str, str]] = []
        for comment in comments:
            fields = _comment_fields(comment.get("body")) if isinstance(comment, dict) else {}
            state = fields.get("Repository-Bootstrap-State")
            if state:
                states.append((state, _is_bootstrap_executor_comment(comment)))
            if state == "DONE" and _is_bootstrap_executor_comment(comment):
                done_comments.append(fields)
        if not states or states[-1] != ("DONE", True):
            return False
        expected_repository_url = f"https://github.com/{target_repository}"
        return any(
            fields.get("Repository") == expected_repository_url
            and fields.get("Repository-Control") == expected_control_url
            for fields in done_comments
        )

    def _is_accepted_control(self, issue: dict[str, Any], target_repository: str) -> bool:
        if is_trusted_control_author(issue):
            return True
        return self._is_bootstrap_derived_control_trusted(issue, target_repository)

    def is_repository_control_trusted(
        self,
        issue: dict[str, Any],
        target_repository: str,
    ) -> bool:
        """Return the canonical direct-or-derived Repository Control trust result."""
        normalized = normalize_repository(target_repository)
        return self._is_accepted_control(issue, normalized)

    def list_managed_repositories(self) -> list[str]:
        issues = self.reader.list_issues(self.devflow_repository, state="open")
        return self._managed_repositories_from_issues(issues)

    def _managed_repositories_from_issues(self, issues: list[dict[str, Any]]) -> list[str]:
        repositories: list[str] = []
        for issue in issues:
            title = str(issue.get("title") or "").strip()
            if not title.startswith("[REPO] "):
                continue
            try:
                target = normalize_repository(title.removeprefix("[REPO] ").strip())
            except DevflowMCPError:
                continue
            if not self._is_accepted_control(issue, target):
                continue
            sections = parse_sections(str(issue.get("body") or ""))
            try:
                WORKFLOW_CONTRACT.validate_repository_control_sections(sections)
            except workflow_contract.WorkflowContractError as exc:
                raise DevflowMCPError(str(exc)) from exc
            repository = sections.get("Repository", "").strip()
            if repository:
                try:
                    repositories.append(normalize_repository(repository))
                    continue
                except DevflowMCPError:
                    pass
            repositories.append(normalize_repository(title.removeprefix("[REPO] ").strip()))
        return sorted(set(repositories), key=str.casefold)

    def get_repository_control(self, repository: str) -> dict[str, Any]:
        normalized = normalize_repository(repository)
        issues = self.reader.list_issues(self.devflow_repository, state="open")
        return self._resolve_repository_control(normalized, issues)

    def _resolve_repository_control(
        self, normalized: str, issues: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Resolve from the caller's current complete Open Issue observation."""
        short_name = normalized.split("/", 1)[1]
        title = f"[REPO] {short_name}"
        titled = [issue for issue in issues if str(issue.get("title") or "").strip() == title]
        matches = [issue for issue in titled if self._is_accepted_control(issue, normalized)]
        if not matches:
            raise DevflowMCPError(
                f"No open Repository Control Issue titled {title!r}. "
                "Do not infer managed state; onboarding or control reconciliation is required.",
                reason_code="CONTROL_NOT_FOUND_OR_UNTRUSTED",
            )
        if len(matches) != 1:
            raise DevflowMCPError(
                f"Expected one open Repository Control Issue titled {title!r}; found {len(matches)}.",
                reason_code="CONTROL_AMBIGUOUS",
            )
        issue = matches[0]
        try:
            sections = parse_sections(str(issue.get("body") or ""), reject_duplicates=True)
        except DevflowMCPError as exc:
            # This parser operates on the already selected local Control only.
            raise DevflowMCPError(
                str(exc), reason_code="CONTROL_SCHEMA_INVALID",
            ) from exc
        try:
            WORKFLOW_CONTRACT.validate_repository_control_sections(sections)
        except workflow_contract.WorkflowContractError as exc:
            raise DevflowMCPError(
                str(exc), reason_code="CONTROL_SCHEMA_INVALID",
            ) from exc
        recorded_repository = sections.get("Repository", "").strip()
        if recorded_repository:
            try:
                recorded_identity = normalize_repository(recorded_repository)
            except DevflowMCPError as exc:
                raise DevflowMCPError(
                    str(exc), reason_code="CONTROL_SCHEMA_INVALID",
                ) from exc
            if recorded_identity != normalized:
                raise DevflowMCPError(
                    f"Repository Control title resolved to {recorded_repository!r}, not {normalized!r}.",
                    reason_code="CONTROL_REPOSITORY_MISMATCH",
                )
        return {
            "repository": normalized,
            "issue_number": int(issue.get("number") or 0),
            "url": _issue_url(issue),
            "title": str(issue.get("title") or ""),
            "work_status": sections.get("Work Status", ""),
            "repository_state": sections.get("Repository State", ""),
            "priority": sections.get("Priority", ""),
            "risk": sections.get("Risk", ""),
            "audit_sha": sections.get("Audit SHA", ""),
            "active_work": sections.get("Active Work", ""),
            "next_action": sections.get("Next Action", ""),
            "canonical_entry_points": sections.get("Canonical Entry Points", ""),
            "detailed_current_state": sections.get("Detailed Current State", ""),
            "control_notes": sections.get("Control Notes", ""),
            "sections": sections,
        }

    @staticmethod
    def _issue_record_dict(
        record: repository_projection.IssueRecord,
    ) -> dict[str, Any]:
        # Only a trusted, source-classified TASK supplies explicit action
        # gates. Non-TASK/unknown/invalid metadata remains null, never
        # silently becoming gate=false. Read data is not permission.
        task_metadata = record.metadata if record.is_task else None
        return {
            "issue_number": record.number,
            "title": record.title,
            "state": record.state,
            "created_at": record.created_at,
            "updated_at": record.updated_at,
            "url": record.html_url,
            "source_kind": record.source_kind,
            "record_role": record.record_role,
            "type": record.type,
            "work_status": record.work_status,
            "attention_disposition": record.attention_disposition,
            # Additive source-backed TASK metadata for safe read consumers.
            # Live PR/reviewer status and execution authority are separate.
            "scope_ready": (
                task_metadata.scope_ready if task_metadata is not None else None
            ),
            "requires_user_confirmation": (
                task_metadata.requires_user_confirmation
                if task_metadata is not None else None
            ),
            "external_wait": (
                task_metadata.external_wait if task_metadata is not None else None
            ),
            "blocked_by": (
                list(task_metadata.blocked_by)
                if task_metadata is not None else None
            ),
            "next_action_tag": (
                task_metadata.next_action_tag if task_metadata is not None else None
            ),
            "metadata_error": record.metadata_error,
        }

    @classmethod
    def _task_read_dict(
        cls, record: repository_projection.IssueRecord,
    ) -> dict[str, Any]:
        """Expose source-declared selection facts for the live TASK facade.

        The underlying projection/cache identity remains unchanged. References
        are locators from validated metadata, not independently resolved
        dependencies, implementation proof, or authorization.
        """
        result = cls._issue_record_dict(record)
        metadata = (
            record.metadata
            if record.source_kind == "MACHINE" and record.is_task
            else None
        )
        result["source_selection"] = (
            {
                "priority": metadata.priority,
                "risk": metadata.risk,
                "work_order_ref": metadata.work_order_ref,
                "implementation_ref": metadata.implementation_ref,
            }
            if metadata is not None
            else None
        )
        return result

    @classmethod
    def _repository_projection_dict(
        cls,
        projection: repository_projection.RepositoryProjection,
        *,
        include_records: bool,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "repository": projection.repository,
            "observed_at": projection.observed_at,
            "source_status": projection.source_status,
            "source_freshness": projection.source_freshness,
            "source_error": projection.source_error,
            "open_issue_count": projection.open_issue_count,
            "machine_task_count": projection.machine_task_count,
            "legacy_hint_count": projection.legacy_hint_count,
            "unclassified_count": projection.unclassified_count,
            "invalid_metadata_count": projection.invalid_metadata_count,
            "untrusted_metadata_count": projection.untrusted_metadata_count,
            "machine_type_counts": dict(projection.machine_type_counts),
            "legacy_hint_type_counts": dict(projection.legacy_hint_type_counts),
            "task_records": [
                cls._issue_record_dict(record)
                for record in projection.task_records
            ],
            "ready_tasks": [
                cls._issue_record_dict(record)
                for record in projection.ready_tasks
            ],
            "implementing_tasks": [
                cls._issue_record_dict(record)
                for record in projection.implementing_tasks
            ],
            "newest_open_issue": (
                cls._issue_record_dict(projection.newest_open_issue)
                if projection.newest_open_issue is not None
                else None
            ),
            "recently_active_issue": (
                cls._issue_record_dict(projection.recently_active_issue)
                if projection.recently_active_issue is not None
                else None
            ),
        }
        if include_records:
            result["records"] = [
                cls._issue_record_dict(record)
                for record in projection.records
            ]
        return result

    def _read_repository_projection(
        self,
        repository: str,
        *,
        observed_at: str,
    ) -> repository_projection.RepositoryProjection:
        try:
            issues = self.reader.list_issues(repository, state="open")
        except DevflowMCPError as exc:
            return repository_projection.build_repository_projection(
                repository,
                [],
                observed_at=observed_at,
                source_status="UNAVAILABLE",
                source_error=str(exc),
            )
        return repository_projection.build_repository_projection(
            repository,
            issues,
            observed_at=observed_at,
        )

    def _read_control_and_projection(
        self, normalized: str,
    ) -> tuple[dict[str, Any], repository_projection.RepositoryProjection,
               list[dict[str, Any]] | None]:
        """Reuse one Open listing when both read purposes address devflow.

        Other repositories still require independent Control and Issue reads.
        A failed Control lookup remains a failure, not a partial empty view.
        The returned rows are request-local, not a persisted cache.
        """
        if normalized == self.devflow_repository:
            issues = self.reader.list_issues(normalized, state="open")
            control = self._resolve_repository_control(normalized, issues)
            projection = repository_projection.build_repository_projection(
                normalized, issues, observed_at=self._observed_at_factory(),
            )
            return control, projection, issues
        control = self.get_repository_control(normalized)
        projection = self._read_repository_projection(
            normalized, observed_at=self._observed_at_factory(),
        )
        return control, projection, None

    def _unresolved_issue_discovery(
        self, projection: repository_projection.RepositoryProjection,
        control_source: list[dict[str, Any]] | None,
    ) -> dict[str, Any]:
        """Compact locators only; never replace the authoritative role counts.

        A directly trusted, unique, schema-valid Control can be distinguished
        without extra API reads. Bot provenance is deliberately not scanned
        here; unresolved bot candidates remain visible. This is not a
        negative assertion about any independent Control attention or work.
        """
        if projection.source_status != "AVAILABLE" or projection.source_freshness != "CURRENT":
            return {
                "status": "SOURCE_UNAVAILABLE",
                "verified_control_issue_numbers": None,
                "role_review_issue_numbers": None,
                "role_review_issue_titles": None,
            }
        unresolved = {
            record.number for record in projection.records
            if record.source_kind in {
                "LEGACY_HINT", "UNCLASSIFIED", "INVALID_METADATA", "UNTRUSTED_METADATA",
            }
        }
        unclassified = {
            record.number for record in projection.records
            if record.source_kind == "UNCLASSIFIED"
        }
        verified: set[int] = set()
        if control_source is not None:
            # Group exact titles once. Even an untrusted same-title collision
            # is left visible for discovery rather than inferred away.
            groups: dict[str, list[dict[str, Any]]] = {}
            number_counts: dict[int, int] = {}
            for issue in control_source:
                number = issue.get("number")
                if type(number) is int:
                    number_counts[number] = number_counts.get(number, 0) + 1
                title = str(issue.get("title") or "").strip()
                if title.startswith("[REPO] "):
                    groups.setdefault(title, []).append(issue)
            for title, candidates in groups.items():
                if len(candidates) != 1:
                    continue
                issue = candidates[0]
                number = issue.get("number")
                if (type(number) is not int or number not in unclassified
                        or number_counts.get(number) != 1
                        or issue.get("state") != "open"
                        or not is_trusted_control_author(issue)):
                    continue
                try:
                    verify_observed_issue_identity(issue, self.devflow_repository, number)
                    target = normalize_repository(title.removeprefix("[REPO] "))
                    if title != f"[REPO] {target.split('/', 1)[1]}":
                        continue
                    resolved = self._resolve_repository_control(target, candidates)
                    recorded = resolved["sections"].get("Repository", "").strip()
                    if not recorded or normalize_repository(recorded) != target:
                        continue
                    if resolved["issue_number"] != number:
                        continue
                except (DevflowMCPError, TypeError, ValueError):
                    continue
                verified.add(number)
        role_review = unresolved - verified
        # Reuse titles already parsed from the same Open listing. A repeated
        # number may represent a changed row during pagination; never select
        # one of those observations as the title of that locator.
        titles: dict[str, str | None] = {}
        for record in projection.records:
            if record.number in role_review:
                key = str(record.number)
                titles[key] = None if key in titles else record.title
        return {
            "status": "AVAILABLE",
            "verified_control_issue_numbers": sorted(verified),
            "role_review_issue_numbers": sorted(role_review),
            "role_review_issue_titles": titles,
        }

    def get_repository_projection(self, repository: str) -> dict[str, Any]:
        normalized = normalize_repository(repository)
        _, projection, _ = self._read_control_and_projection(normalized)
        return self._repository_projection_dict(
            projection,
            include_records=True,
        )

    def _colony_local_read_admitted(
        self, repository: str, control: dict[str, Any],
        projection: repository_projection.RepositoryProjection,
        observed_at: str, complete: bool,
    ) -> bool:
        """One exact source-fenced local TASK read; no execution permission.

        No second task ledger: current original Issue and validated M2 cache
        must share an exact source digest/generation. The Control's manual
        local status may lag a normal Issue lifecycle transition and is not a
        precondition. Its independent cross-repo Next Action stays intact.
        Incomplete/stale source remains non-authoritative (manual fallback).
        """
        if (
            repository != "kinoko34077/colony-ai"
            or control.get("url") != "https://github.com/kinoko34077/devflow/issues/13"
            or control.get("issue_number") != 13
            or not complete
            or projection.machine_task_count != 1
            or len(projection.task_records) != 1
        ):
            return False
        task = projection.task_records[0]
        meta = task.metadata
        if (
            task.number != 3 or task.state != "open"
            or task.html_url != "https://github.com/kinoko34077/colony-ai/issues/3"
            or task.record_role != "TASK" or meta is None or not meta.is_task
            or not isinstance(task.work_status, str) or not task.work_status
        ):
            return False
        # Only the owning Issue + refreshed machine projection determine
        # the local TASK status. Control Active Work is legacy prose: its
        # history or stale state must NOT require a duplicate manual update.
        # The strict source/cache digest below still rejects new Issue
        # transitions until the existing automatic producer catches up.
        # Human/external/reviewer gates remain on the live task_records;
        # this read-only view never grants execution or Claim.
        try:
            source_control = self.reader.get_issue(self.devflow_repository, 13)
            if (
                source_control.get("state") != "open"
                or source_control.get("title") != "[REPO] colony-ai"
                or source_control.get("html_url") != control["url"]
                or not is_trusted_control_author(source_control)
            ):
                return False
            body = source_control.get("body")
            if not isinstance(body, str):
                return False
            actual_sections = parse_sections(body, reject_duplicates=True)
            if (
                actual_sections.get("Repository") != repository
                or actual_sections.get("Active Work") != control["active_work"]
                or actual_sections.get("Next Action") != control["next_action"]
            ):
                return False
            cached = repository_projection_cache.parse_cached_projection(body, repository)
            if cached is None:
                return False
            payload = cached.payload
            if (
                repository_projection_cache.effective_cache_freshness(
                    payload, now=observed_at
                ) != "CURRENT"
                or payload["coverage"]["status"] != "COMPLETE"
                or payload["all_state_tasks"]["status"] != "COMPLETE"
                or payload["all_state_tasks"]["total"] != 1
            ):
                return False
            records = payload["all_state_tasks"]["records"]
            if (
                len(records) != 1
                or records[0].get("url") != task.html_url
                or records[0].get("work_status") != task.work_status
            ):
                return False
            # Cache and GitHub's current original source must be identical,
            # not merely both individually labelled COMPLETE.
            live = self._repository_projection_dict(
                projection, include_records=True
            )
            recomputed = repository_projection_cache.build_cached_projection(
                repository, live, generated_at=observed_at,
                control_trust=payload["control_trust"],
            )
            if recomputed["source"]["digest"] != payload["source"]["digest"]:
                return False
            return True
        except (
            DevflowMCPError,
            repository_projection_cache.RepositoryProjectionCacheError,
            ValueError, TypeError, KeyError, AttributeError,
        ):
            return False

    def get_repository_work_view(self, repository: str) -> dict[str, Any]:
        """Read-only, fail-closed local-work consumer for staged M3 migration.

        Reuses the *live* M1 all-state task records. The compact M2 Control
        cache is intentionally not an all-work source (status/size truncation).
        This consumer never transfers active-work authority or creates supply.
        """

        normalized = normalize_repository(repository)
        control, projection, control_source = self._read_control_and_projection(normalized)
        observed_at = projection.observed_at
        unresolved = (
            projection.legacy_hint_count
            + projection.unclassified_count
            + projection.invalid_metadata_count
            + projection.untrusted_metadata_count
        )
        complete = (
            projection.source_status == "AVAILABLE"
            and projection.source_freshness == "CURRENT"
            and unresolved == 0
            and len(projection.task_records) == projection.machine_task_count
        )
        coverage = (
            "COMPLETE" if complete
            else "UNAVAILABLE" if projection.source_status == "UNAVAILABLE"
            else "INCOMPLETE"
        )
        source_is_current = (
            projection.source_status == "AVAILABLE"
            and projection.source_freshness == "CURRENT"
        )
        admitted_local_read = self._colony_local_read_admitted(
            normalized, control, projection, observed_at, complete,
        )
        # Display/observation may use verified known TASKs without claiming that
        # unclassified/legacy Issues contain no other work. In particular an
        # unavailable source MUST NOT masquerade as an empty task list.
        observed_task_view = {
            "status": (
                "SOURCE_UNAVAILABLE" if not source_is_current
                else "COMPLETE_READ" if complete
                else "OBSERVED_PARTIAL"
            ),
            "known_task_count": projection.machine_task_count if source_is_current else None,
            "unresolved_open_issue_count": unresolved if source_is_current else None,
            "open_issue_count": projection.open_issue_count if source_is_current else None,
            "is_complete_read": complete,
            "can_replace_manual_active_work": admitted_local_read,
            "can_authorize_execution": False,
        }
        # Manual and machine results are deliberately *displayed together*.
        # Cross-check exact local Issue URLs only: historical/parent links in
        # manual prose are NOT claims that they are TASKs. Link overlap alone
        # cannot establish equivalence or release a runtime/authority gate.
        machine_task_urls = [
            record.html_url for record in projection.task_records
            if isinstance(record.html_url, str)
        ] if source_is_current else None
        # This is a reference-level triage, NOT a work-state comparator.
        # The old Control often contains both full GitHub Issue URLs and
        # repo#number shorthand. Restrict each to the exact target repository,
        # and avoid accepting /issues/1typo or a path-extension as Issue #1.
        url_pattern = re.compile(
            r"(?<![A-Za-z0-9_/-])"
            + re.escape(f"https://github.com/{normalized}/issues/")
            + r"([1-9][0-9]*)(?![A-Za-z0-9_/-])",
            re.IGNORECASE,
        )
        owner, repo_name = normalized.split("/", 1)
        qualified_pattern = re.compile(
            r"(?<![A-Za-z0-9_/-])"
            + r"(?:"
            + re.escape(owner + "/")
            + r")?"
            + re.escape(repo_name)
            + r"#([1-9][0-9]*)(?![A-Za-z0-9_/-])",
            re.IGNORECASE,
        )
        manual_links = sorted({
            f"https://github.com/{normalized}/issues/{int(match)}"
            for match in url_pattern.findall(control["active_work"])
        })
        manual_qualified_links = sorted({
            f"https://github.com/{normalized}/issues/{int(match)}"
            for match in qualified_pattern.findall(control["active_work"])
        })
        referenced_links = sorted(set(manual_links) | set(manual_qualified_links))
        machine_link_set = set(machine_task_urls or ())
        matched_refs = (
            sorted(set(referenced_links) & machine_link_set)
            if source_is_current else None
        )
        manual_only_refs = (
            sorted(set(referenced_links) - machine_link_set)
            if source_is_current else None
        )
        machine_only_refs = (
            sorted(machine_link_set - set(referenced_links))
            if source_is_current else None
        )
        parallel_read = {
            "phase": "DUAL_READ_OBSERVATION",
            "manual": {
                "active_work": control["active_work"],
                "next_action": control["next_action"],
                "authority": ("MACHINE_LOCAL_TASK_READ_WITH_MANUAL_FALLBACK" if admitted_local_read
                              else "MANUAL_CONTROL_UNTIL_COHORT_ADMISSION"),
            },
            "machine": {
                "status": observed_task_view["status"],
                "tasks": [
                    {
                        "url": record.html_url,
                        "work_status": record.work_status,
                        "record_role": record.record_role,
                    }
                    for record in projection.task_records
                ] if source_is_current else None,
                "unresolved_open_issue_count": (
                    unresolved if source_is_current else None
                ),
            },
            "link_crosscheck": {
                "basis": "EXPLICIT_SAME_REPOSITORY_ISSUE_REFERENCES_NOT_SEMANTIC_PARITY",
                "manual_linked_local_issues": manual_links,
                "manual_qualified_local_issue_refs": manual_qualified_links,
                "manual_candidate_local_issue_refs": referenced_links,
                "linked_known_machine_tasks": matched_refs,
                # These are *references*, not proven missing or extra TASKs.
                # Historical and parent Issues can appear in the manual side;
                # machine-only TASKs may simply lack manual summaries.
                "manual_refs_not_known_machine_tasks": manual_only_refs,
                "known_machine_tasks_not_manually_referenced": machine_only_refs,
                "semantic_equivalence_proven": False,
            },
            "can_replace_manual_active_work": admitted_local_read,
            "can_authorize_execution": False,
        }
        return {
            "repository": normalized,
            "control_ref": control["url"],
            "observed_at": observed_at,
            "source_status": projection.source_status,
            "source_freshness": projection.source_freshness,
            "source_error": projection.source_error,
            "coverage_status": coverage,
            "observed_task_view": observed_task_view,
            # Discovery locators only. The legacy inventory counts and all
            # authority decisions above remain independent of this partition.
            "unresolved_issue_discovery": self._unresolved_issue_discovery(
                projection, control_source,
            ),
            # P2 scoped read precedence: an admitted read-only consumer can
            # use the live, verified records for their EXACT Issue refs even
            # when other open Issues remain unclassified. This is NOT a
            # complete work-inventory or local-work authority switch.
            # task_records is the sole record payload; do not copy the data.
            "scoped_known_task_read": {
                "precedence": (
                    "LIVE_SOURCE_FOR_EXACT_KNOWN_TASKS"
                    if source_is_current and projection.task_records
                    else "NO_VERIFIED_TASK_SCOPE"
                    if source_is_current
                    else "SOURCE_UNAVAILABLE"
                ),
                "record_field": "task_records",
                "scope": "VERIFIED_KNOWN_TASK_REFERENCES_ONLY",
                "covers_all_local_work": complete,
                "unresolved_open_issue_count": (
                    unresolved if source_is_current else None
                ),
                "can_replace_manual_active_work": False,
                "can_authorize_execution": False,
            },
            "parallel_read": parallel_read,
            "machine_task_count": projection.machine_task_count,
            "legacy_hint_count": projection.legacy_hint_count,
            "unclassified_count": projection.unclassified_count,
            "invalid_metadata_count": projection.invalid_metadata_count,
            "untrusted_metadata_count": projection.untrusted_metadata_count,
            "task_records": [
                self._task_read_dict(record)
                for record in projection.task_records
            ],
            "view_mode": (
                "MACHINE_LOCAL_TASK_READ_AUTHORITY" if admitted_local_read
                else "MACHINE_COMPLETE_SHADOW" if complete
                else "MANUAL_CONTROL_FALLBACK"
            ),
            "manual_control": {
                "active_work": control["active_work"],
                "next_action": control["next_action"],
                "canonical_entry_points": control["canonical_entry_points"],
            },
            # This is an operator/read API, NOT the authority-cutover decision.
            # An empty but complete repository cannot prove a live task cycle.
            "can_replace_manual_active_work": admitted_local_read,
        }

    def get_scoped_task_read(
        self, repository: str, issue_number: int,
    ) -> dict[str, Any]:
        """P2a direct source-owned TASK read: no owning-repo work-list scan.

        Verification is limited to this exact Issue. It never proves that
        other work is absent, changes the legacy Control authority, or grants
        execution/Claim/Human/security permissions.
        """
        if type(issue_number) is not int or issue_number < 1:
            raise DevflowMCPError(
                "Issue number must be a positive integer.",
                reason_code="INVALID_ISSUE_NUMBER",
            )
        normalized = normalize_repository(repository)
        control = self.get_repository_control(normalized)
        result: dict[str, Any] = {
            "repository": normalized,
            "issue_number": issue_number,
            "issue_ref": f"{normalized}#{issue_number}",
            "control_ref": control["url"],
            "observed_at": self._observed_at_factory(),
            "source": "DIRECT_GITHUB_ISSUE_GET",
            "source_status": "UNKNOWN",
            "source_freshness": "UNKNOWN",
            "status": "SOURCE_UNAVAILABLE",
            "reason_code": "SOURCE_READ_UNAVAILABLE",
            "task_record": None,
            "coverage_status": "NOT_EVALUATED_FOR_OTHER_ISSUES",
            "unresolved_open_issue_count": None,
            "is_full_work_inventory": False,
            "manual_control": {
                "active_work": control["active_work"],
                "next_action": control["next_action"],
                "canonical_entry_points": control["canonical_entry_points"],
            },
            "can_replace_manual_active_work": False,
            "can_authorize_execution": False,
            "is_authoritative_assignment": False,
        }
        try:
            issue = self.reader.get_issue(normalized, issue_number)
            verify_observed_issue_identity(issue, normalized, issue_number)
            record = repository_projection.classify_issue(issue)
        except DevflowMCPError as exc:
            if exc.reason_code == "PULL_REQUEST_NOT_TASK":
                # Both the real GitHubReader and alternative readers reach
                # this result only after exact repository/Issue identity proof.
                result.update(
                    source_status="AVAILABLE", source_freshness="CURRENT",
                    status="NOT_A_VERIFIED_OPEN_TASK", reason_code="PULL_REQUEST_NOT_TASK",
                )
            # A missing/failed/identity-mismatched exact read cannot be
            # substituted by a cached list, title guess or Control link.
            return result
        except repository_projection.ProjectionContractError:
            result.update(
                source_status="UNKNOWN", source_freshness="UNKNOWN",
                status="SOURCE_UNAVAILABLE", reason_code="ISSUE_SOURCE_INVALID",
            )
            return result
        result.update(source_status="AVAILABLE", source_freshness="CURRENT")
        if record.state != "open":
            result.update(
                status="NOT_A_VERIFIED_OPEN_TASK", reason_code="ISSUE_NOT_OPEN",
            )
        elif record.source_kind != "MACHINE" or not record.is_task:
            result.update(
                status="NOT_A_VERIFIED_OPEN_TASK",
                reason_code=(
                    "UNTRUSTED_OR_INVALID_METADATA"
                    if record.source_kind in ("UNTRUSTED_METADATA", "INVALID_METADATA")
                    else "ISSUE_NOT_CLASSIFIED_AS_TASK"
                ),
            )
        else:
            result.update(
                status="VERIFIED_SCOPED_TASK", reason_code=None,
                task_record=self._task_read_dict(record),
            )
        return result

    def get_agent_inbox(
        self, repository: str, recipient: str = "claude-code",
        *, limit: int = agent_inbox.MAX_INBOX_TASKS, offset: int = 0,
        work_status: str | None = None,
    ) -> dict[str, Any]:
        """Read-only TASK + KAEP per-issue observation for a single managed repo.

        Reuses exactly the existing M3 all-status work-view classifier.
        No extra Issue role classification, Project read, task assignment,
        provider launch or execution authority. Partial/unknown remain visible.
        """
        # Reject bad recipient, pagination and filter options before performing
        # any live GitHub Control or Issue GET (including private repositories).
        agent_inbox.validate_inbox_options(recipient, limit, offset, work_status)
        view = self.get_repository_work_view(repository)
        return self._agent_inbox_from_work_view(
            view, recipient=recipient, limit=limit, offset=offset,
            work_status=work_status,
        )

    def _read_mailbox_comments(
        self, repository: str, number: int, extra: list[int],
    ) -> list[dict[str, Any]]:
        """One Issue read charged to this call's shared over-500 allowance."""
        bound = agent_inbox.MAX_ISSUE_COMMENTS + extra[0]
        rows = self.reader.list_issue_comments(
            repository, number, max_comments=bound)
        extra[0] -= max(0, min(len(rows), bound) - agent_inbox.MAX_ISSUE_COMMENTS)
        if len(rows) > bound:
            # Truncated history is never parsed as a complete mailbox.
            raise DevflowMCPError(
                "Issue comment bound exceeded.",
                reason_code="ISSUE_COMMENTS_LIMIT")
        return rows

    def _agent_inbox_from_work_view(
        self, view: dict[str, Any], *, recipient: str,
        limit: int, offset: int, work_status: str | None,
        observed_comments: dict[tuple[str, int], list[dict[str, Any]] | DevflowMCPError | None] | None = None,
        extra: list[int] | None = None,
    ) -> dict[str, Any]:
        """Reuse the live work view and, when supplied, this call's comment reads."""
        selected = agent_inbox.select_task_records(
            view, recipient=recipient, limit=limit,
            offset=offset, work_status=work_status)
        comments_by_issue: dict[int, list[dict[str, Any]]] = {}
        errors_by_issue: dict[int, str] = {}
        if extra is None:
            extra = [agent_inbox.MAX_CALL_EXTRA_COMMENTS]
        if (selected["source_status"] == "AVAILABLE"
                and selected["source_freshness"] == "CURRENT"):
            for record in selected["selected"]:
                number = record["issue_number"]
                try:
                    key = (selected["repository"], number)
                    observed = observed_comments.get(key) if observed_comments is not None else None
                    if isinstance(observed, DevflowMCPError):
                        raise observed
                    if observed is not None:
                        comments_by_issue[number] = observed
                    else:
                        comments_by_issue[number] = self._read_mailbox_comments(
                            selected["repository"], number, extra)
                except DevflowMCPError as exc:
                    errors_by_issue[number] = (
                        exc.reason_code
                        if exc.reason_code == "ISSUE_COMMENTS_LIMIT"
                        else "GITHUB_COMMENT_READ_FAILED")
        return agent_inbox.build_agent_inbox(
            view, recipient=recipient, comments_by_issue=comments_by_issue,
            errors_by_issue=errors_by_issue, limit=limit, offset=offset,
            work_status=work_status)

    def _workspace_recent_kaep(
        self, repository: str, recipient: str,
        *, observed_comments: dict[tuple[str, int], list[dict[str, Any]] | DevflowMCPError | None] | None = None,
        extra: list[int] | None = None,
    ) -> dict[str, Any]:
        """One selected-repository B6 union of untrusted index + fresh hints.

        The existing pinned public index GET never receives a GitHub token.
        Existing B6 strict original-source validation remains authoritative.
        If that index is absent, preserve the existing live-only route but
        report partial/unknown coverage instead of silently dropping requests.
        """
        if extra is None:
            extra = [agent_inbox.MAX_CALL_EXTRA_COMMENTS]

        def original_comments(repo: str, number: int) -> str:
            key = (repo, number)
            try:
                rows = self._read_mailbox_comments(repo, number, extra)
            except DevflowMCPError as exc:
                # A known rate limit is already an observation of this exact
                # shared read. Do not immediately repeat it through Inbox.
                # Other transient failures retain the existing recovery path.
                if (observed_comments is not None and key in observed_comments
                        and exc.reason_code in {"GITHUB_HTTP_403_RATE_LIMIT", "GITHUB_HTTP_429",
                                                "ISSUE_COMMENTS_LIMIT"}):
                    observed_comments[key] = exc
                # B6 isolates original-source failure through InvalidMessage;
                # do not discard unrelated verified recipient requests.
                raise kaep_live_delta_view.InvalidMessage(
                    "SOURCE_READ_UNAVAILABLE"
                ) from exc
            if observed_comments is not None and key in observed_comments:
                # Retain only selected Inbox mailboxes, not all B6 originals.
                # Each consumer still validates the successful raw rows.
                observed_comments[key] = rows
            # The shared parser bounds this text in UTF-8 bytes and reads only
            # these fields. Do not spend that bound on \u escapes (which double
            # Japanese text) or on unused GitHub comment metadata.
            slim = []
            for row in rows:
                item = {name: row[name] for name in ("id", "body", "user") if name in row}
                # Ordinary discussion is never decoded; keep only its identity.
                if (type(item.get("body")) is str
                        and not agent_inbox.has_kaep_marker(item["body"])):
                    item["body"] = ""
                user = item.get("user")
                if type(user) is dict:
                    item["user"] = {
                        name: user[name] for name in ("id", "login") if name in user
                    }
                slim.append(item)
            pages = [
                slim[i:i + 100] for i in range(0, len(slim), 100)
            ] or [[]]
            text = json.dumps(pages, ensure_ascii=False, separators=(",", ":"))
            try:
                text.encode("utf-8")
            except UnicodeEncodeError as exc:
                # A lone surrogate is an invalid source, isolated like any other.
                raise kaep_live_delta_view.InvalidMessage(
                    "SOURCE_READ_UNAVAILABLE"
                ) from exc
            return text

        def original_issue(repo: str, number: int) -> dict[str, Any]:
            try:
                return self.reader.get_issue(repo, number)
            except DevflowMCPError as exc:
                raise kaep_live_delta_view.InvalidMessage(
                    "PULL_REQUEST_NOT_TASK"
                    if exc.reason_code == "PULL_REQUEST_NOT_TASK"
                    else "SOURCE_READ_UNAVAILABLE"
                ) from exc

        def recent_reader(repo: str, since: str | None = None) -> list[dict[str, Any]]:
            try:
                return self.reader.list_recent_repository_comments(repo)
            except DevflowMCPError as exc:
                raise kaep_live_delta_view.InvalidMessage(
                    "LIVE_GITHUB_READ_FAILED"
                ) from exc

        union = kaep_live_union_cli.read_union(
            kaep_live_union_cli.fetch_optional_index(), recipient=recipient,
            optional_index=True, scoped_repository=repository,
            recent_read=recent_reader, issue_read=original_issue,
            comments_read=original_comments,
        )
        rows = union["live_rows"]
        index_stale = union["snapshot_stale"]
        return {
            "status": (
                "PARTIAL_UNKNOWN"
                if index_stale
                else union["status"]
            ),
            "rows": rows,
            "source_coverage": (union["source_coverage"] if union["index_status"] == "AVAILABLE"
                                else "RECENT_COMMENT_WINDOW_NOT_COMPLETE"),
            "observation_basis": ("PUBLIC_INDEX_AND_LIVE_ORIGINAL_UNION"
                                  if union["index_status"] == "AVAILABLE"
                                  else "GITHUB_REPOSITORY_ISSUE_COMMENTS_UPDATED_DESC"),
            "searched_candidates": union["source_issue_count"],
            "source_candidate_total_count": union["source_candidate_total_count"],
            "source_candidates_not_checked": union["source_candidates_not_checked"],
            "validated_source_issues": sum(
                item["source_observation"] != "SOURCE_VALIDATION_UNKNOWN"
                for item in union["source_candidates"]
            ),
            "errors": union["source_errors"],
            "warnings": list(union["warnings"]) + (
                [{"repository": repository, "reason_code": "PUBLIC_INDEX_STALE"}]
                if index_stale else []
            ),
            "index_status": union["index_status"],
            "index_snapshot_stale": index_stale,
            "index_snapshot_age_seconds": union["snapshot_age_seconds"],
            "indexed_source_issues": (union["indexed_issue_count"]
                                      if union["index_status"] == "AVAILABLE" else None),
        }

    def _workspace_published_supply(
        self, view: dict[str, Any],
    ) -> dict[str, Any]:
        """Observe accepted Control candidate publication without granting pickup."""
        try:
            repository = view["repository"]
            control_ref = view["control_ref"]
            number = int(control_ref.rsplit("/", 1)[1])
            control_issue = self.reader.get_issue(self.devflow_repository, number)
            verify_observed_issue_identity(
                control_issue, self.devflow_repository, number,
            )
            if (control_issue.get("html_url") != control_ref
                    or str(control_issue.get("title") or "").strip()
                       != f"[REPO] {repository.split('/', 1)[1]}"
                    or not self._is_accepted_control(control_issue, repository)):
                raise DevflowMCPError("Current Control identity is not trusted.")
            observed = maintenance_supply.observe_published_admissions(
                str(control_issue.get("body") or ""),
                repository=repository,
                control_ref=f"{self.devflow_repository}#{number}",
            )
        except (DevflowMCPError, maintenance_supply.MaintenanceSupplyError,
                TypeError, KeyError, ValueError):
            return {
                "status": "SOURCE_UNKNOWN", "entries": None,
                "reason_code": "PUBLISHED_CANDIDATE_SOURCE_UNAVAILABLE",
                "claimability": "NOT_EVALUATED",
                "can_authorize_execution": False,
            }
        if observed is None:
            return {
                "status": "NOT_PUBLISHED", "entries": None,
                "claimability": "NOT_EVALUATED",
                "can_authorize_execution": False,
            }
        task_source_current = (
            view["source_status"] == "AVAILABLE"
            and view["source_freshness"] == "CURRENT"
        )
        tasks_by_ref = (
            {task["url"]: task for task in view["task_records"]}
            if task_source_current else {}
        )

        def source_alignment(row: dict[str, Any]) -> tuple[str, bool]:
            # An exact enrolled original Issue can be independently readable
            # even when the unrelated repository-wide open-Issue LIST failed.
            # The published candidate's original SHA check is a P2a-sized
            # observation, not proof of the unavailable full-work inventory.
            current_task = tasks_by_ref.get(row["entry_ref"])
            if current_task is None:
                # An accepted published TASK can predate V1 role metadata:
                # the open-Issue classifier then correctly omits it. Verify
                # the *exact enrolled original* rather than hiding a real
                # publication behind an empty known_tasks list. This is only
                # SHA-bound source observation, NOT new task classification,
                # admission, Claim or execution permission.
                if len(observed) > MAX_PUBLISHED_CANDIDATE_SOURCE_READS:
                    return (
                        "TASK_NOT_OBSERVED" if task_source_current
                        else "TASK_SOURCE_UNAVAILABLE"
                    ), False
                try:
                    issue_number = int(row["task"].rsplit("#", 1)[1])
                    original = self.reader.get_issue(repository, issue_number)
                    verify_observed_issue_identity(
                        original, repository, issue_number,
                    )
                except (DevflowMCPError, ValueError, TypeError, KeyError):
                    return "TASK_SOURCE_UNAVAILABLE", False
                if (
                    not is_trusted_control_author(original)
                    or original.get("html_url") != row["entry_ref"]
                ):
                    return "TASK_SOURCE_UNTRUSTED", False
                if original.get("state") != "open":
                    return "TASK_SOURCE_NOT_OPEN", False
                body = original.get("body")
                if not isinstance(body, str):
                    return "TASK_SOURCE_UNAVAILABLE", False
                if (
                    maintenance_sync_check.canonical_body_sha256(body)
                    != row["task_body_sha256"]
                ):
                    return "TASK_SOURCE_HASH_MISMATCH", False
                return "PUBLISHED_BODY_MATCH_NOT_CLASSIFIED", True
            if (
                current_task["work_status"] != row["task_work_status"]
                or current_task["scope_ready"] != row["scope_ready"]
                or current_task["requires_user_confirmation"]
                   != row["requires_user_confirmation"]
            ):
                return "TASK_METADATA_DIVERGED", False
            # The Work View does not carry the original Issue body hash.
            # Matching a few fields is not admission or a fresh source proof.
            return "TASK_METADATA_MATCH_ONLY", False

        entries = []
        for row in observed:
            alignment, body_verified = source_alignment(row)
            entries.append({
                "source_kind": "CONTROL_PUBLISHED_CANDIDATE",
                "source_ref": control_ref,
                "task_ref": row["task"],
                "entry_ref": row["entry_ref"],
                "roles": [
                    role["role"] for role in row["roles"]
                ],
                "publication_state": "PUBLISHED_SNAPSHOT_ONLY",
                "task_source_alignment": alignment,
                "task_body_sha_verified": body_verified,
                "claimability": "NOT_EVALUATED",
            })
        return {
            "status": (
                "PUBLISHED_SNAPSHOT_ONLY" if entries
                else "NO_PUBLISHED_CANDIDATES"
            ),
            "entries": entries,
            "source_ref": control_ref,
            "claimability": "NOT_EVALUATED",
            "can_authorize_execution": False,
        }

    def _workspace_coordinator_claims(
        self, view: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Project only validated Issue #3 claims; this is never a Claim check."""
        source_ref = (
            f"https://github.com/{COORDINATOR_STATE_REPOSITORY}/issues/"
            f"{COORDINATOR_STATE_ISSUE}"
        )
        not_integrated = {
            "status": "NOT_INTEGRATED", "entries": None,
            "source_ref": source_ref,
            "can_authorize_execution": False,
        }
        loader = self._coordinator_state_loader
        if loader is None:
            return dict(not_integrated), dict(not_integrated)

        try:
            from execution_coordinator.model import Claim, CoordinatorState, ExecutionState
            from execution_coordinator.query import StateReadResult
        except Exception:
            unknown = {
                "status": "UNKNOWN", "entries": None,
                "source_ref": source_ref,
                "reason_code": "COORDINATOR_SOURCE_UNAVAILABLE",
                "diagnostic_stage": "VALIDATED_READER_IMPORT",
                "can_authorize_execution": False,
            }
            return dict(unknown), dict(unknown)

        try:
            result = loader()
        except Exception:
            unknown = {
                "status": "UNKNOWN", "entries": None,
                "source_ref": source_ref,
                "reason_code": "COORDINATOR_SOURCE_UNAVAILABLE",
                "diagnostic_stage": "COORDINATOR_STATE_READ",
                "can_authorize_execution": False,
            }
            return dict(unknown), dict(unknown)

        if (
            not isinstance(result, StateReadResult)
            or not isinstance(result.state, CoordinatorState)
            or not isinstance(result.state.claims, dict)
            or not isinstance(result.source_updated_at, str)
            or not result.source_updated_at.strip()
        ):
            unknown = {
                "status": "UNKNOWN", "entries": None,
                "source_ref": source_ref,
                "reason_code": "COORDINATOR_SNAPSHOT_INVALID",
                "can_authorize_execution": False,
            }
            return dict(unknown), dict(unknown)

        observed_at = self._observed_at_factory()
        try:
            observed_time = datetime.fromisoformat(
                str(observed_at).replace("Z", "+00:00")
            )
            source_updated_time = datetime.fromisoformat(
                result.source_updated_at.replace("Z", "+00:00")
            )
            if (
                observed_time.tzinfo is None
                or observed_time.utcoffset() is None
                or source_updated_time.tzinfo is None
                or source_updated_time.utcoffset() is None
                or source_updated_time > observed_time
            ):
                raise ValueError("Coordinator timestamp is missing or inconsistent.")
        except (TypeError, ValueError, OverflowError):
            unknown = {
                "status": "UNKNOWN", "entries": None,
                "source_ref": source_ref,
                "reason_code": "COORDINATOR_SNAPSHOT_INVALID",
                "can_authorize_execution": False,
            }
            return dict(unknown), dict(unknown)

        live_claims: list[dict[str, Any]] = []
        waiting_or_expired: list[dict[str, Any]] = []
        target_repository = normalize_repository(view["repository"])
        try:
            for claim_key, claim in sorted(result.state.claims.items()):
                if (
                    not isinstance(claim, Claim)
                    or claim_key != claim.claim_id
                    or not isinstance(claim.task, str)
                    or _COORDINATOR_TASK_REF.fullmatch(claim.task) is None
                    or not isinstance(claim.lease_until, datetime)
                    or claim.lease_until.tzinfo is None
                    or claim.lease_until.utcoffset() is None
                ):
                    raise ValueError("Coordinator claim record is invalid.")
                task_repository = claim.task.rsplit("#", 1)[0]
                if task_repository.casefold() != target_repository.casefold():
                    continue
                lease_expired = claim.lease_until <= observed_time
                row = {
                    "source_kind": "COORDINATOR_CLAIM",
                    "source_ref": source_ref,
                    "task_ref": claim.task,
                    "claim_id": claim.claim_id,
                    "generation": claim.generation,
                    "role": claim.role.value,
                    "worker_id": claim.worker_id,
                    "observed_state": claim.state.value,
                    "wait_reason": (
                        claim.wait_reason.value if claim.wait_reason is not None else None
                    ),
                    "lease_until": claim.lease_until.astimezone(timezone.utc)
                    .isoformat().replace("+00:00", "Z"),
                    "lease_status": "EXPIRED" if lease_expired else "LIVE",
                    "claimability": "NOT_EVALUATED",
                    "recovery_eligibility": "NOT_EVALUATED",
                    "can_authorize_execution": False,
                }
                if claim.state is ExecutionState.WAITING or lease_expired:
                    waiting_or_expired.append(row)
                else:
                    live_claims.append(row)
        except (AttributeError, TypeError, ValueError):
            unknown = {
                "status": "UNKNOWN", "entries": None,
                "source_ref": source_ref,
                "reason_code": "COORDINATOR_SNAPSHOT_INVALID",
                "can_authorize_execution": False,
            }
            return dict(unknown), dict(unknown)

        common = {
            "freshness": "CURRENT",
            "repository_scope": target_repository,
            "worker_scope": "ALL_COORDINATOR_WORKERS_FOR_REQUESTED_REPOSITORY",
            "source_ref": source_ref,
            "source_updated_at": result.source_updated_at,
            "observed_at": observed_at,
            "can_authorize_execution": False,
        }
        ongoing = {
            **common,
            "status": "AVAILABLE",
            "observation_scope": "UNEXPIRED_CLAIMED_OR_RUNNING",
            "entries": live_claims,
        }
        waiting = {
            **common,
            "status": "PARTIAL",
            "entries": waiting_or_expired,
            "observation_scope": "WAITING_OR_EXPIRED_CLAIMS_ONLY",
            "recovery_candidates_status": "NOT_INTEGRATED",
            "has_unknown_work": True,
        }
        return ongoing, waiting

    def get_agent_workspace(
        self, repository: str, recipient: str = "codex",
        *, limit: int = agent_inbox.MAX_INBOX_TASKS, offset: int = 0,
        work_status: str | None = None,
        include_recent_kaep: bool = False,
        include_published_supply: bool = False,
    ) -> dict[str, Any]:
        """Opt-in observation over existing Work View and bounded KAEP Inbox.

        It deliberately does not claim that machine TASKs are claimable,
        or that TASK-only KAEP discovery covers non-TASK original messages.
        Validated coordinator Claims are projected into ongoing/waiting sections.
        Current Offers and recovery candidates remain unintegrated; this view
        does not establish claimability or grant execution authority.
        """
        agent_inbox.validate_inbox_options(recipient, limit, offset, work_status)
        if type(include_recent_kaep) is not bool:
            raise ValueError("INVALID_RECENT_DISCOVERY_OPTION")
        if type(include_published_supply) is not bool:
            raise ValueError("INVALID_SUPPLY_OBSERVATION_OPTION")
        view = self.get_repository_work_view(repository)
        # B6 reads the exact original Issue before its mailbox. Observe it
        # first so Inbox can reuse those same bounded comment rows, not an
        # older mailbox snapshot read before recent discovery. This dictionary
        # lives only for this call, and no consumer trusts another's verdict.
        observed_comments: dict[tuple[str, int], list[dict[str, Any]] | DevflowMCPError | None] | None = None
        recent: dict[str, Any] | None = None
        recent_discovery: dict[str, Any] | None = None
        # B6 originals and Inbox mailboxes share one over-500 read allowance.
        extra = [agent_inbox.MAX_CALL_EXTRA_COMMENTS]
        if include_recent_kaep:
            selected = agent_inbox.select_task_records(
                view, recipient=recipient, limit=limit, offset=offset,
                work_status=work_status,
            )
            # Same existing selection rule and maximum as Inbox. Do not
            # retain non-selected B6 originals (up to 40 large mailboxes).
            observed_comments = {
                (selected["repository"], record["issue_number"]): None
                for record in selected["selected"]
            }
            recent_discovery = {
                "status": "SOURCE_UNAVAILABLE",
                "reason_code": "RECENT_DISCOVERY_UNAVAILABLE",
                "source_coverage": "UNKNOWN",
                "complete_source_universe": False,
            }
            try:
                recent = self._workspace_recent_kaep(
                    view["repository"], recipient,
                    observed_comments=observed_comments, extra=extra,
                )
            except (DevflowMCPError, kaep_live_delta_view.InvalidMessage,
                    TypeError, ValueError, KeyError):
                # Independent TASK mailboxes remain readable even if B6 fails.
                pass
        inbox = self._agent_inbox_from_work_view(
            view, recipient=recipient, limit=limit, offset=offset,
            work_status=work_status, observed_comments=observed_comments,
            extra=extra,
        )
        current = (
            view["source_status"] == "AVAILABLE"
            and view["source_freshness"] == "CURRENT"
        )
        messages = [
            {
                "source_kind": "KAEP_REQUEST",
                "source_ref": request["source_url"],
                "subject_ref": issue["url"],
                "recipient": recipient,
                "source_message_id": request["source_message_id"],
                "observed_state": request["status"],
                "expected_head": request["expected_head"],
            }
            for issue in inbox["issues"]
            for request in (issue["requests"] or [])
        ] if current else None
        # Distinguish actual unreadable selected TASK Issue mailboxes from
        # nonfatal diagnostics such as UNTRUSTED_MARKER_COMMENT. A successfully
        # read mailbox may be verified empty even when an outsider was ignored.
        task_cohort_failed = current and any(
            item["source_state"] != "AVAILABLE" for item in inbox["issues"]
        )
        # B6 success cannot certify missing TASK roots.
        task_cohort_status = (
            "SOURCE_UNAVAILABLE" if not current
            else "PARTIAL" if task_cohort_failed else "BOUNDED_OBSERVED"
        )
        if task_cohort_failed and not messages:
            # Verified empty [] + failed peer mailbox is unknown; preserve
            # warnings but do not confuse them with source-coverage failures.
            messages = None
        if recent is not None:
            try:
                recent_discovery = {
                    "status": recent["status"],
                    "source_coverage": recent["source_coverage"],
                    "observation_basis": recent["observation_basis"],
                    "source_candidates": recent["searched_candidates"],
                    "source_candidate_total_count": recent.get("source_candidate_total_count"),
                    "source_candidates_not_checked": recent.get("source_candidates_not_checked"),
                    "index_status": recent.get("index_status", "NOT_USED"),
                    "index_snapshot_stale": recent.get("index_snapshot_stale"),
                    "index_snapshot_age_seconds": recent.get("index_snapshot_age_seconds"),
                    "indexed_source_issues": recent.get("indexed_source_issues"),
                    "validated_source_issues": recent["validated_source_issues"],
                    "errors": recent["errors"],
                    "warnings": recent["warnings"],
                    "complete_source_universe": False,
                }
                # The approved #789 source is a discovery *locator* Index,
                # never a second REQUEST/Task queue. Strict B6 still verifies
                # these comments and preserves candidate diagnostics, but
                # they must not appear as an actionable PENDING_REPLY message.
                successor_index_url = (
                    "https://github.com/"
                    f"{kaep_route_notice.DISCOVERY_REPOSITORY}/issues/"
                    f"{kaep_route_notice.APPROVED_SUCCESSOR_ISSUE}"
                )
                recent_discovery["non_actionable_index_notice_rows"] = sum(
                    row["issue_url"] == successor_index_url
                    for row in recent["rows"]
                )
                extra_rows = [
                    {
                        "source_kind": "KAEP_REQUEST",
                        "source_ref": row["source_url"],
                        "subject_ref": row["issue_url"],
                        "recipient": row["recipient"],
                        "source_message_id": row["message_id"],
                        "observed_state": row["reply_observation"],
                        "source_validation": row["source_validation"],
                        "source_issue_state": row["issue_state"],
                        "expected_head": row.get("expected_head"),
                        "head_freshness": "NOT_REVALIDATED",
                        "issue_role": row.get("issue_role"),
                        "discovery_basis": (
                            row.get("source_origin") or "B6_RECENT_COMMENT_ORIGINAL"
                        ),
                    }
                    for row in recent["rows"]
                    if row["issue_url"] != successor_index_url
                ]
                known = {
                    (item["source_ref"], item["source_message_id"]): item
                    for item in (messages or [])
                }
                if messages is None and extra_rows:
                    messages = []
                for row in extra_rows:
                    key = (row["source_ref"], row["source_message_id"])
                    if key not in known:
                        messages.append(row)
                        known[key] = row
                    else:
                        # Retain the original Issue state independently of
                        # the TASK Inbox reply/status observation. The B6
                        # Issue GET can observe a later close than the list.
                        known[key]["source_issue_state"] = row["source_issue_state"]
            except (DevflowMCPError, kaep_live_delta_view.InvalidMessage,
                    TypeError, ValueError, KeyError):
                # Source errors are local to B6. Never erase valid TASK roots,
                # echo arbitrary error text or claim missing work is empty.
                recent_discovery = {
                    "status": "SOURCE_UNAVAILABLE",
                    "reason_code": "RECENT_DISCOVERY_UNAVAILABLE",
                    "source_coverage": "UNKNOWN",
                    "complete_source_universe": False,
                }
        known_tasks = [
            {
                "source_kind": "MACHINE_TASK",
                "source_ref": task["url"],
                "observed_state": task["work_status"],
                "record_role": task["record_role"],
                # Directly references the same already-verified Work View
                # source record; no second parser, store or trust authority.
                "source_gates": {
                    "scope_ready": task["scope_ready"],
                    "requires_user_confirmation": task["requires_user_confirmation"],
                    "external_wait": task["external_wait"],
                    "blocked_by": task["blocked_by"],
                    "next_action_tag": task["next_action_tag"],
                },
                # Same live source facts; not a separate resolver or rank.
                "source_selection": task["source_selection"],
                "claimability": "NOT_EVALUATED",
            }
            for task in view["task_records"]
        ] if current else None
        ongoing, waiting_recovery = self._workspace_coordinator_claims(view)
        not_integrated = {
            "status": "NOT_INTEGRATED", "entries": None,
            "can_authorize_execution": False,
        }
        result = {
            "schema_version": "devflow.agent-workspace.read.v0.1",
            "repository": view["repository"],
            "recipient": recipient,
            "observed_at": view["observed_at"],
            "source_status": view["source_status"],
            "source_freshness": view["source_freshness"],
            "source_error": view["source_error"],
            "coverage_status": view["coverage_status"],
            "coverage_status_scope": "WORK_VIEW",
            "has_unknown_work": True,  # B5/non-TASK source universe unproven
            "sections": {
                "ongoing": ongoing,
                "messages": {
                    "status": (
                        "SOURCE_UNAVAILABLE" if not current
                        else "TASK_SOURCE_COHORT_PARTIAL" if task_cohort_failed
                        else "TASK_SOURCE_COHORT_ONLY"
                    ),
                    "task_cohort_status": task_cohort_status,
                    "entries": messages,
                    "errors": inbox["errors"],
                    "offset": offset,
                    "next_offset": inbox["next_offset"],
                    "has_unknown_work": True,
                    "task_inbox_has_unknown_work": inbox["has_unknown_work"],
                },
                "known_tasks": {
                    "status": view["observed_task_view"]["status"],
                    "entries": known_tasks,
                    "unresolved_open_issue_count": (
                        view["observed_task_view"]["unresolved_open_issue_count"]
                    ),
                    "claimability": "NOT_EVALUATED",
                    # Same observation, not a new inventory or extra fetch.
                    "unresolved_issue_discovery": view["unresolved_issue_discovery"],
                    "scoped_read_precedence": view["scoped_known_task_read"]["precedence"],
                    "scoped_read_record_field": view["scoped_known_task_read"]["record_field"],
                },
                "offers": {
                    **not_integrated,
                    "reason_code": "CONTROLLER_OFFER_SOURCE_NOT_EXPOSED",
                },
                "waiting_recovery": waiting_recovery,
            },
            "manual_control": view["manual_control"],
            "can_authorize_execution": False,
            "can_replace_manual_active_work": False,
            "is_authoritative_assignment": False,
            "is_live_agent_delivery": False,
        }
        if include_published_supply:
            result["sections"]["published_supply"] = self._workspace_published_supply(view)
        if recent_discovery is not None:
            result["sections"]["messages"]["entries"] = messages
            result["sections"]["messages"]["status"] = (
                "TASK_AND_RECENT_ORIGINALS"
                if current and not task_cohort_failed and recent_discovery["status"] in (
                    "LIVE_WINDOW_READ", "BOUNDED_UNION_READ"
                )
                else "RECENT_DISCOVERY_PARTIAL"
                if recent_discovery["status"] in (
                    "PARTIAL_UNKNOWN", "LIVE_WINDOW_READ", "BOUNDED_UNION_READ"
                )
                else "RECENT_DISCOVERY_UNAVAILABLE"
            )
            result["sections"]["messages"]["recent_discovery"] = recent_discovery
            result["sections"]["messages"]["has_unknown_work"] = True
        return result

    @staticmethod
    def _human_portfolio_entry_dict(
        entry: human_portfolio.HumanPortfolioEntry,
    ) -> dict[str, Any]:
        return {
            "repository": entry.repository,
            "task_ref": entry.task_ref,
            "entry_ref": entry.entry_ref,
            "disposition": entry.disposition,
            "role": entry.role,
            "source_kind": entry.source_kind,
            "observed_at": entry.observed_at,
            "work_status": entry.work_status,
            "publication_id": entry.publication_id,
            "evidence_freshness": entry.evidence_freshness,
            "evidence_trust": entry.evidence_trust,
        }

    def get_human_portfolio(self, repository: str) -> dict[str, Any]:
        """Return one live read-only Human Portfolio queue for a managed repository."""

        normalized = normalize_repository(repository)
        control, projection, _ = self._read_control_and_projection(normalized)
        observed_at = projection.observed_at

        control_issue = self.reader.get_issue(
            self.devflow_repository,
            control["issue_number"],
        )
        if (
            str(control_issue.get("title") or "").strip()
            != f"[REPO] {normalized.split('/', 1)[1]}"
            or not self._is_accepted_control(control_issue, normalized)
        ):
            raise DevflowMCPError(
                "Repository Control identity/trust changed during Human Portfolio read."
            )

        control_body = str(control_issue.get("body") or "")
        latest_sections = parse_sections(control_body, reject_duplicates=True)
        try:
            WORKFLOW_CONTRACT.validate_repository_control_sections(latest_sections)
        except workflow_contract.WorkflowContractError as exc:
            raise DevflowMCPError(str(exc)) from exc
        latest_repository = latest_sections.get("Repository", "").strip()
        if latest_repository and normalize_repository(latest_repository) != normalized:
            raise DevflowMCPError(
                "Repository Control repository changed during Human Portfolio read."
            )

        publication_status = "AVAILABLE"
        publication_error: str | None = None
        publications: list[dict[str, Any]] = []
        try:
            publications = reconciliation_publication.parse_publication_projection(
                control_body,
                normalized,
            )
        except ValueError as exc:
            publication_status = "INVALID"
            publication_error = str(exc)

        task_digests: dict[str, str] = {}
        task_errors: list[dict[str, str]] = []
        if publication_status == "AVAILABLE":
            for publication in publications:
                task_ref = str(publication["task_ref"])
                _, raw_number = task_ref.rsplit("#", 1)
                task_number = int(raw_number)
                try:
                    task_issue = self.reader.get_issue(normalized, task_number)
                except DevflowMCPError as exc:
                    task_errors.append(
                        {"task_ref": task_ref, "error": str(exc)}
                    )
                    continue
                if str(task_issue.get("state") or "").casefold() != "open":
                    task_errors.append(
                        {
                            "task_ref": task_ref,
                            "error": "owning task is not open",
                        }
                    )
                    continue
                if "pull_request" in task_issue:
                    task_errors.append(
                        {
                            "task_ref": task_ref,
                            "error": "owning task is a pull request, not an Issue",
                        }
                    )
                    continue
                if not github_issue_trust.is_trusted_issue_author(task_issue):
                    task_errors.append(
                        {
                            "task_ref": task_ref,
                            "error": "owning task author is untrusted",
                        }
                    )
                    continue
                task_body = str(task_issue.get("body") or "")
                if not task_body.strip():
                    task_errors.append(
                        {
                            "task_ref": task_ref,
                            "error": "owning task body is empty",
                        }
                    )
                    continue
                task_digests[task_ref] = (
                    maintenance_sync_check.canonical_body_sha256(task_body)
                )

        source_trust = (
            "VERIFIED" if publication_status == "AVAILABLE" else "UNKNOWN"
        )
        portfolio = human_portfolio.build_repository_human_portfolio(
            projection,
            reconciliation_publications=(
                publications if publication_status == "AVAILABLE" else ()
            ),
            reconciliation_task_body_sha256=task_digests,
            reconciliation_source_trust=source_trust,
        )
        return {
            "schema_version": HUMAN_PORTFOLIO_READ_SCHEMA_VERSION,
            "repository": normalized,
            "observed_at": observed_at,
            "complete": (
                portfolio.complete
                and publication_status == "AVAILABLE"
                and not task_errors
            ),
            "repository_source": {
                "status": portfolio.source_status,
                "freshness": portfolio.source_freshness,
                "error": portfolio.source_error,
            },
            "reconciliation_source": {
                "status": publication_status,
                "trust": source_trust,
                "control_issue_number": control["issue_number"],
                "control_url": control["url"],
                "error": publication_error,
                "task_errors": task_errors,
            },
            "entries": [
                self._human_portfolio_entry_dict(entry)
                for entry in portfolio.entries
            ],
        }

    def get_portfolio_projection(self) -> dict[str, Any]:
        observed_at = self._observed_at_factory()
        issues = self.reader.list_issues(self.devflow_repository, state="open")
        repositories = self._managed_repositories_from_issues(issues)
        projections = [
            repository_projection.build_repository_projection(
                repository, issues, observed_at=observed_at,
            ) if repository == self.devflow_repository else self._read_repository_projection(
                repository,
                observed_at=observed_at,
            )
            for repository in repositories
        ]
        compact = [
            self._repository_projection_dict(
                projection,
                include_records=False,
            )
            for projection in projections
        ]
        # Aggregate totals are observed counts, not proof that every listed
        # repository's issue source was readable or that every open Issue has
        # a trusted role. An unavailable source contributes numeric zero as
        # an internal placeholder, which MUST NOT look like an empty repository.
        # This coverage applies only to the *listed* managed repositories,
        # not to any unknown/out-of-scope repositories or KAEP history.
        inventory_coverage_status = (
            "NO_LISTED_REPOSITORIES" if not projections
            else "SOURCE_UNAVAILABLE" if any(
                item.source_status != "AVAILABLE"
                or item.source_freshness != "CURRENT"
                for item in projections
            )
            else "OBSERVED_PARTIAL" if any(
                item.legacy_hint_count + item.unclassified_count
                + item.invalid_metadata_count + item.untrusted_metadata_count
                for item in projections
            )
            else "COMPLETE_READ"
        )
        return {
            "observed_at": observed_at,
            "repository_count": len(projections),
            "inventory_coverage_status": inventory_coverage_status,
            "source_unavailable_count": sum(
                1
                for projection in projections
                if projection.source_status == "UNAVAILABLE"
            ),
            "open_issue_count": sum(
                projection.open_issue_count
                for projection in projections
            ),
            "machine_task_count": sum(
                projection.machine_task_count
                for projection in projections
            ),
            "legacy_hint_count": sum(
                projection.legacy_hint_count
                for projection in projections
            ),
            "unclassified_count": sum(
                projection.unclassified_count
                for projection in projections
            ),
            "invalid_metadata_count": sum(
                projection.invalid_metadata_count
                for projection in projections
            ),
            "untrusted_metadata_count": sum(
                projection.untrusted_metadata_count
                for projection in projections
            ),
            "repositories": compact,
        }

    def bootstrap_repository(self, repository: str) -> dict[str, Any]:
        control = self.get_repository_control(repository)
        # Every agent reads this first: do not return a section twice when a
        # top-level field already carries the same text.
        sections = {
            name: text for name, text in control["sections"].items()
            if control.get(name.lower().replace(" ", "_")) != text
        }
        return {
            **control,
            "sections": sections,
            "authority": "https://github.com/kinoko34077/devflow/blob/main/AGENTS.md#3-ownership-and-normal-lifecycle",
            "read_order": [
                "devflow/AGENTS.md",
                "https://github.com/kinoko34077/devflow/issues/734 (live index and applicable originals)",
                f"devflow Repository Control Issue #{control['issue_number']}",
                "repository-local canonical entry points from the Control Issue",
                "active repository-local Issue / Work Order / PR when referenced",
                "task-relevant repository specs / Current State / code / tests",
            ],
            "reporting": "https://github.com/kinoko34077/devflow/issues/49",
        }

    def get_issue(self, repository: str, issue_number: int) -> dict[str, Any]:
        normalized = normalize_repository(repository)
        issue = self.reader.get_issue(normalized, issue_number)
        verify_observed_issue_identity(issue, normalized, issue_number)
        body = str(issue.get("body") or "")
        return {
            "repository": normalized,
            "issue_number": int(issue["number"]),
            "title": str(issue.get("title") or ""),
            "state": str(issue.get("state") or ""),
            "url": _issue_url(issue),
            "body": body,
            "updated_at": str(issue.get("updated_at") or ""),
            "sections": parse_sections(body),
        }

    def get_issue_goal_context(self, repository: str, issue_number: int) -> dict[str, Any]:
        """Resolve source-linked effective Goal Context via the shared GET-only reader."""
        if type(issue_number) is not int or issue_number < 1:
            raise DevflowMCPError(
                "Issue number must be a positive integer.",
                reason_code="INVALID_ISSUE_NUMBER",
            )
        normalized = normalize_repository(repository)
        issue = self.get_issue(normalized, issue_number)
        context = issue_goal_context.resolve_goal_context(issue, self.get_issue)
        return {"observed_at": self._observed_at_factory(), **context}

    def assess_issue_plan(
        self, repository: str, issue_number: int, plan: dict[str, Any]
    ) -> dict[str, Any]:
        """Compare declared plan effects with source-resolved claims; never authorize work."""
        if type(issue_number) is not int or issue_number < 1:
            raise DevflowMCPError(
                "Issue number must be a positive integer.",
                reason_code="INVALID_ISSUE_NUMBER",
            )
        try:
            plan = goal_plan_assessment.normalize_plan_packet(plan)
        except goal_plan_assessment.PlanAssessmentError:
            return goal_plan_assessment.assess_plan({}, plan)
        normalized = normalize_repository(repository)
        context = self.get_issue_goal_context(normalized, issue_number)
        return goal_plan_assessment.assess_plan(context, plan)

    def assess_outcome_observation(
        self, repository: str, issue_number: int, evidence: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Compare a declared outcome packet to the exact current Issue revision.

        The result checks packet consistency only. The linked evidence and the
        requirement declaration are not independently authenticated here.
        """
        if type(issue_number) is not int or issue_number < 1:
            raise DevflowMCPError(
                "Issue number must be a positive integer.",
                reason_code="INVALID_ISSUE_NUMBER",
            )
        normalized = normalize_repository(repository)
        issue = self.get_issue(normalized, issue_number)
        body_sha256 = hashlib.sha256(issue["body"].encode("utf-8")).hexdigest()
        result = acceptance_evidence_preflight.outcome_observation_preflight(
            evidence,
            task_ref=f"{normalized}#{issue_number}",
            observed_issue_body_sha256=body_sha256,
        )
        return {
            **result,
            "task_ref": f"{normalized}#{issue_number}",
            "owning_issue_url": issue["url"],
            "issue_body_sha256": body_sha256,
            "observed_at": self._observed_at_factory(),
        }

    def get_sync_health(self) -> dict[str, Any]:
        # The canonical Project Sync observation has an established identity.
        # Do not discover another issue by title or extend generic author trust.
        issue = self.reader.get_issue(self.devflow_repository, HEALTH_ISSUE_NUMBER)
        author = issue.get("user")
        if (
            type(issue.get("id")) is not int
            or issue["id"] != HEALTH_ISSUE_ID
            or issue.get("title") != HEALTH_TITLE
            or issue.get("state") != "closed"
            or not isinstance(author, dict)
            or type(author.get("id")) is not int
            or author["id"] != HEALTH_ISSUE_AUTHOR_ID
            or author.get("login") != HEALTH_ISSUE_AUTHOR_LOGIN
        ):
            raise DevflowMCPError("Canonical Sync Health Issue identity or provenance mismatch.")
        body = issue.get("body")
        if not isinstance(body, str):
            raise DevflowMCPError("Canonical Sync Health Issue body is invalid.")
        sections = parse_sections(body, reject_duplicates=True)
        if sections.get("Result") not in HEALTH_RESULTS:
            raise DevflowMCPError("Canonical Sync Health Issue result is invalid.")
        return {
            "issue_number": int(issue.get("number") or 0),
            "url": _issue_url(issue),
            "state": str(issue.get("state") or ""),
            "result": sections.get("Result", ""),
            "last_verification": sections.get("Last Verification", ""),
            "mode": sections.get("Mode", ""),
            "coverage": sections.get("Coverage", ""),
            "drift_errors": sections.get("Drift / Errors", ""),
            # Compatibility field: no title candidates were enumerated.
            "ignored_untrusted_candidates": [],
            "candidate_scan_performed": False,
            "run": sections.get("Run", ""),
            "direct_verification_requirement": sections.get("Direct Verification Requirement", ""),
            "sections": sections,
        }


def load_coordinator_state(
    reader: GitHubReader, *, require_persisted_snapshot: bool = False,
) -> Any:
    # Reuse the accepted package's identity-bound GET path. Import lazily so
    # unrelated Devflow readers remain usable without the optional package.
    from execution_coordinator.github_state import GitHubStateStore
    from execution_coordinator.query import get_state_result

    store = GitHubStateStore(
        token=reader._token,
        repository=COORDINATOR_STATE_REPOSITORY,
        issue_number=COORDINATOR_STATE_ISSUE,
        api_base_url=reader._api_base,
    )
    if require_persisted_snapshot:
        return get_state_result(store, require_persisted_snapshot=True)
    return get_state_result(store)


def default_service() -> DevflowService:
    repository = os.environ.get("DEVFLOW_REPOSITORY", DEVFLOW_REPOSITORY).strip() or DEVFLOW_REPOSITORY
    reader = GitHubReader.from_env()

    return DevflowService(
        reader,
        devflow_repository=repository,
        coordinator_state_loader=lambda: load_coordinator_state(reader),
    )
