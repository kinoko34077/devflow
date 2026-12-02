"""B6 RT4 union: old indexed work + live new sources and state changes."""
from __future__ import annotations

import io
import json
from unittest import TestCase, mock

from tools import kaep_live_union_cli as union
from tools.kaep_inbox_reader import InvalidMessage, MARKER
from tools.kaep_mailbox_codec import encode_comment
from tests.test_kaep_live_candidate_cli import (
    REPO, root, index_with, issue_object, source_page,
)


def recent(issue, cid=900, body=MARKER+" marker"):
    return {
        "id": cid, "body": body, "user": {"login": "untrusted-discovery"},
        "issue_url": f"https://api.github.com/repos/{REPO}/issues/{issue}",
    }


class LiveUnionTests(TestCase):
    def run_union(self, snapshot, new_comments, sources, *, recipient="claude-code", states=None):
        seen = []
        states = states or {}
        def fetch_issue(repo, number):
            seen.append(("issue", repo, number))
            return issue_object(number, state=states.get(number, "open"))
        def fetch_comments(repo, number):
            seen.append(("comments", repo, number))
            return sources[(repo, number)]
        with mock.patch.object(union.strict, "build_search_list", wraps=union.strict.build_search_list) as verify:
            report = union.read_union(
                snapshot, recipient=recipient,
                recent_read=lambda repo, since=None: list(new_comments),
                issue_read=fetch_issue, comments_read=fetch_comments)
        return report, seen, verify.call_count

    def test_old_index_plus_new_unindexed_issue_are_strictly_verified_once(self):
        old, new = root(number=1), root(number=2, issue=580)
        snap = index_with((576, 101, old), status="BOUNDED_SEARCH_READ")
        data = {
            (REPO, 576): source_page((101, old, "kinoko34077")),
            (REPO, 580): source_page((920, new, "kinoko34077")),
        }
        output, calls, verified = self.run_union(
            snap, [recent(580, cid=920), recent(576, cid=999)],
            data)
        self.assertEqual(output["status"], "BOUNDED_UNION_READ")
        self.assertEqual(output["indexed_issue_count"], 1)
        self.assertEqual(output["recent_marker_issue_count"], 2)
        self.assertEqual(output["source_issue_count"], 2)
        self.assertEqual(output["new_unindexed_source_issues"], 1)
        self.assertEqual(output["new_in_originals"], 1)
        self.assertEqual(output["live_original_roots"], 2)
        self.assertEqual(verified, 1)
        self.assertEqual(len(calls), 4)
        by_issue = {x["issue_number"]: x for x in output["live_rows"]}
        self.assertEqual(by_issue[576]["source_origin"], "BOTH")
        self.assertEqual(by_issue[580]["source_origin"], "LATEST_COMMENT_SOURCE")
        self.assertEqual(by_issue[580]["index_presence"], "LIVE_ORIGINAL_ONLY")
        self.assertTrue(output["has_unknown_work"])
        self.assertFalse(output["complete_source_universe"])
        self.assertFalse(output["absence_of_work_proven"])
        self.assertFalse(output["recipient_pickup_proven"])
        self.assertFalse(output["can_authorize_execution"])
        self.assertNotIn("private test-only prompt", json.dumps(output))

    def test_scoped_overflow_checks_recent_first_without_retiring_index(self):
        # Older index entries fill the budget; a recent unindexed source
        # must not be lost merely because its Issue number sorts last.
        entries = [(n, 1000+n, root(number=n, issue=n))
                   for n in range(100, 141)]
        snap = index_with(*entries)
        fresh = root(number=500, issue=900)
        calls = []
        def read_issue(repo, number):
            calls.append((repo, number))
            return issue_object(number)
        def read_comments(repo, number):
            if number == 900:
                return source_page((9999, fresh, "kinoko34077"))
            return source_page((1000+number, root(number=number, issue=number),
                                "kinoko34077"))
        out = union.read_union(
            snap, recipient="claude-code", scoped_repository=REPO,
            recent_read=lambda repo, since=None: [recent(900, cid=9999),
                recent(140, cid=1140), recent(900, cid=9998)],
            issue_read=read_issue, comments_read=read_comments,
        )
        self.assertEqual(len(calls), 40)
        self.assertEqual(len(set(calls)), 40)
        self.assertIn((REPO, 900), calls)
        self.assertIn((REPO, 140), calls)
        self.assertEqual(out["status"], "PARTIAL_UNKNOWN")
        self.assertEqual(out["source_candidate_total_count"], 42)
        self.assertEqual(out["source_candidates_not_checked"], 2)
        self.assertEqual(out["source_issue_count"], 40)
        self.assertEqual(out["indexed_issue_count_in_batch"], 39)
        self.assertEqual(out["cached_rows_not_verified_live"], 0)
        self.assertIn(900, [row["issue_number"] for row in out["live_rows"]])
        self.assertIn("UNION_SOURCE_LIMIT_PARTIAL",
                      [w["reason_code"] for w in out["warnings"]])
        self.assertIsNone(out["source_next_offset"])
        self.assertFalse(out["source_batch_snapshot_stable"])
        self.assertTrue(out["has_unknown_work"])
        self.assertFalse(out["complete_source_universe"])
        self.assertFalse(out["can_authorize_execution"])
        self.assertFalse(out["absence_of_work_proven"])

    def test_since_only_bounds_discovery_not_original_root_or_reply(self):
        msg = root(number=314, issue=576)
        reply = dict(msg)
        reply.update({
            "message_id": "msg_union_outside_window_answer",
            "idempotency_key": "union.outside.window.answer.001",
            "in_reply_to": msg["message_id"],
            "recipient": "chatgpt",
            "kind": "ANSWER",
            "payload": {"text": "correlated read-only response"},
        })
        snap = index_with((576, 101, msg), status="BOUNDED_SEARCH_READ")
        calls = []
        since = "2026-11-20T00:00:00Z"

        def read_recent(repo, since=None):
            calls.append(("recent", repo, since))
            return []

        def read_issue(repo, number):
            calls.append(("issue", repo, number))
            return issue_object(number)

        def read_comments(repo, number):
            calls.append(("comments", repo, number))
            return source_page((101, msg, "kinoko34077"), (102, reply, "kinoko34077"))

        result = union.read_union(
            snap, recipient="claude-code", since=since,
            recent_read=read_recent, issue_read=read_issue, comments_read=read_comments)
        self.assertEqual(result["status"], "BOUNDED_UNION_READ")
        self.assertEqual(calls, [("recent", REPO, since), ("issue", REPO, 576),
                                 ("comments", REPO, 576)])
        self.assertEqual(result["recent_marker_issue_count"], 0)
        self.assertEqual(result["live_original_roots"], 1)
        self.assertEqual(result["live_rows"][0]["reply_observation"], "ANSWER_OBSERVED")
        self.assertTrue(result["has_unknown_work"])
        self.assertFalse(result["complete_source_universe"])
        self.assertFalse(result["can_authorize_execution"])

    def test_issue_closed_without_new_comment_is_detected_for_indexed_source(self):
        msg = root(number=4)
        snap = index_with((576, 133, msg), status="BOUNDED_SEARCH_READ")
        snap["rows"][0]["issue_state"] = "open"
        snap["rows"][0]["reply_observation"] = "PENDING_REPLY"
        result, calls, _ = self.run_union(
            snap, [], {(REPO, 576): source_page((133, msg, "kinoko34077"))},
            states={576: "closed"})
        self.assertEqual(result["status"], "BOUNDED_UNION_READ")
        self.assertEqual(result["recent_marker_issue_count"], 0)
        self.assertEqual(result["state_or_reply_changes_from_snapshot"], 1)
        self.assertEqual(result["live_rows"][0]["issue_state"], "closed")
        self.assertTrue(result["live_rows"][0]["changed_from_snapshot"])
        self.assertEqual(calls, [("issue", REPO, 576), ("comments", REPO, 576)])

    def test_live_only_other_recipient_is_not_executable_assignment(self):
        other = root(number=5, issue=590, recipient="codex")
        snap = index_with(status="BOUNDED_SEARCH_READ")
        report, _, _ = self.run_union(
            snap, [recent(590)], {(REPO, 590): source_page((201, other, "kinoko34077"))},
            recipient="chatgpt")
        self.assertEqual(report["status"], "BOUNDED_UNION_READ")
        self.assertEqual(report["live_original_roots"], 0)
        self.assertEqual(report["new_unindexed_source_issues"], 1)
        self.assertEqual(len(report["source_candidates"]), 1)
        candidate = report["source_candidates"][0]
        self.assertEqual(candidate["issue_url"], f"https://github.com/{REPO}/issues/590")
        self.assertEqual(candidate["origin"], "LATEST_COMMENT_SOURCE")
        self.assertEqual(candidate["matching_recipient_roots"], 0)
        self.assertEqual(candidate["source_observation"], "NO_ACCEPTED_RECIPIENT_ROOT_OBSERVED")
        self.assertFalse(candidate["grants_work_authority"])
        self.assertTrue(report["has_unknown_work"])
        self.assertFalse(report["absence_of_work_proven"])

    def test_failed_source_still_has_bounded_unknown_locator_not_assignment(self):
        msg = root(number=15)
        snapshot = index_with((576, 400, msg), status="BOUNDED_SEARCH_READ")
        source = f"https://github.com/{REPO}/issues/576"
        with mock.patch.object(union.strict, "build_search_list", return_value={
            "status": "PARTIAL_UNKNOWN",
            "observed_at": "2026-10-17T00:00:00Z",
            "rows": [],
            "errors": [{"owning_issue": source, "reason_code": "SOURCE_READ_UNAVAILABLE"}],
        }):
            out = union.read_union(snapshot, recipient="claude-code",
                                   recent_read=lambda _repo, since=None: [])
        self.assertEqual(out["status"], "PARTIAL_UNKNOWN")
        item = out["source_candidates"][0]
        self.assertEqual(item["issue_url"], source)
        self.assertEqual(item["matching_recipient_roots"], 0)
        self.assertEqual(item["source_observation"], "SOURCE_VALIDATION_UNKNOWN")
        self.assertFalse(item["grants_work_authority"])
        self.assertFalse(out["can_authorize_execution"])

    def test_explicit_cross_repository_issue_is_checked_with_full_originals(self):
        extra = "kinoko34077/execution-coordinator"
        issue_number = 142
        # Canonical envelope must be generated for the correct repository.
        from tools.kaep_request_sender import make_request
        msg, _ = make_request(
            json.dumps([[]]), repository=extra, issue=issue_number,
            recipient="chatgpt", intent="ANALYZE", expected_head="a" * 40,
            request_key="live.union.extra.repo.142",
            request_text="sensitive-request-contents",
            expect_existing_actor="kinoko34077",
        )
        seen = []
        def recent_for(repo, since=None):
            seen.append(("recent", repo))
            if repo == extra:
                return [{"id": 904, "body": MARKER + " locator",
                         "issue_url": f"https://api.github.com/repos/{extra}/issues/142",
                         "user": {"login": "untrusted-bot"}}]
            return []
        def fetch_issue(repo, number):
            seen.append(("issue", repo, number))
            obj = issue_object(number)
            obj["html_url"] = f"https://github.com/{repo}/issues/{number}"
            return obj
        def fetch_comments(repo, number):
            seen.append(("comments", repo, number))
            return source_page((905, msg, "kinoko34077"))
        out = union.read_union(
            index_with(status="BOUNDED_SEARCH_READ"), recipient="chatgpt",
            additional_repositories=(extra,), recent_read=recent_for,
            issue_read=fetch_issue, comments_read=fetch_comments)
        self.assertEqual(out["status"], "BOUNDED_UNION_READ",
                         out.get("source_errors"))
        self.assertEqual(out["repositories_checked"], [REPO, extra])
        self.assertEqual(out["explicit_additional_repositories"], [extra])
        self.assertEqual(out["live_original_roots"], 1)
        self.assertEqual(out["live_rows"][0]["repository"], extra)
        self.assertEqual(out["source_candidates"][0]["issue_url"],
                         f"https://github.com/{extra}/issues/142")
        self.assertFalse(out["repository_scope_proven_complete"])
        self.assertFalse(out["recipient_pickup_proven"])
        self.assertFalse(out["can_authorize_execution"])
        self.assertNotIn("sensitive-request-contents", json.dumps(out))
        self.assertEqual(seen.count(("issue", extra, 142)), 1)
        self.assertEqual(seen.count(("comments", extra, 142)), 1)

    def test_explicit_scope_wrong_recipient_never_assigns_work(self):
        from tools.kaep_request_sender import make_request
        extra = "kinoko34077/execution-coordinator"
        index = index_with(status="BOUNDED_SEARCH_READ")
        wrong_recipient_root, _ = make_request(
            json.dumps([[]]), repository=extra, issue=142,
            recipient="claude-code", intent="ANALYZE", expected_head="a" * 40,
            request_key="live.union.wrong.recipient.142",
            request_text="private wrong-recipient payload",
            expect_existing_actor="kinoko34077")
        def issue(repo, number):
            obj = issue_object(number)
            obj["html_url"] = f"https://github.com/{repo}/issues/{number}"
            return obj
        out = union.read_union(
            index, recipient="codex", additional_repositories=(extra,),
            recent_read=lambda repo, since=None: ([{
                "id": 900, "body": MARKER + " locator",
                "issue_url": f"https://api.github.com/repos/{extra}/issues/142",
                "user": {"login": "kinoko34077"},
            }] if repo == extra else []),
            issue_read=issue,
            comments_read=lambda repo, number:
                source_page((901, wrong_recipient_root, "kinoko34077")))
        self.assertEqual(out["status"], "BOUNDED_UNION_READ")
        self.assertEqual(out["live_original_roots"], 0)
        self.assertEqual(out["source_candidates"][0]["matching_recipient_roots"], 0)
        self.assertEqual(out["source_candidates"][0]["source_observation"],
                         "NO_ACCEPTED_RECIPIENT_ROOT_OBSERVED")
        self.assertFalse(out["source_candidates"][0]["grants_work_authority"])
        self.assertTrue(out["has_unknown_work"])
        self.assertNotIn("private wrong-recipient payload", json.dumps(out))

    def test_additional_repository_scope_rejects_invalid_and_excess_before_get(self):
        index = index_with(status="BOUNDED_SEARCH_READ")
        def fail_fetch(repo, since=None):
            self.fail("invalid scope must fail before live GitHub access")
        for extra in [
            (REPO,),
            ("other/repository",),
            ("kinoko34077/execution-coordinator", "kinoko34077/execution-coordinator"),
            ("kinoko34077/execution-coordinator", "kinoko34077/testapp",
             "kinoko34077/kotonomani"),
        ]:
            with self.subTest(extra=extra):
                with self.assertRaisesRegex(InvalidMessage, "INVALID_ADDITIONAL_REPOSITORY_SET"):
                    union.read_union(index, recipient="chatgpt",
                        additional_repositories=extra, recent_read=fail_fetch)
        self.assertEqual(index["repositories"], [REPO])

    @staticmethod
    def public_markers(*items, status="BOUNDED_INCREMENTAL_READ"):
        return {
            "schema_version": "kaep.public-marker-incremental.v0.1",
            "status": status,
            "owner": "kinoko34077", "public_only": True,
            "complete_source_universe": False,
            "can_authorize_execution": False,
            "locators": [{
                "repository": repo, "issue_number": issue, "comment_id": cid,
                "locator": f"{repo.split('/', 1)[1]}#{issue}@{cid}",
                "source_url": f"https://github.com/{repo}/issues/{issue}#issuecomment-{cid}",
                "strict_source_validated": False,
                "is_authoritative_assignment": False,
            } for repo, issue, cid in items],
        }

    def test_public_marker_delta_source_gets_strict_original_and_recipient_check(self):
        msg = root(number=22, issue=590)
        snap = index_with(status="BOUNDED_SEARCH_READ")
        markers = self.public_markers((REPO, 590, 912))
        seen = []
        def issue(repo, number):
            seen.append(("issue", repo, number))
            return issue_object(number)
        def comments(repo, number):
            seen.append(("comments", repo, number))
            return source_page((912, msg, "kinoko34077"))
        with mock.patch.object(union.strict, "build_search_list",
                               wraps=union.strict.build_search_list) as verify:
            out = union.read_union(
                snap, recipient="claude-code", public_marker_discovery=markers,
                recent_read=lambda repo, since=None: [],
                issue_read=issue, comments_read=comments)
        self.assertEqual(out["status"], "BOUNDED_UNION_READ")
        self.assertEqual(out["public_marker_issue_count_in_scope"], 1)
        self.assertEqual(out["public_marker_issue_count_out_of_scope"], 0)
        self.assertEqual(out["live_original_roots"], 1)
        self.assertEqual(out["live_rows"][0]["source_origin"],
                         "INCREMENTAL_MARKER_SOURCE")
        self.assertTrue(out["live_rows"][0]["incremental_marker_observed"])
        self.assertEqual(out["source_candidates"][0]["origin"],
                         "INCREMENTAL_MARKER_SOURCE")
        self.assertFalse(out["can_authorize_execution"])
        self.assertFalse(out["recipient_pickup_proven"])
        self.assertEqual(seen, [("issue", REPO, 590), ("comments", REPO, 590)])
        self.assertEqual(verify.call_count, 1)

    def test_public_marker_wrong_recipient_is_only_historical_issue_locator(self):
        msg = root(number=22, issue=590, recipient="codex")
        out = union.read_union(
            index_with(status="BOUNDED_SEARCH_READ"), recipient="chatgpt",
            public_marker_discovery=self.public_markers((REPO, 590, 912)),
            recent_read=lambda repo, since=None: [],
            issue_read=lambda repo, number: issue_object(number),
            comments_read=lambda repo, number:
                source_page((912, msg, "kinoko34077")))
        self.assertEqual(out["status"], "BOUNDED_UNION_READ")
        self.assertEqual(out["live_original_roots"], 0)
        self.assertEqual(out["source_candidates"][0]["matching_recipient_roots"], 0)
        self.assertFalse(out["source_candidates"][0]["grants_work_authority"])

    def test_public_marker_partial_and_out_of_scope_are_reported_unknown(self):
        other = "kinoko34077/execution-coordinator"
        markers = self.public_markers(
            (REPO, 576, 912), (other, 142, 914), status="PARTIAL_UNKNOWN")
        msg = root(number=10)
        out = union.read_union(
            index_with(status="BOUNDED_SEARCH_READ"), recipient="claude-code",
            public_marker_discovery=markers,
            recent_read=lambda repo, since=None: [],
            issue_read=lambda repo, number: issue_object(number),
            comments_read=lambda repo, number:
                source_page((912, msg, "kinoko34077")))
        self.assertEqual(out["status"], "PARTIAL_UNKNOWN")
        self.assertTrue(out["public_marker_source_partial"])
        self.assertEqual(out["public_marker_issue_count_out_of_scope"], 1)
        self.assertEqual(out["live_original_roots"], 1)
        self.assertTrue(out["has_unknown_work"])

    def test_public_marker_duplicate_and_malformed_and_limit_fail_closed_before_get(self):
        normal = self.public_markers((REPO, 590, 912))
        for bad in [
            {**normal, "owner": "outsider"},
            {**normal, "complete_source_universe": True},
            {**normal, "status": "BLOCKED"},
            {**normal, "locators": [
                {**normal["locators"][0], "source_url": "https://evil.example/path"}]},
            {**normal, "locators": [
                {**normal["locators"][0], "is_authoritative_assignment": True}]},
            {**normal, "locators": [normal["locators"][0]] * 5001},
        ]:
            with self.subTest(marker_case=str(bad)[:60]):
                with self.assertRaisesRegex(InvalidMessage, "INVALID_MARKER"):
                    union.read_union(
                        index_with(status="BOUNDED_SEARCH_READ"),
                        recipient="claude-code",
                        public_marker_discovery=bad,
                        recent_read=lambda repo, since=None:
                            self.fail("not allowed to read remote on invalid marker"))

    def test_public_marker_union_cap_blocks_without_silent_source_loss(self):
        markers = self.public_markers(
            *((REPO, issue, 1000 + issue) for issue in range(1, 42)))
        with self.assertRaisesRegex(InvalidMessage, "UNION_SOURCE_LIMIT"):
            union.read_union(
                index_with(status="BOUNDED_SEARCH_READ"), recipient="chatgpt",
                public_marker_discovery=markers,
                recent_read=lambda repo, since=None: [])

    def test_opt_in_41_sources_in_two_strictly_checked_batches(self):
        # No fabricated acceptance for 41+ sources: the default still fails,
        # but explicit slices can verify the original Issue at each position.
        markers = self.public_markers(
            *((REPO, number, number + 1000) for number in range(1, 42))
        )
        msg = root(number=88, issue=41, recipient="chatgpt")
        calls = []

        def get_issue(repo, number):
            calls.append(("issue", number))
            return issue_object(number)

        def get_comments(repo, number):
            calls.append(("comments", number))
            return source_page((1041, msg, "kinoko34077")) if number == 41 \
                else source_page()

        def run(offset):
            return union.read_union(
                index_with(status="BOUNDED_SEARCH_READ"),
                recipient="chatgpt",
                public_marker_discovery=markers,
                recent_read=lambda repo, since=None: [],
                issue_read=get_issue, comments_read=get_comments,
                source_offset=offset,
            )

        first = run(0)
        self.assertEqual(first["status"], "PARTIAL_UNKNOWN")
        self.assertEqual(first["source_candidate_total_count"], 41)
        self.assertEqual(first["source_issue_count"], 40)
        self.assertEqual(first["source_batch_offset"], 0)
        self.assertEqual(first["source_next_offset"], 40)
        self.assertEqual(first["source_candidates_not_checked"], 1)
        self.assertEqual(len(first["source_candidates"]), 40)
        self.assertFalse(first["source_batch_snapshot_stable"])
        self.assertEqual(first["cached_rows_not_verified_live"], 0)
        self.assertEqual(first["live_original_roots"], 0)
        self.assertEqual(len(calls), 80)
        self.assertNotIn(("issue", 41), calls)

        calls.clear()
        second = run(40)
        self.assertEqual(second["status"], "PARTIAL_UNKNOWN")
        self.assertEqual(second["source_candidate_total_count"], 41)
        self.assertEqual(second["source_issue_count"], 1)
        self.assertEqual(second["source_batch_offset"], 40)
        self.assertIsNone(second["source_next_offset"])
        self.assertEqual(second["source_candidates_not_checked"], 40)
        self.assertEqual(second["live_original_roots"], 1)
        self.assertEqual(second["live_rows"][0]["issue_number"], 41)
        self.assertEqual(calls, [("issue", 41), ("comments", 41)])
        self.assertTrue(second["has_unknown_work"])
        self.assertFalse(second["can_authorize_execution"])
        self.assertFalse(second["complete_source_universe"])

    def test_opt_in_source_batch_never_marks_unscanned_indexed_root_missing(self):
        msg = root(number=89, issue=41, recipient="chatgpt")
        snapshot = index_with((41, 1001, msg), status="BOUNDED_SEARCH_READ")
        markers = self.public_markers(
            *((REPO, number, number + 1000) for number in range(1, 42))
        )
        seen = []
        out = union.read_union(
            snapshot, recipient="chatgpt",
            public_marker_discovery=markers, source_offset=0,
            recent_read=lambda repo, since=None: [],
            issue_read=lambda repo, number: (
                seen.append(number) or issue_object(number)
            ),
            comments_read=lambda repo, number: source_page(),
        )
        self.assertEqual(out["source_issue_count"], 40)
        self.assertNotIn(41, seen)
        self.assertEqual(out["cached_rows_not_verified_live"], 0)
        self.assertEqual(out["indexed_issue_count"], 1)
        self.assertEqual(out["indexed_issue_count_in_batch"], 0)
        self.assertTrue(out["has_unknown_work"])

    def test_paged_source_offsets_and_previous_report_fail_closed(self):
        snapshot = index_with(status="BOUNDED_SEARCH_READ")
        for invalid in (-1, True, "40", 1.5):
            with self.subTest(offset=invalid), self.assertRaisesRegex(
                InvalidMessage, "INVALID_SOURCE_OFFSET"
            ):
                union.read_union(
                    snapshot, recipient="chatgpt", source_offset=invalid,
                    recent_read=lambda repo, since=None:
                        self.fail("invalid offset must not read GitHub"),
                )
        with self.assertRaisesRegex(InvalidMessage, "PAGED_PREVIOUS_REPORT_UNSUPPORTED"):
            union.read_union(
                snapshot, recipient="chatgpt", source_offset=0,
                previous_report={}, recent_read=lambda repo, since=None:
                self.fail("cross-page previous report must not read GitHub"),
            )
        with self.assertRaisesRegex(InvalidMessage, "INVALID_SOURCE_OFFSET"):
            union.read_union(
                snapshot, recipient="chatgpt", source_offset=41,
                recent_read=lambda repo, since=None: [],
            )

    def test_cli_explicit_offset_is_forwarded_without_writing(self):
        with (mock.patch.object(union.cached, "fetch_public_json",
                                return_value=index_with(status="BOUNDED_SEARCH_READ")),
              mock.patch.object(union, "read_union", return_value={
                  "status": "PARTIAL_UNKNOWN",
                  "has_unknown_work": True,
                  "can_authorize_execution": False,
              }) as verify,
              mock.patch("sys.stdout", new_callable=io.StringIO) as stream):
            rc = union.main(["--recipient", "chatgpt", "--source-offset", "40"])
        self.assertEqual(rc, 2)
        self.assertEqual(verify.call_args.kwargs["source_offset"], 40)
        self.assertFalse(json.loads(stream.getvalue())["can_authorize_execution"])

    def test_marker_and_cached_source_combines_once_when_issue_only_state_changes(self):
        msg = root(number=44)
        snap = index_with((576, 122, msg), status="BOUNDED_SEARCH_READ")
        snap["rows"][0]["issue_state"] = "open"
        out = union.read_union(
            snap, recipient="claude-code",
            public_marker_discovery=self.public_markers((REPO, 576, 1200)),
            recent_read=lambda repo, since=None: [],
            issue_read=lambda repo, number: issue_object(number, state="closed"),
            comments_read=lambda repo, number:
                source_page((122, msg, "kinoko34077")))
        self.assertEqual(out["source_issue_count"], 1)
        self.assertEqual(out["state_or_reply_changes_from_snapshot"], 1)
        self.assertEqual(out["live_rows"][0]["issue_state"], "closed")
        self.assertTrue(out["live_rows"][0]["incremental_marker_observed"])

    def test_paginated_updated_source_with_no_truncation_and_strict_original(self):
        msg = root(number=50, issue=590)
        # First 100 comments may include duplicates and ordinary text; second page
        # adds an older, otherwise unindexed KAEP source.
        first = [recent(576, cid=1000 + i, body="ordinary")
                 for i in range(100)]
        second = [recent(590, cid=914), recent(576, cid=1000, body="ordinary")]
        def recent_read(repo, since=None):
            return {
                "comments": first + second[:1], "truncated": False,
                "read_pages": 2, "page_limit": 2,
                "page_boundary_overlap_count": 1,
            }
        out = union.read_union(
            index_with(status="BOUNDED_SEARCH_READ"), recipient="claude-code",
            recent_read=recent_read,
            issue_read=lambda repo, number: issue_object(number),
            comments_read=lambda repo, number:
                source_page((914, msg, "kinoko34077")))
        self.assertEqual(out["status"], "PARTIAL_UNKNOWN")  # overlap diagnostic
        self.assertEqual(out["updated_comment_pages_read"][REPO], 2)
        self.assertEqual(out["recent_comments_observed"][REPO], 101)
        self.assertEqual(out["source_issue_count"], 1)
        self.assertEqual(out["live_original_roots"], 1)
        self.assertIn("UPDATED_PAGE_BOUNDARY_OVERLAP",
                      [w["reason_code"] for w in out["warnings"]])
        self.assertFalse(out["can_authorize_execution"])

    def test_paginated_clean_second_page_is_a_bounded_read_not_complete(self):
        msg = root(number=44)
        out = union.read_union(
            index_with(status="BOUNDED_SEARCH_READ"), recipient="claude-code",
            recent_read=lambda repo, since=None: {
                "comments": [recent(576)], "truncated": False,
                "read_pages": 2, "page_limit": 2,
                "page_boundary_overlap_count": 0,
            },
            issue_read=lambda repo, number: issue_object(number),
            comments_read=lambda repo, number:
                source_page((912, msg, "kinoko34077")))
        self.assertEqual(out["status"], "BOUNDED_UNION_READ")
        self.assertEqual(out["updated_comment_pages_read"][REPO], 2)
        self.assertFalse(out["complete_source_universe"])
        self.assertFalse(out["absence_of_work_proven"])

    def test_paginated_cap_remains_partial_not_work_empty(self):
        out = union.read_union(
            index_with(status="BOUNDED_SEARCH_READ"), recipient="codex",
            recent_read=lambda repo, since=None: {
                "comments": [recent(576, cid=i, body="ordinary")
                             for i in range(1, 101)],
                "truncated": True, "read_pages": 2,
                "page_limit": 2, "page_boundary_overlap_count": 0,
            })
        self.assertEqual(out["status"], "PARTIAL_UNKNOWN")
        self.assertEqual(out["warnings"][0]["reason_code"], "RECENT_WINDOW_TRUNCATED")
        self.assertFalse(out["absence_of_work_proven"])


    def test_previous_report_retains_new_source_and_detects_issue_close_without_comments(self):
        msg = root(number=25, issue=590)
        snap = index_with(status="BOUNDED_SEARCH_READ")
        def run(states, prior=None, comments=None):
            return union.read_union(
                snap, recipient="claude-code",
                recent_read=lambda repo, since=None: [recent(590)] if comments else [],
                issue_read=lambda repo, num: issue_object(
                    num, state=states.get(num, "open")),
                comments_read=lambda repo, num: source_page(
                    (901, msg, "kinoko34077")),
                previous_report=prior,
            )
        first = run({}, comments=True)
        self.assertEqual(first["live_original_roots"], 1)
        second = run({590: "closed"}, prior=first)
        self.assertEqual(second["recent_marker_issue_count"], 0)
        self.assertEqual(second["source_issue_count"], 1)
        self.assertEqual(second["live_original_roots"], 1)
        self.assertEqual(second["live_rows"][0]["issue_state"], "closed")
        self.assertEqual(second["live_rows"][0]["source_origin"], "PREVIOUS_REPORT_SOURCE")
        self.assertTrue(second["live_rows"][0]["changed_from_previous_report"])
        self.assertEqual(second["previous_report_state_or_reply_changes"], 1)
        self.assertEqual(second["previous_report_roots_missing_live"], 0)
        self.assertEqual(second["previous_report_source_count"], 1)
        self.assertTrue(second["has_unknown_work"])
        self.assertFalse(second["can_authorize_execution"])


    def test_previous_report_reply_transition_without_new_marker_comment(self):
        msg = root(number=28, issue=590)
        snap = index_with(status="BOUNDED_SEARCH_READ")
        original = union.read_union(
            snap, recipient="claude-code",
            recent_read=lambda repo, since=None: [recent(590)],
            issue_read=lambda repo, num: issue_object(num),
            comments_read=lambda repo, num: source_page(
                (901, msg, "kinoko34077")),
        )
        self.assertEqual(original["live_rows"][0]["reply_observation"], "PENDING_REPLY")
        initial_row = dict(original["live_rows"][0])
        new_row = {
            "repository": initial_row["repository"],
            "issue_number": initial_row["issue_number"],
            "issue_url": initial_row["issue_url"],
            "source_url": initial_row["source_url"],
            "source_comment_id": initial_row["source_comment_id"],
            "message_id": initial_row["message_id"],
            "recipient": initial_row["recipient"],
            "issue_state": initial_row["issue_state"],
            "reply_observation": "ANSWER_OBSERVED",
            "source_validation": initial_row["source_validation"],
        }
        with mock.patch.object(union.strict, "build_search_list", return_value={
            "status": "BOUNDED_SEARCH_READ",
            "observed_at": "2026-10-17T12:00:00Z",
            "rows": [new_row], "errors": [],
        }):
            changed = union.read_union(
                snap, recipient="claude-code", previous_report=original,
                recent_read=lambda repo, since=None: [],
            )
        self.assertEqual(changed["previous_report_state_or_reply_changes"], 1)
        self.assertTrue(changed["live_rows"][0]["changed_from_previous_report"])
        self.assertEqual(changed["recent_marker_issue_count"], 0)
        self.assertFalse(changed["can_authorize_execution"])

    def test_previous_report_changed_root_becomes_partial_unknown(self):
        msg = root(number=26, issue=590)
        snap = index_with(status="BOUNDED_SEARCH_READ")
        base = union.read_union(
            snap, recipient="claude-code",
            recent_read=lambda repo, since=None: [recent(590)],
            issue_read=lambda repo, number: issue_object(number),
            comments_read=lambda repo, number: source_page(
                (901, msg, "kinoko34077")),
        )
        result = union.read_union(
            snap, recipient="claude-code", previous_report=base,
            recent_read=lambda repo, since=None: [],
            issue_read=lambda repo, number: issue_object(number),
            comments_read=lambda repo, number: "[]",
        )
        self.assertEqual(result["status"], "PARTIAL_UNKNOWN")
        self.assertEqual(result["previous_report_roots_missing_live"], 1)
        self.assertTrue(result["previous_report_used"])
        self.assertEqual(result["source_issue_count"], 1)
        self.assertFalse(result["can_authorize_execution"])


    def test_previous_report_40_source_total_limit_kept(self):
        msg = root(number=40, issue=590)
        snap = index_with(status="BOUNDED_SEARCH_READ")
        prev = union.read_union(
            snap, recipient="claude-code",
            recent_read=lambda repo, since=None: [recent(590)],
            issue_read=lambda repo, n: issue_object(n),
            comments_read=lambda repo, n: source_page(
                (901, msg, "kinoko34077")),
        )
        for num in range(591, 630):
            prev["source_candidates"].append({
                "repository": REPO, "issue_number": num,
                "issue_url": f"https://github.com/{REPO}/issues/{num}",
                "grants_work_authority": False,
            })
        # Existing prior 590 + 39 extras -> exactly 40. A live new 631st
        # source must fail-closed rather than silently discard older hints.
        with self.assertRaisesRegex(InvalidMessage, "UNION_SOURCE_LIMIT"):
            union.read_union(
                snap, recipient="claude-code", previous_report=prev,
                recent_read=lambda repo, since=None: [recent(631)],
            )

    def test_previous_report_strictly_rejects_wrong_recipient_and_forged_sources(self):
        msg = root(number=27, issue=590)
        snap = index_with(status="BOUNDED_SEARCH_READ")
        prev = union.read_union(
            snap, recipient="claude-code",
            recent_read=lambda repo, since=None: [recent(590)],
            issue_read=lambda repo, number: issue_object(number),
            comments_read=lambda repo, number: source_page(
                (901, msg, "kinoko34077")),
        )
        for adjust in (
            lambda p: p.update(recipient="codex"),
            lambda p: p["source_candidates"][0].update(
                issue_url="https://github.com/attacker/r/issues/590"),
            lambda p: p["source_candidates"][0].update(grants_work_authority=True),
            lambda p: p["live_rows"][0].update(
                source_url="https://github.com/attacker/r/issues/590"),
            lambda p: p["source_candidates"].append(
                dict(p["source_candidates"][0])),
            lambda p: p.update(repositories_checked=[
                "kinoko34077/execution-coordinator"]),
        ):
            with self.subTest(change=adjust):
                candidate = json.loads(json.dumps(prev))
                adjust(candidate)
                with self.assertRaises(InvalidMessage):
                    union.read_union(
                        snap, recipient="claude-code",
                        previous_report=candidate,
                        recent_read=lambda repo, since=None:
                            self.fail("invalid prior must fail before live read"))
        self.assertTrue(prev["has_unknown_work"])

    def test_source_overflow_and_page_overflow_fail_safe(self):
        snap = index_with(status="BOUNDED_SEARCH_READ")
        with self.assertRaisesRegex(InvalidMessage, "UNION_SOURCE_LIMIT"):
            union.read_union(
                snap, recipient="chatgpt",
                recent_read=lambda repo, since=None:
                    [recent(i+1, cid=i+1) for i in range(41)])
        with mock.patch.object(union.strict, "build_search_list", return_value={
                "status": "BOUNDED_SEARCH_READ",
                "observed_at": "2026-10-17T00:00:00Z",
                "rows": [], "errors": []}):
            out = union.read_union(
                snap, recipient="chatgpt",
                recent_read=lambda repo, since=None:
                    [recent(576, cid=i+1, body="ordinary") for i in range(100)])
        self.assertEqual(out["status"], "PARTIAL_UNKNOWN")
        self.assertEqual(out["warnings"][0]["reason_code"], "RECENT_WINDOW_TRUNCATED")

    def test_untrusted_api_cross_repo_or_invalid_comment_blocks(self):
        snap = index_with(status="BOUNDED_SEARCH_READ")
        bad = recent(590)
        bad["issue_url"] = "https://api.github.com/repos/another/repo/issues/590"
        with self.assertRaisesRegex(InvalidMessage, "INVALID_LIVE_ISSUE_LOCATOR"):
            union.read_union(snap, recipient="chatgpt",
                             recent_read=lambda repo, since=None: [bad])
        with self.assertRaisesRegex(InvalidMessage, "INVALID_LIVE_COMMENT"):
            union.read_union(snap, recipient="chatgpt",
                             recent_read=lambda repo, since=None: [{"body": MARKER}])

    def test_cached_source_missing_fails_partial_not_fake_success(self):
        msg = root(number=8)
        snap = index_with((576, 344, msg), status="BOUNDED_SEARCH_READ")
        out, _, _ = self.run_union(
            snap, [], {(REPO, 576): source_page()})
        self.assertEqual(out["status"], "PARTIAL_UNKNOWN")
        self.assertEqual(out["cached_rows_not_verified_live"], 1)
        self.assertTrue(out["has_unknown_work"])

    def test_empty_bounded_union_never_proves_no_pending_and_does_not_read_issue(self):
        snap = index_with(status="BOUNDED_SEARCH_READ")
        output, calls, _ = self.run_union(snap, [], {})
        self.assertEqual(output["status"], "BOUNDED_UNION_READ")
        self.assertEqual(calls, [])
        self.assertEqual(output["source_issue_count"], 0)
        self.assertFalse(output["absence_of_work_proven"])

    def test_opt_in_public_owner_scan_feeds_existing_original_verifier_without_file(self):
        from tools import kaep_public_locator_cli as locator
        markers = self.public_markers((REPO, 590, 912))
        markers["schema_version"] = "kaep.public-marker-locators.v0.1"
        markers["status"] = "BOUNDED_PUBLIC_MARKER_READ"
        output = {"schema_version": "kaep.live-union-check.v0.1",
                  "status": "PARTIAL_UNKNOWN", "has_unknown_work": True,
                  "complete_source_universe": False,
                  "can_authorize_execution": False,
                  "read_only": True}
        with (mock.patch.object(union.cached, "fetch_public_json",
                                return_value=index_with(status="BOUNDED_SEARCH_READ")),
              mock.patch.object(locator, "discover", return_value=markers) as scan,
              mock.patch.object(union, "read_union", return_value=output) as verified,
              mock.patch("sys.stdout", new_callable=io.StringIO) as stream):
            rc = union.main(["--recipient", "claude-code",
                             "--additional-repository", "kinoko34077/frequency-warp-vst",
                             "--scan-public-markers"])
        self.assertEqual(rc, 2)
        self.assertEqual(json.loads(stream.getvalue()), output)
        scan.assert_called_once_with()
        verified.assert_called_once()
        self.assertIs(verified.call_args.kwargs["public_marker_discovery"], markers)
        self.assertEqual(verified.call_args.kwargs["additional_repositories"],
                         ("kinoko34077/frequency-warp-vst",))
        self.assertFalse(json.loads(stream.getvalue())["can_authorize_execution"])

    def test_public_owner_scan_is_opt_in_and_file_argument_is_exclusive(self):
        from tools import kaep_public_locator_cli as locator
        with (mock.patch.object(locator, "discover") as scan,
              mock.patch.object(union.cached, "fetch_public_json",
                                side_effect=InvalidMessage("PUBLIC_INDEX_UNAVAILABLE")),
              mock.patch.object(union.delta, "read_repository_recent", return_value=[]),
              mock.patch("sys.stdout", new_callable=io.StringIO) as out):
            rc = union.main(["--recipient", "claude-code"])
        self.assertEqual(rc, 2)
        scan.assert_not_called()
        self.assertEqual(json.loads(out.getvalue())["status"], "PARTIAL_UNKNOWN")
        with (mock.patch.object(locator, "discover") as scan,
              mock.patch.object(union.cached, "fetch_public_json") as index,
              mock.patch("sys.stderr", new_callable=io.StringIO)):
            with self.assertRaises(SystemExit) as cm:
                union.main(["--recipient", "claude-code",
                            "--public-marker-discovery", "old.json",
                            "--scan-public-markers"])
        self.assertEqual(cm.exception.code, 2)
        scan.assert_not_called()
        index.assert_not_called()

    def test_public_owner_scan_transport_failure_never_claims_empty(self):
        from tools import kaep_public_locator_cli as locator
        with (mock.patch.object(union.cached, "fetch_public_json",
                                return_value=index_with(status="BOUNDED_SEARCH_READ")),
              mock.patch.object(locator, "discover",
                                side_effect=InvalidMessage("PUBLIC_GITHUB_GET_FAILED")),
              mock.patch.object(union, "read_union") as reader,
              mock.patch("sys.stdout", new_callable=io.StringIO) as output):
            rc = union.main(["--recipient", "claude-code", "--scan-public-markers"])
        self.assertEqual(rc, 2)
        result = json.loads(output.getvalue())
        self.assertEqual(result["status"], "BLOCKED")
        self.assertEqual(result["reason_code"], "PUBLIC_GITHUB_GET_FAILED")
        self.assertTrue(result["has_unknown_work"])
        self.assertFalse(result["complete_source_universe"])
        self.assertFalse(result["can_authorize_execution"])
        reader.assert_not_called()

    def test_blocked_cli_never_emits_source_body_or_secrets(self):
        # Explicit invalid offline input remains rejected, never silently bypassed.
        from tempfile import TemporaryDirectory
        from pathlib import Path
        with TemporaryDirectory() as directory:
            bad = Path(directory) / "invalid.json"
            bad.write_text("null", encoding="utf-8")
            with (mock.patch.object(union.delta, "read_repository_recent") as read,
                  mock.patch("sys.stdout", new_callable=io.StringIO) as stream):
                rc = union.main(["--recipient", "codex", "--offline-index", str(bad)])
        data = json.loads(stream.getvalue())
        self.assertEqual(rc, 2)
        self.assertEqual(data["status"], "BLOCKED")
        self.assertEqual(data["reason_code"], "INVALID_PUBLIC_INDEX_SCHEMA")
        read.assert_not_called()
        self.assertNotIn("Authorization", stream.getvalue())
        self.assertFalse(data["can_authorize_execution"])


class OwnerPublicDiscoveryTests(TestCase):
    EXTRA = "kinoko34077/example-public"
    SECOND = "kinoko34077/example-second"
    OMITTED = "kinoko34077/example-omitted"

    @staticmethod
    def item(repo, issue):
        return {"html_url": f"https://github.com/{repo}/issues/{issue}",
                "repository_url": f"https://api.github.com/repos/{repo}",
                "state": "open"}

    @staticmethod
    def response(*items, total=None, incomplete=False):
        return {"items": list(items),
                "total_count": len(items) if total is None else total,
                "incomplete_results": incomplete}

    @staticmethod
    def public(repo):
        return {"full_name": repo, "private": False,
                "owner": {"login": "kinoko34077", "id": 79015263}}

    def test_discovery_without_repository_argument_revalidates_exact_original(self):
        from tools.kaep_request_sender import make_request
        msg, _ = make_request(json.dumps([[]]), repository=self.EXTRA,
            issue=136, recipient="codex", intent="ANALYZE",
            expected_head="a"*40, request_key="owner.search.test.136",
            request_text="private prompt not for output",
            expect_existing_actor="kinoko34077")
        search = mock.Mock(return_value=self.response(self.item(self.EXTRA, 136)))
        repo_read = mock.Mock(side_effect=self.public)
        recent_read = mock.Mock(return_value=[])
        def read_issue(repo, number):
            self.assertEqual((repo, number), (self.EXTRA, 136))
            result = issue_object(number)
            result["html_url"] = f"https://github.com/{repo}/issues/{number}"
            return result
        def read_comments(repo, number):
            self.assertEqual((repo, number), (self.EXTRA, 136))
            return source_page((900, msg, "kinoko34077"))
        out = union.read_union(index_with(), recipient="codex",
            discover_public_repositories=True, owner_search_read=search,
            public_repository_read=repo_read, recent_read=recent_read,
            issue_read=read_issue, comments_read=read_comments)
        search.assert_called_once_with()
        repo_read.assert_called_once_with(self.EXTRA)
        self.assertEqual(out["repositories_checked"], [REPO, self.EXTRA])
        self.assertEqual(out["explicit_additional_repositories"], [])
        self.assertEqual(out["discovered_additional_repositories"], [self.EXTRA])
        self.assertEqual(out["owner_public_search_issue_count"], 1)
        self.assertEqual(out["live_rows"][0]["message_id"], msg["message_id"])
        self.assertEqual(out["live_rows"][0]["source_origin"], "OWNER_PUBLIC_SEARCH_SOURCE")
        self.assertEqual(out["live_rows"][0]["source_validation"], "STRICT_COMPLETE_FOR_CANDIDATE")
        self.assertEqual(out["status"], "PARTIAL_UNKNOWN")
        self.assertTrue(out["has_unknown_work"])
        self.assertFalse(out["can_authorize_execution"])
        self.assertFalse(out["recipient_pickup_proven"])
        view = union.project_agent_view(out)
        self.assertEqual(view["rows"][0]["message_id"], msg["message_id"])
        self.assertNotIn("private prompt", json.dumps(view))

    def test_selection_is_bounded_and_deduplicated(self):
        reader = mock.Mock(side_effect=self.public)
        extra, keys, warnings, next_offset = union._discover_owner_recent_sources([REPO],
            search_read=lambda: self.response(
                self.item(self.EXTRA, 136), self.item(REPO, 1),
                self.item(self.EXTRA, 136), self.item(self.SECOND, 9),
                self.item(self.OMITTED, 3), total=12, incomplete=True),
            repository_read=reader)
        self.assertEqual(extra, [self.EXTRA, self.SECOND])
        self.assertEqual(keys, [(self.EXTRA, 136), (REPO, 1), (self.SECOND, 9)])
        self.assertEqual(reader.call_args_list,
                         [mock.call(self.EXTRA), mock.call(self.SECOND)])
        self.assertIn("OWNER_PUBLIC_SEARCH_SCOPE_PARTIAL",
                      [x["reason_code"] for x in warnings])
        self.assertIn("OWNER_PUBLIC_SEARCH_PAGE_PARTIAL",
                      [x["reason_code"] for x in warnings])

    def test_private_wrong_identity_and_redirected_repository_never_read_originals(self):
        for invalid in (
            {**self.public(self.EXTRA), "private": True},
            {**self.public(self.EXTRA), "owner": {"login": "kinoko34077", "id": 1}},
            self.public(self.SECOND),
        ):
            with self.subTest(invalid=invalid):
                read = mock.Mock(return_value=invalid)
                orig = mock.Mock()
                recent = mock.Mock(return_value=[])
                out = union.read_union(index_with(), recipient="codex",
                    discover_public_repositories=True,
                    owner_search_read=lambda: self.response(self.item(self.EXTRA, 136)),
                    public_repository_read=read, recent_read=recent,
                    issue_read=orig, comments_read=orig)
                self.assertEqual(out["repositories_checked"], [REPO])
                self.assertEqual(out["discovered_additional_repositories"], [])
                orig.assert_not_called()
                recent.assert_called_once_with(REPO, since=None)
                self.assertEqual(out["status"], "PARTIAL_UNKNOWN")

    def test_invalid_search_locator_preserves_known_scope_without_expansion(self):
        for item in (self.item("someone/private", 1),
                     {**self.item(self.EXTRA, 136), "pull_request": {}},
                     {**self.item(self.EXTRA, 136), "repository_url": "https://evil.invalid"},
                     {**self.item(self.EXTRA, 136), "state": "closed"}):
            with self.subTest(item=item):
                reader = mock.Mock()
                extra, keys, warnings, next_offset = union._discover_owner_recent_sources([REPO],
                    search_read=lambda: self.response(item), repository_read=reader)
                self.assertEqual((extra, keys), ([], []))
                self.assertIn("OWNER_PUBLIC_SEARCH_UNAVAILABLE",
                              [x["reason_code"] for x in warnings])
                reader.assert_not_called()

    def test_search_failure_retains_base_originals_and_unknown(self):
        msg = root(recipient="codex")
        out = union.read_union(index_with((576, 101, msg)), recipient="codex",
            discover_public_repositories=True,
            owner_search_read=mock.Mock(side_effect=InvalidMessage("GET_FAILED")),
            public_repository_read=mock.Mock(),
            recent_read=lambda repo, since=None: [],
            issue_read=lambda repo, number: issue_object(number),
            comments_read=lambda repo, number: source_page((101, msg, "kinoko34077")))
        self.assertEqual(len(out["live_rows"]), 1)
        self.assertEqual(out["status"], "PARTIAL_UNKNOWN")

    def test_owner_search_newest_locator_has_priority_under_source_cap(self):
        # More candidates than the original-source budget; no fabricated stable cursor.
        items = [self.item(self.EXTRA, 136)] + [
            self.item(REPO, n) for n in range(1, 42)]
        with mock.patch.object(union.strict, "build_search_list", return_value={
            "status": "BOUNDED_SEARCH_READ", "observed_at": "2026-10-17T00:00:00Z",
            "rows": [], "errors": [],
        }) as strict_read:
            out = union.read_union(index_with(), recipient="codex",
                discover_public_repositories=True,
                owner_search_read=lambda: self.response(*items),
                public_repository_read=self.public,
                recent_read=lambda repo, since=None: [])
        self.assertEqual(out["source_issue_count"], 40)
        self.assertEqual(out["source_candidates_not_checked"], 2)
        self.assertIn((self.EXTRA, 136), {
            (x["repository"], x["issue_number"]) for x in out["source_candidates"]})
        self.assertEqual(strict_read.call_count, 1)
        self.assertIsNone(out["source_next_offset"])
        self.assertEqual(out["status"], "PARTIAL_UNKNOWN")

    def test_cli_conflict_fails_before_network(self):
        for flags in (["--additional-repository", self.EXTRA],
                      ["--scan-public-markers"], ["--previous-report", "old.json"],
                      ["--source-offset", "0"], ["--offline-index", "old.json"]):
            with self.subTest(flags=flags), mock.patch.object(
                    union.cached, "fetch_public_json") as index, mock.patch(
                    "sys.stdout", new_callable=io.StringIO) as output:
                rc = union.main(["--recipient", "codex",
                                 "--discover-public-repositories", *flags])
                self.assertEqual(rc, 2)
                self.assertEqual(json.loads(output.getvalue())["reason_code"],
                                 "INVALID_OWNER_PUBLIC_DISCOVERY_SCOPE")
                index.assert_not_called()

    def test_old_scoped_and_explicit_entry_never_search_owner(self):
        reader = mock.Mock()
        for options in ({}, {"scoped_repository": REPO},
                        {"additional_repositories": (self.EXTRA,)}):
            out = union.read_union(index_with(), recipient="codex",
                owner_search_read=reader, recent_read=lambda repo, since=None: [],
                **options)
            self.assertNotIn("owner_public_search_issue_count", out)
        reader.assert_not_called()


class BoundedDegradationTests(TestCase):
    def test_index_unavailable_live_cli_still_verifies_known_scope(self):
        msg = root(recipient="chatgpt")
        real_union = union.read_union
        with (mock.patch.object(union.cached, "fetch_public_json",
                                side_effect=InvalidMessage("PUBLIC_INDEX_READ_UNAVAILABLE")),
              mock.patch.object(union.delta, "read_repository_recent",
                                return_value=[recent(576, cid=101)]),
              mock.patch.object(union, "read_union", side_effect=lambda *a, **kw: real_union(*a, **kw,
                  issue_read=lambda repo, n: issue_object(n),
                  comments_read=lambda repo, n: source_page((101, msg, "kinoko34077")))),
              mock.patch("sys.stdout", new_callable=io.StringIO) as stream):
            rc = union.main(["--recipient", "chatgpt", "--response-format", "agent-api"])
        data = json.loads(stream.getvalue())
        self.assertEqual(rc, 2)
        self.assertEqual(data["status"], "PARTIAL_UNKNOWN")
        self.assertEqual(len(data["rows"]), 1)
        self.assertEqual(data["rows"][0]["source_validation"], "STRICT_COMPLETE_FOR_CANDIDATE")
        self.assertIn("PUBLIC_INDEX_UNAVAILABLE", [w["reason_code"] for w in data["warnings"]])
        self.assertFalse(data["can_authorize_execution"])

    def test_failed_peer_window_keeps_known_original(self):
        msg = root(recipient="chatgpt")
        extra = OwnerPublicDiscoveryTests.EXTRA
        out = union.read_union(index_with((576, 101, msg)), recipient="chatgpt",
            additional_repositories=(extra,),
            recent_read=mock.Mock(side_effect=[[], InvalidMessage("LIVE_GITHUB_READ_FAILED")]),
            issue_read=mock.Mock(return_value=issue_object(576)),
            comments_read=mock.Mock(return_value=source_page((101, msg, "kinoko34077"))))
        self.assertEqual(out["status"], "PARTIAL_UNKNOWN")
        self.assertEqual(len(out["live_rows"]), 1)
        self.assertEqual(out["recent_comments_observed"], {REPO: 0})
        self.assertIn({"repository": extra, "reason_code": "RECENT_WINDOW_SOURCE_UNAVAILABLE"},
                      out["warnings"])
        self.assertFalse(out["absence_of_work_proven"])


    def test_invalid_optional_index_discards_entire_untrusted_scope(self):
        snapshot = index_with()
        snapshot["repositories"] = [OwnerPublicDiscoveryTests.EXTRA]
        snapshot["can_authorize_execution"] = True
        recent_read = mock.Mock(return_value=[])
        out = union.read_union(snapshot, recipient="chatgpt", optional_index=True,
                               recent_read=recent_read)
        recent_read.assert_called_once_with(REPO, since=None)
        self.assertEqual(out["repositories_checked"], [REPO])
        self.assertEqual(out["index_status"], "UNAVAILABLE")
        self.assertIsNone(out["snapshot_observed_at"])
        self.assertIsNone(out["snapshot_age_seconds"])
        self.assertIsNone(out["candidate_row_count"])
        self.assertEqual(out["status"], "PARTIAL_UNKNOWN")

    def test_both_lanes_unavailable_do_not_claim_observed_empty_window(self):
        out = union.read_union(None, recipient="chatgpt", optional_index=True,
            recent_read=mock.Mock(side_effect=InvalidMessage("LIVE_GITHUB_UNAVAILABLE")))
        self.assertEqual(out["status"], "PARTIAL_UNKNOWN")
        self.assertEqual(out["recent_comments_observed"], {})
        self.assertEqual(out["updated_comment_pages_read"], {})
        self.assertEqual(out["live_rows"], [])
        self.assertEqual([w["reason_code"] for w in out["warnings"]],
            ["PUBLIC_INDEX_UNAVAILABLE", "RECENT_WINDOW_SOURCE_UNAVAILABLE"])
        self.assertFalse(out["absence_of_work_proven"])

    def test_missing_index_never_waives_invalid_explicit_scope_or_since(self):
        read = mock.Mock()
        with self.assertRaisesRegex(InvalidMessage, "INVALID_ADDITIONAL_REPOSITORY_SET"):
            union.read_union(None, optional_index=True, recipient="chatgpt",
                             additional_repositories=("other/repository",), recent_read=read)
        read.assert_not_called()
        with self.assertRaisesRegex(InvalidMessage, "INVALID_SINCE"):
            union.read_union(None, optional_index=True, recipient="chatgpt",
                             since="invalid")


    def test_owner_discovery_with_missing_index_retains_verified_public_scope(self):
        fixture = OwnerPublicDiscoveryTests
        extra = fixture.EXTRA
        # A separate owner-verified repository contributes its own locator.
        recent_read = mock.Mock(side_effect=[[], []])
        def read_issue(repo, number):
            data = issue_object(number)
            data["html_url"] = f"https://github.com/{repo}/issues/{number}"
            return data
        out = union.read_union(None, optional_index=True, recipient="chatgpt",
            discover_public_repositories=True,
            owner_search_read=lambda: fixture.response(fixture.item(extra, 576)),
            public_repository_read=mock.Mock(side_effect=fixture.public),
            recent_read=recent_read, issue_read=read_issue,
            comments_read=lambda repo, number: source_page())
        self.assertEqual(out["repositories_checked"], [REPO, extra])
        self.assertEqual(out["source_issue_count"], 1)
        self.assertEqual(out["status"], "PARTIAL_UNKNOWN")
        self.assertEqual(recent_read.call_count, 2)
        self.assertFalse(out["can_authorize_execution"])

    def test_failed_second_page_discards_prefix_but_retains_known_original(self):
        msg = root(recipient="chatgpt")
        first = [recent(999, cid=i+1) for i in range(100)]
        def read_recent(repo, since=None):
            return union.delta.read_repository_updated_pages(repo, since=since, max_pages=2)
        issue_read = mock.Mock(return_value=issue_object(576))
        with mock.patch.object(union.delta, "read_repository_recent",
                side_effect=[first, InvalidMessage("LIVE_GITHUB_READ_FAILED")]):
            out = union.read_union(index_with((576, 101, msg)), recipient="chatgpt",
                recent_read=read_recent, issue_read=issue_read,
                comments_read=lambda repo, number: source_page((101, msg, "kinoko34077")))
        issue_read.assert_called_once_with(REPO, 576)
        self.assertEqual(out["status"], "PARTIAL_UNKNOWN")
        self.assertEqual(out["recent_comments_observed"], {})
        self.assertEqual(len(out["live_rows"]), 1)
        self.assertEqual(out["source_issue_count"], 1)
        self.assertFalse(out["absence_of_work_proven"])


class OwnerRepositoryContinuationTests(TestCase):
    def test_extra_only_continuation_removes_base_reads_without_reusing_results(self):
        f = OwnerPublicDiscoveryTests
        names = sorted([f.EXTRA, f.SECOND, f.OMITTED])
        snapshot = index_with()
        items = [f.item(REPO, 576)] + [f.item(repo, 100+i)
                 for i, repo in enumerate(names)]
        def observe(extra_only):
            def issue_read(repo, number):
                result = issue_object(number)
                result["html_url"] = f"https://github.com/{repo}/issues/{number}"
                return result
            recent = mock.Mock(return_value=[])
            issue = mock.Mock(side_effect=issue_read)
            comments = mock.Mock(return_value=source_page())
            out = union.read_union(snapshot, recipient="codex",
                discover_public_repositories=True, owner_repository_offset=2,
                owner_continuation_only=extra_only,
                owner_search_read=lambda: f.response(*items),
                public_repository_read=f.public, recent_read=recent,
                issue_read=issue, comments_read=comments)
            return out, recent, issue, comments
        before, old_recent, old_issue, old_comments = observe(False)
        after, recent, issue, comments = observe(True)
        self.assertEqual(before["repositories_checked"], [REPO, names[2]])
        self.assertEqual(after["repositories_checked"], [names[2]])
        self.assertEqual(after["owner_base_repositories_skipped"], [REPO])
        self.assertEqual(after["source_candidates"],
                         [c for c in before["source_candidates"] if c["repository"] != REPO])
        self.assertEqual((old_recent.call_count, old_issue.call_count,
                          old_comments.call_count), (2, 2, 2))
        self.assertEqual((recent.call_count, issue.call_count,
                          comments.call_count), (1, 1, 1))
        self.assertEqual(after["status"], "PARTIAL_UNKNOWN")
        self.assertTrue(after["has_unknown_work"])
        self.assertFalse(after["can_authorize_execution"])
        self.assertFalse(after["owner_repository_batch_snapshot_stable"])
        view = union.project_agent_view(after)
        self.assertEqual(view["repositories_checked"], [names[2]])
        self.assertEqual(view["owner_base_repositories_skipped"], [REPO])
        with self.assertRaises(InvalidMessage):
            union.project_agent_view({**after, "owner_base_repositories_skipped": [names[2]]})

    def test_extra_only_search_failure_retains_base_fallback(self):
        out = union.read_union(index_with(), recipient="codex",
            discover_public_repositories=True, owner_repository_offset=2,
            owner_continuation_only=True,
            owner_search_read=mock.Mock(side_effect=InvalidMessage("GET_FAILED")),
            public_repository_read=mock.Mock(side_effect=AssertionError("unexpected")),
            recent_read=lambda repo, since=None: [])
        self.assertEqual(out["repositories_checked"], [REPO])
        self.assertNotIn("owner_base_repositories_skipped", out)
        self.assertIn("OWNER_PUBLIC_SEARCH_UNAVAILABLE",
                      [w["reason_code"] for w in out["warnings"]])
        self.assertTrue(out["has_unknown_work"])

    def test_extra_only_requires_explicit_positive_offset_before_network(self):
        for flags in (["--owner-continuation-only"],
                      ["--discover-public-repositories", "--owner-continuation-only"],
                      ["--discover-public-repositories", "--owner-repository-offset", "0",
                       "--owner-continuation-only"]):
            with self.subTest(flags=flags), mock.patch.object(union.cached, "fetch_public_json") as read, mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                rc = union.main(["--recipient", "codex", *flags])
                self.assertEqual(rc, 2)
                self.assertEqual(json.loads(out.getvalue())["status"], "BLOCKED")
                read.assert_not_called()

    def test_stable_candidates_advance_without_new_state_or_budget_increase(self):
        f = OwnerPublicDiscoveryTests
        extras = [f"kinoko34077/example-{n:02}" for n in range(16)]
        # Native updated-order may reorder between calls. Keyset uses names.
        items = [f.item(repo, 100+i) for i, repo in enumerate(extras)]
        items.append(f.item(REPO, 576))
        verified = []
        offset = 0
        batches = 0
        def issue_read(repo, number):
            result = issue_object(number)
            result["html_url"] = f"https://github.com/{repo}/issues/{number}"
            return result
        while offset is not None:
            batches += 1
            self.assertLessEqual(batches, 8)
            ordered = items if batches % 2 else list(reversed(items))
            read = mock.Mock(side_effect=f.public)
            out = union.read_union(index_with(), recipient="codex",
                discover_public_repositories=True, owner_repository_offset=offset,
                owner_search_read=lambda: f.response(*ordered),
                public_repository_read=read, recent_read=lambda repo, since=None: [],
                issue_read=issue_read, comments_read=lambda repo, number: source_page())
            self.assertLessEqual(read.call_count, 2)
            self.assertLessEqual(len(out["repositories_checked"]), 3)
            self.assertLessEqual(out["source_issue_count"], 40)
            self.assertEqual(out["status"], "PARTIAL_UNKNOWN")
            self.assertFalse(out["complete_source_universe"])
            self.assertFalse(out["can_authorize_execution"])
            self.assertEqual(out["owner_repository_offset"], offset)
            verified.extend(out["discovered_additional_repositories"])
            machine = union.project_agent_view(out)
            offset = machine["owner_repository_next_offset"]
            self.assertEqual(offset, out["owner_repository_next_offset"])
        self.assertEqual(batches, 8)
        self.assertEqual(verified, extras)

    def test_unverified_repo_is_never_read_but_does_not_pin_continuation(self):
        f = OwnerPublicDiscoveryTests
        names = sorted([f.EXTRA, f.SECOND, f.OMITTED])
        def metadata(repo):
            return {**f.public(repo), "private": True}
        out = union.read_union(index_with(), recipient="codex",
            discover_public_repositories=True, owner_repository_offset=0,
            owner_search_read=lambda: f.response(*(f.item(repo, 1) for repo in names)),
            public_repository_read=metadata, recent_read=lambda repo, since=None: [],
            issue_read=mock.Mock(side_effect=AssertionError("unverified repo read")),
            comments_read=mock.Mock(side_effect=AssertionError("unverified repo read")))
        self.assertEqual(out["repositories_checked"], [REPO])
        self.assertEqual(out["owner_repository_next_offset"], 2)
        self.assertIn("OWNER_PUBLIC_REPOSITORY_UNVERIFIED",
                      [w["reason_code"] for w in out["warnings"]])
        self.assertTrue(out["has_unknown_work"])

    def test_invalid_continuation_is_rejected_before_network(self):
        for flags in (["--owner-repository-offset", "0"],
                      ["--discover-public-repositories", "--owner-repository-offset", "-1"],
                      ["--discover-public-repositories", "--owner-repository-offset", "101"]):
            with self.subTest(flags=flags), mock.patch.object(union.cached, "fetch_public_json") as read, mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                rc = union.main(["--recipient", "codex", *flags])
                self.assertEqual(rc, 2)
                self.assertEqual(json.loads(out.getvalue())["status"], "BLOCKED")
                read.assert_not_called()


    def test_unavailable_search_does_not_claim_end_of_universe(self):
        out = union.read_union(index_with(), recipient="codex",
            discover_public_repositories=True, owner_repository_offset=2,
            owner_search_read=mock.Mock(side_effect=InvalidMessage("GET_FAILED")),
            public_repository_read=mock.Mock(side_effect=AssertionError("unexpected")),
            recent_read=lambda repo, since=None: [])
        self.assertIsNone(out["owner_repository_next_offset"])
        self.assertEqual(out["repositories_checked"], [REPO])
        self.assertIn("OWNER_PUBLIC_SEARCH_UNAVAILABLE",
                      [w["reason_code"] for w in out["warnings"]])
        self.assertTrue(out["has_unknown_work"])

    def test_no_available_repository_slot_returns_unknown_without_extra_get(self):
        f = OwnerPublicDiscoveryTests
        snapshot = index_with()
        snapshot["repositories"] = [REPO, f.EXTRA, f.SECOND]
        read = mock.Mock(side_effect=AssertionError("extra metadata must not be fetched"))
        out = union.read_union(snapshot, recipient="codex",
            discover_public_repositories=True, owner_repository_offset=0,
            owner_search_read=lambda: f.response(f.item(f.OMITTED, 1)),
            public_repository_read=read, recent_read=lambda repo, since=None: [])
        self.assertIsNone(out["owner_repository_next_offset"])
        self.assertEqual(out["repositories_checked"], snapshot["repositories"])
        self.assertEqual(out["status"], "PARTIAL_UNKNOWN")
        read.assert_not_called()
