"""Exact implementation message projection: offline, no delivery or execution."""
from __future__ import annotations

import json
import unittest

from tools import agent_inbox, devflow_mcp_core
from tools.kaep_mailbox_codec import FIXED_ACK, InvalidMessage, encode_comment, fingerprint, is_exact_implementation_request, implementation_previous_generation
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


class GenerationBoundOriginalTests(unittest.TestCase):
    def original(self, key="kaep.impl.g0.fixture"):
        return make_request("[[]]", repository=REPO, issue=ISSUE,
                            recipient="codex", intent="IMPLEMENT", request_key=key,
                            request_text="Fixture", expected_head=HEAD,
                            expect_existing_actor=OWNER)[0]

    def test_canonical_original_generation_and_preview_only(self):
        for generation in (0, 1, 123456):
            original = self.original(f"kaep.impl.g{generation}.fixture")
            self.assertEqual(generation, implementation_previous_generation(original))
            rows, _ = observe([comment(11, original)])
            self.assertEqual(generation, rows["codex"][0]["expected_previous_generation"])
            self.assertFalse(rows["codex"][0]["can_authorize_execution"])
            self.assertNotEqual(root()["message_id"], original["message_id"])

    def test_legacy_or_malformed_key_is_not_generation_bound(self):
        for key in ("kaep.preview.exact.885", "kaep.impl.g01.fixture",
                    "kaep.impl.g-1.fixture", "kaep.impl.g0.",
                    "kaep.impl.g1000000000000000000.fixture"):
            original = self.original(key)
            self.assertIsNone(implementation_previous_generation(original))
            rows, _ = observe([comment(11, original)])
            self.assertIsNone(rows["codex"][0]["expected_previous_generation"])

    def test_generation_cannot_be_changed_while_preserving_original_identity(self):
        original = self.original()
        changed = dict(original, idempotency_key="kaep.impl.g1.fixture")
        self.assertIsNone(implementation_previous_generation(changed))
        for field in ("exchange_id", "message_id"):
            changed = dict(original, **{field: "ex_other" if field == "exchange_id" else "msg_other"})
            self.assertIsNone(implementation_previous_generation(changed))
        self.assertNotEqual(original["message_id"], self.original("kaep.impl.g1.fixture")["message_id"])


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


class ExactSourceBindingTests(unittest.TestCase):
    def setUp(self):
        self.original = root()
        self.issue = {
            "number": ISSUE, "state": "open",
            "repository_url": "https://api.github.com/repos/" + REPO,
            "html_url": f"https://github.com/{REPO}/issues/{ISSUE}",
        }
        self.comments = [comment(11, self.original)]
        self.head = HEAD
        self.calls = []
        self.reader = devflow_mcp_core.GitHubReader(transport=self.transport)
        self.binding = dict(repository=REPO, issue_number=ISSUE, recipient="codex",
                            source_comment_id=11, source_message_id=self.original["message_id"],
                            source_fingerprint=fingerprint(self.original), expected_head=HEAD)

    def transport(self, url, headers):
        self.calls.append(url)
        base = "https://api.github.com/repos/" + REPO
        if url == f"{base}/issues/{ISSUE}":
            return self.issue
        if url.startswith(f"{base}/issues/{ISSUE}/comments?"):
            # Match the existing paginated reader, including its bounded read.
            from urllib.parse import parse_qs, urlsplit
            query = parse_qs(urlsplit(url).query)
            page, size = int(query["page"][0]), int(query["per_page"][0])
            return self.comments[(page-1)*size:page*size]
        if url == f"{base}/branches/main":
            return {"name": "main", "commit": {"sha": self.head}}
        raise AssertionError("unexpected read")

    def run_binding(self, **changes):
        return agent_inbox.observe_exact_implementation_source(
            self.reader, **dict(self.binding, **changes))

    def use_generation_bound_original(self):
        self.original = GenerationBoundOriginalTests().original("kaep.impl.g7.fixture")
        self.comments = [comment(11, self.original)]
        self.binding.update(source_message_id=self.original["message_id"],
                            source_fingerprint=fingerprint(self.original))

    def run_history(self, **changes):
        return agent_inbox.observe_exact_implementation_history(
            self.reader, **dict(self.binding, **changes))

    def test_history_preserves_original_generation_without_current_head(self):
        self.use_generation_bound_original()
        for state in ("open", "closed"):
            for head in (HEAD, "b" * 40, None):
                with self.subTest(state=state, head=head):
                    self.calls.clear()
                    self.issue["state"], self.head = state, head
                    row = self.run_history()
                    self.assertEqual(2, len(self.calls))
                    self.assertFalse(any(url.endswith("/branches/main") for url in self.calls))
                    self.assertEqual(7, row["expected_previous_generation"])
                    self.assertEqual(state, row["issue_state_at_read"])
                    self.assertEqual(HEAD, row["expected_head"])
                    self.assertEqual("NOT_REVALIDATED", row["head_freshness"])
                    self.assertNotIn("observed_head", row)
                    self.assertTrue(row["history_only"])
                    self.assertTrue(row["read_only"])
                    self.assertFalse(row["can_authorize_execution"])
                    self.assertFalse(row["is_authoritative_assignment"])
                    self.assertNotIn("Fixture", json.dumps(row))
        self.issue["state"] = "closed"
        with self.assertRaisesRegex(InvalidMessage, "IMPLEMENTATION_ISSUE_NOT_OPEN_OR_MISMATCH"):
            self.run_binding()

    def test_history_retains_cancel_terminal_and_conflict_observations(self):
        self.use_generation_bound_original()
        original = self.original
        cancel = cancellation(original)
        for replies, status in (
            ([reply(original, "ACK")], "IMPLEMENTATION_ACK_OBSERVED"),
            ([reply(original, "RESULT")], "IMPLEMENTATION_RESULT_OBSERVED"),
            ([reply(original, "BLOCKED")], "IMPLEMENTATION_BLOCKED_OBSERVED"),
            ([cancel], "IMPLEMENTATION_CANCEL_REQUEST_OBSERVED"),
            ([cancel, cancellation(original, ack=True, cancel=cancel)],
             "IMPLEMENTATION_CANCEL_ACK_OBSERVED"),
            ([reply(original, "BLOCKED"), reply(original, "RESULT")],
             "IMPLEMENTATION_CONFLICT_OBSERVED"),
        ):
            with self.subTest(status=status):
                self.calls.clear()
                self.comments = [comment(11, original)] + [
                    comment(12 + i, message) for i, message in enumerate(replies)]
                row = self.run_history()
                self.assertEqual(status, row["status"])
                self.assertEqual(7, row["expected_previous_generation"])
                self.assertEqual(2, len(self.calls))
                self.assertFalse(row["can_authorize_execution"])

    def test_history_refuses_legacy_original_and_identity_mismatch(self):
        with self.assertRaisesRegex(InvalidMessage, "IMPLEMENTATION_ORIGINAL_NOT_GENERATION_BOUND"):
            self.run_history()
        self.use_generation_bound_original()
        for changes, code in (
            ({"source_comment_id": 12}, "IMPLEMENTATION_ORIGINAL_NOT_FOUND"),
            ({"source_message_id": "msg_other"}, "IMPLEMENTATION_ORIGINAL_NOT_FOUND"),
            ({"source_fingerprint": "b" * 64}, "IMPLEMENTATION_ORIGINAL_CHANGED"),
            ({"expected_head": "b" * 40}, "IMPLEMENTATION_ORIGINAL_CHANGED"),
            ({"issue_number": True}, "IMPLEMENTATION_BINDING_INVALID"),
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(InvalidMessage, code):
                self.run_history(**changes)
        for comments in (
            [],
            [comment(11, self.original, 999)],
            [comment(11, self.original), comment(11, self.original)],
            [comment(11, dict(self.original, payload={"text": "edited"}))],
            [{"id": n, "body": "ordinary", "user": {"login": OWNER, "id": 79015263}}
             for n in range(1, 502)],
        ):
            self.comments = comments
            with self.subTest(count=len(comments)), self.assertRaises(InvalidMessage):
                self.run_history()
        self.assertFalse(any(url.endswith("/branches/main") for url in self.calls))
        self.comments = [comment(11, self.original)]
        self.issue["state"] = "unknown"
        with self.assertRaisesRegex(InvalidMessage, "IMPLEMENTATION_ISSUE_NOT_OPEN_OR_MISMATCH"):
            self.run_history()

    def test_exact_source_reuses_real_reader_and_no_authority(self):
        row = self.run_binding()
        self.assertEqual(3, len(self.calls))
        self.assertEqual(f"{REPO}#{ISSUE}", row["task_ref"])
        self.assertEqual(HEAD, row["observed_head"])
        self.assertEqual("MATCHED_AT_READ", row["head_freshness"])
        self.assertEqual(fingerprint(self.original), row["source_fingerprint"])
        self.assertTrue(row["read_only"])
        self.assertFalse(row["can_authorize_execution"])
        self.assertFalse(row["is_authoritative_assignment"])
        self.assertNotIn("Offline fixture only", json.dumps(row))

    def test_long_ordinary_discussion_does_not_hide_the_original(self):
        expected = self.run_binding()
        self.comments += [
            {"id": n, "body": "ordinary", "user": {"login": OWNER, "id": 79015263}}
            for n in range(100, 701)]
        self.assertEqual(expected, self.run_binding())

    def test_invalid_binding_before_any_read(self):
        for changes in ({"repository": "other/repo"}, {"issue_number": True},
                        {"recipient": "chatgpt"}, {"source_comment_id": 0},
                        {"source_message_id": "bad"}, {"source_fingerprint": "x"},
                        {"expected_head": None}):
            with self.subTest(changes=changes):
                with self.assertRaisesRegex(InvalidMessage, "IMPLEMENTATION_BINDING_INVALID"):
                    self.run_binding(**changes)
        self.assertEqual([], self.calls)

    def test_closed_or_mismatched_issue_stops_before_comments(self):
        self.issue["state"] = "closed"
        with self.assertRaisesRegex(InvalidMessage, "IMPLEMENTATION_ISSUE_NOT_OPEN_OR_MISMATCH"):
            self.run_binding()
        self.assertEqual(1, len(self.calls))
        self.issue["state"] = "open"
        self.issue["repository_url"] = "https://api.github.com/repos/other/repo"
        with self.assertRaises(devflow_mcp_core.DevflowMCPError):
            self.run_binding()
        self.assertEqual(2, len(self.calls))

    def test_changed_original_or_wrong_locator_stops_before_head(self):
        for changes, code in (
            ({"source_comment_id": 12}, "IMPLEMENTATION_ORIGINAL_NOT_FOUND"),
            ({"source_message_id": "msg_other"}, "IMPLEMENTATION_ORIGINAL_NOT_FOUND"),
            ({"recipient": "claude-code"}, "IMPLEMENTATION_ORIGINAL_NOT_FOUND"),
            ({"source_fingerprint": "b"*64}, "IMPLEMENTATION_ORIGINAL_CHANGED"),
            ({"expected_head": "b"*40}, "IMPLEMENTATION_ORIGINAL_CHANGED"),
        ):
            with self.subTest(changes=changes):
                self.calls.clear()
                with self.assertRaisesRegex(InvalidMessage, code):
                    self.run_binding(**changes)
                self.assertEqual(2, len(self.calls))
        self.comments = [comment(11, dict(self.original, payload={"text": "edited"}))]
        with self.assertRaisesRegex(InvalidMessage, "IMPLEMENTATION_ORIGINAL_CHANGED"):
            self.run_binding()

    def test_untrusted_duplicate_truncated_or_broken_chain_refused(self):
        ack = reply(self.original, "ACK")
        for comments, code in (
            ([comment(11, self.original, 999)], "IMPLEMENTATION_SOURCE_UNCERTAIN"),
            ([comment(11, self.original), comment(11, self.original)], "IMPLEMENTATION_SOURCE_UNCERTAIN"),
            ([comment(11, self.original), comment(12, dict(ack, in_reply_to="msg_missing"))],
             "UNKNOWN_PARENT"),
            ([{"id": n, "body": "ordinary", "user": {"login": OWNER, "id": 79015263}}
              for n in range(1, agent_inbox.MAX_STORED_ISSUE_COMMENTS + 2)],
             "ISSUE_COMMENTS_LIMIT"),
        ):
            with self.subTest(code=code):
                self.comments = comments
                self.calls.clear()
                with self.assertRaisesRegex(InvalidMessage, code):
                    self.run_binding()
                self.assertFalse(any(url.endswith("/branches/main") for url in self.calls))

    def test_head_mismatch_and_unavailable_rejected(self):
        self.head = "b"*40
        with self.assertRaisesRegex(InvalidMessage, "IMPLEMENTATION_HEAD_CHANGED"):
            self.run_binding()
        self.head = None
        with self.assertRaises(devflow_mcp_core.DevflowMCPError):
            self.run_binding()


def cancellation(original, *, ack=False, cancel=None):
    parent = cancel if ack else original
    return dict(original, kind="CANCEL_ACK" if ack else "CANCEL_REQUEST",
                intent="CANCEL", recipient="chatgpt" if ack else original["recipient"],
                message_id="msg_cancel_ack" if ack else "msg_cancel_request",
                idempotency_key="kaep.cancel.ack" if ack else "kaep.cancel.request",
                in_reply_to=parent["message_id"], payload={"text": "Cancellation only"})


class CancellationSafetyTests(unittest.TestCase):
    def test_cancel_and_ack_are_visible_in_preview_with_terminal_replies(self):
        original = root()
        cancel = cancellation(original)
        cancel_ack = cancellation(original, ack=True, cancel=cancel)
        for tail, status, observation in (
            ([], "IMPLEMENTATION_CANCEL_REQUEST_OBSERVED", "CANCEL_REQUEST_OBSERVED"),
            ([comment(13, cancel_ack)], "IMPLEMENTATION_CANCEL_ACK_OBSERVED", "CANCEL_ACK_OBSERVED"),
            ([comment(13, reply(original, "RESULT"))], "IMPLEMENTATION_CANCEL_REQUEST_OBSERVED", "CANCEL_REQUEST_OBSERVED"),
            ([comment(13, reply(original, "BLOCKED")), comment(14, reply(original, "RESULT"))],
             "IMPLEMENTATION_CONFLICT_OBSERVED", "CANCEL_REQUEST_OBSERVED"),
        ):
            comments = [comment(11, original), comment(12, cancel)] + tail
            row, = observe(comments)[0]["codex"]
            self.assertEqual(status, row["status"])
            self.assertEqual(observation, row["cancellation_observation"])
            self.assertFalse(row["can_authorize_execution"])
            self.assertFalse(any(observe(comments, preview=False)[0].values()))

    def test_mismatched_cancel_and_ack_are_not_accepted(self):
        original = root()
        cancel = cancellation(original)
        for altered in (dict(cancel, recipient="claude-code"),
                        dict(cancel, scope=dict(cancel["scope"], expected_head="b"*40)),
                        dict(cancel, exchange_id="ex_wrong")):
            row, = observe([comment(11, original), comment(12, altered)])[0]["codex"]
            self.assertNotIn("cancellation_observation", row)
        wrong_ack = dict(cancellation(original, ack=True, cancel=cancel), recipient="codex")
        row, = observe([comment(11, original), comment(12, cancel), comment(13, wrong_ack)])[0]["codex"]
        self.assertEqual("CANCEL_REQUEST_OBSERVED", row["cancellation_observation"])

    def test_exact_source_cancellation_and_conflict_stop_before_head(self):
        original = root()
        cancel = cancellation(original)
        cancel_ack = cancellation(original, ack=True, cancel=cancel)
        for comments, code in (
            ([comment(11, original), comment(12, cancel)], "IMPLEMENTATION_CANCELLATION_OBSERVED"),
            ([comment(11, original), comment(12, cancel), comment(13, cancel_ack)], "IMPLEMENTATION_CANCELLATION_OBSERVED"),
            ([comment(11, original), comment(12, cancel), comment(13, reply(original, "RESULT"))], "IMPLEMENTATION_CANCELLATION_OBSERVED"),
            ([comment(11, original), comment(12, reply(original, "BLOCKED")), comment(13, reply(original, "RESULT"))], "IMPLEMENTATION_REPLY_CONFLICT"),
            ([comment(11, original), comment(12, cancel), comment(13, reply(original, "BLOCKED")), comment(14, reply(original, "RESULT"))], "IMPLEMENTATION_CANCELLATION_OBSERVED"),
        ):
            with self.subTest(code=code, count=len(comments)):
                fixture = ExactSourceBindingTests()
                fixture.setUp()
                fixture.comments = comments
                with self.assertRaisesRegex(InvalidMessage, code):
                    fixture.run_binding()
                self.assertEqual(2, len(fixture.calls))

    def test_nonowner_parent_cannot_be_accepted_by_choosing_nonowner_login(self):
        original = root()
        outsider = comment(11, original, 999)
        outsider["user"]["login"] = "mallory"
        with self.assertRaisesRegex(InvalidMessage, "PARENT_ACTOR_MISMATCH"):
            make_reply(json.dumps([[outsider]]), repository=REPO, issue=ISSUE,
                       parent_message_id=original["message_id"], kind="BLOCKED",
                       response_text="Report only", expect_actor="mallory",
                       parent_recipient="codex", reply_actor=OWNER)

    def test_exact_predicate_each_condition_independent(self):
        original = root()
        self.assertTrue(is_exact_implementation_request(original))
        for changed in (
            dict(original, kind="QUESTION"),
            dict(original, in_reply_to="msg_other"),
            dict(original, recipient="chatgpt"),
            dict(original, recipient="dev_agent"),
            dict(original, intent="ANALYZE"),
            dict(original, scope=dict(original["scope"], effect="READ_ONLY")),
            dict(original, scope=dict(original["scope"], expected_head=None)),
        ):
            self.assertFalse(is_exact_implementation_request(changed))
