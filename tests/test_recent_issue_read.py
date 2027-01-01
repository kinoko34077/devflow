import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from tools.devflow_mcp_core import DevflowMCPError, GitHubReader
from tools.devflow_read_cli import read_operation


REPO = "kinoko34077/devflow"
URL = "https://api.github.com/repos/" + REPO + "/issues/1416"


class RecentIssueTests(unittest.TestCase):
    def reader(self, count):
        calls = []
        issue = {"number": 1416, "title": "Owner", "body": "body",
                 "comments": count, "updated_at": "2027-01-01T00:00:00Z"}

        def transport(url, _headers):
            page = int(parse_qs(urlsplit(url).query)["page"][0])
            calls.append(page)
            return [{"id": i, "body": str(i), "issue_url": URL,
                     "created_at": "2027-01-01T00:00:00Z"}
                    for i in range((page - 1) * 100 + 1, min(page * 100, count) + 1)]

        reader = GitHubReader(transport=transport)
        return reader, issue, calls

    def test_reads_only_tail_pages_and_preserves_order(self):
        reader, issue, calls = self.reader(203)
        with patch.object(reader, "get_issue", return_value=issue):
            result = read_operation(SimpleNamespace(reader=reader), operation="issue-recent",
                                    repository=REPO, issue_number=1416, limit=20)
        self.assertEqual(calls, [2, 3])
        self.assertEqual([r["id"] for r in result["comments"]], list(range(203, 183, -1)))
        self.assertEqual(result["comments_order"], "newest_first")
        self.assertEqual(list(result)[-2:], ["comments", "issue"])
        self.assertFalse(result["window_complete"])
        self.assertFalse(result["can_authorize_execution"])
        self.assertFalse(result["atomic_snapshot"])

    def test_output_keeps_trust_fields_and_drops_rest_metadata(self):
        reader, issue, _ = self.reader(1)
        row = {"id": 1, "issue_url": URL, "created_at": "2027-01-01T00:00:00Z", "body": "本文",
               "user": {"id": 79015263, "login": "kinoko34077", "avatar_url": "x"},
               "reactions": {"total_count": 0}}
        with patch.object(reader, "get_issue", return_value=issue), \
                patch.object(reader, "_read", return_value=[row]):
            result = read_operation(SimpleNamespace(reader=reader), operation="issue-recent",
                                    repository=REPO, issue_number=1416, limit=20)
        self.assertEqual(result["comments"][0]["user"], {"id": 79015263, "login": "kinoko34077"})
        self.assertEqual(result["comments"][0]["body"], "本文")
        self.assertNotIn("reactions", result["comments"][0])

    def test_repository_identity_is_case_insensitive(self):
        reader, issue, _ = self.reader(3)
        with patch.object(reader, "get_issue", return_value=issue):
            result = reader.read_recent_issue("kinoko34077/DevFlow", 1416, limit=20)
        self.assertEqual([row["id"] for row in result["comments"]], [1, 2, 3])

    def test_empty_and_complete_windows(self):
        for count in (0, 4):
            reader, issue, calls = self.reader(count)
            with patch.object(reader, "get_issue", return_value=issue):
                result = reader.read_recent_issue(REPO, 1416, limit=20)
            self.assertEqual(len(result["comments"]), count)
            self.assertTrue(result["window_complete"])
            self.assertEqual(calls, [] if count == 0 else [1])

    def test_changed_revision_or_count_is_not_reported_as_current(self):
        reader, issue, _ = self.reader(3)
        for change in ({"comments": 4}, {"updated_at": "2027-01-01T00:01:00Z"}, {"body": "edited"}):
            with self.subTest(change=change), patch.object(
                    reader, "get_issue", side_effect=[issue, {**issue, **change}]):
                with self.assertRaisesRegex(DevflowMCPError, "changed"):
                    reader.read_recent_issue(REPO, 1416, limit=20)

    def test_malformed_or_wrong_issue_comment_is_rejected(self):
        reader, issue, _ = self.reader(3)
        for rows in ([], [{"id": 1, "issue_url": URL + "0", "created_at": "x", "body": "x"}] * 3):
            with (self.subTest(rows=rows), patch.object(reader, "get_issue", return_value=issue),
                  patch.object(reader, "_read", return_value=rows)):
                with self.assertRaises(DevflowMCPError):
                    reader.read_recent_issue(REPO, 1416, limit=20)

    def test_invalid_options_do_not_read(self):
        reader, _, _ = self.reader(1)
        with patch.object(reader, "get_issue") as get:
            for number, limit in ((True, 20), (0, 20), (1, True), (1, 101), (1, 0)):
                with self.subTest(number=number, limit=limit), self.assertRaises(DevflowMCPError):
                    reader.read_recent_issue(REPO, number, limit=limit)
            get.assert_not_called()
        with self.assertRaises(ValueError):
            read_operation(SimpleNamespace(reader=reader), operation="issue-recent",
                           repository=REPO, issue_number=1416, offset=1)

    def test_cycle_discovery_points_to_existing_bounded_reader(self):
        from tools.local_autorunner import _CYCLE_DISCOVERY
        self.assertIn("tools.devflow_read_cli issue-recent", _CYCLE_DISCOVERY)
        self.assertIn("newest comments", _CYCLE_DISCOVERY)
        self.assertIn("requests addressed to you", _CYCLE_DISCOVERY)
        self.assertIn("continue another independent eligible", _CYCLE_DISCOVERY)

    def test_other_operation_payloads_are_rejected(self):
        reader, _, _ = self.reader(0)
        for option in ("candidate_request", "artifact_request", "mapped_request",
                       "allowed_repositories"):
            with self.subTest(option=option), self.assertRaises(ValueError):
                read_operation(SimpleNamespace(reader=reader), operation="issue-recent",
                               repository=REPO, issue_number=1416, **{option: {}})
