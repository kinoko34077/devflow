"""KAEP v0.2 read-only REQUEST composition and opt-in GitHub Issue transport.

This is an inter-agent message transport only. A REQUEST cannot grant runtime
Claim, work authorization, PR Review or Human approval. No auto agent wake.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from tools.kaep_inbox_reader import fetch_gh_pages, InvalidMessage, REPOSITORY
from tools.kaep_mailbox_codec import (
    fail, encode_comment, fingerprint, matches, IMPLEMENTATION_RECIPIENTS,
    is_exact_implementation_request, request_identity_digest, implementation_previous_generation,
    IMPLEMENTATION_GENERATION_KEY,
)
from tools.kaep_mailbox_support import (
    ACTOR, mailbox_snapshot, matching_actor, post_and_verify,
    post_and_verify_source_receipt, post_comment,
)

INTENTS = {"PING", "ANALYZE", "TEST", "REPORT"}
PREVIEW_INTENTS = INTENTS | {"IMPLEMENT"}
RECIPIENTS = {"claude-code", "chatgpt", "codex"}



def make_request(
    text: str, *, repository: str, issue: int, recipient: str,
    intent: str, request_key: str, request_text: str,
    expect_existing_actor: str, expected_head: str | None = None,
) -> tuple[dict[str, Any], int | None]:
    if not REPOSITORY.fullmatch(repository) or type(issue) is not int or issue < 1:
        fail("INVALID_TARGET")
    if recipient not in RECIPIENTS or intent not in PREVIEW_INTENTS:
        fail("UNSUPPORTED_REQUEST")
    implementation = intent == "IMPLEMENT"
    if implementation and (recipient not in IMPLEMENTATION_RECIPIENTS or expected_head is None):
        fail("UNSUPPORTED_REQUEST")
    if type(request_text) is not str or not request_text.strip():
        fail("INVALID_REQUEST_TEXT")
    if type(expect_existing_actor) is not str or not ACTOR.fullmatch(expect_existing_actor):
        fail("INVALID_ACTOR")
    if expected_head is not None and not matches(r"[0-9a-f]{40}", expected_head):
        fail("INVALID_EXPECTED_HEAD")
    if implementation and expect_existing_actor.casefold() != "kinoko34077":
        fail("INVALID_ACTOR")
    # Codec owns exact syntax validation for request_key and bounded content.
    task_ref = f"{repository}#{issue}"
    digest = request_identity_digest(task_ref, request_key) if type(request_key) is str else ""
    req = {
        "schema_version": "kaep.message.v0.2",
        "exchange_id": "ex_" + digest,
        "message_id": "msg_" + digest,
        "in_reply_to": None,
        "task_ref": task_ref,
        "recipient": recipient,
        "kind": "REQUEST",
        "intent": intent,
        "idempotency_key": request_key,
        "scope": {"repository": repository, "expected_head": expected_head,
                  "effect": "WRITE_INTENT" if implementation else "READ_ONLY"},
        "payload": {"text": request_text},
        "evidence_refs": [],
    }
    encode_comment(req)
    if implementation and not is_exact_implementation_request(req):
        fail("UNSUPPORTED_REQUEST")
    comments, items, all_items = mailbox_snapshot(
        text, repository=repository, issue=issue,
    )
    actors = {c["id"]: c for c in comments}
    # Reserve identities from the *full* structurally valid history, even
    # when an exchange is quarantined for a wrong-parent relationship.
    # Otherwise a new POST could recreate a quarantined ID and globally poison
    # future reads with MESSAGE_ID_COLLISION or IDEMPOTENCY_CONFLICT.
    accepted_ids = {msg["message_id"] for _, msg in items}
    matching = [
        (cid, msg) for cid, msg in all_items
        if msg["idempotency_key"] == request_key or msg["message_id"] == req["message_id"]
    ]
    if matching:
        cid, existing = matching[0]
        if existing["message_id"] not in accepted_ids:
            fail("REQUEST_KEY_COLLISION")
        if fingerprint(existing) != fingerprint(req):
            fail("REQUEST_KEY_COLLISION")
        if not matching_actor(actors[cid], expect_existing_actor):
            fail("EXISTING_ACTOR_MISMATCH")
        return req, cid
    return req, None


def _new_implementation_key(
    *, repository: str, issue: int, expected_head: str,
) -> tuple[str, str]:
    """One fresh, non-authorizing observation; never used for a fixed-key retry."""
    try:
        from tools.agent_inbox import read_exact_implementation_issue
        from tools.devflow_mcp_core import GitHubReader, load_coordinator_state
        from execution_coordinator.model import CoordinatorState, Role
        from execution_coordinator.query import StateReadResult

        reader = GitHubReader.from_env()
        read_exact_implementation_issue(reader, repository=repository, issue_number=issue)
        if reader.get_branch_head(repository, "main") != expected_head:
            fail("IMPLEMENTATION_HEAD_CHANGED")
        result = load_coordinator_state(reader, require_persisted_snapshot=True)
        if (not isinstance(result, StateReadResult)
                or not isinstance(result.state, CoordinatorState)
                or not isinstance(result.state.generations, dict)
                or not isinstance(result.source_updated_at, str)
                or not result.source_updated_at.endswith("Z")):
            fail("IMPLEMENTATION_GENERATION_UNAVAILABLE")
        updated_at = datetime.fromisoformat(result.source_updated_at[:-1] + "+00:00")
        if updated_at > datetime.now(timezone.utc):
            fail("IMPLEMENTATION_GENERATION_UNAVAILABLE")
        generations = result.state.generations
        boundary = f"{repository}#{issue}|{Role.IMPLEMENTER.value}"
        # Never treat an alternate spelling of the same boundary as absence.
        if any(not isinstance(key, str) or
               (key.casefold() == boundary.casefold() and key != boundary)
               for key in generations):
            fail("IMPLEMENTATION_GENERATION_UNAVAILABLE")
        generation = generations.get(boundary, 0)
        if type(generation) is not int or not 0 <= generation < 10**18:
            fail("IMPLEMENTATION_GENERATION_UNAVAILABLE")
        key = f"kaep.impl.g{generation}.{uuid4().hex}"
        if IMPLEMENTATION_GENERATION_KEY.fullmatch(key) is None:
            fail("IMPLEMENTATION_GENERATION_UNAVAILABLE")
        return key, result.source_updated_at
    except InvalidMessage:
        raise
    except Exception:
        # Do not expose raw transport/dependency errors or fall back to zero.
        fail("IMPLEMENTATION_GENERATION_UNAVAILABLE")


def send_request(
    *, repository: str, issue: int, recipient: str, intent: str,
    request_key: str | None = None, request_text: str, expect_existing_actor: str,
    expected_head: str | None = None,
    do_send: bool = False, offline_pages: str | None = None,
    new_implementation: bool = False,
    source_preflight: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    if do_send and offline_pages is not None:
        fail("OFFLINE_POST_FORBIDDEN")
    if intent == "IMPLEMENT" and do_send:
        fail("IMPLEMENTATION_POST_NOT_ENABLED")
    source_updated_at = None
    if new_implementation:
        if (intent != "IMPLEMENT" or request_key is not None
                or offline_pages is not None or do_send
                or type(repository) is not str or not REPOSITORY.fullmatch(repository)
                or type(issue) is not int or issue < 1
                or recipient not in IMPLEMENTATION_RECIPIENTS
                or not matches(r"[0-9a-f]{40}", expected_head)
                or type(request_text) is not str or not request_text.strip()
                or type(expect_existing_actor) is not str
                or expect_existing_actor.casefold() != "kinoko34077"):
            fail("INVALID_NEW_IMPLEMENTATION_REQUEST")
        request_key, source_updated_at = _new_implementation_key(
            repository=repository, issue=issue, expected_head=expected_head,
        )
    elif request_key is None:
        fail("INVALID_IDEMPOTENCY")
    source = offline_pages if offline_pages is not None else fetch_gh_pages(repository, issue)
    req, existing_id = make_request(
        source, repository=repository, issue=issue, recipient=recipient,
        intent=intent, request_key=request_key, request_text=request_text,
        expect_existing_actor=expect_existing_actor,
        expected_head=expected_head,
    )
    output = {
        "status": "ALREADY_SENT" if existing_id is not None else
                  ("PREPARED" if not do_send else "POST_PENDING"),
        "task_ref": req["task_ref"],
        "message_id": req["message_id"],
        "exchange_id": req["exchange_id"],
        "recipient": recipient,
        "intent": intent,
        "expected_head": req["scope"]["expected_head"],
        "posted_comment_id": existing_id,
        "read_only_request": req["scope"]["effect"] == "READ_ONLY",
        **({"preview_only": True, "can_authorize_execution": False,
            "expected_previous_generation": implementation_previous_generation(req),
            "request_key": request_key,
            "generation_source": "PERSISTED_SNAPSHOT" if new_implementation else "FIXED_REQUEST_KEY",
            **({"generation_source_updated_at": source_updated_at} if new_implementation else {})}
           if intent == "IMPLEMENT" else {}),
        "agent_woken": False,
        "worker_identity_verified": False,
    }
    if existing_id is not None or not do_send:
        return output
    # Reuse exactly the authenticated complete source already validated by
    # make_request. A caller may check its own earlier correlated source at
    # the actual new-send boundary without another mailbox fetch. This hook
    # grants no write permission and is not called for previews/replays.
    if source_preflight is not None:
        try:
            approved_source = source_preflight(source)
        except Exception:
            fail("SOURCE_PREFLIGHT_UNVERIFIED")
        if approved_source is not True:
            fail("SOURCE_PREFLIGHT_REJECTED")
    post_args = dict(
        repository=repository, issue=issue, message=req,
        post_func=post_comment, fetch_func=fetch_gh_pages,
        expected_post_actor=expect_existing_actor,
    )
    if intent in {"ANALYZE", "REPORT"} and output["read_only_request"]:
        cid, receipt = post_and_verify_source_receipt(**post_args)
        output["source_revision_receipt"] = receipt
    else:
        cid = post_and_verify(**post_args)
    output["status"] = "SENT_AND_READ_BACK"
    output["posted_comment_id"] = cid
    return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--issue", type=int, required=True)
    parser.add_argument("--recipient", required=True, choices=sorted(RECIPIENTS))
    parser.add_argument("--intent", required=True, choices=sorted(PREVIEW_INTENTS))
    key_mode = parser.add_mutually_exclusive_group(required=True)
    key_mode.add_argument("--request-key",
                          help="Stable key; reuse the returned key for the same original")
    key_mode.add_argument("--new-implementation", action="store_true",
                          help="Preview a deliberately new implementation original with an observed generation; never use for retries")
    parser.add_argument("--text-file", type=Path, required=True,
                        help="Non-secret UTF-8 text to send; never put secrets in Issue comments")
    parser.add_argument("--expect-existing-actor", required=True,
                        help="Expected GitHub login for any already-posted request; not model identity")
    parser.add_argument("--expected-head",
                        help="Optional exact 40-character lowercase SHA for source-specific consultation")
    parser.add_argument("--offline-pages", type=Path,
                        help="Fixture for dry-run only")
    parser.add_argument("--send", action="store_true",
                        help="Explicitly post one ordinary GitHub Issue comment")
    args = parser.parse_args(argv)
    try:
        if args.offline_pages is not None and args.send:
            fail("OFFLINE_POST_FORBIDDEN")
        result = send_request(
            repository=args.repository, issue=args.issue, recipient=args.recipient,
            intent=args.intent, request_key=args.request_key,
            request_text=args.text_file.read_text(encoding="utf-8"),
            expect_existing_actor=args.expect_existing_actor,
            expected_head=args.expected_head,
            do_send=args.send, new_implementation=args.new_implementation,
            offline_pages=args.offline_pages.read_text(encoding="utf-8")
            if args.offline_pages is not None else None,
        )
        print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        return 0
    except (InvalidMessage, OSError, UnicodeError) as exc:
        code = str(exc) if isinstance(exc, InvalidMessage) else "REQUEST_IO_FAILED"
        print(json.dumps({"status": "BLOCKED", "reason_code": code}))
        return 2


if __name__ == "__main__":
    sys.exit(main())


