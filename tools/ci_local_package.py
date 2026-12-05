"""Fixed public package supply for the existing isolated local CI path.

Source-only adapter: a protected caller owns the approved policy digest,
work root and selected commit. Native evidence is resolved by the existing
reference resolver. No install, candidate execution, registry or merge grant.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile

from tools.reference_host_policy import resolve_fixed_reference

_REPO = "kinoko34077/devflow"
_CHANNEL = "local-ci-package"
_SHA = re.compile(r"[0-9a-f]{40}\Z")
_PACKAGE = "devflow_mapped_read"
_NAMES = ("__init__.py", "github_pages.py")
_MAX_BLOB = 1024 * 1024


class PackageSupplyError(ValueError):
    """Finite failure code; no subprocess or source contents."""


def _sha(value):
    return type(value) is str and _SHA.fullmatch(value) is not None


def _private_root(root: Path) -> Path:
    if (not isinstance(root, Path) or not root.is_absolute()
            or root.resolve(strict=True) != root or not root.is_dir()
            or root.stat().st_uid != os.getuid()
            or root.stat().st_mode & 0o077):
        raise PackageSupplyError("PACKAGE_ROOT_NOT_PROTECTED")
    return root


def _git(repo: Path, *args: str) -> bytes:
    # This supply is public and fixed; never inherit gh credentials, Git
    # configuration, object replacement, hooks, alternate object directories,
    # or caller-provided URL/transport.
    proc = subprocess.run(
        ["/usr/bin/git", "--no-replace-objects", "-c", "core.hooksPath=/dev/null",
         "-c", "credential.helper=", "-c", "http.followRedirects=false",
         "-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
         "-C", str(repo), *args],
        env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1",
             "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0"},
        stdin=subprocess.DEVNULL, capture_output=True, timeout=90, check=False,
    )
    if proc.returncode:
        raise PackageSupplyError("PACKAGE_GIT_STEP_FAILED")
    return proc.stdout


def _blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob " + str(len(data)).encode("ascii") + b"\0" + data).hexdigest()


@dataclass(frozen=True)
class FixedPackage:
    root: Path
    commit: str
    tree_sha: str
    blobs: tuple[tuple[str, str], ...]


def package_files(package: FixedPackage) -> dict[str, Path]:
    """Return exactly the verified mounted files for input measurement.

    Revalidate after execution as well as before. The host must independently
    protect the root and use a read-only mount; this is not an ACL installer.
    """
    root = _private_root(package.root)
    inner = _private_root(root / _PACKAGE)
    if (not _sha(package.commit) or not _sha(package.tree_sha)
            or tuple(name for name, _ in package.blobs) != _NAMES
            or any(not _sha(sha) for _, sha in package.blobs)
            or set(p.name for p in root.iterdir()) != {_PACKAGE}
            or set(p.name for p in inner.iterdir()) != set(_NAMES)):
        raise PackageSupplyError("PACKAGE_LAYOUT_MISMATCH")
    files = {}
    for name, sha in package.blobs:
        path = inner / name
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o400 or info.st_nlink != 1
                or not 0 < info.st_size <= _MAX_BLOB
                or _blob_sha(path.read_bytes()) != sha):
            raise PackageSupplyError("PACKAGE_BLOB_MISMATCH")
        files[f"{_PACKAGE}/{name}"] = path
    return files


def _stage_from_git(repo: Path, root: Path, commit: str, tree_sha: str) -> FixedPackage:
    if (not _sha(commit) or not _sha(tree_sha)
            or _git(repo, "cat-file", "-t", commit) != b"commit\n"
            or _git(repo, "rev-parse", commit + "^{tree}").strip() != tree_sha.encode("ascii")):
        raise PackageSupplyError("PACKAGE_SOURCE_IDENTITY_MISMATCH")
    # Read Git objects, not a mutable checkout. Admit only the fixed package
    # layout, rejecting symlinks, executables, submodules and extra entries.
    records = _git(repo, "ls-tree", "-rz", tree_sha, "--", _PACKAGE).split(b"\0")
    blobs = {}
    for record in filter(None, records):
        meta, path = record.split(b"\t", 1)
        mode, kind, digest = meta.split()
        name = path.decode("ascii")
        sha = digest.decode("ascii")
        if (mode != b"100644" or kind != b"blob" or not _sha(sha)
                or name not in {f"{_PACKAGE}/{n}" for n in _NAMES}
                or name in blobs):
            raise PackageSupplyError("PACKAGE_LAYOUT_MISMATCH")
        blobs[name] = sha
    if set(blobs) != {f"{_PACKAGE}/{n}" for n in _NAMES}:
        raise PackageSupplyError("PACKAGE_LAYOUT_MISMATCH")
    payloads = {}
    for name, sha in blobs.items():
        size = int(_git(repo, "cat-file", "-s", sha).strip())
        if not 0 < size <= _MAX_BLOB:
            raise PackageSupplyError("PACKAGE_BLOB_SIZE_INVALID")
        data = _git(repo, "cat-file", "blob", sha)
        if len(data) != size or _blob_sha(data) != sha:
            raise PackageSupplyError("PACKAGE_BLOB_MISMATCH")
        payloads[name] = data
    root.mkdir(mode=0o700)
    created = []
    try:
        inner = root / _PACKAGE
        inner.mkdir(mode=0o700)
        for name, data in payloads.items():
            path = root / name
            with path.open("xb") as stream:
                created.append(path)
                stream.write(data)
            path.chmod(0o400)
        result = FixedPackage(root, commit, tree_sha,
                              tuple((n, blobs[f"{_PACKAGE}/{n}"]) for n in _NAMES))
        package_files(result)
        return result
    except BaseException:
        for path in created:
            path.unlink()
        if (root / _PACKAGE).is_dir():
            (root / _PACKAGE).rmdir()
        root.rmdir()
        raise


def stage_fixed_package(reader, *, approved_policy: bytes, approved_digest: str,
                        commit: str, work_root: Path) -> FixedPackage:
    """Resolve an owner-selected source and materialize just its two blobs.

    The policy must contain an explicit local-ci-package entry. Native
    success alone cannot admit a pin. No consumer-controlled policy or URL.
    """
    _private_root(work_root)
    if not _sha(commit):
        raise PackageSupplyError("PACKAGE_PIN_REQUIRED")
    resolved = resolve_fixed_reference(
        reader, approved_policy, approved_digest, repository=_REPO,
        channel=_CHANNEL, policy_revision=approved_digest, pinned_commit=commit,
    )
    if (resolved.get("status") != "RESOLVED" or resolved.get("repository") != _REPO
            or resolved.get("channel") != _CHANNEL
            or resolved.get("policy_revision") != approved_digest
            or resolved.get("commit") != commit or not _sha(resolved.get("tree_sha"))):
        raise PackageSupplyError("PACKAGE_SOURCE_NOT_ADMITTED")
    target = work_root / "fixed-package"
    if os.path.lexists(target):
        raise PackageSupplyError("PACKAGE_ALREADY_STAGED")
    with tempfile.TemporaryDirectory(prefix="package-git-", dir=work_root) as name:
        repo = Path(name)
        _git(repo, "init", "-q", "--template=")
        _git(repo, "fetch", "--no-tags", "--no-recurse-submodules", "--depth=1",
             "https://github.com/kinoko34077/devflow.git", commit)
        return _stage_from_git(repo, target, commit, resolved["tree_sha"])
