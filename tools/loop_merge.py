#!/usr/bin/env python3
"""Let the unattended direct loop merge its own pull request (#541).

Owner-approved 2027-01-01, only when another system's review is clean and the
required checks pass. Everything else is refused; a merge is undone by a revert PR.
"""
from __future__ import annotations

import argparse
import ast
import base64
import json
import posixpath
import re
import subprocess
import sys
from pathlib import Path

# Run as a file so that the code comes from the runner's source, not the turn's cwd.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import review_readiness  # noqa: E402

SIGNATURE = "Signed: Claude Code headless "
REQUIRED_CHECKS = ("verify", "pr-owner-metadata")
# Owner-approved 2027-01-01: documentation, and code other than what judges,
# merges, publishes, authenticates or runs in a workflow.
_ROOTS = ("docs/", "features/")
_GATES = ("loop_merge", "claude_cycle_adapter", "codex_cycle_adapter", "local_autorunner",
          "local_result_publication", "devflow_read_cli")  # the last: a turn may run it
_SENSITIVE = re.compile(
    "auth|credential|secret|token|permission|bootstrap|publi|merge|review|gate|guard|admission"
    "|writ|send|release|launcher|dispatch|private|safety|billing|rollout"
    "|verif|policy|scope|evidence|sync|github|http|wsl|host|connection|(^|_)(ci|gh|pr|mcp)(_|$)")
_SOURCE = Path(__file__).resolve().parents[1]


def _imports(path):
    """Names of the tools modules one source file imports."""
    return _imported(path.read_bytes())


def _imported(text):
    names = set()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module == "tools" or (node.level and not module):
                names.update(alias.name for alias in node.names)
            elif module.startswith("tools."):
                names.add(module.split(".")[1])
            elif node.level:
                names.add(module.split(".")[0])
        elif isinstance(node, ast.Import):
            names.update(a.name.split(".")[1] for a in node.names if a.name.startswith("tools."))
    return names


def _reached(text):
    """Modules a test imports or names, as `-m tools.x` or `importlib` would."""
    named = re.findall(rb"\btools[./](\w+)", text)
    return _imported(text) | {name.decode() for name in named}


def _protected(source=_SOURCE):
    """The gates, what workflows and procedures run, and everything those import."""
    todo = list(_GATES)
    for workflow in (source / ".github" / "workflows").glob("*.y*ml"):
        todo += re.findall(r"tools[./](\w+)", workflow.read_text(encoding="utf-8"))
    # Workflows also run scripts/, which import tools of their own.
    for script in (source / "scripts").rglob("*.py"):
        todo += _imports(script)
    # Agents run the modules the procedure documents name, so those judge too.
    for document in (source / "AGENTS.md", *(source / "docs" / "operations").glob("*.md")):
        todo += re.findall(r"tools[./](\w+)", document.read_text(encoding="utf-8"))
    seen = set()
    while todo:
        name = todo.pop()
        path = source / "tools" / (name + ".py")
        if name not in seen:
            seen.add(name)
            if path.is_file():
                todo += _imports(path)
    return seen


def _admitted(filename, protected, source=_SOURCE):
    """Whether the loop may merge a change to this file without another merger."""
    if filename.startswith(_ROOTS) and filename.endswith(".md"):
        return True
    found = re.fullmatch(r"tools/(\w+)\.py|tests/test_(\w+)\.py", filename)
    if not found:
        return False
    name = found.group(1) or found.group(2)
    # A test is as sensitive as the module it is named for, which must exist or
    # arrive with it; a new module must not shadow the standard library.
    if (name in protected or name == "__init__" or name in sys.stdlib_module_names
            or _SENSITIVE.search(name)):
        return False
    # Whatever its own name, a test that reaches a protected module guards it.
    test = source / filename
    return not (found.group(2) and test.is_file() and _reached(test.read_bytes()) & protected)


def _gh(argv):
    done = subprocess.run(["gh", "api", *argv], stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=120)
    if done.returncode != 0:
        raise RuntimeError("gh api failed")
    return json.loads(done.stdout)


def blockers(repository, instance, number, *, run=_gh, readers=None):
    """Return (head sha, reasons). No reasons means the loop may merge it."""
    (pr, reviews, comments, verified), _, _ = review_readiness._github_review_packet_with_reader(
        repository, number, readers=readers)
    head = pr.get("head") or {}
    sha = str(head.get("sha") or "")
    reasons = []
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
    # Pull files are mutable even after the review packet was read. Compare
    # immutable commits using the same three-dot semantics as a pull request.
    # pr.base.sha does not follow main, so read the ref the squash will land on.
    base = str(run([root + "/git/ref/heads/main"])["object"]["sha"] or "")
    if not all(len(v) == 40 and all(c in "0123456789abcdef" for c in v) for v in (base, sha)):
        return sha, reasons + ["INVALID_COMPARISON"]
    comparison = run([root + "/compare/" + base + "..." + sha])
    if ((comparison.get("base_commit") or {}).get("sha") != base
            or not isinstance(comparison.get("files"), list)):
        return sha, reasons + ["INVALID_COMPARISON"]
    files = comparison["files"]
    # Removed and renamed files are refused with everything else.
    protected = _protected()
    if not files or len(files) >= 100 or any(
            f.get("status") not in ("added", "modified")
            or not _admitted(str(f.get("filename") or ""), protected) for f in files):
        reasons.append("PATHS_NEED_ANOTHER_MERGER")
    else:
        # A symlink or submodule can be named like a document.
        tree = run([root + "/git/trees/" + sha + "?recursive=1"])
        entries = {e["path"]: e for e in tree["tree"]}
        modes = {path: entry["mode"] for path, entry in entries.items()}
        if tree.get("truncated") is not False or any(
                modes.get(f["filename"]) != "100644" for f in files):
            reasons.append("NOT_A_REGULAR_FILE")
        # An import added by this head is not in the runner's own checkout.
        elif any(_guards(run, root, entries[f["filename"]], protected) for f in files
                 if f["filename"].startswith("tests/")):
            reasons.append("PATHS_NEED_ANOTHER_MERGER")
    return sha, reasons


def _guards(run, root, entry, protected):
    """True when the test at this head reaches a protected module, or cannot be read."""
    try:
        blob = run([root + "/git/blobs/" + entry["sha"]])
        return bool(_reached(base64.b64decode(blob["content"])) & protected)
    except (KeyError, TypeError, ValueError, SyntaxError, RuntimeError):
        return True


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
    sha, reasons = blockers(repository, instance, number, run=run, readers=readers)
    if reasons:
        return {"verdict": "BLOCK", "reasons": reasons, "head": sha}
    threads = _open_codex_threads(repository, number, run)
    # Judge again before writing: a push, a review or a new main in between must
    # not be merged, or have its findings resolved, under the earlier verdict.
    if blockers(repository, instance, number, run=run, readers=readers) != (sha, []):
        return {"verdict": "BLOCK", "reasons": ["CHANGED_WHILE_ADMITTING"], "head": sha}
    for thread in threads:
        run(["graphql", "-f", "query=" + _RESOLVE, "-f", "id=" + thread])
    # A neutral message: a closing keyword must not close an Issue on merge.
    run(["repos/%s/pulls/%d/merge" % (repository, number), "-X", "PUT",
         "-f", "merge_method=squash", "-f", "sha=" + sha,
         "-f", "commit_title=Merge direct loop result (#%d)" % number,
         "-f", "commit_message=Merged by the direct loop after review and checks."])
    return {"verdict": "MERGED", "head": sha}


def failed_log(repository, run_id):
    """Print the end of a run's failed job logs; check-run output does not carry them."""
    done = subprocess.run(["gh", "run", "view", run_id, "--repo", repository, "--log-failed"],
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
    text = (done.stdout if done.returncode == 0 else done.stderr).decode("utf-8", "replace")
    print("\n".join(text.splitlines()[-200:]))
    return 0 if done.returncode == 0 else 2


def remove_file(path):
    """Remove one tracked file of the turn's checkout, never .claude or the gate."""
    # Literal pathspec and no -r: a directory or glob cannot reach other files.
    # The same files the turn may not edit (claude_cycle_adapter's deny rules).
    parts = posixpath.normpath(path.replace("\\", "/")).casefold().split("/")
    if ".claude" in parts or "/".join(parts[-2:]) in ("tools/loop_merge.py",
                                                      "tools/review_readiness.py"):
        print(json.dumps({"verdict": "ERROR", "reason": "PROTECTED_PATH"}))
        return 2
    done = subprocess.run(["git", "--literal-pathspecs", "rm", "--", path],
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
    print((done.stdout + done.stderr).decode("utf-8", "replace").strip())
    return 0 if done.returncode == 0 else 2


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[0:1] + argv[2:3] == ["--repository", "--remove"] and len(argv) == 4:
        return remove_file(argv[3])
    if argv[0:1] + argv[2:3] == ["--repository", "--log"]:
        # Exactly four arguments, so nothing appended can name another repository.
        if len(argv) == 4 and argv[3].isascii() and argv[3].isdigit():
            return failed_log(argv[1], argv[3])
        print(json.dumps({"verdict": "ERROR", "reason": "USAGE"}))
        return 2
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
