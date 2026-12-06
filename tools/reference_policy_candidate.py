"""Read-only proposal for updating the paired central Base channels.

A native-successful main revision is only a candidate. This module cannot
approve policy, publish a channel, execute fetched code, or change a caller.
The existing fixed resolver remains the only validator of proposed policy.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import tomllib

from tools.devflow_mcp_core import DevflowMCPError, GitHubReader
from tools.reference_host_policy import resolve_fixed_reference

_BASE = "kinoko34077/kinotch-repository-base"
_CHANNELS = frozenset(("stable-v1", "host-entry-v1"))
_SHA = re.compile(r"[0-9a-f]{40}\Z")
_LIMIT = 64 * 1024


def _result(status, reason, **details):
    return {"status": status, "reason": reason, "can_authorize_execution": False,
            "requires_source_revalidation": True, **details}


def propose_base_update(reader: GitHubReader, policy: bytes, approved_digest: str) -> dict:
    """Prepare exact policy bytes without granting authority or writing files."""
    if (type(policy) is not bytes or not 0 < len(policy) <= _LIMIT
            or hashlib.sha256(policy).hexdigest() != approved_digest):
        return _result("HOLD", "BASELINE_IDENTITY_MISMATCH")
    try:
        old = tomllib.loads(policy.decode("utf-8"))
        if (set(old) != {"schema_version", "sources"}
                or type(old["schema_version"]) is not int or old["schema_version"] != 1
                or type(old["sources"]) is not list
                or not all(type(row) is dict for row in old["sources"])):
            return _result("HOLD", "BASELINE_INVALID")
        selected = [row for row in old["sources"]
                    if row.get("repository") == _BASE and row.get("channel") in _CHANNELS]
        if len(selected) != 2 or {row["channel"] for row in selected} != _CHANNELS:
            return _result("HOLD", "BASE_CHANNELS_NOT_UNIQUE")
        def guarantee(row):
            return {key: value for key, value in row.items()
                    if key not in ("channel", "commit", "tree_sha")}
        if (guarantee(selected[0]) != guarantee(selected[1])
                or selected[0].get("branch") != "main"
                or any(type(row.get(key)) is not str or not _SHA.fullmatch(row[key])
                       for row in selected for key in ("commit", "tree_sha"))):
            return _result("HOLD", "BASE_CHANNEL_GUARANTEES_DIFFER")
        candidate = reader.get_branch_head(_BASE, "main")
        if not _SHA.fullmatch(candidate):
            return _result("HOLD", "BASE_HEAD_UNPROVEN")
        if all(row["commit"] == candidate for row in selected):
            # No new candidate, no evidence reuse or execution authority.
            return _result("UNCHANGED", "BASE_PINS_ALREADY_CURRENT", commit=candidate)
        tree = reader.get_git_commit(_BASE, candidate).get("tree", {}).get("sha")
        if type(tree) is not str or not _SHA.fullmatch(tree):
            return _result("HOLD", "BASE_TREE_UNPROVEN")

        # Preserve unrelated entries, formatting and line endings. Only edit
        # canonical assignment lines in the selected existing source tables.
        sections = re.split(rb"(?m)^(?=\[\[sources\]\][ \t]*\r?$)", policy)
        if len(sections) != len(old["sources"]) + 1:
            return _result("HOLD", "BASELINE_LAYOUT_UNSUPPORTED")
        expected = tomllib.loads(policy.decode("utf-8"))
        for index, row in enumerate(old["sources"], 1):
            if row not in selected:
                continue
            for key, value in (("commit", candidate), ("tree_sha", tree)):
                pattern = (rb"(?m)^([ \t]*" + key.encode("ascii") + rb'[ \t]*=[ \t]*")'
                           + row[key].encode("ascii") + rb'("[ \t]*(?:#[^\r\n]*)?)(?=\r?$)')
                sections[index], count = re.subn(
                    pattern, lambda match: match[1] + value.encode("ascii") + match[2],
                    sections[index])
                if count != 1:
                    return _result("HOLD", "BASELINE_LAYOUT_UNSUPPORTED")
                expected["sources"][index - 1][key] = value
        proposed = b"".join(sections)
        if tomllib.loads(proposed.decode("utf-8")) != expected:
            return _result("HOLD", "UNRELATED_POLICY_CHANGE")
        digest = hashlib.sha256(proposed).hexdigest()
        # Both channels now have the same source and required jobs. The
        # existing resolver validates the entire policy and that evidence
        # once. The second channel is not a second native guarantee.
        decision = resolve_fixed_reference(
            reader, proposed, digest, repository=_BASE, channel="stable-v1",
            policy_revision=digest, pinned_commit=candidate)
        if (decision.get("status") != "RESOLVED" or decision.get("mode") != "CURRENT"
                or decision.get("commit") != candidate or decision.get("tree_sha") != tree
                or decision.get("repository") != _BASE
                or decision.get("repository_id") != selected[0]["repository_id"]
                or decision.get("channel") != "stable-v1"
                or decision.get("policy_revision") != digest):
            return _result("HOLD", "BASE_NATIVE_EVIDENCE_UNPROVEN")
        if reader.get_branch_head(_BASE, "main") != candidate:
            return _result("HOLD", "BASE_HEAD_CHANGED")
        return _result("CANDIDATE", "EXACT_BASE_SOURCE_OBSERVED",
                       commit=candidate, tree_sha=tree, policy_sha256=digest,
                       policy=proposed.decode("utf-8"),
                       source_ref=decision["source_ref"],
                       channels=sorted(_CHANNELS))
    except (DevflowMCPError, ValueError, TypeError, KeyError, AttributeError, OSError):
        return _result("HOLD", "BASE_CANDIDATE_UNPROVEN")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--approved-policy", type=Path, required=True)
    parser.add_argument("--approved-digest", required=True)
    args = parser.parse_args(argv)
    try:
        if not args.approved_policy.is_absolute():
            raise OSError("Absolute baseline path required")
        with args.approved_policy.open("rb") as stream:
            raw = stream.read(_LIMIT + 1)
        result = propose_base_update(GitHubReader.from_env(), raw, args.approved_digest)
    except OSError:
        result = _result("HOLD", "BASELINE_UNAVAILABLE")
    print(json.dumps(result, ensure_ascii=True, sort_keys=True))
    return 1 if result["status"] == "HOLD" else 0


if __name__ == "__main__":
    raise SystemExit(main())
