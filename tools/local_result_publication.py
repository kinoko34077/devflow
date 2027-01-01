#!/usr/bin/env python3
"""Check an unattended turn's local commits, then open a draft PR for them (#541).

`check` reads only git objects. `publish` repeats the check and pushes exactly
the checked commit to a new claude/ branch. A PASS is not review or acceptance:
the patterns find common secrets and personal paths, not arbitrary private text.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

_ROOTS = ("tools/", "tests/", "docs/", "features/")
_MAX_COMMITS, _MAX_FILES, _MAX_BYTES = 20, 20, 512 * 1024
_SIGNATURE = re.compile(r"^Signed: Claude Code headless [\w.-]+ [\w.-]+$", re.M)
_REPOSITORY = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+")
_PRIVATE = {
    "TOKEN": re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|sk-[A-Za-z0-9_-]{20,}"
                        r"|xox[abp]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}"),
    "PRIVATE_KEY": re.compile(r"BEGIN [A-Z ]*PRIVATE KEY"),
    "HOME_PATH": re.compile(r"/(?:home|Users)/[A-Za-z0-9._-]+|[A-Za-z]:\\+Users\\+[^\\\s\"']+"),
    "EMAIL": re.compile(r"(?<![\w.+-])(?!noreply@)[\w.+-]+@(?![\w-]*\.?(?:users\.noreply|example)\b)"
                        r"[\w-]+\.[a-z]{2,}\b", re.I),
}


def _run(argv, cwd):
    done = subprocess.run(argv, cwd=cwd, stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=120)
    if done.returncode != 0:
        raise RuntimeError(argv[0] + " " + argv[1] + " failed")
    return done.stdout


def _git(cwd, *args):
    return _run(["git", "--no-replace-objects", *args], cwd)


def _scan(text, reasons):
    reasons.update(name for name, pattern in _PRIVATE.items() if pattern.search(text))


def check(cwd, base, head):
    """Return the verdict for every commit in base..head, each one published."""
    base, head = (_git(cwd, "rev-parse", "--verify", ref + "^{commit}").decode().strip()
                  for ref in (base, head))
    reasons, files = set(), set()
    commits = _git(cwd, "rev-list", "--reverse", base + ".." + head).decode().split()
    if not commits:
        reasons.add("NO_COMMITS")
    if len(commits) > _MAX_COMMITS:
        reasons.add("TOO_MANY_COMMITS")
        commits = []
    size = 0
    for commit in commits:
        header = _git(cwd, "cat-file", "commit", commit).decode("utf-8", "replace")
        if header.partition("\n\n")[0].count("\nparent ") != 1:
            reasons.add("NOT_LINEAR")
            continue
        _scan(header, reasons)  # author, committer and message are all public
        if not _SIGNATURE.search(header):
            reasons.add("UNSIGNED_COMMIT")
        raw = _git(cwd, "diff-tree", "-r", "-z", "--no-renames", "--no-commit-id", commit)
        parts = raw.decode("utf-8", "surrogateescape").split("\0")
        for meta, path in zip(parts[::2], parts[1::2]):
            _, mode, _, blob, status = meta.split()
            files.add(path)
            _scan(path, reasons)
            if not path.startswith(_ROOTS):
                reasons.add("PATH_OUTSIDE_SCOPE")
            if status == "D":
                reasons.add("DELETION")
                continue
            if mode not in ("100644", "100755"):
                reasons.add("NOT_A_REGULAR_FILE")
                continue
            size += int(_git(cwd, "cat-file", "-s", blob))
            if size > _MAX_BYTES:
                reasons.add("TOO_LARGE")
                continue
            data = _git(cwd, "cat-file", "blob", blob)
            try:
                if b"\0" in data:
                    raise UnicodeError
                text = data.decode("utf-8")
            except UnicodeError:
                reasons.add("NOT_TEXT")
                continue
            # Only what this commit adds; the base content is already public.
            added = _git(cwd, "diff-tree", "-p", "--text", "--no-renames", "--no-textconv",
                         "--no-ext-diff", "--no-commit-id", "-r", commit, "--", path)
            hunks = added.decode("utf-8", "replace").partition("\n@@")[2] if status != "A" else None
            _scan(text if hunks is None else "\n".join(
                line[1:] for line in hunks.split("\n") if line.startswith("+")), reasons)
    if len(files) > _MAX_FILES:
        reasons.add("TOO_MANY_FILES")
    return {"verdict": "BLOCK" if reasons else "PASS", "reasons": sorted(reasons),
            "base": base, "head": head, "files": sorted(files)}


def publish(cwd, base, head, repository, issue, run=_run):
    """Push the checked commit to claude/direct-<sha> and open a draft PR."""
    if not _REPOSITORY.fullmatch(repository) or issue < 1:
        raise ValueError("repository and owning issue are required")
    result = check(cwd, base, head)
    if result["verdict"] != "PASS":
        return result
    sha = result["head"]
    branch = "claude/direct-" + sha[:12]
    message = _git(cwd, "log", "-1", "--format=%s%x00%B", sha).decode("utf-8", "replace")
    title, _, body = message.partition("\0")
    signature = _SIGNATURE.search(body).group(0)
    # Push from an empty repository: the checkout's hooks, URL rewrites and
    # tag settings are untrusted. Only its objects are borrowed.
    objects = _git(cwd, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    with tempfile.TemporaryDirectory() as clean:
        _run(["git", "init", "--bare", "-q", clean], clean)
        Path(clean, "objects", "info", "alternates").write_bytes(objects)
        run(["git", "push", "--no-follow-tags", "https://github.com/" + repository + ".git",
             sha + ":refs/heads/" + branch], clean)
    pr = run(["gh", "api", "repos/" + repository + "/pulls", "-f", "title=" + title,
              "-f", "head=" + branch, "-f", "base=main", "-F", "draft=true", "-f",
              "body=- Owning-Issue: #%d\n- Formal review required: yes\n"
              "- Different reviewer required: yes\n- Implementer-System: Claude Code\n"
              "- Implementer-Model: unknown\n\nUnattended local commits %s. "
              "Tests were not run by the author; CI runs them.\n\n%s" % (issue, sha, signature)], cwd)
    return {**result, "verdict": "PUBLISHED", "branch": branch,
            "pull_request": json.loads(pr)["number"]}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("command", choices=("check", "publish"))
    p.add_argument("--cwd", default=".")
    p.add_argument("--base", default="origin/main")
    p.add_argument("--head", default="HEAD")
    p.add_argument("--repository")
    p.add_argument("--issue", type=int)
    args = p.parse_args(argv)
    if args.command == "publish" and (args.repository is None or args.issue is None):
        p.error("publish needs --repository and --issue")
    try:
        result = (check(args.cwd, args.base, args.head) if args.command == "check" else
                  publish(args.cwd, args.base, args.head, args.repository, args.issue))
    except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as error:
        print(json.dumps({"verdict": "ERROR", "reason": str(error)}))
        return 2
    print(json.dumps(result))
    return 1 if result["verdict"] == "BLOCK" else 0


if __name__ == "__main__":
    sys.exit(main())
