"""Fixed-reference resolver for a separately protected, explicitly approved host.

Only the host owner supplies the absolute policy path and its trusted SHA-256.
This module is NOT an authentication mechanism or public service. Its output
must not be trusted from a consumer-controlled invocation or checkout.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import sys
import tomllib

# A protected host may invoke this exact script with Python -I -B. Never
# import policy/implementation from the consumer's current working directory.
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.ci_github_evidence import (
    FixedSourceRequirement, read_fixed_source_verification,
    valid_fixed_source_requirement, read_scoped_tree_identity,
)
from tools.devflow_mcp_core import DevflowMCPError, GitHubReader

_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_TREE = re.compile(r"[0-9a-f]{40}\Z")
_MAX_POLICY_BYTES = 64 * 1024
_FIELDS = frozenset({
    "repository", "repository_id", "channel", "commit", "tree_sha",
    "branch", "workflow_id", "workflow_path", "required_jobs",
})


def _blocked(reason: str) -> dict:
    return {"status": "BLOCKED", "reason": reason}



class FixedPolicyError(ValueError):
    """Structural policy rejection; not an admission decision."""


def fixed_policy_identity_matches(policy_bytes: bytes, approved_digest: str) -> bool:
    return (type(policy_bytes) is bytes and 0 < len(policy_bytes) <= _MAX_POLICY_BYTES
            and type(approved_digest) is str and _DIGEST.fullmatch(approved_digest) is not None
            and hashlib.sha256(policy_bytes).hexdigest() == approved_digest)


def parse_fixed_policy_structure(policy_bytes: bytes, policy_revision: str) -> tuple[dict, dict]:
    """Validate every source entry, without native reads or approval.

    Callers check exact policy identity separately. A valid structure does
    not establish that the bytes or the source revision are authorized.
    """
    try:
        policy = tomllib.loads(policy_bytes.decode("utf-8"))
    except (UnicodeError, ValueError, RecursionError):
        raise FixedPolicyError("HOST_POLICY_INVALID")
    if (set(policy) != {"schema_version", "sources"}
            or type(policy["schema_version"]) is not int or policy["schema_version"] != 1
            or type(policy["sources"]) is not list or not policy["sources"]):
        raise FixedPolicyError("HOST_POLICY_INVALID")
    entries = {}
    for source in policy["sources"]:
        if (type(source) is not dict or set(source) != _FIELDS
                or type(source["required_jobs"]) is not list
                or type(source["tree_sha"]) is not str or not _TREE.fullmatch(source["tree_sha"])):
            raise FixedPolicyError("HOST_POLICY_INVALID")
        required = FixedSourceRequirement(
            repository=source["repository"], repository_id=source["repository_id"],
            channel=source["channel"], policy_revision=policy_revision,
            commit=source["commit"], branch=source["branch"],
            workflow_id=source["workflow_id"], workflow_path=source["workflow_path"],
            required_jobs=tuple(source["required_jobs"]),
        )
        if not valid_fixed_source_requirement(required):
            raise FixedPolicyError("HOST_POLICY_INVALID")
        key = (required.repository, required.channel)
        if key in entries:
            raise FixedPolicyError("HOST_POLICY_SOURCE_AMBIGUOUS")
        entries[key] = (required, source["tree_sha"])
    return policy, entries


def resolve_fixed_reference(
    reader: GitHubReader, policy_bytes: bytes, approved_digest: str,
    *, repository: str, channel: str, policy_revision: str, pinned_commit: str = "",
) -> dict:
    """Resolve a fixed policy entry and current native evidence, or deny.

    The caller must independently establish that the policy digest and bytes
    are approved, the implementation is trusted, and the host is protected.
    Native success alone never adds a policy entry. No automatic OFFLINE.
    """
    if (not fixed_policy_identity_matches(policy_bytes, approved_digest)
            or policy_revision != approved_digest):
        return _blocked("HOST_POLICY_IDENTITY_MISMATCH")
    if (type(repository) is not str or type(channel) is not str
            or type(pinned_commit) is not str
            or pinned_commit and not _TREE.fullmatch(pinned_commit)):
        return _blocked("REFERENCE_REQUEST_INVALID")
    try:
        _, entries = parse_fixed_policy_structure(policy_bytes, approved_digest)
    except FixedPolicyError as exc:
        return _blocked(str(exc))
    entry = entries.get((repository, channel))
    if entry is None:
        return _blocked("REFERENCE_SOURCE_NOT_APPROVED")
    required, tree = entry
    if pinned_commit and pinned_commit != required.commit:
        return _blocked("REFERENCE_PIN_NOT_APPROVED")

    evidence = read_fixed_source_verification(reader, required)
    if evidence.get("status") != "NATIVE_SOURCE_CANDIDATE":
        return _blocked("REFERENCE_NATIVE_EVIDENCE_UNAVAILABLE")
    if evidence.get("tree_sha") != tree:
        return _blocked("REFERENCE_TREE_MISMATCH")
    # The fixed approved entry + current native evidence, not a generic run
    # success, is the resolution. Base separately verifies the Git snapshot.
    return {
        "status": "RESOLVED", "repository": required.repository,
        "repository_id": required.repository_id, "channel": required.channel,
        "policy_revision": approved_digest, "commit": required.commit,
        "mode": "CURRENT", "tree_sha": tree,
        "source_ref": evidence["source_ref"],
        "requires_source_revalidation": True,
    }



@dataclass(frozen=True)
class ReleaseChannel:
    """Host-selected publisher and guarantees, not release-controlled input.

    The owner must separately approve this channel, its publisher governance
    and the protected dispatcher. The native latest release is the single
    stable channel pointer; an unrelated/invalid latest release causes HOLD,
    not a search for some older or less restrictive release.
    """
    repository: str
    repository_id: int
    channel: str
    publisher_id: int
    branch: str
    workflow_id: int
    workflow_path: str
    required_jobs: tuple[str, ...]


_CENTRAL_POLICY_REPO = "kinoko34077/devflow"
_CENTRAL_POLICY_PATHS = (
    "actions/reference-verify/reference-host-policy.toml",
    "actions/reference-verify/reference-host-policy.sha256",
)


def observe_central_policy_scope(reader: GitHubReader) -> dict:
    """Exact data-only observation; not authorization of the mutable branch.

    A separately admitted host must establish the central branch governance.
    No executable files are loaded from this branch.
    """
    commit = reader.get_branch_head(_CENTRAL_POLICY_REPO, "main")
    scope = read_scoped_tree_identity(reader, _CENTRAL_POLICY_REPO, commit,
                                      _CENTRAL_POLICY_PATHS)
    rows = scope.get("entries")
    if (scope.get("status") != "OBSERVED" or scope.get("commit_sha") != commit
            or scope.get("repository") != _CENTRAL_POLICY_REPO
            or not isinstance(rows, list) or len(rows) != 2
            or any(not isinstance(row, dict) or row.get("present") is not True
                   or row.get("mode") != "100644" or row.get("type") != "blob"
                   or not isinstance(row.get("sha"), str) or not _TREE.fullmatch(row["sha"])
                   for row in rows)):
        raise FixedPolicyError("CENTRAL_POLICY_SCOPE_UNAVAILABLE")
    blobs = {row.get("path"): row["sha"] for row in rows}
    if set(blobs) != set(_CENTRAL_POLICY_PATHS):
        raise FixedPolicyError("CENTRAL_POLICY_SCOPE_UNAVAILABLE")
    return {"commit": commit, "blobs": blobs}


def read_central_policy_snapshot(reader: GitHubReader) -> tuple[bytes, str, dict]:
    """Read only the existing policy and digest, bound to exact Git blobs.

    The digest accompanies data and is not independent approval. A snapshot
    from this function must never establish host or publisher authority.
    """
    scope = observe_central_policy_scope(reader)
    payloads = []
    for path in _CENTRAL_POLICY_PATHS:
        file = reader.get_file(_CENTRAL_POLICY_REPO, path, ref=scope["commit"])
        if not isinstance(file, dict) or not isinstance(file.get("content"), str):
            raise FixedPolicyError("CENTRAL_POLICY_FILE_UNAVAILABLE")
        data = file["content"].encode("utf-8")
        expected = scope["blobs"][path]
        if (len(data) > _MAX_POLICY_BYTES or file.get("sha") != expected
                or hashlib.sha1(b"blob " + str(len(data)).encode("ascii")
                                + b"\0" + data).hexdigest() != expected):
            raise FixedPolicyError("CENTRAL_POLICY_BLOB_MISMATCH")
        payloads.append(data)
    policy, digest_bytes = payloads
    try:
        digest = digest_bytes.decode("ascii").strip()
    except UnicodeError:
        raise FixedPolicyError("CENTRAL_POLICY_DIGEST_INVALID") from None
    if not fixed_policy_identity_matches(policy, digest):
        raise FixedPolicyError("CENTRAL_POLICY_DIGEST_INVALID")
    parse_fixed_policy_structure(policy, digest)
    return policy, digest, scope


def central_policy_scope_matches(reader: GitHubReader, initial: dict) -> bool:
    """Recheck only policy objects; unrelated central commits do not revoke."""
    try:
        return observe_central_policy_scope(reader)["blobs"] == initial["blobs"]
    except (DevflowMCPError, FixedPolicyError, TypeError, ValueError, KeyError):
        return False


def approved_release_requirement(
    channel: ReleaseChannel, policy_bytes: bytes, approved_digest: str,
) -> tuple[FixedSourceRequirement, str] | None:
    """Reuse the host's separately approved fixed policy for a release.

    The publisher is still a separately admitted host profile value. This
    compares source/guarantees only, never establishes policy authority.
    """
    if (not isinstance(channel, ReleaseChannel)
            or not fixed_policy_identity_matches(policy_bytes, approved_digest)):
        return None
    try:
        _, entries = parse_fixed_policy_structure(policy_bytes, approved_digest)
    except FixedPolicyError:
        return None
    entry = entries.get((channel.repository, channel.channel))
    if entry is None:
        return None
    required, _ = entry
    if (required.repository_id, required.branch, required.workflow_id,
            required.workflow_path, required.required_jobs) != (
            channel.repository_id, channel.branch, channel.workflow_id,
            channel.workflow_path, channel.required_jobs):
        return None
    return entry


def _release_identity(release: object, channel: ReleaseChannel) -> tuple | None:
    if type(release) is not dict:
        return None
    author = release.get("author")
    tag = release.get("tag_name")
    published = release.get("published_at")
    try:
        when = datetime.fromisoformat(published.replace("Z", "+00:00")) if isinstance(published, str) else None
    except ValueError:
        when = None
    if (release.get("immutable") is not True or release.get("draft") is not False
            or release.get("prerelease") is not False
            or type(release.get("id")) is not int or release["id"] < 1
            or type(author) is not dict or type(author.get("id")) is not int
            or author["id"] != channel.publisher_id
            or not isinstance(tag, str)
            or not re.fullmatch(re.escape(channel.channel) + r"-[0-9a-f]{40}", tag)
            or release.get("html_url") != f"https://github.com/{channel.repository}/releases/tag/{tag}"
            or when is None or when.utcoffset() is None):
        return None
    return release["id"], author["id"], tag, published


def _read_release_selection(reader: GitHubReader, channel: ReleaseChannel,
                            selected_tag: str | None) -> dict | None:
    # Latest is discovery only. An admitted policy selects one immutable
    # release directly, so publishing another release cannot interrupt it.
    if selected_tag is None:
        return reader.get_latest_release(channel.repository)
    return reader.get_release_by_tag(channel.repository, selected_tag)


def release_source_pointer_matches(
    reader: GitHubReader, channel: ReleaseChannel, candidate: dict, *,
    selected_by_policy: bool = False,
) -> bool:
    """Re-read the same release selection and tag after a source fetch.

    The protected caller owns policy selection and revalidates its snapshot
    separately. A missing, changed or unproven release is not a fallback.
    """
    if (not isinstance(channel, ReleaseChannel) or type(candidate) is not dict
            or candidate.get("status") != "RELEASE_SOURCE_CANDIDATE"
            or candidate.get("can_authorize_execution") is not False
            or candidate.get("repository") != channel.repository
            or candidate.get("repository_id") != channel.repository_id
            or candidate.get("channel") != channel.channel
            or candidate.get("publisher_id") != channel.publisher_id):
        return False
    tag, commit = candidate.get("tag"), candidate.get("commit")
    digest = candidate.get("approved_policy_digest")
    if (type(commit) is not str or _TREE.fullmatch(commit) is None
            or tag != channel.channel + "-" + commit
            or type(selected_by_policy) is not bool
            or (selected_by_policy and (not isinstance(digest, str) or not _DIGEST.fullmatch(digest)))
            or (not selected_by_policy and digest is not None)):
        return False
    expected = (candidate.get("release_id"), candidate.get("publisher_id"),
                tag, candidate.get("published_at"))
    try:
        return (_release_identity(_read_release_selection(
                    reader, channel, tag if selected_by_policy else None), channel)
                == expected and reader.get_release_tag_commit(channel.repository, tag) == commit)
    except (DevflowMCPError, TypeError, ValueError, KeyError):
        return False


def observe_immutable_release_source(
    reader: GitHubReader, channel: ReleaseChannel, *,
    approved_policy: tuple[bytes, str] | None = None,
) -> dict:
    """Resolve immutable release source evidence through the existing CI core.

    The tag format is <channel>-<exact commit>. With admitted policy, read
    only its exact tag; latest is only used for non-authoritative discovery.
    The immutable release, native numeric publisher and tag must agree, and the exact main push must satisfy
    the host-selected required jobs. This is a candidate observation ONLY.
    The protected consumer must authenticate the host-selected channel and
    publisher authority, enforce revocation, verify fetched Git tree and
    admit the producer policy before executing code. No release is created.
    """
    def result(status: str, reason: str, **evidence) -> dict:
        return {"status": status, "reason": reason,
                "can_authorize_execution": False, "requires_source_revalidation": True,
                **evidence}

    if (not isinstance(channel, ReleaseChannel)
            or type(channel.publisher_id) is not int or channel.publisher_id < 1
            or not isinstance(channel.channel, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", channel.channel)):
        return result("HOLD", "RELEASE_CHANNEL_INVALID")
    baseline = FixedSourceRequirement(
        repository=channel.repository, repository_id=channel.repository_id,
        channel=channel.channel, policy_revision="release-channel",
        commit="0" * 40, branch=channel.branch, workflow_id=channel.workflow_id,
        workflow_path=channel.workflow_path, required_jobs=channel.required_jobs,
    )
    if not valid_fixed_source_requirement(baseline):
        return result("HOLD", "RELEASE_CHANNEL_INVALID")
    expected = None
    if approved_policy is not None:
        if type(approved_policy) is not tuple or len(approved_policy) != 2:
            return result("HOLD", "RELEASE_POLICY_NOT_APPROVED")
        expected = approved_release_requirement(channel, *approved_policy)
        if expected is None:
            return result("HOLD", "RELEASE_POLICY_NOT_APPROVED")


    selected_tag = channel.channel + "-" + expected[0].commit if expected is not None else None
    try:
        release = _read_release_selection(reader, channel, selected_tag)
        if release is None:
            return result("HOLD", "RELEASE_CHANNEL_UNAVAILABLE")
        current = _release_identity(release, channel)
        if current is None:
            return result("HOLD", "RELEASE_CHANNEL_IDENTITY_UNPROVEN")
        release_id, publisher_id, tag, published = current
        commit = tag[-40:]
        if expected is not None and commit != expected[0].commit:
            return result("HOLD", "RELEASE_NOT_SELECTED_BY_POLICY")
        if reader.get_release_tag_commit(channel.repository, tag) != commit:
            return result("HOLD", "RELEASE_TAG_COMMIT_MISMATCH")
        # Same native evidence and exact-source requirement as the fixed
        # policy resolver. Release identity is provenance, not a trusted
        # execution receipt or a self-authenticating policy digest.
        required = FixedSourceRequirement(
            repository=channel.repository, repository_id=channel.repository_id,
            channel=channel.channel, policy_revision=f"release:{release_id}:{tag}",
            commit=commit, branch=channel.branch, workflow_id=channel.workflow_id,
            workflow_path=channel.workflow_path, required_jobs=channel.required_jobs,
        )
        evidence = read_fixed_source_verification(reader, required)
        if not isinstance(evidence, dict):
            return result("HOLD", "RELEASE_NATIVE_EVIDENCE_UNPROVEN")
        tree = evidence.get("tree_sha")
        if (evidence.get("status") != "NATIVE_SOURCE_CANDIDATE"
                or evidence.get("repository") != channel.repository
                or evidence.get("repository_id") != channel.repository_id
                or evidence.get("channel") != channel.channel
                or evidence.get("policy_revision") != required.policy_revision
                or evidence.get("commit") != commit
                or not isinstance(tree, str) or _TREE.fullmatch(tree) is None):
            return result("HOLD", "RELEASE_NATIVE_EVIDENCE_UNPROVEN")
        if expected is not None and tree != expected[1]:
            return result("HOLD", "RELEASE_POLICY_TREE_MISMATCH")
        if (_release_identity(_read_release_selection(reader, channel, selected_tag), channel) != current
                or reader.get_release_tag_commit(channel.repository, tag) != commit):
            return result("HOLD", "RELEASE_SOURCE_CHANGED")
        return result("RELEASE_SOURCE_CANDIDATE", "IMMUTABLE_RELEASE_AND_NATIVE_SOURCE_OBSERVED",
                      repository=channel.repository, repository_id=channel.repository_id,
                      channel=channel.channel, release_id=release_id, publisher_id=publisher_id,
                      tag=tag, published_at=published, commit=commit, tree_sha=tree,
                      policy_revision=required.policy_revision,
                      source_ref=evidence["source_ref"], job_source_refs=evidence["job_source_refs"],
                      **({"approved_policy_digest": approved_policy[1]} if expected is not None else {}))
    except (DevflowMCPError, TypeError, ValueError, KeyError):
        return result("HOLD", "RELEASE_SOURCE_UNAVAILABLE")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    # These first two values are protected-profile configuration, not request
    # fields. A caller controlling them is outside the trusted host contract.
    parser.add_argument("--host-policy", type=Path, required=True)
    parser.add_argument("--approved-digest", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--channel", required=True)
    parser.add_argument("--policy-revision", required=True)
    parser.add_argument("--pin", default="")
    args = parser.parse_args(argv)
    try:
        if not args.host_policy.is_absolute() or not args.host_policy.is_file():
            result = _blocked("HOST_POLICY_UNAVAILABLE")
        else:
            with args.host_policy.open("rb") as stream:
                raw = stream.read(_MAX_POLICY_BYTES + 1)
            result = resolve_fixed_reference(
                GitHubReader.from_env(), raw, args.approved_digest,
                repository=args.repository, channel=args.channel,
                policy_revision=args.policy_revision, pinned_commit=args.pin,
            )
    except OSError:
        result = _blocked("HOST_POLICY_UNAVAILABLE")
    print(json.dumps(result, ensure_ascii=True))
    return 0 if result["status"] == "RESOLVED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
