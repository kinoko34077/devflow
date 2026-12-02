"""Exact implementation message projection: offline, no delivery or execution."""
from __future__ import annotations

import json
import unittest

from tools import agent_inbox
from tools.kaep_mailbox_codec import FIXED_ACK, encode_comment
from tools.kaep_request_sender import make_request
from tools.kaep_reply_sender import make_reply

REPO = "kinoko34077/devflow"
ISSUE = 885
OWNER = "kinoko34077"
HEAD = "a" * 40


def comment(cid, message, actor_id=79015263):
    return {"id": cid, "body": encode_comment(message),
            "user": {"login": OWNER, "id": actor_id}}


def root(recipient="codex"):
    return make_request("[[]]", repository=REPO, issue=ISSUE,
                        recipient=recipient, intent="IMPLEMENT",
                        request_key="kaep.preview.exact.885",
                        request_text="Offline fixture only", expected_head=HEAD,
                        expect_existing_actor=OWNER)[0]


def reply(parent, kind, body=None):
    return make_reply(json.dumps([[comment(11, parent)]]), repository=REPO,
                      issue=ISSUE, parent_message_id=parent["message_id"],
                      kind=kind, response_text=body or (
                          FIXED_ACK if kind == "ACK" else "Report only"),
                      expect_actor=OWNER, parent_recipient=parent["recipient"])[0]


def observe(comments, preview=True):
    return agent_inbox._issue_messages_for_recipients(
        comments, repository=REPO, issue_number=ISSUE,
        recipients=("codex", "claude-code", "chatgpt"),
        expected_actor=OWNER, include_implementation_preview=preview)


class ImplementationPreviewTests(unittest.TestCase):
    def test_default_live_projection_does_not_expose_implementation(self):
        original = root()
        replies = [comment(11, original), comment(12, reply(original, "ACK"))]
        rows, warnings = observe(replies, preview=False)
        self.assertEqual({"codex": [], "claude-code": [], "chatgpt": []}, rows)
        self.assertEqual([], warnings)
        default, _ = agent_inbox._issue_messages(
            replies, repository=REPO, issue_number=ISSUE,
            recipient="codex", expected_actor=OWNER)
        self.assertEqual([], default)

    def test_exact_root_and_correlated_receipt_or_result_only(self):
        for recipient in ("codex", "claude-code"):
            original = root(recipient)
            ack = reply(original, "ACK")
            result = reply(original, "RESULT")
            for comments, state, kinds in (
                ([comment(11, original)], "REQUEST", []),
                ([comment(11, original), comment(12, ack)], "ACK", ["ACK"]),
                ([comment(11, original), comment(12, ack), comment(13, result)],
                 "RESULT", ["ACK", "RESULT"]),
            ):
                with self.subTest(recipient=recipient, state=state):
                    grouped, warnings = observe(comments)
                    row, = grouped[recipient]
                    self.assertEqual("IMPLEMENTATION_" + state + "_OBSERVED", row["status"])
                    self.assertEqual(kinds, row["reply_kinds_observed"])
                    self.assertEqual(HEAD, row["expected_head"])
                    self.assertEqual(original["message_id"], row["source_message_id"])
                    self.assertTrue(row["preview_only"])
                    self.assertFalse(row["can_authorize_execution"])
                    self.assertEqual("NOT_REVALIDATED", row["head_freshness"])
                    self.assertNotIn("Report only", json.dumps(row))
                    self.assertEqual([], warnings)
                    for other in set(grouped) - {recipient}:
                        self.assertEqual([], grouped[other])

    def test_invalid_or_untrusted_root_not_observed(self):
        original = root()
        for invalid in (dict(original, scope=dict(original["scope"], expected_head=None)),
                        dict(original, recipient="chatgpt"),
                        dict(original, intent="REVISE"),
                        dict(original, in_reply_to="msg_unrelated")):
            rows, _ = observe([comment(11, invalid)])
            self.assertFalse(any(rows.values()))
        rows, warnings = observe([comment(11, original, 999)])
        self.assertFalse(any(rows.values()))
        self.assertEqual("UNTRUSTED_MARKER_COMMENT", warnings[0]["reason_code"])

    def test_mismatched_or_premature_reply_does_not_change_root(self):
        original = root()
        ack = reply(original, "ACK")
        for invalid in (dict(ack, recipient="claude-code"),
                        dict(ack, scope=dict(ack["scope"], expected_head="b" * 40)),
                        dict(ack, exchange_id="ex_unrelated"),
                        dict(ack, in_reply_to="msg_unrelated"),
                        dict(ack, intent="REVISE"),
                        dict(ack, payload={"text": "claim accepted"}),
                        dict(ack, kind="ANSWER")):
            rows, _ = observe([comment(11, original), comment(12, invalid)])
            self.assertEqual("IMPLEMENTATION_REQUEST_OBSERVED", rows["codex"][0]["status"])
        for comments in ([comment(10, ack), comment(11, original)],
                         [comment(11, original), comment(12, ack, 999)]):
            rows, _ = observe(comments)
            self.assertEqual("IMPLEMENTATION_REQUEST_OBSERVED", rows["codex"][0]["status"])

    def test_blocked_and_conflicting_terminal_reports_are_distinct(self):
        original = root()
        blocked = reply(original, "BLOCKED")
        result = reply(original, "RESULT")
        rows, _ = observe([comment(11, original), comment(12, blocked)])
        self.assertEqual("IMPLEMENTATION_BLOCKED_OBSERVED", rows["codex"][0]["status"])
        rows, _ = observe([comment(11, original), comment(12, blocked), comment(13, result)])
        self.assertEqual("IMPLEMENTATION_CONFLICT_OBSERVED", rows["codex"][0]["status"])
        self.assertFalse(rows["codex"][0]["can_authorize_execution"])
