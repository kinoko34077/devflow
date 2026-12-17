"""Deterministic subprocess server used by the public MCP contract tests."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import devflow_mcp  # noqa: E402
from tools.agent_inbox import validate_inbox_options  # noqa: E402
from tools.devflow_mcp_core import DevflowService, DevflowMCPError  # noqa: E402
from tests.test_ci_github_evidence import NativeCandidateEvidenceTests, ReaderFixture, REPO  # noqa: E402


class FixedReader:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.ci = ReaderFixture()
        self.ci.pr["body"] += "\nPRIVATE_BODY_NOT_RETURNED"

    def get_pull_request(self, repository, number):
        if (repository, number) != (REPO, 7):
            raise DevflowMCPError("fixture source unavailable")
        return self.ci.reader.get_pull_request(repository, number)

    def get_git_commit(self, repository, sha):
        return self.ci.reader.get_git_commit(repository, sha)

    def get_branch_head(self, repository, branch):
        return self.ci.reader.get_branch_head(repository, branch)

    def get_action_run(self, repository, run_id):
        if repository != REPO or run_id not in (42, 43, 44):
            raise DevflowMCPError("fixture source unavailable")
        return self.ci.reader.get_action_run(repository, 42) | {
            "id": run_id, "conclusion": "failure" if run_id == 43 else "success",
        }

    def get_latest_action_jobs(self, repository, run_id):
        packet = self.ci.reader.get_latest_action_jobs(repository, 42)
        return {
            "total_count": 2 if run_id == 44 else 1,
            "jobs": [job | {"run_id": run_id} for job in packet["jobs"]],
        }

    def get_issue(self, repository: str, issue_number: int) -> dict[str, Any]:
        self.calls.append(
            {
                "method": "get_issue",
                "repository": repository,
                "issue_number": issue_number,
            }
        )
        return {
            "number": issue_number,
            "title": "MCP contract fixture",
            "state": "open",
            "body": "## Purpose\n\nExercise the MCP contract.\n",
            "repository_url": f"https://api.github.com/repos/{repository}",
            "html_url": f"https://github.com/{repository}/issues/{issue_number}",
            "updated_at": "2026-11-17T00:00:00Z",
        }


class RecordingService:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.reader = FixedReader()
        self.assessor = DevflowService(self.reader)
        # Give plan assessment a source identity so stdio contract tests can
        # exercise the matching and mismatch advisory branches without a live read.
        self.assessor.get_issue_goal_context = lambda repository, issue_number: {
            "source_contexts": [{"issue_ref": f"{repository}#{issue_number}"}],
            "effective_specifications": [],
        }

    def __getattr__(self, name: str):
        def invoke(*args: Any, **kwargs: Any) -> Any:
            if name in {"get_agent_inbox", "get_agent_workspace"}:
                recipient = args[1] if len(args) > 1 else "claude-code"
                validate_inbox_options(
                    recipient,
                    kwargs.get("limit", 20),
                    kwargs.get("offset", 0),
                    kwargs.get("work_status"),
                )
            if name in {"assess_issue_plan", "assess_outcome_observation"}:
                result = getattr(self.assessor, name)(*args, **kwargs)
            elif name == "get_repository_control" and args == ("OUTPUT_FAILURE_SENTINEL",):
                result = object()
            elif name == "list_managed_repositories":
                result = ["kinoko34077/devflow"]
            elif name == "get_issue":
                repository, issue_number = args
                result = {
                    "repository": repository,
                    "issue_number": issue_number,
                    "title": "MCP contract fixture",
                    "state": "open",
                    "body": "## Purpose\n\nExercise the MCP contract.\n",
                    "sections": {"Purpose": "Exercise the MCP contract."},
                    "updated_at": "2026-11-17T00:00:00Z",
                    "url": f"https://github.com/{repository}/issues/{issue_number}",
                }
            else:
                result = None
            self.calls.append({"tool": name, "args": list(args), "kwargs": kwargs})
            if name == "get_sync_health":
                result = {"calls": list(self.calls), "source_reads": list(self.reader.calls)}
            elif name not in {
                "list_managed_repositories",
                "get_repository_control",
                "get_issue",
                "assess_issue_plan",
                "assess_outcome_observation",
            }:
                result = {"tool": name, "calls": list(self.calls)}
            return result

        return invoke


SERVICE = RecordingService()
if sys.argv[1:] == ["--candidate-fixture"]:
    candidate_fixture = NativeCandidateEvidenceTests()
    candidate_fixture.setUp()
    SERVICE.reader = candidate_fixture.reader
devflow_mcp.default_service = lambda: SERVICE
# The contract subprocess must never read an operator's actual personal cache.
devflow_mcp.get_configured_billing_observation = (
    lambda include_amounts=False: {
        "schema": "devflow.github-billing-ui-observation.v1",
        "status": "UNKNOWN",
        "reason": "TEST_CONTRACT_FAKE_NO_LOCAL_BILLING_ACCESS",
        "verified_for_dispatch": False,
        "include_amounts_requested": include_amounts,
    }
)


if __name__ == "__main__":
    devflow_mcp.mcp.run()
