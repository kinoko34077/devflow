"""Compose existing trusted Base host materials in a fresh execution root.

The host owner admits the exact Base/devflow checkouts and policy digest before
calling this module. This is not source admission, a credential handler, a
checkout tool, or an ACL installer. Never invoke it from consumer-controlled
code or accept any of its authority inputs from a Bootstrap Request.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from pathlib import Path
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.reference_host_policy import resolve_fixed_reference
from tools.devflow_mcp_core import DevflowMCPError, GitHubReader


class ReferenceHostStageError(RuntimeError):
    pass


def _fixed_file(root: Path, relative: str) -> Path:
    path = root / relative
    if path.resolve(strict=True) != path or not path.is_file():
        raise ReferenceHostStageError("Required fixed host material is unavailable")
    return path


def _executable(path: Path) -> str:
    if not path.is_absolute():
        raise ReferenceHostStageError("Absolute host executable required")
    resolved = path.resolve(strict=True)
    if not resolved.is_file():
        raise ReferenceHostStageError("Host executable unavailable")
    return str(resolved)


def stage_reference_host(
    host_root: Path,
    *,
    git_executable: Path,
    python_executable: Path,
    channel: str,
    approved_policy: bytes,
    approved_digest: str,
    trusted_verify: bytes | None = None,
) -> Path:
    """Populate the existing fixed profile contract without overwriting files.

    The separately protected execution root contains independently admitted
    base-source and devflow-source checkouts. Their provenance and protection
    are prerequisites, not established by these path/byte checks.
    """
    if (not host_root.is_absolute() or not host_root.is_dir()
            or host_root.resolve(strict=True) != host_root):
        raise ReferenceHostStageError("Canonical trusted host root required")
    if (not isinstance(channel, str) or not channel.strip()
            or not isinstance(approved_policy, bytes) or not approved_policy
            or hashlib.sha256(approved_policy).hexdigest() != approved_digest):
        raise ReferenceHostStageError("Host policy identity mismatch")
    _fixed_file(host_root, "base-source/project/src/reference-cli.ps1")
    _fixed_file(host_root, "devflow-source/tools/reference_host_policy.py")
    profile = _fixed_file(
        host_root, "base-source/project/templates/reference-host/reference-host-profile.ps1"
    ).read_bytes()
    if not profile.decode("utf-8-sig").strip():
        raise ReferenceHostStageError("Empty host profile")
    if trusted_verify is not None and (
        not isinstance(trusted_verify, bytes)
        or not trusted_verify.decode("utf-8-sig").strip()
    ):
        raise ReferenceHostStageError("Empty or invalid trusted Verify")
    config = {
        "git_executable": _executable(git_executable),
        "python_executable": _executable(python_executable),
        "channel": channel,
        "policy_revision": approved_digest,
    }
    names = (
        "reference-host-config.json",
        "reference-host-policy.toml",
        "verify.yml",
        "reference-host-profile.ps1",
    )
    # A fresh host only. In particular, absence of a Verify input must not
    # accidentally reuse an old Verify from a different execution.
    if any(os.path.lexists(host_root / name) for name in names):
        raise ReferenceHostStageError("Host material already exists")
    payloads = [
        (names[0], (json.dumps(config, ensure_ascii=True) + "\n").encode("ascii")),
        (names[1], approved_policy),
    ]
    if trusted_verify is not None:
        payloads.append((names[2], trusted_verify))
    # The profile is the callable entry, published last.
    payloads.append((names[3], profile))
    created: list[Path] = []
    completed = False
    try:
        for name, content in payloads:
            target = host_root / name
            with target.open("xb") as stream:
                created.append(target)
                stream.write(content)
        completed = True
    finally:
        if not completed:
            for target in reversed(created):
                target.unlink()
    return host_root / names[3]


def render_reference_verify_caller(source_sha: str) -> bytes:
    """Extend the existing one-job Verify template with an immutable action.

    The admitted central source SHA is provided by the trusted host owner,
    never a repository Bootstrap Request. This initial fixed-source caller
    is for representative acceptance, not automatic channel promotion.
    """
    if not isinstance(source_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", source_sha):
        raise ReferenceHostStageError("Immutable Verify source SHA required")
    source = Path(__file__).resolve().parents[1] / "templates/bootstrap/verify.yml"
    legacy = source.read_bytes()
    # Do not silently append a step to a changed or multi-job template.
    template = legacy.decode("utf-8")
    jobs = template.split("\njobs:\n")
    if (len(jobs) != 2
            or re.findall(r"(?m)^  ([a-zA-Z0-9_-]+):\s*$", jobs[1]) != ["verify"]
            or "    name: verify\n" not in jobs[1]
            or "    steps:\n" not in jobs[1]):
        raise ReferenceHostStageError("Existing Verify template contract changed")
    return legacy.rstrip(b"\r\n") + (
        "\n      - name: Run admitted central Base verification\n"
        "        uses: kinoko34077/devflow/actions/reference-verify@" + source_sha + "\n"
    ).encode("ascii")


def _admitted_native_source(
    reader: GitHubReader, approved_policy: bytes, approved_digest: str,
) -> str:
    """Select the exact approved native source for protected host composition."""
    decision = resolve_fixed_reference(
        reader, approved_policy, approved_digest,
        repository="kinoko34077/devflow", channel="native-verify-v1",
        policy_revision=approved_digest,
    )
    if (decision.get("status") != "RESOLVED" or decision.get("mode") != "CURRENT"
            or decision.get("repository") != "kinoko34077/devflow"
            or decision.get("repository_id") != 1385584542
            or decision.get("channel") != "native-verify-v1"
            or decision.get("policy_revision") != approved_digest):
        raise ReferenceHostStageError("Native Verify source is not admitted")
    commit = decision.get("commit")
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ReferenceHostStageError("Native Verify source is not immutable")
    return commit


def render_admitted_reference_verify_caller(
    reader: GitHubReader, approved_policy: bytes, approved_digest: str,
) -> bytes:
    """Select the single approved native caller using existing fixed evidence."""
    return render_reference_verify_caller(
        _admitted_native_source(reader, approved_policy, approved_digest))


def render_reference_metadata_caller(source_sha: str, *, dynamic: bool = False) -> bytes:
    """Render a thin fixed-source caller for representative acceptance.

    The host owner selects the admitted source. A consumer needs only its
    reviewed producer descriptor and its own native Verify recipe. This
    fixed form is not the final dynamic channel and grants no CI authority.
    """
    if not isinstance(source_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", source_sha):
        raise ReferenceHostStageError("Immutable metadata source SHA required")
    template_name = ("pr-owner-metadata-dynamic.yml" if dynamic
                     else "pr-owner-metadata.yml")
    template = (Path(__file__).resolve().parents[1]
                / "templates/bootstrap" / template_name).read_bytes()
    token = b"@APPROVED_NATIVE_SOURCE@"
    if template.count(token) != 1:
        raise ReferenceHostStageError("Metadata caller template contract changed")
    return template.replace(token, b"@" + source_sha.encode("ascii"))


def render_admitted_reference_metadata_caller(
    reader: GitHubReader, approved_policy: bytes, approved_digest: str,
) -> bytes:
    """Reuse the existing fixed resolver, not consumer-selected code.

    The tracked producer declaration first appeared with the shared native
    entry. Older approved packages without it are not compatible callers.
    """
    source = _admitted_native_source(reader, approved_policy, approved_digest)
    try:
        descriptor = reader.get_file("kinoko34077/devflow",
                                     ".devflow/native-ci-producer.json", ref=source)
    except DevflowMCPError as exc:
        raise ReferenceHostStageError("Native metadata capability unavailable") from exc
    if (not isinstance(descriptor, dict)
            or not isinstance(descriptor.get("sha"), str)
            or not re.fullmatch(r"[0-9a-f]{40}", descriptor["sha"])):
        raise ReferenceHostStageError("Native metadata capability unavailable")
    return render_reference_metadata_caller(source)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host-root", type=Path, required=True)
    parser.add_argument("--git-executable", type=Path, required=True)
    parser.add_argument("--python-executable", type=Path, required=True)
    parser.add_argument("--channel", required=True)
    parser.add_argument("--approved-policy", type=Path, required=True)
    parser.add_argument("--approved-digest", required=True)
    verify = parser.add_mutually_exclusive_group()
    verify.add_argument("--trusted-verify", type=Path)
    verify.add_argument("--verify-source-sha")
    verify.add_argument("--admitted-native-verify", action="store_true")
    args = parser.parse_args(argv)
    try:
        if not args.approved_policy.is_absolute() or (
            args.trusted_verify is not None and not args.trusted_verify.is_absolute()
        ):
            raise ReferenceHostStageError("Absolute authority input required")
        policy_bytes = args.approved_policy.read_bytes()
        trusted_verify = (
            render_admitted_reference_verify_caller(
                GitHubReader.from_env(), policy_bytes, args.approved_digest)
            if args.admitted_native_verify else
            render_reference_verify_caller(args.verify_source_sha)
            if args.verify_source_sha is not None else
            args.trusted_verify.read_bytes() if args.trusted_verify else None
        )
        stage_reference_host(
            args.host_root,
            git_executable=args.git_executable,
            python_executable=args.python_executable,
            channel=args.channel,
            approved_policy=policy_bytes,
            approved_digest=args.approved_digest,
            trusted_verify=trusted_verify,
        )
    except (OSError, ValueError, ReferenceHostStageError):
        print("Trusted reference host staging failed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
