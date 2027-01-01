"""Fixed source-only publisher for the existing local AutoRunner (#1416).

Run only by an explicitly approved local owner using the existing Git/gh
session and fixed job registry. This does not run a model or change a unit,
MCP/F selection, scheduling, GitHub state, or execution authority.
"""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from urllib.parse import quote

from devflow_mapped_read.github_pages import iter_list_pages
from tools import devflow_mcp_release_manager as release
from tools import review_readiness as review
from tools import pr_scope_source as scope
from tools.control_semantic_postmerge_event import (
    validate_pr_owner_metadata_event, _without_markdown_examples,
)
from tools.devflow_mcp_core import verify_observed_issue_identity
from tools.github_issue_trust import is_trusted_issue_author
from tools.local_autorunner_release import _fixed_file
from tools.local_github_owner_observation import observe_local_owner_account
from tools.pr_scope_effect import native_merged_receipt

REPO = release.REPOSITORY
API = "https://api.github.com/repos/" + REPO
WEB = "https://github.com/" + REPO
RUNNER = "tools/local_autorunner.py"
ROOT_NAME = "autorunner-reviewed-releases"
_STATUS = re.compile(r"^(?:- )?(?:Session-)?Status:[ \t]*([A-Z_]+)[ \t]*$", re.MULTILINE)

# The fixed runner already persists the child exit code in its existing
# per-job result/activity. Keep nonzero failure semantics and 3 for an
# unclassified failure. These codes expose only fixed allowlisted gate labels,
# never exception text, command/API output, or credentials.
#
#  4 host configuration/authority, 5 source scope/integrity, 6 source PR identity,
#  7 independent review declaration, 8 formal review unavailable,
#  9 unresolved review, 10 reviewed merge mismatch, 11 required CI,
# 12 Owner identity/observation, 13 Owner RELEASED missing,
# 14 current Owner RELEASED not established, 15 required operation unavailable.
_CHECK_FAILURE_EXIT = {
    "protected runner release root unavailable": 4,
    "protected runner release entry redirected": 4,
    "invalid fixed host parameters": 4,
    "fixed local owner account unavailable": 4,
    "existing gh unavailable": 4,
    "fixed fallback integrity mismatch": 5,
    "release is not the fixed runner-only source scope": 5,
    "unknown formal source profile": 5,
    "unknown formal source repository": 5,
    "untrusted formal source origin profile": 5,
    "Git source is not the trusted repository origin": 5,
    "known runner source does not match canonical baseline": 5,
    "selected baseline not in actual main first-parent history": 5,
    "runner source-changing commits unavailable": 5,
    "source selection does not reconstruct current runner": 5,
    "staged runner source differs from verified bytes": 5,
    "invalid source archive path": 5,
    "source archive contains unsupported symbolic link": 5,
    "ambiguous source PR discovery": 6,
    "source PR identity unavailable": 6,
    "native merged PR mismatch": 6,
    "required independent review not declared": 7,
    "formal source review unavailable": 8,
    "unresolved source review": 9,
    "reviewed head changed": 10,
    "reviewed versus actual merged delta mismatch": 10,
    "real first-parent merge tree mismatch": 10,
    "unknown formal source CI profile": 11,
    "unique required main-push workflow evidence unavailable": 11,
    "required main-push workflow has not succeeded": 11,
    "required workflow job evidence incomplete": 11,
    "invalid required workflow job evidence": 11,
    "required main-commit verification has not succeeded": 11,
    "invalid PR Owner declaration": 12,
    "non-devflow Owner": 12,
    "unexpected Owner": 12,
    "untrusted Owner Issue": 12,
    "Owner comment count unavailable": 12,
    "Owner comment identity drift": 12,
    "Owner comment observations incomplete": 12,
    "current Owner RELEASED evidence unavailable": 13,
    "current Owner source not RELEASED or ambiguous": 14,
    "required local Git or GitHub operation unavailable": 15,
    "required local Git or GitHub operation failed": 15,
    "invalid GitHub API response": 15,
    "GitHub main SHA unavailable": 15,
    "GitHub main changed during source fetch; retry later": 15,
}


def _check_failure_exit(error: Exception) -> int:
    if (isinstance(error, release.ReleaseError) and len(error.args) == 1
            and type(error.args[0]) is str):
        return _CHECK_FAILURE_EXIT.get(error.args[0], 3)
    return 3


def require(condition: bool, message: str) -> None:
    if not condition:
        raise release.ReleaseError(message)


def git(repo: Path, *args: str) -> str:
    return release.run(["git", "-C", str(repo), *args])


def git_bytes(repo: Path, *args: str) -> bytes:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          check=True, timeout=60).stdout


def runner_entrypoint(root: Path, sha: str) -> Path:
    release.validate_sha(sha)
    tree = root / "releases" / sha
    require(sorted(p.relative_to(tree).as_posix() for p in tree.rglob("*")) == ["tools", RUNNER],
            "release is not the fixed runner-only source scope")
    return _fixed_file(tree / RUNNER, "local_autorunner.py")


def owner_release(pr: dict, merged_sha: str, get_json, *, repository=REPO, fixed_owner=None) -> int:
    """Use existing Owner metadata and current relevant RELEASED comments only."""
    api = "https://api.github.com/repos/" + repository
    web = "https://github.com/" + repository
    metadata = validate_pr_owner_metadata_event(
        {"repository": {"full_name": repository, "default_branch": "main"},
         "pull_request": pr}, repository, include_subject=True,
    )
    require(metadata.get("status") == "VALID", "invalid PR Owner declaration")
    owner_repo, number = metadata["subject"].rsplit("#", 1)
    number = int(number)
    require(owner_repo == repository and (fixed_owner is None or number == fixed_owner), "unexpected Owner")
    issue = get_json(f"{api}/issues/{number}")
    verify_observed_issue_identity(issue, repository, number)
    require(is_trusted_issue_author(issue), "untrusted Owner Issue")
    count = issue.get("comments")
    require(type(count) is int and count > 0, "Owner comment count unavailable")

    merged_at = scope._time(pr["merged_at"])
    # Actual merge is the earliest possible RELEASED record. No repeated
    # download of the whole Owner history; exact PR/SHA matters, not unrelated prose.
    since = quote(pr["merged_at"], safe="")
    rows = {}
    for page in iter_list_pages(
        lambda page: (get_json(f"{api}/issues/{number}/comments?since={since}&per_page=100&page={page}"), None),
        per_page=100, max_pages=count // 100 + 1,
    ):
        for comment in page.rows:
            cid = comment.get("id")
            require(type(cid) is int and cid not in rows, "Owner comment identity drift")
            scope._comment_identity(comment, repository, number, cid)
            rows[cid] = comment
        if not page.has_next:
            break
    else:
        raise release.ReleaseError("Owner comment observations incomplete")
    relevant = []
    for cid, comment in rows.items():
        if not is_trusted_issue_author(comment):
            continue
        body = comment.get("body")
        if not isinstance(body, str):
            continue
        pr_url = f"{web}/pull/{pr['number']}"
        if pr_url not in body or merged_sha not in body:
            continue
        visible = _without_markdown_examples(body)
        # Existing RELEASED records may put the exact SHA in one inline code
        # span. Preserve only that literal token, never raw hidden text.
        sha_text = _without_markdown_examples(body, keep_inline_code=lambda value: value == merged_sha)
        if (not re.search(re.escape(pr_url) + r"(?![0-9])", visible)
                or not re.search(r"(?<![0-9a-f])" + re.escape(merged_sha) + r"(?![0-9a-f])", sha_text)):
            continue
        statuses = _STATUS.findall(visible)
        if not statuses:
            continue
        created, edited = scope._time(comment["created_at"]), scope._time(comment["updated_at"])
        # A later original decision for this exact source can supersede an
        # older edited/ambiguous record. Only the current matched status matters.
        relevant.append((max(created, edited), cid, statuses,
                         created == edited and created >= merged_at))
    require(bool(relevant), "current Owner RELEASED evidence unavailable")
    _, cid, statuses, original = max(relevant, key=lambda row: (row[0], row[1]))
    require(original and statuses == ["RELEASED"], "current Owner source not RELEASED or ambiguous")
    return cid


def reviewed_merge(repo: Path, sha: str, gh: Path, readers, *, repository=REPO, repository_id=1385584542, fixed_owner=None, ci_gate=None) -> dict:
    """Tie one real first-parent squash to its exact formally reviewed delta."""
    require((repository, repository_id, fixed_owner) in {
        (REPO, 1385584542, None), ("kinoko34077/execution-coordinator", 1389535500, 162),
    }, "unknown formal source profile")
    api = "https://api.github.com/repos/" + repository
    web = "https://github.com/" + repository
    get_json, get_graphql = readers
    associated = get_json(f"{api}/commits/{sha}/pulls?per_page=100")
    require(isinstance(associated, list) and len(associated) < 100,
            "ambiguous source PR discovery")
    numbers = [row["number"] for row in associated
               if row.get("merge_commit_sha") == sha and row.get("state") == "closed"
               and (row.get("base") or {}).get("ref") == "main"]
    require(len(numbers) == 1 and type(numbers[0]) is int and numbers[0] > 0,
            "source PR identity unavailable")
    number = numbers[0]
    packet, _, _ = review._github_review_packet_with_reader(repository, number, readers=readers)
    pr, reviews, comments, verified = packet
    head = release.validate_sha((pr.get("head") or {}).get("sha"))
    require(pr.get("number") == number and pr.get("html_url") == f"{web}/pull/{number}"
            and pr.get("merged") is True and pr.get("merge_commit_sha") == sha
            and (pr.get("base") or {}).get("ref") == "main"
            and ((pr.get("base") or {}).get("repo") or {}).get("full_name") == repository
            and ((pr.get("base") or {}).get("repo") or {}).get("id") == repository_id,
            "native merged PR mismatch")
    body = pr.get("body") or ""
    require(review._yes_no_field(body, "Formal review required") == (True, True)
            and review._yes_no_field(body, "Different reviewer required") == (True, True),
            "required independent review not declared")
    decision = review.evaluate(pr, reviews, comments, verified_codex_ids=verified)
    require(decision.ready and type(decision.matched_review_id) is int,
            "formal source review unavailable")
    request_changes, unresolved = scope._native_review_blockers(reviews, get_graphql, repository, number, head)
    require(not request_changes and not unresolved, "unresolved source review")

    parent = release.validate_sha(git(repo, "rev-parse", sha + "^1"))
    tree = release.validate_sha(git(repo, "rev-parse", sha + "^{tree}"))
    native_merged_receipt(get_json, pr, base=parent, tree=tree, repository=repository)
    # Fetch the real, exact reviewed PR head, not a guessed branch or source file.
    git(repo, "fetch", "--no-tags", "origin", f"refs/pull/{number}/head")
    require(git(repo, "rev-parse", "FETCH_HEAD") == head, "reviewed head changed")
    reviewed_base = release.validate_sha(git(repo, "merge-base", parent, head))
    diff = ("diff", "--binary", "--full-index", "--no-renames", "--no-ext-diff")
    require(git_bytes(repo, *diff, reviewed_base, head) == git_bytes(repo, *diff, parent, sha),
            "reviewed versus actual merged delta mismatch")
    require(git(repo, "merge-tree", "--write-tree", parent, head) == tree,
            "real first-parent merge tree mismatch")
    (ci_gate or release.github_gate)(gh, sha)
    cid = owner_release(pr, sha, get_json, repository=repository, fixed_owner=fixed_owner)
    return {"sha": sha, "pr": number, "review": decision.matched_review_id, "owner": cid}


def promote(*, root: Path, repo: Path, fallback: Path, fallback_sha: str,
            gh: Path, python: Path, state_dir: Path, readers) -> str:
    """Select only changed reviewed runner bytes, retaining existing marker/lock."""
    with release.release_lock(root):
        state = release.read_marker(root)
        if state is not None:
            release.require_integrity(root, state["sha"], state["tree_sha256"])
        if release.updates_held(root) or release.rollback_pending(root):
            return "HELD"
        baseline = state["sha"] if state is not None else release.validate_sha(fallback_sha)
        current_runner = runner_entrypoint(root, baseline) if state else fallback
        latest = release.trusted_main(repo, gh, active_sha=baseline)
        require(git_bytes(repo, "show", baseline + ":" + RUNNER) == current_runner.read_bytes(),
                "known runner source does not match canonical baseline")
        current_bytes = git_bytes(repo, "show", latest + ":" + RUNNER)
        if current_bytes == current_runner.read_bytes():
            return "UP_TO_DATE " + baseline
        require(baseline in git(repo, "rev-list", "--first-parent", latest).splitlines(),
                "selected baseline not in actual main first-parent history")
        commits = git(repo, "log", "--first-parent", "--full-history", "--reverse",
                      "--format=%H", f"{baseline}..{latest}", "--", RUNNER).splitlines()
        require(bool(commits), "runner source-changing commits unavailable")
        proofs = [reviewed_merge(repo, release.validate_sha(sha), gh, readers) for sha in commits]
        selected = proofs[-1]["sha"]
        require(git_bytes(repo, "show", selected + ":" + RUNNER) == current_bytes,
                "source selection does not reconstruct current runner")
        # Existing fixed runner CLI performs a read-only registry check. No
        # model, job run, state write or second scheduler is introduced.
        with tempfile.TemporaryDirectory(prefix=".candidate-", dir=root) as tmp:
            stage = Path(tmp) / selected
            stage.mkdir()
            # The existing archive admission rejects Git symlinks and unsafe
            # paths. A bare git-show blob could turn a symlink target string
            # into an executable regular file, unlike the reviewed tree.
            release.source_archive(repo, selected, stage, paths=(RUNNER,))
            target = _fixed_file(stage / RUNNER, "local_autorunner.py")
            require(target.read_bytes() == current_bytes,
                    "staged runner source differs from verified bytes")
            release.run([str(python), "-I", "-B", str(target), "check", "--state-dir", str(state_dir)])
            digest = release.release_tree_digest(stage)
            (root / "releases").mkdir(exist_ok=True)
            release.install_verified_release(root, selected, stage, digest)
        release.require_integrity(root, selected, digest)
        release.write_marker(root, selected, state["sha"] if state else None,
                             tree_sha256=digest,
                             previous_tree_sha256=state["tree_sha256"] if state else None)
        # Existing native IDs are sufficient evidence references; no new ledger.
        print("Verified source PRs:", proofs, flush=True)
        return "ACTIVATED " + selected


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=["check", "status", "rollback", "resume"])
    for name in ("release-root", "repo", "fallback", "state-dir", "runner-python"):
        p.add_argument("--" + name, type=Path, required=True)
    p.add_argument("--fallback-sha", required=True)
    p.add_argument("--fallback-sha256", required=True)
    args = p.parse_args(argv)
    try:
        root = args.release_root
        # The protected operator config chooses a distinct, existing private
        # root; no default MCP/F root or untrusted request path is accepted.
        info = root.lstat()
        require(root.is_absolute() and root.name == ROOT_NAME and root.resolve() == root
                and stat.S_ISDIR(info.st_mode)
                and info.st_uid == os.getuid() and not (stat.S_IMODE(info.st_mode) & 0o077),
                "protected runner release root unavailable")
        for child in (root / "releases", root / "active.json", root / "rollback.epoch",
                      root / "updates.hold", root / ".manager.lock"):
            require(not child.is_symlink(), "protected runner release entry redirected")
        fallback = _fixed_file(args.fallback, "local_autorunner.py")
        require(hashlib.sha256(fallback.read_bytes()).hexdigest() == args.fallback_sha256,
                "fixed fallback integrity mismatch")
        chosen = release.read_marker(root)
        if chosen is not None and args.mode != "rollback":
            runner_entrypoint(root, chosen["sha"])
        require(args.repo.is_absolute() and args.repo.is_dir()
                and args.state_dir.is_absolute() and args.state_dir.is_dir()
                and args.runner_python.is_absolute() and args.runner_python.is_file(),
                "invalid fixed host parameters")
        if args.mode == "status":
            result = release.status(root)
        elif args.mode == "rollback":
            result = release.rollback(root, fallback, check_entrypoint=runner_entrypoint)
        elif args.mode == "resume":
            result = release.resume_updates(root, fallback)
        else:
            require(observe_local_owner_account().status == "OWNER_ACCOUNT_OBSERVED",
                    "fixed local owner account unavailable")
            executable = shutil.which("gh")
            require(bool(executable), "existing gh unavailable")
            result = promote(root=root, repo=args.repo, fallback=fallback,
                             fallback_sha=args.fallback_sha, gh=Path(executable),
                             python=args.runner_python, state_dir=args.state_dir,
                             readers=review._github_source_readers())
        print(result, flush=True)
        return 0
    except Exception as error:
        # Failure is local to source adoption; the existing selected/pinned
        # runner remains available. Never expose provider or command output.
        print("AutoRunner source adoption held; existing runner retained.", file=sys.stderr)
        return _check_failure_exit(error) if args.mode == "check" else 3


if __name__ == "__main__":
    raise SystemExit(main())
