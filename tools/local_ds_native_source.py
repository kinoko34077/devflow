"""Fixed public DS-native source preparation for the existing F closure.

No execution, publication, scheduler, registry, credential, or provider
authority. Existing private seven-file wrapper/manifest stays owned by F.
The approved local selector, not this helper, owns its atomic adoption.
"""
from pathlib import Path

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

