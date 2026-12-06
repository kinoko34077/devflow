"""Fixed main-push admission for the isolated local reference Verify recipe.

No PR identity is synthesized. This source/admission layer grants neither
execution permission nor a native Check; the protected caller independently
admits the exact scope and current source. Use the existing local Git,
identity, fixed-source and materialized-tree primitives.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import subprocess

from tools import ci_local_pr_job as local
from tools.ci_local_python import verify_materialized_tree
from tools.reference_host_policy import resolve_fixed_reference
from tools.reference_host_stage import render_reference_verify_caller
from tools.safe_dispatch_contract import parse_json_object


@dataclass(frozen=True)
class ReferencePushScope:
    repository: str
    repository_id: int
    head: str
    parent: str
    tree_sha: str
    workflow_blob: str
    workflow_id: int
    run_id: int
    run_attempt: int
    job_id: int
    caller_commit: str
    caller_policy_sha256: str
    digest: str
    private: bool = True


_SHA_FIELDS = ("head", "parent", "tree_sha", "workflow_blob", "caller_commit")
_ID_FIELDS = ("repository_id", "workflow_id", "run_id", "run_attempt", "job_id")
_FIELDS = {"schema", "repository", "private", *_SHA_FIELDS, *_ID_FIELDS,
           "caller_policy_sha256"}


def _require_scope(scope: ReferencePushScope):
    if (type(scope) is not ReferencePushScope
            or not local._match(local._REPO, scope.repository)
            or '..' in scope.repository or scope.repository.endswith('.git')
            or scope.private is not True
            or not all(local._match(local._SHA, getattr(scope, n)) for n in _SHA_FIELDS)
            or scope.head == scope.parent
            or not all(local._positive(getattr(scope, n)) for n in _ID_FIELDS)
            or not all(local._match(local._SHA256, v)
                       for v in (scope.caller_policy_sha256, scope.digest))):
        raise local.JobError("REFERENCE_PUSH_SCOPE_INVALID")


def parse_scope(raw: bytes, expected_sha256: str) -> ReferencePushScope:
    if (type(raw) is not bytes or not 0 < len(raw) <= 8192
            or not local._match(local._SHA256, expected_sha256)
            or hashlib.sha256(raw).hexdigest() != expected_sha256):
        raise local.JobError("REFERENCE_PUSH_POLICY_IDENTITY_MISMATCH")
    obj = parse_json_object(raw.decode("utf-8"), max_bytes=8192)
    if set(obj) != _FIELDS or obj["schema"] != "local-reference-push-scope.v1":
        raise local.JobError("REFERENCE_PUSH_POLICY_INVALID")
    fields = {k: v for k, v in obj.items() if k != "schema"}
    scope = ReferencePushScope(**fields, digest=expected_sha256)
    _require_scope(scope)
    return scope


def approved_workflow(scope: ReferencePushScope, reader, policy: bytes) -> bytes:
    """Resolve only the exact independently admitted central caller."""
    _require_scope(scope)
    decision = resolve_fixed_reference(
        reader, policy, scope.caller_policy_sha256,
        repository="kinoko34077/devflow", channel="native-verify-v1",
        policy_revision=scope.caller_policy_sha256,
        pinned_commit=scope.caller_commit,
    )
    if (decision.get("status") != "RESOLVED" or decision.get("mode") != "CURRENT"
            or decision.get("repository") != "kinoko34077/devflow"
            or decision.get("repository_id") != 1385584542
            or decision.get("channel") != "native-verify-v1"
            or decision.get("commit") != scope.caller_commit
            or decision.get("policy_revision") != scope.caller_policy_sha256
            or not local._match(local._SHA, decision.get("tree_sha"))):
        raise local.JobError("REFERENCE_PUSH_CALLER_NOT_ADMITTED")
    content = render_reference_verify_caller(scope.caller_commit)
    digest = hashlib.sha1(b"blob " + str(len(content)).encode("ascii") + b"\0" + content).hexdigest()
    if digest != scope.workflow_blob:
        raise local.JobError("REFERENCE_PUSH_WORKFLOW_NOT_EQUIVALENT")
    return content


def observe_prestart(scope: ReferencePushScope) -> ReferencePushScope:
    """Observe one exact current blocked native push. No unknown/recovered route."""
    _require_scope(scope)
    if not local._owner(local._native_json("user")):
        raise local.JobError("REFERENCE_PUSH_OWNER_UNPROVEN")
    def read(suffix):
        return local._native_json(f"repos/{scope.repository}/{suffix}")
    repo = local._native_json(f"repos/{scope.repository}")
    if not local._repo_matches(repo, scope) or repo.get("default_branch") != "main":
        raise local.JobError("REFERENCE_PUSH_REPOSITORY_CHANGED")
    def current():
        return local._obj(read("branches/main").get("commit")).get("sha")
    if current() != scope.head:
        raise local.JobError("REFERENCE_PUSH_HEAD_CHANGED")
    commit = read("git/commits/" + scope.head)
    parents = commit.get("parents")
    if (commit.get("sha") != scope.head
            or local._obj(commit.get("tree")).get("sha") != scope.tree_sha
            or type(parents) is not list or not parents
            or local._obj(parents[0]).get("sha") != scope.parent):
        raise local.JobError("REFERENCE_PUSH_COMMIT_CHANGED")
    suffix = (f"actions/workflows/{scope.workflow_id}/runs?"
              f"head_sha={scope.head}&event=push&per_page=100")
    packet = read(suffix)
    runs = packet.get("workflow_runs")
    if (type(runs) is not list or not runs
            or type(packet.get("total_count")) is not int
            or packet["total_count"] != len(runs)):
        raise local.JobError("REFERENCE_PUSH_NATIVE_UNPROVEN")
    if any(type(x) is not dict or x.get("head_sha") != scope.head
           or x.get("head_branch") != "main" or x.get("event") != "push"
           or x.get("path") != ".github/workflows/verify.yml"
           or x.get("workflow_id") != scope.workflow_id
           or not local._repo_matches(x.get("repository"), scope)
           or not local._repo_matches(x.get("head_repository"), scope)
           or not local._positive(x.get("id")) or not local._positive(x.get("run_number"))
           or not local._positive(x.get("run_attempt")) or x.get("status") != "completed"
           for x in runs):
        raise local.JobError("REFERENCE_PUSH_NATIVE_ACTIVE_OR_UNKNOWN")
    if len({x["id"] for x in runs}) != len(runs) or len({x["run_number"] for x in runs}) != len(runs):
        raise local.JobError("REFERENCE_PUSH_NATIVE_AMBIGUOUS")
    latest = max(runs, key=lambda x: x["run_number"])
    if (latest["id"] != scope.run_id or latest["run_attempt"] != scope.run_attempt
            or latest.get("conclusion") != "failure"):
        raise local.JobError("REFERENCE_PUSH_NATIVE_CHANGED")
    jobs = read(f"actions/runs/{scope.run_id}/jobs?filter=latest&per_page=100")
    rows = jobs.get("jobs")
    if (type(rows) is not list or len(rows) != 1
            or type(jobs.get("total_count")) is not int or jobs["total_count"] != 1):
        raise local.JobError("REFERENCE_PUSH_JOB_SCOPE_CHANGED")
    row = local._obj(rows[0])
    if (row.get("id") != scope.job_id or row.get("name") != "verify"
            or row.get("run_id") != scope.run_id or row.get("run_attempt") != scope.run_attempt
            or row.get("head_sha") != scope.head or row.get("status") != "completed"
            or row.get("conclusion") != "failure"
            or "runner_id" not in row or row["runner_id"] not in (None, 0)
            or "runner_name" not in row or row["runner_name"] not in (None, "")
            or row.get("steps") != []):
        raise local.JobError("REFERENCE_PUSH_NATIVE_ALREADY_STARTED_OR_UNKNOWN")
    if read(suffix) != packet or current() != scope.head:
        raise local.JobError("REFERENCE_PUSH_OBSERVATION_DRIFT")
    return scope


def materialize_exact_tree(git, repo: Path, source: Path, tree: str, workflow_blob: str):
    """Read raw Git blobs without checkout filters or platform EOL conversion.

    Shared by fixed public Base and Private push supply. Bounds constrain
    host memory/disk usage; no symlink, submodule, .git or alternate path.
    The existing full tree verifier independently checks the result.
    """
    local._private_dir(source)
    if any(source.iterdir()) or not local._match(local._SHA,tree):
        raise local.JobError("REFERENCE_TREE_DESTINATION_INVALID")
    if git(repo,"cat-file","-t",tree)!=b"tree\n":
        raise local.JobError("REFERENCE_TREE_IDENTITY_INVALID")
    entries=git(repo,"ls-tree","-rz",tree).split(b"\0")
    total=0
    for item in filter(None,entries):
        meta,name=item.split(b"\t",1)
        mode,kind,digest=meta.split()
        relative=Path(os.fsdecode(name))
        sha=digest.decode("ascii")
        if (mode not in (b"100644",b"100755") or kind!=b"blob"
                or not local._match(local._SHA,sha) or relative.is_absolute()
                or any(x in (b"",b".",b"..",b".git") for x in name.split(b"/"))):
            raise local.JobError("REFERENCE_TREE_ENTRY_UNSUPPORTED")
        size=int(git(repo,"cat-file","-s",sha).strip())
        total+=size
        if not 0<=size<=32*1024**2 or total>128*1024**2:
            raise local.JobError("REFERENCE_TREE_SIZE_UNSUPPORTED")
        payload=git(repo,"cat-file","blob",sha)
        if (len(payload)!=size or
                hashlib.sha1(b"blob "+str(size).encode("ascii")+b"\0"+payload).hexdigest()!=sha):
            raise local.JobError("REFERENCE_TREE_BLOB_CHANGED")
        path=source/relative
        path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
        with path.open("xb") as stream:
            stream.write(payload)
        path.chmod(0o500 if mode==b"100755" else 0o400)
    verify_materialized_tree(repo,source,tree,workflow_blob)


def materialize_push(scope: ReferencePushScope, directory: Path, workflow: bytes):
    """Fetch and verify the actual pushed tree, not a synthetic PR merge."""
    _require_scope(scope)
    local._private_dir(directory)
    if type(workflow) is not bytes or not workflow:
        raise local.JobError("REFERENCE_PUSH_WORKFLOW_REQUIRED")
    repo, source = directory / "git", directory / "candidate"
    repo.mkdir(mode=0o700)
    source.mkdir(mode=0o700)
    local._git(repo, "init", "-q", "--template=")
    local._git(repo, "-c", "credential.helper=", "-c",
               "credential.helper=!/usr/bin/gh auth git-credential",
               "-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
               "fetch", "--no-tags", "--no-recurse-submodules", "--depth=1",
               f"https://github.com/{scope.repository}.git", scope.head, scope.parent,
               timeout=180)
    if (local._object_sha(local._git(repo, "rev-parse", scope.head + "^{tree}")) != scope.tree_sha
            or local._object_sha(local._git(repo, "rev-parse", scope.parent + "^{commit}")) != scope.parent):
        raise local.JobError("REFERENCE_PUSH_FETCH_IDENTITY_CHANGED")
    headers = local._git(repo, "cat-file", "-p", scope.head).split(b"\n\n", 1)[0].splitlines()
    parents = [line[7:] for line in headers if line.startswith(b"parent ")]
    if not parents or parents[0] != scope.parent.encode("ascii"):
        raise local.JobError("REFERENCE_PUSH_PARENT_CHANGED")
    local._git(repo, "diff", "--check", scope.parent, scope.head)
    materialize_exact_tree(local._git,repo,source,scope.tree_sha,scope.workflow_blob)
    if (source / ".github/workflows/verify.yml").read_bytes() != workflow:
        raise local.JobError("REFERENCE_PUSH_WORKFLOW_CHANGED")
    return repo, source
