"""Native KAEP Agent Inbox CLI regression tests; no external GitHub access."""
import io
import json
import unittest
from unittest.mock import patch

from tools import kaep_agent_inbox_cli as cli


class FakeService:
    def __init__(self, results):
        self.results = results
        self.calls = []

    def get_agent_inbox(self, repository, recipient, *, work_status, limit, offset):
        self.calls.append((repository, recipient, work_status, limit, offset))
        # Return an isolated copy: no caller may alter the service view.
        return json.loads(json.dumps(self.results[repository]))


def view(*, unknown=False):
    return {
        "repository": "kinoko34077/devflow",
        "has_unknown_work": unknown,
        "can_authorize_execution": False,
        "issues": [
            {"issue_number": 537, "requests": [
                {"status": "PENDING_REPLY", "source_message_id": "msg_new"}]},
            {"issue_number": 532, "requests": [
                {"status": "ANSWER_OBSERVED", "source_message_id": "msg_done"}]},
            {"issue_number": 999, "requests": None, "source_state": "UNAVAILABLE"},
            {"issue_number": 535, "requests": []},
        ],
    }


class CheckinReaderTests(unittest.TestCase):
    def test_control_listing_reused_only_within_reader(self):
        from tools.devflow_mcp_core import DEVFLOW_REPOSITORY

        class Reader:
            def __init__(self):
                self.calls = []

            def list_issues(self, repository, state="open"):
                self.calls.append((repository, state))
                return [{"number": len(self.calls), "nested": []}]

        native = Reader()
        reader = cli.CheckinReader(native)
        first = reader.list_issues(DEVFLOW_REPOSITORY)
        first[0]["nested"].append("mutation")
        self.assertEqual(reader.list_issues(DEVFLOW_REPOSITORY), [{"number": 1, "nested": []}])
        reader.list_issues("kinoko34077/other")
        reader.list_issues(DEVFLOW_REPOSITORY, state="closed")
        self.assertEqual(len(native.calls), 3)
        self.assertEqual(cli.CheckinReader(native).list_issues(DEVFLOW_REPOSITORY)[0]["number"], 4)

    def test_failed_control_read_is_not_cached(self):
        from tools.devflow_mcp_core import DEVFLOW_REPOSITORY, DevflowMCPError

        class Reader:
            calls = 0

            def list_issues(self, repository, state="open"):
                self.calls += 1
                if self.calls == 1:
                    raise DevflowMCPError("unavailable")
                return []

        native = Reader()
        reader = cli.CheckinReader(native)
        with self.assertRaises(DevflowMCPError):
            reader.list_issues(DEVFLOW_REPOSITORY)
        self.assertEqual(reader.list_issues(DEVFLOW_REPOSITORY), [])
        self.assertEqual(native.calls, 2)


class AgentInboxCLITests(unittest.TestCase):
    def test_pending_only_keeps_pending_and_unavailable_diagnostics(self):
        service = FakeService({"kinoko34077/devflow": view()})
        result = cli.read_checkin(
            service, repositories=["kinoko34077/devflow"],
            recipient="claude-code", work_status="AWAITING_REVIEW",
            limit=20, offset=0, pending_only=True)
        self.assertEqual(
            [x["issue_number"] for x in result["repositories"][0]["issues"]],
            [537, 999])
        self.assertEqual(service.calls, [
            ("kinoko34077/devflow", "claude-code", "AWAITING_REVIEW", 20, 0)])
        self.assertFalse(result["can_authorize_execution"])
        self.assertFalse(result["can_modify_checkin_schedule"])

    def test_pending_only_keeps_unacknowledged_cancellation_not_received_one(self):
        data = view()
        data["issues"] = [
            {"issue_number": 1, "requests": [{"status": "CANCEL_REQUEST_OBSERVED"}]},
            {"issue_number": 2, "requests": [{"status": "CANCEL_ACK_OBSERVED"}]},
        ]
        result = cli.read_checkin(
            FakeService({"kinoko34077/devflow": data}),
            repositories=["kinoko34077/devflow"], recipient="claude-code",
            work_status=None, limit=20, offset=0, pending_only=True,
        )
        self.assertEqual(
            [x["issue_number"] for x in result["repositories"][0]["issues"]], [1])

    def test_read_all_keeps_separate_task_and_message_views(self):
        service = FakeService({"kinoko34077/devflow": view()})
        result = cli.read_checkin(
            service, repositories=["kinoko34077/devflow"],
            recipient="codex", work_status=None, limit=10, offset=5,
            pending_only=False)
        self.assertEqual(len(result["repositories"][0]["issues"]), 4)
        self.assertEqual(result["checked_repository_count"], 1)
        self.assertEqual(service.calls[0][1:], ("codex", None, 10, 5))

    def test_partial_or_unavailable_is_not_empty_success(self):
        service = FakeService({"kinoko34077/devflow": view(unknown=True)})
        result = cli.read_checkin(
            service, repositories=["kinoko34077/devflow"],
            recipient="claude-code", work_status=None, limit=20, offset=0,
            pending_only=True)
        self.assertEqual(result["status"], "INCOMPLETE_OR_UNKNOWN")
        self.assertTrue(result["has_unknown_work"])

    def test_explicit_limit_five_repositories_and_dedup(self):
        service = FakeService({f"kinoko34077/r{i}":view() for i in range(6)})
        valid = [f"kinoko34077/r{i}" for i in range(5)]
        result = cli.read_checkin(
            service, repositories=valid, recipient="claude-code",
            work_status=None, limit=20, offset=0, pending_only=False)
        self.assertEqual(result["checked_repository_count"], 5)
        for invalid in ([],valid+[f"kinoko34077/r5"],[valid[0],valid[0]]):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    cli.read_checkin(
                        service, repositories=invalid, recipient="claude-code",
                        work_status=None, limit=20, offset=0, pending_only=False)

    def test_repository_local_control_failure_does_not_erase_other_reads(self):
        from tools.devflow_mcp_core import DevflowMCPError

        class PartlyUnavailable(FakeService):
            def get_agent_inbox(self, repository, recipient, **kwargs):
                if repository == "kinoko34077/missing":
                    self.calls.append((repository, recipient))
                    raise DevflowMCPError("private response", reason_code="CONTROL_NOT_FOUND_OR_UNTRUSTED")
                return super().get_agent_inbox(repository, recipient, **kwargs)

        for order in (["before", "missing", "after"], ["missing", "before", "after"]):
            with self.subTest(order=order):
                repos = ["kinoko34077/" + name for name in order]
                service = PartlyUnavailable({repo: view() for repo in repos})
                result = cli.read_checkin(
                    service, repositories=repos, recipient="claude-code",
                    work_status=None, limit=20, offset=0, pending_only=True)
                self.assertEqual(result["checked_repository_count"], 2)
                self.assertEqual(len(service.calls), 3)
                self.assertEqual(result["repository_errors"], [{
                    "repository": "kinoko34077/missing",
                    "reason_code": "DEVFLOW_READ_UNAVAILABLE",
                }])
                self.assertEqual(result["status"], "INCOMPLETE_OR_UNKNOWN")
                self.assertTrue(result["has_unknown_work"])
                self.assertFalse(result["can_authorize_execution"])
                self.assertNotIn("private response", json.dumps(result))
                self.assertEqual([i["issue_number"] for i in result["repositories"][1]["issues"]],
                                 [537, 999])

    def test_global_or_all_local_failures_remain_blocked(self):
        from tools.devflow_mcp_core import DevflowMCPError

        for reason in ("CONTROL_AMBIGUOUS", "GITHUB_HTTP_401", "GITHUB_HTTP_429",
                       "GITHUB_HTTP_403_RATE_LIMIT", "DEVFLOW_READ_UNAVAILABLE"):
            class BrokenService:
                def get_agent_inbox(self, *_args, **_kwargs):
                    raise DevflowMCPError("private response", reason_code=reason)
            with self.subTest(reason=reason):
                with patch("tools.kaep_agent_inbox_cli.default_service", return_value=BrokenService()):
                    with patch("builtins.print") as out:
                        self.assertEqual(cli.main([]), 2)
                self.assertEqual(json.loads(out.call_args.args[0]), {
                    "status": "BLOCKED", "reason_code": "DEVFLOW_READ_UNAVAILABLE",
                })

    def test_cli_safe_json_and_no_background_work(self):
        service = FakeService({"kinoko34077/devflow":view(unknown=True)})
        with patch("tools.kaep_agent_inbox_cli.default_service",return_value=service):
            with patch("builtins.print") as out:
                code = cli.main(["--repository","kinoko34077/devflow",
                                 "--pending-only","--work-status","AWAITING_REVIEW"])
        self.assertEqual(code,0)
        data=json.loads(out.call_args.args[0])
        self.assertEqual(data["status"],"INCOMPLETE_OR_UNKNOWN")
        self.assertEqual(data["checked_repository_count"],1)
        self.assertFalse(data["can_modify_checkin_schedule"])

    def test_cli_invalid_repos_fail_before_any_read(self):
        with patch("tools.kaep_agent_inbox_cli.default_service",
                   return_value=FakeService({})) as load:
            with patch("builtins.print") as out:
                code=cli.main(["--repository","kinoko34077/demo",
                               "--repository","kinoko34077/demo"])
        self.assertEqual(code,2)
        data=json.loads(out.call_args.args[0])
        self.assertEqual(data["reason_code"],"DUPLICATE_REPOSITORY")
        load.assert_called_once()


    def test_cli_unknown_valueerror_is_redacted(self):
        class BrokenService:
            def get_agent_inbox(self, *_args, **_kwargs):
                raise ValueError("secret response body 日本語 token=private")

        with patch("tools.kaep_agent_inbox_cli.default_service",
                   return_value=BrokenService()):
            with patch("builtins.print") as out:
                self.assertEqual(cli.main(["--repository", "kinoko34077/devflow"]), 2)
        self.assertEqual(json.loads(out.call_args.args[0]), {
            "status": "BLOCKED", "reason_code": "INVALID_ARGUMENTS",
        })
        self.assertNotIn("secret", out.call_args.args[0])

    def test_cli_cp932_console_keeps_non_ascii_issue_content(self):
        reported = view()
        reported["issues"][0]["title"] = "日本語 🎵"
        service = FakeService({"kinoko34077/devflow": reported})
        wire = io.BytesIO()
        with io.TextIOWrapper(wire, encoding="cp932", errors="strict") as stdout:
            with patch("tools.kaep_agent_inbox_cli.default_service", return_value=service):
                with patch("sys.stdout", stdout):
                    self.assertEqual(cli.main([]), 0)
            stdout.flush()
            response = wire.getvalue().decode("ascii")
        parsed = json.loads(response)
        self.assertEqual(
            parsed["repositories"][0]["issues"][0]["title"], "日本語 🎵"
        )

    def test_internal_whitespace_is_rejected_before_checkin_read(self):
        from tools.devflow_mcp_core import DevflowMCPError

        service = FakeService({"kinoko34077/devflow": view()})
        with self.assertRaises(DevflowMCPError):
            cli.read_checkin(
                service,
                repositories=["dev flow"],
                recipient="claude-code", work_status=None,
                limit=20, offset=0, pending_only=False,
            )
        self.assertEqual(service.calls, [])

    def test_short_and_full_repository_aliases_are_one_identity(self):
        service = FakeService({"kinoko34077/devflow": view()})
        with self.assertRaisesRegex(ValueError, "DUPLICATE_REPOSITORY"):
            cli.read_checkin(
                service,
                repositories=["devflow", "kinoko34077/devflow"],
                recipient="claude-code", work_status=None,
                limit=20, offset=0, pending_only=False,
            )
        self.assertEqual(service.calls, [])


if __name__ == "__main__":
    unittest.main()
