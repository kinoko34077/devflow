"""Pure KAEP v0.2 conformance tests; no GitHub writes or agent launches."""
from __future__ import annotations
import copy
import json
from pathlib import Path
import re
import unittest
from tools.kaep_mailbox_codec import (
    InvalidMessage, MARKER, decode_comment, encode_comment, has_kaep_marker, fingerprint,
    read_mailbox, unique_pairs, validate, verify_reply_chain,
    isolate_cross_exchange_replies, read_grant_mailbox, discover_grant_requests,
)

TASK = "kinoko34077/devflow#503"

def envelope(**override):
    data = {
        "schema_version": "kaep.message.v0.2",
        "exchange_id": "ex_test001",
        "message_id": "msg_test001",
        "in_reply_to": None,
        "task_ref": TASK,
        "recipient": "claude-code",
        "kind": "REQUEST",
        "intent": "PING",
        "idempotency_key": "kaep.test.001",
        "scope": {"repository": "kinoko34077/devflow", "expected_head": None, "effect": "READ_ONLY"},
        "payload": {"text": "read-only test request"},
        "evidence_refs": ["https://github.com/kinoko34077/devflow/issues/503"],
    }
    data.update(override)
    return data

class KAEPMailboxContract(unittest.TestCase):
    def reject(self, **kw):
        with self.assertRaises(InvalidMessage):
            encode_comment(envelope(**kw))

    def test_roundtrip(self):
        d = envelope()
        self.assertEqual(decode_comment(encode_comment(d), task_ref=TASK), d)

    def test_native_review_reference_matches_codec_and_schema(self):
        ref = "https://github.com/kinoko34077/devflow/pull/1139#pullrequestreview-6088735605"
        pattern = json.loads((Path(__file__).resolve().parents[1] / "docs/spec/kaep_message_v02.schema.json").read_text(encoding="utf-8"))["properties"]["evidence_refs"]["items"]["pattern"]
        self.assertIsNotNone(re.fullmatch(pattern, ref))
        message = envelope(evidence_refs=[ref])
        self.assertEqual(decode_comment(encode_comment(message), task_ref=TASK), message)

    def test_native_review_reference_rejects_noncanonical_variants(self):
        base = "https://github.com/kinoko34077/devflow/pull/1139"
        invalid = [base + "#pullrequestreview-0", base + "#pullrequestreview-01",
                   base + "#pullrequestreview-1?x=1", base + "?x=1#pullrequestreview-1",
                   base + "#issuecomment-1", base + "/files#pullrequestreview-1",
                   "https://github.com.evil.invalid/kinoko34077/devflow/pull/1139#pullrequestreview-1",
                   "https://github.com/other/devflow/pull/1139#pullrequestreview-1"]
        pattern = json.loads((Path(__file__).resolve().parents[1] / "docs/spec/kaep_message_v02.schema.json").read_text(encoding="utf-8"))["properties"]["evidence_refs"]["items"]["pattern"]
        for ref in invalid:
            with self.subTest(ref=ref):
                self.assertIsNone(re.fullmatch(pattern, ref))
                with self.assertRaisesRegex(InvalidMessage, "INVALID_REF"):
                    validate(envelope(evidence_refs=[ref]))

    def test_unicode(self):
        d = envelope(payload={"text": "日本語の疎通だけ"})
        self.assertEqual(decode_comment(encode_comment(d))["payload"], d["payload"])

    def test_field_whitelist(self):
        self.reject(sender="Claude Code")
        d = envelope()
        del d["kind"]
        with self.assertRaises(InvalidMessage): validate(d)

    def test_bad_id(self):
        self.reject(exchange_id="ex.bad")
        self.reject(message_id="msg+bad")

    def test_task_binding(self):
        with self.assertRaisesRegex(InvalidMessage, "TASK_MISMATCH"):
            decode_comment(encode_comment(envelope()), task_ref="kinoko34077/devflow#504")
        self.reject(scope={"repository": "kinoko34077/other", "expected_head": None, "effect": "READ_ONLY"})

    def test_repository_and_task_types_fail_closed(self):
        self.reject(task_ref=None)
        self.reject(scope={"repository": None, "expected_head": None, "effect": "READ_ONLY"})

    def test_head_guard(self):
        self.reject(scope={"repository": "kinoko34077/devflow", "expected_head": "abcd", "effect": "READ_ONLY"})
        self.assertEqual(validate(envelope(scope={"repository": "kinoko34077/devflow", "expected_head": "a"*40, "effect": "WRITE_INTENT"}))["scope"]["effect"], "WRITE_INTENT")

    def test_no_readonly_implement(self):
        self.reject(intent="IMPLEMENT")
        self.reject(intent="REVISE")

    def test_reply_requires_parent(self):
        self.reject(kind="ACK")
        self.reject(kind="RESULT")
        self.reject(kind="ACK", in_reply_to="msg_test001")

    def test_known_parent(self):
        a = envelope()
        b = envelope(message_id="msg_ack002", idempotency_key="kaep.test.002", kind="ACK", recipient="chatgpt", in_reply_to="msg_test001")
        verify_reply_chain([a,b])

    def test_unknown_parent(self):
        b = envelope(message_id="msg_ack002", idempotency_key="kaep.test.002", kind="ACK", in_reply_to="msg_unknown")
        with self.assertRaisesRegex(InvalidMessage, "UNKNOWN_PARENT"): verify_reply_chain([b])

    def test_cross_exchange_parent(self):
        a = envelope()
        b = envelope(exchange_id="ex_wrong001", message_id="msg_ack002", idempotency_key="kaep.test.002", kind="ACK", in_reply_to="msg_test001")
        with self.assertRaisesRegex(InvalidMessage, "CROSS_EXCHANGE_REPLY"): verify_reply_chain([a,b])

    def test_cross_exchange_isolated_without_weakening_strict_validator(self):
        root = envelope()
        corrupt = envelope(
            exchange_id="ex_bad003", message_id="msg_bad003",
            in_reply_to="msg_test001", idempotency_key="kaep.bad.003",
        )
        descendant = envelope(
            exchange_id="ex_bad003", message_id="msg_bad_ack004",
            kind="ACK", in_reply_to="msg_bad003",
            idempotency_key="kaep.bad.004",
        )
        good = envelope(
            exchange_id="ex_good005", message_id="msg_good005",
            idempotency_key="kaep.good.005",
        )
        good_ack = envelope(
            exchange_id="ex_good005", message_id="msg_good_ack006",
            in_reply_to="msg_good005", kind="ACK",
            idempotency_key="kaep.good.006",
        )
        history = [root, corrupt, descendant, good, good_ack]
        with self.assertRaisesRegex(InvalidMessage, "CROSS_EXCHANGE_REPLY"):
            verify_reply_chain(history)
        valid, quarantined = isolate_cross_exchange_replies(history)
        self.assertEqual(quarantined, ["ex_bad003"])
        self.assertEqual(
            [m["message_id"] for m in valid],
            ["msg_test001", "msg_good005", "msg_good_ack006"],
        )
        verify_reply_chain(valid)

    def test_isolation_still_rejects_unknown_parent(self):
        root = envelope()
        orphan = envelope(
            exchange_id="ex_bad003", message_id="msg_orphan003",
            in_reply_to="msg_missing", idempotency_key="kaep.bad.003",
        )
        with self.assertRaisesRegex(InvalidMessage, "UNKNOWN_PARENT"):
            isolate_cross_exchange_replies([root, orphan])

    def test_unique_embedded_block_is_read_and_sender_stays_canonical(self):
        body = encode_comment(envelope())
        self.assertEqual(decode_comment("説明文\n" + body + "\n後続の説明", task_ref=TASK), envelope())
        self.assertEqual(decode_comment(body + "\n後続"), envelope())
        self.assertEqual(decode_comment("説明文\n" + body), envelope())
        self.assertEqual(encode_comment(decode_comment("説明文\n" + body + "\n後続")), body)
        # A literal marker inside an untrusted payload is not another envelope.
        literal = envelope(payload={"text": "The marker is " + MARKER})
        self.assertEqual(decode_comment(encode_comment(literal), task_ref=TASK), literal)
        self.assertTrue(has_kaep_marker("説明\n" + body))
        self.assertFalse(has_kaep_marker("説明: " + MARKER))
        self.assertFalse(has_kaep_marker("````text\n```json\n" + body + "\n````"))
        self.assertTrue(has_kaep_marker("説明文\n" + body))
        self.assertTrue(has_kaep_marker(MARKER + " malformed"))
        with self.assertRaisesRegex(InvalidMessage, "INVALID_WRAPPER"):
            read_mailbox([{"id": 13, "body": MARKER + " malformed"}],
                         task_ref=TASK)
        self.assertEqual(read_mailbox([{"id": 12, "body": "説明: " + body}], task_ref=TASK), [])

    def test_embedded_ambiguous_and_quoted_samples_fail_closed(self):
        body = encode_comment(envelope())
        bad = [
            body + "\n" + body,
            "前置き\n" + body + "\n" + MARKER,
            "```text\n" + body + "\n```",
            "````text\n```json\n" + body + "\n````",
            "~~~~text\n~~~json\n" + body + "\n~~~~",
            body.replace(MARKER + "\n", MARKER + " extra\n"),
            body.replace('"kind": "REQUEST"', '"kind": "REQUEST", "kind": "ACK"'),
            body + " extra on closing fence",
        ]
        for sample in bad:
            with self.subTest(sample=sample[:60]), self.assertRaises(InvalidMessage):
                decode_comment(sample)
        # A genuinely closed outer prose example before a real marker is fine.
        closed_sample = "````text\n```json\n````\n"
        self.assertEqual(decode_comment(closed_sample + body), envelope())
        # Fenced examples must not poison or silently become a trusted mailbox.
        samples = [
            {"id": 1, "body": "````text\n```json\n" + body + "\n````"},
            {"id": 2, "body": body},
        ]
        self.assertEqual([cid for cid, _ in read_mailbox(samples, task_ref=TASK)], [2])
        # Ordinary trailing prose containing the phrase is not a spoofed footer.
        self.assertEqual(decode_comment(body + "\nThis was _Generated by a template."), envelope())

    def test_duplicate_json_keys(self):
        body = encode_comment(envelope())
        body = body.replace('"kind": "REQUEST",', '"kind": "REQUEST",\n  "kind": "ACK",')
        with self.assertRaisesRegex(InvalidMessage, "DUPLICATE_JSON_KEY"): decode_comment(body)

    def test_duplicate_json_keys_can_keep_caller_specific_reason(self):
        with self.assertRaisesRegex(InvalidMessage, "DUPLICATE_MANIFEST_FIELD"):
            unique_pairs([("schema", "one"), ("schema", "two")],
                         duplicate_code="DUPLICATE_MANIFEST_FIELD")

    def test_utf8_size_and_text_length(self):
        self.reject(payload={"text": "a" * 4001})
        self.reject(payload={"text": "あ" * 4000})

    def test_control_character(self):
        self.reject(payload={"text": "secret\x00bad"})

    def test_evidence_url_whitelist(self):
        self.reject(evidence_refs=["https://example.com/secret"])
        self.reject(evidence_refs=["https://github.com/kinoko34077/devflow/issues/503"]*2)

    def test_canonical_owner_commit_evidence_is_accepted(self):
        """Actual B5 #503 2026-10-17 source failures used these URL shapes."""
        urls = (
            "https://github.com/kinoko34077/Structured-Cell-Automaton/commit/"
            "bc612f045148f654f4d480402aac9da9d90017e8",
            "https://github.com/kinoko34077/2bit-cell-automaton/commit/"
            "15eada373c1070be98b32ded7d3e66ab67368c40",
            "https://github.com/kinoko34077/memory-palace-explorer/commit/"
            "3e8e81c1311e90f73281bb4915a2e0417d624765",
            "https://github.com/kinoko34077/bmp2png-pdf/commit/"
            "7d3805407320e7fe5cd035d9056b2e8b13ec40d0",
        )
        for ref in urls:
            with self.subTest(ref=ref):
                d = envelope(evidence_refs=[
                    "https://github.com/kinoko34077/devflow/pull/10", ref])
                self.assertEqual(decode_comment(encode_comment(d)), d)

    def test_commit_evidence_scope_remains_exact_and_fails_closed(self):
        base = "https://github.com/kinoko34077/devflow/commit/"
        good = "a" * 40
        invalid = [
            base + "a" * 39,
            base + "A" * 40,
            base + good + "/",
            base + good + "?diff=1",
            base + good + "#ref",
            base + good + ".patch",
            base + "g" * 40,
            "https://github.com/not-the-owner/devflow/commit/" + good,
            "https://github.com.evil.invalid/kinoko34077/devflow/commit/" + good,
            "https://github.com/kinoko34077/devflow/commits/" + good,
            "https://github.com/kinoko34077/devflow/compare/" + good,
            "https://github.com/kinoko34077/devflow/blob/" + good,
        ]
        for ref in invalid:
            with self.subTest(ref=ref), self.assertRaisesRegex(
                    InvalidMessage, "INVALID_REF"):
                validate(envelope(evidence_refs=[ref]))
        # Duplication continues to be forbidden, including valid commit references.
        with self.assertRaisesRegex(InvalidMessage, "DUPLICATE_REFS"):
            validate(envelope(evidence_refs=[base + good, base + good]))

    def test_idempotency_replay(self):
        d = envelope()
        comments = [{"id":10, "body":encode_comment(d)},{"id":11, "body":encode_comment(d)}]
        self.assertEqual(len(read_mailbox(comments, task_ref=TASK)),1)

    def test_idempotency_conflict(self):
        a = envelope()
        b = envelope(message_id="msg_other002")
        with self.assertRaisesRegex(InvalidMessage, "IDEMPOTENCY_CONFLICT"):
            read_mailbox([{"id":10,"body":encode_comment(a)},{"id":11,"body":encode_comment(b)}], task_ref=TASK)

    def test_message_id_collision(self):
        a = envelope()
        b = envelope(idempotency_key="kaep.test.002", payload={"text":"different"})
        with self.assertRaisesRegex(InvalidMessage, "MESSAGE_ID_COLLISION"):
            read_mailbox([{"id":10,"body":encode_comment(a)},{"id":11,"body":encode_comment(b)}], task_ref=TASK)

    def test_cursor_and_recipient(self):
        d = envelope()
        comments=[{"id":20,"body":"normal issue discussion"},{"id":21,"body":encode_comment(d)}]
        self.assertEqual(len(read_mailbox(comments,task_ref=TASK,after_id=20,recipient="claude-code")),1)
        self.assertEqual(read_mailbox(comments,task_ref=TASK,after_id=21),[])
        self.assertEqual(read_mailbox(comments,task_ref=TASK,recipient="chatgpt"),[])

    def test_invalid_comment_id(self):
        with self.assertRaises(InvalidMessage):
            read_mailbox([{"id":True,"body":encode_comment(envelope())}],task_ref=TASK)

    def test_fingerprint_stable(self):
        d=envelope()
        reversed_keys={k:d[k] for k in reversed(list(d))}
        self.assertEqual(fingerprint(d),fingerprint(reversed_keys))

class KAEPOwnerGrantDiscoveryContract(unittest.TestCase):
    GRANT = "2026-12-30T01:24:36Z"
    BEFORE = "2026-12-09T23:19:13Z"

    def request(self, suffix, **kw):
        data = envelope(
            exchange_id="ex_grant_" + suffix,
            message_id="msg_grant_" + suffix,
            idempotency_key="kaep.grant." + suffix,
            intent="ANALYZE",
            scope={"repository": "kinoko34077/devflow", "expected_head": "a" * 40, "effect": "READ_ONLY"},
        )
        data.update(kw)
        return data

    def row(self, cid, data, *, created=None, updated=None, owner=True, raw=False):
        stamp = created or self.GRANT
        body = (MARKER + "\n" + chr(96) * 3 + "json\n" + json.dumps(data) + "\n" + chr(96) * 3
                if raw else encode_comment(data))
        return {"id": cid, "body": body, "issue_url": "https://api.github.com/repos/kinoko34077/devflow/issues/503",
                "created_at": stamp, "updated_at": updated or stamp,
                "user": {"id": 79015263 if owner else 1, "login": "kinoko34077" if owner else "other"},
                "author_association": "OWNER" if owner else "NONE"}

    def foreign(self):
        data = self.request("old")
        data["scope"]["repository"] = "kinoko34077/audio-time-frequency-lab"
        return data

    def authority(self, rows):
        return read_grant_mailbox(rows, task_ref=TASK, not_before=self.GRANT,
                                  owner_id=79015263, owner_login="kinoko34077")

    def discovery(self, rows):
        return discover_grant_requests(rows, task_ref=TASK, not_before=self.GRANT,
                                       owner_id=79015263, owner_login="kinoko34077",
                                       recipient="claude-code", intents=("ANALYZE", "REPORT"))

    def test_old_foreign_root_isolated_without_repairing_or_admitting_it(self):
        original = self.row(1, self.foreign(), created=self.BEFORE, raw=True)
        current = self.request("new")
        rows = [original, self.row(2, current)]
        with self.assertRaisesRegex(InvalidMessage, "REPOSITORY_TASK_MISMATCH"):
            read_mailbox(rows, task_ref=TASK)
        accepted, quarantined = self.authority(rows)
        self.assertEqual(accepted, [(2, current)])
        self.assertEqual(quarantined, [1])
        with self.assertRaisesRegex(InvalidMessage, "REPOSITORY_TASK_MISMATCH"):
            decode_comment(original["body"], task_ref=TASK)

    def test_only_immutable_pregrant_owner_root_is_eligible_for_quarantine(self):
        for kwargs in ({"created": self.GRANT}, {"created": self.BEFORE, "updated": self.GRANT},
                       {"created": self.BEFORE, "owner": False}):
            with self.subTest(kwargs=kwargs), self.assertRaises(InvalidMessage):
                self.authority([self.row(1, self.foreign(), raw=True, **kwargs)])
        malformed = self.foreign()
        malformed["payload"] = {"text": ""}
        with self.assertRaisesRegex(InvalidMessage, "INVALID_TEXT"):
            self.authority([self.row(1, malformed, created=self.BEFORE, raw=True)])

    def test_foreign_identity_and_descendant_cannot_be_hidden(self):
        invalid = self.foreign()
        original = self.row(1, invalid, created=self.BEFORE, raw=True)
        for name in ("message_id", "idempotency_key", "exchange_id"):
            current = self.request("new", **{name: invalid[name]})
            with self.subTest(name=name), self.assertRaisesRegex(InvalidMessage, "QUARANTINED_FOREIGN_IDENTITY_CONFLICT"):
                self.authority([original, self.row(2, current)])
        reply = self.request("reply", kind="ANSWER", in_reply_to=invalid["message_id"])
        with self.assertRaisesRegex(InvalidMessage, "QUARANTINED_FOREIGN_IDENTITY_CONFLICT"):
            self.authority([original, self.row(2, reply)])

    def test_discovery_inclusive_current_owner_only_and_edited_old_is_partial(self):
        current = self.request("new")
        old = self.row(1, self.request("old"), created=self.BEFORE)
        edited_old = self.row(2, self.request("edited"), created=self.BEFORE, updated=self.GRANT)
        current_row = self.row(3, current)
        wrong_actor = self.row(4, self.request("wrong"), owner=False)
        edited_current = self.row(5, self.request("editnew"), updated="2026-12-30T01:24:37Z")
        foreign = self.row(6, self.foreign(), raw=True)
        result, partial = self.discovery([old, edited_old, current_row, wrong_actor, edited_current, foreign])
        self.assertEqual(result, [(3, current)])
        self.assertTrue(partial)
        self.assertEqual(self.discovery([old]), ([], False))

    def test_discovery_is_locator_not_reply_or_collision_authority(self):
        request = self.request("new")
        reply = self.request("reply", kind="ANSWER", in_reply_to=request["message_id"], exchange_id=request["exchange_id"])
        rows = [self.row(1, request), self.row(2, reply)]
        self.assertEqual(self.discovery(rows), ([(1, request)], False))
        accepted, quarantined = self.authority(rows)
        self.assertEqual(len(accepted), 2)
        self.assertEqual(quarantined, [])
        conflict = self.request("other", idempotency_key=request["idempotency_key"])
        with self.assertRaises(InvalidMessage):
            self.authority(rows + [self.row(3, conflict)])


if __name__ == "__main__":
    unittest.main()
