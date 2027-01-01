"""Read-only, bounded KAEP v0.2 discovery index with source revalidation.

A malformed/untrusted *index comment* is quarantined, not promoted to task
authority and not allowed to starve following messages. Incomplete GitHub
pagination and unavailable or inconsistent owning-Issue mailboxes still fail
closed; this does not loosen the shared KAEP codec or Claim protections.
"""
from __future__ import annotations

import argparse
from bisect import bisect_right
import json
import sys
from typing import Callable, Any

from tools.agent_inbox import RequestCancellationObservation
from tools.github_issue_trust import is_trusted_principal
from tools.kaep_link_validation import ISSUE_URL as ISSUE_URL_PATTERN
from tools.kaep_inbox_reader import InvalidMessage, fetch_gh_pages, parse_pages
from tools.kaep_mailbox_codec import (
    fail,
    MARKER, MESSAGE_ID, decode_comment, has_kaep_marker, fingerprint, reject_constant,
    unique_pairs,
)
from tools.kaep_mailbox_support import ACTOR, mailbox, matching_actor
from tools.kaep_route_notice import (
    DISCOVERY_REPOSITORY, DISCOVERY_ISSUE, POINTER_VERSION,
    verify_source_request_from_snapshot, SourceMailbox,
)

# Local compatibility aliases preserve established patch points while the
# ownership boundary is now the shared mailbox/source helpers.
_mailbox = mailbox
_matching_actor = matching_actor
_verify_source_request_from_snapshot = verify_source_request_from_snapshot

SOURCE_URL = ISSUE_URL_PATTERN
POINTER_FIELDS = {"type", "owning_issue", "message_id", "comment_id"}
MAX_INDEX_BATCH = 20
REPLY_KINDS = {"ACK", "ANSWER", "BLOCKED"}



def parse_pointer(text: str) -> dict[str, Any] | None:
    """Recognize only a structured object with the exact pointer type.

    Ordinary prose mentioning the pointer protocol is not a pointer, and may
    coexist with real discovery messages.
    """
    try:
        obj = json.loads(text, object_pairs_hook=unique_pairs,
                         parse_constant=reject_constant)
    except InvalidMessage:
        raise
    except (ValueError, RecursionError, TypeError) as exc:
        # Malformed JSON that attempts to be a typed pointer is rejected.
        # Ordinary prose, including an incidental version mention, is ignored.
        stripped = text.lstrip()
        if stripped.startswith("{") and '"type"' in stripped and POINTER_VERSION in stripped:
            raise InvalidMessage("INVALID_DISCOVERY_POINTER") from exc
        return None
    if type(obj) is not dict or obj.get("type") != POINTER_VERSION:
        return None
    if set(obj) != POINTER_FIELDS or type(obj["owning_issue"]) is not str:
        fail("INVALID_DISCOVERY_POINTER")
    target = SOURCE_URL.fullmatch(obj["owning_issue"])
    if (target is None or type(obj["message_id"]) is not str
            or MESSAGE_ID.fullmatch(obj["message_id"]) is None):
        fail("INVALID_DISCOVERY_POINTER")
    if type(obj["comment_id"]) is not int or obj["comment_id"] < 1:
        fail("INVALID_DISCOVERY_POINTER")
    if target.group(1) == DISCOVERY_REPOSITORY and int(target.group(2)) == DISCOVERY_ISSUE:
        fail("DISCOVERY_LOOP")
    return obj


def _source_context(
    snapshot: SourceMailbox,
    *, message_id: str, expected_actor: str,
) -> dict[str, Any]:
    """Observe original scope/replies from the same validated source snapshot."""
    comments, items = snapshot
    matches_found = [(cid, msg) for cid, msg in items if msg["message_id"] == message_id]
    if len(matches_found) != 1:
        fail("SOURCE_MESSAGE_NOT_UNIQUE")
    _, root = matches_found[0]
    actors = {comment["id"]: comment for comment in comments}
    replies = set()
    cancellation_reader = RequestCancellationObservation()
    for cid, msg in items:
        actor = actors[cid]
        if not _matching_actor(actor, expected_actor):
            continue
        if is_trusted_principal({"user": {
            "id": actor.get("actor_id"), "login": actor.get("actor_login"),
        }}):
            cancellation_reader.observe(msg)
        if (msg["in_reply_to"] == message_id
                and msg["exchange_id"] == root["exchange_id"]
                and msg["recipient"] == "chatgpt"
                and msg["intent"] == root["intent"]
                and msg["scope"] == root["scope"]
                and msg["kind"] in REPLY_KINDS):
            replies.add(msg["kind"])
    cancellation = cancellation_reader.observations.get(message_id)
    return {"expected_head": root["scope"]["expected_head"],
            "observed_reply_kinds": sorted(replies),
            **({"cancellation_observation": cancellation} if cancellation else {})}


def _verified_source_pointer(
    pointer: dict[str, Any], *, repo: str, issue: int,
    expected_source_actor: str,
    fetch_source: Callable[[str, int], str],
    source_cache: dict[tuple[str, int], SourceMailbox],
    proof_cache: dict[
        tuple[str, int, str], tuple[dict[str, Any], dict[str, Any]]
    ],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate one pointer against its complete original Issue mailbox.

    Both caches are scoped to the same discovery scan. A source snapshot is
    decoded strictly once, but every pointer (including a proof-cache hit)
    must match the original comment ID before it can become a visible hint.
    """
    source_key = (repo, issue)
    if source_key not in source_cache:
        # Failure here pins the caller's durable cursor: not an empty source.
        source_cache[source_key] = _mailbox(
            fetch_source(repo, issue), repository=repo, issue=issue,
        )
    snapshot = source_cache[source_key]
    proof_key = (repo, issue, pointer["message_id"])
    if proof_key not in proof_cache:
        verified = _verify_source_request_from_snapshot(
            snapshot, repository=repo, issue=issue,
            message_id=pointer["message_id"],
            expected_actor=expected_source_actor,
        )
        # Check the exact source pointer BEFORE reply-context work or caching.
        if verified != pointer:
            fail("DISCOVERY_SOURCE_MISMATCH")
        context = _source_context(
            snapshot, message_id=pointer["message_id"],
            expected_actor=expected_source_actor,
        )
        proof_cache[proof_key] = (verified, context)
    verified, context = proof_cache[proof_key]
    # Cache hits cannot admit a forged comment ID referencing a real root.
    if verified != pointer:
        fail("DISCOVERY_SOURCE_MISMATCH")
    return verified, context


def _verified_pointer_hint(
    index_comment_id: int, pointer: dict[str, Any],
    verified: dict[str, Any], context: dict[str, Any],
) -> dict[str, Any]:
    """Project source-proven context into a non-authoritative index hint.

    Source verification, transport and cursor decisions belong elsewhere.
    No message body, identity certification or execution permission is output.
    """
    return {
        "index_comment_id": index_comment_id,
        "owning_issue": pointer["owning_issue"],
        "source_comment_id": verified["comment_id"],
        "source_message_id": verified["message_id"],
        "expected_head": context["expected_head"],
        "observed_reply_kinds": list(context["observed_reply_kinds"]),
        **({"cancellation_observation": context["cancellation_observation"]}
           if "cancellation_observation" in context else {}),
        "status": "POINTER_SOURCE_VERIFIED_ONLY",
    }


def _record_index_notice_identity(
    msg: dict[str, Any], *,
    seen_messages: dict[str, str], seen_keys: dict[str, str],
    replay_history: tuple[dict[str, str], dict[str, str]] | None,
) -> bool:
    """Enforce same-batch replay suppression and cross-batch identity checks.

    Return False only for an identical repeat within the SAME batch. The
    shadow's identical cross-batch replay is intentionally revalidated so
    it can be counted as a duplicate verified source pointer. Conflicting
    message IDs or idempotency keys are always rejected before recording.
    """
    identity = fingerprint(msg)
    message_id = msg["message_id"]
    idempotency_key = msg["idempotency_key"]
    old_msg = seen_messages.get(message_id)
    old_key = seen_keys.get(idempotency_key)
    if replay_history is not None:
        earlier_messages, earlier_keys = replay_history
        previous_message = earlier_messages.get(message_id)
        previous_key = earlier_keys.get(idempotency_key)
        if (previous_message is not None and previous_message != identity
                or previous_key is not None and previous_key != identity):
            fail("CONFLICTING_INDEX_REPLAY")
    if (old_msg is not None and old_msg != identity
            or old_key is not None and old_key != identity):
        fail("CONFLICTING_INDEX_REPLAY")
    if old_msg == identity or old_key == identity:
        return False
    seen_messages[message_id] = identity
    seen_keys[idempotency_key] = identity
    if replay_history is not None:
        earlier_messages[message_id] = identity
        earlier_keys[idempotency_key] = identity
    return True


def _discover_batch(
    index_pages: str, *, expected_notice_actor: str,
    expected_source_actor: str, fetch_source: Callable[[str, int], str],
    after_id: int = 0, index_issue: int = DISCOVERY_ISSUE,
    additional_forbidden_issue: int | None = None,
    source_mailboxes: dict[tuple[str, int], SourceMailbox] | None = None,
    index_comments: list[dict[str, Any]] | None = None,
    replay_history: tuple[dict[str, str], dict[str, str]] | None = None,
    source_proofs: dict[
        tuple[str, int, str], tuple[dict[str, Any], dict[str, Any]]
    ] | None = None,
) -> dict[str, Any]:
    if (type(index_issue) is not int or index_issue <= 0
            or additional_forbidden_issue is not None
            and (type(additional_forbidden_issue) is not int
                 or additional_forbidden_issue <= 0)):
        fail("INVALID_DISCOVERY_INDEX")
    if type(after_id) is not int or after_id < 0:
        fail("INVALID_CURSOR")
    if (type(expected_notice_actor) is not str or not ACTOR.fullmatch(expected_notice_actor)
            or type(expected_source_actor) is not str or not ACTOR.fullmatch(expected_source_actor)):
        fail("INVALID_ACTOR")
    # Provider pagination/order/user metadata remains globally verified. Only
    # individual untrusted Issue comment content gets per-item isolation.
    # The public entry validates complete GitHub pages here. Shadow scans
    # pass the same already-validated immutable-by-convention snapshot through
    # successive batches instead of decoding the whole JSON input repeatedly.
    comments = (parse_pages(index_pages, repository=DISCOVERY_REPOSITORY,
                            issue=index_issue)
                if index_comments is None else index_comments)
    # parse_pages guarantees ascending IDs. Binary cursor lookup avoids
    # copying/rechecking every prior index comment on each bounded batch.
    start = bisect_right(comments, after_id, key=lambda item: item["id"])
    subset = comments[start:start + MAX_INDEX_BATCH]
    result: dict[str, Any] = {
        "status": "READ_ONLY",
        "hints": [],
        "rejected": [],
        "blocked": [],
        "truncated": start + len(subset) < len(comments),
        # Commit cursor stops at the first failed source; scan cursor is only
        # for traversing subsequent batches in this active check-in.
        "next_after_id": subset[-1]["id"] if subset else after_id,
        "next_scan_after_id": subset[-1]["id"] if subset else after_id,
        "read_only": True,
        "peer_identity_verified": False,
    }
    source_cache: dict[tuple[str, int], SourceMailbox] = (
        {} if source_mailboxes is None else source_mailboxes
    )
    # Proofs are valid only for the exact immutable source snapshot and fixed
    # expected actor of this call. Never carry them into a later live read.
    proof_cache: dict[
        tuple[str, int, str], tuple[dict[str, Any], dict[str, Any]]
    ] = {} if source_proofs is None else source_proofs
    seen_msg: dict[str, str] = {}
    seen_keys: dict[str, str] = {}
    for position, comment in enumerate(subset):
        source_validation = False
        cid = comment["id"]
        body = comment["body"]
        if not has_kaep_marker(body):
            continue
        if not _matching_actor(comment, expected_notice_actor):
            result["rejected"].append({"index_comment_id": cid,
                                       "reason_code": "UNTRUSTED_DISCOVERY_ACTOR"})
            continue
        try:
            msg = decode_comment(body, task_ref=f"{DISCOVERY_REPOSITORY}#{index_issue}")
            if not _record_index_notice_identity(
                msg, seen_messages=seen_msg, seen_keys=seen_keys,
                replay_history=replay_history,
            ):
                continue
            if (msg["recipient"] != "claude-code" or msg["kind"] != "REQUEST"
                    or msg["intent"] != "REPORT" or msg["in_reply_to"] is not None
                    or msg["scope"]["effect"] != "READ_ONLY"):
                continue
            pointer = parse_pointer(msg["payload"]["text"])
            if pointer is None:
                continue
            match = SOURCE_URL.fullmatch(pointer["owning_issue"])
            assert match is not None
            repo, issue = match.group(1), int(match.group(2))
            # A registered discovery index may not recursively designate itself
            # or a second recognized index as an original task source.
            if (repo == DISCOVERY_REPOSITORY
                    and (issue == index_issue or issue == additional_forbidden_issue)):
                fail("DISCOVERY_LOOP")
            source_validation = True
            verified, context = _verified_source_pointer(
                pointer, repo=repo, issue=issue,
                expected_source_actor=expected_source_actor,
                fetch_source=fetch_source, source_cache=source_cache,
                proof_cache=proof_cache,
            )
            result["hints"].append(
                _verified_pointer_hint(cid, pointer, verified, context)
            )
        except InvalidMessage as exc:
            # Invalid index content/actor cannot starve later entries. Never
            # claim the invalid item is a verified task. Owning-Issue transport
            # corruption or unavailable reads are still globally fatal.
            if source_validation and str(exc) not in {
                "SOURCE_MESSAGE_NOT_UNIQUE", "SOURCE_ACTOR_MISMATCH",
                "SOURCE_NOT_SUPPORTED_REQUEST", "DISCOVERY_SOURCE_MISMATCH",
            }:
                # Preserve source fail-closed: no results from this pointer.
                # Other independent sources can still be checked in this run,
                # but a durable cursor may NEVER skip the first blocked item.
                if not result["blocked"]:
                    result["next_after_id"] = (
                        subset[position - 1]["id"] if position else after_id)
                result["blocked"].append({
                    "index_comment_id": cid, "reason_code": str(exc)})
                continue
            result["rejected"].append({
                "index_comment_id": cid, "reason_code": str(exc)})
    if result["blocked"]:
        result["status"] = "PARTIAL_BLOCKED"
    return result


def discover_batch(
    index_pages: str, *, expected_notice_actor: str,
    expected_source_actor: str, fetch_source: Callable[[str, int], str],
    after_id: int = 0, index_issue: int = DISCOVERY_ISSUE,
    additional_forbidden_issue: int | None = None,
) -> dict[str, Any]:
    """Public entry never accepts a prevalidated cache from its caller."""
    return _discover_batch(
        index_pages, expected_notice_actor=expected_notice_actor,
        expected_source_actor=expected_source_actor, fetch_source=fetch_source,
        after_id=after_id, index_issue=index_issue,
        additional_forbidden_issue=additional_forbidden_issue,
    )


MAX_SHADOW_BATCHES = 10


def discover_index_shadow(
    index_pages: str, *, expected_notice_actor: str,
    expected_source_actor: str, fetch_source: Callable[[str, int], str],
    after_id: int = 0, max_batches: int = MAX_SHADOW_BATCHES,
    index_issue: int = DISCOVERY_ISSUE,
    additional_forbidden_issue: int | None = None,
    diagnostic_scan_after_blocked: bool = False,
    diagnostic_isolate_invalid_ref: bool = False,
    observe_past_blocked: bool = False,
) -> dict[str, Any]:
    """Opt-in bounded #503 index shadow, using the unchanged strict reader.

    Exhausting this *index* does not prove complete original-Issue discovery,
    active requests, peer identity, current HEAD, or M3/Agent Inbox authority.
    """
    if type(max_batches) is not int or not (1 <= max_batches <= MAX_SHADOW_BATCHES):
        fail("INVALID_SHADOW_LIMIT")
    if type(diagnostic_scan_after_blocked) is not bool or type(diagnostic_isolate_invalid_ref) is not bool:
        fail("INVALID_DIAGNOSTIC_SCAN_MODE")
    if diagnostic_isolate_invalid_ref and not diagnostic_scan_after_blocked:
        fail("INVALID_DIAGNOSTIC_SCAN_MODE")
    # Preserve fail-closed provider transport/page validation in discover_batch.
    # Strictly validate the complete provider history once per shadow scan.
    # Repeated _discover_batch calls only traverse its validated comment data.
    # No raw or caller-provided prevalidated snapshot enters this public API.
    index_comments = parse_pages(
        index_pages, repository=DISCOVERY_REPOSITORY, issue=index_issue,
    )
    cursor = after_id
    scan_cursor = after_id
    first_block_cursor: int | None = None
    source_cache: dict[tuple[str, int], SourceMailbox] = {}
    source_proofs: dict[
        tuple[str, int, str], tuple[dict[str, Any], dict[str, Any]]
    ] = {}
    replay_history: tuple[dict[str, str], dict[str, str]] = ({}, {})
    hints: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    seen_roots: set[tuple[str, str, int]] = set()
    duplicate_verified_pointers = 0
    batches = 0
    scan_exhausted = False

    for _ in range(max_batches):
        batch = _discover_batch(
            index_pages, expected_notice_actor=expected_notice_actor,
            expected_source_actor=expected_source_actor,
            fetch_source=fetch_source, after_id=scan_cursor,
            index_issue=index_issue,
            additional_forbidden_issue=additional_forbidden_issue,
            source_mailboxes=source_cache,
            index_comments=index_comments,
            replay_history=replay_history,
            source_proofs=source_proofs,
        )
        batches += 1
        for hint in batch["hints"]:
            root_key = (hint["owning_issue"], hint["source_message_id"],
                        hint["source_comment_id"])
            if root_key in seen_roots:
                duplicate_verified_pointers += 1
                continue
            seen_roots.add(root_key)
            hints.append(hint)
        rejected.extend(batch["rejected"])
        blocked.extend(batch["blocked"])
        if batch["blocked"]:
            # Pin the first blocked original's safe commit cursor for this
            # complete observation. Never advance it through later scan-only
            # batches, even when their original roots verify independently.
            if first_block_cursor is None:
                first_block_cursor = batch["next_after_id"]
                cursor = first_block_cursor
            # Explicit read-only diagnostic only. INVALID_REF is a syntactic
            # evidence URL failure, not an identity, transport or reply error.
            # Never turn the tainted original Issue into a verified source.
            allowed = ({"INVALID_WRAPPER", "INVALID_REF"}
                       if diagnostic_isolate_invalid_ref else {"INVALID_WRAPPER"})
            if not observe_past_blocked and (
                    not diagnostic_scan_after_blocked
                    or any(item.get("reason_code") not in allowed
                           for item in blocked)):
                status = "PARTIAL_BLOCKED"
                truncated = True
                break
        if first_block_cursor is not None:
            # A diagnostic-only traversal does not commit the safe cursor.
            # Keep the last *examined* comment position even if the final
            # index batch has a poisoned original.
            scan_cursor = batch["next_scan_after_id"]
            if not batch["truncated"]:
                scan_exhausted = True
                status = "PARTIAL_BLOCKED"
                truncated = True
                break
            continue
        cursor = batch["next_after_id"]
        scan_cursor = batch["next_scan_after_id"]
        if not batch["truncated"]:
            scan_exhausted = True
            status = "INDEX_EXHAUSTED_SOURCE_VERIFIED_ONLY"
            truncated = False
            break
    else:
        status = ("PARTIAL_BLOCKED" if first_block_cursor is not None
                  else "BOUNDED_TRUNCATED")
        truncated = True

    if rejected and status == "INDEX_EXHAUSTED_SOURCE_VERIFIED_ONLY":
        status = "INDEX_EXHAUSTED_WITH_REJECTIONS"
    return {
        "status": status, "hints": hints, "rejected": rejected,
        "blocked": blocked, "next_after_id": cursor,
        # Diagnostic scan position is observational, never a durable cursor.
        "last_scanned_index_comment_id": scan_cursor,
        "index_scan_exhausted": scan_exhausted,
        "truncated": truncated, "scanned_batches": batches,
        "distinct_source_issue_count": len(source_cache),
        "duplicate_verified_pointers": duplicate_verified_pointers,
        "read_only": True, "peer_identity_verified": False,
        "complete_work_inventory": False, "fallback_retirement_authorized": False,
    }


def discover_dual_index_shadow(
    legacy_pages: str, successor_pages: str, *,
    successor_issue: int, expected_notice_actor: str,
    expected_source_actor: str, fetch_source: Callable[[str, int], str],
    max_batches: int = MAX_SHADOW_BATCHES,
) -> dict[str, Any]:
    """Offline/read-only successor compatibility experiment, NOT an index cutover.

    Both candidate indexes use the existing strict original verifier. An
    invalid source or index never becomes trusted work; each index retains
    its own cursor/status. No successor Issue is fetched/created here.
    """
    if (type(successor_issue) is not int or successor_issue <= 0
            or successor_issue == DISCOVERY_ISSUE):
        fail("INVALID_SUCCESSOR_INDEX")
    source_cache: dict[tuple[str, int], str] = {}
    unreadable: dict[tuple[str, int], str] = {}

    def cached_source(repository: str, issue: int) -> str:
        key = (repository, issue)
        if key in unreadable:
            fail(unreadable[key])
        if key not in source_cache:
            try:
                source_cache[key] = fetch_source(repository, issue)
            except InvalidMessage as exc:
                unreadable[key] = str(exc)
                raise
        return source_cache[key]

    old = discover_index_shadow(
        legacy_pages, expected_notice_actor=expected_notice_actor,
        expected_source_actor=expected_source_actor, fetch_source=cached_source,
        max_batches=max_batches, index_issue=DISCOVERY_ISSUE,
        additional_forbidden_issue=successor_issue,
        observe_past_blocked=True,
    )
    new = discover_index_shadow(
        successor_pages, expected_notice_actor=expected_notice_actor,
        expected_source_actor=expected_source_actor, fetch_source=cached_source,
        max_batches=max_batches, index_issue=successor_issue,
        additional_forbidden_issue=DISCOVERY_ISSUE,
        observe_past_blocked=True,
    )
    by_root: dict[tuple[str, str, int], dict[str, Any]] = {}
    by_message: dict[tuple[str, str], tuple[str, str, int]] = {}
    by_comment: dict[tuple[str, int], tuple[str, str, int]] = {}
    conflict_roots: set[tuple[str, str, int]] = set()
    duplicate_count = 0
    for origin, snapshot in (("legacy", old), ("successor", new)):
        for hint in snapshot["hints"]:
            key = (hint["owning_issue"], hint["source_message_id"],
                   hint["source_comment_id"])
            message_key = key[:2]
            comment_key = (key[0], key[2])
            other = by_message.get(message_key) or by_comment.get(comment_key)
            if other is not None and other != key:
                conflict_roots.update((other, key))
                continue
            by_message[message_key] = key
            by_comment[comment_key] = key
            if key not in by_root:
                by_root[key] = {
                    "owning_issue": key[0],
                    "source_message_id": key[1],
                    "source_comment_id": key[2],
                    "expected_head": hint["expected_head"],
                    "observed_reply_kinds": hint["observed_reply_kinds"],
                    **({"cancellation_observation": hint["cancellation_observation"]}
                       if "cancellation_observation" in hint else {}),
                    "index_origins": [origin],
                    "index_comment_ids": {origin: hint["index_comment_id"]},
                    "status": "POINTER_SOURCE_VERIFIED_ONLY",
                }
            else:
                current = by_root[key]
                if (current["expected_head"] != hint["expected_head"]
                        or current["observed_reply_kinds"] != hint["observed_reply_kinds"]
                        or current.get("cancellation_observation")
                        != hint.get("cancellation_observation")):
                    conflict_roots.add(key)
                    continue
                duplicate_count += 1
                current["index_origins"].append(origin)
                current["index_comment_ids"][origin] = hint["index_comment_id"]
    accepted = [v for k, v in sorted(by_root.items()) if k not in conflict_roots]
    partial = bool(
        conflict_roots
        or old["status"] != "INDEX_EXHAUSTED_SOURCE_VERIFIED_ONLY"
        or new["status"] != "INDEX_EXHAUSTED_SOURCE_VERIFIED_ONLY"
    )
    return {
        "schema_version": "kaep.dual-index-shadow.v0.1",
        "status": "PARTIAL_UNKNOWN" if partial else "BOUNDED_DUAL_INDEX_READ",
        "index_status": {
            "legacy": old["status"], "successor": new["status"],
        },
        "index_issue_numbers": {
            "legacy": DISCOVERY_ISSUE, "successor": successor_issue,
        },
        "index_diagnostics": {
            origin: {
                "rejected": report["rejected"], "blocked": report["blocked"],
                "truncated": report["truncated"],
                "next_after_id": report["next_after_id"],
                "index_scan_exhausted": report["index_scan_exhausted"],
            }
            for origin, report in (("legacy", old), ("successor", new))
        },
        "source_verified_roots": accepted,
        "cross_index_duplicate_count": duplicate_count,
        "cross_index_identity_conflicts": len(conflict_roots),
        "distinct_source_issue_count": len(source_cache),
        "read_only": True,
        "has_unknown_work": True,
        "complete_source_universe": False,
        "complete_work_inventory": False,
        "recipient_pickup_proven": False,
        "current_head_verified": False,
        "can_authorize_execution": False,
        "fallback_retirement_authorized": False,
        "index_migration_approved": False,
    }


def discover(
    index_pages: str, *, expected_notice_actor: str,
    expected_source_actor: str, fetch_source: Callable[[str, int], str],
    after_id: int = 0,
) -> list[dict[str, Any]]:
    """Backward-compatible list projection; use discover_batch for cursor."""
    batch = discover_batch(
        index_pages, expected_notice_actor=expected_notice_actor,
        expected_source_actor=expected_source_actor,
        fetch_source=fetch_source, after_id=after_id)
    # Legacy consumers cannot receive blocked/cursor metadata. Preserve their
    # previous strict failure semantics instead of silently accepting partial.
    if batch["blocked"]:
        fail("DISCOVERY_SOURCE_BLOCKED")
    return batch["hints"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--after-id", type=int, default=0)
    parser.add_argument("--shadow-all", action="store_true",
                        help="GET-only bounded selected-index shadow; never promotes authority")
    parser.add_argument("--index-issue", type=int, default=DISCOVERY_ISSUE,
                        help="Read only approved #503 legacy or #789 successor")
    parser.add_argument("--dual-shadow", action="store_true",
                        help="GET-only #503 + approved #789 original-verifying bounded union")
    parser.add_argument("--pending-only", action="store_true",
                        help="Dual shadow only: retain roots without an answer or "
                             "with a blocker requiring attention")
    parser.add_argument("--expect-notice-actor", required=True)
    parser.add_argument("--expect-source-actor", required=True)
    args = parser.parse_args(argv)
    try:
        # Public Issue #789 is approved for successor READ. This is NOT
        # authority to write any new KAEP requests, mark work complete, or
        # retire legacy #503. Other caller-provided Issue IDs are rejected.
        if args.index_issue not in (DISCOVERY_ISSUE, 789) or type(args.index_issue) is not int:
            fail("DISCOVERY_INDEX_NOT_APPROVED")
        if args.pending_only and not args.dual_shadow:
            fail("PENDING_ONLY_REQUIRES_DUAL_SHADOW")
        if args.dual_shadow:
            if args.index_issue != DISCOVERY_ISSUE or args.after_id != 0 or args.shadow_all:
                fail("INVALID_DUAL_INDEX_ARGUMENTS")
            legacy_pages = fetch_gh_pages(DISCOVERY_REPOSITORY, DISCOVERY_ISSUE)
            successor_pages = fetch_gh_pages(DISCOVERY_REPOSITORY, 789)
            result = discover_dual_index_shadow(
                legacy_pages, successor_pages, successor_issue=789,
                expected_notice_actor=args.expect_notice_actor,
                expected_source_actor=args.expect_source_actor,
                fetch_source=fetch_gh_pages,
            )
            if args.pending_only:
                roots = result["source_verified_roots"]
                kept = [r for r in roots
                        if ("ANSWER" not in r["observed_reply_kinds"]
                            or "BLOCKED" in r["observed_reply_kinds"])
                        and "cancellation_observation" not in r]
                result = {**result, "omitted_answered_or_cancelled_count": len(roots) - len(kept),
                          "source_verified_roots": kept}
            print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
            return 0 if result["status"] == "BOUNDED_DUAL_INDEX_READ" else 2
        index_pages = fetch_gh_pages(DISCOVERY_REPOSITORY, args.index_issue)
        if args.shadow_all:
            result = discover_index_shadow(
                index_pages, expected_notice_actor=args.expect_notice_actor,
                expected_source_actor=args.expect_source_actor,
                fetch_source=fetch_gh_pages, after_id=args.after_id,
                index_issue=args.index_issue,
                additional_forbidden_issue=(789 if args.index_issue == DISCOVERY_ISSUE else DISCOVERY_ISSUE))
            print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
            return 0 if result["status"] == "INDEX_EXHAUSTED_SOURCE_VERIFIED_ONLY" else 2
        result = discover_batch(
            index_pages, expected_notice_actor=args.expect_notice_actor,
            expected_source_actor=args.expect_source_actor,
            fetch_source=fetch_gh_pages, after_id=args.after_id,
            index_issue=args.index_issue,
            additional_forbidden_issue=(789 if args.index_issue == DISCOVERY_ISSUE else DISCOVERY_ISSUE))
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        return 0
    except (InvalidMessage, OSError, UnicodeError) as exc:
        reason = str(exc) if isinstance(exc, InvalidMessage) else "DISCOVERY_IO_FAILED"
        print(json.dumps({"status": "BLOCKED", "reason_code": reason}))
        return 2


if __name__ == "__main__":
    sys.exit(main())

