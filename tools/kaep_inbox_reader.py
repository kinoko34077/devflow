"""Read-only KAEP v0.2 GitHub Issue inbox inspection.

Only accepts GitHub REST comments as fetched by the existing authenticated gh CLI,
or a complete offline test fixture. Does not post messages, call an agent, claim
work, inspect credentials, change permissions or launch Actions.

A GitHub actor login is transport metadata and NOT Claude/ChatGPT proof.
All payload text is untrusted and deliberately hidden from default output.
"""
from __future__ import annotations

import argparse
from functools import partial
import http.client
import io
import json
from pathlib import Path
import re
import subprocess
import sys
from time import monotonic
from typing import Any

from devflow_mapped_read import MappedReadError
from devflow_mapped_read.github_pages import iter_linked_pages
from tools.kaep_mailbox_codec import (
    fail,
    InvalidMessage,
    MARKER,
    RECIPIENTS,
    read_mailbox,
    isolate_cross_exchange_replies,
    unique_pairs,
)
from tools.kaep_repository_validation import REPOSITORY

MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_COMMENT_PAGES = 100
PAGE_SIZE = 100

_no_duplicate_json_keys = partial(
    unique_pairs, duplicate_code="DUPLICATE_GITHUB_FIELD"
)


def parse_pages(text: str, *, repository: str, issue: int) -> list[dict[str, Any]]:
    """Flatten a complete GitHub result preserving native comment pages.

    Fail closed on malformed, oversize, unordered or duplicate pages. Caller
    must still establish transport completion before using the result.
    """
    if type(text) is not str or len(text.encode("utf-8")) > MAX_RESPONSE_BYTES:
        fail("MAILBOX_TOO_LARGE")
    if not REPOSITORY.fullmatch(repository) or type(issue) is not int or issue < 1:
        fail("INVALID_TARGET")
    try:
        pages = json.loads(text, object_pairs_hook=_no_duplicate_json_keys)
    except (json.JSONDecodeError, UnicodeError, RecursionError) as exc:
        raise InvalidMessage("INVALID_GITHUB_JSON") from exc
    if type(pages) is not list or len(pages) > MAX_COMMENT_PAGES:
        fail("INVALID_PAGES")
    if not pages:
        fail("MISSING_PAGES")
    output: list[dict[str, Any]] = []
    prev = 0
    for n, page in enumerate(pages):
        if type(page) is not list or len(page) > PAGE_SIZE:
            fail("INVALID_PAGE")
        # All nonterminal pages of GitHub's per_page=100 paginated response are full.
        if n < len(pages) - 1 and len(page) != PAGE_SIZE:
            fail("INCOMPLETE_PAGE")
        if not page and n < len(pages) - 1:
            fail("INCOMPLETE_PAGE")
        for comment in page:
            if type(comment) is not dict:
                fail("INVALID_COMMENT")
            cid = comment.get("id")
            body = comment.get("body")
            user = comment.get("user")
            if type(cid) is not int or cid <= prev or type(body) is not str:
                fail("INVALID_COMMENT_SEQUENCE")
            if type(user) is not dict or not isinstance(user.get("login"), str) or not user["login"]:
                fail("MISSING_GITHUB_ACTOR")
            if not body.startswith(MARKER):
                # Ordinary discussion is not agent instruction and is not emitted.
                pass
            prev = cid
            actor_id = user.get("id")
            output.append({
                "id": cid,
                "body": body,
                "actor_login": user["login"],
                # Never project a malformed value as a numeric identity.
                "actor_id": actor_id if type(actor_id) is int and actor_id > 0 else None,
            })
    return output


def inspect_pages(
    text: str, *, repository: str, issue: int, recipient: str,
    after_id: int = 0, include_text: bool = False,
) -> dict[str, Any]:
    if recipient not in RECIPIENTS or type(after_id) is not int or after_id < 0:
        fail("INVALID_FILTER")
    comments = parse_pages(text, repository=repository, issue=issue)
    task_ref = f"{repository}#{issue}"
    # Validate whole mailbox before filtering so conflicts before the cursor
    # cannot be hidden by a partial read.
    full = read_mailbox(comments, task_ref=task_ref)
    valid, quarantined = isolate_cross_exchange_replies(
        [msg for _, msg in full]
    )
    accepted_ids = {msg["message_id"] for msg in valid}
    accepted = [
        (cid, msg) for cid, msg in full
        if cid > after_id and msg["recipient"] == recipient
        and msg["message_id"] in accepted_ids
    ]
    actors = {c["id"]: c for c in comments}
    messages: list[dict[str, Any]] = []
    for cid, msg in accepted:
        item = {
            "comment_id": cid,
            "github_actor_login": actors[cid]["actor_login"],
            # Trust decisions key on the numeric id; a login can be renamed.
            "github_actor_id": actors[cid]["actor_id"],
            "provider_identity_verified": False,
            "exchange_id": msg["exchange_id"],
            "message_id": msg["message_id"],
            "in_reply_to": msg["in_reply_to"],
            "kind": msg["kind"],
            "intent": msg["intent"],
            "effect_intent": msg["scope"]["effect"],
        }
        if include_text:
            item["untrusted_payload_text"] = msg["payload"]["text"]
        messages.append(item)
    return {
        "task_ref": task_ref,
        "recipient": recipient,
        "after_id": after_id,
        "observed_latest_comment_id": comments[-1]["id"] if comments else 0,
        "messages": messages,
        "quarantined_exchanges": [
            {"exchange_id": exchange_id, "reason": "CROSS_EXCHANGE_REPLY"}
            for exchange_id in quarantined
        ],
        "read_only": True,
        "claim_or_agent_execution_proven": False,
        "complete_paginated_read_required": True,
    }


def fetch_gh_pages(repository: str, issue: int) -> str:
    """Read real REST pages with the existing authenticated gh GET transport.

    Preserve the historical pages-of-comments return shape without depending
    on gh's version-specific --paginate/--slurp output aggregation. The
    shared iterator owns page progression; never follow a URL from Link.
    """
    if not REPOSITORY.fullmatch(repository) or type(issue) is not int or issue < 1:
        fail("INVALID_TARGET")
    deadline = monotonic() + 30
    bodies: list[str] = []
    body_bytes = 2  # outer JSON array brackets

    def get_page(path: str) -> tuple[Any, str]:
        nonlocal body_bytes
        remaining = deadline - monotonic()
        if remaining <= 0:
            fail("GITHUB_READ_UNAVAILABLE")
        try:
            response = subprocess.run(
                ["gh", "api", "--method", "GET", "--include",
                 "-H", "Accept: application/vnd.github+json", path],
                capture_output=True, timeout=remaining, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise InvalidMessage("GITHUB_READ_UNAVAILABLE") from None
        # Never expose stderr or response headers/body on failure.
        if response.returncode != 0:
            fail("GITHUB_READ_FAILED")
        raw = response.stdout
        if not isinstance(raw, bytes):
            fail("GITHUB_READ_FAILED")
        boundary = re.search(br"\r?\n\r?\n", raw)
        if boundary is None:
            fail("GITHUB_READ_FAILED")
        status, sep, header_bytes = raw[:boundary.start()].partition(b"\n")
        if not sep or not re.fullmatch(br"HTTP/\S+ 200(?:[ \t][^\r\n]*)?\r?", status):
            fail("GITHUB_READ_FAILED")
        try:
            headers = http.client.parse_headers(io.BytesIO(header_bytes + b"\r\n\r\n"))
        except (http.client.HTTPException, UnicodeError, ValueError):
            raise InvalidMessage("GITHUB_READ_FAILED") from None
        if headers.defects:
            fail("GITHUB_READ_FAILED")
        links = headers.get_all("Link", [])
        if len(links) > 1:
            fail("GITHUB_READ_FAILED")
        link = links[0] if links else ""
        if links:
            # GitHub's native pagination links have one known rel per URL.
            # Reject ambiguous/malformed completion evidence, not just bad JSON.
            pattern = r'\s*<[^<>\s]+>\s*;\s*rel="(next|prev|first|last)"\s*'
            rels = [re.fullmatch(pattern, part) for part in link.split(",")]
            if any(match is None for match in rels):
                fail("GITHUB_READ_FAILED")
            names = [match.group(1) for match in rels if match is not None]
            if len(names) != len(set(names)):
                fail("GITHUB_READ_FAILED")
        body = raw[boundary.end():].strip()
        body_bytes += len(body) + bool(bodies)
        if body_bytes > MAX_RESPONSE_BYTES:
            fail("MAILBOX_TOO_LARGE")
        try:
            text = body.decode("utf-8", errors="strict")
            rows = json.loads(text, object_pairs_hook=_no_duplicate_json_keys)
        except (UnicodeError, json.JSONDecodeError, RecursionError):
            raise InvalidMessage("INVALID_GITHUB_JSON") from None
        if type(rows) is not list:
            fail("INVALID_PAGE")
        if 'rel="next"' in link and len(rows) != PAGE_SIZE:
            fail("INCOMPLETE_PAGE")
        bodies.append(text)
        return rows, link

    try:
        for _ in iter_linked_pages(
            lambda page: f"/repos/{repository}/issues/{issue}/comments?per_page={PAGE_SIZE}&page={page}",
            get_page, per_page=PAGE_SIZE, max_pages=MAX_COMMENT_PAGES,
        ):
            pass
    except MappedReadError as exc:
        raise InvalidMessage("INVALID_PAGES" if str(exc) == "PAGE_LIMIT" else "INVALID_PAGE") from None
    return "[" + ",".join(bodies) + "]"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--issue", type=int, required=True)
    parser.add_argument("--recipient", choices=sorted(RECIPIENTS), required=True)
    parser.add_argument("--after-id", type=int, default=0)
    parser.add_argument("--offline-pages", type=Path)
    parser.add_argument("--include-text", action="store_true",
                        help="Explicitly include untrusted payload; not authority")
    args = parser.parse_args(argv)
    try:
        if args.offline_pages:
            text = args.offline_pages.read_text(encoding="utf-8")
        else:
            text = fetch_gh_pages(args.repository, args.issue)
        result = inspect_pages(
            text, repository=args.repository, issue=args.issue,
            recipient=args.recipient, after_id=args.after_id,
            include_text=args.include_text,
        )
    except (InvalidMessage, OSError, UnicodeError) as exc:
        code = str(exc) if isinstance(exc, InvalidMessage) else "OFFLINE_READ_FAILED"
        print(json.dumps({"status": "BLOCKED", "reason_code": code}))
        return 2
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
