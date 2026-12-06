"""Protected Linux/x86-64 reference Verify supply and isolated execution.

A fixed main-push scope, the existing native fixed-source resolver and exact
Git objects select every mounted input. The Base router owns doctor/setup/
verify; no consumer-controlled loader, credentials or network enter bwrap.
The caller owns the approved policy and the existing bounded systemd scope.
This is a distinct local guarantee, never a native Check or merge grant.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
import tomllib
from urllib.parse import urlsplit

from tools import ci_local_pr_job as local, ci_local_python as python_ci
from tools import ci_local_package as package, ci_local_reference_push as push
from tools.ci_github_evidence import measure_execution_input_files
from tools.devflow_mcp_core import GitHubReader
from tools.reference_host_policy import resolve_fixed_reference
from tools.safe_dispatch_contract import parse_json_object

GUARANTEE = "fixed-local-reference-push-linux.v1"
_BASE = "kinoko34077/kinotch-repository-base"
_CALLER = "kinoko34077/devflow"
_POLICY_FILE = "actions/reference-verify/reference-host-policy.toml"
_MAX_OUTPUT = 2 * 1024**2
_EXTRA_LIBS = (
    "libstdc++.so.6",
    "libssl.so.3", "libcrypto.so.3", "libgssapi_krb5.so.2", "libkrb5.so.3",
    "libk5crypto.so.3", "libcom_err.so.2", "libkrb5support.so.0", "libkeyutils.so.1",
    "libresolv.so.2", "libunwind.so.8", "liblzma.so.5", "libnss_files.so.2",
    "libnss_dns.so.2", "libuuid.so.1", "libzstd.so.1",
)
_DRIVER = r'''$ErrorActionPreference = "Stop"
$fixed = Get-Content -LiteralPath /driver/session.json -Raw | ConvertFrom-Json
if ($PSVersionTable.PSVersion.ToString() -cne $fixed.powershell) { exit 2 }
$pythonVersion = & /runtime/bin/python3 -I -B -c 'import sys; print(".".join(map(str, sys.version_info[:3])))'
if ($LASTEXITCODE -ne 0 -or $pythonVersion -cne $fixed.python) { exit 2 }
. /base-source/.kinotch/scripts/path-containment.ps1
. /base-source/project/src/reference-snapshot.ps1
. /base-source/project/src/reference-router.ps1
$session = { param($callback)
    $results = @(& $callback "/snapshot" ([string]$fixed.commit) "CURRENT")
    [pscustomobject]@{repository=$fixed.repository;repository_id=[long]$fixed.repository_id;channel=$fixed.channel;policy_revision=$fixed.policy_revision;commit=$fixed.commit;mode="CURRENT";reused=$false;result=$results}
}
$result = Invoke-KntReferenceVerificationSession -InvokeSession $session -ConsumerRoot /candidate -PowerShellExecutable /pwsh/pwsh
[Console]::WriteLine(($result | ConvertTo-Json -Depth 8 -Compress))
exit ([int]$result.exit_code)
'''


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


@dataclass(frozen=True)
class Policy:
    scope: push.ReferencePushScope
    python: local.RuntimeAsset
    powershell: local.RuntimeAsset
    digest: str


def parse_policy(raw: bytes, expected_sha256: str) -> Policy:
    if (type(raw) is not bytes or not 0 < len(raw) <= 8192
            or not local._match(local._SHA256, expected_sha256)
            or hashlib.sha256(raw).hexdigest() != expected_sha256):
        raise local.JobError("REFERENCE_JOB_POLICY_IDENTITY_MISMATCH")
    obj = parse_json_object(raw.decode("utf-8"), max_bytes=8192)
    if set(obj) != {"schema", "scope", "python", "powershell"} or obj["schema"] != "local-reference-job.v1":
        raise local.JobError("REFERENCE_JOB_POLICY_INVALID")
    scope_raw = _json(obj["scope"])
    scope = push.parse_scope(scope_raw, hashlib.sha256(scope_raw).hexdigest())
    if ".." in scope.repository or scope.repository.endswith(".git"):
        raise local.JobError("REFERENCE_JOB_REPOSITORY_INVALID")
    def asset(name, version_pattern):
        row = obj[name]
        if (type(row) is not dict or set(row) != {"version", "archive", "sha256"}
                or not local._match(version_pattern, row["version"])
                or not local._match(local._SHA256, row["sha256"])
                or type(row["archive"]) is not str or not Path(row["archive"]).is_absolute()
                or Path(row["archive"]).suffixes[-2:] != [".tar", ".gz"]):
            raise local.JobError("REFERENCE_JOB_RUNTIME_INVALID")
        return local.RuntimeAsset(row["version"], Path(row["archive"]), row["sha256"])
    return Policy(scope, asset("python", local._VERSION),
                  asset("powershell", re.compile(r"7\.6\.[0-9]+\Z")), expected_sha256)


def _public_get(url, _headers=None):
    parts = urlsplit(url)
    if (parts.scheme != "https" or parts.netloc != "api.github.com" or parts.fragment
            or not re.fullmatch(r"/repos/kinoko34077/(?:devflow|kinotch-repository-base)/(?:actions/workflows/[0-9]+/runs|actions/runs/[0-9]+(?:/jobs)?|git/commits/[0-9a-f]{40})", parts.path)):
        raise local.JobError("REFERENCE_PUBLIC_READ_SCOPE_DENIED")
    return local._native_json(parts.path.lstrip("/") + ("?" + parts.query if parts.query else ""))


def _public_repo(root, repository, pins):
    if repository not in (_BASE, _CALLER) or not all(local._match(local._SHA, x) for x in pins):
        raise local.JobError("REFERENCE_PUBLIC_PIN_INVALID")
    root.mkdir(mode=0o700)
    package._git(root, "init", "-q", "--template=")
    package._git(root, "fetch", "--no-tags", "--no-recurse-submodules", "--depth=1",
                 "https://github.com/" + repository + ".git", *dict.fromkeys(pins))
    return root


def _public_tree(repo, commit, tree, dest):
    if local._object_sha(package._git(repo, "rev-parse", commit + "^{tree}")) != tree:
        raise local.JobError("REFERENCE_PUBLIC_TREE_CHANGED")
    dest.mkdir(mode=0o700)
    blob = local._object_sha(package._git(repo, "rev-parse", tree + ":.github/workflows/verify.yml"))
    push.materialize_exact_tree(package._git,repo,dest,tree,blob)
    return blob


def _fixed_file(path, content, mode=0o400):
    with path.open("xb") as stream:
        stream.write(content)
    path.chmod(mode)
    return path


def _archive_verified(asset):
    with local._private_open(asset.archive, local._MAX_ARCHIVE) as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != asset.sha256:
            raise local.JobError("REFERENCE_RUNTIME_DIGEST_MISMATCH")


def _powershell(asset, directory):
    target = directory / "pwsh"
    target.mkdir(mode=0o700)
    copy = directory / "powershell.tar.gz"
    with local._private_open(asset.archive, local._MAX_ARCHIVE) as src, copy.open("xb") as out:
        shutil.copyfileobj(src, out)
    with copy.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != asset.sha256:
            raise local.JobError("REFERENCE_RUNTIME_DIGEST_MISMATCH")
    with tarfile.open(copy, "r:gz") as archive:
        members = archive.getmembers()
        if (not 0 < len(members) < 10000 or sum(x.size for x in members) > 512*1024**2
                or not all(x.isfile() or x.isdir() for x in members)):
            raise local.JobError("REFERENCE_PWSH_ARCHIVE_UNSUPPORTED")
        archive.extractall(target, filter="data")
    copy.unlink()
    executable = target / "pwsh"
    if not executable.is_file() or executable.is_symlink():
        raise local.JobError("REFERENCE_PWSH_EXECUTABLE_MISSING")
    executable.chmod(0o500)
    return target


def _icu_libraries(lib):
    # Select a complete host SONAME set, not a distribution-specific version.
    # A missing set is an admission failure, before an once reservation.
    prefixes = ("libicuuc.so.", "libicui18n.so.", "libicudata.so.")
    majors = {int(match.group(1)) for path in lib.glob("libicuuc.so.*")
              if (match := re.fullmatch(r"libicuuc\.so\.([1-9][0-9]{0,2})", path.name))}
    for major in sorted(majors, reverse=True):
        names = tuple(prefix + str(major) for prefix in prefixes)
        if all((lib/name).is_file() for name in names):
            return names
    raise local.JobError("REFERENCE_HOST_ICU_UNAVAILABLE")


def _host_profile(root):
    # Preserve the existing Python/Git profile. Extend only the separately
    # identified local PowerShell guarantee with its required system libraries.
    python_ci.snapshot_host_profile(root)
    files = python_ci.host_profile_files(root)
    lib = Path("/usr/lib/x86_64-linux-gnu")
    icu = _icu_libraries(lib)
    for name in (*_EXTRA_LIBS, *icu):
        source = lib / name
        if not source.exists():
            if name in icu:
                raise local.JobError("REFERENCE_HOST_ICU_UNAVAILABLE")
            continue
        source = source.resolve(strict=True)
        if not source.is_relative_to(lib):
            raise local.JobError("REFERENCE_HOST_LIBRARY_UNTRUSTED")
        destination = root / "usr/lib/x86_64-linux-gnu" / name
        with source.open("rb") as src:
            before = os.fstat(src.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_uid != 0 or before.st_mode & 0o022:
                raise local.JobError("REFERENCE_HOST_LIBRARY_UNTRUSTED")
            with destination.open("xb") as dst:
                shutil.copyfileobj(src, dst)
            after = os.fstat(src.fileno())
            if (before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns,before.st_ctime_ns) != (
                    after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns):
                raise local.JobError("REFERENCE_HOST_LIBRARY_CHANGED")
        destination.chmod(0o444)
        files["usr/lib/x86_64-linux-gnu/" + name] = destination
    return files


@dataclass
class Prepared:
    directory: Path
    candidate_git: Path
    candidate: Path
    base_git: Path
    host: Path
    stable: Path
    mapper: package.FixedPackage
    host_root: Path
    driver: Path
    etc: Path
    host_decision: dict
    stable_decision: dict
    host_blob: str
    stable_blob: str
    groups: dict


def _recipe_files():
    root = Path(__file__).resolve().parent
    return {name:root/name for name in (
        "ci_local_reference_runtime.py", "ci_local_reference_job.py",
        "ci_local_reference_push.py", "ci_local_pr_job.py", "ci_local_python.py",
        "ci_local_package.py", "ci_github_evidence.py", "reference_host_policy.py",
        "reference_host_stage.py", "local_autorunner.py",
    )}


def measure(policy, prepared):
    python_ci.verify_materialized_tree(prepared.candidate_git, prepared.candidate,
                                       policy.scope.tree_sha, policy.scope.workflow_blob)
    python_ci.verify_materialized_tree(prepared.base_git, prepared.host,
                                       prepared.host_decision["tree_sha"], prepared.host_blob)
    python_ci.verify_materialized_tree(prepared.base_git, prepared.stable,
                                       prepared.stable_decision["tree_sha"], prepared.stable_blob)
    expected={path for path in prepared.groups["environment"].values()
              if path.is_relative_to(prepared.host_root)}
    observed=set()
    for folder,dirs,files in os.walk(prepared.host_root,followlinks=False):
        for name in dirs:
            if (Path(folder)/name).is_symlink():
                raise local.JobError("REFERENCE_HOST_PROFILE_CHANGED")
        for name in files:
            observed.add(Path(folder)/name)
    if observed!=expected:
        raise local.JobError("REFERENCE_HOST_PROFILE_CHANGED")
    for asset in (policy.python, policy.powershell):
        _archive_verified(asset)
    package.package_files(prepared.mapper)
    return measure_execution_input_files(policy.scope.tree_sha, **prepared.groups)


@contextmanager
def prepared_reference(policy: Policy, work_root: Path):
    if os.name != "posix" or os.geteuid() == 0 or os.uname().machine != "x86_64":
        raise local.JobError("REFERENCE_JOB_UNSUPPORTED_HOST")
    local._private_dir(work_root)
    push.observe_prestart(policy.scope)
    with tempfile.TemporaryDirectory(prefix="local-reference-", dir=work_root) as name:
        root = Path(name)
        reader = GitHubReader(transport=_public_get)
        source_root = Path(__file__).resolve().parents[1]
        approved = (source_root / _POLICY_FILE).read_bytes()
        workflow = push.approved_workflow(policy.scope, reader, approved)
        caller_entry = next(x for x in tomllib.loads(approved.decode("utf-8"))["sources"]
                            if x["repository"] == _CALLER and x["channel"] == "native-verify-v1")
        caller = _public_repo(root/"caller-git", _CALLER, [policy.scope.caller_commit])
        if local._object_sha(package._git(caller, "rev-parse", policy.scope.caller_commit+"^{tree}")) != caller_entry["tree_sha"]:
            raise local.JobError("REFERENCE_CALLER_TREE_CHANGED")
        old_policy = package._git(caller, "show", policy.scope.caller_commit+":"+_POLICY_FILE)
        old_digest = package._git(caller, "show", policy.scope.caller_commit+":"+_POLICY_FILE.replace(".toml",".sha256")).decode("ascii").strip()
        decisions = []
        for channel in ("host-entry-v1", "stable-v1"):
            d = resolve_fixed_reference(reader, old_policy, old_digest, repository=_BASE,
                                       channel=channel, policy_revision=old_digest)
            if (d.get("status") != "RESOLVED" or d.get("mode") != "CURRENT"
                    or d.get("repository") != _BASE or d.get("repository_id") != 1380962239
                    or d.get("channel") != channel or d.get("policy_revision") != old_digest):
                raise local.JobError("REFERENCE_BASE_SOURCE_NOT_ADMITTED")
            decisions.append(d)
        host_decision, stable_decision = decisions
        base = _public_repo(root/"base-git", _BASE, [x["commit"] for x in decisions])
        host, stable = root/"base-source", root/"stable"
        host_blob = _public_tree(base, host_decision["commit"], host_decision["tree_sha"], host)
        stable_blob = _public_tree(base, stable_decision["commit"], stable_decision["tree_sha"], stable)
        mapper = package._stage_from_git(caller, root/"devflow-source", policy.scope.caller_commit, caller_entry["tree_sha"])
        git, candidate = push.materialize_push(policy.scope, root, workflow)
        host_root = root/"host-profile"
        env_files = _host_profile(host_root)
        etc = root/"etc"; etc.mkdir(mode=0o700)
        _fixed_file(etc/"passwd", f"runner:x:{os.getuid()}:{os.getgid()}:runner:/tmp/home:/bin/sh\n".encode(),0o444)
        _fixed_file(etc/"group", f"runner:x:{os.getgid()}:\n".encode(),0o444)
        driver = root/"driver"; driver.mkdir(mode=0o700)
        _fixed_file(driver/"verify.ps1", _DRIVER.encode("utf-8"))
        _fixed_file(driver/"session.json", _json({k:stable_decision[k] for k in ("repository","repository_id","channel","policy_revision","commit")} |
                    {"python":policy.python.version,"powershell":policy.powershell.version}))
        env_files.update({"launcher/bwrap":Path("/usr/bin/bwrap").resolve(strict=True),
                          "launcher/prlimit":Path("/usr/bin/prlimit").resolve(strict=True),
                          "launcher/systemd-run":Path("/usr/bin/systemd-run").resolve(strict=True),
                          "etc/passwd":etc/"passwd","etc/group":etc/"group",
                          "platform":_fixed_file(root/"platform.json",_json({"kernel":os.uname().release,"machine":os.uname().machine}))})
        sources = {"caller":{"commit":policy.scope.caller_commit,"tree":caller_entry["tree_sha"],"policy":policy.scope.caller_policy_sha256},
                   "base":[{k:d[k] for k in ("channel","commit","tree_sha","policy_revision")} for d in decisions],
                   "archives":{x.version:x.sha256 for x in (policy.python,policy.powershell)}}
        groups={"recipe":_recipe_files() | {"driver":driver/"verify.ps1"},
                "environment":env_files,
                "dependencies":{"sources":_fixed_file(root/"sources.json",_json(sources)),
                     "python-archive":policy.python.archive,"pwsh-archive":policy.powershell.archive,
                     **{"mapper/"+k:v for k,v in package.package_files(mapper).items()}},
                "policy":{"scope":_fixed_file(root/"scope.json",_json(asdict(policy.scope))),
                          "contract":_fixed_file(root/"contract.json",_json({"guarantee":GUARANTEE,"policy":policy.digest,"cpu":"100%","memory":1073741824,"tasks":64,"timeout":300})),
                          "session":driver/"session.json"}}
        result=Prepared(root,git,candidate,base,host,stable,mapper,host_root,driver,etc,
                        host_decision,stable_decision,host_blob,stable_blob,groups)
        inputs=measure(policy,result)
        push.observe_prestart(policy.scope)
        yield result,inputs


def sandbox(prepared, runtime, pwsh):
    args=python_ci._sandbox(prepared.candidate,runtime,prepared.host_root)
    # .NET reserves a large virtual address range. Keep CPU/file/core limits,
    # enforce physical memory via the existing outer systemd cgroup instead.
    args.remove("--as=1073741824:1073741824")
    args[args.index("PATH")+1]="/runtime/bin:/pwsh:/usr/bin"
    args[args.index("PYTHONPATH")+1]="/devflow-source"
    args[args.index("--chdir")+1]="/tmp"
    for source,target in ((pwsh,"/pwsh"),(prepared.etc,"/etc"),
                          (prepared.host,"/base-source"),(prepared.mapper.root,"/devflow-source"),
                          (prepared.driver,"/driver")):
        args.extend(["--ro-bind",str(source),target])
    args.extend(["--size","16777216","--tmpfs","/snapshot"])
    for path in sorted(prepared.stable.iterdir()):
        args.extend(["--ro-bind",str(path),"/snapshot/"+path.name])
    for key,value in (("LANG","C.UTF-8"),("PYTHONDONTWRITEBYTECODE","1"),
                      ("POWERSHELL_TELEMETRY_OPTOUT","1"),("DOTNET_CLI_TELEMETRY_OPTOUT","1")):
        args.extend(["--setenv",key,value])
    return args+["/pwsh/pwsh","-NoProfile","-NonInteractive","-File","/driver/verify.ps1"]


def summarize_result(raw, code, decision):
    output_sha256=hashlib.sha256(raw).hexdigest()
    failure={"all_steps_success":False,"steps":[],"exit_code":code if code else 125,
             "output_sha256":output_sha256}
    if len(raw)>_MAX_OUTPUT:
        return failure
    try:
        result=parse_json_object(raw.decode("utf-8"),max_bytes=_MAX_OUTPUT)
        if (any(result.get(k)!=decision[k] for k in ("repository","repository_id","channel","policy_revision","commit","mode"))
                or result.get("reused") is not False or type(result.get("exit_code")) is not int
                or result["exit_code"]!=code or type(result.get("steps")) is not list):
            return failure
        rows=result["steps"]
        if not 1<=len(rows)<=3:
            return failure
        steps=[]
        for i,row in enumerate(rows):
            if (type(row) is not dict or row.get("command")!=("doctor","setup","verify")[i]
                    or row.get("commit")!=decision["commit"] or row.get("mode")!="CURRENT"
                    or type(row.get("exit_code")) is not int or type(row.get("output")) is not list
                    or not all(type(x) is str for x in row["output"])
                    or i<len(rows)-1 and row["exit_code"]!=0):
                return failure
            steps.append({"step":row["command"],"exit_code":row["exit_code"],
                          "output_sha256":hashlib.sha256(_json(row["output"])).hexdigest()})
        if rows[-1]["exit_code"]!=code or (len(rows)!=3 and code==0):
            return failure
        return {"all_steps_success":code==0,"steps":steps,"exit_code":code,"output_sha256":output_sha256}
    except (ValueError,TypeError,KeyError,UnicodeError):
        return failure


def execute(policy, prepared, inputs):
    runtime=local._runtime(policy.python,prepared.directory)
    pwsh=_powershell(policy.powershell,prepared.directory)
    if measure(policy,prepared)!=inputs:
        raise local.JobError("REFERENCE_INPUTS_CHANGED")
    push.observe_prestart(policy.scope)
    start=time.monotonic()
    with tempfile.TemporaryFile() as output:
        try:
            p=subprocess.run(sandbox(prepared,runtime,pwsh), env={"PATH":"/usr/bin"},
                             stdin=subprocess.DEVNULL,stdout=output,stderr=subprocess.STDOUT,
                             timeout=120,check=False)
            code=p.returncode
        except subprocess.TimeoutExpired:
            code=124
        except OSError:
            code=125
        output.seek(0);raw=output.read(_MAX_OUTPUT+1)
    result=summarize_result(raw,code,prepared.stable_decision)
    if measure(policy,prepared)!=inputs:
        raise local.JobError("REFERENCE_INPUTS_CHANGED")
    push.observe_prestart(policy.scope)
    return result | {"duration_ms":round((time.monotonic()-start)*1000)}
