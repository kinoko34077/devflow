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

    def test_required_jobs_confirm_the_event_candidate_before_execution(self) -> None:
        source = WORKFLOW.read_text(encoding="utf-8")
        for job, first_execution in (
            ("verify", "Install MCP runtime dependencies"),
            ("mcp-stdio-python311", "Install pinned MCP runtime dependencies"),
        ):
            with self.subTest(job=job):
                body = source.split(f"  {job}:" + chr(10), 1)[1]
                if job == "verify":
                    body = body.split("  mcp-stdio-python311:", 1)[0]
                marker = body.index("      - name: Confirm candidate checkout ${{ github.sha }}")
                self.assertIn("ref: ${{ github.sha }}", body[:marker])
                self.assertIn('test "$(git rev-parse HEAD)" = "$GITHUB_SHA"', body)
                self.assertLess(marker, body.index(f"      - name: {first_execution}"))
                self.assertNotIn("continue-on-error:", body)
        self.assertIn("- '.github/workflows/pr-owner-metadata.yml'", source)

    def test_independent_compile_precedes_dependency_install_and_unit_tests(self) -> None:
        source = WORKFLOW.read_text(encoding="utf-8")
        verify = source.split("  verify:", 1)[1].split("  mcp-stdio-python311:", 1)[0]
        metadata = verify.index("      - name: Validate PR owner metadata")
        compile_check = verify.index("      - name: Compile check")
        install = verify.index("      - name: Install MCP runtime dependencies")
        unit = verify.index("      - name: Unit tests")
        self.assertLess(metadata, compile_check)
        self.assertLess(compile_check, install)
        self.assertLess(install, unit)
        self.assertIn("id: candidate", verify[:metadata])
        self.assertIn("id: python", verify[:metadata])
        self.assertIn("id: metadata", verify[metadata:compile_check])
        self.assertIn("python -m py_compile", verify[compile_check:install])
        # A failed compile is still a failed job, but independent install
        # and unit steps may proceed when their own prerequisites passed.
        install_step = verify[install:unit]
        self.assertIn("id: install", install_step)
        self.assertIn("!cancelled()", install_step)
        self.assertIn("steps.candidate.outcome == 'success'", install_step)
        self.assertIn("steps.python.outcome == 'success'", install_step)
        self.assertIn("(github.event_name == 'push' || steps.metadata.outcome == 'success')", install_step)
        self.assertIn("!cancelled() && steps.install.outcome == 'success'", verify[unit:])
        self.assertNotIn("continue-on-error:", verify)

    def test_initial_publication_consumer_matches_protected_pin(self) -> None:
        verify = WORKFLOW.read_text(encoding="utf-8").split("  verify:", 1)[1].split("  mcp-stdio-python311:", 1)[0]
        publish = (ROOT / ".github/workflows/maintenance-audit.yml").read_text(encoding="utf-8")
        marker = verify.index("      - name: Checkout exact public EC initial-publication consumer")
        self.assertLess(verify.index("      - name: Unit tests"), marker)
        checkout, checks = verify[marker:].split("      - name: Verify pinned initial-publication contract", 1)
        pin = re.search(r"ref: ([0-9a-f]{40})", checkout).group(1)
        protected = publish.split("      - name: Checkout public EC for initial retirement or reconciliation", 1)[1].split("      - name:", 1)[0]
        self.assertIn("ref: " + pin, protected)
        self.assertIn("persist-credentials: false", checkout)
        self.assertIn("repository: kinoko34077/execution-coordinator", checkout)
        self.assertIn("DEVFLOW_REQUIRE_INITIAL_EC_PIN: '1'", checks)
        self.assertIn("PYTHONPATH: ${{ github.workspace }}/consumer/src", checks)
        self.assertIn('test "$(git -C consumer rev-parse HEAD)" = ' + repr(pin), checks)
        self.assertIn("test_accepted_producer_flags_do_not_admit_ec_execution", checks)
        self.assertIn('python -B tests/initial_review_contract_integration.py "$GITHUB_WORKSPACE"', checks)
        self.assertNotIn("continue-on-error:", verify)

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
            "templates/bootstrap/pr-owner-metadata.yml",
            "templates/bootstrap/pr-owner-metadata-dynamic.yml",
            ".devflow/native-ci-producer.json",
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
            "(github.event.issue.pull_request != null && github.event.issue.state == 'open' && "
            "github.event.comment.user.id == 199175422 && "
            "!contains(github.event.comment.body, '\"status\":\"running\"')))",
        )
        self.assertIn("python tools/review_readiness.py", source)
        self.assertNotIn("continue-on-error:", source)


if __name__ == "__main__":
    unittest.main()
