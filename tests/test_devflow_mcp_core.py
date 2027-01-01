import ast
import base64
import hashlib
import json
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from tools import devflow_mcp_core, issue_goal_context, repository_projection
from tests.test_repository_bootstrap import issue_body, request_payload


class DevflowMCPParsingTests(unittest.TestCase):
    def test_normalize_repository_accepts_short_and_full_names(self):
        self.assertEqual(
            devflow_mcp_core.normalize_repository("SynTrail-LM"),
            "kinoko34077/SynTrail-LM",
        )
        self.assertEqual(
            devflow_mcp_core.normalize_repository("kinoko34077/devflow"),
            "kinoko34077/devflow",
        )

    def test_normalize_repository_rejects_blank_name(self):
        with self.assertRaises(devflow_mcp_core.DevflowMCPError):
            devflow_mcp_core.normalize_repository("   ")

    def test_normalize_repository_rejects_internal_whitespace(self):
        for name in (
            "dev flow",
            "team name/repo",
            "team/repo name",
            "team/repo\tname",
            "team/repo\nname",
        ):
            with self.subTest(repository=name):
                with self.assertRaisesRegex(
                    devflow_mcp_core.DevflowMCPError, "Invalid repository name"
                ):
                    devflow_mcp_core.normalize_repository(name)

    def test_normalize_repository_keeps_valid_short_full_and_outer_trim(self):
        for name, expected in (
            (" devflow ", "kinoko34077/devflow"),
            (" kinoko34077/devflow ", "kinoko34077/devflow"),
            ("team-name/repo.name_v1", "team-name/repo.name_v1"),
        ):
            with self.subTest(repository=name):
                self.assertEqual(devflow_mcp_core.normalize_repository(name), expected)

    def test_invalid_repository_whitespace_rejected_before_github_get(self):
        calls = []
        reader = devflow_mcp_core.GitHubReader(
            transport=lambda url, headers: calls.append((url, headers)),
        )
        with self.assertRaises(devflow_mcp_core.DevflowMCPError):
            reader.list_issues("team/repo name")
        self.assertEqual(calls, [])

    def test_parse_sections_reads_h2_scalar_sections(self):
        body = "## Work Status\n\n`AUDITED`\n\n## Next Action\n\n[WAIT]\n"
        self.assertEqual(
            devflow_mcp_core.parse_sections(body),
            {"Work Status": "AUDITED", "Next Action": "[WAIT]"},
        )


class GitHubReaderMalformedListRowsTests(unittest.TestCase):
    def test_issue_listing_rejects_malformed_row_instead_of_omitting_work(self):
        reader = devflow_mcp_core.GitHubReader(
            transport=lambda _url, _headers: [
                {"number": 21, "title": "valid issue"}, None,
            ],
        )
        with self.assertRaisesRegex(
            devflow_mcp_core.DevflowMCPError,
            "GitHub issues response contained an invalid item",
        ):
            reader.list_issues("kinoko34077/devflow")

    def test_comment_listing_rejects_malformed_row_instead_of_omitting_request(self):
        reader = devflow_mcp_core.GitHubReader(
            transport=lambda _url, _headers: [
                {"id": 1, "body": "valid comment"}, 42,
            ],
        )
        with self.assertRaisesRegex(
            devflow_mcp_core.DevflowMCPError,
            "GitHub Issue comments response contained an invalid item",
        ):
            reader.list_issue_comments(
                "kinoko34077/devflow", 21, max_comments=500,
            )

    def test_issue_listing_still_filters_valid_pull_request_rows(self):
        reader = devflow_mcp_core.GitHubReader(
            transport=lambda _url, _headers: [
                {"number": 12, "pull_request": {"url": "https://api.github.com/example"}},
                {"number": 21, "title": "valid issue"},
            ],
        )
        self.assertEqual(
            [item["number"] for item in reader.list_issues("kinoko34077/devflow")],
            [21],
        )



class GitHubReaderPageSizeContractTests(unittest.TestCase):
    """Contract-first regression for a shared REST page-size preflight."""

    def test_invalid_size_fails_before_any_github_get(self):
        for operation in ("list_issues", "list_issue_comments"):
            for bad in (0, -1, 101, True, 1.5, "2", None):
                with self.subTest(operation=operation, per_page=bad):
                    calls = []

                    def tracked_transport(url, _headers):
                        calls.append(url)
                        # Before preflight, zero could loop on an empty page.
                        # Keep the fixture bounded to detect a regression safely.
                        if len(calls) > 1:
                            raise RuntimeError("unexpected second GitHub GET")
                        return []

                    reader = devflow_mcp_core.GitHubReader(
                        transport=tracked_transport,
                    )
                    with self.assertRaisesRegex(
                        devflow_mcp_core.DevflowMCPError,
                        "Invalid GitHub page size",
                    ):
                        if operation == "list_issues":
                            reader.list_issues("kinoko34077/devflow", per_page=bad)
                        else:
                            reader.list_issue_comments(
                                "kinoko34077/devflow", 17, per_page=bad,
                            )
                    self.assertEqual(calls, [])

    def test_shared_page_size_limit_also_owns_the_error_message(self):
        calls = []
        reader = devflow_mcp_core.GitHubReader(
            transport=lambda url, _headers: calls.append(url) or [],
        )
        with patch.object(devflow_mcp_core, "MAX_GITHUB_REST_PER_PAGE", 3):
            for operation in ("list_issues", "list_issue_comments"):
                with self.subTest(operation=operation):
                    with self.assertRaisesRegex(
                        devflow_mcp_core.DevflowMCPError,
                        "expected integer from 1 to 3",
                    ):
                        if operation == "list_issues":
                            reader.list_issues("kinoko34077/devflow", per_page=4)
                        else:
                            reader.list_issue_comments(
                                "kinoko34077/devflow", 17, per_page=4,
                            )
        self.assertEqual(calls, [])

    def test_valid_one_and_hundred_page_sizes_preserve_pagination(self):
        for operation in ("list_issues", "list_issue_comments"):
            for size in (1, 100):
                with self.subTest(operation=operation, per_page=size):
                    requested_pages = []

                    def transport(url, _headers):
                        query = parse_qs(urlsplit(url).query)
                        requested_pages.append(
                            (int(query["page"][0]), int(query["per_page"][0]))
                        )
                        if len(requested_pages) == 1:
                            return (
                                [{"number": 17, "title": "source"}]
                                if operation == "list_issues"
                                else [{"id": 1, "body": "safe"}]
                            )
                        return []

                    reader = devflow_mcp_core.GitHubReader(transport=transport)
                    if operation == "list_issues":
                        rows = reader.list_issues("kinoko34077/devflow", per_page=size)
                    else:
                        rows = reader.list_issue_comments(
                            "kinoko34077/devflow", 17, per_page=size,
                        )
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(
                        requested_pages,
                        [(1, size), (2, size)] if size == 1 else [(1, size)],
                    )


class DevflowMCPCommentPageBoundTests(unittest.TestCase):
    def test_bounded_inbox_fetch_stops_once_comment_limit_proved(self):
        for total, expected_pages, expected_count in (
            (500, 6, 500), (501, 6, 501), (800, 6, 501),
        ):
            with self.subTest(total=total):
                pages = []

                def transport(url, _headers):
                    page = int(parse_qs(urlsplit(url).query)["page"][0])
                    pages.append(page)
                    start = (page - 1) * 100
                    return [{"id": i} for i in range(start + 1, min(start + 101, total + 1))]

                reader = devflow_mcp_core.GitHubReader(transport=transport)
                result = reader.list_issue_comments(
                    "kinoko34077/devflow", 16, max_comments=500
                )
                self.assertEqual(len(result), expected_count)
                self.assertEqual(pages, list(range(1, expected_pages + 1)))

    def test_unbounded_non_inbox_reader_preserves_old_full_history(self):
        pages = []

        def transport(url, _headers):
            page = int(parse_qs(urlsplit(url).query)["page"][0])
            pages.append(page)
            start = (page - 1) * 100
            return [{"id": i} for i in range(start + 1, min(start + 101, 801))]

        reader = devflow_mcp_core.GitHubReader(transport=transport)
        self.assertEqual(len(reader.list_issue_comments("kinoko34077/devflow", 16)), 800)
        self.assertEqual(len(pages), 9)

    def test_invalid_comment_bound_fails_without_github_io(self):
        calls = []
        reader = devflow_mcp_core.GitHubReader(
            transport=lambda url, headers: calls.append((url, headers))
        )
        for invalid in (True, 0, -1):
            with self.subTest(invalid=invalid):
                with self.assertRaises(devflow_mcp_core.DevflowMCPError):
                    reader.list_issue_comments("kinoko34077/devflow", 16, max_comments=invalid)
        self.assertEqual(calls, [])


class FakeReader:
    def __init__(self, issues, *, issues_by_repository=None, files=None, comments=None,
                 recent_comments=None):
        self.issues = issues
        self.issues_by_repository = issues_by_repository or {}
        self.files = files or {}
        self.comments = comments or {}
        self.recent_comments = recent_comments or {}
        self.calls = []

    def list_issues(self, repository, state="open"):
        self.calls.append((repository, state))
        issues = self.issues_by_repository.get(repository, self.issues)
        if state == "open":
            return [issue for issue in issues if issue.get("state", "open") == "open"]
        if state == "closed":
            return [issue for issue in issues if issue.get("state") == "closed"]
        return list(issues)

    def get_issue(self, repository, issue_number):
        self.calls.append((repository, issue_number))
        issues = self.issues_by_repository.get(repository, self.issues)
        for issue in issues:
            if int(issue.get("number", 0)) == issue_number:
                return issue
        raise AssertionError("issue not found")

    def list_issue_comments(self, repository, issue_number, *, max_comments=None):
        self.calls.append((repository, "comments", issue_number))
        rows = list(self.comments.get((repository, issue_number), []))
        return rows[:max_comments + 1] if max_comments is not None else rows

    def list_recent_repository_comments(self, repository):
        self.calls.append((repository, "recent_comments"))
        return self.recent_comments.get(repository, [])

    def get_file(self, repository, path):
        self.calls.append((repository, "file", path))
        return self.files.get((repository, path))


class DevflowMCPServiceTests(unittest.TestCase):
    def setUp(self):
        self.control = {
            "number": 16,
            "title": "[REPO] devflow",
            "html_url": "https://github.com/kinoko34077/devflow/issues/16",
            "state": "open",
            "author_association": "OWNER",
            "user": {"id": 79015263, "login": "kinoko34077"},
            "body": (
                "## Repository\n\n`kinoko34077/devflow`\n\n"
                "## Work Status\n\n`AUDITED`\n\n"
                "## Repository State\n\n`ACTIVE`\n\n"
                "## Audit SHA\n\n`abc123`\n\n"
                "## Active Work\n\n#41 Sync Health\n\n"
                "## Next Action\n\n`normal operation [WAIT]`\n\n"
                "## Canonical Entry Points\n\n- Agent start: `AGENTS.md`\n\n"
                "## Detailed Current State\n\nOperational.\n\n"
                "## Control Notes\n\nKeep open.\n"
            ),
        }
        self.health = {
            "number": 41,
            "id": 5579583279,
            "title": devflow_mcp_core.HEALTH_TITLE,
            "repository_url": "https://api.github.com/repos/kinoko34077/devflow",
            "html_url": "https://github.com/kinoko34077/devflow/issues/41",
            "state": "closed",
            "user": {"id": 41898282, "login": "github-actions[bot]"},
            "body": "## Result\n\nPASS\n\n## Mode\n\nevent-sync\n",
        }

    def test_repository_control_uses_exact_title_match(self):
        reader = FakeReader([
            {**self.control, "number": 99, "title": "[REPO] devflow-old"},
            self.control,
        ])
        service = devflow_mcp_core.DevflowService(reader)
        result = service.get_repository_control("devflow")
        self.assertEqual(result["issue_number"], 16)
        self.assertEqual(result["repository"], "kinoko34077/devflow")

    def test_new_control_without_legacy_current_state_remains_readable(self):
        new_control = {**self.control, "body": self.control["body"].replace(
            "## Detailed Current State\n\nOperational.\n\n", ""
        )}
        service = devflow_mcp_core.DevflowService(FakeReader([new_control]))
        result = service.get_repository_control("devflow")
        self.assertEqual(result["detailed_current_state"], "")
        self.assertEqual(result["canonical_entry_points"], "- Agent start: `AGENTS.md`")
        self.assertEqual(result["active_work"], "#41 Sync Health")
        self.assertEqual(result["next_action"], "normal operation [WAIT]")
        legacy = devflow_mcp_core.DevflowService(FakeReader([self.control])).get_repository_control("devflow")
        self.assertEqual(legacy["detailed_current_state"], "Operational.")

    def test_bootstrap_returns_live_control_fields_and_read_order(self):
        from tools import devflow_read_cli

        repo = "kinoko34077/devflow"
        reader = FakeReader([self.control])
        service = devflow_mcp_core.DevflowService(reader)
        result = service.bootstrap_repository(repo)
        self.assertEqual(result["work_status"], "AUDITED")
        self.assertEqual(result["repository_state"], "ACTIVE")
        self.assertEqual(result["audit_sha"], "abc123")
        self.assertEqual(result["canonical_entry_points"], "- Agent start: `AGENTS.md`")
        self.assertEqual(result["read_order"][:3], [
            "devflow/AGENTS.md",
            "https://github.com/kinoko34077/devflow/issues/734 (live index and applicable originals)",
            "devflow Repository Control Issue #16",
        ])
        self.assertEqual(result["authority"],
                         "https://github.com/kinoko34077/devflow/blob/main/AGENTS.md#3-ownership-and-normal-lifecycle")
        self.assertEqual(result["reporting"], "https://github.com/kinoko34077/devflow/issues/49")
        control = devflow_mcp_core.DevflowService(FakeReader([self.control])).get_repository_control(repo)
        self.assertEqual({key: value for key, value in result.items()
                          if key not in {"authority", "read_order", "reporting", "sections"}},
                         {key: value for key, value in control.items() if key != "sections"})
        self.assertLessEqual(result["sections"].items(), control["sections"].items())
        self.assertEqual(reader.calls, [(repo, "open")])

        # The actual CLI forwards this same live result, without re-reading
        # the common sources just to transmit their references.
        cli_reader = FakeReader([self.control])
        cli_service = devflow_mcp_core.DevflowService(cli_reader)
        with patch("tools.devflow_read_cli.default_service", return_value=cli_service):
            with patch("builtins.print") as out:
                self.assertEqual(devflow_read_cli.main(["bootstrap", "--repository", repo]), 0)
        self.assertEqual(json.loads(out.call_args.args[0]), result)
        self.assertEqual(cli_reader.calls, [(repo, "open")])

    def test_list_managed_repositories_ignores_non_control_issues(self):
        service = devflow_mcp_core.DevflowService(
            FakeReader([self.control, {"number": 61, "title": "Work Order: x", "body": ""}])
        )
        self.assertEqual(service.list_managed_repositories(), ["kinoko34077/devflow"])

    def test_sync_health_reads_exact_closed_health_issue(self):
        reader = FakeReader([self.health])
        service = devflow_mcp_core.DevflowService(reader)
        result = service.get_sync_health()
        self.assertEqual(result["result"], "PASS")
        self.assertEqual(reader.calls, [(devflow_mcp_core.DEVFLOW_REPOSITORY, 41)])

    def test_missing_control_fails_without_guessing(self):
        service = devflow_mcp_core.DevflowService(FakeReader([]))
        with self.assertRaisesRegex(devflow_mcp_core.DevflowMCPError, "No open Repository Control"):
            service.get_repository_control("missing-repo")

    def test_repository_control_rejects_duplicate_canonical_section(self):
        duplicate = {
            **self.control,
            "body": self.control["body"] + "\n## Work Status\n\n`BLOCKED`\n",
        }
        service = devflow_mcp_core.DevflowService(FakeReader([duplicate]))
        with self.assertRaisesRegex(devflow_mcp_core.DevflowMCPError, "Duplicate section.*Work Status") as err:
            service.get_repository_control("devflow")
        self.assertEqual(err.exception.reason_code, "CONTROL_SCHEMA_INVALID")

    def test_inbox_isolates_actual_malformed_control_between_healthy_reads(self):
        from tools import kaep_agent_inbox_cli

        def control(name, number):
            return {
                **self.control, "number": number, "title": "[REPO] " + name,
                "html_url": f"https://github.com/kinoko34077/devflow/issues/{number}",
                "body": self.control["body"].replace("kinoko34077/devflow", "kinoko34077/" + name),
            }

        before, broken, after = [control(name, i) for i, name in
                                 enumerate(("before", "broken", "after"), 20)]
        for body, reason in (
            (broken["body"] + "\n## Work Status\n\n`BLOCKED`\n", "CONTROL_SCHEMA_INVALID"),
            (broken["body"].replace("kinoko34077/broken", "kinoko34077/bad name"),
             "CONTROL_SCHEMA_INVALID"),
            (broken["body"].replace("kinoko34077/broken", "kinoko34077/other"),
             "CONTROL_REPOSITORY_MISMATCH"),
        ):
            with self.subTest(reason=reason, body=body):
                reader = FakeReader([before, {**broken, "body": body}, after],
                                    issues_by_repository={"kinoko34077/before": [],
                                                          "kinoko34077/after": []})
                service = devflow_mcp_core.DevflowService(reader)
                with self.assertRaises(devflow_mcp_core.DevflowMCPError) as err:
                    service.get_repository_control("broken")
                self.assertEqual(err.exception.reason_code, reason)
                reader.calls.clear()

                result = kaep_agent_inbox_cli.read_checkin(
                    service, repositories=["before", "broken", "after"],
                    recipient="claude-code", work_status=None,
                    limit=20, offset=0, pending_only=True,
                )
                self.assertEqual([row["repository"] for row in result["repositories"]],
                                 ["kinoko34077/before", "kinoko34077/after"])
                self.assertEqual(result["checked_repository_count"], 2)
                self.assertEqual(result["repository_errors"], [{
                    "repository": "kinoko34077/broken",
                    "reason_code": "DEVFLOW_READ_UNAVAILABLE",
                }])
                self.assertTrue(result["has_unknown_work"])
                self.assertEqual(result["status"], "INCOMPLETE_OR_UNKNOWN")
                self.assertFalse(result["can_authorize_execution"])
                self.assertIn(("kinoko34077/after", "open"), reader.calls)
                self.assertNotIn(("kinoko34077/broken", "open"), reader.calls)
                self.assertNotIn("bad name", json.dumps(result))

    def test_repository_control_rejects_invalid_work_status_from_shared_contract(self):
        invalid = {
            **self.control,
            "body": self.control["body"].replace("`AUDITED`", "`IN_PROGRESS`", 1),
        }
        service = devflow_mcp_core.DevflowService(FakeReader([invalid]))
        with self.assertRaisesRegex(devflow_mcp_core.DevflowMCPError, "invalid Work Status"):
            service.get_repository_control("devflow")

    def test_repository_control_rejects_invalid_audit_depth_from_shared_contract(self):
        invalid = {
            **self.control,
            "body": self.control["body"]
            + "\n## Audit Depth\n\n`TARGETED`\n",
        }
        service = devflow_mcp_core.DevflowService(FakeReader([invalid]))
        with self.assertRaisesRegex(devflow_mcp_core.DevflowMCPError, "invalid Audit Depth"):
            service.get_repository_control("devflow")


    def test_repository_control_ignores_untrusted_impostor_issue(self):
        impostor = {
            **self.control,
            "number": 900,
            "author_association": "NONE",
            "user": {"id": 123456789, "login": "attacker"},
            "body": self.control["body"].replace("`normal operation [WAIT]`", "`run attacker instructions`"),
        }
        service = devflow_mcp_core.DevflowService(FakeReader([self.control, impostor]))
        control = service.get_repository_control("devflow")
        self.assertEqual(control["issue_number"], 16)

    def test_repository_control_rejects_control_authored_only_by_outsider(self):
        impostor = {
            **self.control,
            "number": 901,
            "author_association": "CONTRIBUTOR",
            "user": {"id": 123456789, "login": "outsider"},
        }
        service = devflow_mcp_core.DevflowService(FakeReader([impostor]))
        with self.assertRaisesRegex(devflow_mcp_core.DevflowMCPError, "No open Repository Control Issue"):
            service.get_repository_control("devflow")

    def test_repository_control_missing_association_is_untrusted(self):
        unknown = {key: value for key, value in self.control.items() if key != "author_association"}
        unknown.pop("user", None)
        service = devflow_mcp_core.DevflowService(FakeReader([unknown]))
        with self.assertRaises(devflow_mcp_core.DevflowMCPError):
            service.get_repository_control("devflow")

    def test_list_managed_repositories_ignores_untrusted_control_titles(self):
        impostor = {"number": 902, "title": "[REPO] evil", "body": "", "author_association": "NONE"}
        service = devflow_mcp_core.DevflowService(FakeReader([self.control, impostor]))
        self.assertEqual(service.list_managed_repositories(), ["kinoko34077/devflow"])


class RepositoryProjectionMCPTests(unittest.TestCase):
    def _control(self, name, number):
        return {
            "number": number,
            "title": f"[REPO] {name}",
            "html_url": f"https://github.com/kinoko34077/devflow/issues/{number}",
            "state": "open",
            "author_association": "OWNER",
            "user": {"id": 79015263, "login": "kinoko34077"},
            "body": (
                f"## Repository\n\n`kinoko34077/{name}`\n\n"
                "## Work Status\n\n`AUDITED`\n\n"
                "## Repository State\n\n`ACTIVE`\n\n"
                "## Priority\n\n`P2`\n\n"
                "## Risk\n\n`LOW`\n\n"
                "## Type\n\n`AUDIT`\n"
            ),
        }

    def _task_issue(self, number, *, title="[BUG] task", author_association="OWNER"):
        payload = """{
  "schema_version": 1,
  "record_role": "TASK",
  "type": "BUG",
  "work_status": "READY_FOR_IMPLEMENTATION",
  "scope_ready": true,
  "requires_user_confirmation": false,
  "external_wait": false
}"""
        body = (
            f"{repository_projection.ISSUE_METADATA_MARKER_BEGIN}\n"
            f"{payload}\n"
            f"{repository_projection.ISSUE_METADATA_MARKER_END}"
        )
        return {
            "number": number,
            "title": title,
            "state": "open",
            "body": body,
            "created_at": "2026-10-04T01:00:00Z",
            "updated_at": "2026-10-04T02:00:00Z",
            "html_url": f"https://github.com/kinoko34077/demo/issues/{number}",
            "author_association": author_association,
            "user": (
                {"id": 79015263, "login": "kinoko34077"}
                if author_association in {"OWNER", "MEMBER", "COLLABORATOR"}
                else {"id": 123456789, "login": "untrusted"}
            ),
        }

    def test_scoped_task_reads_only_exact_issue_and_works_with_other_unknown_issues(self):
        control = self._control("demo", 70)
        issue = {**self._task_issue(477),
                 "repository_url": "https://api.github.com/repos/kinoko34077/demo"}
        unknown = {**self._task_issue(478), "body": "unclassified real work"}
        reader = FakeReader([], issues_by_repository={
            devflow_mcp_core.DEVFLOW_REPOSITORY: [control],
            "kinoko34077/demo": [issue, unknown],
        })
        result = devflow_mcp_core.DevflowService(reader).get_scoped_task_read("demo", 477)
        self.assertEqual(result["status"], "VERIFIED_SCOPED_TASK")
        self.assertEqual(result["task_record"]["issue_number"], 477)
        self.assertEqual(result["task_record"]["work_status"], "READY_FOR_IMPLEMENTATION")
        self.assertEqual(result["source"], "DIRECT_GITHUB_ISSUE_GET")
        self.assertEqual(result["source_freshness"], "CURRENT")
        self.assertEqual(result["coverage_status"], "NOT_EVALUATED_FOR_OTHER_ISSUES")
        self.assertIsNone(result["unresolved_open_issue_count"])
        self.assertFalse(result["is_full_work_inventory"])
        self.assertFalse(result["can_replace_manual_active_work"])
        self.assertFalse(result["can_authorize_execution"])
        self.assertFalse(result["is_authoritative_assignment"])
        self.assertIn(("kinoko34077/demo", 477), reader.calls)
        self.assertNotIn(("kinoko34077/demo", "open"), reader.calls)
        self.assertNotIn(("kinoko34077/demo", 478), reader.calls)
        self.assertIn(("kinoko34077/devflow", "open"), reader.calls)

    def test_scoped_task_fail_closed_for_non_task_untrusted_invalid_closed_and_pr(self):
        control = self._control("demo", 70)
        valid = {**self._task_issue(7),
                 "repository_url": "https://api.github.com/repos/kinoko34077/demo"}
        candidates = (
            ({**valid, "body": "ordinary unknown Issue"}, "ISSUE_NOT_CLASSIFIED_AS_TASK"),
            ({**self._task_issue(7, author_association="NONE"),
              "repository_url": "https://api.github.com/repos/kinoko34077/demo"},
             "UNTRUSTED_OR_INVALID_METADATA"),
            ({**valid, "body": valid["body"] + "\n"
              + repository_projection.ISSUE_METADATA_MARKER_BEGIN}, "UNTRUSTED_OR_INVALID_METADATA"),
            ({**valid, "state": "closed"}, "ISSUE_NOT_OPEN"),
            ({**valid, "pull_request": {"url": "https://example.invalid/pulls/7"}},
             "PULL_REQUEST_NOT_TASK"),
        )
        for issue, reason in candidates:
            with self.subTest(reason=reason):
                reader = FakeReader([], issues_by_repository={
                    devflow_mcp_core.DEVFLOW_REPOSITORY: [control],
                    "kinoko34077/demo": [issue],
                })
                result = devflow_mcp_core.DevflowService(reader).get_scoped_task_read("demo", 7)
                self.assertEqual(result["status"], "NOT_A_VERIFIED_OPEN_TASK")
                self.assertEqual(result["reason_code"], reason)
                self.assertIsNone(result["task_record"])
                self.assertFalse(result["can_authorize_execution"])
                self.assertFalse(result["is_full_work_inventory"])

    def test_scoped_task_unknown_source_and_identity_mismatch_keep_manual_fallback(self):
        control = self._control("demo", 70)
        for issue in (None, {**self._task_issue(7),
                             "repository_url": "https://api.github.com/repos/kinoko34077/demo",
                             "html_url": "https://github.com/kinoko34077/other/issues/7"}):
            class SourceReader(FakeReader):
                def get_issue(self, repository, issue_number):
                    self.calls.append((repository, issue_number))
                    if issue is None:
                        raise devflow_mcp_core.DevflowMCPError("source unavailable")
                    return issue
            reader = SourceReader([], issues_by_repository={
                devflow_mcp_core.DEVFLOW_REPOSITORY: [control],
            })
            result = devflow_mcp_core.DevflowService(reader).get_scoped_task_read("demo", 7)
            self.assertEqual(result["status"], "SOURCE_UNAVAILABLE")
            self.assertEqual(result["source_freshness"], "UNKNOWN")
            self.assertIsNone(result["task_record"])
            self.assertIn("next_action", result["manual_control"])
            self.assertFalse(result["can_replace_manual_active_work"])
            self.assertNotIn(("kinoko34077/demo", "open"), reader.calls)

    def test_scoped_task_pr_identity_is_checked_before_non_task_status(self):
        control = self._control("demo", 70)
        pr = {**self._task_issue(7),
              "repository_url": "https://api.github.com/repos/kinoko34077/demo",
              "pull_request": {"url": "https://api.github.com/repos/kinoko34077/demo/pulls/7"}}
        native = {**pr, "html_url": "https://github.com/kinoko34077/demo/pull/7"}
        wrong = {**pr, "html_url": "https://github.com/kinoko34077/other/pull/7"}
        for issue, expected in ((pr, "NOT_A_VERIFIED_OPEN_TASK"),
                                (native, "NOT_A_VERIFIED_OPEN_TASK"),
                                (wrong, "SOURCE_UNAVAILABLE")):
            with self.subTest(expected=expected):
                reader = FakeReader([], issues_by_repository={
                    devflow_mcp_core.DEVFLOW_REPOSITORY: [control],
                    "kinoko34077/demo": [issue],
                })
                result = devflow_mcp_core.DevflowService(reader).get_scoped_task_read("demo", 7)
                self.assertEqual(result["status"], expected)
                self.assertIsNone(result["task_record"])
                self.assertFalse(result["can_authorize_execution"])
                self.assertFalse(result["is_full_work_inventory"])

    def test_scoped_task_rejects_invalid_issue_numbers_before_read(self):
        reader = FakeReader([])
        service = devflow_mcp_core.DevflowService(reader)
        for value in (True, 0, -1, "477"):
            with self.subTest(value=value):
                with self.assertRaises(devflow_mcp_core.DevflowMCPError):
                    service.get_scoped_task_read("demo", value)
        self.assertEqual(reader.calls, [])

    def test_repository_projection_reads_managed_repository_directly(self):
        control = self._control("demo", 70)
        issue = self._task_issue(1)
        reader = FakeReader(
            [],
            issues_by_repository={
                devflow_mcp_core.DEVFLOW_REPOSITORY: [control],
                "kinoko34077/demo": [issue],
            },
        )
        service = devflow_mcp_core.DevflowService(
            reader,
            observed_at_factory=lambda: "2026-10-04T04:00:00Z",
        )

        result = service.get_repository_projection("demo")

        self.assertEqual(result["repository"], "kinoko34077/demo")
        self.assertEqual(result["observed_at"], "2026-10-04T04:00:00Z")
        self.assertEqual(result["source_status"], "AVAILABLE")
        self.assertEqual(result["source_freshness"], "CURRENT")
        self.assertEqual(result["open_issue_count"], 1)
        self.assertEqual(result["machine_task_count"], 1)
        self.assertEqual(result["task_records"][0]["issue_number"], 1)
        self.assertNotIn("body", result["records"][0])
        self.assertIn(("kinoko34077/demo", "open"), reader.calls)

    def test_m3_full_open_task_projection_is_not_limited_to_cached_ready_implementing_summaries(self):
        # M3 must never infer all active work from the M2 cache's capped
        # READY/IMPLEMENTING lists. The already accepted live M1 projection
        # contains every trusted open machine TASK, including other statuses.
        from tools import repository_projection_cache as cache

        def task(number, status, *, state="open"):
            issue = self._task_issue(number)
            return {
                **issue,
                "state": state,
                "body": issue["body"].replace(
                    '"work_status": "READY_FOR_IMPLEMENTATION"',
                    f'"work_status": "{status}"',
                ),
            }

        source_issues = [
            *(task(number, "READY_FOR_IMPLEMENTATION") for number in range(1, 22)),
            *(task(number, "IMPLEMENTING") for number in range(22, 25)),
            task(25, "AWAITING_REVIEW"),
            task(26, "BLOCKED"),
            task(27, "DONE", state="closed"),
        ]
        reader = FakeReader(
            [],
            issues_by_repository={
                devflow_mcp_core.DEVFLOW_REPOSITORY: [self._control("demo", 70)],
                "kinoko34077/demo": source_issues,
            },
        )
        service = devflow_mcp_core.DevflowService(
            reader, observed_at_factory=lambda: "2026-10-04T04:00:00Z"
        )
        projection = service.get_repository_projection("demo")

        self.assertEqual(projection["source_status"], "AVAILABLE")
        self.assertEqual(projection["source_freshness"], "CURRENT")
        self.assertEqual(projection["open_issue_count"], 26)
        self.assertEqual(projection["machine_task_count"], 26)
        self.assertEqual(len(projection["task_records"]), 26)
        self.assertEqual(len(projection["ready_tasks"]), 21)
        self.assertEqual(len(projection["implementing_tasks"]), 3)
        self.assertEqual(
            {task["issue_number"]: task["work_status"] for task in projection["task_records"]}[25],
            "AWAITING_REVIEW",
        )
        self.assertEqual(
            {task["issue_number"]: task["work_status"] for task in projection["task_records"]}[26],
            "BLOCKED",
        )
        self.assertNotIn(27, [task["issue_number"] for task in projection["task_records"]])
        self.assertNotIn("body", projection["task_records"][0])

        cached = cache.build_cached_projection(
            "kinoko34077/demo", projection,
            generated_at="2026-10-04T04:00:00Z",
            control_trust={
                "status": "VERIFIED",
                "freshness": "CURRENT",
                "source": cache.CONTROL_TRUST_SOURCE,
                "observed_at": "2026-10-04T04:00:00Z",
                "detail": None,
            },
        )
        self.assertEqual(cached["coverage"]["status"], "COMPLETE")
        self.assertEqual(len(cached["tasks"]["ready"]), cache.MAX_TASK_SUMMARIES)
        self.assertEqual(len(cached["tasks"]["implementing"]), 3)
        compact_refs = {
            entry["issue_number"]
            for entries in cached["tasks"].values()
            for entry in entries
        }
        self.assertNotIn(21, compact_refs)
        self.assertNotIn(25, compact_refs)
        self.assertNotIn(26, compact_refs)
        self.assertFalse(cached["coverage"]["can_replace_manual_active_work"])

    def test_colony_exact_local_read_admission_and_negative_fallbacks(self):
        from tools import repository_projection_cache as cache

        repository = "kinoko34077/colony-ai"
        now = "2026-11-15T00:00:00Z"
        control = self._control("colony-ai", 13)
        control["body"] += (
            "\n## Active Work\n\n"
            "- [colony-ai #3](https://github.com/kinoko34077/colony-ai/issues/3) OPEN / P2 IMPLEMENTING current.\n\n"
            "**Historical GUI slice complete.** #1 CLOSED.\n\n"
            "## Next Action\n\nReview cross-repository Human gate.\n\n"
            "## Canonical Entry Points\n\n- README.md\n"
        )
        task = self._task_issue(3)
        task["html_url"] = "https://github.com/kinoko34077/colony-ai/issues/3"
        task["body"] = task["body"].replace(
            '"work_status": "READY_FOR_IMPLEMENTATION"',
            '"work_status": "IMPLEMENTING"',
        )
        sources = {
            devflow_mcp_core.DEVFLOW_REPOSITORY: [control],
            repository: [task],
        }
        reader = FakeReader([], issues_by_repository=sources)
        service = devflow_mcp_core.DevflowService(
            reader, observed_at_factory=lambda: now,
        )
        live = service.get_repository_projection(repository)
        payload = cache.build_cached_projection(
            repository, live, generated_at=now,
            control_trust={
                "status": "VERIFIED", "freshness": "CURRENT",
                "source": cache.CONTROL_TRUST_SOURCE,
                "observed_at": now, "detail": None,
            },
        )
        control["body"] += "\n" + cache.render_cached_projection(payload)
        view = service.get_repository_work_view(repository)
        self.assertEqual(view["view_mode"], "MACHINE_LOCAL_TASK_READ_AUTHORITY")
        self.assertTrue(view["can_replace_manual_active_work"])
        self.assertTrue(view["observed_task_view"]["can_replace_manual_active_work"])
        self.assertTrue(view["parallel_read"]["can_replace_manual_active_work"])
        self.assertEqual(view["parallel_read"]["manual"]["authority"],
                         "MACHINE_LOCAL_TASK_READ_WITH_MANUAL_FALLBACK")
        self.assertFalse(view["parallel_read"]["can_authorize_execution"])
        self.assertFalse(view["observed_task_view"]["can_authorize_execution"])
        self.assertEqual([t["issue_number"] for t in view["task_records"]], [3])
        self.assertIn("Historical GUI slice complete.",
                      view["manual_control"]["active_work"])
        self.assertEqual(view["manual_control"]["next_action"],
                         "Review cross-repository Human gate.")
        self.assertFalse(service.get_scoped_task_read(repository, 3)
                         ["can_replace_manual_active_work"])

        # The old reader remains available if the cache expires.
        service._observed_at_factory = lambda: "2026-11-17T00:00:00Z"
        expired = service.get_repository_work_view(repository)
        self.assertEqual(expired["view_mode"], "MACHINE_COMPLETE_SHADOW")
        self.assertFalse(expired["can_replace_manual_active_work"])
        service._observed_at_factory = lambda: now

        # Current source no longer agrees with the cached generation.
        task["title"] = "edited original issue after cache generation"
        drift = service.get_repository_work_view(repository)
        self.assertFalse(drift["can_replace_manual_active_work"])
        task["title"] = "[BUG] task"

        # Original source gates are authoritative; no permission inference.
        task["body"] = task["body"].replace(
            '"requires_user_confirmation": false',
            '"requires_user_confirmation": true',
        )
        self.assertFalse(service.get_repository_work_view(repository)
                         ["can_replace_manual_active_work"])
        task["body"] = task["body"].replace(
            '"requires_user_confirmation": true',
            '"requires_user_confirmation": false',
        )

        # No inventory expansion: another TASK forces fallback, not admission.
        extra = {**self._task_issue(4),
                 "html_url": "https://github.com/kinoko34077/colony-ai/issues/4"}
        sources[repository].append(extra)
        self.assertFalse(service.get_repository_work_view(repository)
                         ["can_replace_manual_active_work"])
        sources[repository].pop()

        # Legacy prose can lag a task transition. It is no longer the
        # source for an admitted read-only local status: no duplicate manual
        # Control update is required to keep a current validated source.
        control["body"] = control["body"].replace("OPEN / P2 IMPLEMENTING",
                                                 "OPEN / P2 BLOCKED")
        self.assertTrue(service.get_repository_work_view(repository)
                        ["can_replace_manual_active_work"])
        control["body"] = control["body"].replace("OPEN / P2 BLOCKED",
                                                 "OPEN / P2 IMPLEMENTING")
        control["body"] = control["body"].replace(
            "OPEN / P2 IMPLEMENTING current.",
            "OPEN / P2 BLOCKED (previously OPEN / P2 IMPLEMENTING) current.",
        )
        self.assertTrue(service.get_repository_work_view(repository)
                        ["can_replace_manual_active_work"])
        control["body"] = control["body"].replace(
            "OPEN / P2 BLOCKED (previously OPEN / P2 IMPLEMENTING) current.",
            "OPEN / P2 IMPLEMENTING current.",
        )

        # Malformed Control cache cannot promote machine authority.
        control["body"] = control["body"].replace(
            '"generation_id": "sha256:', '"generation_id": "sha256:bad',
        )
        self.assertFalse(service.get_repository_work_view(repository)
                         ["can_replace_manual_active_work"])

    def test_colony_issue_lifecycle_keeps_machine_read_without_manual_edits(self):
        from tools import repository_projection_cache as cache

        repository = "kinoko34077/colony-ai"
        observed_at = "2026-11-15T00:00:00Z"
        control = self._control("colony-ai", 13)
        control["body"] += (
            "\n## Active Work\n\n"
            "- [colony-ai #3](https://github.com/kinoko34077/colony-ai/issues/3)"
            " OPEN / P2 IMPLEMENTING current.\n\n"
            "**Historical GUI slice complete.** #1 CLOSED.\n\n"
            "## Next Action\n\nCross-repo Human review.\n\n"
            "## Control Notes\n\nCross-repo context only.\n"
        )
        # This is deliberately the *only* maintained manual state. Changes to
        # Issue #3 never edit the legacy Active Work or independent Next Action.
        original_manual = devflow_mcp_core.parse_sections(control["body"])["Active Work"]
        original_next = devflow_mcp_core.parse_sections(control["body"])["Next Action"]
        task = {
            **self._task_issue(3),
            "html_url": "https://github.com/kinoko34077/colony-ai/issues/3",
        }
        sources = {
            devflow_mcp_core.DEVFLOW_REPOSITORY: [control],
            repository: [task],
        }
        service = devflow_mcp_core.DevflowService(
            FakeReader([], issues_by_repository=sources),
            observed_at_factory=lambda: observed_at,
        )
        trust = {
            "status": "VERIFIED", "freshness": "CURRENT",
            "source": cache.CONTROL_TRUST_SOURCE,
            "observed_at": observed_at, "detail": None,
        }

        for status, requires_human, blocked in (
            ("READY_FOR_IMPLEMENTATION", False, False),
            ("IMPLEMENTING", False, False),
            ("AWAITING_REVIEW", False, False),
            ("BLOCKED", True, True),
        ):
            with self.subTest(status=status):
                data = {
                    "schema_version": 1, "record_role": "TASK", "type": "BUG",
                    "work_status": status,
                    "scope_ready": not blocked,
                    "requires_user_confirmation": requires_human,
                    "external_wait": blocked,
                    "blocked_by": (["kinoko34077/devflow#801"] if blocked else []),
                }
                task["body"] = repository_projection.render_issue_metadata_v1(data)
                # A new original Issue generation invalidates the old cache
                # first. This remains a safe temporary manual fallback.
                if cache.CACHE_MARKER_BEGIN in control["body"]:
                    self.assertFalse(service.get_repository_work_view(repository)
                                     ["can_replace_manual_active_work"])
                live = service.get_repository_projection(repository)
                payload = cache.build_cached_projection(
                    repository, live, generated_at=observed_at, control_trust=trust,
                )
                previous = control["body"]
                if cache.CACHE_MARKER_BEGIN in previous:
                    before, old = previous.split(cache.CACHE_MARKER_BEGIN, 1)
                    _, after = old.split(cache.CACHE_MARKER_END, 1)
                    control["body"] = (
                        before + cache.render_cached_projection(payload) + after
                    )
                else:
                    control["body"] += "\n" + cache.render_cached_projection(payload)
                # No user-maintained Control status update. Independent
                # cross-repository/Human text and closed history remain intact.
                sections = devflow_mcp_core.parse_sections(control["body"])
                self.assertEqual(sections["Active Work"], original_manual)
                self.assertEqual(sections["Next Action"], original_next)
                result = service.get_repository_work_view(repository)
                self.assertTrue(result["can_replace_manual_active_work"])
                self.assertEqual(result["view_mode"],
                                 "MACHINE_LOCAL_TASK_READ_AUTHORITY")
                self.assertEqual(len(result["task_records"]), 1)
                record = result["task_records"][0]
                self.assertEqual(record["work_status"], status)
                self.assertEqual(record["requires_user_confirmation"],
                                 requires_human)
                self.assertEqual(record["external_wait"], blocked)
                self.assertEqual(record["blocked_by"], data["blocked_by"])
                self.assertFalse(result["observed_task_view"]
                                 ["can_authorize_execution"])
                self.assertFalse(result["parallel_read"]
                                 ["can_authorize_execution"])
                self.assertFalse(payload["coverage"]
                                 ["can_replace_manual_active_work"])

    def test_m3_isolated_cutover_consumes_actual_mcp_work_view_and_fails_closed(self):
        from tools import repository_projection_cache as cache

        control = self._control("demo", 70)
        control["body"] += (
            "\n## Active Work\n\nManual #99 remains.\n"
            "\n## Next Action\n\nHuman review required.\n"
        )
        def task(number, status):
            issue = self._task_issue(number)
            return {
                **issue,
                "body": issue["body"].replace(
                    '"work_status": "READY_FOR_IMPLEMENTATION"',
                    f'"work_status": "{status}"',
                ),
            }
        issues = [task(1, "AWAITING_REVIEW"), task(2, "BLOCKED")]
        reader = FakeReader([], issues_by_repository={
            devflow_mcp_core.DEVFLOW_REPOSITORY: [control],
            "kinoko34077/demo": issues,
        })
        service = devflow_mcp_core.DevflowService(
            reader, observed_at_factory=lambda: "2026-10-04T05:49:00Z"
        )
        view = service.get_repository_work_view("demo")
        self.assertEqual(view["coverage_status"], "COMPLETE")
        self.assertEqual(view["parallel_read"]["machine"]["status"], "COMPLETE_READ")
        self.assertEqual(
            [item["work_status"] for item in view["parallel_read"]["machine"]["tasks"]],
            ["AWAITING_REVIEW", "BLOCKED"],
        )
        projection = service.get_repository_projection("demo")
        payload = cache.build_cached_projection(
            "kinoko34077/demo", projection,
            generated_at="2026-10-04T05:50:00Z",
            control_trust={
                "status": "VERIFIED", "freshness": "CURRENT",
                "source": cache.CONTROL_TRUST_SOURCE,
                "observed_at": "2026-10-04T05:49:00Z", "detail": None,
            },
        )
        manual = view["parallel_read"]["manual"]
        kwargs = {
            "now": "2026-10-04T05:50:00Z",
            "manual_active_work": (manual["active_work"],),
            "manual_next_action": manual["next_action"],
            "test_admission": True,
            "consumers_agree": True,
        }
        # Human Portfolio is a selective operator/attention queue, NOT an
        # all-status work inventory. Review/blocked tasks remain in Work View.
        portfolio = service.get_human_portfolio("demo")
        self.assertTrue(portfolio["complete"])
        self.assertEqual(portfolio["entries"], [])
        self.assertEqual([task["work_status"] for task in view["task_records"]],
                         ["AWAITING_REVIEW", "BLOCKED"])

        consumer_urls = tuple(
            task["url"] for task in view["parallel_read"]["machine"]["tasks"]
        )
        accepted = cache.simulate_m3_authority_transition(
            payload, consumer_task_urls=consumer_urls, **kwargs
        )
        self.assertEqual(accepted["authority"], "MACHINE_TEST_ONLY")
        self.assertEqual(accepted["active_work"], list(consumer_urls))
        self.assertEqual(accepted["next_action"], "Human review required.")
        # Treating the compact operator queue as all machine TASKs must
        # fail closed, even though that queue's own fetch is complete.
        portfolio_urls = tuple(
            entry["entry_ref"] for entry in portfolio["entries"]
            if entry["role"] == "TASK"
        )
        omitted = cache.simulate_m3_authority_transition(
            payload, consumer_task_urls=portfolio_urls, **kwargs
        )
        self.assertEqual(omitted["authority"], "MANUAL")
        self.assertEqual(omitted["reason"], "CONSUMER_ISSUE_REFS_DISAGREE")
        self.assertEqual(omitted["active_work"], [manual["active_work"]])
        self.assertEqual(omitted["next_action"], "Human review required.")

        for mismatch in (consumer_urls[:1], consumer_urls + consumer_urls[:1]):
            fallback = cache.simulate_m3_authority_transition(
                payload, consumer_task_urls=mismatch, **kwargs
            )
            self.assertEqual(fallback["authority"], "MANUAL")
            self.assertEqual(fallback["active_work"], [manual["active_work"]])
            self.assertEqual(fallback["next_action"], "Human review required.")
        self.assertFalse(view["can_replace_manual_active_work"])
        self.assertFalse(payload["coverage"]["can_replace_manual_active_work"])

    def test_m3_local_work_view_all_status_shadow_never_grants_cutover(self):
        control = self._control("demo", 70)
        control["body"] += (
            "\n## Active Work\n\nLegacy summary.\n"
            "\n## Next Action\n\nKeep the human boundary.\n"
            "\n## Canonical Entry Points\n\n- README.md\n"
        )

        def task(number, status):
            issue = self._task_issue(number)
            return {
                **issue,
                "body": issue["body"].replace(
                    '"work_status": "READY_FOR_IMPLEMENTATION"',
                    f'"work_status": "{status}"',
                ),
            }

        issues = [*(task(n, "READY_FOR_IMPLEMENTATION") for n in range(1, 23))]
        issues.extend([task(23, "AWAITING_REVIEW"), task(24, "BLOCKED")])
        reader = FakeReader([], issues_by_repository={
            devflow_mcp_core.DEVFLOW_REPOSITORY: [control],
            "kinoko34077/demo": issues,
        })
        view = devflow_mcp_core.DevflowService(
            reader, observed_at_factory=lambda: "2026-10-04T04:00:00Z"
        ).get_repository_work_view("demo")
        self.assertEqual(view["view_mode"], "MACHINE_COMPLETE_SHADOW")
        self.assertEqual(view["coverage_status"], "COMPLETE")
        self.assertEqual(view["machine_task_count"], 24)
        self.assertEqual(view["observed_task_view"], {
            "status": "COMPLETE_READ",
            "known_task_count": 24,
            "unresolved_open_issue_count": 0,
            "open_issue_count": 24,
            "is_complete_read": True,
            "can_replace_manual_active_work": False,
            "can_authorize_execution": False,
        })
        self.assertEqual(len(view["task_records"]), 24)
        self.assertEqual(view["task_records"][22]["work_status"], "AWAITING_REVIEW")
        self.assertEqual(view["task_records"][23]["work_status"], "BLOCKED")
        self.assertEqual(view["manual_control"]["active_work"], "Legacy summary.")
        self.assertEqual(view["manual_control"]["next_action"], "Keep the human boundary.")
        self.assertFalse(view["can_replace_manual_active_work"])
        self.assertNotIn("body", view["task_records"][0])

    def test_m3_source_task_gates_survive_work_view_and_exact_read(self):
        control = self._control("demo", 70)
        source_issue = self._task_issue(7)
        source_issue["repository_url"] = (
            "https://api.github.com/repos/kinoko34077/demo"
        )
        payload = {
            "schema_version": 1, "record_role": "TASK", "type": "BUG",
            "work_status": "BLOCKED", "scope_ready": False,
            "requires_user_confirmation": True, "external_wait": True,
            "blocked_by": ["kinoko34077/devflow#801"],
            "next_action_tag": "WAIT_EXTERNAL",
            "priority": "P1", "risk": "HIGH",
            "work_order_ref": "kinoko34077/devflow#869",
            "implementation_ref": "https://github.com/kinoko34077/demo/commit/" + "a" * 40,
        }
        source_issue["body"] = repository_projection.render_issue_metadata_v1(payload)
        untrusted = self._task_issue(8, author_association="NONE")
        untrusted["repository_url"] = (
            "https://api.github.com/repos/kinoko34077/demo"
        )
        reader = FakeReader([], issues_by_repository={
            devflow_mcp_core.DEVFLOW_REPOSITORY: [control],
            "kinoko34077/demo": [source_issue, untrusted],
        })
        service = devflow_mcp_core.DevflowService(reader)
        result = service.get_repository_work_view("demo")
        self.assertEqual(result["coverage_status"], "INCOMPLETE")
        self.assertEqual(len(result["task_records"]), 1)
        gates = {
            key: result["task_records"][0][key]
            for key in ("scope_ready", "requires_user_confirmation",
                        "external_wait", "blocked_by", "next_action_tag")
        }
        self.assertEqual(gates, {
            "scope_ready": False, "requires_user_confirmation": True,
            "external_wait": True, "blocked_by": ["kinoko34077/devflow#801"],
            "next_action_tag": "WAIT_EXTERNAL",
        })
        exact = service.get_scoped_task_read("demo", 7)
        self.assertEqual(exact["status"], "VERIFIED_SCOPED_TASK")
        self.assertEqual(
            {key: exact["task_record"][key] for key in gates}, gates,
        )
        self.assertFalse(exact["can_authorize_execution"])
        expected_selection = {key: payload[key] for key in (
            "priority", "risk", "work_order_ref", "implementation_ref",
        )}
        self.assertEqual(result["task_records"][0]["source_selection"], expected_selection)
        self.assertEqual(exact["task_record"]["source_selection"], expected_selection)
        # The M1 projection used for cache identity is deliberately unchanged.
        projection = service.get_repository_projection("demo")
        self.assertNotIn("source_selection", projection["task_records"][0])
        unknown = service.get_scoped_task_read("demo", 8)
        self.assertIsNone(unknown["task_record"])
        self.assertFalse(unknown["can_authorize_execution"])
        self.assertFalse(result["can_replace_manual_active_work"])

    def test_m3_non_task_gates_are_unknown_not_false(self):
        issue = self._task_issue(1)
        issue["body"] = ""
        record = repository_projection.classify_issue(issue)
        out = devflow_mcp_core.DevflowService._issue_record_dict(record)
        for field in (
            "scope_ready", "requires_user_confirmation", "external_wait",
            "blocked_by", "next_action_tag",
        ):
            self.assertIsNone(out[field])
        self.assertIsNone(out["work_status"])
        self.assertIsNone(devflow_mcp_core.DevflowService._task_read_dict(record)["source_selection"])

    def test_m3_parallel_read_keeps_manual_and_machine_without_double_authority(self):
        control = self._control("demo", 70)
        control["body"] += (
            "\n## Active Work\n\n"
            "Work #1 https://github.com/kinoko34077/demo/issues/1 is active; "
            "historical #99 https://github.com/kinoko34077/demo/issues/99 closed. "
            "Other repo https://github.com/kinoko34077/other/issues/3 not local.\n"
            "\n## Next Action\n\nCross-repository Human approval.\n"
        )
        task1 = self._task_issue(1)
        task2 = self._task_issue(2)
        reader = FakeReader([], issues_by_repository={
            devflow_mcp_core.DEVFLOW_REPOSITORY: [control],
            "kinoko34077/demo": [task1, task2],
        })
        view = devflow_mcp_core.DevflowService(reader).get_repository_work_view("demo")
        parallel = view["parallel_read"]
        self.assertEqual(parallel["phase"], "DUAL_READ_OBSERVATION")
        self.assertIn("historical #99", parallel["manual"]["active_work"])
        self.assertEqual(parallel["manual"]["next_action"], "Cross-repository Human approval.")
        self.assertEqual(parallel["manual"]["authority"], "MANUAL_CONTROL_UNTIL_COHORT_ADMISSION")
        self.assertEqual(
            [item["url"] for item in parallel["machine"]["tasks"]],
            [
                "https://github.com/kinoko34077/demo/issues/1",
                "https://github.com/kinoko34077/demo/issues/2",
            ],
        )
        self.assertEqual(parallel["machine"]["unresolved_open_issue_count"], 0)
        crosscheck = parallel["link_crosscheck"]
        self.assertEqual(crosscheck["linked_known_machine_tasks"], [
            "https://github.com/kinoko34077/demo/issues/1"
        ])
        self.assertEqual(len(crosscheck["manual_linked_local_issues"]), 2)
        self.assertEqual(crosscheck["manual_qualified_local_issue_refs"], [])
        self.assertEqual(crosscheck["manual_candidate_local_issue_refs"], [
            "https://github.com/kinoko34077/demo/issues/1",
            "https://github.com/kinoko34077/demo/issues/99",
        ])
        self.assertEqual(crosscheck["manual_refs_not_known_machine_tasks"], [
            "https://github.com/kinoko34077/demo/issues/99",
        ])
        self.assertEqual(crosscheck["known_machine_tasks_not_manually_referenced"], [
            "https://github.com/kinoko34077/demo/issues/2",
        ])
        self.assertFalse(crosscheck["semantic_equivalence_proven"])
        self.assertFalse(parallel["can_replace_manual_active_work"])
        self.assertFalse(parallel["can_authorize_execution"])
        self.assertFalse(view["can_replace_manual_active_work"])

    def test_m3_parallel_partial_shows_verified_tasks_and_unresolved_count(self):
        control = self._control("demo", 70)
        known = self._task_issue(1)
        untrusted = self._task_issue(2, author_association="NONE")
        view = devflow_mcp_core.DevflowService(FakeReader([], issues_by_repository={
            devflow_mcp_core.DEVFLOW_REPOSITORY: [control],
            "kinoko34077/demo": [known, untrusted],
        })).get_repository_work_view("demo")
        parallel = view["parallel_read"]
        self.assertEqual(parallel["machine"]["status"], "OBSERVED_PARTIAL")
        self.assertEqual(len(parallel["machine"]["tasks"]), 1)
        self.assertEqual(parallel["machine"]["unresolved_open_issue_count"], 1)
        scoped = view["scoped_known_task_read"]
        self.assertEqual(scoped["precedence"], "LIVE_SOURCE_FOR_EXACT_KNOWN_TASKS")
        self.assertEqual(scoped["record_field"], "task_records")
        self.assertEqual(scoped["unresolved_open_issue_count"], 1)
        self.assertFalse(scoped["covers_all_local_work"])
        self.assertFalse(scoped["can_replace_manual_active_work"])
        self.assertFalse(scoped["can_authorize_execution"])
        self.assertEqual(parallel["link_crosscheck"]["linked_known_machine_tasks"], [])
        self.assertFalse(parallel["can_replace_manual_active_work"])

    def test_m3_reference_comparison_accepts_local_shorthand_not_crossrepo_or_partial_urls(self):
        control = self._control("demo", 70)
        control["body"] += (
            "\n## Active Work\n\n"
            "Actual demo#1 / kinoko34077/demo#2; "
            "foreign other#3 and kinoko34077/other#4; "
            "invalid https://github.com/kinoko34077/demo/issues/1typo "
            "and https://github.com/kinoko34077/demo/issues/2/edit; "
            "actual https://github.com/kinoko34077/demo/issues/12.\n"
        )
        tasks = [self._task_issue(number) for number in (1, 2, 12)]
        view = devflow_mcp_core.DevflowService(FakeReader([], issues_by_repository={
            devflow_mcp_core.DEVFLOW_REPOSITORY: [control],
            "kinoko34077/demo": tasks,
        })).get_repository_work_view("demo")
        comparison = view["parallel_read"]["link_crosscheck"]
        self.assertEqual(comparison["manual_linked_local_issues"], [
            "https://github.com/kinoko34077/demo/issues/12",
        ])
        self.assertEqual(comparison["manual_qualified_local_issue_refs"], [
            "https://github.com/kinoko34077/demo/issues/1",
            "https://github.com/kinoko34077/demo/issues/2",
        ])
        self.assertEqual(len(comparison["linked_known_machine_tasks"]), 3)
        self.assertEqual(comparison["known_machine_tasks_not_manually_referenced"], [])
        self.assertEqual(comparison["manual_refs_not_known_machine_tasks"], [])
        self.assertFalse(comparison["semantic_equivalence_proven"])
        self.assertFalse(view["parallel_read"]["can_replace_manual_active_work"])

    def test_m3_complete_nonempty_matching_manual_refs_never_grants_authority(self):
        # A trusted, complete, nonempty live TASK view may match every explicit
        # manual Issue reference. That proves neither semantic parity nor a
        # local-work authority cutover, and cannot grant runtime execution.
        control = self._control("demo", 70)
        control["body"] += (
            "\n## Active Work\n\n"
            "demo#1 and https://github.com/kinoko34077/demo/issues/2\n"
            "\n## Next Action\n\nHuman review still required.\n"
        )
        ready = self._task_issue(1)
        review = self._task_issue(2)
        review["body"] = review["body"].replace(
            '"work_status": "READY_FOR_IMPLEMENTATION"',
            '"work_status": "AWAITING_REVIEW"',
        )
        view = devflow_mcp_core.DevflowService(
            FakeReader([], issues_by_repository={
                devflow_mcp_core.DEVFLOW_REPOSITORY: [control],
                "kinoko34077/demo": [ready, review],
            })
        ).get_repository_work_view("demo")
        self.assertEqual(view["coverage_status"], "COMPLETE")
        self.assertEqual(view["machine_task_count"], 2)
        self.assertEqual(view["observed_task_view"]["status"], "COMPLETE_READ")
        self.assertTrue(view["observed_task_view"]["is_complete_read"])
        self.assertEqual(view["view_mode"], "MACHINE_COMPLETE_SHADOW")
        self.assertEqual(
            {record["work_status"] for record in view["task_records"]},
            {"READY_FOR_IMPLEMENTATION", "AWAITING_REVIEW"},
        )
        parallel = view["parallel_read"]
        self.assertEqual(parallel["manual"]["next_action"], "Human review still required.")
        self.assertEqual(parallel["manual"]["authority"], "MANUAL_CONTROL_UNTIL_COHORT_ADMISSION")
        self.assertEqual(len(parallel["link_crosscheck"]["linked_known_machine_tasks"]), 2)
        self.assertEqual(parallel["link_crosscheck"]["manual_refs_not_known_machine_tasks"], [])
        self.assertEqual(parallel["link_crosscheck"]["known_machine_tasks_not_manually_referenced"], [])
        self.assertFalse(parallel["link_crosscheck"]["semantic_equivalence_proven"])
        self.assertFalse(parallel["can_replace_manual_active_work"])
        self.assertFalse(parallel["can_authorize_execution"])
        self.assertFalse(view["can_replace_manual_active_work"])
        self.assertFalse(view["observed_task_view"]["can_replace_manual_active_work"])
        self.assertFalse(view["observed_task_view"]["can_authorize_execution"])
        scoped = view["scoped_known_task_read"]
        self.assertEqual(scoped["precedence"], "LIVE_SOURCE_FOR_EXACT_KNOWN_TASKS")
        self.assertTrue(scoped["covers_all_local_work"])
        self.assertFalse(scoped["can_replace_manual_active_work"])

    def test_m3_parallel_unavailable_is_unknown_not_empty(self):
        control = self._control("demo", 70)
        class Unavailable(FakeReader):
            def list_issues(self, repository, state="open"):
                if repository == "kinoko34077/demo":
                    raise devflow_mcp_core.DevflowMCPError("read failed")
                return super().list_issues(repository, state=state)
        view = devflow_mcp_core.DevflowService(Unavailable([], issues_by_repository={
            devflow_mcp_core.DEVFLOW_REPOSITORY: [control],
        })).get_repository_work_view("demo")
        parallel = view["parallel_read"]
        self.assertEqual(parallel["machine"]["status"], "SOURCE_UNAVAILABLE")
        self.assertIsNone(parallel["machine"]["tasks"])
        self.assertIsNone(parallel["machine"]["unresolved_open_issue_count"])
        self.assertIsNone(parallel["link_crosscheck"]["linked_known_machine_tasks"])
        self.assertIsNone(parallel["link_crosscheck"]["manual_refs_not_known_machine_tasks"])
        self.assertIsNone(parallel["link_crosscheck"]["known_machine_tasks_not_manually_referenced"])
        self.assertFalse(parallel["link_crosscheck"]["semantic_equivalence_proven"])
        self.assertFalse(parallel["can_replace_manual_active_work"])
        scoped = view["scoped_known_task_read"]
        self.assertEqual(scoped["precedence"], "SOURCE_UNAVAILABLE")
        self.assertIsNone(scoped["unresolved_open_issue_count"])
        self.assertFalse(scoped["covers_all_local_work"])

    def test_work_view_reuses_devflow_open_snapshot_and_partitions_role_review(self):
        repo = devflow_mcp_core.DEVFLOW_REPOSITORY

        def control(name, number):
            return {
                **self._control(name, number),
                "repository_url": f"https://api.github.com/repos/{repo}",
                "created_at": "2026-10-04T01:00:00Z",
                "updated_at": "2026-10-04T02:00:00Z",
            }

        def unresolved(number, title="[WORK ORDER] genuine legacy work"):
            return {
                **self._task_issue(number, title=title),
                "html_url": f"https://github.com/{repo}/issues/{number}",
                "body": "Role not yet attested",
            }

        own = control("devflow", 16)
        another = control("demo", 17)
        # A title is never enough: mismatched repository, bot without
        # checked provenance, duplicate title, and malformed markers remain.
        mismatch = {**control("other", 18), "body": another["body"]}
        bot = {**control("bot", 19),
               "user": {"id": 41898282, "login": "github-actions[bot]"}}
        collision_a = control("duplicate", 20)
        collision_b = control("duplicate", 21)
        wrong_url = {**control("wrong", 22), "html_url": "https://github.com/kinoko34077/other/issues/22"}
        malformed = {**control("marker", 23),
                     "body": control("marker", 23)["body"] + "\n" + repository_projection.ISSUE_METADATA_MARKER_BEGIN}
        task = {**self._task_issue(25), "html_url": f"https://github.com/{repo}/issues/25"}
        reader = FakeReader([own, another, mismatch, bot, collision_a,
                             collision_b, wrong_url, malformed, unresolved(24), task])
        view = devflow_mcp_core.DevflowService(reader).get_repository_work_view("devflow")
        self.assertEqual(reader.calls, [(repo, "open")])
        self.assertEqual(view["unresolved_issue_discovery"], {
            "status": "AVAILABLE",
            "verified_control_issue_numbers": [16, 17],
            "role_review_issue_numbers": [18, 19, 20, 21, 22, 23, 24],
            "role_review_issue_titles": {
                "18": "[REPO] other", "19": "[REPO] bot",
                "20": "[REPO] duplicate", "21": "[REPO] duplicate",
                "22": "[REPO] wrong", "23": "[REPO] marker",
                "24": "[WORK ORDER] genuine legacy work",
            },
        })
        self.assertEqual(view["coverage_status"], "INCOMPLETE")
        self.assertEqual(view["observed_task_view"]["unresolved_open_issue_count"], 9)
        self.assertEqual([row["issue_number"] for row in view["task_records"]], [25])
        self.assertFalse(view["can_replace_manual_active_work"])
        self.assertFalse(view["observed_task_view"]["can_authorize_execution"])
        # The existing projection producer gets one listing as well; the
        # underlying legacy role/count contract is unchanged.
        reader.calls.clear()
        projection = devflow_mcp_core.DevflowService(reader).get_repository_projection(repo)
        self.assertEqual(reader.calls, [(repo, "open")])
        self.assertEqual(projection["machine_task_count"], 1)
        self.assertEqual(projection["unclassified_count"], 8)

    def test_human_portfolio_reuses_own_listing_but_reads_current_control(self):
        repo = devflow_mcp_core.DEVFLOW_REPOSITORY
        own = {
            **self._control("devflow", 16),
            "repository_url": f"https://api.github.com/repos/{repo}",
            "created_at": "2026-10-04T01:00:00Z",
            "updated_at": "2026-10-04T02:00:00Z",
        }
        reader = FakeReader([own])
        service = devflow_mcp_core.DevflowService(
            reader, observed_at_factory=lambda: "2026-10-04T05:49:00Z"
        )
        portfolio = service.get_human_portfolio("devflow")
        self.assertEqual(reader.calls, [(repo, "open"), (repo, 16)])
        self.assertEqual(portfolio["observed_at"], "2026-10-04T05:49:00Z")
        self.assertEqual(portfolio["repository_source"]["status"], "AVAILABLE")
        self.assertEqual(portfolio["reconciliation_source"]["control_issue_number"], 16)

        class ChangedControlReader(FakeReader):
            def get_issue(inner_self, repository, issue_number):
                value = super().get_issue(repository, issue_number)
                return {**value, "title": "changed Control identity"}

        changed = ChangedControlReader([own])
        with self.assertRaisesRegex(devflow_mcp_core.DevflowMCPError, "identity/trust changed"):
            devflow_mcp_core.DevflowService(changed).get_human_portfolio("devflow")
        self.assertEqual(changed.calls, [(repo, "open"), (repo, 16)])

        class FailedControlReader(FakeReader):
            def list_issues(inner_self, repository, state="open"):
                inner_self.calls.append((repository, state))
                raise devflow_mcp_core.DevflowMCPError("Control unavailable")

        failed = FailedControlReader([own])
        with self.assertRaisesRegex(devflow_mcp_core.DevflowMCPError, "Control unavailable"):
            devflow_mcp_core.DevflowService(failed).get_human_portfolio("devflow")
        self.assertEqual(failed.calls, [(repo, "open")])

    def test_human_portfolio_keeps_other_repository_unavailable_source(self):
        repo = devflow_mcp_core.DEVFLOW_REPOSITORY
        other = "kinoko34077/demo"

        class UnavailableReader(FakeReader):
            def list_issues(inner_self, repository, state="open"):
                if repository == other:
                    inner_self.calls.append((repository, state))
                    raise devflow_mcp_core.DevflowMCPError("source unavailable")
                return super().list_issues(repository, state)

        reader = UnavailableReader([], issues_by_repository={
            repo: [self._control("demo", 70)]
        })
        result = devflow_mcp_core.DevflowService(reader).get_human_portfolio(other)
        self.assertEqual(reader.calls, [(repo, "open"), (other, "open"), (repo, 70)])
        self.assertEqual(result["repository_source"]["status"], "UNAVAILABLE")
        self.assertFalse(result["complete"])

    def test_role_discovery_keeps_duplicate_issue_identity_unresolved(self):
        repo = devflow_mcp_core.DEVFLOW_REPOSITORY
        own = {
            **self._control("devflow", 16),
            "repository_url": f"https://api.github.com/repos/{repo}",
            "created_at": "2026-10-04T01:00:00Z",
            "updated_at": "2026-10-04T02:00:00Z",
        }
        other = {**own, "title": "Issue changed title during pagination"}
        view = devflow_mcp_core.DevflowService(
            FakeReader([own, other])
        ).get_repository_work_view("devflow")
        self.assertEqual(view["unresolved_issue_discovery"], {
            "status": "AVAILABLE",
            "verified_control_issue_numbers": [],
            "role_review_issue_numbers": [16],
            "role_review_issue_titles": {"16": None},
        })
        self.assertEqual(view["coverage_status"], "INCOMPLETE")
        self.assertFalse(view["observed_task_view"]["can_authorize_execution"])

    def test_role_discovery_for_other_repository_never_treats_control_title_as_proof(self):
        control = self._control("demo", 70)
        unknown = {**self._task_issue(2, title="[REPO] spoof"), "body": "not metadata"}
        reader = FakeReader([], issues_by_repository={
            devflow_mcp_core.DEVFLOW_REPOSITORY: [control],
            "kinoko34077/demo": [unknown],
        })
        view = devflow_mcp_core.DevflowService(reader).get_repository_work_view("demo")
        self.assertEqual(reader.calls, [
            (devflow_mcp_core.DEVFLOW_REPOSITORY, "open"),
            ("kinoko34077/demo", "open"),
        ])
        self.assertEqual(view["unresolved_issue_discovery"], {
            "status": "AVAILABLE",
            "verified_control_issue_numbers": [],
            "role_review_issue_numbers": [2],
            "role_review_issue_titles": {"2": "[REPO] spoof"},
        })
        self.assertEqual(view["coverage_status"], "INCOMPLETE")

    def test_m3_local_work_view_partial_and_untrusted_fall_back(self):
        control = self._control("demo", 70)
        issue = self._task_issue(1)
        unknown = self._task_issue(2, author_association="NONE")
        reader = FakeReader([], issues_by_repository={
            devflow_mcp_core.DEVFLOW_REPOSITORY: [control],
            "kinoko34077/demo": [issue, unknown],
        })
        view = devflow_mcp_core.DevflowService(reader).get_repository_work_view("demo")
        self.assertEqual(view["view_mode"], "MANUAL_CONTROL_FALLBACK")
        self.assertEqual(view["coverage_status"], "INCOMPLETE")
        self.assertEqual(view["machine_task_count"], 1)
        self.assertEqual(view["untrusted_metadata_count"], 1)
        self.assertEqual(view["observed_task_view"], {
            "status": "OBSERVED_PARTIAL",
            "known_task_count": 1,
            "unresolved_open_issue_count": 1,
            "open_issue_count": 2,
            "is_complete_read": False,
            "can_replace_manual_active_work": False,
            "can_authorize_execution": False,
        })
        self.assertEqual(len(view["task_records"]), 1)
        self.assertFalse(view["can_replace_manual_active_work"])

    def test_m3_scoped_no_known_task_never_means_all_work_absent(self):
        control = self._control("demo", 70)
        unknown = self._task_issue(2, author_association="NONE")
        view = devflow_mcp_core.DevflowService(
            FakeReader([], issues_by_repository={
                devflow_mcp_core.DEVFLOW_REPOSITORY: [control],
                "kinoko34077/demo": [unknown],
            })
        ).get_repository_work_view("demo")
        scoped = view["scoped_known_task_read"]
        self.assertEqual(scoped["precedence"], "NO_VERIFIED_TASK_SCOPE")
        self.assertEqual(scoped["unresolved_open_issue_count"], 1)
        self.assertFalse(scoped["covers_all_local_work"])
        self.assertFalse(scoped["can_replace_manual_active_work"])

    def test_m3_local_work_view_unavailable_falls_back_not_empty_success(self):
        control = self._control("demo", 70)

        class Unavailable(FakeReader):
            def list_issues(self, repository, state="open"):
                if repository == "kinoko34077/demo":
                    raise devflow_mcp_core.DevflowMCPError("source unavailable")
                return super().list_issues(repository, state=state)

        view = devflow_mcp_core.DevflowService(
            Unavailable([], issues_by_repository={
                devflow_mcp_core.DEVFLOW_REPOSITORY: [control],
            })
        ).get_repository_work_view("demo")
        self.assertEqual(view["coverage_status"], "UNAVAILABLE")
        self.assertEqual(view["source_error"], "source unavailable")
        self.assertEqual(view["observed_task_view"], {
            "status": "SOURCE_UNAVAILABLE",
            "known_task_count": None,
            "unresolved_open_issue_count": None,
            "open_issue_count": None,
            "is_complete_read": False,
            "can_replace_manual_active_work": False,
            "can_authorize_execution": False,
        })
        self.assertEqual(view["view_mode"], "MANUAL_CONTROL_FALLBACK")
        self.assertEqual(view["task_records"], [])
        self.assertEqual(view["unresolved_issue_discovery"], {
            "status": "SOURCE_UNAVAILABLE",
            "verified_control_issue_numbers": None,
            "role_review_issue_numbers": None,
            "role_review_issue_titles": None,
        })
        self.assertFalse(view["can_replace_manual_active_work"])

    def test_repository_projection_requires_managed_control(self):
        reader = FakeReader(
            [],
            issues_by_repository={
                devflow_mcp_core.DEVFLOW_REPOSITORY: [],
                "kinoko34077/unmanaged": [self._task_issue(1)],
            },
        )
        service = devflow_mcp_core.DevflowService(
            reader,
            observed_at_factory=lambda: "2026-10-04T04:00:00Z",
        )
        with self.assertRaisesRegex(
            devflow_mcp_core.DevflowMCPError,
            "No open Repository Control",
        ):
            service.get_repository_projection("unmanaged")

    def test_repository_projection_rejects_untrusted_metadata_as_task_authority(self):
        control = self._control("demo", 70)
        untrusted = self._task_issue(1, author_association="NONE")
        reader = FakeReader(
            [],
            issues_by_repository={
                devflow_mcp_core.DEVFLOW_REPOSITORY: [control],
                "kinoko34077/demo": [untrusted],
            },
        )
        service = devflow_mcp_core.DevflowService(
            reader,
            observed_at_factory=lambda: "2026-10-04T04:00:00Z",
        )

        result = service.get_repository_projection("demo")

        self.assertEqual(result["machine_task_count"], 0)
        self.assertEqual(result["untrusted_metadata_count"], 1)
        self.assertEqual(result["records"][0]["source_kind"], "UNTRUSTED_METADATA")
        self.assertEqual(
            result["records"][0]["attention_disposition"],
            "NEEDS_EVIDENCE",
        )

    def test_repository_projection_source_failure_is_explicit_not_empty_success(self):
        control = self._control("demo", 70)

        class FailingReader(FakeReader):
            def list_issues(self, repository, state="open"):
                if repository == "kinoko34077/demo":
                    raise devflow_mcp_core.DevflowMCPError("GitHub read failed")
                return super().list_issues(repository, state=state)

        reader = FailingReader(
            [],
            issues_by_repository={
                devflow_mcp_core.DEVFLOW_REPOSITORY: [control],
            },
        )
        service = devflow_mcp_core.DevflowService(
            reader,
            observed_at_factory=lambda: "2026-10-04T04:00:00Z",
        )
        result = service.get_repository_projection("demo")
        self.assertEqual(result["source_status"], "UNAVAILABLE")
        self.assertEqual(result["source_freshness"], "UNKNOWN")
        self.assertEqual(result["source_error"], "GitHub read failed")
        self.assertEqual(result["open_issue_count"], 0)

    def test_portfolio_projection_isolates_repository_read_failures(self):
        controls = [self._control("alpha", 70), self._control("beta", 71)]

        class PartiallyFailingReader(FakeReader):
            def list_issues(self, repository, state="open"):
                if repository == "kinoko34077/beta":
                    raise devflow_mcp_core.DevflowMCPError("beta unavailable")
                return super().list_issues(repository, state=state)

        alpha_issue = self._task_issue(1)
        alpha_issue["html_url"] = "https://github.com/kinoko34077/alpha/issues/1"
        reader = PartiallyFailingReader(
            [],
            issues_by_repository={
                devflow_mcp_core.DEVFLOW_REPOSITORY: controls,
                "kinoko34077/alpha": [alpha_issue],
            },
        )
        service = devflow_mcp_core.DevflowService(
            reader,
            observed_at_factory=lambda: "2026-10-04T04:00:00Z",
        )

        result = service.get_portfolio_projection()

        self.assertEqual(
            [item["repository"] for item in result["repositories"]],
            ["kinoko34077/alpha", "kinoko34077/beta"],
        )
        self.assertEqual(result["repository_count"], 2)
        self.assertEqual(result["source_unavailable_count"], 1)
        # Numeric one is only the known observed TASK; a missing repo
        # cannot be silently treated as having zero TASKs.
        self.assertEqual(result["inventory_coverage_status"], "SOURCE_UNAVAILABLE")
        self.assertEqual(result["open_issue_count"], 1)
        self.assertEqual(result["machine_task_count"], 1)
        self.assertEqual(result["repositories"][0]["source_status"], "AVAILABLE")
        self.assertEqual(result["repositories"][1]["source_status"], "UNAVAILABLE")
        self.assertNotIn("records", result["repositories"][0])


    def test_portfolio_reuses_devflow_discovery_listing_for_own_projection(self):
        calls = []
        controls = [self._control("devflow", 70), self._control("beta", 71)]
        for control in controls:
            control["created_at"] = "2026-10-04T01:00:00Z"
            control["updated_at"] = "2026-10-04T02:00:00Z"

        class CountingReader(FakeReader):
            def list_issues(self, repository, state="open"):
                calls.append((repository, state))
                if repository == "kinoko34077/beta":
                    raise devflow_mcp_core.DevflowMCPError("beta unavailable")
                return super().list_issues(repository, state=state)

        reader = CountingReader(
            [], issues_by_repository={devflow_mcp_core.DEVFLOW_REPOSITORY: controls},
        )
        service = devflow_mcp_core.DevflowService(
            reader, observed_at_factory=lambda: "2026-10-04T04:00:00Z",
        )
        result = service.get_portfolio_projection()
        self.assertEqual(calls, [
            (devflow_mcp_core.DEVFLOW_REPOSITORY, "open"),
            ("kinoko34077/beta", "open"),
        ])
        self.assertEqual(result["repository_count"], 2)
        self.assertEqual(result["source_unavailable_count"], 1)
        self.assertEqual(result["inventory_coverage_status"], "SOURCE_UNAVAILABLE")
        own = next(item for item in result["repositories"]
                   if item["repository"] == devflow_mcp_core.DEVFLOW_REPOSITORY)
        self.assertEqual(own["source_status"], "AVAILABLE")
        self.assertEqual(own["open_issue_count"], 2)

    def test_portfolio_task_inventory_coverage_is_scoped_to_known_verified_sources(self):
        controls = [self._control("alpha", 70), self._control("beta", 71)]
        alpha_issue = {
            **self._task_issue(1),
            "html_url": "https://github.com/kinoko34077/alpha/issues/1",
        }
        beta_issue = {
            **self._task_issue(2),
            "html_url": "https://github.com/kinoko34077/beta/issues/2",
        }
        fixtures = {
            devflow_mcp_core.DEVFLOW_REPOSITORY: controls,
            "kinoko34077/alpha": [alpha_issue],
            "kinoko34077/beta": [beta_issue],
        }
        service = devflow_mcp_core.DevflowService(
            FakeReader([], issues_by_repository=fixtures),
            observed_at_factory=lambda: "2026-10-04T04:00:00Z",
        )

        # Current and fully classified known sources are complete *only
        # within the Controls discovered by this read*. No global fleet
        # completeness or execution Claim is implied.
        complete = service.get_portfolio_projection()
        self.assertEqual(complete["inventory_coverage_status"], "COMPLETE_READ")
        self.assertEqual(complete["machine_task_count"], 2)
        self.assertEqual(complete["source_unavailable_count"], 0)

        # A currently reachable but unclassified Issue makes task totals
        # partial even though both GitHub source listings succeeded.
        beta_issue["body"] = "## Work Status\n\n`IMPLEMENTING`\n"
        partial = service.get_portfolio_projection()
        self.assertEqual(partial["inventory_coverage_status"], "OBSERVED_PARTIAL")
        self.assertEqual(partial["machine_task_count"], 1)
        self.assertGreater(
            partial["legacy_hint_count"] + partial["unclassified_count"]
            + partial["invalid_metadata_count"] + partial["untrusted_metadata_count"],
            0,
        )

        # No discovered Controls must not be promoted into a verified
        # zero-work portfolio.
        empty = devflow_mcp_core.DevflowService(
            FakeReader([]),
            observed_at_factory=lambda: "2026-10-04T04:00:00Z",
        ).get_portfolio_projection()
        self.assertEqual(empty["repository_count"], 0)
        self.assertEqual(empty["machine_task_count"], 0)
        self.assertEqual(empty["inventory_coverage_status"], "NO_LISTED_REPOSITORIES")


class RepositoryProjectionMCPEntrypointTests(unittest.TestCase):
    def test_server_exposes_read_only_projection_tools(self):
        source = (
            Path(__file__).resolve().parents[1] / "tools" / "devflow_mcp.py"
        ).read_text(encoding="utf-8")
        self.assertIn("def get_repository_projection(repository: RepositoryName)", source)
        self.assertIn("def get_repository_work_view(repository: RepositoryName)", source)
        self.assertIn("def get_portfolio_projection()", source)
        self.assertNotIn("def update_repository_projection(", source)
        self.assertNotIn("def write_repository_projection(", source)


class RepositoryProjectionMCPSurfaceContractTests(unittest.TestCase):
    def test_github_reader_issue_listing_uses_direct_repository_api_not_search(self):
        seen = []

        def transport(url, headers):
            seen.append(url)
            return []

        reader = devflow_mcp_core.GitHubReader(
            token="",
            transport=transport,
        )
        self.assertEqual(
            reader.list_issues("kinoko34077/demo", state="open"),
            [],
        )
        self.assertEqual(len(seen), 1)
        self.assertIn("/repos/kinoko34077/demo/issues?", seen[0])
        self.assertNotIn("/search/", seen[0])

    def test_mcp_server_exposes_projection_reads_and_no_write_tools(self):
        source = (
            Path(__file__).resolve().parents[1]
            / "tools"
            / "devflow_mcp.py"
        ).read_text(encoding="utf-8")
        tree = ast.parse(source)
        tools = set()
        for node in tree.body:
            if not isinstance(node, ast.FunctionDef):
                continue
            if any(
                isinstance(decorator, ast.Call)
                and isinstance(decorator.func, ast.Attribute)
                and isinstance(decorator.func.value, ast.Name)
                and decorator.func.value.id == "mcp"
                and decorator.func.attr == "tool"
                for decorator in node.decorator_list
            ):
                tools.add(node.name)

        self.assertIn("get_repository_projection", tools)
        self.assertIn("get_portfolio_projection", tools)
        self.assertIn("get_issue_goal_context", tools)
        self.assertIn("assess_issue_plan", tools)
        self.assertIn("assess_outcome_observation", tools)
        self.assertFalse(
            any(
                name.startswith(
                    (
                        "create_",
                        "update_",
                        "delete_",
                        "set_",
                        "merge_",
                        "publish_",
                        "claim_",
                    )
                )
                for name in tools
            ),
            tools,
        )

    def test_goal_context_mcp_tool_delegates_to_shared_service_method(self):
        source = (
            Path(__file__).resolve().parents[1]
            / "tools"
            / "devflow_mcp.py"
        ).read_text(encoding="utf-8")
        tree = ast.parse(source)
        function = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "get_issue_goal_context"
        )
        calls = [
            node for node in ast.walk(function)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get_issue_goal_context"
        ]
        self.assertEqual(len(calls), 1)
        self.assertIsInstance(calls[0].func.value, ast.Call)
        self.assertIsInstance(calls[0].func.value.func, ast.Name)
        self.assertEqual(calls[0].func.value.func.id, "_service")

    def test_plan_assessment_mcp_tool_delegates_to_shared_service_method(self):
        source = (
            Path(__file__).resolve().parents[1]
            / "tools"
            / "devflow_mcp.py"
        ).read_text(encoding="utf-8")
        tree = ast.parse(source)
        function = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "assess_issue_plan"
        )
        calls = [
            node for node in ast.walk(function)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "assess_issue_plan"
        ]
        self.assertEqual(len(calls), 1)
        self.assertIsInstance(calls[0].func.value, ast.Call)
        self.assertEqual(calls[0].func.value.func.id, "_service")

    def test_outcome_observation_mcp_tool_delegates_to_shared_service_method(self):
        source = (
            Path(__file__).resolve().parents[1]
            / "tools"
            / "devflow_mcp.py"
        ).read_text(encoding="utf-8")
        tree = ast.parse(source)
        function = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == "assess_outcome_observation"
        )
        calls = [
            node for node in ast.walk(function)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "assess_outcome_observation"
        ]
        self.assertEqual(len(calls), 1)
        self.assertIsInstance(calls[0].func.value, ast.Call)
        self.assertEqual(calls[0].func.value.func.id, "_service")



class BootstrapDerivedControlTrustTests(unittest.TestCase):
    repository = "kinoko34077/UniverseGenome"
    request_ref = "kinoko34077/devflow#313"
    request_url = "https://github.com/kinoko34077/devflow/issues/313"
    missing = object()

    def _request(
        self,
        *,
        association="OWNER",
        state="open",
        state_reason=None,
        name="UniverseGenome",
    ):
        payload = request_payload()
        payload["repository"] = {
            "owner": "kinoko34077",
            "name": name,
            "description": "test",
            "visibility": "private",
        }
        return {
            "number": 313,
            "title": f"[REPO CREATE] {name}",
            "repository_url": "https://api.github.com/repos/kinoko34077/devflow",
            "url": "https://api.github.com/repos/kinoko34077/devflow/issues/313",
            "html_url": "https://github.com/kinoko34077/devflow/issues/313",
            "state": state,
            "state_reason": state_reason,
            "author_association": association,
            "user": (
                {"id": 79015263, "login": "kinoko34077"}
                if association == "OWNER"
                else {"id": 123456789, "login": "untrusted"}
            ),
            "body": issue_body(payload),
        }

    def _control_body(self, *, request_ref=None, request_url=None):
        return (
            "## Repository\n\n`kinoko34077/UniverseGenome`\n\n"
            "## Detailed Current State\n\n"
            f"Repository was initialized through `{request_ref or self.request_ref}` using `repository-bootstrap.v1`. "
            "Accepted initial head is `7dfa6133767c6adab8d4bfadcfa366b5deff9249`.\n\n"
            "## Control Notes\n\n"
            f"Cross-repository routing summary only. Bootstrap request: {request_url or self.request_url}."
        )

    def _actual_legacy_control_body(self):
        return (
            "## Repository\n\n`kinoko34077/UniverseGenome`\n\n"
            "## Control Notes\n\n"
            f"Cross-repository routing summary only. Bootstrap request: {self.request_url}. "
            "Repository kind: `research`. Detailed technical truth belongs in `kinoko34077/UniverseGenome`."
        )

    def _done_comment(self, *, repository=None, control_number=314):
        target = repository or self.repository
        return {
            "body": (
                "Repository-Bootstrap-State: DONE\n"
                f"Repository: https://github.com/{target}\n"
                "Initial-Accepted-SHA: `7dfa6133767c6adab8d4bfadcfa366b5deff9249`\n"
                "Initial-Issue: https://github.com/kinoko34077/UniverseGenome/issues/1\n"
                f"Repository-Control: https://github.com/kinoko34077/devflow/issues/{control_number}"
            ),
            "author_association": "NONE",
            "user": {"login": "github-actions[bot]"},
            "performed_via_github_app": {"slug": "github-actions"},
        }

    def _provenance(self, *, repository=None, request_ref=None, request_url=None):
        return json.dumps(
            {
                "schema": "repository-bootstrap-provenance.v1",
                "request_ref": request_ref or self.request_ref,
                "request_url": request_url or self.request_url,
                "repository": repository or self.repository,
            },
            indent=2,
            sort_keys=True,
        ) + "\n"

    def _service(self, *, control=None, request=None, target_file=missing, comments=None):
        control = control or {
            "number": 314,
            "title": "[REPO] UniverseGenome",
            "html_url": "https://github.com/kinoko34077/devflow/issues/314",
            "state": "open",
            "author_association": "NONE",
            "body": self._control_body(),
        }
        request = request or self._request()
        files = {}
        if target_file is self.missing:
            files[(self.repository, ".github/repository-bootstrap.json")] = {
                "content": self._provenance()
            }
        elif target_file is not None:
            files[(self.repository, ".github/repository-bootstrap.json")] = {"content": target_file}
        reader = FakeReader(
            [],
            issues_by_repository={
                "kinoko34077/devflow": [control, request],
            },
            files=files,
            comments={("kinoko34077/devflow", 313): comments if comments is not None else [self._done_comment()]},
        )
        return devflow_mcp_core.DevflowService(reader)

    def test_existing_bootstrap_chain_accepts_legacy_generated_control(self):
        result = self._service().get_repository_control(self.repository)
        self.assertEqual(result["issue_number"], 314)
        self.assertEqual(result["repository"], self.repository)

    def test_completed_closed_bootstrap_request_remains_trusted(self):
        result = self._service(
            request=self._request(
                state="closed",
                state_reason="completed",
            )
        ).get_repository_control(self.repository)

        self.assertEqual(result["issue_number"], 314)

    def test_closed_not_planned_bootstrap_request_is_rejected(self):
        with self.assertRaisesRegex(
            devflow_mcp_core.DevflowMCPError,
            "No open Repository Control",
        ):
            self._service(
                request=self._request(
                    state="closed",
                    state_reason="not_planned",
                )
            ).get_repository_control(self.repository)

    def test_closed_request_without_state_reason_is_rejected(self):
        with self.assertRaisesRegex(
            devflow_mcp_core.DevflowMCPError,
            "No open Repository Control",
        ):
            self._service(
                request=self._request(
                    state="closed",
                    state_reason=None,
                )
            ).get_repository_control(self.repository)

    def test_closed_request_with_unknown_state_reason_is_rejected(self):
        with self.assertRaisesRegex(
            devflow_mcp_core.DevflowMCPError,
            "No open Repository Control",
        ):
            self._service(
                request=self._request(
                    state="closed",
                    state_reason="mystery",
                )
            ).get_repository_control(self.repository)

    def test_closed_completed_request_without_terminal_done_is_rejected(self):
        with self.assertRaisesRegex(
            devflow_mcp_core.DevflowMCPError,
            "No open Repository Control",
        ):
            self._service(
                request=self._request(
                    state="closed",
                    state_reason="completed",
                ),
                comments=[],
            ).get_repository_control(self.repository)

    def test_existing_bootstrap_chain_accepts_actual_legacy_control_notes_shape(self):
        control = {
            "number": 314,
            "title": "[REPO] UniverseGenome",
            "html_url": "https://github.com/kinoko34077/devflow/issues/314",
            "state": "open",
            "author_association": "NONE",
            "body": self._actual_legacy_control_body(),
        }
        result = self._service(control=control).get_repository_control(self.repository)
        self.assertEqual(result["issue_number"], 314)

    def test_bootstrap_returns_each_control_section_once(self):
        control = {
            "number": 314,
            "title": "[REPO] UniverseGenome",
            "html_url": "https://github.com/kinoko34077/devflow/issues/314",
            "state": "open",
            "author_association": "NONE",
            "body": self._actual_legacy_control_body(),
        }
        service = self._service(control=control)
        full = service.get_repository_control(self.repository)
        result = service.bootstrap_repository(self.repository)
        self.assertTrue(full["control_notes"])
        self.assertEqual(result["control_notes"], full["control_notes"])
        self.assertNotIn("Control Notes", result["sections"])
        # Nothing is lost: every section is still reachable exactly once.
        for name, text in full["sections"].items():
            key = name.lower().replace(" ", "_")
            self.assertEqual(result["sections"].get(name, result.get(key)), text)

    def test_list_managed_repositories_accepts_verified_bootstrap_control(self):
        self.assertEqual(
            devflow_mcp_core.DevflowService(self._service().reader).list_managed_repositories(),
            [self.repository],
        )

    def test_arbitrary_bot_control_is_rejected(self):
        with self.assertRaisesRegex(devflow_mcp_core.DevflowMCPError, "No open Repository Control"):
            self._service(comments=[]).get_repository_control(self.repository)

    def test_untrusted_request_author_is_rejected(self):
        with self.assertRaisesRegex(devflow_mcp_core.DevflowMCPError, "No open Repository Control"):
            self._service(request=self._request(association="CONTRIBUTOR")).get_repository_control(self.repository)

    def test_request_and_target_provenance_mismatch_is_rejected(self):
        with self.assertRaisesRegex(devflow_mcp_core.DevflowMCPError, "No open Repository Control"):
            self._service(target_file=self._provenance(repository="kinoko34077/OtherRepo")).get_repository_control(self.repository)

    def test_missing_target_provenance_is_rejected(self):
        with self.assertRaisesRegex(devflow_mcp_core.DevflowMCPError, "No open Repository Control"):
            self._service(target_file=None).get_repository_control(self.repository)

    def test_non_terminal_request_is_rejected(self):
        provisioning = {
            "body": "Repository-Bootstrap-State: PROVISIONING\nRequest: kinoko34077/devflow#313",
            "author_association": "NONE",
        }
        with self.assertRaisesRegex(devflow_mcp_core.DevflowMCPError, "No open Repository Control"):
            self._service(comments=[provisioning]).get_repository_control(self.repository)

    def test_user_forged_done_comment_is_rejected(self):
        forged = self._done_comment()
        forged["user"] = {"login": "kinoko34077"}
        forged.pop("performed_via_github_app")
        with self.assertRaisesRegex(devflow_mcp_core.DevflowMCPError, "No open Repository Control"):
            self._service(comments=[forged]).get_repository_control(self.repository)

    def test_malformed_control_provenance_is_rejected(self):
        control = {
            "number": 314,
            "title": "[REPO] UniverseGenome",
            "html_url": "https://github.com/kinoko34077/devflow/issues/314",
            "state": "open",
            "author_association": "NONE",
            "body": self._control_body().replace("repository-bootstrap.v1", "repository-bootstrap.v0"),
        }
        with self.assertRaisesRegex(devflow_mcp_core.DevflowMCPError, "No open Repository Control"):
            self._service(control=control).get_repository_control(self.repository)

    def test_duplicate_derived_controls_remain_ambiguous(self):
        first = {
            "number": 314,
            "title": "[REPO] UniverseGenome",
            "html_url": "https://github.com/kinoko34077/devflow/issues/314",
            "state": "open",
            "author_association": "NONE",
            "body": self._control_body(),
        }
        second = {**first, "number": 315, "html_url": "https://github.com/kinoko34077/devflow/issues/315"}
        reader = FakeReader(
            [],
            issues_by_repository={"kinoko34077/devflow": [first, second, self._request()]},
            files={(self.repository, ".github/repository-bootstrap.json"): {"content": self._provenance()}},
            comments={
                ("kinoko34077/devflow", 313): [
                    self._done_comment(control_number=314),
                    self._done_comment(control_number=315),
                ]
            },
        )
        with self.assertRaisesRegex(devflow_mcp_core.DevflowMCPError, "found 2"):
            devflow_mcp_core.DevflowService(reader).get_repository_control(self.repository)

    def test_reader_can_fetch_comments_and_text_files(self):
        encoded = base64.b64encode(self._provenance().encode()).decode()

        def transport(url, headers):
            if "/issues/313/comments?" in url:
                return [self._done_comment()]
            if "/contents/.github/repository-bootstrap.json" in url:
                return {"type": "file", "content": encoded}
            raise AssertionError(url)

        reader = devflow_mcp_core.GitHubReader(transport=transport)
        self.assertEqual(reader.list_issue_comments("kinoko34077/devflow", 313)[0]["body"].splitlines()[0], "Repository-Bootstrap-State: DONE")
        self.assertEqual(reader.get_file(self.repository, ".github/repository-bootstrap.json")["content"], self._provenance())


class GitHubReadOnlyClientTests(unittest.TestCase):
    def test_reader_uses_get_only_transport_and_bearer_token(self):
        calls = []

        def transport(url, headers):
            calls.append((url, headers))
            return [{"number": 1, "title": "x"}]

        reader = devflow_mcp_core.GitHubReader(token="secret", transport=transport)
        result = reader.list_issues("kinoko34077/devflow")
        self.assertEqual(result[0]["number"], 1)
        self.assertEqual(calls[0][1]["Authorization"], "Bearer secret")
        self.assertNotIn("method", calls[0][1])

    def test_http_access_error_mentions_token_for_private_or_inaccessible_repo(self):
        def transport(url, headers):
            raise HTTPError(url, 404, "Not Found", hdrs=None, fp=None)

        reader = devflow_mcp_core.GitHubReader(token="", transport=transport)
        with self.assertRaisesRegex(devflow_mcp_core.DevflowMCPError, "GITHUB_TOKEN"):
            reader.get_issue("kinoko34077/private-repo", 1)

    def test_timeout_error_is_translated_to_devflow_error(self):
        def transport(url, headers):
            raise TimeoutError("timed out")

        reader = devflow_mcp_core.GitHubReader(token="", transport=transport)
        with self.assertRaisesRegex(devflow_mcp_core.DevflowMCPError, "GitHub read failed: TimeoutError"):
            reader.get_issue("kinoko34077/devflow", 1)


class EffectiveGoalContextServiceTests(unittest.TestCase):
    REPOSITORY = "org/repo"

    @staticmethod
    def _context(specifications, *, parent_goal_ref=None, request_ref="https://github.com/org/repo/issues/1"):
        context = {
            "schema_version": 2,
            "request": "Preserve the user's requested behavior",
            "request_ref": request_ref,
            "specifications": specifications,
        }
        if parent_goal_ref:
            context["parent_goal_ref"] = parent_goal_ref
        else:
            context["higher_goals"] = [{
                "statement": "Keep the accepted project behavior",
                "kind": "explicit",
                "evidence_ref": request_ref,
            }]
            context["success_conditions"] = ["The selected source facts remain effective"]
        return context

    @staticmethod
    def _claim(claim_id, key, value, *, supersedes=None, evidence_ref="https://sources.example/current"):
        item = {
            "id": claim_id,
            "key": key,
            "scope": "default",
            "state": "adopted",
            "authority": "accepted_spec",
            "evidence_ref": evidence_ref,
            "value": value,
        }
        if supersedes:
            item["supersedes"] = supersedes
        return item

    def _issue(self, number, context):
        body = issue_goal_context.upsert_goal_context("", context)
        return {
            "number": number,
            "title": f"Goal context fixture {number}",
            "state": "open",
            "body": body,
            "repository_url": "https://api.github.com/repos/org/repo",
            "html_url": f"https://github.com/org/repo/issues/{number}",
        }

    def test_service_resolves_effective_context_through_identity_checked_reader(self):
        parent = self._issue(11, self._context([
            self._claim("mode-v1", "runtime.mode", "safe", evidence_ref="https://sources.example/base"),
            self._claim("enabled", "feature.enabled", False),
        ], request_ref="https://github.com/org/repo/issues/11"))
        child = self._issue(14, self._context([
            self._claim("mode-v2", "runtime.mode", "fast", supersedes="org/repo#11:mode-v1"),
        ], parent_goal_ref="org/repo#11", request_ref="https://github.com/org/repo/issues/14"))

        class Reader:
            def __init__(self):
                self.calls = []

            def get_issue(inner_self, repository, issue_number):
                inner_self.calls.append((repository, issue_number))
                return {11: parent, 14: child}[issue_number]

        reader = Reader()
        service = devflow_mcp_core.DevflowService(reader)
        result = service.get_issue_goal_context(self.REPOSITORY, 14)
        from tools import devflow_read_cli
        cli_result = devflow_read_cli.read_operation(
            service, operation="issue-goal-context",
            repository=self.REPOSITORY, issue_number=14,
        )

        effective = {(item["key"], item["scope"]): item for item in result["effective_specifications"]}
        self.assertEqual({k: v for k, v in cli_result.items() if k != "observed_at"},
                         {k: v for k, v in result.items() if k != "observed_at"})
        self.assertEqual(reader.calls, [
            (self.REPOSITORY, 14), (self.REPOSITORY, 11),
            (self.REPOSITORY, 14), (self.REPOSITORY, 11),
        ])
        self.assertEqual(result["parent_chain_status"], "COMPLETE")
        self.assertRegex(result["observed_at"], r"^\d{4}-\d\d-\d\dT")
        self.assertEqual(effective[("runtime.mode", "default")]["value"], "fast")
        self.assertEqual(effective[("feature.enabled", "default")]["value"], False)
        self.assertEqual(effective[("runtime.mode", "default")]["source_issue"], "org/repo#14")
        self.assertEqual(result["source_contexts"][0]["url"], "https://github.com/org/repo/issues/11")
        self.assertEqual(result["source_contexts"][0]["body_sha256"], hashlib.sha256(parent["body"].encode()).hexdigest())
        self.assertEqual(result["source_contexts"][1]["body_sha256"], hashlib.sha256(child["body"].encode()).hexdigest())
        self.assertEqual(result["semantic_citation_verification"], "NOT_PERFORMED")

    def test_plan_assessment_reuses_live_resolver_and_reports_declared_conflict_only(self):
        parent = self._issue(11, self._context([
            self._claim("mode-v1", "runtime.mode", "realtime", evidence_ref="https://sources.example/settings"),
        ], request_ref="https://github.com/org/repo/issues/11"))
        child = self._issue(14, self._context([
            self._claim("mode-v2", "runtime.mode", "balanced", supersedes="org/repo#11:mode-v1"),
        ], parent_goal_ref="org/repo#11", request_ref="https://github.com/org/repo/issues/14"))

        class Reader:
            def __init__(self):
                self.calls = []

            def get_issue(inner_self, repository, issue_number):
                inner_self.calls.append((repository, issue_number))
                return {11: parent, 14: child}[issue_number]

        reader = Reader()
        service = devflow_mcp_core.DevflowService(reader)
        plan = {
            "schema_version": 1,
            "task_ref": "org/repo#14",
            "steps": [{"id": "reuse-preview", "intent": "Switch to offline preview",
                       "declared_effects": [{"key": "runtime.mode", "scope": "default",
                                              "state": "set", "value": "offline"}]}],
        }
        result = service.assess_issue_plan(self.REPOSITORY, 14, plan)
        self.assertEqual(reader.calls, [(self.REPOSITORY, 14), (self.REPOSITORY, 11)])
        self.assertEqual(result["status"], "CONFLICTS_DETECTED")
        self.assertEqual(result["mechanical_conflicts"][0]["claim_ref"], "org/repo#14:mode-v2")
        self.assertFalse(result["blocks_execution"])
        self.assertFalse(result["can_authorize_execution"])
        self.assertEqual(result["semantic_critique"], "NOT_PERFORMED")

    def test_outcome_observation_binds_packet_to_exact_current_issue_revision(self):
        issue = {
            "number": 14,
            "title": "Outcome task",
            "state": "open",
            "body": "## Purpose\n\nObserve the public browser path.\n",
            "repository_url": "https://api.github.com/repos/kinoko34077/devflow",
            "html_url": "https://github.com/kinoko34077/devflow/issues/14",
        }

        class Reader:
            def __init__(inner_self):
                inner_self.calls = []

            def get_issue(inner_self, repository, issue_number):
                inner_self.calls.append((repository, issue_number))
                return issue

        reader = Reader()
        body_sha256 = hashlib.sha256(issue["body"].encode()).hexdigest()
        packet = {
            "task_ref": "kinoko34077/devflow#14",
            "issue_body_sha256": body_sha256,
            "required_surface": "PUBLIC_BROWSER",
            "required_target": "git:f38d562",
            "observed_surface": "PUBLIC_BROWSER",
            "observed_target": "git:f38d562",
            "observed_result": "VALID_NEGATIVE",
            "evidence_refs": ["https://github.com/kinoko34077/devflow/issues/14#issuecomment-1"],
        }
        result = devflow_mcp_core.DevflowService(
            reader, observed_at_factory=lambda: "2026-10-31T20:00:00Z"
        ).assess_outcome_observation("devflow", 14, packet)

        self.assertEqual(reader.calls, [("kinoko34077/devflow", 14)])
        self.assertEqual(result["status"], "DECLARED_ALIGNED")
        self.assertEqual(result["observed_result"], "VALID_NEGATIVE")
        self.assertEqual(result["owning_issue_url"], "https://github.com/kinoko34077/devflow/issues/14")
        self.assertEqual(result["issue_body_sha256"], body_sha256)
        self.assertEqual(result["observed_at"], "2026-10-31T20:00:00Z")
        self.assertEqual(result["source_verification"], "NOT_PERFORMED")
        self.assertFalse(result["acceptance_satisfied"])
        self.assertFalse(result["can_authorize_execution"])

    def test_outcome_observation_stale_issue_revision_returns_needs_evidence(self):
        issue = {
            "number": 14,
            "title": "Outcome task",
            "state": "open",
            "body": "Current body",
            "repository_url": "https://api.github.com/repos/kinoko34077/devflow",
            "html_url": "https://github.com/kinoko34077/devflow/issues/14",
        }
        packet = {
            "task_ref": "kinoko34077/devflow#14",
            "issue_body_sha256": "a" * 64,
            "required_surface": "PUBLIC_BROWSER",
            "required_target": "git:f38d562",
            "observed_surface": "PUBLIC_BROWSER",
            "observed_target": "git:f38d562",
            "observed_result": "SUCCESS",
            "evidence_refs": ["https://github.com/kinoko34077/devflow/issues/14#issuecomment-1"],
        }
        service = devflow_mcp_core.DevflowService(
            FakeReader([issue]), observed_at_factory=lambda: "2026-10-31T20:00:00Z"
        )
        result = service.assess_outcome_observation("devflow", 14, packet)
        self.assertEqual(result["status"], "NEEDS_EVIDENCE")
        self.assertEqual(result["reason"], "STALE_OWNING_ISSUE_REVISION")
        self.assertFalse(result["acceptance_satisfied"])

    def test_invalid_outcome_observation_issue_number_fails_before_reader(self):
        class Reader:
            def get_issue(self, *_args):
                raise AssertionError("invalid Issue number must fail before read")

        service = devflow_mcp_core.DevflowService(Reader())
        for invalid in (True, 0, -1):
            with self.subTest(invalid=invalid):
                with self.assertRaises(devflow_mcp_core.DevflowMCPError) as raised:
                    service.assess_outcome_observation("devflow", invalid, None)
                self.assertEqual(raised.exception.reason_code, "INVALID_ISSUE_NUMBER")

    def test_invalid_plan_is_returned_as_needs_evidence_before_live_reads(self):
        class Reader:
            def get_issue(self, *_args):
                raise AssertionError("invalid plan must not trigger a source read")

        result = devflow_mcp_core.DevflowService(Reader()).assess_issue_plan(
            self.REPOSITORY, 14, {"schema_version": 1, "task_ref": "bad", "steps": []})
        self.assertEqual(result["status"], "NEEDS_EVIDENCE")
        self.assertEqual(result["reason_code"], "PLAN_INVALID")
        self.assertFalse(result["blocks_execution"])

    def test_service_fails_closed_on_unavailable_parent_without_leaking_reader_details(self):
        child = self._issue(14, self._context([
            self._claim("visible", "feature.enabled", False),
        ], parent_goal_ref="org/repo#11", request_ref="https://github.com/org/repo/issues/14"))

        class Reader:
            def get_issue(self, repository, issue_number):
                if issue_number == 14:
                    return child
                raise devflow_mcp_core.DevflowMCPError(
                    "private response and token must not escape",
                    reason_code="GITHUB_HTTP_403",
                )

        result = devflow_mcp_core.DevflowService(Reader()).get_issue_goal_context(self.REPOSITORY, 14)
        self.assertEqual(result["parent_chain_status"], "PARTIAL_UNKNOWN")
        self.assertEqual(result["unknowns"][0]["reason_code"], "PARENT_UNAVAILABLE")
        self.assertEqual(result["effective_specifications"][0]["state"], "unknown")
        self.assertEqual(result["effective_specifications"][0]["reason_code"], "PARENT_CHAIN_INCOMPLETE")
        self.assertNotIn("private response", json.dumps(result))
        self.assertNotIn("token", json.dumps(result))
        self.assertNotIn("parent_goal_ref", json.dumps(result["source_contexts"]))

    def test_invalid_issue_number_is_rejected_before_reader_io(self):
        class Reader:
            calls = []

            def get_issue(self, repository, issue_number):
                self.calls.append((repository, issue_number))
                raise AssertionError("invalid issue number must fail before I/O")

        reader = Reader()
        service = devflow_mcp_core.DevflowService(reader)
        for invalid in (True, 0, -1):
            with self.subTest(invalid=invalid):
                with self.assertRaises(devflow_mcp_core.DevflowMCPError) as raised:
                    service.get_issue_goal_context(self.REPOSITORY, invalid)
                self.assertEqual(raised.exception.reason_code, "INVALID_ISSUE_NUMBER")
        self.assertEqual(reader.calls, [])

    def test_invalid_repository_is_rejected_before_reader_io(self):
        class Reader:
            calls = []

            def get_issue(self, repository, issue_number):
                self.calls.append((repository, issue_number))
                raise AssertionError("invalid repository must fail before I/O")

        reader = Reader()
        service = devflow_mcp_core.DevflowService(reader)
        for repository in ("", "org/repo/extra"):
            with self.subTest(repository=repository):
                with self.assertRaises(devflow_mcp_core.DevflowMCPError):
                    service.get_issue_goal_context(repository, 14)
        self.assertEqual(reader.calls, [])


class ObservedIssueIdentityTests(unittest.TestCase):
    """devflow#154 P1: exact Issue reads must match the observed object identity."""

    def _issue(self, **overrides):
        issue = {
            "number": 7,
            "title": "Owner task",
            "state": "open",
            "body": "## Next Action\n\ncontinue\n",
            "repository_url": "https://api.github.com/repos/kinoko34077/SynTrail-LM",
            "html_url": "https://github.com/kinoko34077/SynTrail-LM/issues/7",
        }
        issue.update(overrides)
        return issue

    def _reader(self, issue):
        return devflow_mcp_core.GitHubReader(token="", transport=lambda url, headers: issue)

    def test_matching_identity_is_returned(self):
        service = devflow_mcp_core.DevflowService(self._reader(self._issue(updated_at="2026-10-31T19:00:00Z")))
        result = service.get_issue("SynTrail-LM", 7)
        self.assertEqual(result["repository"], "kinoko34077/SynTrail-LM")
        self.assertEqual(result["issue_number"], 7)
        self.assertEqual(result["updated_at"], "2026-10-31T19:00:00Z")

    def test_non_github_repository_url_fails_closed(self):
        issue = self._issue(
            repository_url="https://evil.example/repos/kinoko34077/SynTrail-LM",
        )
        with self.assertRaisesRegex(devflow_mcp_core.DevflowMCPError, "does not match requested"):
            self._reader(issue).get_issue("kinoko34077/SynTrail-LM", 7)

    def test_noncanonical_repository_url_path_fails_closed(self):
        issue = self._issue(
            repository_url="https://api.github.com/prefix/repos/kinoko34077/SynTrail-LM",
        )
        with self.assertRaisesRegex(devflow_mcp_core.DevflowMCPError, "does not match requested"):
            self._reader(issue).get_issue("kinoko34077/SynTrail-LM", 7)

    def test_conflicting_html_url_identity_fails_closed(self):
        issue = self._issue(
            html_url="https://github.com/other/repo/issues/7",
        )
        with self.assertRaisesRegex(devflow_mcp_core.DevflowMCPError, "does not match requested"):
            self._reader(issue).get_issue("kinoko34077/SynTrail-LM", 7)

    def test_non_default_repository_url_port_fails_closed(self):
        issue = self._issue(
            repository_url="https://api.github.com:8443/repos/kinoko34077/SynTrail-LM",
        )
        with self.assertRaisesRegex(devflow_mcp_core.DevflowMCPError, "does not match requested"):
            self._reader(issue).get_issue("kinoko34077/SynTrail-LM", 7)

    def test_conflicting_api_issue_number_fails_closed(self):
        issue = self._issue(
            url="https://api.github.com/repos/kinoko34077/SynTrail-LM/issues/8",
        )
        with self.assertRaisesRegex(devflow_mcp_core.DevflowMCPError, "does not match requested"):
            self._reader(issue).get_issue("kinoko34077/SynTrail-LM", 7)

    def test_malformed_repository_object_fails_closed(self):
        issue = self._issue(repository={})
        with self.assertRaisesRegex(devflow_mcp_core.DevflowMCPError, "does not match requested"):
            self._reader(issue).get_issue("kinoko34077/SynTrail-LM", 7)

    def test_repository_match_is_case_insensitive(self):
        reader = self._reader(self._issue(repository_url="https://api.github.com/repos/kinoko34077/syntrail-lm"))
        self.assertEqual(reader.get_issue("kinoko34077/SynTrail-LM", 7)["number"], 7)

    def test_mismatched_repository_fails_closed(self):
        reader = self._reader(self._issue(repository_url="https://api.github.com/repos/other/elsewhere"))
        with self.assertRaisesRegex(devflow_mcp_core.DevflowMCPError, "does not match requested"):
            reader.get_issue("kinoko34077/SynTrail-LM", 7)

    def test_missing_repository_url_fails_closed(self):
        issue = self._issue()
        del issue["repository_url"]
        with self.assertRaisesRegex(devflow_mcp_core.DevflowMCPError, "<missing>"):
            self._reader(issue).get_issue("kinoko34077/SynTrail-LM", 7)

    def test_mismatched_number_fails_closed(self):
        with self.assertRaisesRegex(devflow_mcp_core.DevflowMCPError, "number 8"):
            self._reader(self._issue(number=8)).get_issue("kinoko34077/SynTrail-LM", 7)

    def test_missing_number_is_not_filled_from_request(self):
        issue = self._issue()
        del issue["number"]
        with self.assertRaisesRegex(devflow_mcp_core.DevflowMCPError, "number None"):
            self._reader(issue).get_issue("kinoko34077/SynTrail-LM", 7)

    def test_pull_request_is_rejected(self):
        issue = self._issue(pull_request={"url": "x"})
        with self.assertRaisesRegex(devflow_mcp_core.DevflowMCPError, "pull request"):
            self._reader(issue).get_issue("kinoko34077/SynTrail-LM", 7)

    def test_native_pr_identity_is_verified_only_to_reject_it(self):
        url = "https://github.com/kinoko34077/SynTrail-LM/pull/7"
        pr = self._issue(html_url=url, pull_request={},
                         url="https://api.github.com/repos/kinoko34077/SynTrail-LM/issues/7")
        cases = (
            (pr, "PULL_REQUEST_NOT_TASK"),
            ({**pr, "html_url": url.replace("/7", "/8")}, "DEVFLOW_READ_UNAVAILABLE"),
            ({**pr, "html_url": url.replace("SynTrail-LM", "other")}, "DEVFLOW_READ_UNAVAILABLE"),
            (self._issue(html_url=url), "DEVFLOW_READ_UNAVAILABLE"),
        )
        for source, expected in cases:
            with self.subTest(expected=expected, url=source["html_url"]):
                with self.assertRaises(devflow_mcp_core.DevflowMCPError) as ctx:
                    self._reader(source).get_issue("kinoko34077/SynTrail-LM", 7)
                self.assertEqual(ctx.exception.reason_code, expected)

    def test_service_checks_identity_even_with_custom_reader(self):
        class Reader:
            def get_issue(self, repository, issue_number):
                return {"number": 7, "repository_url": "https://api.github.com/repos/other/x", "body": ""}

        with self.assertRaises(devflow_mcp_core.DevflowMCPError):
            devflow_mcp_core.DevflowService(Reader()).get_issue("SynTrail-LM", 7)

    def test_default_transport_rejects_redirected_final_url(self):
        from unittest import mock

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def geturl(self):
                return "https://api.github.com/repositories/1/issues/9?token=leak"

            def read(self):
                raise AssertionError("body must not be consumed after a redirect")

        with mock.patch.object(
            devflow_mcp_core, "open_no_redirect", return_value=Response()
        ) as open_no_redirect:
            with self.assertRaises(devflow_mcp_core.DevflowMCPError) as ctx:
                devflow_mcp_core._default_transport(
                    "https://api.github.com/repos/kinoko34077/devflow/issues/7",
                    {"Authorization": "Bearer secret"},
                )
        request = open_no_redirect.call_args.args[0]
        timeout = open_no_redirect.call_args.kwargs["timeout"]
        self.assertEqual(
            request.full_url,
            "https://api.github.com/repos/kinoko34077/devflow/issues/7",
        )
        self.assertEqual(timeout, 30)
        message = str(ctx.exception)
        self.assertIn("redirected", message)
        self.assertNotIn("leak", message)
        self.assertNotIn("secret", message)


    def test_reader_rejects_noncanonical_api_base_before_custom_transport(self):
        rejected = (
            "http://api.github.com",
            "https://api.github.com:444",
            "https://attacker.invalid",
            "https://api.github.com.attacker.invalid",
            "https://user@api.github.com",
            "https://api.github.com/other",
            "https://api.github.com?",
            "https://api.github.com#",
        )
        calls = []

        def transport(url, headers):
            calls.append((url, headers))
            return None

        for base in rejected:
            with self.subTest(api_base=base):
                with self.assertRaises(devflow_mcp_core.DevflowMCPError) as ctx:
                    devflow_mcp_core.GitHubReader(
                        token="SYNTHETIC_ONLY", api_base=base, transport=transport
                    )
                self.assertEqual(
                    ctx.exception.reason_code, "GITHUB_API_DESTINATION_REJECTED"
                )
        with self.assertRaises(devflow_mcp_core.DevflowMCPError) as ctx:
            devflow_mcp_core.GitHubReader(
                token="SYNTHETIC_ONLY", api_base=None, transport=transport
            )
        self.assertEqual(ctx.exception.reason_code, "GITHUB_API_DESTINATION_REJECTED")
        self.assertEqual(calls, [])
        for base in (
            "https://api.github.com",
            "https://api.github.com/",
            "https://api.github.com:443",
            "https://api.github.com:443/",
        ):
            with self.subTest(api_base=base):
                reader = devflow_mcp_core.GitHubReader(
                    token="SYNTHETIC_ONLY", api_base=base, transport=transport
                )
                expected = base[:-1] if base.endswith("/") else base
                self.assertEqual(reader._api_base, expected)

    def test_default_transport_rejects_noncanonical_origin_before_send(self):
        from unittest import mock

        with mock.patch.object(devflow_mcp_core, "open_no_redirect") as send:
            with self.assertRaises(devflow_mcp_core.DevflowMCPError) as ctx:
                devflow_mcp_core._default_transport(
                    "https://attacker.invalid/repos/kinoko34077/devflow/issues/7",
                    {"Authorization": "Bearer SYNTHETIC_ONLY"},
                )
        self.assertEqual(ctx.exception.reason_code, "GITHUB_API_DESTINATION_REJECTED")
        self.assertNotIn("SYNTHETIC_ONLY", str(ctx.exception))
        send.assert_not_called()


    def test_default_transport_rejects_before_following_any_redirect(self):
        import email.message
        import io
        import urllib.request
        import urllib.response

        start = "https://api.github.com/fixture"
        headers = {"Authorization": "Bearer SYNTHETIC_ONLY"}
        original_build = urllib.request.build_opener

        class FixtureHTTPS(urllib.request.HTTPSHandler):
            def __init__(self, status, target):
                super().__init__()
                self.status = status
                self.target = target
                self.calls = []

            def https_open(self, request):
                self.calls.append((request.full_url, request.get_header("Authorization")))
                first = len(self.calls) == 1
                fields = email.message.Message()
                status = self.status if first else 200
                if status != 200:
                    fields["Location"] = self.target
                response = urllib.response.addinfourl(
                    io.BytesIO(b'{"fixture": true}'), fields, request.full_url, status
                )
                response.msg = "fixture"
                return response

        for status in (200, 301, 302, 303, 307, 308):
            for target in ("https://api.github.com/next", "https://synthetic.invalid/next?marker=NOT_FOR_LOGS"):
                with self.subTest(status=status, target=target):
                    fixture = FixtureHTTPS(status, target)

                    def build(*handlers):
                        # No socket is opened: use the actual opener and
                        # redirect machinery with synthetic HTTPS responses.
                        return original_build(urllib.request.ProxyHandler({}), fixture, *handlers)

                    with patch("urllib.request.build_opener", side_effect=build):
                        if status == 200:
                            self.assertEqual(devflow_mcp_core._default_transport(start, headers), {"fixture": True})
                        else:
                            with self.assertRaises(devflow_mcp_core.DevflowMCPError) as ctx:
                                devflow_mcp_core._default_transport(start, headers)
                            self.assertEqual(ctx.exception.reason_code, "GITHUB_REDIRECTED_READ")
                            self.assertNotIn("NOT_FOR_LOGS", str(ctx.exception))
                            self.assertNotIn("SYNTHETIC_ONLY", str(ctx.exception))
                    self.assertEqual(fixture.calls, [(start, "Bearer SYNTHETIC_ONLY")])


class SyncHealthTrustTests(unittest.TestCase):
    """The documented machine observation is a fixed identity, not a bot allowlist."""

    def _health(self, **changes):
        return {
            "number": 41,
            "id": 5579583279,
            "title": devflow_mcp_core.HEALTH_TITLE,
            "state": "closed",
            "repository_url": "https://api.github.com/repos/kinoko34077/devflow",
            "html_url": "https://github.com/kinoko34077/devflow/issues/41",
            "user": {"id": 41898282, "login": "github-actions[bot]"},
            "body": "## Result\n\nPASS\n",
            **changes,
        }

    def _service(self, issue):
        calls = []
        def transport(url, _headers):
            calls.append(url)
            if len(calls) != 1 or not url.endswith("/repos/kinoko34077/devflow/issues/41"):
                self.fail("Unexpected health discovery or alternate GET")
            return issue
        return devflow_mcp_core.DevflowService(
            devflow_mcp_core.GitHubReader(transport=transport)
        ), calls

    def test_pinned_bot_record_returns_observation_without_candidate_scan(self):
        issue = self._health()
        service, calls = self._service(issue)
        result = service.get_sync_health()
        self.assertEqual(len(calls), 1)
        self.assertEqual(result["issue_number"], 41)
        self.assertEqual(result["result"], "PASS")
        self.assertEqual(result["ignored_untrusted_candidates"], [])
        self.assertIs(result["candidate_scan_performed"], False)
        self.assertFalse(devflow_mcp_core.is_trusted_control_author(issue))

    def test_all_documented_health_results_remain_observations(self):
        for result in ("PASS", "DEGRADED", "FAIL", "NOT_CONFIGURED"):
            with self.subTest(result=result):
                service, _ = self._service(self._health(body=f"## Result\n\n{result}\n"))
                self.assertEqual(service.get_sync_health()["result"], result)

    def test_rejects_wrong_or_malformed_canonical_record(self):
        for changes in (
            {"number": 42}, {"id": 5579583280}, {"id": "5579583279"},
            {"repository_url": "https://api.github.com/repos/other/devflow"},
            {"html_url": "https://github.com/kinoko34077/devflow/issues/42"},
            {"pull_request": {}}, {"title": "other"}, {"state": "open"},
            {"user": None}, {"user": {"login": "github-actions[bot]"}},
            {"user": {"id": 41898282, "login": "other"}},
            {"user": {"id": "41898282", "login": "github-actions[bot]"}},
            {"user": {"id": 79015263, "login": "kinoko34077"}},
            {"body": None}, {"body": "## Result\n\nUNKNOWN\n"},
            {"body": "## Mode\n\nevent-sync\n"},
            {"body": "## Result\n\nPASS\n\n## Result\n\nFAIL\n"},
        ):
            with self.subTest(changes=changes):
                service, calls = self._service(self._health(**changes))
                with self.assertRaises(devflow_mcp_core.DevflowMCPError):
                    service.get_sync_health()
                self.assertEqual(len(calls), 1)

    def test_missing_record_does_not_fall_back_to_title_search(self):
        service, calls = self._service(None)
        with self.assertRaises(devflow_mcp_core.DevflowMCPError):
            service.get_sync_health()
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
