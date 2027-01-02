#!/usr/bin/env python3
"""Check an unattended turn's local commits, then open a PR for them (#541).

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
from contextlib import contextmanager
from pathlib import Path

_ROOTS = ("tools/", "tests/", "docs/", "features/")
_MAX_COMMITS, _MAX_FILES, _MAX_BYTES = 20, 20, 512 * 1024
_SIGNATURE = re.compile(r"^Signed: Claude Code headless [\w.-]+ [\w.-]+$", re.M)
_SHA = re.compile(r"[0-9a-f]{40}")
_REPOSITORY = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+")
_PRIVATE = {
    "TOKEN": re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|sk-[A-Za-z0-9_-]{20,}"
                        r"|xox[abp]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}"
                        r"|AIza[0-9A-Za-z_-]{35}|ya29\.[0-9A-Za-z_-]{20,}"),
    "PRIVATE_KEY": re.compile(r"BEGIN [A-Z ]*PRIVATE KEY"),
    "HOME_PATH": re.compile(r"/(?:home|Users)/[A-Za-z0-9._-]+|[A-Za-z]:\\+Users\\+[^\\\s\"']+"),
    "EMAIL": re.compile(r"(?<![\w.+-])(?!(?:noreply|git)@)[\w.+-]+@(?![\w-]*\.?(?:users\.noreply|example)\b)"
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


@contextmanager
def _clean_repository(cwd):
    """An empty repository that borrows only the checkout's objects.

    The checkout is untrusted: its hooks, config, refs and shallow boundary must
    not decide what is inspected or pushed.
    """
    objects = _git(cwd, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    with tempfile.TemporaryDirectory() as clean:
        _run(["git", "init", "--bare", "-q", clean], clean)
        Path(clean, "objects", "info", "alternates").write_bytes(objects)
        yield clean


def _resolve(cwd, ref):
    return _git(cwd, "rev-parse", "--verify", ref + "^{commit}").decode().strip()


def check(cwd, base, head):
    """Return the verdict for every commit in base..head, each one published."""
    with _clean_repository(cwd) as clean:
        return _inspect(clean, _resolve(cwd, base), _resolve(cwd, head))


def _inspect(cwd, base, head):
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
            if status == "D":  # publishes nothing new; the reader clears the head
                continue
            if mode not in ("100644", "100755"):
                reasons.add("NOT_A_REGULAR_FILE")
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
            new = text if hunks is None else "\n".join(
                line[1:] for line in hunks.split("\n") if line.startswith("+"))
            # The limit is on what becomes newly public, not on the files touched.
            size += len(new.encode("utf-8"))
            if size > _MAX_BYTES:
                reasons.add("TOO_LARGE")
            _scan(new, reasons)
    if len(files) > _MAX_FILES:
        reasons.add("TOO_MANY_FILES")
    return {"verdict": "BLOCK" if reasons else "PASS", "reasons": sorted(reasons),
            "base": base, "head": head, "files": sorted(files)}


def _earlier_attempt(cwd, repository, branch, sha, run):
    """What an earlier publish left: None, its exact PR number, or "HOLD"."""
    owner = repository.partition("/")[0]
    pulls = json.loads(run(["gh", "api", "repos/" + repository + "/pulls?state=all&head="
                            + owner + ":" + branch], cwd))
    refs = json.loads(run(["gh", "api", "repos/" + repository
                           + "/git/matching-refs/heads/" + branch], cwd))
    # The branch may be gone after a merge, but must not point anywhere else.
    moved = any(ref["object"]["sha"] != sha for ref in refs
                if ref["ref"] == "refs/heads/" + branch)
    if not pulls and not refs:
        return None
    if len(pulls) == 1 and not moved:
        pull = pulls[0]
        if (pull["head"]["sha"] == sha and pull["base"]["ref"] == "main"
                and (pull["head"]["repo"] or {}).get("full_name") == repository):
            return pull["number"]
    return "HOLD"


def _overlapping_pulls(cwd, repository, number, files, run):
    """Other open claude/direct- PRs that change any of these files, or "UNKNOWN".

    Advisory only: a shared file does not prove that one PR replaces another.
    One page of 100 is read for each list.
    """
    try:
        found = []
        for pull in json.loads(run(["gh", "api", "repos/%s/pulls?state=open&per_page=100"
                                    % repository], cwd)):
            if pull["number"] == number or not pull["head"]["ref"].startswith("claude/direct-"):
                continue
            changed = json.loads(run(["gh", "api", "repos/%s/pulls/%d/files?per_page=100"
                                      % (repository, pull["number"])], cwd))
            if any(item["filename"] in files for item in changed):
                found.append(pull["number"])
        return sorted(found)
    except (RuntimeError, OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return "UNKNOWN"  # The PR exists: the publish itself stays PUBLISHED.


def _request_review(cwd, repository, issue, number, sha, signature, run, files=()):
    """Ask Dot to review on the PR itself, only on its accepted #541 route.

    Returns the posted comment id, "NOT_ATTEMPTED", or "UNKNOWN" (may or may
    not have been posted; never resent). A posted id is not Dot's receipt, and
    the patrol remains the fallback in every case.
    """
    if (repository, issue) != ("kinoko34077/devflow", 541):
        return "NOT_ATTEMPTED"
    body = ("@Dot(ChatGPT)宛のレビュー依頼です。#541 の正規依頼: この PR の head `%s` を独立レビューし、"
            "阻害指摘の件数を含む正式な COMMENT review を投稿してください。実装は Claude Code(無人ループ)です。"
            % sha)
    overlaps = _overlapping_pulls(cwd, repository, number, files, run) if files else []
    if overlaps and overlaps != "UNKNOWN":
        body += ("\n\n同じファイルを変える未統合の無人ループPR: %s。重複レビューを避けるため、"
                 "後継関係を先に確認してください。" % ", ".join("#%d" % n for n in overlaps))
    body += "\n\n" + signature
    try:
        posted = run(["gh", "api", "repos/%s/issues/%d/comments" % (repository, number),
                      "-f", "body=" + body], cwd)
        return int(json.loads(posted)["id"])
    except (RuntimeError, OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        return "UNKNOWN"  # The PR exists: the publish itself stays PUBLISHED.


def publish(cwd, head, repository, issue, reviewed_head, run=_run):
    """Push the checked commit to claude/direct-<sha> and open a PR."""
    if not _REPOSITORY.fullmatch(repository) or issue < 1:
        raise ValueError("repository and owning issue are required")
    sha = _resolve(cwd, head)
    # The patterns are no substitute for a reader: name the commit someone
    # other than its author has read and cleared for publication.
    if reviewed_head != sha:
        return {"verdict": "BLOCK", "reasons": ["NOT_REVIEWED_HEAD"], "head": sha}
    branch = "claude/direct-" + sha[:12]
    # Read back before writing: a lost response must not push or create again.
    earlier = _earlier_attempt(cwd, repository, branch, sha, run)
    if earlier == "HOLD":
        return {"verdict": "BLOCK", "reasons": ["HOLD_EARLIER_ATTEMPT"],
                "head": sha, "branch": branch}
    if earlier is not None:
        return {"verdict": "PUBLISHED", "head": sha, "branch": branch,
                "pull_request": earlier}
    # The published history starts at the real main, never at a local ref.
    base = run(["gh", "api", "repos/" + repository + "/commits/main", "--jq", ".sha"],
               cwd).decode().strip()
    if not _SHA.fullmatch(base):
        raise RuntimeError("remote main is unreadable")
    with _clean_repository(cwd) as clean:
        url = "https://github.com/" + repository + ".git"
        # main may have moved past the checkout. base..head is still every
        # commit the push adds to main's history, so a newer main only has to
        # be fetched, into the clean repository and from the destination.
        try:
            _git(clean, "cat-file", "-e", base + "^{commit}")
        except RuntimeError:
            run(["git", "fetch", "--no-tags", "-q", url, base], clean)
        result = _inspect(clean, base, sha)
        if result["verdict"] != "PASS":
            return result
        # A checkout reused after an earlier result was squash-merged stacks on
        # the old commits; such a PR conflicts and nothing would repair it.
        try:
            _git(clean, "merge-tree", "--write-tree", base, sha)
        except RuntimeError:
            return {**result, "verdict": "BLOCK", "reasons": ["CONFLICTS_WITH_MAIN"]}
        message = _git(clean, "log", "-1", "--format=%s%x00%B", sha).decode("utf-8", "replace")
        run(["git", "push", "--no-follow-tags", url, sha + ":refs/heads/" + branch], clean)
    title, _, body = message.partition("\0")
    signature = _SIGNATURE.search(body).group(0)
    pr = run(["gh", "api", "repos/" + repository + "/pulls", "-f", "title=" + title,
              "-f", "head=" + branch, "-f", "base=main", "-f",
              "body=- Owning-Issue: #%d\n- Formal review required: yes\n"
              "- Different reviewer required: yes\n- Implementer-System: Claude Code\n"
              "- Implementer-Model: unknown\n\nUnattended local commits %s. "
              "Tests were not run by the author; CI runs them.\n\n%s" % (issue, sha, signature)], cwd)
    number = json.loads(pr)["number"]
    return {**result, "verdict": "PUBLISHED", "branch": branch, "pull_request": number,
            "review_request": _request_review(cwd, repository, issue, number, sha, signature,
                                              run, result["files"])}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("command", choices=("check", "publish"))
    p.add_argument("--cwd", default=".")
    p.add_argument("--base", default="origin/main")
    p.add_argument("--head", default="HEAD")
    p.add_argument("--reviewed-head", help="full SHA cleared for publication")
    p.add_argument("--repository")
    p.add_argument("--issue", type=int)
    args = p.parse_args(argv)
    if args.command == "publish" and None in (args.repository, args.issue, args.reviewed_head):
        p.error("publish needs --repository, --issue and --reviewed-head")
    try:
        result = (check(args.cwd, args.base, args.head) if args.command == "check" else
                  publish(args.cwd, args.head, args.repository, args.issue, args.reviewed_head))
    except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as error:
        print(json.dumps({"verdict": "ERROR", "reason": str(error)}))
        return 2
    print(json.dumps(result))
    return 1 if result["verdict"] == "BLOCK" else 0


if __name__ == "__main__":
    sys.exit(main())
