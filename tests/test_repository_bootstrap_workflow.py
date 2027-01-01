from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "repository-bootstrap.yml"
CLI = ROOT / "scripts" / "repository_bootstrap.py"


class RepositoryBootstrapWorkflowTests(unittest.TestCase):
    def test_workflow_is_issue_event_only_and_has_required_types(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("issues:", text)
        self.assertIn("opened", text)
        self.assertIn("edited", text)
        self.assertIn("reopened", text)
        self.assertNotIn("pull_request_target", text)
        self.assertNotIn("schedule:", text)

    def test_noncandidate_issue_events_skip_runner_before_actor_admission(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        admission = text[text.index("  actor-admission:"):text.index("  validate:")]
        prefix = re.search(r'^TITLE_PREFIX = "([^"]+)"$', CLI.read_text(encoding="utf-8"), re.M)
        self.assertIsNotNone(prefix)
        condition = "    if: ${{ startsWith(github.event.issue.title, '" + prefix.group(1) + "') && github.event.issue.state == 'open' }}"
        self.assertIn(condition, admission.splitlines())
        self.assertLess(admission.index(condition), admission.index("runs-on:"))
        self.assertIn("needs: actor-admission", text)
        self.assertIn("needs: [actor-admission, validate, prepare-reference]", text)

    def test_validation_job_has_no_bootstrap_secret_and_provision_is_gated(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        validate_start = text.index("  validate:")
        provision_start = text.index("  provision:")
        validate_block = text[validate_start:provision_start]
        provision_block = text[provision_start:]

        self.assertNotIn("REPOSITORY_BOOTSTRAP_TOKEN", validate_block)
        self.assertIn("needs: [actor-admission, validate, prepare-reference]", provision_block)
        self.assertIn("needs.validate.outputs.valid == 'true'", provision_block)
        self.assertIn("needs.validate.outputs.authorized == 'true'", provision_block)
        self.assertIn("REPOSITORY_BOOTSTRAP_TOKEN", provision_block)
        self.assertIn("secrets.REPOSITORY_BOOTSTRAP_TOKEN", provision_block)

    def test_no_secret_actor_admission_job_gates_validation_and_provision(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        admission_start = text.index("  actor-admission:")
        validate_start = text.index("  validate:")
        provision_start = text.index("  provision:")
        admission_block = text[admission_start:validate_start]
        validate_block = text[validate_start:provision_start]
        provision_block = text[provision_start:]

        self.assertIn("permissions:", admission_block)
        self.assertIn("contents: read", admission_block)
        self.assertNotIn("issues: write", admission_block)
        self.assertNotIn("REPOSITORY_BOOTSTRAP_TOKEN", admission_block)
        self.assertIn("admit-event", admission_block)
        self.assertIn("github.actor_id", admission_block)
        self.assertIn("github.triggering_actor", admission_block)
        self.assertIn("needs: actor-admission", validate_block)
        self.assertRegex(
            validate_block,
            r"(?m)^\s*if: \$\{\{ github\.triggering_actor == github\.actor "
            r"&& needs\.actor-admission\.outputs\.admitted == 'true' \}\}$",
        )
        self.assertIn("needs: [actor-admission, validate, prepare-reference]", provision_block)
        prepare = text[text.index("  prepare-reference:"):provision_start]
        self.assertIn("needs: [actor-admission, validate]", prepare)
        self.assertIn("needs.validate.outputs.reference_base == 'true'", prepare)
        # Compare the entire job permission map, not just presence of one key.
        permission_block = re.search(r"(?m)^    permissions:\n((?:      [^\n]+\n)+)", prepare)
        self.assertIsNotNone(permission_block)
        self.assertEqual(permission_block.group(1).splitlines(),
                         ["      contents: read", "      issues: read"])
        self.assertNotIn("REPOSITORY_BOOTSTRAP_TOKEN", prepare)
        self.assertIn("issues: read", prepare)
        self.assertNotIn("issues: write", prepare)
        self.assertNotIn("secrets.", prepare)
        self.assertIn("persist-credentials: false", prepare)
        self.assertIn("prepare-reference-event", prepare)
        self.assertIn("packet: ${{ steps.prepare.outputs.packet }}", prepare)
        for gate in (
            "!cancelled()", "github.triggering_actor == github.actor",
            "needs.actor-admission.result == 'success'", "needs.validate.result == 'success'",
            "needs.actor-admission.outputs.admitted == 'true'", "needs.validate.outputs.valid == 'true'",
            "needs.validate.outputs.authorized == 'true'",
            "(needs.validate.outputs.reference_base != 'true' && needs.prepare-reference.result == 'skipped')",
            "(needs.validate.outputs.reference_base == 'true' && needs.prepare-reference.result == 'success' && needs.prepare-reference.outputs.packet != '')",
            "REFERENCE_SEED_PACKET: ${{ needs.prepare-reference.outputs.packet }}",
        ):
            self.assertIn(gate, provision_block)
        self.assertNotIn("prepare-reference-event", provision_block)

    def test_external_actions_are_pinned_to_full_commit_sha(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        refs = re.findall(r"uses:\s*[^@\s]+@([^\s#]+)", text)
        self.assertGreaterEqual(len(refs), 2)
        for ref in refs:
            self.assertRegex(ref, r"^[0-9a-f]{40}$")

    def test_bootstrap_pins_new_caller_to_exact_checked_out_executor_sha(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        script = CLI.read_text(encoding="utf-8")
        self.assertIn('test "$(git rev-parse HEAD)" = "$GITHUB_SHA"', workflow)
        self.assertIn('devflow_sha=os.environ.get("GITHUB_SHA", "")', script)

    def test_cli_exposes_validate_and_execute_without_embedding_secret_name_as_value(self):
        text = CLI.read_text(encoding="utf-8")
        self.assertIn("validate-event", text)
        self.assertIn("execute-event", text)
        self.assertIn("GITHUB_EVENT_PATH", text)
        self.assertIn("REPOSITORY_BOOTSTRAP_TOKEN", text)
        self.assertIn("DEVFLOW_TOKEN", text)
        self.assertNotRegex(text, r"REPOSITORY_BOOTSTRAP_TOKEN\s*=\s*['\"][^'\"]+['\"]")


if __name__ == "__main__":
    unittest.main()
