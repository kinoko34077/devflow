"""Management-only Work View observation through an existing local gh account.

Not GitHubReader's strict no-redirect transport, an MCP credential bridge,
worker identity, or execution authority. No token extraction or worker transfer.
Only the immutable public devflow repository and its canonical Control apply.
"""
from __future__ import annotations

import http.client
import io
import json
import re
import subprocess

from devflow_mapped_read import MappedReadError
from devflow_mapped_read.github_pages import read_linked_rows
from tools.devflow_mcp_core import DevflowMCPError, DevflowService
from tools.github_issue_trust import OWNER_ID, is_trusted_principal
from tools.local_github_owner_observation import GH_GET, observe_local_owner_account

REPOSITORY = "kinoko34077/devflow"
REPOSITORY_ID = 1385584542
CONTROL_NUMBER = 16
_OWNER_ID = OWNER_ID
_PAGE_SIZE = 100
_REPOSITORY_PATH = f"repositories/{REPOSITORY_ID}"
_API_REPO = f"https://api.github.com/repos/{REPOSITORY}"


def _reject():
    # Keep all subprocess/HTTP/JSON details private.
    raise DevflowMCPError("Native owner observation unavailable.",
                         reason_code="DEVFLOW_READ_UNAVAILABLE")


def _unique(pairs):
    result = {}
    for k, v in pairs:
        if k in result:
            _reject()
        result[k] = v
    return result


def _get(path):
    # Internal path plan only. Never pass Link URLs or caller URLs to gh.
    if path != _REPOSITORY_PATH and not re.fullmatch(
        re.escape(_REPOSITORY_PATH) +
        r"/issues\?state=open&per_page=100&page=[1-9][0-9]*", path
    ):
        _reject()
    try:
        proc = subprocess.run(
            [*GH_GET, "--include", "-H", "Accept: application/vnd.github+json", path],
            capture_output=True, timeout=30, check=False, shell=False,
        )
        if proc.returncode != 0 or type(proc.stdout) is not bytes:
            _reject()
        boundary = re.search(br"\r?\n\r?\n", proc.stdout)
        if boundary is None:
            _reject()
        status, sep, header_bytes = proc.stdout[:boundary.start()].partition(b"\n")
        if not sep or not re.fullmatch(br"HTTP/\S+ 200(?:[ \t][^\r\n]*)?\r?", status):
            _reject()
        headers = http.client.parse_headers(io.BytesIO(header_bytes + b"\r\n\r\n"))
        links = headers.get_all("Link", [])
        if headers.defects or headers.get("Location") is not None or len(links) > 1:
            _reject()
        link = links[0] if links else ""
        if links:
            parts = [re.fullmatch(r'\s*<[^<>\s]+>\s*;\s*rel="(next|prev|first|last)"\s*', x)
                     for x in link.split(",")]
            if any(x is None for x in parts) or len({x.group(1) for x in parts}) != len(parts):
                _reject()
        data = json.loads(proc.stdout[boundary.end():].decode("utf-8", errors="strict"),
                          object_pairs_hook=_unique)
        if path != _REPOSITORY_PATH and (
            type(data) is not list or ('rel="next"' in link and len(data) != _PAGE_SIZE)
        ):
            _reject()
        return data, link
    except (OSError, subprocess.TimeoutExpired, ValueError, UnicodeError,
            RecursionError, http.client.HTTPException):
        _reject()


def _validated_repo_count(repo):
    if (type(repo) is not dict or type(repo.get("id")) is not int
            or repo["id"] != REPOSITORY_ID or repo.get("full_name") != REPOSITORY
            or repo.get("private") is not False or repo.get("visibility") != "public"
            or type(repo.get("owner")) is not dict
            or not is_trusted_principal({"user": repo["owner"]})
            or repo["owner"].get("login") != "kinoko34077"
            or type(repo.get("open_issues_count")) is not int
            or repo["open_issues_count"] < 0):
        _reject()
    return repo["open_issues_count"]


class _NativeOwnerListing:
    """The existing Work View core only needs list_issues for devflow itself."""
    def list_issues(self, repository, state="open", per_page=_PAGE_SIZE):
        if repository != REPOSITORY or state != "open" or per_page != _PAGE_SIZE:
            _reject()
        owner = observe_local_owner_account()
        if owner.status != "OWNER_ACCOUNT_OBSERVED" or owner.principal_id != _OWNER_ID:
            _reject()
        repo, link = _get(_REPOSITORY_PATH)
        if link:
            _reject()
        count = _validated_repo_count(repo)
        try:
            rows = read_linked_rows(
                lambda page: f"{_REPOSITORY_PATH}/issues?state=open&per_page=100&page={page}",
                _get, per_page=_PAGE_SIZE,
                # Bound the read by the observed actual repository inventory,
                # not a fixed Issue-count cap. Concurrent changes fail closed.
                max_pages=max(1, (count + _PAGE_SIZE - 1) // _PAGE_SIZE + 1),
            )
        except MappedReadError:
            _reject()
        if len(rows) != count:
            _reject()
        # Keep the public identity boundary through the observation. This
        # does not turn GitHub pagination into an atomic snapshot.
        current, current_link = _get(_REPOSITORY_PATH)
        if current_link or _validated_repo_count(current) != count:
            _reject()
        seen = set()
        issues = []
        for row in rows:
            number = row.get("number") if type(row) is dict else None
            if (type(number) is not int or number < 1 or number in seen
                    or row.get("state") != "open" or row.get("repository_url") != _API_REPO
                    or row.get("url") != f"{_API_REPO}/issues/{number}"):
                _reject()
            seen.add(number)
            if "pull_request" in row:
                if row.get("html_url") != f"https://github.com/{REPOSITORY}/pull/{number}":
                    _reject()
                continue
            if row.get("html_url") != f"https://github.com/{REPOSITORY}/issues/{number}":
                _reject()
            issues.append(row)
        controls = [row for row in issues if row.get("title") == "[REPO] devflow"]
        if (len(controls) != 1 or controls[0]["number"] != CONTROL_NUMBER
                or not is_trusted_principal(controls[0])):
            _reject()
        return issues


def observe_native_owner_work_view(repository):
    if repository != REPOSITORY:
        _reject()
    observed = DevflowService(_NativeOwnerListing()).get_repository_work_view(REPOSITORY)
    view = dict(observed, can_replace_manual_active_work=False, can_authorize_execution=False)
    if isinstance(view.get("observed_task_view"), dict):
        view["observed_task_view"] = dict(
            view["observed_task_view"], can_replace_manual_active_work=False,
            can_authorize_execution=False,
        )
    return {
        "kind": "MANAGEMENT_ONLY_NATIVE_OWNER_WORK_VIEW",
        "repository": REPOSITORY,
        "repository_id": REPOSITORY_ID,
        "strict_no_redirect_transport_verified": False,
        "atomic_snapshot": False,
        "worker_identity_verified": False,
        "can_authorize_execution": False,
        "can_replace_manual_active_work": False,
        "work_view": view,
    }
