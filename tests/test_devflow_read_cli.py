"""Regression tests for the read-only Codex Cloud MCP-unavailable CLI."""
import json
import io
from contextlib import redirect_stdout
from types import SimpleNamespace
from pathlib import Path
import tempfile
import unittest
from urllib.error import HTTPError, URLError
from unittest.mock import patch

from tools import devflow_read_cli as cli
from tools.devflow_mcp_core import DevflowMCPError, DevflowService, GitHubReader, _translate_read_error


class FakeService:
    def __init__(self):
        self.calls = []

    def get_portfolio_projection(self):
        self.calls.append(("portfolio",))
        return {
            "repository_count": 2, "source_unavailable_count": 1,
            "repositories": [
                {"repository": "kinoko34077/demo", "source_status": "AVAILABLE",
                 "machine_task_count": 2, "unclassified_count": 3},
                {"repository": "kinoko34077/unavailable", "source_status": "UNAVAILABLE",
                 "machine_task_count": 0, "source_error": "GITHUB_HTTP_403"},
            ],
        }

    def get_human_portfolio(self, repository):
        self.calls.append(("human-portfolio", repository))
        return {
            "repository": repository, "complete": False,
            "source_status": "INCOMPLETE",
            "can_authorize_execution": False,
            "entries": [{"attention_disposition": "NEEDS_HUMAN"}],
        }

    def bootstrap_repository(self, repository):
        self.calls.append(("bootstrap", repository))
        return {"repository": repository, "issue_number": 16}

    def get_repository_work_view(self, repository):
        self.calls.append(("work-view", repository))
        return {
            "coverage_status": "INCOMPLETE",
            "has_unknown_work": True,
            "observed_task_view": {"unresolved_open_issue_count": 87},
            "manual_control": {"active_work": "read Control"},
            "can_authorize_execution": False,
        }

    def get_scoped_task_read(self, repository, issue_number):
        self.calls.append(("scoped-task", repository, issue_number))
        return {
            "repository": repository, "issue_number": issue_number,
            "status": "VERIFIED_SCOPED_TASK",
            "coverage_status": "NOT_EVALUATED_FOR_OTHER_ISSUES",
            "task_record": {"issue_number": issue_number, "record_role": "TASK"},
            "can_authorize_execution": False, "can_replace_manual_active_work": False,
        }

    def get_agent_inbox(self, repository, recipient, *, limit, offset, work_status):
        self.calls.append(("inbox", repository, recipient, limit, offset, work_status))
        return {
            "coverage_status": "INCOMPLETE", "has_unknown_work": True,
            "issues": [], "next_offset": None,
            "can_authorize_execution": False,
        }

    def get_agent_workspace(self, repository, recipient, *, limit, offset, work_status,
                            include_recent_kaep=False, include_published_supply=False):
        route = (
            "workspace-supply" if include_published_supply else
            "workspace-recent" if include_recent_kaep else "workspace"
        )
        self.calls.append((route, repository, recipient, limit, offset, work_status))
        return {"schema_version": "devflow.agent-workspace.read.v0.1",
                "sections": {"offers": {"status": "NOT_INTEGRATED", "entries": None}},
                "has_unknown_work": True, "can_authorize_execution": False}

    def get_issue_goal_context(self, repository, issue_number):
        self.calls.append(("issue-goal-context", repository, issue_number))
        return {
            "parent_chain_status": "COMPLETE",
            "source_contexts": [{"issue_ref": f"{repository}#{issue_number}"}],
            "effective_specifications": [{
                "key": "runtime.mode", "scope": "default", "state": "adopted",
                "value": "safe", "source_issue": f"{repository}#{issue_number}",
            }],
            "unknowns": [],
        }

    def assess_issue_plan(self, repository, issue_number, plan):
        self.calls.append(("assess-issue-plan", repository, issue_number, plan))
        return {
            "status": "NEEDS_EVIDENCE", "reason_code": "NO_MATCHING_ADOPTED_SPECIFICATION",
            "mechanical_conflicts": [], "unchecked_effects": [],
            "blocks_execution": False, "can_authorize_execution": False,
            "asserts_plan_completeness": False, "semantic_critique": "NOT_PERFORMED",
        }

    def assess_outcome_observation(self, repository, issue_number, evidence):
        self.calls.append(("assess-outcome-observation", repository, issue_number, evidence))
        return {
            "status": "NEEDS_EVIDENCE" if evidence is None else "DECLARED_ALIGNED",
            "source_verification": "NOT_PERFORMED",
            "acceptance_satisfied": False,
            "can_authorize_execution": False,
        }


class MappedReadCLITests(unittest.TestCase):
    REPO = "kinoko34077/devflow"

    def packet(self):
        return {"schema_version": "mapped-read.v1", "time": None,
                "target": {"dataset": "github.issue", "repositories": [self.REPO]},
                "response": {"fields": ["id", "number"]}}

    def run_cli(self, args, service):
        out = io.StringIO()
        with patch("tools.devflow_read_cli.default_service", return_value=service):
            with redirect_stdout(out):
                status = cli.main(args)
        return status, json.loads(out.getvalue())

    def test_mapped_file_uses_existing_reader_and_projection(self):
        calls = []
        def transport(url, headers):
            calls.append(url)
            return [{"id": 3, "number": 1, "state": "open", "updated_at":
                     "2026-11-20T00:00:00Z",
                     "repository_url": "https://api.github.com/repos/" + self.REPO,
                     "body": "not selected"}]
        service = SimpleNamespace(reader=GitHubReader(transport=transport))
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "request.json"
            f.write_text(json.dumps(self.packet()), encoding="utf-8")
            args = ["mapped-read", "--request-file", str(f),
                    "--allowed-repository", self.REPO]
            status, result = self.run_cli(args, service)
            self.assertEqual(status, 0)
            self.assertEqual(result["items"], [{"repository": self.REPO,
                                               "record": {"id": 3, "number": 1}}])
            self.assertEqual(result["coverage"]["status"], "BOUNDED_READ")
            self.assertEqual(len(calls), 1)
            status, result = self.run_cli(args[:-1] + ["kinoko34077/other"], service)
            self.assertEqual((status, result["reason_code"]),
                             (2, "REPOSITORY_OUTSIDE_AUTHORIZED_SCOPE"))
            self.assertEqual(len(calls), 1)
            packet = self.packet()
            packet["response"]["fields"] = ["body"]
            f.write_text(json.dumps(packet), encoding="utf-8")
            status, result = self.run_cli(args, service)
            self.assertEqual((status, result["reason_code"]),
                             (2, "UNSUPPORTED_RESPONSE_FIELDS"))
            self.assertEqual(len(calls), 1)

    def test_invalid_file_or_mixed_options_fail_before_service(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "request.json"
            f.write_text('{"schema_version":"x","schema_version":"y"}', encoding="utf-8")
            for args, code in (
                (["mapped-read", "--request-file", str(f), "--allowed-repository", self.REPO],
                 "MAPPED_READ_INVALID_REQUEST_FILE"),
                (["mapped-read", "--request-file", str(f)], "MAPPED_READ_REQUEST_OR_SCOPE_REQUIRED"),
                (["mapped-read", "--request-file", str(f), "--allowed-repository", self.REPO,
                  "--repository", self.REPO], "MAPPED_READ_OPTIONS_CONFLICT"),
                (["bootstrap", "--repository", self.REPO, "--request-file", str(f)],
                 "MAPPED_READ_OPTIONS_ON_OTHER_OPERATION"),
            ):
                with self.subTest(args=args), patch("tools.devflow_read_cli.default_service") as factory:
                    out = io.StringIO()
                    with redirect_stdout(out):
                        self.assertEqual(cli.main(args), 2)
                    self.assertEqual(json.loads(out.getvalue())["reason_code"], code)
                    factory.assert_not_called()

    def test_batch_file_reuses_existing_reader_and_keeps_single_request_compatibility(self):
        calls = []
        def transport(url, headers):
            calls.append(url)
            return [{"id": 3, "number": 1, "state": "open",
                     "updated_at": "2026-11-20T00:00:00Z",
                     "repository_url": "https://api.github.com/repos/" + self.REPO}]
        service = SimpleNamespace(reader=GitHubReader(transport=transport))
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "request.json"
            first = self.packet()
            second = self.packet()
            second["response"]["fields"] = ["number"]
            f.write_text(json.dumps({"schema_version": "mapped-read-batch.v1",
                                     "requests": [first, second]}), encoding="utf-8")
            args = ["mapped-read", "--request-file", str(f),
                    "--allowed-repository", self.REPO]
            status, result = self.run_cli(args, service)
            self.assertEqual(status, 0)
            self.assertEqual((result["source_reads"], result["reused_observations"]), (1, 1))
            self.assertEqual(len(calls), 1)
            f.write_text(json.dumps(first), encoding="utf-8")
            status, result = self.run_cli(args, service)
            self.assertEqual(status, 0)
            self.assertEqual(result["schema_version"], "mapped-read-result.v1")
            self.assertEqual(len(calls), 2)

    def test_full_read_failure_is_nonzero_and_redacted(self):
        def fail(url, headers):
            raise RuntimeError("sensitive transport detail")
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "request.json"
            f.write_text(json.dumps(self.packet()), encoding="utf-8")
            status, result = self.run_cli(
                ["mapped-read", "--request-file", str(f), "--allowed-repository", self.REPO],
                SimpleNamespace(reader=GitHubReader(transport=fail)))
        self.assertEqual(status, 2)
        self.assertEqual(result["coverage"]["status"], "BLOCKED")
        self.assertEqual(result["items"], [])
        self.assertNotIn("sensitive transport detail", repr(result))


class CloudReadCLITests(unittest.TestCase):
    REPOSITORY = "kinoko34077/devflow"

    def test_human_portfolio_reuses_current_owner_service_and_unknowns(self):
        service = FakeService()
        out = cli.read_operation(
            service, operation="human-portfolio", repository=self.REPOSITORY,
        )
        self.assertEqual(service.calls, [("human-portfolio", self.REPOSITORY)])
        self.assertFalse(out["complete"])
        self.assertFalse(out["can_authorize_execution"])
        self.assertEqual(out["entries"][0]["attention_disposition"], "NEEDS_HUMAN")

    def test_human_portfolio_cli_is_explicit_repository_scoped(self):
        service = FakeService()
        with patch("tools.devflow_read_cli.default_service", return_value=service):
            with patch("builtins.print") as out:
                code = cli.main([
                    "human-portfolio", "--repository", self.REPOSITORY,
                ])
        self.assertEqual(code, 0)
        data = json.loads(out.call_args.args[0])
        self.assertFalse(data["complete"])
        self.assertEqual(service.calls, [("human-portfolio", self.REPOSITORY)])
        with patch("tools.devflow_read_cli.default_service") as no_service:
            with patch("builtins.print") as invalid:
                self.assertEqual(cli.main(["human-portfolio"]), 2)
            no_service.assert_not_called()
        self.assertEqual(json.loads(invalid.call_args.args[0])["reason_code"], "INVALID_REPOSITORY")

    def test_human_portfolio_rejects_inbox_or_task_options(self):
        service = FakeService()
        for options in (["--recipient", "claude-code"], ["--issue-number", "3"],
                        ["--include-recent-kaep"], ["--work-status", "BLOCKED"]):
            with self.subTest(options=options):
                with patch("tools.devflow_read_cli.default_service") as no_service:
                    with patch("builtins.print") as out:
                        self.assertEqual(cli.main([
                            "human-portfolio", "--repository", self.REPOSITORY,
                            *options,
                        ]), 2)
                    no_service.assert_not_called()
                self.assertEqual(json.loads(out.call_args.args[0])["status"], "BLOCKED")
        self.assertEqual(service.calls, [])

    def test_portfolio_uses_existing_shared_service_without_repo_handoff(self):
        service = FakeService()
        result = cli.read_operation(service, operation="portfolio")
        self.assertEqual(service.calls, [("portfolio",)])
        self.assertEqual(result["repository_count"], 2)
        self.assertEqual(result["source_unavailable_count"], 1)
        self.assertEqual(result["repositories"][1]["source_status"], "UNAVAILABLE")

    def test_portfolio_command_without_repo_returns_raw_unknowns(self):
        service = FakeService()
        with patch("tools.devflow_read_cli.default_service", return_value=service):
            with patch("builtins.print") as out:
                code = cli.main(["portfolio"])
        self.assertEqual(code, 0)
        observed = json.loads(out.call_args.args[0])
        self.assertEqual(observed["repository_count"], 2)
        self.assertEqual(observed["source_unavailable_count"], 1)
        self.assertEqual(service.calls, [("portfolio",)])

    def test_portfolio_rejects_repo_arg_before_any_service_call(self):
        service = FakeService()
        with self.assertRaisesRegex(ValueError, "REPOSITORY_ON_PORTFOLIO_OPERATION"):
            cli.read_operation(service, operation="portfolio", repository=self.REPOSITORY)
        self.assertEqual(service.calls, [])
        with patch("tools.devflow_read_cli.default_service") as get_service:
            with patch("builtins.print") as out:
                self.assertEqual(cli.main([
                    "portfolio", "--repository", self.REPOSITORY,
                ]), 2)
            get_service.assert_not_called()
        self.assertEqual(
            json.loads(out.call_args.args[0])["reason_code"],
            "REPOSITORY_ON_PORTFOLIO_OPERATION",
        )

    def test_portfolio_rejects_inbox_options_and_issue_arg_without_read(self):
        service = FakeService()
        with self.assertRaisesRegex(ValueError, "INBOX_OPTIONS_ON_NON_INBOX_OPERATION"):
            cli.read_operation(service, operation="portfolio", recipient="claude-code")
        with self.assertRaisesRegex(ValueError, "INVALID_ISSUE_NUMBER|ISSUE_NUMBER_ON_NON_ISSUE_OPERATION"):
            cli.read_operation(service, operation="portfolio", issue_number=17)
        self.assertEqual(service.calls, [])
        for option in (["--recipient", "claude-code"], ["--offset", "1"],
                       ["--include-recent-kaep"], ["--include-published-supply"]):
            with self.subTest(option=option):
                with patch("tools.devflow_read_cli.default_service") as get_service:
                    with patch("builtins.print") as out:
                        self.assertEqual(cli.main(["portfolio", *option]), 2)
                    get_service.assert_not_called()
                self.assertEqual(json.loads(out.call_args.args[0])["status"], "BLOCKED")

    def test_other_cli_operations_still_require_a_repository(self):
        service = FakeService()
        with self.assertRaisesRegex(ValueError, "INVALID_REPOSITORY"):
            cli.read_operation(service, operation="bootstrap")
        self.assertEqual(service.calls, [])
        for args in (["bootstrap"], ["work-view"], ["workspace"]):
            with self.subTest(args=args):
                with patch("tools.devflow_read_cli.default_service") as get_service:
                    with patch("builtins.print") as out:
                        self.assertEqual(cli.main(args), 2)
                    get_service.assert_not_called()
                self.assertEqual(
                    json.loads(out.call_args.args[0])["reason_code"],
                    "INVALID_REPOSITORY",
                )

    def test_bootstrap_reuses_service_without_transforming_data(self):
        service = FakeService()
        self.assertEqual(
            cli.read_operation(service, operation="bootstrap", repository=self.REPOSITORY),
            {"repository": self.REPOSITORY, "issue_number": 16})
        self.assertEqual(service.calls, [("bootstrap", self.REPOSITORY)])

    def test_work_view_preserves_partial_coverage_and_control(self):
        service = FakeService()
        result = cli.read_operation(service, operation="work-view", repository=self.REPOSITORY)
        self.assertEqual(result["coverage_status"], "INCOMPLETE")
        self.assertTrue(result["has_unknown_work"])
        self.assertEqual(result["observed_task_view"]["unresolved_open_issue_count"], 87)
        self.assertFalse(result["can_authorize_execution"])
        self.assertEqual(service.calls, [("work-view", self.REPOSITORY)])

    def test_scoped_task_cli_delegates_exact_issue_without_full_inventory(self):
        service = FakeService()
        output = cli.read_operation(
            service, operation="scoped-task",
            repository=self.REPOSITORY, issue_number=477)
        self.assertEqual(service.calls, [("scoped-task", self.REPOSITORY, 477)])
        self.assertEqual(output["status"], "VERIFIED_SCOPED_TASK")
        self.assertEqual(output["task_record"]["issue_number"], 477)
        self.assertFalse(output["can_authorize_execution"])
        self.assertFalse(output["can_replace_manual_active_work"])
        for bad in (None, True, -1, 0, "477"):
            with self.subTest(issue_number=bad):
                with self.assertRaisesRegex(ValueError, "INVALID_ISSUE_NUMBER"):
                    cli.read_operation(
                        service, operation="scoped-task",
                        repository=self.REPOSITORY, issue_number=bad)
        self.assertEqual(len(service.calls), 1)

    def test_scoped_task_cli_main_route(self):
        service = FakeService()
        with patch("tools.devflow_read_cli.default_service", return_value=service):
            with patch("builtins.print") as output:
                rc = cli.main(["scoped-task", "--repository", self.REPOSITORY,
                               "--issue-number", "477"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(output.call_args.args[0])["status"],
                         "VERIFIED_SCOPED_TASK")
        self.assertEqual(service.calls, [("scoped-task", self.REPOSITORY, 477)])

    def test_inbox_forwards_codex_paging_and_keeps_unknown_empty_distinction(self):
        service = FakeService()
        result = cli.read_operation(
            service, operation="inbox", repository=self.REPOSITORY,
            recipient="codex", limit=1, offset=2, work_status="AWAITING_REVIEW")
        self.assertEqual(service.calls, [
            ("inbox", self.REPOSITORY, "codex", 1, 2, "AWAITING_REVIEW")])
        self.assertEqual(result["issues"], [])
        self.assertTrue(result["has_unknown_work"])
        self.assertIsNone(result["next_offset"])

    def test_workspace_cli_forwards_options_and_unknowns(self):
        service = FakeService()
        result = cli.read_operation(
            service, operation="workspace", repository=self.REPOSITORY,
            recipient="codex", limit=2, offset=3, work_status="BLOCKED")
        self.assertEqual(result["schema_version"], "devflow.agent-workspace.read.v0.1")
        self.assertIsNone(result["sections"]["offers"]["entries"])
        self.assertEqual(service.calls, [
            ("workspace", self.REPOSITORY, "codex", 2, 3, "BLOCKED")])

    def test_workspace_b6_flag_is_opt_in_and_workspace_only(self):
        service = FakeService()
        result = cli.read_operation(
            service, operation="workspace", repository=self.REPOSITORY,
            recipient="codex", include_recent_kaep=True)
        self.assertTrue(result["has_unknown_work"])
        self.assertEqual(service.calls[-1][0], "workspace-recent")
        with self.assertRaisesRegex(ValueError, "INVALID_RECENT_DISCOVERY_OPTION"):
            cli.read_operation(
                service, operation="inbox", repository=self.REPOSITORY,
                include_recent_kaep=True)

    def test_workspace_published_supply_flag_is_opt_in_and_workspace_only(self):
        service = FakeService()
        got = cli.read_operation(
            service, operation="workspace", repository=self.REPOSITORY,
            recipient="codex", include_published_supply=True)
        self.assertFalse(got["can_authorize_execution"])
        self.assertEqual(service.calls[-1][0], "workspace-supply")
        with self.assertRaisesRegex(ValueError, "INVALID_SUPPLY_OBSERVATION_OPTION"):
            cli.read_operation(
                service, operation="inbox", repository=self.REPOSITORY,
                include_published_supply=True)

    def test_issue_goal_context_cli_operation_preserves_shared_service_result(self):
        service = FakeService()
        direct = service.get_issue_goal_context(self.REPOSITORY, 14)
        cli_result = cli.read_operation(
            service, operation="issue-goal-context",
            repository=self.REPOSITORY, issue_number=14,
        )
        self.assertEqual(cli_result, direct)
        self.assertEqual(service.calls[-1], ("issue-goal-context", self.REPOSITORY, 14))
        self.assertEqual(cli_result["source_contexts"], [{"issue_ref": "kinoko34077/devflow#14"}])
        self.assertEqual(cli_result["effective_specifications"][0]["value"], "safe")

    def test_plan_assessment_cli_operation_delegates_exact_packet_to_shared_service(self):
        service = FakeService()
        candidate = {"schema_version": 1, "task_ref": f"{self.REPOSITORY}#14",
                     "steps": [{"id": "step-1", "intent": "Document the option"}]}
        result = cli.read_operation(
            service, operation="assess-issue-plan", repository=self.REPOSITORY,
            issue_number=14, plan=candidate)
        self.assertEqual(service.calls, [("assess-issue-plan", self.REPOSITORY, 14, candidate)])
        self.assertEqual(result["status"], "NEEDS_EVIDENCE")
        self.assertFalse(result["blocks_execution"])
        self.assertEqual(result["semantic_critique"], "NOT_PERFORMED")

    def test_outcome_assessment_cli_delegates_to_shared_service(self):
        service = FakeService()
        packet = {"task_ref": f"{self.REPOSITORY}#14", "observed_result": "FAILURE"}
        result = cli.read_operation(
            service, operation="assess-outcome-observation",
            repository=self.REPOSITORY, issue_number=14, outcome=packet,
        )
        self.assertEqual(service.calls, [(
            "assess-outcome-observation", self.REPOSITORY, 14, packet,
        )])
        self.assertEqual(result["status"], "DECLARED_ALIGNED")
        self.assertFalse(result["acceptance_satisfied"])

    def test_outcome_packet_on_another_cli_operation_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "OUTCOME_ON_NON_ASSESSMENT_OPERATION"):
            cli.read_operation(
                FakeService(), operation="issue-goal-context",
                repository=self.REPOSITORY, issue_number=14, outcome={},
            )

    def test_outcome_file_cli_preserves_declared_packet(self):
        service = FakeService()
        packet = {"task_ref": f"{self.REPOSITORY}#14", "observed_result": "VALID_NEGATIVE"}
        with tempfile.TemporaryDirectory() as directory:
            evidence_file = Path(directory) / "outcome.json"
            evidence_file.write_text(json.dumps(packet), encoding="utf-8")
            with patch("tools.devflow_read_cli.default_service", return_value=service):
                with patch("builtins.print") as out:
                    status = cli.main([
                        "assess-outcome-observation", "--repository", self.REPOSITORY,
                        "--issue-number", "14", "--outcome-file", str(evidence_file),
                    ])
        self.assertEqual(status, 0)
        self.assertEqual(service.calls, [(
            "assess-outcome-observation", self.REPOSITORY, 14, packet,
        )])
        self.assertEqual(json.loads(out.call_args.args[0])["status"], "DECLARED_ALIGNED")

    def test_malformed_or_duplicate_outcome_json_is_delegated_as_missing_evidence(self):
        for content in ('{"task_ref":"one","task_ref":"two"}', '{bad json'):
            with self.subTest(content=content):
                service = FakeService()
                with tempfile.TemporaryDirectory() as directory:
                    evidence_file = Path(directory) / "outcome.json"
                    evidence_file.write_text(content, encoding="utf-8")
                    with patch("tools.devflow_read_cli.default_service", return_value=service):
                        with patch("builtins.print") as out:
                            status = cli.main([
                                "assess-outcome-observation", "--repository", self.REPOSITORY,
                                "--issue-number", "14", "--outcome-file", str(evidence_file),
                            ])
                self.assertEqual(status, 0)
                self.assertEqual(service.calls, [(
                    "assess-outcome-observation", self.REPOSITORY, 14, None,
                )])
                self.assertEqual(json.loads(out.call_args.args[0])["status"], "NEEDS_EVIDENCE")

    def test_plan_is_rejected_on_non_assessment_cli_operation(self):
        with self.assertRaisesRegex(ValueError, "PLAN_ON_NON_ASSESSMENT_OPERATION"):
            cli.read_operation(
                FakeService(), operation="issue-goal-context", repository=self.REPOSITORY,
                issue_number=14, plan={})

    def test_plan_file_cli_accepts_valid_json_and_keeps_invalid_input_non_blocking(self):
        service = FakeService()
        candidate = {"schema_version": 1, "task_ref": f"{self.REPOSITORY}#14",
                     "steps": [{"id": "step-1", "intent": "Keep the declared runtime behavior"}]}
        with tempfile.TemporaryDirectory() as directory:
            plan_file = Path(directory) / "plan.json"
            plan_file.write_text(json.dumps(candidate), encoding="utf-8")
            with patch("tools.devflow_read_cli.default_service", return_value=service):
                with patch("builtins.print") as out:
                    status = cli.main(["assess-issue-plan", "--repository", self.REPOSITORY,
                                       "--issue-number", "14", "--plan-file", str(plan_file)])
        self.assertEqual(status, 0)
        self.assertEqual(service.calls[0], (
            "assess-issue-plan", self.REPOSITORY, 14,
            {**candidate, "steps": [{**candidate["steps"][0], "declared_effects": []}]},
        ))
        self.assertEqual(json.loads(out.call_args.args[0])["status"], "NEEDS_EVIDENCE")

        with tempfile.TemporaryDirectory() as directory:
            plan_file = Path(directory) / "plan.json"
            plan_file.write_text('{"schema_version":1,"schema_version":1}', encoding="utf-8")
            with patch("tools.devflow_read_cli.default_service") as get_service:
                with patch("builtins.print") as out:
                    status = cli.main(["assess-issue-plan", "--repository", self.REPOSITORY,
                                       "--issue-number", "14", "--plan-file", str(plan_file)])
        get_service.assert_not_called()
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(out.call_args.args[0])["reason_code"], "PLAN_INVALID")

    def test_issue_number_cli_arguments_are_validated_before_service_access(self):
        for arguments, expected in (
            (["issue-goal-context", "--repository", self.REPOSITORY], "INVALID_ISSUE_NUMBER"),
            (["issue-goal-context", "--repository", self.REPOSITORY, "--issue-number", "0"], "INVALID_ISSUE_NUMBER"),
            (["bootstrap", "--repository", self.REPOSITORY, "--issue-number", "14"], "ISSUE_NUMBER_ON_NON_ISSUE_OPERATION"),
        ):
            with self.subTest(arguments=arguments):
                with patch("tools.devflow_read_cli.default_service") as get_service:
                    with patch("builtins.print") as out:
                        self.assertEqual(cli.main(arguments), 2)
                    get_service.assert_not_called()
                self.assertEqual(json.loads(out.call_args.args[0]), {
                    "status": "BLOCKED", "reason_code": expected,
                })

    def test_main_issue_goal_context_json_uses_the_same_shared_service(self):
        service = FakeService()
        with patch("tools.devflow_read_cli.default_service", return_value=service):
            with patch("builtins.print") as out:
                status = cli.main([
                    "issue-goal-context", "--repository", self.REPOSITORY,
                    "--issue-number", "14",
                ])
        self.assertEqual(status, 0)
        result = json.loads(out.call_args.args[0])
        self.assertEqual(result["parent_chain_status"], "COMPLETE")
        self.assertEqual(result["effective_specifications"][0]["source_issue"], f"{self.REPOSITORY}#14")
        self.assertEqual(service.calls, [("issue-goal-context", self.REPOSITORY, 14)])

    def test_main_json_is_raw_core_result_and_not_a_synthetic_success(self):
        service = FakeService()
        with patch("tools.devflow_read_cli.default_service", return_value=service):
            with patch("builtins.print") as out:
                code = cli.main([
                    "inbox", "--repository", self.REPOSITORY,
                    "--recipient", "codex", "--work-status", "AWAITING_REVIEW"])
        self.assertEqual(code, 0)
        data = json.loads(out.call_args.args[0])
        self.assertEqual(data["coverage_status"], "INCOMPLETE")
        self.assertTrue(data["has_unknown_work"])
        self.assertEqual(service.calls[0][0], "inbox")


    def test_main_non_ascii_json_is_portable_to_windows_cp932_stdout(self):
        import io

        service = FakeService()
        service.bootstrap_repository = lambda repository: {
            "repository": repository,
            "label": "\u65e5\u672c\u8a9e \U0001f3b5",
        }
        output_buffer = io.BytesIO()
        # Simulates an ordinary Windows redirected Python stdout using cp932.
        encoded_stdout = io.TextIOWrapper(
            output_buffer, encoding="cp932", write_through=True,
        )
        with patch("tools.devflow_read_cli.default_service", return_value=service):
            with patch("sys.stdout", encoded_stdout):
                result = cli.main(["bootstrap", "--repository", self.REPOSITORY])
        self.assertEqual(result, 0)
        # The wire JSON stays ASCII-safe regardless of the host locale.
        wire_output = output_buffer.getvalue().decode("ascii")
        self.assertEqual(
            json.loads(wire_output),
            {"repository": self.REPOSITORY, "label": "\u65e5\u672c\u8a9e \U0001f3b5"},
        )

    def test_main_utf8_stdout_gets_unescaped_japanese(self):
        service = FakeService()
        service.bootstrap_repository = lambda repository: {"label": "\u65e5\u672c\u8a9e"}
        output_buffer = io.BytesIO()
        stdout = io.TextIOWrapper(output_buffer, encoding="utf-8", write_through=True)
        with patch("tools.devflow_read_cli.default_service", return_value=service):
            with patch("sys.stdout", stdout):
                self.assertEqual(cli.main(["bootstrap", "--repository", self.REPOSITORY]), 0)
        self.assertIn("\u65e5\u672c\u8a9e".encode("utf-8"), output_buffer.getvalue())

    def test_invalid_cli_options_rejected_before_service_access(self):
        cases = [
            ["bootstrap", "--repository", ""],
            ["inbox", "--repository", self.REPOSITORY, "--limit", "0"],
            ["inbox", "--repository", self.REPOSITORY, "--offset", "-1"],
            ["work-view", "--repository", self.REPOSITORY, "--recipient", "claude-code"],
            ["issue-goal-context", "--repository", self.REPOSITORY],
            ["issue-goal-context", "--repository", self.REPOSITORY, "--issue-number", "0"],
            ["bootstrap", "--repository", self.REPOSITORY, "--issue-number", "14"],
        ]
        for arguments in cases:
            with self.subTest(arguments=arguments):
                with patch("tools.devflow_read_cli.default_service") as get_service:
                    with patch("builtins.print") as out:
                        self.assertEqual(cli.main(arguments), 2)
                    get_service.assert_not_called()
                self.assertEqual(json.loads(out.call_args.args[0])["status"], "BLOCKED")

    def test_issue_goal_context_read_failure_uses_redacted_fixed_code(self):
        service = FakeService()
        def blocked(_repository, _issue_number):
            raise DevflowMCPError(
                "private Issue body and response token",
                reason_code="GITHUB_HTTP_403",
            )
        service.get_issue_goal_context = blocked
        with patch("tools.devflow_read_cli.default_service", return_value=service):
            with patch("builtins.print") as out:
                status = cli.main([
                    "issue-goal-context", "--repository", self.REPOSITORY,
                    "--issue-number", "14",
                ])
        self.assertEqual(status, 2)
        self.assertEqual(json.loads(out.call_args.args[0]), {
            "status": "BLOCKED", "reason_code": "GITHUB_HTTP_403",
        })

    def test_inbox_limit_matches_shared_core_boundary(self):
        self.assertEqual(cli.MAX_INBOX_LIMIT, 20)
        service = FakeService()
        with patch("tools.devflow_read_cli.default_service", return_value=service):
            with patch("builtins.print") as out:
                result = cli.main([
                    "inbox", "--repository", self.REPOSITORY,
                    "--recipient", "codex", "--limit", "20",
                ])
        self.assertEqual(result, 0)
        self.assertEqual(service.calls, [
            ("inbox", self.REPOSITORY, "codex", 20, 0, None)])
        self.assertTrue(json.loads(out.call_args.args[0])["has_unknown_work"])

    def test_bad_inbox_options_fail_before_service_and_return_fixed_codes(self):
        cases = [
            (["--limit", "21"], "INVALID_PAGINATION"),
            (["--limit", "100"], "INVALID_PAGINATION"),
            (["--recipient", "not-registered"], "INVALID_RECIPIENT"),
            (["--work-status", ""], "INVALID_WORK_STATUS"),
        ]
        for option, expected in cases:
            with self.subTest(option=option):
                with patch("tools.devflow_read_cli.default_service") as factory:
                    with patch("builtins.print") as out:
                        status = cli.main([
                            "inbox", "--repository", self.REPOSITORY, *option,
                        ])
                self.assertEqual(status, 2)
                factory.assert_not_called()
                self.assertEqual(
                    json.loads(out.call_args.args[0]),
                    {"status": "BLOCKED", "reason_code": expected},
                )

    def test_transport_failure_is_redacted_and_nonzero(self):
        service = FakeService()
        def blocked(_repository):
            raise DevflowMCPError("sensitive URL / secret response text")
        service.bootstrap_repository = blocked
        with patch("tools.devflow_read_cli.default_service", return_value=service):
            with patch("builtins.print") as out:
                self.assertEqual(cli.main(["bootstrap", "--repository", self.REPOSITORY]), 2)
        self.assertEqual(json.loads(out.call_args.args[0]), {
            "status": "BLOCKED", "reason_code": "DEVFLOW_READ_UNAVAILABLE"})

    def test_http_errors_are_distinct_without_exposing_exception_text(self):
        for status, expected in [
            (401, "GITHUB_HTTP_401"),
            (403, "GITHUB_HTTP_403"),
            (404, "GITHUB_HTTP_404"),
            (429, "GITHUB_HTTP_429"),
            (503, "GITHUB_HTTP_OTHER"),
        ]:
            with self.subTest(status=status):
                error = HTTPError("https://invalid.test/private-token", status, "secret", {}, None)
                mapped = _translate_read_error(error)
                self.assertEqual(mapped.reason_code, expected)
                self.assertEqual(cli.failure_reason_code(mapped), expected)
                self.assertNotIn("secret", cli.failure_reason_code(mapped))

    def test_http_403_zero_remaining_has_distinct_redacted_diagnostic(self):
        cases = (
            ({"X-RateLimit-Remaining": "0"}, "GITHUB_HTTP_403_RATE_LIMIT"),
            ({"X-RateLimit-Remaining": " 0 "}, "GITHUB_HTTP_403_RATE_LIMIT"),
            ({"X-RateLimit-Remaining": "1"}, "GITHUB_HTTP_403"),
            ({"X-RateLimit-Remaining": "not-a-number"}, "GITHUB_HTTP_403"),
            ({}, "GITHUB_HTTP_403"),
        )
        for headers, expected in cases:
            with self.subTest(headers=headers):
                error = HTTPError("https://invalid.test/secret-url", 403, "secret", headers, None)
                mapped = _translate_read_error(error)
                self.assertEqual(mapped.reason_code, expected)
                self.assertEqual(cli.failure_reason_code(mapped), expected)
                self.assertNotIn("secret", str(mapped))
                self.assertNotIn("secret", cli.failure_reason_code(mapped))

    def test_network_json_and_unexpected_errors_are_safely_classified(self):
        self.assertEqual(
            cli.failure_reason_code(_translate_read_error(URLError("secret host"))),
            "GITHUB_NETWORK_UNAVAILABLE",
        )
        self.assertEqual(
            cli.failure_reason_code(
                _translate_read_error(json.JSONDecodeError("secret", "secret", 0))
            ),
            "GITHUB_INVALID_JSON",
        )
        self.assertEqual(
            cli.failure_reason_code(DevflowMCPError(
                "secret", reason_code="secret reason injected"
            )),
            "DEVFLOW_READ_UNAVAILABLE",
        )
        self.assertEqual(cli.failure_reason_code(ValueError("secret")), "INVALID_ARGUMENTS")

    def test_missing_control_has_finite_no_trust_bypass_code(self):
        class NoIssuesReader:
            def list_issues(self, _repository, state):
                if state != "open":
                    raise AssertionError("Unexpected read scope")
                return []

        with self.assertRaises(DevflowMCPError) as context:
            DevflowService(NoIssuesReader()).get_repository_control(self.REPOSITORY)
        self.assertEqual(context.exception.reason_code, "CONTROL_NOT_FOUND_OR_UNTRUSTED")

    def test_cli_returns_exact_finite_code_on_known_failure(self):
        service = FakeService()

        def blocked(_repository):
            raise DevflowMCPError(
                "private github url and credential", reason_code="GITHUB_HTTP_403"
            )

        service.bootstrap_repository = blocked
        with patch("tools.devflow_read_cli.default_service", return_value=service):
            with patch("builtins.print") as out:
                self.assertEqual(cli.main([
                    "bootstrap", "--repository", self.REPOSITORY
                ]), 2)
        self.assertEqual(json.loads(out.call_args.args[0]), {
            "status": "BLOCKED", "reason_code": "GITHUB_HTTP_403",
        })

    def test_unknown_operation_is_not_dispatched(self):
        service = FakeService()
        with self.assertRaisesRegex(ValueError, "INVALID_OPERATION"):
            cli.read_operation(service, operation="write", repository=self.REPOSITORY)
        self.assertEqual(service.calls, [])


    def test_core_and_cli_share_single_inbox_limit_default(self):
        import inspect

        from tools import agent_inbox
        from tools.devflow_mcp_core import DevflowService

        self.assertEqual(cli.MAX_INBOX_LIMIT, agent_inbox.MAX_INBOX_TASKS)
        for operation in (DevflowService.get_agent_inbox, DevflowService.get_agent_workspace):
            with self.subTest(operation=operation.__name__):
                self.assertEqual(
                    inspect.signature(operation).parameters["limit"].default,
                    agent_inbox.MAX_INBOX_TASKS,
                )


class NativeCIEvidenceCLITests(unittest.TestCase):
    def setUp(self):
        from tests.test_ci_github_evidence import ReaderFixture, REPO
        self.f = ReaderFixture()
        self.repo = REPO
        self.service = SimpleNamespace(reader=self.f.reader)

    def run_cli(self, args):
        out = io.StringIO()
        with patch("tools.devflow_read_cli.default_service", return_value=self.service) as factory:
            with redirect_stdout(out):
                status = cli.main(args)
        return status, json.loads(out.getvalue()), factory.call_count

    def test_pr_native_metadata_and_candidate_not_tested_tree(self):
        self.f.pr["body"] += "\nPRIVATE_BODY_NOT_RETURNED"
        status, result, calls = self.run_cli(
            ["ci-pr-evidence", "--repository", self.repo, "--pr-number", "7"])
        self.assertEqual((status, calls, len(self.f.calls)), (0, 1, 3))
        self.assertEqual(result["metadata"]["status"], "VALID")
        self.assertEqual(result["candidate"]["kind"], "SYNTHETIC_MERGE")
        self.assertIsNone(result["tested_tree"])
        self.assertNotIn("PRIVATE_BODY_NOT_RETURNED", json.dumps(result))
        self.assertFalse(result["can_authorize_execution"])
        self.assertFalse(result["can_skip_verification"])

    def test_stale_base_does_not_hide_valid_metadata_or_prove_tree(self):
        self.f.branch["commit"]["sha"] = "f" * 40
        status, result, _ = self.run_cli(
            ["ci-pr-evidence", "--repository", self.repo, "--pr-number", "7"])
        self.assertEqual(status, 0)
        self.assertEqual(result["metadata"]["status"], "VALID")
        self.assertEqual(result["candidate"]["reason"], "CANDIDATE_BASE_STALE")
        self.assertIsNone(result["tested_tree"])
        self.assertFalse(result["can_skip_verification"])

    def test_native_run_job_result_not_code_equivalence(self):
        status, result, calls = self.run_cli(
            ["ci-run-evidence", "--repository", self.repo, "--run-id", "42"])
        self.assertEqual((status, calls, len(self.f.calls)), (0, 1, 3))
        self.assertEqual(result["jobs"][0]["native_decision"]["action"], "REUSE_CANDIDATE")
        self.assertIsNone(result["tested_tree"])
        self.assertEqual(result["code_equivalence"]["status"], "UNKNOWN")
        self.assertFalse(result["can_skip_verification"])
        self.assertTrue(result["requires_source_revalidation"])

    def test_partial_unknown_and_native_failure_distinct(self):
        args = ["ci-run-evidence", "--repository", self.repo, "--run-id", "42"]
        self.f.jobs["total_count"] = 2
        code, result, _ = self.run_cli(args)
        self.assertEqual((code, result["status"]), (2, "PARTIAL"))
        self.f.jobs["total_count"] = 1
        self.f.run["conclusion"] = "failure"
        code, result, _ = self.run_cli(args)
        self.assertEqual((code, result["status"], result["run"]["conclusion"]), (0, "OBSERVED", "failure"))
        self.f.failed.add(f"/repos/{self.repo}/actions/runs/42")
        code, result, _ = self.run_cli(args)
        self.assertEqual((code, result["status"]), (2, "UNKNOWN"))

    def test_mixed_or_missing_targets_fail_before_service(self):
        for args, reason in (
            (["ci-pr-evidence", "--repository", self.repo], "INVALID_CI_TARGET"),
            (["ci-run-evidence", "--repository", self.repo, "--run-id", "0"], "INVALID_CI_TARGET"),
            (["ci-pr-evidence", "--repository", self.repo, "--pr-number", "7", "--run-id", "42"], "INVALID_CI_TARGET"),
            (["bootstrap", "--repository", self.repo, "--pr-number", "7"], "CI_TARGET_ON_OTHER_OPERATION"),
            (["ci-run-evidence", "--repository", self.repo, "--run-id", "42", "--request-file", "untrusted.json"], "CI_OPTIONS_CONFLICT"),
            (["ci-pr-evidence", "--repository", self.repo, "--pr-number", "7", "--issue-number", "7"], "CI_OPTIONS_CONFLICT"),
        ):
            with self.subTest(args=args):
                code, result, calls = self.run_cli(args)
                self.assertEqual((code, result["reason_code"], calls), (2, reason, 0))
        self.assertEqual(self.f.calls, [])

    def test_in_process_options_and_exact_types(self):
        for kwargs in ({"pr_number": True}, {"pr_number": 7, "run_id": 42},
                       {"pr_number": 7, "mapped_request": {}},
                       {"pr_number": 7, "allowed_repositories": [self.repo]}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                cli.read_operation(self.service, operation="ci-pr-evidence",
                                   repository=self.repo, **kwargs)
        self.assertEqual(self.f.calls, [])


class RetainedArtifactCLITests(unittest.TestCase):
    def setUp(self):
        from dataclasses import asdict
        from tests.test_ci_github_evidence import RetainedArtifactCandidateTests, REPO, MERGE
        self.fixture = RetainedArtifactCandidateTests()
        self.fixture.setUp()
        self.service = SimpleNamespace(reader=self.fixture.reader)
        self.repo = REPO
        self.packet = {"target_sha": MERGE, "producer": asdict(self.fixture.producer)}

    def run_request(self, raw, *extra):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "request.json"
            path.write_text(raw, encoding="utf-8")
            out = io.StringIO()
            with patch("tools.devflow_read_cli.default_service", return_value=self.service) as factory:
                with patch("tools.devflow_read_cli.datetime") as clock, redirect_stdout(out):
                    clock.now.return_value = self.fixture.fixture.now
                    code = cli.main(["ci-artifact-evidence", "--repository", self.repo,
                                     "--pr-number", "7", "--run-id", "42",
                                     "--request-file", str(path), *extra])
            return code, json.loads(out.getvalue()), factory.call_count

    def test_cli_reuses_existing_candidate_and_never_admits_producer(self):
        code, result, calls = self.run_request(json.dumps(self.packet))
        self.assertEqual((code, calls), (0, 1))
        self.assertEqual(result["decision"]["action"], "REUSE_CANDIDATE")
        self.assertFalse(result["producer_approval_verified"])
        self.assertFalse(result["can_authorize_execution"])
        self.assertFalse(result["can_skip_verification"])
        self.assertFalse(result["can_authorize_publication"])

    def test_unknown_evidence_and_conflicting_inputs_remain_distinct(self):
        self.fixture.fixture.f.run["pull_requests"] = []
        code, result, calls = self.run_request(json.dumps(self.packet))
        self.assertEqual((code, calls), (2, 1))
        self.assertEqual(result["reason"], "ARTIFACT_PR_ASSOCIATION_UNPROVEN")
        code, result, calls = self.run_request(json.dumps(self.packet), "--issue-number", "7")
        self.assertEqual((code, calls, result["reason_code"]), (2, 0, "CI_OPTIONS_CONFLICT"))

    def test_invalid_declarations_rejected_before_service(self):
        for raw in ("{}", "[]", '{"target_sha": "a", "target_sha": "b"}',
                    json.dumps(dict(self.packet, target_sha="bad")),
                    json.dumps(dict(self.packet, producer=dict(self.packet["producer"], repository_id=True))),
                    json.dumps(dict(self.packet, producer=dict(self.packet["producer"], approved=True)))):
            with self.subTest(raw=raw):
                code, result, calls = self.run_request(raw)
                self.assertEqual((code, calls, result["reason_code"]),
                                 (2, 0, "INVALID_CI_ARTIFACT_REQUEST"))
        self.assertEqual(self.fixture.fixture.f.calls, [])


class NativeCandidateCLITests(unittest.TestCase):
    def setUp(self):
        from dataclasses import asdict
        from tests.test_ci_github_evidence import NativeCandidateEvidenceTests, REPO
        self.fixture = NativeCandidateEvidenceTests()
        self.fixture.setUp()
        self.service = SimpleNamespace(reader=self.fixture.reader)
        self.repo = REPO
        self.packet = {"producer": asdict(self.fixture.producer)}

    def run_request(self, raw, *extra):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "request.json"
            path.write_text(raw, encoding="utf-8")
            out = io.StringIO()
            with patch("tools.devflow_read_cli.default_service", return_value=self.service) as factory:
                with redirect_stdout(out):
                    code = cli.main(["ci-candidate-evidence", "--repository", self.repo,
                                     "--pr-number", "7", "--request-file", str(path), *extra])
            return code, json.loads(out.getvalue()), factory.call_count

    def test_cli_observes_same_native_candidate_without_authority(self):
        code, result, calls = self.run_request(json.dumps(self.packet))
        self.assertEqual((code, calls), (0, 1))
        self.assertEqual(result["historical_candidate_decision"]["action"], "REUSE_CANDIDATE")
        for key in ("producer_approval_verified", "can_authorize_execution",
                    "can_authorize_merge", "can_skip_verification"):
            self.assertFalse(result[key])
        self.assertIsNone(result["tested_tree"])

    def test_unknown_native_evidence_is_not_success(self):
        self.fixture.f.run.update(status="in_progress", conclusion=None)
        code, result, calls = self.run_request(json.dumps(self.packet))
        self.assertEqual((code, calls, result["status"]), (2, 1, "UNKNOWN"))
        self.assertEqual(result["native_run_outcome"], "in_progress")
        self.assertFalse(result["can_authorize_execution"])

    def test_invalid_and_conflicting_requests_fail_before_service(self):
        producer = self.packet["producer"]
        for raw in ("{}", "[]", '{"producer": {}, "producer": {}}',
                    json.dumps({"producer": dict(producer, repository_id=True)}),
                    json.dumps({"producer": dict(producer, approved=True)}),
                    json.dumps({"producer": dict(producer, required_jobs=[["verify", "bad"]])})):
            with self.subTest(raw=raw):
                code, result, calls = self.run_request(raw)
                self.assertEqual((code, calls, result["reason_code"]),
                                 (2, 0, "INVALID_CI_CANDIDATE_REQUEST"))
        code, result, calls = self.run_request(json.dumps(self.packet), "--run-id", "42")
        self.assertEqual((code, calls, result["reason_code"]), (2, 0, "INVALID_CI_TARGET"))
        self.assertEqual(self.fixture.f.calls, [])

    def test_in_process_rejects_candidate_request_on_other_operation(self):
        with self.assertRaises(ValueError):
            cli.read_operation(self.service, operation="ci-pr-evidence",
                               repository=self.repo, pr_number=7,
                               candidate_request=self.packet)
        self.assertEqual(self.fixture.f.calls, [])


if __name__ == "__main__":
    unittest.main()
