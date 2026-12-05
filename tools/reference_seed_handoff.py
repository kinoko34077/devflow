"""Run-local data handoff from a protected read-only Bootstrap prepare job.

Only the native workflow's needs output is an authorized transport. The binding
detects stale/mismatched data, not a signature or a replacement for that trust
boundary. No external artifact, arbitrary paths, or host execution by writer.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
from typing import Mapping

from tools.repository_bootstrap import BootstrapError, BootstrapRequest, SHA_RE, validate_reference_seed_files

# Linux execve has a per-string limit of 131072 bytes. Leave room for the
# environment variable name and transport framing. Fail closed, never truncate.
MAX_PACKET_CHARS = 120_000


def _binding(issue: dict, env: Mapping[str, str]) -> dict:
    sha = env.get("GITHUB_SHA", "")
    run_id = env.get("GITHUB_RUN_ID", "")
    attempt = env.get("GITHUB_RUN_ATTEMPT", "")
    if (env.get("GITHUB_ACTIONS") != "true"
            or env.get("GITHUB_REPOSITORY") != "kinoko34077/devflow"
            or env.get("GITHUB_REF") != "refs/heads/main"
            or env.get("DEVFLOW_EVENT_NAME") != "issues"
            or not SHA_RE.fullmatch(sha)
            or not re.fullmatch(r"[1-9][0-9]*", run_id)
            or not re.fullmatch(r"[1-9][0-9]*", attempt)
            or type(issue.get("id")) is not int or issue["id"] <= 0
            or type(issue.get("number")) is not int or issue["number"] <= 0
            or not isinstance(issue.get("updated_at"), str) or not issue["updated_at"]
            or not isinstance(issue.get("title"), str)
            or not isinstance(issue.get("body"), str)):
        raise BootstrapError("invalid native seed handoff context")
    return {"repository": env["GITHUB_REPOSITORY"], "executor_sha": sha,
            "run_id": run_id, "run_attempt": attempt, "issue_id": issue["id"],
            "issue_number": issue["number"], "issue_revision": issue["updated_at"],
            "issue_title": issue["title"],
            "issue_body_sha256": hashlib.sha256(issue["body"].encode("utf-8")).hexdigest()}


def _canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def encode_prepared_seed(request: BootstrapRequest, issue: dict, env: Mapping[str, str],
                         files: dict[str, str]) -> str:
    valid = validate_reference_seed_files(request, files)
    try:
        data = {"schema": "reference-seed-handoff.v1", "binding": _binding(issue, env),
                "files": valid}
        packet = base64.b64encode(_canonical(data)).decode("ascii")
    except (ValueError, TypeError, UnicodeError):
        raise BootstrapError("invalid prepared reference seed") from None
    if len(packet) > MAX_PACKET_CHARS:
        raise BootstrapError("reference seed exceeds native job-output transport capacity")
    return packet


def decode_prepared_seed(request: BootstrapRequest, issue: dict, env: Mapping[str, str],
                         packet: str) -> dict[str, str]:
    try:
        if type(packet) is not str or not 0 < len(packet) <= MAX_PACKET_CHARS:
            raise ValueError
        raw = base64.b64decode(packet, validate=True)
        data = json.loads(raw.decode("utf-8"))
        if (type(data) is not dict or set(data) != {"schema", "binding", "files"}
                or data["schema"] != "reference-seed-handoff.v1"
                or _canonical(data) != raw
                or _canonical(data["binding"]) != _canonical(_binding(issue, env))):
            raise ValueError
        return validate_reference_seed_files(request, data["files"])
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise BootstrapError("prepared reference seed missing, invalid or stale") from None
