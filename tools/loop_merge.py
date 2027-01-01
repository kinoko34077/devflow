#!/usr/bin/env python3
"""Let the unattended direct loop merge its own pull request (#541).

Owner-approved 2027-01-01, only when another system's review is clean and the
required checks pass. Everything else is refused; a merge is undone by a revert PR.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

# Run as a file so that the code comes from the runner's source, not the turn's cwd.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import review_readiness  # noqa: E402

SIGNATURE = "Signed: Claude Code headless "
REQUIRED_CHECKS = ("verify", "pr-owner-metadata")
# Code and tests can carry or hide security-sensitive changes, which need the
# owner's confirmation (AGENTS.md). Review and checks cannot tell them apart, so
# only documentation is admitted.
_ROOTS = ("docs/", "features/")


def _gh(argv):
    done = subprocess.run(["gh", "api", *argv], stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=120)
    if done.returncode != 0:
        raise RuntimeError("gh api failed")
    return json.loads(done.stdout)


def blockers(repository, instance, number, *, run=_gh, readers=None, expected_base=None):
    """Return (head sha, reasons). No reasons means the loop may merge it."""
    (pr, reviews, comments, verified), _, _ = review_readiness._github_review_packet_with_reader(
        repository, number, readers=readers)
    head = pr.get("head") or {}
    sha = str(head.get("sha") or "")
    reasons = []
    base = str((pr.get("base") or {}).get("sha") or "")
    if not re.fullmatch(r"[0-9a-f]{40}", sha) or not re.fullmatch(r"[0-9a-f]{40}", base):
        return sha, ["INVALID_COMMIT_ID"]
    if expected_base is not None and base != expected_base:
        return sha, ["BASE_CHANGED"]
    if pr.get("state") != "open" or pr.get("draft") is not False:
        reasons.append("NOT_OPEN_AND_READY")
    if ((pr.get("base") or {}).get("ref") != "main"
            or (head.get("repo") or {}).get("full_name") != repository
            or not str(head.get("ref") or "").startswith("claude/")):
        reasons.append("NOT_A_CLAUDE_BRANCH_TO_MAIN")
    root = "repos/" + repository
    message = run([root + "/commits/" + sha])["commit"]["message"]
    # Another loop instance's result is not this one's to merge.
    signature = SIGNATURE + instance + " "
    if signature not in str(pr.get("body") or "") or signature not in message:
        reasons.append("NOT_SIGNED_BY_THIS_INSTANCE")
    result = review_readiness.evaluate(pr, reviews, comments, verified_codex_ids=verified)
    # Only the other system's clean review of this head counts, whatever the body claims.
    if not result.ready or result.matched_review_id not in verified:
        reasons.append("NO_CLEAN_OTHER_SYSTEM_REVIEW")
    checks = run([root + "/commits/" + sha + "/check-runs?per_page=100"])["check_runs"]
    for name in REQUIRED_CHECKS:
        found = [c for c in checks if c.get("name") == name
                 and (c.get("app") or {}).get("slug") == "github-actions"]
        if not found or max(found, key=lambda c: c["id"]).get("conclusion") != "success":
            reasons.append("CHECK_NOT_PASSED:" + name)
    # PR files is mutable. Bind the file list to the exact reviewed commits.
    comparison = run([root + "/compare/" + base + "..." + sha])
    files = comparison.get("files")
    if ((comparison.get("base_commit") or {}).get("sha") != base
            or not isinstance(files, list) or not files or len(files) >= 100
            or type(pr.get("changed_files")) is not int or len(files) != pr["changed_files"]
            or any(not isinstance(f, dict) or f.get("status") not in ("added", "modified")
                   or not isinstance(f.get("filename"), str)
                   or not f["filename"].startswith(_ROOTS) or not f["filename"].endswith(".md")
                   or any(part in ("", ".", "..") for part in f["filename"].split("/"))
                   for f in files)):
        reasons.append("PATHS_NEED_ANOTHER_MERGER")
    else:
        # A symlink or submodule can be named like a document. Check the blob
        # identity as well as the mode in the immutable head tree.
        tree = run([root + "/git/trees/" + sha + "?recursive=1"])
        entries = {e["path"]: e for e in tree["tree"]}
        if tree.get("truncated") is not False or any(
                entries.get(f["filename"], {}).get("mode") != "100644"
                or entries.get(f["filename"], {}).get("type") != "blob"
                or not f.get("sha")
                or entries.get(f["filename"], {}).get("sha") != f["sha"] for f in files):
            reasons.append("NOT_A_REGULAR_FILE")
    return sha, reasons


_THREADS = ("query($owner:String!,$name:String!,$number:Int!,$after:String){repository(owner:$owner,name:$name){"
            "pullRequest(number:$number){reviewThreads(first:100,after:$after){"
            "pageInfo{hasNextPage endCursor} nodes{id isResolved "
            "comments(first:1){nodes{author{__typename login}}}}}}}}")
_RESOLVE = "mutation($id:ID!){resolveReviewThread(input:{threadId:$id}){thread{isResolved}}}"


def _open_codex_threads(repository, number, run):
    """Ids of the reviewer's own open findings, to close once its review of the head is clean.

    An open thread blocks the merge, and the turn has no way to close one. Threads
    opened by anyone else stay, and GitHub then refuses the merge.
    """
    owner, name = repository.split("/", 1)
    query = ["graphql", "-f", "query=" + _THREADS, "-f", "owner=" + owner,
             "-f", "name=" + name, "-F", "number=" + str(number)]
    after, ids = [], []
    while True:
        threads = run(query + after)["data"]["repository"]["pullRequest"]["reviewThreads"]
        for thread in threads["nodes"]:
            first = thread["comments"]["nodes"]
            author = (first[0]["author"] or {}) if first else {}
            if (not thread["isResolved"] and author.get("__typename") == "Bot"
                    and author.get("login") == "chatgpt-codex-connector"):
                ids.append(thread["id"])
        if not threads["pageInfo"]["hasNextPage"]:
            return ids
        after = ["-f", "after=" + threads["pageInfo"]["endCursor"]]


def merge(repository, instance, number, *, run=_gh, readers=None):
    pull_path = "repos/%s/pulls/%d" % (repository, number)
    initial = run([pull_path])
    base = str((initial.get("base") or {}).get("sha") or "")
    initial_head = str((initial.get("head") or {}).get("sha") or "")
    if not re.fullmatch(r"[0-9a-f]{40}", base) or not re.fullmatch(r"[0-9a-f]{40}", initial_head):
        return {"verdict": "BLOCK", "reasons": ["INVALID_COMMIT_ID"], "head": initial_head}
    sha, reasons = blockers(repository, instance, number, run=run, readers=readers, expected_base=base)
    if sha != initial_head:
        reasons.append("HEAD_CHANGED")
    if reasons:
        return {"verdict": "BLOCK", "reasons": reasons, "head": sha}
    threads = _open_codex_threads(repository, number, run)
    # Judge again after listing: a push or review in between must not have its
    # findings resolved under the earlier verdict.
    if threads and blockers(repository, instance, number, run=run, readers=readers, expected_base=base) != (sha, []):
        return {"verdict": "BLOCK", "reasons": ["CHANGED_WHILE_ADMITTING"], "head": sha}
    current = run([pull_path])
    if ((current.get("base") or {}).get("sha") != base
            or (current.get("head") or {}).get("sha") != sha
            or current.get("state") != "open" or current.get("draft") is not False):
        return {"verdict": "BLOCK", "reasons": ["CHANGED_WHILE_ADMITTING"], "head": sha}
    for thread in threads:
        run(["graphql", "-f", "query=" + _RESOLVE, "-f", "id=" + thread])
    if threads:
        current = run([pull_path])
        if ((current.get("base") or {}).get("sha") != base
                or (current.get("head") or {}).get("sha") != sha
                or current.get("state") != "open" or current.get("draft") is not False):
            return {"verdict": "BLOCK", "reasons": ["CHANGED_WHILE_ADMITTING"], "head": sha}
    # A neutral message: a closing keyword must not close an Issue on merge.
    run(["repos/%s/pulls/%d/merge" % (repository, number), "-X", "PUT",
         "-f", "merge_method=squash", "-f", "sha=" + sha,
         "-f", "commit_title=Merge direct loop result (#%d)" % number,
         "-f", "commit_message=Merged by the direct loop after review and checks."])
    return {"verdict": "MERGED", "head": sha}


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    # The allow rule ends in a wildcard: an appended second --repository would win.
    if argv[0:1] + argv[2:3] + argv[4:5] != ["--repository", "--instance", "--pull"] or len(argv) != 6:
        print(json.dumps({"verdict": "ERROR", "reason": "USAGE"}))
        return 2
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--repository", required=True)
    p.add_argument("--instance", required=True)
    p.add_argument("--pull", required=True, type=int)
    args = p.parse_args(argv)
    try:
        result = merge(args.repository, args.instance, args.pull)
    except (RuntimeError, ValueError, KeyError, TypeError, OSError,
            subprocess.SubprocessError) as error:
        print(json.dumps({"verdict": "ERROR", "reason": str(error)}))
        return 2
    print(json.dumps(result))
    return 0 if result["verdict"] == "MERGED" else 1


if __name__ == "__main__":
    sys.exit(main())
