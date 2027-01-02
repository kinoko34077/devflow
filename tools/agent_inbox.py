"""Read-only KAEP Agent Inbox projection; not a task queue or runtime authority.

Uses existing trusted M3 Repository Work View for task discovery and the
unchanged KAEP v0.2 codec for source-Issue message correlation. This is only a
GET-side read model; it cannot schedule, claim, dispatch or approve work.
"""
from __future__ import annotations

from typing import Any, Mapping, Sequence
import re

try:
    from .kaep_mailbox_codec import (
        InvalidMessage, MARKER, RECIPIENTS, has_kaep_marker, read_mailbox,
        FIXED_ACK, IMPLEMENTATION_RECIPIENTS, IMPLEMENTATION_REPLY_KINDS,
        is_exact_implementation_request, fingerprint, verify_reply_chain, MESSAGE_ID,
        implementation_previous_generation,
    )
    from .github_issue_trust import is_trusted_principal
    from .kaep_repository_validation import REPOSITORY
except ImportError:  # direct stdio script from the tools directory
    from kaep_mailbox_codec import (
        InvalidMessage, MARKER, RECIPIENTS, has_kaep_marker, read_mailbox,
        FIXED_ACK, IMPLEMENTATION_RECIPIENTS, IMPLEMENTATION_REPLY_KINDS,
        is_exact_implementation_request, fingerprint, verify_reply_chain, MESSAGE_ID,
        implementation_previous_generation,
    )
    from github_issue_trust import is_trusted_principal
    from kaep_repository_validation import REPOSITORY

MAX_INBOX_TASKS = 20
MAX_ISSUE_COMMENTS = 500  # KAEP marker comments per Issue mailbox.
MAX_STORED_ISSUE_COMMENTS = 2000  # Transport bound: ordinary discussion included.
MAX_MAILBOX_BODY_BYTES = 4 * 1024 * 1024  # Retained mail, as the shared parser bound.
KNOWN_REPLY_KINDS = frozenset({"ACK", "ANSWER", "BLOCKED", "ERROR", "RESULT", "REVIEW_FEEDBACK"})
MAX_TITLE_CHARS = 120


def _safe_untrusted_title(value: object) -> str:
    """Human display hint only. Never carry multiline Issue prose as commands."""
    if type(value) is not str:
        return ""
    # Replace all controls/line separators and collapse layout whitespace.
    flattened = re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", " ", value)
    return " ".join(flattened.split())[:MAX_TITLE_CHARS]



def validate_inbox_options(recipient: str, limit: int, offset: int, work_status: str | None) -> None:
    if type(recipient) is not str or recipient not in RECIPIENTS:
        raise ValueError("INVALID_RECIPIENT")
    if type(limit) is not int or not 1 <= limit <= MAX_INBOX_TASKS:
        raise ValueError("INVALID_LIMIT")
    if type(offset) is not int or offset < 0:
        raise ValueError("INVALID_OFFSET")
    if work_status is not None and (type(work_status) is not str or not work_status):
        raise ValueError("INVALID_WORK_STATUS")


def select_task_records(
    work_view: Mapping[str, Any], *, recipient: str,
    limit: int = MAX_INBOX_TASKS, offset: int = 0,
    work_status: str | None = None,
) -> dict[str, Any]:
    """Select verified machine TASKs only; no automatic agent ownership."""
    validate_inbox_options(recipient, limit, offset, work_status)
    is_current = (
        work_view.get("source_status") == "AVAILABLE"
        and work_view.get("source_freshness") == "CURRENT"
    )
    observed = work_view.get("observed_task_view") or {}
    rows: list[dict[str, Any]] = []
    if is_current:
        for record in work_view.get("task_records") or []:
            if record.get("record_role") != "TASK":
                continue
            if work_status is not None and record.get("work_status") != work_status:
                continue
            rows.append(record)
    rows.sort(key=lambda row: row.get("issue_number", 0))
    selected = rows[offset:offset + limit] if is_current else []
    return {
        "repository": work_view.get("repository"),
        "recipient": recipient,
        "source_status": work_view.get("source_status"),
        "source_freshness": work_view.get("source_freshness"),
        "observed_task_status": observed.get("status"),
        "source_error": work_view.get("source_error"),
        "coverage_status": work_view.get("coverage_status"),
        "unresolved_open_issue_count": observed.get("unresolved_open_issue_count"),
        # Preserve the already-classified M3 source-gap categories for consumers.
        # An unavailable source is UNKNOWN, never zero. These counts are
        # observations only: no legacy/unclassified Issue becomes a TASK.
        "unresolved_issue_breakdown": {
            category: work_view.get(field) if is_current else None
            for category, field in (
                ("legacy_hint", "legacy_hint_count"),
                ("unclassified", "unclassified_count"),
                ("invalid_metadata", "invalid_metadata_count"),
                ("untrusted_metadata", "untrusted_metadata_count"),
            )
        },
        "known_task_count": observed.get("known_task_count"),
        "manual_control": work_view.get("manual_control"),
        "can_authorize_execution": False,
        "can_replace_manual_active_work": False,
        "is_full_work_inventory": bool(
            is_current and observed.get("is_complete_read")
            and offset == 0 and work_status is None and len(selected) == len(rows)
        ),
        "task_count_filtered": len(rows) if is_current else None,
        "next_offset": (offset + len(selected)) if is_current and offset + len(selected) < len(rows) else None,
        "truncated": bool(is_current and offset + len(selected) < len(rows)),
        "selected": selected,
    }


class RequestCancellationObservation:
    """Accumulate trusted cooperative cancellations during the existing read pass.

    Callers feed decoded original comments in ascending comment-ID order.
    No task, execution or model-identity authority is inferred.
    """

    def __init__(self, *, include_implementation_preview: bool = False) -> None:
        self._include_implementation_preview = include_implementation_preview
        self._roots: dict[str, dict[str, Any]] = {}
        self._cancels: dict[str, tuple[str, dict[str, Any]]] = {}
        self.observations: dict[str, str] = {}

    def observe(self, msg: dict[str, Any]) -> None:
        """Observe a message whose transport actor the caller verified."""
        parent = msg["in_reply_to"]
        kind = msg["kind"]
        if (parent is None and kind == "REQUEST"
                and msg["scope"]["effect"] == "READ_ONLY"
                and msg["intent"] in ("PING", "ANALYZE", "TEST", "REPORT")
                and msg["recipient"] != "chatgpt") or (
                self._include_implementation_preview is True
                and is_exact_implementation_request(msg)):
            self._roots[msg["message_id"]] = msg
            return
        if msg["intent"] != "CANCEL":
            return
        if kind == "CANCEL_REQUEST" and parent in self._roots:
            root = self._roots[parent]
            if (msg["exchange_id"] == root["exchange_id"]
                    and msg["task_ref"] == root["task_ref"]
                    and msg["scope"] == root["scope"]
                    and msg["recipient"] == root["recipient"]):
                self._cancels[msg["message_id"]] = (parent, msg)
                self.observations.setdefault(parent, "CANCEL_REQUEST_OBSERVED")
        elif kind == "CANCEL_ACK" and parent in self._cancels:
            root_id, request = self._cancels[parent]
            if (msg["exchange_id"] == request["exchange_id"]
                    and msg["task_ref"] == request["task_ref"]
                    and msg["scope"] == request["scope"]
                    and msg["recipient"] == "chatgpt"):
                self.observations[root_id] = "CANCEL_ACK_OBSERVED"


def _trusted_comment_actor(comment: Mapping[str, Any], expected_actor: str) -> bool:
    """Caller validates the comment shape; retain the same principal gate."""
    return (comment["user"]["login"].casefold() == expected_actor.casefold()
            and is_trusted_principal(comment))


def mail_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Keep only what a mailbox reader decodes; drop ordinary discussion text.

    Malformed body/user values pass through so the parser still rejects them.
    """
    item = {name: row[name] for name in ("id", "body", "user") if name in row}
    if type(item.get("body")) is str and not has_kaep_marker(item["body"]):
        item["body"] = ""
    user = item.get("user")
    if type(user) is dict:
        item["user"] = {name: user[name] for name in ("id", "login") if name in user}
    return item


def mailbox_over_limit(comments: Sequence[Mapping[str, Any]]) -> bool:
    """Bound mail separately from ordinary discussion, which is never decoded."""
    return (len(comments) > MAX_STORED_ISSUE_COMMENTS
            or sum(has_kaep_marker(c.get("body")) for c in comments)
            > MAX_ISSUE_COMMENTS)


def _issue_messages_for_recipients(
    comments: Sequence[Mapping[str, Any]], *, repository: str,
    issue_number: int, recipients: Sequence[str], expected_actor: str,
    include_implementation_preview: bool = False,
    strict_source: bool = False,
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    """Validate one full Issue mailbox and project exact recipient views.

    The trust filter, strict decoder and reply correlation run once regardless
    of the number of requested recipients. This does not grant task authority.
    """
    if mailbox_over_limit(comments):
        raise InvalidMessage("ISSUE_COMMENTS_LIMIT")
    task_ref = f"{repository}#{issue_number}"
    trusted_actor_ids: set[int] = set()
    trusted_comments: list[Mapping[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    for comment in comments:
        cid, user = comment.get("id"), comment.get("user")
        if type(cid) is not int or type(user) is not dict:
            raise InvalidMessage("INVALID_GITHUB_COMMENT")
        login = user.get("login")
        if type(login) is not str or not login:
            raise InvalidMessage("INVALID_GITHUB_ACTOR")
        body = comment.get("body")
        if type(body) is not str:
            raise InvalidMessage("INVALID_GITHUB_COMMENT")
        trusted_principal = _trusted_comment_actor(comment, expected_actor)
        if has_kaep_marker(body) and not trusted_principal:
            # Never let outsider-authored data participate in the global
            # mailbox collision/codec check, or hide legitimate owner roots.
            warnings.append({"comment_id": cid, "reason_code": "UNTRUSTED_MARKER_COMMENT"})
            continue
        if trusted_principal:
            trusted_actor_ids.add(cid)
        trusted_comments.append(comment)
    parsed = read_mailbox(trusted_comments, task_ref=task_ref)
    if strict_source:
        # Exact-source revalidation must not accept a display-only quarantine
        # or inconsistent original comment identities as an admission input.
        ids = [comment["id"] for comment in comments]
        if warnings or len(set(ids)) != len(ids):
            raise InvalidMessage("IMPLEMENTATION_SOURCE_UNCERTAIN")
        verify_reply_chain([msg for _, msg in parsed])
    return _project_parsed_messages_for_recipients(
        parsed, repository=repository, issue_number=issue_number,
        recipients=recipients, trusted_actor_ids=trusted_actor_ids,
        warnings=warnings,
        include_implementation_preview=include_implementation_preview,
    )


def _project_parsed_messages_for_recipients(
    parsed: Sequence[tuple[int, dict[str, Any]]], *, repository: str,
    issue_number: int, recipients: Sequence[str],
    trusted_actor_ids: set[int], warnings: list[dict[str, Any]],
    include_implementation_preview: bool = False,
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    """Pure projection of caller-validated mailbox rows; never grants authority."""
    cancellation_reader = RequestCancellationObservation(
        include_implementation_preview=include_implementation_preview)
    cancellations = cancellation_reader.observations
    roots_by_recipient: dict[str, dict[str, tuple[int, dict[str, Any]]]] = {
        target: {} for target in recipients
    }
    # Build the correlation lookup during the same validated mailbox pass.
    # A reply names a single parent, so repeated full-mailbox scans for each
    # root are unnecessary. Trusted actor, kind and recipient gates remain.
    replies_by_parent: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    for cid, msg in parsed:
        if cid in trusted_actor_ids:
            cancellation_reader.observe(msg)
        parent_id = msg["in_reply_to"]
        if (parent_id is not None and msg["kind"] in KNOWN_REPLY_KINDS
                and msg["recipient"] in ("chatgpt", "claude-code")
                and cid in trusted_actor_ids):
            replies_by_parent.setdefault(parent_id, []).append((cid, msg))
        if msg["in_reply_to"] is not None:
            continue
        is_consultation = (
            msg["kind"] == "REQUEST"
            and msg["scope"]["effect"] == "READ_ONLY"
        )
        is_review_request = (
            msg["kind"] == "REVIEW_REQUEST"
            and msg["intent"] == "REVIEW"
            and msg["scope"]["effect"] == "WRITE_INTENT"
            and msg["scope"]["expected_head"] is not None
        )
        is_implementation_preview = (
            include_implementation_preview is True
            and is_exact_implementation_request(msg)
        )
        if not (is_consultation or is_review_request or is_implementation_preview):
            continue
        recipient_roots = roots_by_recipient.get(msg["recipient"])
        if recipient_roots is None:
            continue
        if cid not in trusted_actor_ids:
            warnings.append({"comment_id": cid, "reason_code": "UNTRUSTED_ROOT_ACTOR"})
            continue
        recipient_roots[msg["message_id"]] = (cid, msg)
    out_by_recipient: dict[str, list[dict[str, Any]]] = {}
    for target, roots in roots_by_recipient.items():
        out: list[dict[str, Any]] = []
        for message_id, (cid, root) in roots.items():
            # Forward requests retain the existing GPT-destination convention.
            # M1-R adds only the accepted Claude -> ChatGPT consultation route.
            # The wire has no authenticated origin role; this observes a stored
            # route, never the identity or delivery of a reply to its origin.
            reverse = target == "chatgpt"
            reverse_consultation = (
                root["kind"] == "REQUEST"
                and root["scope"]["effect"] == "READ_ONLY"
                and root["intent"] in ("PING", "ANALYZE", "TEST", "REPORT")
            )
            implementation = is_exact_implementation_request(root)
            reply_recipient = "claude-code" if reverse else "chatgpt"
            # Keep the references from the same existing correlation pass.
            # These are observed source locators, not terminal acceptance,
            # model identity, current HEAD proof or execution authority.
            terminal_kinds = ({"RESULT", "BLOCKED"} if implementation else
                              {"REVIEW_FEEDBACK", "BLOCKED"} if root["kind"] == "REVIEW_REQUEST"
                              else {"ANSWER", "BLOCKED"})
            reply_kinds_observed = set()
            terminal_reply_refs = []
            for reply_cid, msg in replies_by_parent.get(message_id, ()):
                if not (msg["recipient"] == reply_recipient
                        and (not implementation or (
                            reply_cid > cid and msg["kind"] in IMPLEMENTATION_REPLY_KINDS
                            and (msg["kind"] != "ACK" or msg["payload"]["text"] == FIXED_ACK)
                        ))
                        and (not reverse or (
                            reverse_consultation
                            and msg["kind"] in ("ACK", "ANSWER", "BLOCKED")
                        ))
                        and msg["exchange_id"] == root["exchange_id"]
                        and msg["task_ref"] == root["task_ref"]
                        and msg["scope"] == root["scope"]
                        and msg["intent"] == root["intent"]
                        and (root["kind"] != "REVIEW_REQUEST"
                             or msg["kind"] in ("ACK", "REVIEW_FEEDBACK", "BLOCKED"))):
                    continue
                reply_kinds_observed.add(msg["kind"])
                if msg["kind"] in terminal_kinds:
                    terminal_reply_refs.append({
                        "reply_comment_id": reply_cid,
                        "reply_message_id": msg["message_id"],
                        "in_reply_to": message_id,
                        "exchange_id": root["exchange_id"],
                        "kind": msg["kind"],
                        "source_url": f"https://github.com/{repository}/issues/{issue_number}#issuecomment-{reply_cid}",
                        "actor_login_verified_only": True,
                    })
            reply_kinds = sorted(reply_kinds_observed)
            out.append({
                "source_comment_id": cid,
                "source_message_id": message_id,
                "exchange_id": root["exchange_id"],
                "kind": root["kind"],
                "intent": root["intent"],
                "expected_head": root["scope"]["expected_head"],
                "reply_kinds_observed": reply_kinds,
                "terminal_reply_refs": terminal_reply_refs,
                "status": (
                    "IMPLEMENTATION_CONFLICT_OBSERVED"
                    if "BLOCKED" in reply_kinds and "RESULT" in reply_kinds else
                    "IMPLEMENTATION_" + cancellations[message_id]
                    if message_id in cancellations else
                    "IMPLEMENTATION_RESULT_OBSERVED" if "RESULT" in reply_kinds else
                    "IMPLEMENTATION_BLOCKED_OBSERVED" if "BLOCKED" in reply_kinds else
                    "IMPLEMENTATION_ACK_OBSERVED" if "ACK" in reply_kinds else
                    "IMPLEMENTATION_REQUEST_OBSERVED"
                ) if implementation else "REVIEW_FEEDBACK_OBSERVED" if (
                    root["kind"] == "REVIEW_REQUEST"
                    and "REVIEW_FEEDBACK" in reply_kinds
                ) else "ANSWER_OBSERVED" if "ANSWER" in reply_kinds else
                          cancellations[message_id] if message_id in cancellations else
                          "BLOCKED_OBSERVED" if "BLOCKED" in reply_kinds else
                          "ACK_OBSERVED" if "ACK" in reply_kinds else "PENDING_REPLY",
                "source_url": f"https://github.com/{repository}/issues/{issue_number}#issuecomment-{cid}",
                "actor_login_verified_only": True,
                **({"preview_only": True, "can_authorize_execution": False,
                    "head_freshness": "NOT_REVALIDATED",
                    "source_fingerprint": fingerprint(root),
                    "expected_previous_generation": implementation_previous_generation(root)}
                   if implementation else {}),
                **({"cancellation_observation": cancellations[message_id]}
                   if message_id in cancellations else {}),
            })
        out.sort(key=lambda row: row["source_comment_id"])
        out_by_recipient[target] = out
    return out_by_recipient, warnings


def _read_exact_implementation_issue(
    reader: Any, *, repository: str, issue_number: int, require_open: bool,
) -> dict[str, Any]:
    if (type(repository) is not str or not REPOSITORY.fullmatch(repository)
            or type(issue_number) is not int or issue_number < 1):
        raise InvalidMessage("IMPLEMENTATION_BINDING_INVALID")
    issue = reader.get_issue(repository, issue_number)
    if (type(issue) is not dict or type(issue.get("number")) is not int
            or issue["number"] != issue_number or "pull_request" in issue
            or issue.get("html_url") != f"https://github.com/{repository}/issues/{issue_number}"
            or issue.get("state") not in ("open", "closed")
            or (require_open and issue["state"] != "open")):
        raise InvalidMessage("IMPLEMENTATION_ISSUE_NOT_OPEN_OR_MISMATCH")
    return issue


def read_exact_implementation_issue(
    reader: Any, *, repository: str, issue_number: int,
) -> None:
    """Require the open canonical Issue identity, including repository spelling."""
    _read_exact_implementation_issue(
        reader, repository=repository, issue_number=issue_number, require_open=True,
    )


def _observe_exact_implementation_original(
    reader: Any, *, repository: str, issue_number: int, recipient: str,
    source_comment_id: int, source_message_id: str, source_fingerprint: str,
    expected_head: str,
    require_open: bool,
) -> tuple[dict[str, Any], str]:
    if (
        type(repository) is not str or not REPOSITORY.fullmatch(repository)
        or type(issue_number) is not int or issue_number < 1
        or type(source_comment_id) is not int or source_comment_id < 1
        or type(recipient) is not str or recipient not in IMPLEMENTATION_RECIPIENTS
        or type(source_message_id) is not str or not MESSAGE_ID.fullmatch(source_message_id)
        or type(source_fingerprint) is not str
        or not re.fullmatch(r"[0-9a-f]{64}", source_fingerprint)
        or type(expected_head) is not str or not re.fullmatch(r"[0-9a-f]{40}", expected_head)
    ):
        raise InvalidMessage("IMPLEMENTATION_BINDING_INVALID")
    issue = _read_exact_implementation_issue(
        reader, repository=repository, issue_number=issue_number,
        require_open=require_open,
    )
    comments = reader.list_issue_comments(
        repository, issue_number, max_comments=MAX_STORED_ISSUE_COMMENTS)
    grouped, _ = _issue_messages_for_recipients(
        comments, repository=repository, issue_number=issue_number,
        recipients=(recipient,), expected_actor="kinoko34077",
        include_implementation_preview=True, strict_source=True,
    )
    rows = [
        row for row in grouped[recipient]
        if row.get("preview_only") is True
        and row["source_comment_id"] == source_comment_id
        and row["source_message_id"] == source_message_id
    ]
    if len(rows) != 1:
        raise InvalidMessage("IMPLEMENTATION_ORIGINAL_NOT_FOUND")
    row = rows[0]
    if (row["expected_head"] != expected_head
            or row["source_fingerprint"] != source_fingerprint):
        raise InvalidMessage("IMPLEMENTATION_ORIGINAL_CHANGED")
    return row, issue["state"]


def observe_exact_implementation_history(
    reader: Any, *, repository: str, issue_number: int, recipient: str,
    source_comment_id: int, source_message_id: str, source_fingerprint: str,
    expected_head: str,
) -> dict[str, Any]:
    """Identify a generation-bound original without re-admitting it to execution.

    Closed Issues and terminal/cancellation observations remain historical
    evidence. No current HEAD read, request body, assignment or mutation.
    """
    row, issue_state = _observe_exact_implementation_original(
        reader, repository=repository, issue_number=issue_number, recipient=recipient,
        source_comment_id=source_comment_id, source_message_id=source_message_id,
        source_fingerprint=source_fingerprint, expected_head=expected_head,
        require_open=False,
    )
    generation = row.get("expected_previous_generation")
    if type(generation) is not int or generation < 0:
        raise InvalidMessage("IMPLEMENTATION_ORIGINAL_NOT_GENERATION_BOUND")
    return {
        **row,
        "task_ref": f"{repository}#{issue_number}",
        "issue_state_at_read": issue_state,
        "head_freshness": "NOT_REVALIDATED",
        "history_only": True,
        "read_only": True,
        "is_authoritative_assignment": False,
    }


def observe_exact_implementation_source(
    reader: Any, *, repository: str, issue_number: int, recipient: str,
    source_comment_id: int, source_message_id: str, source_fingerprint: str,
    expected_head: str,
) -> dict[str, Any]:
    """Re-read one exact original with the existing GET-only GitHubReader.

    Internal preparation only. No caller/worker authentication, TASK eligibility,
    Claim, atomic HEAD fence or execution authorization is inferred.
    """
    row, _ = _observe_exact_implementation_original(
        reader, repository=repository, issue_number=issue_number, recipient=recipient,
        source_comment_id=source_comment_id, source_message_id=source_message_id,
        source_fingerprint=source_fingerprint, expected_head=expected_head,
        require_open=True,
    )
    if "cancellation_observation" in row:
        raise InvalidMessage("IMPLEMENTATION_CANCELLATION_OBSERVED")
    if row["status"] == "IMPLEMENTATION_CONFLICT_OBSERVED":
        raise InvalidMessage("IMPLEMENTATION_REPLY_CONFLICT")
    observed_head = reader.get_branch_head(repository, "main")
    if observed_head != expected_head:
        raise InvalidMessage("IMPLEMENTATION_HEAD_CHANGED")
    return {
        **row,
        "task_ref": f"{repository}#{issue_number}",
        "head_freshness": "MATCHED_AT_READ",
        "observed_head": observed_head,
        "read_only": True,
        "is_authoritative_assignment": False,
    }


def _issue_messages(
    comments: Sequence[Mapping[str, Any]], *, repository: str,
    issue_number: int, recipient: str, expected_actor: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Compatibility single-recipient entrypoint for the Agent Inbox."""
    grouped, warnings = _issue_messages_for_recipients(
        comments, repository=repository, issue_number=issue_number,
        recipients=(recipient,), expected_actor=expected_actor,
    )
    return grouped[recipient], warnings


def build_agent_inbox(
    work_view: Mapping[str, Any], *,
    recipient: str, comments_by_issue: Mapping[int, Sequence[Mapping[str, Any]]],
    errors_by_issue: Mapping[int, str] | None = None,
    limit: int = MAX_INBOX_TASKS, offset: int = 0,
    work_status: str | None = None, expected_actor: str = "kinoko34077",
) -> dict[str, Any]:
    """Produce a bounded read-only observation, not an assignment/Claim."""
    if type(expected_actor) is not str or not expected_actor:
        raise ValueError("INVALID_EXPECTED_ACTOR")
    selection = select_task_records(
        work_view, recipient=recipient, limit=limit, offset=offset,
        work_status=work_status)
    issues: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    if selection["source_status"] == "AVAILABLE" and selection["source_freshness"] == "CURRENT":
        for record in selection["selected"]:
            number = record["issue_number"]
            item = {
                "issue_number": number, "url": record["url"],
                "title": _safe_untrusted_title(record.get("title")),
                "title_is_untrusted": True,
                "work_status": record["work_status"],
                "record_role": "TASK", "recipient_assignment_inferred": False,
                "requests": None, "source_state": "UNAVAILABLE",
            }
            if number in (errors_by_issue or {}):
                errors.append({"issue_number": number, "reason_code": errors_by_issue[number]})
            elif number not in comments_by_issue:
                errors.append({"issue_number": number, "reason_code": "COMMENTS_NOT_READ"})
            else:
                try:
                    item["requests"], warnings = _issue_messages(
                        comments_by_issue[number],
                        repository=selection["repository"], issue_number=number,
                        recipient=recipient, expected_actor=expected_actor)
                    item["source_state"] = "AVAILABLE"
                    errors.extend({"issue_number": number, **warning} for warning in warnings)
                except (InvalidMessage, ValueError) as exc:
                    errors.append({"issue_number": number, "reason_code": str(exc)})
            issues.append(item)
    return {
        **{key: value for key, value in selection.items() if key != "selected"},
        "schema_version": "kaep.agent-inbox.read.v0.1",
        "issues": issues,
        "errors": errors,
        "has_unknown_work": not selection["is_full_work_inventory"] or bool(errors),
        "is_authoritative_assignment": False,
        "is_live_agent_delivery": False,
    }
