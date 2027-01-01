"""Fixed public DS-native source preparation for the existing F closure.

No model execution, GitHub publication, scheduler, registry, credential,
or provider authority. Existing private seven-file wrapper/manifest stays owned by F.
Only an operator-approved local F actor may invoke the fixed native release
selection entry. Its marker is not execution authority.
"""
from pathlib import Path
import os

from tools import devflow_mcp_release_manager as release
from tools import local_autorunner_source_publisher as formal

REPO = "kinoko34077/execution-coordinator"
REPO_ID = 1389535500
ORIGINS = frozenset(
    "https://github.com/" + REPO + suffix for suffix in ("", ".git")
) | {"git@github.com:" + REPO + ".git"}
POLICY = "packages/kinotch-time-policy/src/kinotch_time_policy/"
NATIVE_PATHS = (
    ".github/workflows/deepseek-transport-preflight.yml",
    "scripts/deepseek_issue_gateway.py", "scripts/deepseek_queue.py",
    *(POLICY + name + ".py" for name in (
        "__init__", "acquisition", "bundle_candidate", "bundled", "bundled_data",
        "calendar", "deepseek_pricing", "evidence", "holidays", "official",
        "refresh_candidate", "runtime", "sources", "storage",
    )),
)


def ec_ci(gh: Path, sha: str) -> None:
    release.github_gate(gh, sha, repository=REPO, workflow_name="verify.yml",
                        required_checks=frozenset({"verify"}))


def reviewed_merge(repo: Path, sha: str, gh: Path, readers) -> dict:
    return formal.reviewed_merge(repo, sha, gh, readers, repository=REPO,
                                 repository_id=REPO_ID, fixed_owner=162, ci_gate=ec_ci)


def native_bytes(root: Path, repo: Path, sha: str) -> dict[str, bytes]:
    result = {}
    for path in NATIVE_PATHS:
        file = formal._fixed_file(root / path, Path(path).name)
        data = file.read_bytes()
        formal.require(data == formal.git_bytes(repo, "show", sha + ":" + path),
                       "DS native closure does not match known canonical base")
        result[path] = data
    return result


def prepare(*, repo: Path, baseline: str, current: Path, destination: Path,
            gh: Path, readers) -> dict:
    """Prepare only the same seventeen native files; no active marker effect.

    Existing F must independently own the baseline and private seven files,
    and choose/install the returned immutable tree under its admitted root.
    No-change skips Owner/review/CI. An invalid candidate stays unselected.
    """
    baseline = release.validate_sha(baseline)
    formal.require(destination.is_dir() and not any(destination.iterdir()),
                   "destination must be empty")
    latest = release.trusted_main(repo, gh, active_sha=baseline,
                                  repository=REPO, origin_urls=ORIGINS)
    prior = native_bytes(current, repo, baseline)
    next_bytes = {path: formal.git_bytes(repo, "show", latest + ":" + path)
                  for path in NATIVE_PATHS}
    if prior == next_bytes:
        return {"status": "UP_TO_DATE", "sha": baseline}
    formal.require(baseline in formal.git(repo, "rev-list", "--first-parent", latest).splitlines(),
                   "DS baseline not on main first-parent history")
    commits = formal.git(repo, "log", "--first-parent", "--full-history", "--reverse",
                         "--format=%H", f"{baseline}..{latest}", "--", *NATIVE_PATHS).splitlines()
    formal.require(bool(commits), "DS native source changes unavailable")
    proofs = [reviewed_merge(repo, release.validate_sha(sha), gh, readers) for sha in commits]
    selected = proofs[-1]["sha"]
    # Existing archive rejects symlinks. Check path set and exact bytes before
    # the caller may choose the stage. Never include private source or tests.
    release.source_archive(repo, selected, destination, paths=NATIVE_PATHS)
    staged = native_bytes(destination, repo, selected)
    formal.require(staged == next_bytes, "DS native stage does not reconstruct latest")
    actual = {p.relative_to(destination).as_posix() for p in destination.rglob("*") if p.is_file()}
    formal.require(actual == set(NATIVE_PATHS), "DS native stage includes unexpected files")
    return {"status": "PREPARED", "sha": selected, "proofs": proofs,
            "tree_sha256": release.release_tree_digest(destination)}



# The existing F actor may call this fixed source-only entry once per
# maintenance tick after an operator authorizes its private root and fallback.
# This does not grant native wake, paid effect, or F scope authority.
ROOT_NAME = "ds-native-reviewed-releases"


def private_tree(root: Path) -> dict:
    import hashlib
    import stat
    formal.require(root.is_absolute() and root.resolve() == root and root.is_dir(),
                   "DS native tree unavailable")
    actual = {p.relative_to(root).as_posix() for p in root.rglob("*")
              if not p.is_dir() or p.is_symlink()}
    formal.require(actual == set(NATIVE_PATHS), "DS native tree scope mismatch")
    files = {}
    for rel in NATIVE_PATHS:
        path = formal._fixed_file(root / rel, Path(rel).name)
        info = path.lstat()
        formal.require(info.st_uid == os.getuid() and not stat.S_IMODE(info.st_mode) & 0o077,
                       "DS native file is not private")
        data = path.read_bytes()
        files[rel] = {"blob": hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest(),
                      "sha256": hashlib.sha256(data).hexdigest()}
    return files


def selected(root: Path, fallback: Path, fallback_sha: str, fallback_digest: str) -> dict:
    # Caller holds the existing release lock. Cite the checked snapshot to
    # the private F collector, which still verifies and captures each file.
    state = release.read_marker(root)
    formal.require(not release.rollback_pending(root), "DS rollback selection is pending")
    if state is None:
        formal.require(release.release_tree_digest(fallback) == fallback_digest,
                       "DS fallback mismatch")
        return {"source": "FIXED_FALLBACK", "accepted_head": fallback_sha,
                "files": private_tree(fallback), "tree_sha256": fallback_digest}
    release.require_integrity(root, state["sha"], state["tree_sha256"])
    tree = root / "releases" / state["sha"]
    return {"source": "VERIFIED_RELEASE", "accepted_head": state["sha"],
            "files": private_tree(tree), "tree_sha256": state["tree_sha256"]}


def check(*, root: Path, repo: Path, fallback: Path, fallback_sha: str,
          fallback_digest: str, gh: Path, readers) -> dict:
    import tempfile
    # One shared atomic release marker/lock. No additional persistent state.
    with release.release_lock(root):
        previous = selected(root, fallback, fallback_sha, fallback_digest)
        if release.updates_held(root) or release.rollback_pending(root):
            return {**previous, "update_status": "HELD"}
        marker = release.read_marker(root)
        current = (root / "releases" / marker["sha"]) if marker else fallback
        try:
            with tempfile.TemporaryDirectory(prefix=".native-", dir=root) as temp:
                stage = Path(temp) / "native"
                stage.mkdir(mode=0o700)
                result = prepare(repo=repo, baseline=previous["accepted_head"],
                                 current=current, destination=stage, gh=gh, readers=readers)
                if result["status"] == "UP_TO_DATE":
                    return {**previous, "update_status": "UP_TO_DATE"}
                # Existing F get_exact requires owner-only files. Git archive
                # was extracted into a private scratch tree under umask 077.
                private_tree(stage)
                sha, digest = result["sha"], result["tree_sha256"]
                (root / "releases").mkdir(mode=0o700, exist_ok=True)
                release.install_verified_release(root, sha, stage, digest)
                release.require_integrity(root, sha, digest)
            release.write_marker(root, sha, marker["sha"] if marker else None,
                                 tree_sha256=digest,
                                 previous_tree_sha256=marker["tree_sha256"] if marker else None)
            return {**selected(root, fallback, fallback_sha, fallback_digest),
                    "update_status": "ACTIVATED", "proofs": result["proofs"]}
        except Exception:
            # Do not select unverified bytes or retry an uncertain effect.
            # Only return a fresh valid selection if it can still be checked.
            return {**selected(root, fallback, fallback_sha, fallback_digest),
                    "update_status": "HELD"}


def main(argv=None):
    import argparse
    import json
    import shutil
    import stat
    import sys
    from tools.local_github_owner_observation import observe_local_owner_account
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=("check", "status", "rollback", "resume"))
    for name in ("root", "repo", "fallback"):
        p.add_argument("--" + name, type=Path, required=True)
    p.add_argument("--fallback-sha", required=True)
    p.add_argument("--fallback-tree-sha256", required=True)
    a = p.parse_args(argv)
    os.umask(0o077)  # Fixed CLI child only; private F collector requires owner-only bytes.
    try:
        root = a.root
        info = root.lstat()
        formal.require(root.is_absolute() and root.resolve() == root and root.name == ROOT_NAME
                       and stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
                       and not stat.S_IMODE(info.st_mode) & 0o077, "unapproved DS native root")
        for child in ("active.json", "releases", "rollback.epoch", "updates.hold", ".manager.lock"):
            formal.require(not (root / child).is_symlink(), "redirected DS release entry")
        fallback_sha = release.validate_sha(a.fallback_sha)
        digest = release.validate_digest(a.fallback_tree_sha256)
        formal.require(release.release_tree_digest(a.fallback) == digest, "DS fallback mismatch")
        private_tree(a.fallback)
        if a.mode == "status":
            with release.release_lock(root):
                print(json.dumps(selected(root, a.fallback, fallback_sha, digest)))
            return 0
        if a.mode == "rollback":
            print(release.rollback(root, a.fallback / NATIVE_PATHS[1],
                                   check_entrypoint=lambda r, sha: private_tree(r / "releases" / sha)))
            return 0
        if a.mode == "resume":
            print(release.resume_updates(root, a.fallback / NATIVE_PATHS[1]))
            return 0
        formal.require(observe_local_owner_account().status == "OWNER_ACCOUNT_OBSERVED",
                       "existing local owner account unavailable")
        gh = shutil.which("gh")
        formal.require(bool(gh), "existing gh unavailable")
        result = check(root=root, repo=a.repo, fallback=a.fallback, fallback_sha=fallback_sha,
                       fallback_digest=digest, gh=Path(gh), readers=formal.review._github_source_readers())
        print(json.dumps(result, separators=(",", ":")))
        return 0
    except Exception:
        print("DS native source selection held; no new source authorized.", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
