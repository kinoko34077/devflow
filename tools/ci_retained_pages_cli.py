"""Thin local handoff for a protected retained-Pages workflow.

No network download, upload, deploy, skip grant or runtime-source admission.
The host MUST admit the exact central checkout and profile digest, protect
the temporary root against other processes and avoid running candidate code.
The supplied digest is an identity check, not an authentication mechanism.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import stat
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.ci_github_evidence import parse_retained_artifact_request
from tools.ci_retained_artifact import (
    ArtifactRejected, _archive_identity, observe_retained_pages_for_target,
    validate_retained_pages_for_target,
)
from tools.devflow_mcp_core import DevflowMCPError, GitHubReader, normalize_repository
from tools.devflow_read_cli import _unique_object
from tools.reference_host_policy import fixed_policy_identity_matches


def _regular(path: Path, max_bytes: int) -> bytes:
    if path.resolve(strict=True) != path or not stat.S_ISREG(path.lstat().st_mode):
        raise ArtifactRejected("regular protected input required")
    with path.open("rb") as stream:
        raw = stream.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ArtifactRejected("protected input exceeds byte bound")
    return raw


def _json(raw: bytes) -> dict:
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    if type(obj) is not dict:
        raise ArtifactRejected("protected JSON object required")
    return obj


def read_profile(path: Path, digest: str, repository: str, target_sha: str):
    raw = _regular(path, 64 * 1024)
    if not fixed_policy_identity_matches(raw, digest):
        raise ArtifactRejected("protected profile identity mismatch")
    profile = _json(raw)
    if (set(profile) != {"schema_version", "repository", "producer", "max_archive_bytes",
                         "max_tar_bytes", "required_files"}
            or type(profile["schema_version"]) is not int or profile["schema_version"] != 1
            or profile["repository"] != normalize_repository(repository)):
        raise ArtifactRejected("protected profile scope mismatch")
    target, producer = parse_retained_artifact_request(
        {"target_sha": target_sha, "producer": profile["producer"]})
    archive_limit, tar_limit = profile["max_archive_bytes"], profile["max_tar_bytes"]
    files = profile["required_files"]
    if (type(archive_limit) is not int or archive_limit < 1
            or type(tar_limit) is not int or tar_limit < 1
            or type(files) is not list or not files
            or any(not isinstance(name, str) or not name for name in files)
            or len(set(files)) != len(files)):
        raise ArtifactRejected("protected profile bounds invalid")
    return target, producer, archive_limit, tar_limit, tuple(files)


def prepare_handoff(reader: GitHubReader, *, phase: str, repository: str,
                    target_sha: str, profile: Path, digest: str, root: Path) -> dict:
    """Observe an exact artifact or validate its raw ZIP in an isolated root."""
    if (not root.is_absolute() or root.resolve(strict=True) != root or not root.is_dir()
            or not profile.is_absolute() or phase not in ("observe", "stage")):
        raise ArtifactRejected("protected handoff root or phase invalid")
    target, producer, archive_limit, tar_limit, files = read_profile(
        profile, digest, repository, target_sha)
    record = root / "observation.json"
    raw_dir = root / "raw"
    staged = root / "staged"
    if phase == "observe":
        if any(root.iterdir()):
            raise ArtifactRejected("fresh handoff root required")
        observation = observe_retained_pages_for_target(reader, repository, target, producer)
        artifact = observation["candidate"]["artifact"]
        _archive_identity(artifact, archive_limit)
        packet = {"profile_sha256": digest, "repository": repository, "target_sha": target,
                  "observation": observation}
        data = json.dumps(packet, ensure_ascii=True, sort_keys=True, allow_nan=False).encode("ascii")
        if len(data) > 100_000:
            raise ArtifactRejected("handoff observation exceeds bound")
        with record.open("xb") as stream:
            stream.write(data)
        raw_dir.mkdir()
        return {"status": "DOWNLOAD_CANDIDATE", "artifact_id": artifact["id"],
                "run_id": observation["run_id"], "can_skip_verification": False,
                "can_authorize_publication": False}
    packet = _json(_regular(record, 100_000))
    if (set(packet) != {"profile_sha256", "repository", "target_sha", "observation"}
            or packet["profile_sha256"] != digest or packet["repository"] != repository
            or packet["target_sha"] != target
            or raw_dir.resolve(strict=True) != raw_dir or not raw_dir.is_dir()
            or staged.exists() or staged.is_symlink()):
        raise ArtifactRejected("handoff context changed")
    observation = packet["observation"]
    # The official downloader chooses the basename; never trust it as a path.
    entries = list(raw_dir.iterdir())
    if len(entries) != 1:
        raise ArtifactRejected("exactly one native raw ZIP required")
    raw = _regular(entries[0], archive_limit)
    _, payload = validate_retained_pages_for_target(
        reader, repository, target, producer, observation, raw,
        max_archive_bytes=archive_limit, max_tar_bytes=tar_limit, required_files=files)
    staged.mkdir()
    with (staged / "artifact.tar").open("xb") as stream:
        stream.write(payload)
    return {"status": "STAGED_CANDIDATE", "tar_sha256": hashlib.sha256(payload).hexdigest(),
            "tar_size": len(payload), "can_skip_verification": False,
            "can_authorize_publication": False}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("observe", "stage"))
    parser.add_argument("--repository", required=True)
    parser.add_argument("--target-sha", required=True)
    parser.add_argument("--host-profile", type=Path, required=True)
    parser.add_argument("--approved-digest", required=True)
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        result = prepare_handoff(
            GitHubReader.from_env(), phase=args.phase, repository=args.repository,
            target_sha=args.target_sha, profile=args.host_profile,
            digest=args.approved_digest, root=args.root)
    except (ArtifactRejected, DevflowMCPError, OSError, ValueError, TypeError, KeyError, RuntimeError):
        result = {"status": "HOLD", "reason": "RETAINED_PAGES_HANDOFF_UNAVAILABLE",
                  "can_skip_verification": False, "can_authorize_publication": False}
    print(json.dumps(result, ensure_ascii=True, sort_keys=True))
    return 2 if result["status"] == "HOLD" else 0


if __name__ == "__main__":
    raise SystemExit(main())
