from __future__ import annotations

import fnmatch
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "project-sync-tests.yml"


class ProjectSyncTestsWorkflowTests(unittest.TestCase):
    def test_invalid_pr_metadata_precedes_dependency_install_and_tests(self) -> None:
        source = WORKFLOW.read_text(encoding="utf-8")
        verify = source.split("  verify:", 1)[1].split("  mcp-stdio-python311:", 1)[0]
        metadata = verify.index("      - name: Validate PR owner metadata")
        install = verify.index("      - name: Install MCP runtime dependencies")
        unit = verify.index("      - name: Unit tests")
        self.assertLess(metadata, install)
        self.assertLess(install, unit)
        self.assertIn("if: github.event_name == 'pull_request'", verify[metadata:install])
        self.assertNotIn("continue-on-error:", verify[metadata:install])

    def test_independent_pr_metadata_workflow_uses_the_existing_validator(self) -> None:
        source = (ROOT / ".github" / "workflows" / "pr-owner-metadata.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("types: [opened, synchronize, reopened, edited]", source)
        required = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("types: [opened, synchronize, reopened]", required)
        self.assertNotIn("types: [opened, synchronize, reopened, edited]", required)
        self.assertIn("  pr-owner-metadata:", source)
        self.assertIn("  contents: read", source)
        self.assertIn("persist-credentials: false", source)
        self.assertNotIn("pull_request_target:", source)
        self.assertNotIn("continue-on-error:", source)
        self.assertNotIn("pip install", source)
        self.assertNotIn("unittest", source)
        self.assertNotIn("py_compile", source)
        self.assertNotIn("mcp-stdio", source)
        command = (
            'python -m tools.control_semantic_postmerge_event '
            '--validate-pr-owner-metadata --event-path "$GITHUB_EVENT_PATH" '
            '--repository "$GITHUB_REPOSITORY"'
        )
        # The independent native check and the migration-era required gate
        # use the exact same validator and the same native event input.
        for text in (source, WORKFLOW.read_text(encoding="utf-8")):
            normalized = " ".join(text.split())
            self.assertIn(command, normalized)

    def test_main_push_filter_covers_feature_spec_and_operations_routes(self) -> None:
        workflow = WORKFLOW.read_text(encoding="utf-8")
        push = re.search(
            r"(?ms)^  push:\s*\n(?P<section>.*?)(?=^[A-Za-z_][A-Za-z0-9_-]*:|\Z)",
            workflow,
        )
        self.assertIsNotNone(push, "push trigger must be declared")
        branches = re.search(
            r"(?m)^    branches:\s*\[([^\]]*)\]\s*$", push.group("section")
        )
        self.assertIsNotNone(branches, "push trigger must declare its branches")
        branch_names = [name.strip().strip("'\"") for name in branches.group(1).split(",")]
        self.assertIn("main", branch_names, "Required push gate must include main")

        paths = re.search(
            r"(?ms)^    paths:\s*\n(?P<list>(?:^      - .*\n)+)",
            push.group("section"),
        )
        self.assertIsNotNone(paths, "push trigger must have an explicit path list")
        patterns = re.findall(r"^      - ['\"]([^'\"]+)['\"]\s*$", paths.group("list"), re.MULTILINE)
        self.assertIn("features/**", patterns, "feature routes must trigger main verification")
        self.assertIn("docs/spec/**", patterns, "canonical specs must trigger main verification")
        self.assertTrue(
            (ROOT / "docs" / "spec" / "DEVELOPMENT_RECONCILIATION.md").is_file(),
            "representative current specification must exist",
        )
        for spec_path in (
            "docs/spec/DEVELOPMENT_RECONCILIATION.md",
            "docs/spec/examples/chat-worker-bootstrap/01-broad-instruction-fresh-claim.json",
        ):
            with self.subTest(spec_path=spec_path):
                self.assertTrue(
                    any(fnmatch.fnmatchcase(spec_path, pattern) for pattern in patterns),
                    f"canonical specification path must match the main push filters: {spec_path}",
                )

        self.assertIn(
            "docs/operations/**",
            patterns,
            "operational guidance and its nested templates must trigger main verification",
        )
        for operations_path in (
            "docs/operations/AGENT_OPERATING_MANUAL.md",
            "docs/operations/templates/verified-artifacts-pilot.yml",
        ):
            with self.subTest(operations_path=operations_path):
                self.assertTrue(
                    (ROOT / operations_path).is_file(),
                    f"representative operational source must exist: {operations_path}",
                )
                self.assertTrue(
                    any(fnmatch.fnmatchcase(operations_path, pattern) for pattern in patterns),
                    f"operational source must match the main push filters: {operations_path}",
                )

        for reference_path in (
            "actions/reference-verify/action.yml",
            "tools/reference_verify_native.py",
            "actions/reference-verify/package-path.ps1",
            "actions/reference-verify/reference-host-policy.toml",
            "actions/reference-verify/reference-host-policy.sha256",
            "templates/bootstrap/verify.yml",
        ):
            with self.subTest(reference_path=reference_path):
                self.assertTrue((ROOT / reference_path).is_file())
                self.assertTrue(
                    any(fnmatch.fnmatchcase(reference_path, pattern) for pattern in patterns),
                    f"central Verify source must trigger main verification: {reference_path}",
                )

        jobs = re.search(
            r"(?ms)^jobs:\s*\n(?P<section>.*?)(?=^[A-Za-z_][A-Za-z0-9_-]*:|\Z)",
            workflow,
        )
        self.assertIsNotNone(jobs, "Required workflow must declare jobs")
        self.assertRegex(
            jobs.group("section"),
            r"(?m)^  verify:\s*$",
            "Required verify job must remain present",
        )


    def test_draft_pr_lifecycle_skips_only_advisory_runner(self) -> None:
        source = (ROOT / ".github" / "workflows" / "review-readiness.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("types: [opened, reopened, synchronize, edited, ready_for_review]", source)
        self.assertIn("  pull_request_review:\n    types: [submitted, edited, dismissed]", source)
        self.assertIn("  issue_comment:\n    types: [created, edited]", source)
        gate = re.search(r"(?ms)^    if: >-\n(?P<expr>.*?)^    runs-on:", source)
        self.assertIsNotNone(gate)
        self.assertEqual(
            " ".join(gate.group("expr").split()),
            "(github.event_name != 'pull_request' || github.event.pull_request.draft == false) && "
            "(github.event_name != 'issue_comment' || "
            "(github.event.issue.pull_request != null && github.event.comment.user.id == 199175422))",
        )
        self.assertIn("python tools/review_readiness.py", source)
        self.assertNotIn("continue-on-error:", source)


if __name__ == "__main__":
    unittest.main()
