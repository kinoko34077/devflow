"""Bounded Actions-independent stdlib Python verification execution.

Internal host adapter: the caller must authenticate the reviewed recipe, exact
Git tree and runtime supply, and protect the staging directories. No network,
credentials, scheduler, external request parser, check writer or merge authority.
Use the existing CI guarantee comparator for independently admitted evidence.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import time

from tools.ci_local_package import FixedPackage, package_files

_SHA = re.compile(r"[0-9a-f]{40}\Z")
_VERSION = re.compile(r"3\.[0-9]+\.[0-9]+\Z")
_MODULE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*\Z")
_MAX_LOG = 32 * 1024**2
_WORKFLOW = ".github/workflows/verify.yml"


class LocalVerificationError(ValueError):
    """Sanitized boundary failure, never source or subprocess output."""


@dataclass(frozen=True)
class PythonVerifyRecipe:
    # Supplied by protected policy, not interpreted from a candidate workflow.
    workflow_blob: str
    versions: tuple[str, ...]
    cli_module: str | None
    timeout_seconds: int = 180


def verification_steps(recipe: PythonVerifyRecipe):
    """Closed, fixed command vocabulary; no candidate-supplied arguments."""
    unit = ("unit", ["-m", "unittest", "discover", "-s", "tests", "-v"])
    if recipe.cli_module is None:
        return (unit,)
    return (unit, ("compile", ["-m", "compileall", "-q", "src", "tests"]),
            ("cli", ["-m", recipe.cli_module, "--help"]))


def canonical_step_selection(recipe: PythonVerifyRecipe, selection):
    """Only a nonempty subset of the fixed recipe, in canonical recipe order."""
    expected = tuple((v, label) for v in recipe.versions
                     for label, _ in verification_steps(recipe))
    if selection is None:
        return expected
    if (type(selection) is not tuple or not selection
            or any(type(pair) is not tuple or len(pair) != 2
                   or not all(type(part) is str for part in pair) or pair not in expected
                   for pair in selection)
            or len(set(selection)) != len(selection)):
        raise LocalVerificationError("INVALID_STEP_SELECTION")
    return tuple(pair for pair in expected if pair in selection)


@dataclass(frozen=True)
class StepResult:
    version: str
    step: str
    exit_code: int
    # Digest of this invocation, not a deterministic equivalence fingerprint.
    output_sha256: str
    # Diagnostic count reported by the candidate, not trusted evidence.
    tests: int | None
    elapsed_ms: int


@dataclass(frozen=True)
class LocalVerification:
    tree_sha: str
    workflow_blob: str
    steps: tuple[StepResult, ...]
    all_steps_success: bool
    can_authorize_merge: bool = False
    native_ci: bool = False


def _directory(path: Path) -> Path:
    try:
        if (not isinstance(path, Path) or not path.is_absolute()
                or path.resolve(strict=True) != path or not path.is_dir()
                or path == Path("/")):
            raise LocalVerificationError("INVALID_HOST_DIRECTORY")
    except (OSError, RuntimeError):
        raise LocalVerificationError("INVALID_HOST_DIRECTORY") from None
    return path


def _separate(a: Path, b: Path) -> bool:
    return not (a.is_relative_to(b) or b.is_relative_to(a))


def verify_materialized_tree(git_repository: Path, source: Path, tree_sha: str,
                             workflow_blob: str) -> None:
    """Verify every materialized regular blob, mode and absence of extra files.

    Git repository and source must be owner-protected, disjoint directories.
    Symlinks and submodules are deliberately not supported by this recipe.
    """
    git_repository, source = _directory(git_repository), _directory(source)
    if (not _separate(git_repository, source)
            or not isinstance(tree_sha, str) or not _SHA.fullmatch(tree_sha)
            or not isinstance(workflow_blob, str) or not _SHA.fullmatch(workflow_blob)):
        raise LocalVerificationError("INVALID_SOURCE_IDENTITY")
    git = ["/usr/bin/git", "--no-replace-objects", "-C", str(git_repository)]
    env = {"PATH": "/usr/bin", "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0"}
    # ls-tree accepts a commit as well as a tree. Do not mislabel a commit
    # SHA as the independently measured tested-tree identity.
    kind = subprocess.run(git + ["cat-file", "-t", tree_sha], env=env,
                          capture_output=True, timeout=60, check=False)
    if kind.returncode or kind.stdout != b"tree\n":
        raise LocalVerificationError("TREE_IDENTITY_UNVERIFIED")
    proc = subprocess.run(git + ["ls-tree", "-rz", tree_sha], env=env,
                          capture_output=True, timeout=60, check=False)
    if proc.returncode:
        raise LocalVerificationError("TREE_UNAVAILABLE")
    expected = {}
    for record in proc.stdout.split(b"\0"):
        if not record:
            continue
        meta, name = record.split(b"\t", 1)
        mode, kind, digest = meta.split()
        relative = Path(os.fsdecode(name))
        if (kind != b"blob" or mode not in (b"100644", b"100755")
                or relative.is_absolute() or ".." in relative.parts
                or relative in expected):
            raise LocalVerificationError("UNSUPPORTED_TREE_ENTRY")
        expected[relative] = (mode, digest)
    if expected.get(Path(_WORKFLOW), (None, None))[1] != workflow_blob.encode("ascii"):
        raise LocalVerificationError("WORKFLOW_BLOB_MISMATCH")
    expected_dirs = {parent for relative in expected for parent in relative.parents
                     if parent != Path(".")}
    observed = set()
    for folder, dirs, files in os.walk(source, followlinks=False):
        for directory in dirs:
            path = Path(folder) / directory
            if path.is_symlink() or path.relative_to(source) not in expected_dirs:
                raise LocalVerificationError("UNEXPECTED_MATERIALIZED_DIRECTORY")
        for name in files:
            path = Path(folder) / name
            relative = path.relative_to(source)
            st = path.lstat()
            if relative not in expected or not stat.S_ISREG(st.st_mode):
                raise LocalVerificationError("UNEXPECTED_MATERIALIZED_ENTRY")
            mode, digest = expected[relative]
            actual_mode = b"100755" if st.st_mode & stat.S_IXUSR else b"100644"
            h = hashlib.sha1(b"blob " + str(st.st_size).encode("ascii") + b"\0")
            with path.open("rb") as stream:
                while chunk := stream.read(1024**2):
                    h.update(chunk)
            if actual_mode != mode or h.hexdigest().encode("ascii") != digest:
                raise LocalVerificationError("MATERIALIZED_BLOB_MISMATCH")
            observed.add(relative)
    if observed != set(expected):
        raise LocalVerificationError("MATERIALIZED_TREE_INCOMPLETE")


# The supported local stdlib/Git recipe requires only these host files.
# Freeze actual bytes in the protected work directory; do not bind all host
# executable/library directories. This is intentionally Linux x86-64 only.
_HOST_FILES = {
    "usr/bin/git": "/usr/bin/git",
    "usr/bin/sh": "/usr/bin/dash",
    "usr/share/git-core/templates/info/exclude": "/usr/share/git-core/templates/info/exclude",
    "usr/lib64/ld-linux-x86-64.so.2": "/lib64/ld-linux-x86-64.so.2",
    **{"usr/lib/x86_64-linux-gnu/" + name: "/usr/lib/x86_64-linux-gnu/" + name
       for name in ("libc.so.6", "libcrypt.so.1", "libdl.so.2", "libm.so.6",
                    "libpthread.so.0", "librt.so.1", "libutil.so.1",
                    "libpcre2-8.so.0", "libz.so.1", "libgcc_s.so.1")},
}


# Local Git transport invokes these names through the shell. The installed
# names resolve to the same Git executable; retain a single binary copy.
_HOST_ALIASES = {"usr/bin/git-receive-pack": "usr/bin/git",
                 "usr/bin/git-upload-pack": "usr/bin/git"}


def snapshot_host_profile(root: Path) -> Path:
    """Copy the fixed, trusted system-file set once per needed verification."""
    if os.name != "posix" or os.uname().machine != "x86_64":
        raise LocalVerificationError("UNSUPPORTED_LOCAL_HOST_PROFILE")
    root.mkdir(mode=0o700)
    for name, original in _HOST_FILES.items():
        path = Path(original).resolve(strict=True)
        dst = root / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        with path.open("rb") as src:
            before = os.fstat(src.fileno())
            if (not stat.S_ISREG(before.st_mode) or before.st_uid != 0
                    or before.st_mode & 0o022):
                raise LocalVerificationError("UNTRUSTED_HOST_PROFILE_SOURCE")
            with dst.open("xb") as out:
                shutil.copyfileobj(src, out)
            after = os.fstat(src.fileno())
            if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns,
                    before.st_ctime_ns) != (after.st_dev, after.st_ino, after.st_size,
                                            after.st_mtime_ns, after.st_ctime_ns):
                raise LocalVerificationError("HOST_PROFILE_SOURCE_CHANGED")
            dst.chmod(0o555 if before.st_mode & 0o111 else 0o444)
    for name, target in _HOST_ALIASES.items():
        os.link(root / target, root / name)
    host_profile_files(root)
    return root


def host_profile_files(root: Path) -> dict[str, Path]:
    """Reject any unmeasured executable, symlink, or extra mounted file."""
    root = _directory(root)
    expected = {Path(name) for name in (*_HOST_FILES, *_HOST_ALIASES)}
    expected_dirs = {p for name in expected for p in name.parents if p != Path(".")}
    seen = set()
    for folder, dirs, files in os.walk(root, followlinks=False):
        for name in dirs:
            path = Path(folder) / name
            if path.is_symlink() or path.relative_to(root) not in expected_dirs:
                raise LocalVerificationError("HOST_PROFILE_EXTRA_DIRECTORY")
        for name in files:
            path = Path(folder) / name
            relative = path.relative_to(root)
            info = path.lstat()
            if (relative not in expected or not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid() or info.st_mode & 0o222):
                raise LocalVerificationError("HOST_PROFILE_INVALID_FILE")
            seen.add(relative)
    if seen != expected:
        raise LocalVerificationError("HOST_PROFILE_INCOMPLETE")
    for name, target in _HOST_ALIASES.items():
        if not os.path.samefile(root / name, root / target):
            raise LocalVerificationError("HOST_PROFILE_ALIAS_MISMATCH")
    return {str(name): root / name for name in sorted(expected)}


def _sandbox(source: Path, runtime: Path, host_root: Path) -> list[str]:
    args = ["/usr/bin/prlimit", "--cpu=120:125", "--as=1073741824:1073741824",
            "--fsize=33554432:33554432", "--core=0:0", "--",
            "/usr/bin/bwrap", "--unshare-all", "--die-with-parent", "--new-session",
            "--cap-drop", "ALL", "--clearenv",
            "--ro-bind", str(host_root / "usr"), "/usr",
            "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
            "--symlink", "usr/bin", "/bin",
            "--ro-bind", str(runtime), "/runtime",
            "--ro-bind", str(source), "/candidate",
            "--proc", "/proc", "--dev", "/dev", "--size", "268435456", "--tmpfs", "/tmp",
            "--dir", "/tmp/home", "--dir", "/home",
            "--setenv", "HOME", "/tmp/home",
            "--setenv", "PATH", "/runtime/bin:/usr/bin",
            "--setenv", "PYTHONPATH", "/candidate/src",
            "--setenv", "PYTHONPYCACHEPREFIX", "/tmp/pycache",
            "--setenv", "GIT_CONFIG_NOSYSTEM", "1",
            "--setenv", "GIT_CONFIG_GLOBAL", "/dev/null",
            "--setenv", "GIT_TERMINAL_PROMPT", "0",
            "--chdir", "/candidate"]
    return args


def _unit_sandbox(sandbox: list[str], package: FixedPackage) -> list[str]:
    """Only the fixed unit invocation receives the measured package mount."""
    args = list(sandbox)
    args[args.index("PYTHONPATH") + 1] = "/candidate/src:/fixed-package"
    args.extend(["--ro-bind", str(package.root), "/fixed-package",
                 "--setenv", "PYTHONDONTWRITEBYTECODE", "1"])
    return args


def _run(args: list[str], argv: list[str], deadline: int) -> tuple[int, bytes, int]:
    started = time.monotonic()
    with tempfile.TemporaryFile() as out:
        try:
            proc = subprocess.run(
                args + ["/runtime/bin/python3"] + argv,
                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                timeout=deadline, env={"PATH": "/usr/bin"}, check=False,
            )
            code = proc.returncode
        except subprocess.TimeoutExpired:
            code = 124
        except OSError:
            code = 125
        out.seek(0)
        output = out.read(_MAX_LOG + 1)
    if len(output) >= _MAX_LOG:
        code = 125
        output = output[:_MAX_LOG]
    return code, output, round((time.monotonic() - started) * 1000)


def run_python_verify(git_repository: Path, source: Path, tree_sha: str,
                      recipe: PythonVerifyRecipe,
                      runtimes: dict[str, Path], *, host_root: Path,
                      fixed_package: FixedPackage | None = None, failure_sink=None,
                      selected_steps: tuple[tuple[str, str], ...] | None = None) -> LocalVerification:
    """Run fixed matrix steps on Linux, returning non-authorizing measurements.

    Runtime roots must be previously verified against their immutable supply.
    No caller-supplied shell/argv/env; only a reviewed CLI module is variable.
    Linux bwrap and per-process limits are not a complete host security proof.
    """
    if (type(recipe) is not PythonVerifyRecipe
            or not isinstance(recipe.workflow_blob, str) or not _SHA.fullmatch(recipe.workflow_blob)
            or (recipe.cli_module is not None and (not isinstance(recipe.cli_module, str)
                or not _MODULE.fullmatch(recipe.cli_module)))
            or type(recipe.versions) is not tuple or not 1 <= len(recipe.versions) <= 3
            or not all(isinstance(v, str) and _VERSION.fullmatch(v) for v in recipe.versions)
            or len(set(recipe.versions)) != len(recipe.versions)
            or type(recipe.timeout_seconds) is not int
            or not 1 <= recipe.timeout_seconds <= 180
            or type(runtimes) is not dict or set(runtimes) != set(recipe.versions)):
        raise LocalVerificationError("INVALID_RECIPE")
    selection = canonical_step_selection(recipe, selected_steps)
    if os.name != "posix" or os.geteuid() == 0:
        raise LocalVerificationError("UNSUPPORTED_HOST")
    git_repository, source = _directory(git_repository), _directory(source)
    for runtime in runtimes.values():
        runtime = _directory(runtime)
        if (not _separate(runtime, source) or not _separate(runtime, git_repository)
                or not (runtime / "bin/python3").is_file()
                or not (runtime / "bin/python3").resolve().is_relative_to(runtime)):
            raise LocalVerificationError("INVALID_RUNTIME")
    host_root = _directory(host_root)
    if any(not _separate(host_root, path) for path in (git_repository, source, *runtimes.values())):
        raise LocalVerificationError("HOST_PROFILE_NOT_SEPARATE")
    if fixed_package is not None:
        if (type(fixed_package) is not FixedPackage or
                any(not _separate(fixed_package.root, path) for path in
                    (git_repository, source, host_root, *runtimes.values()))):
            raise LocalVerificationError("PACKAGE_ROOT_NOT_SEPARATE")
        package_files(fixed_package)
    host_profile_files(host_root)
    verify_materialized_tree(git_repository, source, tree_sha, recipe.workflow_blob)
    steps = []
    for version in recipe.versions:
        if not any(v == version for v, _ in selection):
            continue
        sandbox = _sandbox(source, runtimes[version], host_root)
        rc, output, _ = _run(sandbox, ["-I", "-B", "-c",
                                      "import sys; print(sys.version.split()[0])"], 15)
        if rc or output.strip() != version.encode("ascii"):
            if failure_sink is not None:
                failure_sink(version, "runtime", output)
            raise LocalVerificationError("RUNTIME_VERSION_UNVERIFIED")
        for label, argv in verification_steps(recipe):
            if (version, label) not in selection:
                continue
            step_sandbox = (_unit_sandbox(sandbox, fixed_package)
                            if label == "unit" and fixed_package is not None else sandbox)
            rc, output, elapsed = _run(step_sandbox, argv, recipe.timeout_seconds)
            match = re.search(rb"Ran (\d+) tests? in", output) if label == "unit" else None
            count = int(match.group(1)) if match else None
            if label == "unit" and rc == 0 and not count:
                rc = 125
            steps.append(StepResult(version, label, rc,
                                    hashlib.sha256(output).hexdigest(), count, elapsed))
            # Each invocation has a fresh sandbox; a failed or timed-out
            # check is not a dependency failure for the remaining checks.
            if rc and failure_sink is not None:
                failure_sink(version, label, output)
    if fixed_package is not None:
        package_files(fixed_package)
    host_profile_files(host_root)
    verify_materialized_tree(git_repository, source, tree_sha, recipe.workflow_blob)
    return LocalVerification(tree_sha, recipe.workflow_blob, tuple(steps),
                             len(steps) == len(verification_steps(recipe)) * len(recipe.versions)
                             and all(step.exit_code == 0 for step in steps))
