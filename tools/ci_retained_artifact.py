"""Retain verified Pages artifact bytes without rebuilding or extracting the site.

The protected caller owns producer approval, execution source, native gates
and the publication decision. Native actions/download-artifact v8 handles the
credential and storage transport. This module checks the original ZIP bytes
against native evidence and returns the unchanged inner tar.
It never writes a GitHub object, uploads, deploys or grants a skip.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import io
import json
import re
import tarfile
import zipfile

from tools.ci_github_evidence import (
    ArtifactProducer, read_pr_verification, read_retained_artifact_candidate,
)
from tools.devflow_mcp_core import DevflowMCPError, GitHubReader, normalize_repository
from tools.generated_artifact_contract import ArtifactRejected, read_regular_zip_member


def _archive_identity(artifact: dict, max_archive_bytes: int) -> tuple[int, str]:
    if type(artifact) is not dict:
        raise ArtifactRejected("native archive identity unavailable")
    size, digest = artifact.get("size_in_bytes"), artifact.get("digest")
    if (type(max_archive_bytes) is not int or type(size) is not int
            or not 0 < size <= max_archive_bytes or not isinstance(digest, str)
            or re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is None):
        raise ArtifactRejected("native archive identity or byte bound invalid")
    return size, digest


def read_verified_pages_tar(raw: bytes, artifact: dict, *, max_archive_bytes: int,
                            max_tar_bytes: int, required_files: tuple[str, ...] = ()) -> bytes:
    """Check the native ZIP and the opaque Pages tar; return the same tar bytes.

    No filesystem extraction. Approved file presence is a caller-owned
    site-specific check, not an independent build or test.
    """
    size, digest = _archive_identity(artifact, max_archive_bytes)
    if (type(raw) is not bytes or len(raw) != size
            or "sha256:" + hashlib.sha256(raw).hexdigest() != digest):
        raise ArtifactRejected("native archive byte identity mismatch")
    try:
        with zipfile.ZipFile(io.BytesIO(raw), "r") as archive:
            members = archive.infolist()
            if len(members) != 1 or members[0].orig_filename != "artifact.tar":
                raise ArtifactRejected("Pages archive must contain only artifact.tar")
            payload = read_regular_zip_member(archive, members[0], max_bytes=max_tar_bytes)
    except (zipfile.BadZipFile, zipfile.LargeZipFile, RuntimeError, EOFError, OSError) as exc:
        raise ArtifactRejected("invalid Pages ZIP") from None

    # Inspect, but never extract or repackage. Reject ambiguous paths and
    # special members that would make transfer unsafe at the Pages boundary.
    entries = {}
    try:
        with tarfile.open(fileobj=io.BytesIO(payload), mode="r:") as archive:
            for member in archive:
                name = member.name
                if name.startswith("./"):
                    name = name[2:]
                if name in ("", ".") and member.isdir():
                    name = "."
                else:
                    if member.isdir():
                        name = name.rstrip("/")
                    if (not name or name.startswith("/") or "\\" in name
                            or any(ord(c) < 32 or ord(c) == 127 for c in name)
                            or re.match(r"^[A-Za-z]:", name)
                            or any(p in ("", ".", "..") for p in name.split("/"))):
                        raise ArtifactRejected("unsafe Pages tar path")
                if (name in entries
                        or member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE)
                        or member.sparse is not None or member.size < 0
                        or member.offset_data + member.size > len(payload)
                        or (member.isdir() and member.size != 0)):
                    raise ArtifactRejected("ambiguous or nonregular Pages tar entry")
                entries[name] = member.isdir()
            tail = payload[archive.offset:]
            if len(payload) % 512 or len(tail) < 1024 or any(tail):
                raise ArtifactRejected("invalid Pages tar terminator")
    except (tarfile.TarError, EOFError, OSError, ValueError) as exc:
        raise ArtifactRejected("invalid Pages tar") from None
    for name in entries:
        parts = name.split("/")
        if any(entries.get("/".join(parts[:i])) is False for i in range(1, len(parts))):
            raise ArtifactRejected("Pages tar file/directory conflict")
    if not any(not directory for directory in entries.values()):
        raise ArtifactRejected("empty Pages tar")
    if any(entries.get(name) is not False for name in required_files):
        raise ArtifactRejected("required Pages file unavailable")
    return payload


def discover_retained_pages_source(reader: GitHubReader, repository: str, target_sha: str,
                                   producer: ArtifactProducer) -> tuple[int, int]:
    """Find the native merged PR and its newest exact-head producer run.

    Only a complete bounded lookup is usable. Never search older successes
    to override a newer failed or active run. The existing candidate checker
    subsequently authenticates native run/job/checkout/target observations.
    """
    if not isinstance(producer, ArtifactProducer) or not producer.valid():
        raise ArtifactRejected("retained producer requirement invalid")
    repository = normalize_repository(repository)
    try:
        links = reader.get_commit_pull_requests(repository, target_sha)
        matching = [p for p in links if p.get("state") == "closed"
                    and p.get("merge_commit_sha") == target_sha]
        if len(matching) != 1:
            raise ArtifactRejected("merged PR source not unique")
        number = matching[0].get("number")
        if type(number) is not int or number < 1:
            raise ArtifactRejected("merged PR source invalid")
        pr = read_pr_verification(reader, repository, number, include_source_identity=True)
        candidate = pr.get("candidate", {})
        source = pr.get("source_identity", {})
        head_ref = source.get("head_ref")
        if (pr.get("status") != "OBSERVED" or candidate.get("kind") != "MERGED_COMMIT"
                or candidate.get("sha") != target_sha or source.get("base_ref") != producer.branch
                or any(type(source.get(k)) is not int or source[k] != producer.repository_id
                       for k in ("head_repository_id", "base_repository_id"))
                or not isinstance(head_ref, str) or not head_ref
                or reader.get_branch_head(repository, producer.branch) != target_sha):
            raise ArtifactRejected("current merged PR source unavailable")
        packet = reader.get_fixed_pr_workflow_runs(
            repository, producer.workflow_id, pr["head_sha"], head_ref)
    except DevflowMCPError:
        raise ArtifactRejected("retained source lookup unavailable") from None
    records, count = packet.get("workflow_runs"), packet.get("total_count")
    if (type(count) is not int or count < 1 or not isinstance(records, list)
            or count != len(records)):
        raise ArtifactRejected("producer run coverage unavailable")
    ids, numbers = set(), set()
    for run in records:
        if not isinstance(run, dict):
            raise ArtifactRejected("producer run identity invalid")
        run_id, run_number = run.get("id"), run.get("run_number")
        if (type(run_id) is not int or run_id < 1 or run_id in ids
                or type(run_number) is not int or run_number < 1 or run_number in numbers
                or run.get("event") != "pull_request" or run.get("head_sha") != pr["head_sha"]
                or run.get("head_branch") != head_ref or run.get("workflow_id") != producer.workflow_id
                or run.get("path") != producer.workflow_path
                or any(not isinstance(run.get(key), dict)
                       or type(run[key].get("id")) is not int
                       or run[key]["id"] != producer.repository_id
                       for key in ("repository", "head_repository"))):
            raise ArtifactRejected("producer run identity invalid")
        ids.add(run_id)
        numbers.add(run_number)
    latest = max(records, key=lambda run: run["run_number"])
    if latest.get("status") != "completed" or latest.get("conclusion") != "success":
        raise ArtifactRejected("latest producer run not successful")
    return number, latest["id"]


def observe_retained_pages_for_target(
    reader: GitHubReader, repository: str, target_sha: str, producer: ArtifactProducer,
) -> dict:
    """Select the exact native artifact ID for a protected native download step.

    The caller must independently admit the producer and runtime source.
    An official action may download this one ID with skip-decompress=true,
    digest-mismatch=error, and the same repository/run ID into a fresh
    isolated directory. This function grants no publication or skip.
    """
    number, run_id = discover_retained_pages_source(reader, repository, target_sha, producer)
    result = read_retained_artifact_candidate(
        reader, repository, number, target_sha, run_id, producer,
        now=datetime.now(timezone.utc),
    )
    if (result.get("status") != "OBSERVED" or result.get("candidate_kind") != "MERGED_COMMIT"
            or result.get("decision", {}).get("action") != "REUSE_CANDIDATE"):
        raise ArtifactRejected("current merged artifact candidate unavailable")
    if discover_retained_pages_source(reader, repository, target_sha, producer) != (number, run_id):
        raise ArtifactRejected("producer source changed during observation")
    return {"pr_number": number, "run_id": run_id, "candidate": result}


def validate_retained_pages_for_target(
    reader: GitHubReader, repository: str, target_sha: str, producer: ArtifactProducer,
    observation: dict, raw: bytes, *, max_archive_bytes: int, max_tar_bytes: int,
    required_files: tuple[str, ...] = (),
) -> tuple[dict, bytes]:
    """Verify native-downloaded ZIP, then reobserve the exact current source.

    No custom token or redirect handling. The original native size/digest
    are checked even when the downloader reports success. A changed PR,
    target, run/attempt, artifact or expiry is not reusable.
    """
    if (type(observation) is not dict
            or type(observation.get("candidate")) is not dict
            or observation["candidate"].get("status") != "OBSERVED"
            or observation["candidate"].get("candidate_kind") != "MERGED_COMMIT"
            or observation["candidate"].get("decision", {}).get("action") != "REUSE_CANDIDATE"):
        raise ArtifactRejected("retained artifact observation unavailable")
    artifact = observation["candidate"].get("artifact")
    payload = read_verified_pages_tar(raw, artifact, max_archive_bytes=max_archive_bytes,
                                      max_tar_bytes=max_tar_bytes, required_files=required_files)
    # The two native steps exchange JSON: tuple-valued provenance is
    # represented by an array on disk. Compare canonical JSON, not the
    # incidental Python container type, without discarding any field.
    current = observe_retained_pages_for_target(reader, repository, target_sha, producer)
    if json.dumps(current, sort_keys=True, allow_nan=False) != json.dumps(
            observation, sort_keys=True, allow_nan=False):
        raise ArtifactRejected("artifact candidate changed during transfer")
    return observation, payload
