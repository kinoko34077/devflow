"""Retain verified Pages artifact bytes without rebuilding or extracting the site.

The protected caller owns producer approval, execution source, native gates
and the publication decision. This module downloads only a specific native
artifact, checks the archive bytes, and returns the unchanged inner tar.
It never writes a GitHub object, uploads, deploys or grants a skip.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import io
import re
import tarfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile

from tools.ci_github_evidence import (
    ArtifactProducer, read_pr_verification, read_retained_artifact_candidate,
)
from tools.devflow_mcp_core import DevflowMCPError, GitHubReader, normalize_repository
from tools.generated_artifact_contract import ArtifactRejected, read_regular_zip_member
from tools.github_http_boundary import open_no_redirect, require_github_api_url


def _archive_identity(artifact: dict, max_archive_bytes: int) -> tuple[int, str]:
    if type(artifact) is not dict:
        raise ArtifactRejected("native archive identity unavailable")
    size, digest = artifact.get("size_in_bytes"), artifact.get("digest")
    if (type(max_archive_bytes) is not int or type(size) is not int
            or not 0 < size <= max_archive_bytes or not isinstance(digest, str)
            or re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is None):
        raise ArtifactRejected("native archive identity or byte bound invalid")
    return size, digest


def _storage_location(location: str) -> str:
    # GitHub REST returns a short-lived signed Azure Actions results URL.
    # Only this observed storage family is admitted; no caller-provided URL,
    # no forwarded bearer, no subsequent redirect. Other storage is a safe
    # unavailable candidate, never an authorization to relax the boundary.
    if (not isinstance(location, str) or not location
            or any(ord(c) <= 32 or ord(c) == 127 or c.isspace() for c in location)
            or "\\" in location or "#" in location):
        raise ArtifactRejected("artifact storage destination rejected")
    try:
        parts = urllib.parse.urlsplit(location)
        if (parts.scheme != "https" or parts.username is not None
                or parts.password is not None or parts.port not in (None, 443)
                or not re.fullmatch(r"productionresults[a-z0-9]+\.blob\.core\.windows\.net",
                                    parts.hostname or "")
                or not parts.path.startswith("/") or not parts.query):
            raise ValueError()
    except ValueError:
        raise ArtifactRejected("artifact storage destination rejected") from None
    return location


def download_retained_archive(repository: str, artifact: dict, *, token: str,
                              max_archive_bytes: int) -> bytes:
    """Read exact native artifact ZIP through the existing HTTP boundary."""
    size, digest = _archive_identity(artifact, max_archive_bytes)
    artifact_id = artifact.get("id")
    if type(artifact_id) is not int or artifact_id <= 0 or not isinstance(token, str) or not token:
        raise ArtifactRejected("native artifact read identity invalid")
    repository = normalize_repository(repository)
    url = require_github_api_url(f"https://api.github.com/repos/{repository}/actions/artifacts/{artifact_id}/zip")
    try:
        req = urllib.request.Request(url, headers={
            "Authorization": "Bearer " + token,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "devflow-retained-artifact",
        })
        try:
            with open_no_redirect(req, timeout=30):
                raise ArtifactRejected("native artifact redirect unavailable")
        except urllib.error.HTTPError as exc:
            with exc:
                if exc.code != 302:
                    raise ArtifactRejected("native artifact read unavailable") from None
                location = _storage_location(exc.headers.get("Location", ""))
        # Deliberately use a new request with no authorization header.
        storage_req = urllib.request.Request(location, headers={"Accept": "application/octet-stream"})
        with open_no_redirect(storage_req, timeout=60) as response:
            if response.status != 200:
                raise ArtifactRejected("artifact storage read unavailable")
            raw = response.read(size + 1)
    except (OSError, ValueError, urllib.error.URLError, RuntimeError) as exc:
        # Never leak a signed URL, credential, response body or redirect exception.
        raise ArtifactRejected("retained artifact read failed") from None
    if len(raw) != size or "sha256:" + hashlib.sha256(raw).hexdigest() != digest:
        raise ArtifactRejected("native archive byte identity mismatch")
    return raw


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


def prepare_retained_pages(
    reader: GitHubReader, repository: str, pr_number: int, target_sha: str,
    run_id: int, producer: ArtifactProducer, *, token: str,
    max_archive_bytes: int, max_tar_bytes: int, required_files: tuple[str, ...] = (),
) -> tuple[dict, bytes]:
    """Prepare unchanged bytes for a trusted caller; never a publication grant.

    Only a merged target that remains current may stage a candidate. The
    caller must authenticate the producer and enforce its native/publication
    gates independently, including a target check at actual use.
    """
    def observe():
        return read_retained_artifact_candidate(
            reader, repository, pr_number, target_sha, run_id, producer,
            now=datetime.now(timezone.utc),
        )
    before = observe()
    if (before.get("status") != "OBSERVED" or before.get("candidate_kind") != "MERGED_COMMIT"
            or before.get("decision", {}).get("action") != "REUSE_CANDIDATE"):
        raise ArtifactRejected("current merged artifact candidate unavailable")
    artifact = before["artifact"]
    raw = download_retained_archive(repository, artifact, token=token, max_archive_bytes=max_archive_bytes)
    payload = read_verified_pages_tar(raw, artifact, max_archive_bytes=max_archive_bytes,
                                      max_tar_bytes=max_tar_bytes, required_files=required_files)
    if observe() != before:
        raise ArtifactRejected("artifact candidate changed during transfer")
    return before, payload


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


def prepare_retained_pages_for_target(
    reader: GitHubReader, repository: str, target_sha: str, producer: ArtifactProducer,
    *, token: str, max_archive_bytes: int, max_tar_bytes: int, required_files: tuple[str, ...] = (),
) -> tuple[dict, bytes]:
    """Compose native source discovery with the existing transfer candidate."""
    number, run_id = discover_retained_pages_source(reader, repository, target_sha, producer)
    result, payload = prepare_retained_pages(
        reader, repository, number, target_sha, run_id, producer,
        token=token, max_archive_bytes=max_archive_bytes, max_tar_bytes=max_tar_bytes,
        required_files=required_files,
    )
    # A newer producer run may have arrived while bytes were being fetched.
    if discover_retained_pages_source(reader, repository, target_sha, producer) != (number, run_id):
        raise ArtifactRejected("producer source changed during transfer")
    return result, payload
