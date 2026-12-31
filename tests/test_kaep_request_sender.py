"""KAEP request composer tests. Network POST never used; send behavior mocked."""
from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from tools.kaep_mailbox_codec import encode_comment, fingerprint, InvalidMessage, read_mailbox
from tools.kaep_request_sender import make_request, send_request, main

REPO = "kinoko34077/devflow"
KEY = "kaep.request.sample0001"
TASK = REPO + "#503"
HEAD = "a" * 40
OTHER_HEAD = "b" * 40


def pages(*groups):
    return json.dumps(list(groups), ensure_ascii=False)


def comment(cid, msg, actor="kinoko34077"):
    return {"id": cid, "body": encode_comment(msg), "user": {"login": actor, "id": 79015263 if actor == "kinoko34077" else 999999999}}


def prepare(text=None, **kw):
    return make_request(
        pages([]) if text is None else text, repository=REPO, issue=503,
        recipient="claude-code", intent="ANALYZE", request_key=KEY,
        request_text="safe analysis only", expect_existing_actor="kinoko34077", **kw,
    )


class RequestSenderTests(unittest.TestCase):
    def _send_native_row(self, intent="ANALYZE", changes=None, actor="kinoko34077"):
        args = dict(repository=REPO, issue=503, recipient="claude-code",
                    intent=intent, request_key=KEY, request_text="safe analysis only",
                    expect_existing_actor=actor)
        message, _ = make_request(pages([]), **args)
        row = comment(99, message, actor=actor)
        row.update(html_url=f"https://github.com/{REPO}/issues/503#issuecomment-99",
                   issue_url=f"https://api.github.com/repos/{REPO}/issues/503",
                   created_at="2026-12-30T16:00:00Z",
                   updated_at="2026-12-30T16:00:00Z")
        row.update(changes or {})
        with patch("tools.kaep_request_sender.fetch_gh_pages",
                   side_effect=[pages([]), pages([row])]) as fetch:
            with patch("tools.kaep_request_sender.post_comment",
                       return_value=99) as post:
                result = send_request(**args, do_send=True)
        self.assertEqual(fetch.call_count, 2)
        post.assert_called_once_with(repository=REPO, issue=503, body=encode_comment(message))
        self.assertEqual(result["status"], "SENT_AND_READ_BACK")
        self.assertFalse(result["agent_woken"])
        self.assertFalse(result["worker_identity_verified"])
        return result, row

    def test_actual_new_request_preflight_reuses_same_mailbox_before_post(self):
        args = dict(repository=REPO, issue=503, recipient="claude-code",
                    intent="ANALYZE", request_key=KEY, request_text="safe analysis only",
                    expect_existing_actor="kinoko34077")
        source = pages([])
        message, _ = make_request(source, **args)
        row = comment(99, message)
        row.update(html_url=f"https://github.com/{REPO}/issues/503#issuecomment-99",
                   issue_url=f"https://api.github.com/repos/{REPO}/issues/503",
                   created_at="2026-12-30T16:00:00Z", updated_at="2026-12-30T16:00:00Z")
        seen = []
        with patch("tools.kaep_request_sender.fetch_gh_pages",
                   side_effect=[source, pages([row])]) as fetch, patch(
                       "tools.kaep_request_sender.post_comment", return_value=99) as post:
            def preflight(current):
                self.assertIs(current, source)
                self.assertEqual(fetch.call_count, 1)
                post.assert_not_called()
                seen.append(current)
                return True
            result = send_request(**args, do_send=True, source_preflight=preflight)
        self.assertEqual(result["status"], "SENT_AND_READ_BACK")
        self.assertEqual(len(seen), 1)
        self.assertEqual(fetch.call_count, 2)
        post.assert_called_once()

    def test_source_preflight_rejection_unknown_no_effect(self):
        args = dict(repository=REPO, issue=503, recipient="claude-code",
                    intent="ANALYZE", request_key=KEY, request_text="safe analysis only",
                    expect_existing_actor="kinoko34077")
        def unknown(_source):
            raise OSError("private unrecoverable")
        for callback, code in ((lambda _:False,"SOURCE_PREFLIGHT_REJECTED"),
                               (unknown,"SOURCE_PREFLIGHT_UNVERIFIED"),
                               (lambda _:1,"SOURCE_PREFLIGHT_REJECTED")):
            with self.subTest(code=code), patch(
                "tools.kaep_request_sender.fetch_gh_pages", return_value=pages([])) as fetch, patch(
                "tools.kaep_request_sender.post_comment") as post:
                with self.assertRaisesRegex(InvalidMessage, code):
                    send_request(**args, do_send=True, source_preflight=callback)
                self.assertEqual(fetch.call_count, 1)
                post.assert_not_called()

    def test_source_preflight_not_used_for_preview_or_existing_source(self):
        args = dict(repository=REPO, issue=503, recipient="claude-code",
                    intent="ANALYZE", request_key=KEY, request_text="safe analysis only",
                    expect_existing_actor="kinoko34077")
        source=pages([])
        message, _ = make_request(source, **args)
        def forbidden(_source):
            self.fail("preflight called outside new external effect")
        with patch("tools.kaep_request_sender.post_comment") as post:
            self.assertEqual(send_request(**args, offline_pages=source, source_preflight=forbidden)["status"],"PREPARED")
            with patch("tools.kaep_request_sender.fetch_gh_pages", return_value=pages([comment(99,message)])) as fetch:
                self.assertEqual(send_request(**args, do_send=True, source_preflight=forbidden)["status"],"ALREADY_SENT")
                self.assertEqual(fetch.call_count,1)
            post.assert_not_called()

    def test_new_owner_readonly_request_returns_exact_native_receipt(self):
        for intent in ("ANALYZE", "REPORT"):
            with self.subTest(intent=intent):
                result, row = self._send_native_row(intent=intent)
                self.assertEqual(result["source_revision_receipt"], {
                    "comment_id": 99, "comment_url": row["html_url"],
                    "issue_url": row["issue_url"], "actor_id": 79015263,
                    "created_at": row["created_at"], "updated_at": row["updated_at"],
                    "body_sha256": hashlib.sha256(row["body"].encode()).hexdigest(),
                })

    def test_revision_unknown_does_not_repeat_successful_post(self):
        for changes in (
            {"updated_at": "2026-12-30T16:00:01Z"},
            {"html_url": "https://github.com/other/repo/issues/503#issuecomment-99"},
            {"issue_url": f"https://api.github.com/repos/{REPO}/issues/504"},
            {"created_at": None, "updated_at": None},
            {"created_at": "not-date", "updated_at": "not-date"},
            {"created_at": "2026-12-30T16:00:00.1Z", "updated_at": "2026-12-30T16:00:00.1Z"},
        ):
            with self.subTest(changes=changes):
                result, _ = self._send_native_row(changes=changes)
                self.assertIsNone(result["source_revision_receipt"])
        result, _ = self._send_native_row(actor="other-user")
        self.assertIsNone(result["source_revision_receipt"])

    def test_nonconsultation_request_preserves_transport_only_output(self):
        for intent in ("PING", "TEST"):
            with self.subTest(intent=intent):
                result, _ = self._send_native_row(intent=intent)
                self.assertNotIn("source_revision_receipt", result)

    def test_preflight_preserves_existing_correlated_native_review_answer(self):
        original, _ = make_request(
            pages([]), repository=REPO, issue=503, recipient="claude-code",
            intent="ANALYZE", request_key="kaep.request.old-review",
            request_text="review old head", expect_existing_actor="kinoko34077",
            expected_head=HEAD,
        )
        answer = dict(original)
        answer.update(message_id="msg_review_answer", in_reply_to=original["message_id"],
                      recipient="chatgpt", kind="ANSWER", idempotency_key="kaep.answer.old-review",
                      evidence_refs=["https://github.com/kinoko34077/devflow/pull/1139#pullrequestreview-6088735605"])
        raw = "<!-- kaep:message:v0.2 -->\n```json\n" + json.dumps(answer) + "\n```"
        source = pages([comment(11, original),
                        {"id": 12, "body": raw, "user": {"login": "kinoko34077", "id": 79015263}}])
        request, existing = prepare(source, expected_head=OTHER_HEAD)
        self.assertIsNone(existing)
        self.assertEqual(request["scope"]["expected_head"], OTHER_HEAD)

    def test_sender_preflight_decodes_each_issue_mailbox_once(self):
        with patch("tools.kaep_mailbox_support.read_mailbox",
                   wraps=read_mailbox) as read:
            request, existing = prepare()
        self.assertIsNone(existing)
        self.assertIsNone(request["in_reply_to"])
        self.assertEqual(read.call_count, 1)

    def test_unrelated_cross_exchange_does_not_block_new_root(self):
        original, _ = make_request(
            pages([]), repository=REPO, issue=503, recipient="claude-code",
            intent="ANALYZE", request_key="kaep.request.other0001",
            request_text="safe analysis only", expect_existing_actor="kinoko34077",
        )
        broken = dict(original)
        broken["exchange_id"] = "ex_broken003"
        broken["message_id"] = "msg_broken003"
        broken["idempotency_key"] = "kaep.broken.003"
        broken["in_reply_to"] = original["message_id"]
        new, existing = prepare(
            pages([comment(11, original), comment(12, broken)]),
            expected_head=HEAD,
        )
        self.assertIsNone(existing)
        self.assertIsNone(new["in_reply_to"])

    def test_quarantined_request_identity_cannot_be_reused(self):
        other, _ = make_request(
            pages([]), repository=REPO, issue=503, recipient="claude-code",
            intent="ANALYZE", request_key="kaep.request.other0001",
            request_text="safe analysis only", expect_existing_actor="kinoko34077",
        )
        outgoing, _ = prepare()
        for mode in ("message_id", "idempotency_key"):
            with self.subTest(mode=mode):
                invalid = dict(outgoing)
                invalid["exchange_id"] = "ex_wrong003"
                invalid["in_reply_to"] = other["message_id"]
                if mode == "message_id":
                    invalid["idempotency_key"] = "kaep.wrong.003"
                else:
                    invalid["message_id"] = "msg_wrong003"
                source = pages([comment(11, other), comment(12, invalid)])
                with self.assertRaisesRegex(InvalidMessage, "REQUEST_KEY_COLLISION"):
                    prepare(source)

    def test_valid_request_shape(self):
        message, existing = prepare()
        self.assertIsNone(existing)
        self.assertEqual(message["kind"], "REQUEST")
        self.assertIsNone(message["in_reply_to"])
        self.assertEqual(message["scope"]["effect"], "READ_ONLY")
        self.assertEqual(message["task_ref"], TASK)
        self.assertIsNone(message["scope"]["expected_head"])

    def test_exact_head_is_preserved_in_request(self):
        message, existing = prepare(expected_head=HEAD)
        self.assertIsNone(existing)
        self.assertEqual(message["scope"]["expected_head"], HEAD)
        self.assertEqual(message["scope"]["effect"], "READ_ONLY")
        self.assertEqual(message["task_ref"], TASK)

    def test_expected_head_is_strictly_validated(self):
        invalid = ["", "a" * 39, "a" * 41, "A" * 40,
                   "g" * 40, "a" * 39 + " ", True, 123]
        for head in invalid:
            with self.subTest(head=head):
                with self.assertRaisesRegex(InvalidMessage, "INVALID_EXPECTED_HEAD"):
                    prepare(expected_head=head)

    def test_same_head_request_reuses_existing_message(self):
        original, _ = prepare(expected_head=HEAD)
        duplicate, existing = prepare(
            pages([comment(11, original)]), expected_head=HEAD)
        self.assertEqual(original, duplicate)
        self.assertEqual(existing, 11)

    def test_changed_head_cannot_reuse_request_identity(self):
        original, _ = prepare(expected_head=HEAD)
        with self.assertRaisesRegex(InvalidMessage, "REQUEST_KEY_COLLISION"):
            prepare(pages([comment(11, original)]), expected_head=OTHER_HEAD)
        with self.assertRaisesRegex(InvalidMessage, "REQUEST_KEY_COLLISION"):
            prepare(pages([comment(11, original)]), expected_head=None)

    def test_head_is_in_dry_run_output_and_post_readback(self):
        with patch("tools.kaep_request_sender.post_comment") as post:
            prepared = send_request(
                repository=REPO, issue=503, recipient="claude-code",
                intent="ANALYZE", request_key=KEY, request_text="review",
                expect_existing_actor="kinoko34077",
                expected_head=HEAD, offline_pages=pages([]))
        self.assertEqual(prepared["expected_head"], HEAD)
        self.assertNotIn("source_revision_receipt", prepared)
        post.assert_not_called()
        message, _ = prepare(expected_head=HEAD)
        with patch("tools.kaep_request_sender.fetch_gh_pages",
                   side_effect=[pages([]), pages([comment(99, message)])]):
            with patch("tools.kaep_request_sender.post_comment",
                       return_value=99):
                result = send_request(
                    repository=REPO, issue=503, recipient="claude-code",
                    intent="ANALYZE", request_key=KEY, request_text="safe analysis only",
                    expect_existing_actor="kinoko34077", expected_head=HEAD,
                    do_send=True)
        self.assertEqual(result["status"], "SENT_AND_READ_BACK")
        self.assertEqual(result["expected_head"], HEAD)

    def test_cli_exact_head_offline_and_malformed_rejection(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "pages.json"
            t = Path(td) / "text.txt"
            p.write_text(pages([]), encoding="utf-8")
            t.write_text("read-only audit", encoding="utf-8")
            args = [
                "--repository", REPO, "--issue", "503",
                "--recipient", "claude-code", "--intent", "ANALYZE",
                "--request-key", KEY, "--text-file", str(t),
                "--expect-existing-actor", "kinoko34077",
                "--offline-pages", str(p),
            ]
            with patch("builtins.print") as out:
                code = main(args + ["--expected-head", HEAD])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out.call_args.args[0])["expected_head"], HEAD)
            with patch("builtins.print") as out:
                code = main(args + ["--expected-head", "wrong"])
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(out.call_args.args[0])["reason_code"],
                             "INVALID_EXPECTED_HEAD")

    def test_stable_idempotency(self):
        a, _=prepare()
        b, _=prepare()
        self.assertEqual(fingerprint(a), fingerprint(b))
        self.assertEqual(a["message_id"], b["message_id"])

    def test_key_changes_id(self):
        a, _=prepare()
        b, _=make_request(
            pages([]),repository=REPO,issue=503,recipient="claude-code",
            intent="ANALYZE",request_key="kaep.request.sample0002",
            request_text="safe analysis only",expect_existing_actor="kinoko34077"
        )
        self.assertNotEqual(a["message_id"],b["message_id"])

    def test_duplicate_request_is_not_reposted(self):
        a,_=prepare()
        inp=pages([comment(11,a)])
        with patch("tools.kaep_request_sender.post_comment") as post:
            result=send_request(
                repository=REPO,issue=503,recipient="claude-code",intent="ANALYZE",
                request_key=KEY,request_text="safe analysis only",
                expect_existing_actor="kinoko34077",offline_pages=inp
            )
        self.assertEqual(result["status"],"ALREADY_SENT")
        self.assertEqual(result["posted_comment_id"],11)
        self.assertNotIn("source_revision_receipt", result)
        post.assert_not_called()

    def test_key_collision_different_payload_rejected(self):
        a,_=prepare()
        with self.assertRaisesRegex(InvalidMessage,"REQUEST_KEY_COLLISION"):
            make_request(
                pages([comment(11,a)]),repository=REPO,issue=503,recipient="claude-code",
                intent="ANALYZE",request_key=KEY,request_text="changed content",
                expect_existing_actor="kinoko34077"
            )

    def test_existing_wrong_actor_not_trusted(self):
        a,_=prepare()
        with self.assertRaisesRegex(InvalidMessage,"EXISTING_ACTOR_MISMATCH"):
            prepare(pages([comment(11,a,actor="other")]))

    def test_unrelated_comments_ignored(self):
        a,_=prepare()
        b,existing=prepare(pages([{"id":9,"body":"ordinary discussion",
                                   "user":{"login":"kinoko34077", "id":79015263}}]))
        self.assertEqual(a,b)
        self.assertIsNone(existing)

    def test_bad_key_codec_rejects(self):
        with self.assertRaisesRegex(InvalidMessage,"INVALID_IDEMPOTENCY"):
            make_request(
                pages([]),repository=REPO,issue=503,recipient="claude-code",
                intent="PING",request_key="no",request_text="test",
                expect_existing_actor="kinoko34077"
            )

    def test_bad_target_rejected(self):
        with self.assertRaisesRegex(InvalidMessage,"INVALID_TARGET"):
            make_request(
                pages([]),repository="owner/bad",issue=503,recipient="claude-code",
                intent="PING",request_key=KEY,request_text="test",
                expect_existing_actor="kinoko34077"
            )

    def test_bad_intent(self):
        with self.assertRaisesRegex(InvalidMessage,"UNSUPPORTED_REQUEST"):
            make_request(
                pages([]),repository=REPO,issue=503,recipient="claude-code",
                intent="IMPLEMENT",request_key=KEY,request_text="write",
                expect_existing_actor="kinoko34077"
            )

    def test_exact_implementation_preview_reuses_identity_and_never_posts(self):
        args = dict(repository=REPO, issue=503, recipient="codex", intent="IMPLEMENT",
                    request_key=KEY, request_text="Implement exact task", expected_head=HEAD,
                    expect_existing_actor="kinoko34077")
        msg, existing = make_request(pages([]), **args)
        self.assertIsNone(existing)
        self.assertEqual("WRITE_INTENT", msg["scope"]["effect"])
        self.assertEqual(HEAD, msg["scope"]["expected_head"])
        self.assertEqual((msg, 11), make_request(pages([comment(11, msg)]), **args))
        for changes, code in (
            ({"expected_head": OTHER_HEAD}, "REQUEST_KEY_COLLISION"),
            ({"expected_head": None}, "UNSUPPORTED_REQUEST"),
            ({"recipient": "chatgpt"}, "UNSUPPORTED_REQUEST"),
            ({"expect_existing_actor": "other"}, "INVALID_ACTOR"),
        ):
            with self.subTest(changes=changes):
                with self.assertRaisesRegex(InvalidMessage, code):
                    make_request(pages([comment(11, msg)]), **dict(args, **changes))
        wrong = comment(11, msg)
        wrong["user"]["id"] = 999
        with self.assertRaisesRegex(InvalidMessage, "EXISTING_ACTOR_MISMATCH"):
            make_request(pages([wrong]), **args)
        with patch("tools.kaep_request_sender.fetch_gh_pages") as fetch, \
                patch("tools.kaep_request_sender.post_comment") as post:
            preview = send_request(offline_pages=pages([]), **args)
            self.assertEqual("PREPARED", preview["status"])
            self.assertFalse(preview["read_only_request"])
            self.assertTrue(preview["preview_only"])
            self.assertFalse(preview["can_authorize_execution"])
            with self.assertRaisesRegex(InvalidMessage, "IMPLEMENTATION_POST_NOT_ENABLED"):
                send_request(do_send=True, **args)
            fetch.assert_not_called()
            post.assert_not_called()

    def test_empty_text(self):
        with self.assertRaisesRegex(InvalidMessage,"INVALID_REQUEST_TEXT"):
            make_request(
                pages([]),repository=REPO,issue=503,recipient="claude-code",
                intent="PING",request_key=KEY,request_text="",
                expect_existing_actor="kinoko34077"
            )

    def test_text_exceeds_limit(self):
        with self.assertRaises(InvalidMessage):
            make_request(
                pages([]),repository=REPO,issue=503,recipient="claude-code",
                intent="PING",request_key=KEY,request_text="あ"*4000,
                expect_existing_actor="kinoko34077"
            )

    def test_dry_run_has_no_network(self):
        with patch("tools.kaep_request_sender.post_comment") as post:
            result=send_request(
                repository=REPO,issue=503,recipient="claude-code",intent="PING",
                request_key=KEY,request_text="non-secret test",
                expect_existing_actor="kinoko34077",offline_pages=pages([])
            )
        self.assertEqual(result["status"],"PREPARED")
        self.assertFalse(result["agent_woken"])
        post.assert_not_called()

    def test_offline_cannot_send(self):
        with self.assertRaisesRegex(InvalidMessage,"OFFLINE_POST_FORBIDDEN"):
            send_request(
                repository=REPO,issue=503,recipient="claude-code",intent="PING",
                request_key=KEY,request_text="non-secret test",
                expect_existing_actor="kinoko34077",offline_pages=pages([]),
                do_send=True
            )

    def test_successful_post_verified(self):
        original=pages([])
        msg,_=prepare()
        after=pages([comment(99,msg)])
        with patch("tools.kaep_request_sender.fetch_gh_pages",side_effect=[original,after]):
            with patch("tools.kaep_request_sender.post_comment",return_value=99) as post:
                result=send_request(
                    repository=REPO,issue=503,recipient="claude-code",
                    intent="ANALYZE",request_key=KEY,
                    request_text="safe analysis only",
                    expect_existing_actor="kinoko34077",do_send=True
                )
        post.assert_called_once()
        self.assertEqual(result["status"],"SENT_AND_READ_BACK")
        self.assertEqual(result["posted_comment_id"],99)

    def test_request_post_readback_wrong_actor_is_rejected(self):
        src = pages([])
        msg, _ = prepare()
        after = pages([comment(99, msg, actor="unrelated-user")])
        with patch("tools.kaep_request_sender.fetch_gh_pages",
                   side_effect=[src, after]):
            with patch("tools.kaep_request_sender.post_comment",
                       return_value=99):
                with self.assertRaisesRegex(InvalidMessage, "READBACK_ACTOR_MISMATCH"):
                    send_request(
                        repository=REPO, issue=503, recipient="claude-code",
                        intent="ANALYZE", request_key=KEY,
                        request_text="safe analysis only",
                        expect_existing_actor="kinoko34077",
                        do_send=True,
                    )

    def test_post_readback_failure(self):
        with patch("tools.kaep_request_sender.fetch_gh_pages",side_effect=[pages([]),pages([])]):
            with patch("tools.kaep_request_sender.post_comment",return_value=99):
                with self.assertRaisesRegex(InvalidMessage,"READBACK_UNCONFIRMED"):
                    send_request(
                        repository=REPO,issue=503,recipient="claude-code",
                        intent="ANALYZE",request_key=KEY,
                        request_text="safe analysis only",
                        expect_existing_actor="kinoko34077",do_send=True
                    )

    def test_cli_offline_preparation(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/"pages.json"
            t=Path(td)/"text.txt"
            p.write_text(pages([]),encoding="utf-8")
            t.write_text("non-secret task",encoding="utf-8")
            with patch("builtins.print") as out, patch("tools.kaep_request_sender.post_comment") as post:
                code=main([
                    "--repository",REPO,"--issue","503",
                    "--recipient","claude-code","--intent","ANALYZE",
                    "--request-key",KEY,"--text-file",str(t),
                    "--expect-existing-actor","kinoko34077",
                    "--offline-pages",str(p)
                ])
            self.assertEqual(code,0)
            post.assert_not_called()
            self.assertEqual(json.loads(out.call_args.args[0])["status"],"PREPARED")

    def test_cli_offline_write_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/"pages.json"
            t=Path(td)/"text.txt"
            p.write_text(pages([]),encoding="utf-8")
            t.write_text("non-secret task",encoding="utf-8")
            with patch("builtins.print") as out:
                code=main([
                    "--repository",REPO,"--issue","503",
                    "--recipient","claude-code","--intent","ANALYZE",
                    "--request-key",KEY,"--text-file",str(t),
                    "--expect-existing-actor","kinoko34077",
                    "--offline-pages",str(p),"--send"
                ])
            self.assertEqual(code,2)
            self.assertIn("OFFLINE_POST_FORBIDDEN",out.call_args.args[0])


class NewImplementationProducerTests(unittest.TestCase):
    def _fixture(self, *, body, target_url=None, head=HEAD, source_url=None,
                 source_updated_at="2020-01-01T00:00:00Z", cli=False):
        from tools.devflow_mcp_core import GitHubReader
        from execution_coordinator.github_state import GitHubStateStore

        events = []
        target = "https://api.github.com/repos/" + REPO
        state_repo = "kinoko34077/execution-coordinator"
        state_url = "https://api.github.com/repos/" + state_repo + "/issues/3"

        def transport(url, headers):
            events.append("target")
            if url == target + "/issues/503":
                return {"number": 503, "state": "open",
                        "repository_url": target,
                        "html_url": target_url or f"https://github.com/{REPO}/issues/503"}
            if url == target + "/branches/main":
                return {"name": "main", "commit": {"sha": head}}
            raise AssertionError("unexpected GET")

        def read_state(method, url):
            self.assertEqual((method, url), ("GET", state_url))
            events.append("state")
            return {"number": 3, "repository_url": "https://api.github.com/repos/" + state_repo,
                    "html_url": source_url or f"https://github.com/{state_repo}/issues/3",
                    "body": body, "updated_at": source_updated_at}

        def nonce():
            from uuid import UUID
            events.append("nonce")
            return UUID("01234567-89ab-cdef-0123-456789abcdef")

        def mailbox(*args):
            events.append("mailbox")
            return pages([])

        reader = GitHubReader(transport=transport)
        self.events = events
        with patch("tools.devflow_mcp_core.GitHubReader.from_env", return_value=reader), \
             patch.object(GitHubStateStore, "_request", side_effect=read_state), \
             patch("tools.kaep_request_sender.uuid4", side_effect=nonce), \
             patch("tools.kaep_request_sender.fetch_gh_pages", side_effect=mailbox), \
             patch("tools.kaep_request_sender.post_comment") as post:
            try:
                if cli:
                    with tempfile.TemporaryDirectory() as td:
                        text = Path(td) / "request.txt"
                        text.write_text("fixture", encoding="utf-8")
                        with patch("builtins.print") as out:
                            code = main([
                                "--repository", REPO, "--issue", "503", "--recipient", "codex",
                                "--intent", "IMPLEMENT", "--new-implementation",
                                "--expected-head", HEAD, "--expect-existing-actor", "kinoko34077",
                                "--text-file", str(text),
                            ])
                        return code, json.loads(out.call_args.args[0])
                return send_request(
                    repository=REPO, issue=503, recipient="codex", intent="IMPLEMENT",
                    request_text="fixture", expect_existing_actor="kinoko34077",
                    expected_head=HEAD, new_implementation=True,
                )
            finally:
                post.assert_not_called()

    def _body(self, generations):
        from execution_coordinator.model import CoordinatorState
        from execution_coordinator.snapshot import render_issue_body
        return render_issue_body("", CoordinatorState(generations=generations))

    def test_explicit_new_preview_pins_observed_exact_generation_before_nonce(self):
        for generation in (0, 7):
            with self.subTest(generation=generation):
                generations = {TASK + "|reviewer": 20, "owner/other#1|implementer": 9}
                if generation:
                    generations[TASK + "|implementer"] = generation
                result = self._fixture(body=self._body(generations))
                self.assertEqual(self.events, ["target", "target", "state", "nonce", "mailbox"])
                self.assertEqual(result["expected_previous_generation"], generation)
                self.assertEqual(result["request_key"],
                                 f"kaep.impl.g{generation}.0123456789abcdef0123456789abcdef")
                self.assertEqual(result["generation_source"], "PERSISTED_SNAPSHOT")
                self.assertEqual(result["generation_source_updated_at"], "2020-01-01T00:00:00Z")
                self.assertTrue(result["preview_only"])
                self.assertFalse(result["can_authorize_execution"])

    def test_fixed_key_retry_never_reads_or_rebinds_generation(self):
        result = self._fixture(body=self._body({TASK + "|implementer": 7}))
        key = result["request_key"]
        original, _ = make_request(
            pages([]), repository=REPO, issue=503, recipient="codex", intent="IMPLEMENT",
            request_key=key, request_text="fixture", expect_existing_actor="kinoko34077",
            expected_head=HEAD,
        )
        with patch("tools.devflow_mcp_core.load_coordinator_state") as state, \
             patch("tools.kaep_request_sender.uuid4") as nonce, \
             patch("tools.kaep_request_sender.post_comment") as post:
            retry = send_request(
                repository=REPO, issue=503, recipient="codex", intent="IMPLEMENT",
                request_key=key, request_text="fixture", expect_existing_actor="kinoko34077",
                expected_head=HEAD, offline_pages=pages([comment(11, original)]),
            )
        self.assertEqual(retry["message_id"], result["message_id"])
        self.assertEqual(retry["exchange_id"], result["exchange_id"])
        self.assertEqual(retry["expected_previous_generation"], 7)
        self.assertEqual(retry["generation_source"], "FIXED_REQUEST_KEY")
        self.assertEqual(retry["posted_comment_id"], 11)
        state.assert_not_called()
        nonce.assert_not_called()
        post.assert_not_called()

    def test_new_preview_rejects_unknown_or_ambiguous_state_before_nonce(self):
        valid = self._body({TASK + "|implementer": 7})
        for kwargs in (
            {"body": "human only"},
            {"body": self._body({TASK.upper() + "|implementer": 7})},
            {"body": self._body({TASK + "|implementer": 10**18})},
            {"body": valid.replace(": 7", ': "7"')},
            {"body": valid, "source_updated_at": "9999-01-01T00:00:00Z"},
            {"body": valid, "source_url": "https://github.com/owner/other/issues/3"},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaisesRegex(InvalidMessage, "IMPLEMENTATION_GENERATION_UNAVAILABLE"):
                    self._fixture(**kwargs)
                self.assertNotIn("nonce", self.events)
                self.assertNotIn("mailbox", self.events)

    def test_new_preview_rejects_wrong_issue_or_head_before_state_read(self):
        body = self._body({})
        for kwargs, code in (
            ({"target_url": f"https://github.com/{REPO.upper()}/issues/503"},
             "IMPLEMENTATION_ISSUE_NOT_OPEN_OR_MISMATCH"),
            ({"head": OTHER_HEAD}, "IMPLEMENTATION_HEAD_CHANGED"),
        ):
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(InvalidMessage, code):
                self._fixture(body=body, **kwargs)
            self.assertNotIn("state", self.events)
            self.assertNotIn("nonce", self.events)

    def test_new_mode_is_explicit_preview_only(self):
        params = dict(repository=REPO, issue=503, recipient="codex", intent="IMPLEMENT",
                      request_text="fixture", expect_existing_actor="kinoko34077",
                      expected_head=HEAD, new_implementation=True)
        for override in ({"do_send": True}, {"offline_pages": pages([])},
                         {"request_key": "kaep.impl.g1.fixed"}, {"intent": "ANALYZE"},
                         {"expected_head": None}):
            with self.subTest(override=override):
                with patch("tools.kaep_request_sender._new_implementation_key") as read, \
                     patch("tools.kaep_request_sender.post_comment") as post:
                    with self.assertRaises(InvalidMessage):
                        send_request(**dict(params, **override))
                    read.assert_not_called()
                    post.assert_not_called()

    def test_cli_new_implementation_uses_same_generation_read(self):
        code, result = self._fixture(body=self._body({TASK + "|implementer": 3}), cli=True)
        self.assertEqual(code, 0)
        self.assertEqual(result["expected_previous_generation"], 3)
        self.assertEqual(result["generation_source"], "PERSISTED_SNAPSHOT")


class NumericOwnerTrustRegression(unittest.TestCase):
    def test_existing_request_owner_id_rejected_when_missing_malformed_or_mismatched(self):
        request, _ = prepare()
        for identity in ({}, {"id": True}, {"id": 999999999}, {"id": "79015263"}, {"id": 79015263, "login": "spoof"}):
            with self.subTest(identity=identity):
                original = comment(11, request)
                original["user"] = {"login": "kinoko34077", **identity}
                with self.assertRaisesRegex(InvalidMessage, "EXISTING_ACTOR_MISMATCH"):
                    prepare(pages([original]))


if __name__=="__main__":
    unittest.main()

