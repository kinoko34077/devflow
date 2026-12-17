"""One fixed, operator-selected PR verification outside GitHub Actions.

Source-only local job entry. The protected launcher owns the policy digest and
paths, and must supply an approved source/version and resource envelope. This
does not register a job, authenticate a remote issuer, grant Private access,
authorize a merge, publish a Check, or establish native-CI equivalence.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tarfile
import tempfile
from urllib.parse import parse_qs, urlsplit

from tools.ci_local_python import (PythonVerifyRecipe, run_python_verify,
                                   snapshot_host_profile, host_profile_files,
                                   canonical_step_selection)
from tools.ci_local_package import FixedPackage, package_files, stage_fixed_package
from tools.ci_github_evidence import ExecutionInputs, measure_execution_input_files, measure_input_group
from tools.devflow_mcp_core import GitHubReader
from tools.github_http_boundary import require_github_api_url
from tools.github_issue_trust import is_trusted_principal
from tools.safe_dispatch_contract import parse_json_object
from tools import local_autorunner

_OWNER = "kinoko34077"
_REPO = re.compile(r"kinoko34077/[a-z0-9][a-z0-9_.-]{0,99}\Z")
_SHA = re.compile(r"[0-9a-f]{40}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_VERSION = re.compile(r"3\.[0-9]+\.[0-9]+\Z")
_MODULE = re.compile(r"[A-Za-z_][A-Za-z_0-9]*(?:\.[A-Za-z_][A-Za-z_0-9]*)*\Z")
_ROOT = re.compile(r"[A-Za-z0-9_.-]{1,100}\Z")
_FULL_GUARANTEE = "fixed-local-stdlib-git.v1"
_PROJECTED_GUARANTEE = "fixed-local-stdlib-git-projection.v1"
_UNIT_GUARANTEE = "fixed-local-stdlib-unit.v1"
_PACKAGE_GUARANTEE = "fixed-local-python-package.v1"
_PACKAGE_PROJECTED_GUARANTEE = "fixed-local-python-package-projection.v1"
_MAX_ARCHIVE = 128 * 1024**2
_MAX_JSON = 16 * 1024**2
_GH = "/usr/bin/gh"
_GIT = "/usr/bin/git"


class JobError(ValueError):
    """Finite, non-secret error code."""


def _match(pattern, value):
    return type(value) is str and pattern.fullmatch(value) is not None


def _positive(value):
    return type(value) is int and value > 0


def _obj(value):
    return value if type(value) is dict else {}


def _private_dir(path: Path) -> Path:
    try:
        info = path.lstat()
        if (not path.is_absolute() or path.resolve(strict=True) != path
                or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) & 0o077):
            raise JobError("PRIVATE_DIRECTORY_REQUIRED")
    except (OSError, RuntimeError):
        raise JobError("PRIVATE_DIRECTORY_REQUIRED") from None
    return path


def _private_open(path: Path, max_bytes: int):
    _private_dir(path.parent)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) & 0o077 or not 0 < info.st_size <= max_bytes):
            raise JobError("PRIVATE_FILE_INVALID")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


@dataclass(frozen=True)
class RuntimeAsset:
    version: str
    archive: Path
    sha256: str


@dataclass(frozen=True)
class Policy:
    repository: str
    repository_id: int
    private: bool
    pr: int
    head: str
    recipe: PythonVerifyRecipe
    assets: tuple[RuntimeAsset, ...]
    digest: str
    source_roots: tuple[str, ...] = ()
    package_commit: str | None = None
    package_policy: bytes | None = None


def guarantee(policy: Policy) -> str:
    if policy.package_commit is not None:
        return _PACKAGE_PROJECTED_GUARANTEE if policy.source_roots else _PACKAGE_GUARANTEE
    if policy.recipe.cli_module is None:
        return _UNIT_GUARANTEE
    return _PROJECTED_GUARANTEE if policy.source_roots else _FULL_GUARANTEE


@dataclass(frozen=True)
class Snapshot:
    head: str
    base: str


def parse_policy(raw: bytes, expected_sha256: str) -> Policy:
    if (not _match(_SHA256, expected_sha256)
            or hashlib.sha256(raw).hexdigest() != expected_sha256):
        raise JobError("POLICY_DIGEST_MISMATCH")
    obj = parse_json_object(raw.decode("utf-8"), max_bytes=8192)
    keys = {"schema", "repository", "repository_id", "private", "pr", "head",
            "workflow_blob", "cli_module", "runtime_assets"}
    repo = obj.get("repository")
    schema = obj.get("schema")
    package_recipe = schema == "local-python-pr-job.v4"
    roots = obj.get("source_roots") if schema == "local-python-pr-job.v2" or package_recipe else []
    if package_recipe:
        keys.update(("package_commit", "package_policy"))
        if (obj.get("private") is not True or not _match(_SHA, obj.get("package_commit"))
                or type(obj.get("package_policy")) is not str
                or not 0 < len(obj["package_policy"].encode("utf-8")) <= 4096):
            raise JobError("PACKAGE_POLICY_INVALID")
    if schema == "local-python-pr-job.v2" or package_recipe:
        keys.add("source_roots")
        if (obj.get("private") is not True or type(roots) is not list
                or not (package_recipe and roots == [] or 3 <= len(roots) <= 64)
                or not all(_match(_ROOT, root) and root not in (".", "..", ".git") for root in roots)
                or roots != sorted(set(roots))
                or (roots != [] or not package_recipe) and not {".github", "src", "tests"} <= set(roots)):
            raise JobError("PROJECTION_SCOPE_INVALID")
    unit_only = schema == "local-python-pr-job.v3"
    if unit_only and (obj.get("private") is not True or obj.get("cli_module") is not None):
        raise JobError("UNIT_RECIPE_INVALID")
    if (set(obj) != keys or schema not in ("local-python-pr-job.v1", "local-python-pr-job.v2", "local-python-pr-job.v3", "local-python-pr-job.v4")
            or not _match(_REPO, repo) or ".." in repo or repo.endswith(".git")
            or not _positive(obj["repository_id"]) or type(obj["private"]) is not bool
            or not _positive(obj["pr"]) or not _match(_SHA, obj["head"])
            or not _match(_SHA, obj["workflow_blob"])
            or (not unit_only and not _match(_MODULE, obj["cli_module"]))):
        raise JobError("POLICY_INVALID")
    assets = obj["runtime_assets"]
    if type(assets) is not list or not 1 <= len(assets) <= 3:
        raise JobError("POLICY_INVALID")
    parsed = []
    for item in assets:
        if (type(item) is not dict or set(item) != {"version", "archive", "sha256"}
                or not _match(_VERSION, item["version"]) or not _match(_SHA256, item["sha256"])
                or type(item["archive"]) is not str or not Path(item["archive"]).is_absolute()
                or Path(item["archive"]).suffixes[-2:] != [".tar", ".gz"]):
            raise JobError("RUNTIME_ASSET_INVALID")
        parsed.append(RuntimeAsset(item["version"], Path(item["archive"]), item["sha256"]))
    versions = tuple(a.version for a in parsed)
    if len(set(versions)) != len(versions):
        raise JobError("POLICY_INVALID")
    recipe = PythonVerifyRecipe(obj["workflow_blob"], versions, obj["cli_module"])
    return Policy(repo, obj["repository_id"], obj["private"], obj["pr"], obj["head"],
                  recipe, tuple(parsed), expected_sha256, tuple(roots),
                  obj["package_commit"] if package_recipe else None,
                  obj["package_policy"].encode("utf-8") if package_recipe else None)


def _host_env():
    # Use only the existing native gh session/config or already supplied token.
    # Git configuration injection and credential logging are not inherited.
    allowed = ("HOME", "XDG_CONFIG_HOME", "GH_CONFIG_DIR", "GH_TOKEN", "GITHUB_TOKEN")
    env = {k: os.environ[k] for k in allowed if k in os.environ}
    env.update(PATH="/usr/bin:/bin", GH_PROMPT_DISABLED="1",
               GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null",
               GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1")
    return env


def _native_get(policy: Policy, url: str, _headers=None) -> dict:
    require_github_api_url(url)
    parts = urlsplit(url)
    allowed = f"/repos/{policy.repository}"
    if (parts.query or not (parts.path == "/user" or
            parts.path == allowed + f"/pulls/{policy.pr}" or
            parts.path == allowed + "/branches/main" or
            re.fullmatch(re.escape(allowed) + r"/compare/[0-9a-f]{40}\.\.\.[0-9a-f]{40}", parts.path))):
        raise JobError("NATIVE_READ_SCOPE_DENIED")
    return _native_json(parts.path.lstrip("/"))


def _native_json(endpoint: str, *, error: str = "NATIVE_READ_UNAVAILABLE") -> dict:
    """Existing host gh GET transport, after the caller's closed scope check."""
    proc = subprocess.run(
        [_GH, "api", "--hostname", "github.com", "--method", "GET",
         "-H", "Accept: application/vnd.github+json", endpoint],
        env=_host_env(), stdin=subprocess.DEVNULL, capture_output=True,
        timeout=30, check=False,
    )
    if proc.returncode or len(proc.stdout) > _MAX_JSON:
        raise JobError(error)
    return parse_json_object(proc.stdout.decode("utf-8"), max_bytes=_MAX_JSON)


def _package_native_get(pin: str, url: str, _headers=None) -> dict:
    """Read only the existing resolver's fixed public source evidence.

    Reuse the authenticated owner-host gh session, not an anonymous REST
    allowance or a token extracted into Python. The candidate sees neither.
    """
    require_github_api_url(url)
    parts = urlsplit(url)
    prefix = "/repos/kinoko34077/devflow/"
    if not _match(_SHA, pin) or not parts.path.startswith(prefix) or parts.fragment:
        raise JobError("PACKAGE_NATIVE_READ_SCOPE_DENIED")
    suffix = parts.path[len(prefix):]
    try:
        query = parse_qs(parts.query, strict_parsing=True, keep_blank_values=True)
    except ValueError:
        raise JobError("PACKAGE_NATIVE_READ_SCOPE_DENIED") from None
    if re.fullmatch(r"actions/workflows/[1-9][0-9]*/runs", suffix):
        allowed = (set(query) == {"head_sha", "event", "branch", "per_page"}
                   and query["head_sha"] == [pin] and query["event"] == ["push"]
                   and query["per_page"] == ["100"]
                   and len(query["branch"]) == 1 and 0 < len(query["branch"][0]) <= 255)
    elif re.fullmatch(r"actions/runs/[1-9][0-9]*/jobs", suffix):
        allowed = query == {"filter": ["latest"], "per_page": ["100"]}
    elif re.fullmatch(r"actions/runs/[1-9][0-9]*", suffix) or suffix == "git/commits/" + pin:
        allowed = not parts.query
    else:
        allowed = False
    if not allowed:
        raise JobError("PACKAGE_NATIVE_READ_SCOPE_DENIED")
    return _native_json(parts.path.lstrip("/") + ("?" + parts.query if parts.query else ""))


def _owner(user):
    return (type(user) is dict and is_trusted_principal({"user": user})
            and user.get("login") == _OWNER and user.get("type") == "User")


def _repo_matches(value, policy: Policy):
    repo = _obj(value)
    return (repo.get("full_name") == policy.repository
            and _positive(repo.get("id")) and repo["id"] == policy.repository_id
            and repo.get("private") is policy.private and _owner(repo.get("owner")))


def read_snapshot(reader, policy: Policy) -> Snapshot:
    pr = reader.get_pull_request(policy.repository, policy.pr)
    base, head = _obj(pr.get("base")), _obj(pr.get("head"))
    if (pr.get("html_url") != f"https://github.com/{policy.repository}/pull/{policy.pr}"
            or not _positive(pr.get("number")) or pr["number"] != policy.pr
            or pr.get("state") != "open" or pr.get("merged") is not False
            or not _owner(pr.get("user"))
            or not _repo_matches(base.get("repo"), policy)
            or not _repo_matches(head.get("repo"), policy)
            or base.get("ref") != "main" or _obj(base.get("repo")).get("default_branch") != "main"
            or head.get("sha") != policy.head):
        raise JobError("PR_SCOPE_OR_HEAD_CHANGED")
    # The PR base snapshot / synthetic merge ref can be stale. Use the
    # authenticated current target branch, not the embedded base SHA.
    current = reader.get_branch_head(policy.repository, "main")
    if not _match(_SHA, current):
        raise JobError("LIVE_BASE_UNKNOWN")
    return Snapshot(policy.head, current)


def _merge_base(policy: Policy, snapshot: Snapshot, get):
    result = get(f"https://api.github.com/repos/{policy.repository}/compare/"
                 f"{snapshot.base}...{snapshot.head}")
    ancestor = _obj(result.get("merge_base_commit")).get("sha")
    if (_obj(result.get("base_commit")).get("sha") != snapshot.base
            or not _match(_SHA, ancestor)):
        raise JobError("MERGE_BASE_UNVERIFIED")
    return ancestor


def _git(repo: Path, *args, timeout=90, input_bytes=None):
    proc = subprocess.run(
        [_GIT, "--no-replace-objects", "-c", "core.hooksPath=/dev/null",
         "-c", "http.followRedirects=false", "-C", str(repo), *args],
        env=_host_env(), capture_output=True, timeout=timeout, check=False,
        **({"stdin": subprocess.DEVNULL} if input_bytes is None else {"input": input_bytes}),
    )
    if proc.returncode:
        raise JobError("GIT_STEP_FAILED")
    return proc.stdout


def _object_sha(raw):
    value = raw.decode("ascii").strip()
    if not _match(_SHA, value):
        raise JobError("GIT_IDENTITY_INVALID")
    return value


def project_candidate_tree(git_repo: Path, tree: str, roots: tuple[str, ...]) -> str:
    """Construct exactly the tree visible to a separately scoped guarantee.

    Full-tree verification is the default. A protected projection policy
    positively enumerates top-level entries, never a candidate path-ignore
    rule. Git supplies the object IDs and modes; the existing materialized
    tree verifier checks every file before and after isolated execution.
    """
    if not roots:
        return tree
    if (not _match(_SHA, tree) or _git(git_repo, "cat-file", "-t", tree) != b"tree\n"
            or roots != tuple(sorted(set(roots)))
            or not all(_match(_ROOT, r) and r not in (".", "..", ".git") for r in roots)
            or not {".github", "src", "tests"} <= set(roots)):
        raise JobError("PROJECTION_SCOPE_INVALID")
    records = _git(git_repo, "ls-tree", "-z", tree).split(b"\0")
    selected = {}
    required = {root.encode("ascii") for root in roots}
    for record in records:
        if not record:
            continue
        meta, name = record.split(b"\t", 1)
        if name in required:
            mode, kind, sha = meta.split()
            if ((mode, kind) not in ((b"040000", b"tree"), (b"100644", b"blob"),
                                    (b"100755", b"blob")) or not _match(_SHA, sha.decode("ascii"))
                    or name in selected):
                raise JobError("PROJECTION_ENTRY_UNSUPPORTED")
            if name in (b".github", b"src", b"tests") and kind != b"tree":
                raise JobError("PROJECTION_ENTRY_UNSUPPORTED")
            selected[name] = record
    if set(selected) != required:
        raise JobError("PROJECTION_ROOT_MISSING")
    return _object_sha(_git(git_repo, "mktree", "-z",
                           input_bytes=b"".join(selected[name]+b"\0" for name in sorted(selected))))


def assemble_candidate(git_repo: Path, source: Path, snapshot: Snapshot, merge_base: str,
                       roots: tuple[str, ...] = ()) -> str:
    for sha in (snapshot.base, snapshot.head, merge_base):
        if not _match(_SHA, sha) or _object_sha(_git(git_repo, "rev-parse", sha + "^{commit}")) != sha:
            raise JobError("FETCHED_COMMIT_MISMATCH")
    tree = _object_sha(_git(git_repo, "merge-tree", "--write-tree",
                            "--merge-base=" + merge_base, snapshot.base, snapshot.head))
    tree = project_candidate_tree(git_repo, tree, roots)
    _git(git_repo, "read-tree", tree)
    _git(git_repo, "checkout-index", "--all", "--prefix=" + str(source) + "/")
    return tree


def _materialize(policy, snapshot, merge_base, directory):
    repo, source = directory / "git", directory / "candidate"
    repo.mkdir()
    source.mkdir()
    _git(repo, "init", "-q", "--template=")
    _git(repo, "-c", "credential.helper=", "-c", "credential.helper=!/usr/bin/gh auth git-credential",
         "-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
         "fetch", "--no-tags", "--no-recurse-submodules", "--depth=1",
         f"https://github.com/{policy.repository}.git",
         *dict.fromkeys((snapshot.base, snapshot.head, merge_base)), timeout=180)
    return repo, source, assemble_candidate(repo, source, snapshot, merge_base, policy.source_roots)


def _runtime(asset: RuntimeAsset, directory: Path) -> Path:
    # Copy and verify the archive bytes, then extract that same private copy.
    # No network or candidate-provided dependencies at runtime.
    target = directory / asset.version
    target.mkdir()
    copy = target / "runtime.tar.gz"
    digest, size = hashlib.sha256(), 0
    with _private_open(asset.archive, _MAX_ARCHIVE) as src, copy.open("xb") as dst:
        while chunk := src.read(1024**2):
            size += len(chunk)
            if size > _MAX_ARCHIVE:
                raise JobError("RUNTIME_ASSET_TOO_LARGE")
            digest.update(chunk)
            dst.write(chunk)
    if digest.hexdigest() != asset.sha256:
        raise JobError("RUNTIME_ASSET_DIGEST_MISMATCH")
    with tarfile.open(copy, "r:gz") as archive:
        archive.extractall(target, filter="data")
    copy.unlink()
    return target / "python"


def observe_snapshot(policy: Policy) -> Snapshot:
    get = lambda url, headers=None: _native_get(policy, url, headers)
    if not _owner(get("https://api.github.com/user")):
        raise JobError("LOCAL_OWNER_UNVERIFIED")
    return read_snapshot(GitHubReader(transport=get), policy)


def _local_recipe_files(policy: Policy | None = None) -> dict[str, Path]:
    module_dir = Path(__file__).resolve().parent
    files = {"adapter": module_dir / "ci_local_python.py",
             "entry": module_dir / "ci_local_pr_job.py",
             "measurement": module_dir / "ci_github_evidence.py"}
    if policy is not None and policy.package_commit is not None:
        files.update({"package": module_dir / "ci_local_package.py",
                      "reference": module_dir / "reference_host_policy.py"})
    return files


def _stage_policy_package(policy: Policy, directory: Path) -> FixedPackage | None:
    if policy.package_commit is None:
        return None
    # The outer approved policy digest binds the complete inner source policy.
    # Use the existing fixed-reference reader for public native evidence.
    raw = policy.package_policy
    if type(raw) is not bytes:
        raise JobError("PACKAGE_POLICY_INVALID")
    reader = GitHubReader(transport=lambda url, headers=None:
                          _package_native_get(policy.package_commit, url, headers))
    return stage_fixed_package(reader, approved_policy=raw,
                               approved_digest=hashlib.sha256(raw).hexdigest(),
                               commit=policy.package_commit, work_root=directory)


def _local_input_measurement(tree: str, policy: Policy, host_root: Path, directory: Path,
                             fixed_package: FixedPackage | None = None):
    """Measure the fixed local guarantee, not a GitHub hosted-image guarantee.

    The candidate cannot choose the mount set, archive digests, recipe or
    policy. The OS kernel and trusted launcher are the local trust base.
    """
    # These are produced by the protected caller after the archives have
    # been checked and extracted. Do not use a candidate-generated manifest.
    dependency = directory / "verified-runtime-supply.json"
    environment = directory / "local-platform.json"
    contract = directory / "local-recipe-policy.json"
    dependency_files = {}
    package_identity = {}
    if policy.package_commit is not None:
        if (type(fixed_package) is not FixedPackage or fixed_package.commit != policy.package_commit
                or type(policy.package_policy) is not bytes):
            raise JobError("PACKAGE_INPUT_MISMATCH")
        dependency_files = {"fixed-package/" + name: path
                            for name, path in package_files(fixed_package).items()}
        package_identity = {"fixed_package": {
            "commit": fixed_package.commit, "tree": fixed_package.tree_sha,
            "blobs": dict(fixed_package.blobs),
            "source_policy_sha256": hashlib.sha256(policy.package_policy).hexdigest()}}
    elif fixed_package is not None:
        raise JobError("PACKAGE_INPUT_MISMATCH")
    manifests = (
        (dependency, {"schema": "verified-python-archives.v1",
                      "assets": {a.version: a.sha256 for a in policy.assets}, **package_identity}),
        (environment, {"schema": "fixed-local-linux-x86-64.v1",
                       "kernel": list(os.uname())[:1] + [os.uname().release, os.uname().machine]}),
        (contract, {"schema": guarantee(policy), "recipe": asdict(policy.recipe),
                    **({"source_roots": list(policy.source_roots)} if policy.source_roots else {})}),
    )
    for path, value in manifests:
        raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
        if path.exists():
            if path.read_bytes() != raw:
                raise JobError("LOCAL_INPUT_MANIFEST_CHANGED")
        else:
            with path.open("xb") as f:
                f.write(raw)
            path.chmod(0o400)
    env = host_profile_files(host_root)
    env.update({"launcher/bwrap": Path("/usr/bin/bwrap").resolve(strict=True),
                "launcher/prlimit": Path("/usr/bin/prlimit").resolve(strict=True),
                "platform.json": environment})
    return measure_execution_input_files(
        tree,
        recipe=_local_recipe_files(policy),
        environment=env,
        dependencies={"verified-archives": dependency, **dependency_files},
        policy={"fixed-recipe": contract},
    )


def _native_read(policy: Policy, suffix: str) -> dict:
    """Read-only native status, with fixed suffixes built below, not request URLs."""
    return _native_json(f"repos/{policy.repository}/{suffix}",
                        error="NATIVE_CI_STATUS_UNAVAILABLE")


def native_route_inactive(policy: Policy) -> bool:
    """Do not start fallback over an active/successful or started native test.

    This observes current native execution state only, not current quota or
    permission to select a fallback automatically. The fixed local route is
    already selected by the protected, authorized caller.
    """
    suffix=f"actions/workflows/verify.yml/runs?head_sha={policy.head}&event=pull_request&per_page=100"
    try:
        packet=_native_read(policy,suffix)
        runs=packet.get("workflow_runs")
        if (type(runs) is not list or not runs
                or type(packet.get("total_count")) is not int or packet["total_count"]!=len(runs)):
            return False
        if any(type(r) is not dict or r.get("head_sha")!=policy.head
               or r.get("event")!="pull_request" or r.get("path")!=".github/workflows/verify.yml"
               or not _repo_matches(r.get("repository"),policy)
               or not _positive(r.get("id")) or not _positive(r.get("run_number"))
               or not _positive(r.get("run_attempt"))
               or r.get("status")!="completed"
               for r in runs):
            return False
        latest=max(runs,key=lambda r:r["run_number"])
        if latest.get("conclusion")!="failure":
            return False
        ident=latest["id"]
        jobs=_native_read(policy,f"actions/runs/{ident}/jobs?filter=latest&per_page=100")
        rows=jobs.get("jobs")
        if (type(rows) is not list or not rows or type(jobs.get("total_count")) is not int
                or jobs["total_count"]!=len(rows)):
            return False
        if any(type(r) is not dict or not _positive(r.get("id"))
               or r.get("run_id")!=ident or r.get("head_sha")!=policy.head
               or r.get("run_attempt")!=latest["run_attempt"]
               or r.get("status")!="completed" or r.get("conclusion") not in ("failure","cancelled")
               or "runner_id" not in r or r["runner_id"] not in (None,0)
               or "runner_name" not in r or r["runner_name"] not in (None,"")
               or r.get("steps")!=[]
               for r in rows) or not any(r["conclusion"]=="failure" for r in rows):
            return False
        # Re-list the current head after jobs to detect a recovery/new attempt.
        return _native_read(policy,suffix)==packet
    except (ValueError,TypeError,KeyError,OSError,RuntimeError,subprocess.SubprocessError):
        return False


@dataclass(frozen=True)
class RetrySelection:
    """Protected one-shot selection from a complete prior failed suite."""
    attempt: str
    witness_sha256: str
    steps: tuple[tuple[str, str], ...]


def validated_retry(policy: Policy, retry: RetrySelection) -> RetrySelection:
    if (type(retry) is not RetrySelection
            or not all(_match(_SHA256, v) for v in (retry.attempt, retry.witness_sha256))):
        raise JobError("RETRY_WITNESS_INVALID")
    steps = canonical_step_selection(policy.recipe, retry.steps)
    if retry.steps is None or len(steps) == len(canonical_step_selection(policy.recipe, None)):
        raise JobError("RETRY_REQUIRES_PROPER_SUBSET")
    return RetrySelection(retry.attempt, retry.witness_sha256, steps)


def validate_retry_origin(policy: Policy, retry: RetrySelection, receipt_dir: Path,
                          expected_inputs_sha256: str) -> None:
    """Recheck the pinned immutable origin; registration checked the runner state.

    AutoRunner holds its lock during child execution. Do not acquire it here.
    This is not a new admission authority: only the protected launcher may
    supply the independently observed witness and registered selection.
    """
    retry = validated_retry(policy, retry)
    with _private_open(receipt_dir / (retry.attempt + ".json"), _MAX_JSON) as stream:
        raw = stream.read(_MAX_JSON + 1)
    if hashlib.sha256(raw).hexdigest() != retry.witness_sha256:
        raise JobError("RETRY_WITNESS_DIGEST_MISMATCH")
    origin = parse_json_object(raw.decode("utf-8"), max_bytes=_MAX_JSON)
    if (origin.get("schema") != "local-ci-measurement.v3"
            or origin.get("policy_sha256") != policy.digest
            or origin.get("guarantee") != guarantee(policy)
            or origin.get("repository") != policy.repository
            or type(origin.get("repository_id")) is not int
            or origin["repository_id"] != policy.repository_id
            or type(origin.get("pr")) is not int or origin["pr"] != policy.pr
            or origin.get("head") != policy.head
            or any(origin.get(k) is not False for k in
                   ("native_ci", "can_authorize_merge", "trusted_collector"))
            or input_identity(ExecutionInputs(**origin["local_execution_inputs"]))
               != expected_inputs_sha256):
        raise JobError("RETRY_ORIGIN_SCOPE_MISMATCH")
    measurement = origin["measurement"]
    rows = measurement["steps"]
    expected = canonical_step_selection(policy.recipe, None)
    if (measurement.get("all_steps_success") is not False
            or type(rows) is not list or len(rows) != len(expected)
            or any(type(row) is not dict or (row.get("version"), row.get("step")) != pair
                   or type(row.get("exit_code")) is not int
                   for row, pair in zip(rows, expected))
            or tuple(pair for row, pair in zip(rows, expected) if row["exit_code"] != 0)
               != retry.steps):
        raise JobError("RETRY_ORIGIN_STEPS_MISMATCH")


def run_job(policy: Policy, work_root: Path, *, expected_base: str | None = None,
            expected_recipe_sha256: str | None = None,
            expected_inputs_sha256: str | None = None, failure_sink=None,
            retry: RetrySelection | None = None, retry_receipt_dir: Path | None = None) -> dict:
    if retry is not None:
        retry = validated_retry(policy, retry)
        if not policy.private or retry_receipt_dir is None or expected_inputs_sha256 is None:
            raise JobError("RETRY_PROTECTED_INPUTS_REQUIRED")
        validate_retry_origin(policy, retry, retry_receipt_dir, expected_inputs_sha256)
    elif retry_receipt_dir is not None:
        raise JobError("RETRY_ORIGIN_WITHOUT_SELECTION")
    if os.name != "posix" or os.geteuid() == 0:
        raise JobError("UNSUPPORTED_HOST")
    _private_dir(work_root)
    if expected_recipe_sha256 is not None and (
            not _match(_SHA256, expected_recipe_sha256)
            or measure_input_group(_local_recipe_files(policy)) != expected_recipe_sha256):
        raise JobError("REQUEST_RECIPE_CHANGED")
    if expected_inputs_sha256 is not None and not _match(_SHA256, expected_inputs_sha256):
        raise JobError("REQUEST_INPUTS_INVALID")
    get = lambda url, headers=None: _native_get(policy, url, headers)
    reader = GitHubReader(transport=get)
    if not _owner(get("https://api.github.com/user")):
        raise JobError("LOCAL_OWNER_UNVERIFIED")
    before = read_snapshot(reader, policy)
    if expected_base is not None and before.base != expected_base:
        raise JobError("REQUEST_BASE_CHANGED")
    ancestor = _merge_base(policy, before, get)
    with tempfile.TemporaryDirectory(prefix="local-ci-", dir=work_root) as name:
        directory = Path(name)
        git_repo, source, tree = _materialize(policy, before, ancestor, directory)
        runtimes = {a.version: _runtime(a, directory) for a in policy.assets}
        host_root = snapshot_host_profile(directory / "host-profile")
        fixed_package = _stage_policy_package(policy, directory)
        inputs = _local_input_measurement(tree, policy, host_root, directory, fixed_package)
        if expected_recipe_sha256 is not None and inputs.recipe_sha256 != expected_recipe_sha256:
            raise JobError("REQUEST_RECIPE_CHANGED")
        if expected_inputs_sha256 is not None and input_identity(inputs) != expected_inputs_sha256:
            raise JobError("REQUEST_INPUTS_CHANGED")
        if (expected_inputs_sha256 is not None and policy.private
                and not native_route_inactive(policy)):
            raise JobError("NATIVE_ROUTE_ACTIVE_OR_UNKNOWN")
        measurement = run_python_verify(git_repo, source, tree, policy.recipe, runtimes,
                                        host_root=host_root, fixed_package=fixed_package,
                                        failure_sink=failure_sink,
                                        **({"selected_steps": retry.steps} if retry is not None else {}))
        if retry is not None and (
                tuple((step.version, step.step) for step in measurement.steps) != retry.steps
                or measurement.all_steps_success is not False):
            raise JobError("RETRY_MEASUREMENT_MISMATCH")
        if inputs != _local_input_measurement(tree, policy, host_root, directory, fixed_package):
            raise JobError("LOCAL_EXECUTION_INPUTS_CHANGED")
        if not _owner(get("https://api.github.com/user")):
            raise JobError("LOCAL_OWNER_UNVERIFIED")
        after = read_snapshot(reader, policy)
    # A projected execution is evidence of the immutable *observed* input,
    # not of the latest full base. The fixed head is revalidated by
    # read_snapshot. Keep historical evidence on base advance; the caller
    # must freshly measure the current projection before any reuse.
    if before != after and (not policy.source_roots or before.head != after.head):
        raise JobError("PR_CANDIDATE_CHANGED_DURING_EXECUTION")
    if measurement.tree_sha != tree or measurement.workflow_blob != policy.recipe.workflow_blob:
        raise JobError("MEASUREMENT_IDENTITY_MISMATCH")
    return {
        "schema": "local-ci-measurement.v3" if retry is None else "local-ci-selected-measurement.v1",
        **({} if retry is None else {"retry": asdict(retry),
            "selected_steps_success": all(step.exit_code == 0 for step in measurement.steps)}),
        "repository": policy.repository, "repository_id": policy.repository_id,
        "pr": policy.pr, "head": before.head, "base": before.base, "merge_base": ancestor,
        "policy_sha256": policy.digest,
        "runtime_archives": {a.version: a.sha256 for a in policy.assets},
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "measurement": asdict(measurement),
        "local_execution_inputs": asdict(inputs),
        "guarantee": guarantee(policy),
        **({"source_roots": list(policy.source_roots)} if policy.source_roots else {}),
        "native_ci": False, "can_authorize_merge": False,
        "trusted_collector": False,
    }


def write_receipt(path: Path, receipt: dict) -> None:
    _private_dir(path.parent)
    # Same-directory atomic, exclusive publication. Never overwrite a receipt
    # from another attempt or expose a partially written success record.
    fd, name = tempfile.mkstemp(prefix=".ci-receipt-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(receipt, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(name, path, follow_symlinks=False)
    finally:
        os.unlink(name)


def private_failure_sink(receipt: Path):
    """Keep only bounded failing output outside the candidate sandbox.

    Never print candidate output in the public/runner log. Preserve a new
    file exclusively; a repeated invocation cannot replace prior diagnostics.
    """
    _private_dir(receipt.parent)

    def save_failure(version, step, output):
        if (not _match(_VERSION, version)
                or step not in ("runtime", "unit", "compile", "cli")
                or type(output) is not bytes or len(output) > 32 * 1024**2):
            raise JobError("FAILURE_LOG_INVALID")
        path = receipt.with_name(receipt.name + "." + version + "." + step + ".log")
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(output)
            stream.flush()
            os.fsync(stream.fileno())

    return save_failure


def input_identity(inputs: ExecutionInputs) -> str:
    if type(inputs) is not ExecutionInputs or not inputs.valid():
        raise JobError("REQUEST_INPUTS_INVALID")
    return hashlib.sha256(json.dumps(asdict(inputs), sort_keys=True,
                                    separators=(",", ":")).encode("ascii")).hexdigest()


def request_spec(policy: Policy, policy_path: Path, work_root: Path, receipt_dir: Path,
                 *, expected_base: str, recipe_sha256: str, cwd: Path,
                 expected_inputs: ExecutionInputs | None = None,
                 retry: RetrySelection | None = None) -> dict:
    """Single canonical registration contract; retain v2/v3 for historical reads.

    v3 is keyed by the full measured guarantee, not the base commit. The
    fixed head/scope is still in the protected policy. Equivalent trees
    across base changes coalesce; changed environment/dependencies do not.
    """
    if not _match(_SHA, expected_base) or not _match(_SHA256, recipe_sha256):
        raise JobError("REQUEST_IDENTITY_INVALID")
    identity = {"schema": "local-ci-request.v2", "policy": policy.digest,
                "recipe_sha256": recipe_sha256, "repository": policy.repository,
                "pr": policy.pr, "head": policy.head, "base": expected_base}
    extra = ["--expected-base", expected_base]
    if expected_inputs is not None:
        digest = input_identity(expected_inputs)
        if expected_inputs.recipe_sha256 != recipe_sha256:
            raise JobError("REQUEST_RECIPE_CHANGED")
        identity.pop("base")
        identity.update(schema="local-ci-request.v3", inputs_sha256=digest)
        extra = ["--expected-inputs-sha256", digest]
    if retry is not None:
        if expected_inputs is None or not policy.private:
            raise JobError("RETRY_PROTECTED_INPUTS_REQUIRED")
        retry = validated_retry(policy, retry)
        identity.update(schema="local-ci-selected-request.v1", retry=asdict(retry))
        extra += ["--retry-attempt", retry.attempt, "--retry-witness-sha256", retry.witness_sha256]
        for version, label in retry.steps:
            extra += ["--selected-step", version + ":" + label]
    ident = hashlib.sha256(json.dumps(identity, sort_keys=True,
                                      separators=(",", ":")).encode("ascii")).hexdigest()
    receipt = receipt_dir / (ident + ".json")
    return {
        "id": ident, "enabled": True, "schedule": {"type": "once"},
        "argv": ["/usr/bin/systemd-run", "--user", "--scope", "--quiet",
                 "-p", "MemoryMax=1073741824", "-p", "TasksMax=64",
                 "-p", "CPUQuota=100%", "-p", "RuntimeMaxSec=300", "/usr/bin/python3", "-B", "-m",
                 "tools.ci_local_pr_job", "--policy", str(policy_path),
                 "--policy-sha256", policy.digest, "--work-root", str(work_root),
                 "--receipt", str(receipt), "--expected-recipe-sha256", recipe_sha256, *extra],
        "cwd": str(cwd), "timeout_minutes": 5,
    }


def register_request(policy: Policy, policy_path: Path, work_root: Path,
                     state_dir: Path, receipt_dir: Path, *, expected_base: str,
                     expected_inputs: ExecutionInputs | None = None,
                     retry: RetrySelection | None = None) -> str:
    """Register one already-needed, owner-selected CI request on the existing runner.

    The protected caller selects a missing guarantee before invoking this.
    This is not a polling loop, policy admission, or CI-equivalence decision.
    No previously reserved request is replayed, even if it failed.
    """
    if os.name != "posix" or os.geteuid() == 0:
        raise JobError("UNSUPPORTED_HOST")
    if not _match(_SHA, expected_base):
        raise JobError("REQUEST_BASE_REQUIRED")
    _private_dir(work_root)
    _private_dir(state_dir)
    _private_dir(receipt_dir)
    # Verify the current fixed PR before recording a request, including the
    # observed base supplied by the caller who determined verification need.
    snapshot = observe_snapshot(policy)
    if snapshot.base != expected_base and (not policy.source_roots or expected_inputs is None):
        raise JobError("REQUEST_BASE_CHANGED")
    recipe_sha256 = measure_input_group(_local_recipe_files(policy))
    job = request_spec(policy, policy_path, work_root, receipt_dir,
                       expected_base=snapshot.base, recipe_sha256=recipe_sha256,
                       cwd=Path(__file__).resolve().parents[1], expected_inputs=expected_inputs,
                       retry=retry)
    identity = job["id"]
    receipt = receipt_dir / (identity + ".json")
    # One registry and one lock. No secondary queue or reservation store.
    lock = local_autorunner.acquire(state_dir / "runner.lock")
    if lock is None:
        raise JobError("AUTORUNNER_BUSY")
    try:
        registry_path = state_dir / "jobs.json"
        with _private_open(registry_path, _MAX_JSON) as f:
            registry = parse_json_object(f.read(_MAX_JSON + 1).decode("utf-8-sig"),
                                         max_bytes=_MAX_JSON)
        jobs = local_autorunner.jobs_from(registry_path)
        prior = [item for item in jobs if item["id"] == identity]
        state_path = state_dir / "state.json"
        if os.path.lexists(state_path):
            with _private_open(state_path, _MAX_JSON) as f:
                state = parse_json_object(f.read(_MAX_JSON + 1).decode("utf-8-sig"),
                                          max_bytes=_MAX_JSON)
        else:
            state = {}
        if prior:
            if prior != [job]:
                raise JobError("REQUEST_REGISTRY_CONFLICT")
            return "ALREADY_REGISTERED"
        if identity in state or os.path.lexists(receipt):
            raise JobError("REQUEST_ALREADY_RESERVED")
        registry["jobs"].append(job)
        # Use the same private durable writer as execution reservations.
        local_autorunner.save(registry_path, registry,
                              validate=local_autorunner.jobs_from)
        return "REQUEST_REGISTERED"
    finally:
        lock.close()


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--policy", type=Path, required=True)
    p.add_argument("--policy-sha256", required=True)
    p.add_argument("--work-root", type=Path, required=True)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--receipt", type=Path)
    mode.add_argument("--enqueue-state-dir", type=Path)
    p.add_argument("--receipt-dir", type=Path)
    p.add_argument("--expected-base")
    p.add_argument("--expected-recipe-sha256")
    p.add_argument("--expected-inputs-sha256")
    p.add_argument("--retry-attempt")
    p.add_argument("--retry-witness-sha256")
    p.add_argument("--selected-step", action="append")
    args = p.parse_args(argv)
    try:
        if args.expected_base is not None and not _match(_SHA, args.expected_base):
            raise JobError("REQUEST_BASE_REQUIRED")
        if args.receipt is not None:
            _private_dir(args.receipt.parent)
            if os.path.lexists(args.receipt):
                raise JobError("RECEIPT_ALREADY_EXISTS")
        with _private_open(args.policy, 8192) as f:
            raw = f.read(8193)
        policy = parse_policy(raw, args.policy_sha256)
        retry = None
        if any(value is not None for value in
               (args.retry_attempt, args.retry_witness_sha256, args.selected_step)):
            if (args.receipt is None or args.expected_inputs_sha256 is None
                    or args.selected_step is None):
                raise JobError("RETRY_PROTECTED_INPUTS_REQUIRED")
            retry = validated_retry(policy, RetrySelection(
                args.retry_attempt, args.retry_witness_sha256,
                tuple(tuple(value.split(":")) for value in args.selected_step)))
        if args.enqueue_state_dir is not None:
            if args.expected_recipe_sha256 is not None or args.expected_inputs_sha256 is not None:
                raise JobError("UNEXPECTED_REQUEST_RECIPE")
            if args.receipt_dir is None or args.expected_base is None:
                raise JobError("REQUEST_BASE_AND_RECEIPT_DIR_REQUIRED")
            print(register_request(policy, args.policy, args.work_root,
                                   args.enqueue_state_dir, args.receipt_dir,
                                   expected_base=args.expected_base))
            return 0
        if args.receipt_dir is not None:
            raise JobError("UNEXPECTED_RECEIPT_DIR")
        receipt = run_job(policy, args.work_root, expected_base=args.expected_base,
                          expected_recipe_sha256=args.expected_recipe_sha256,
                          expected_inputs_sha256=args.expected_inputs_sha256,
                          failure_sink=private_failure_sink(args.receipt),
                          **({"retry": retry, "retry_receipt_dir": args.receipt.parent}
                             if retry is not None else {}))
        write_receipt(args.receipt, receipt)
        if retry is not None:
            good = receipt["selected_steps_success"]
            print("LOCAL_SELECTED_STEPS_PASS" if good else "LOCAL_SELECTED_STEPS_FAILED")
        else:
            good = receipt["measurement"]["all_steps_success"]
            print("LOCAL_VERIFICATION_PASS" if good else "LOCAL_VERIFICATION_FAILED")
        return 0 if good else 1
    except JobError as exc:
        print("HOLD " + str(exc))
        return 2
    except Exception:
        # Native/OS/tar/parse errors must not expose source, paths or credentials.
        print("HOLD LOCAL_JOB_UNAVAILABLE")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
