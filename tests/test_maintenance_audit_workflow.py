import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest


ROOT = pathlib.Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "maintenance-audit.yml"


class MaintenanceAuditWorkflowScheduleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = WORKFLOW.read_text(encoding="utf-8")
        cls.audit = cls.text.split("\n  audit:\n", 1)[1].split(
            "\n  publish:\n", 1
        )[0]
        cls.publish = cls.text.split("\n  publish:\n", 1)[1].split(
            "\n  catalog-maintenance-publish:\n", 1
        )[0]
        cls.projection_cache = cls.text.split("\n  projection-cache:\n", 1)[1].split("\n  supply-credential-check:\n", 1)[0]

    def test_daily_schedule_is_exact_and_non_cancelling(self):
        self.assertIn("schedule:", self.text)
        self.assertIn("- cron: '30 13 * * *'", self.text)
        self.assertIn("concurrency:", self.audit)
        self.assertIn(
            "group: maintenance-audit-${{ github.repository }}",
            self.audit,
        )
        self.assertIn("cancel-in-progress: false", self.audit)

    def test_schedule_can_enter_only_read_only_audit_job(self):
        self.assertIn(
            "github.event.schedule == '30 13 * * *'",
            self.audit,
        )
        self.assertIn(
            "github.event_name == 'workflow_dispatch' && inputs.mode == 'audit'",
            self.audit,
        )
        self.assertIn(
            "if: ${{ github.event_name == 'workflow_dispatch' && inputs.mode == 'publish' && github.ref == 'refs/heads/main' && github.actor_id == '79015263' && github.triggering_actor == 'kinoko34077' }}",
            self.publish,
        )
        self.assertIn("MAINTENANCE_AUDIT_TOKEN:", self.audit)
        self.assertNotIn("MAINTENANCE_SUPPLY_TOKEN:", self.audit)
        self.assertNotIn("MAINTENANCE_SYNC_TOKEN:", self.audit)
        self.assertNotIn("--apply", self.audit)

    def test_projection_cache_has_distinct_central_schedule_and_non_cancelling_concurrency(self):
        self.assertIn("- cron: '10 5,17 * * *'", self.text)
        self.assertIn(
            "github.event.schedule == '30 13 * * *'",
            self.audit,
        )
        self.assertIn(
            "github.event.schedule == '10 5,17 * * *'",
            self.projection_cache,
        )
        self.assertIn(
            "group: devflow-control-writes-${{ github.repository }}",
            self.projection_cache,
        )
        self.assertIn("cancel-in-progress: false", self.projection_cache)
        self.assertNotIn("schedule:", self.publish)

    def test_privileged_manual_modes_require_owner_numeric_actor(self):
        for name in ("publish", "catalog-maintenance-publish", "catalog-maintenance-complete", "supply-credential-check"):
            with self.subTest(job=name):
                section = self.text.split("\n  " + name + ":\n", 1)[1]
                section = re.split(r"\n  [a-z][a-z-]*:\n", section, maxsplit=1)[0]
                self.assertIn("github.actor_id == '79015263'", section)
                self.assertIn("github.ref == 'refs/heads/main'", section)
                self.assertIn("environment:", section)
                self.assertIn("name: maintenance-supply", section)

    def test_projection_cache_manual_gate_preserves_unattended_schedule(self):
        condition = next(line for line in self.projection_cache.splitlines() if line.strip().startswith("if:"))
        self.assertIn("github.event_name == 'schedule'", condition)
        self.assertIn("github.event.schedule == '10 5,17 * * *'", condition)
        self.assertIn("inputs.mode == 'projection-cache' && github.actor_id == '79015263'", condition)
        self.assertIn("||", condition)

    def test_projection_cache_retries_only_same_fenced_producer_once(self):
        self.assertIn("run_projection_cache() {", self.projection_cache)
        self.assertIn("if ! run_projection_cache; then", self.projection_cache)
        self.assertIn("sleep 10", self.projection_cache)
        self.assertIn("run_projection_cache\n          fi", self.projection_cache)
        self.assertEqual(self.projection_cache.count("--apply"), 2)
        self.assertNotIn("continue-on-error:", self.projection_cache)
        self.assertNotIn("repository_dispatch", self.projection_cache)

    def test_scheduled_projection_cache_uses_fleet_mode_without_target_inputs(self):
        self.assertIn("--fleet", self.projection_cache)
        self.assertIn("github.event_name == 'schedule'", self.projection_cache)
        self.assertIn(
            "github.event_name == 'workflow_dispatch' && inputs.mode == 'projection-cache'",
            self.projection_cache,
        )
        self.assertIn("issues: write", self.projection_cache)
        self.assertNotIn("MAINTENANCE_SUPPLY_TOKEN", self.projection_cache)

    def test_manual_projection_cache_without_target_reuses_same_central_fleet_job(self):
        self.assertIn(
            '-z "$CACHE_REPOSITORY" && -z "$CACHE_CONTROL"',
            self.projection_cache,
        )
        self.assertIn(
            'requires both repository and control, or neither for fleet mode',
            self.projection_cache,
        )
    def test_manual_maintenance_select_is_read_only(self):
        self.assertIn("- maintenance-select", self.text)
        self.assertIn("inputs.mode == 'maintenance-select'", self.text)
        select_job = self.text.split("\n  maintenance-select:\n", 1)[1].split("\n  publish:\n", 1)[0]
        self.assertIn("python scripts/maintenance_audit.py select-maintenance", select_job)
        self.assertIn("maintenance-selection.json", select_job)
        self.assertNotIn("--apply", select_job)
        self.assertNotIn("issues: write", select_job)
        self.assertNotIn("MAINTENANCE_SUPPLY_TOKEN", select_job)

    def test_manual_portfolio_maintenance_select_is_read_only(self):
        self.assertIn("- maintenance-select-portfolio", self.text)
        self.assertIn("inputs.mode == 'maintenance-select-portfolio'", self.text)
        select_job = self.text.split("\n  maintenance-select:\n", 1)[1].split(
            "\n  publish:\n",
            1,
        )[0]
        self.assertIn(
            "python scripts/maintenance_audit.py select-maintenance-portfolio",
            select_job,
        )
        self.assertIn("maintenance-selection.json", select_job)
        self.assertNotIn("--apply", select_job)
        self.assertNotIn("issues: write", select_job)
        self.assertNotIn("MAINTENANCE_SUPPLY_TOKEN", select_job)

    def test_manual_catalog_publish_and_withdraw_modes_are_explicit_and_not_scheduled(self):
        self.assertIn("- maintenance-publish", self.text)
        self.assertIn("- maintenance-withdraw", self.text)
        self.assertIn("inputs.mode == 'maintenance-publish'", self.text)
        self.assertIn("inputs.mode == 'maintenance-withdraw'", self.text)
        job = self.text.split("\n  catalog-maintenance-publish:\n", 1)[1].split(
            "\n  projection-cache:\n",
            1,
        )[0]
        self.assertIn("MAINTENANCE_SUPPLY_TOKEN", job)
        self.assertIn("publish-maintenance", job)
        self.assertIn("withdraw-maintenance", job)
        self.assertIn("expected_maintenance_plan_sha256:", self.text)
        self.assertIn('--expected-plan-sha256 "$EXPECTED_MAINTENANCE_PLAN_SHA256"', job)
        self.assertIn('expected maintenance plan digest is only valid for maintenance-publish', job)
        self.assertIn("--apply", job)
        self.assertNotIn("schedule:", job)
        self.assertNotIn("issues: write", job)

    def test_supply_secret_is_scoped_only_to_four_main_only_environment_jobs(self):
        # This is a source contract check; GitHub's main-only environment
        # branch policy and secret inventory require independent API readback.
        sections = re.split(r"\n  ([a-z][a-z0-9-]*):\n", "\n" + self.text)[1:]
        jobs = dict(zip(sections[::2], sections[1::2]))
        secret_reference = (
            "MAINTENANCE_SUPPLY_TOKEN: "
            "${{ secrets.MAINTENANCE_SUPPLY_TOKEN }}"
        )
        protected_jobs = {
            "publish",
            "catalog-maintenance-publish",
            "catalog-maintenance-complete",
            "supply-credential-check",
        }

        self.assertEqual(4, self.text.count(secret_reference))
        for name, source in jobs.items():
            with self.subTest(job=name):
                if name in protected_jobs:
                    self.assertIn("    environment:\n      name: maintenance-supply\n      deployment: false", source)
                    self.assertIn("github.ref == 'refs/heads/main'", source)
                    self.assertIn("github.event_name == 'workflow_dispatch'", source)
                    self.assertIn(secret_reference, source)
                    self.assertNotIn("schedule:", source)
                else:
                    self.assertNotIn(secret_reference, source)
                    self.assertNotIn("name: maintenance-supply", source)

    def test_supply_credential_check_is_main_only_environment_read_only(self):
        self.assertIn("- supply-credential-check", self.text)
        job = self.text.split("\n  supply-credential-check:\n", 1)[1]
        self.assertIn("inputs.mode == 'supply-credential-check'", job)
        self.assertIn("github.ref == 'refs/heads/main'", job)
        self.assertIn(
            "    environment:\n      name: maintenance-supply\n      deployment: false", job,
        )
        self.assertIn("MAINTENANCE_SUPPLY_TOKEN: ${{ secrets.MAINTENANCE_SUPPLY_TOKEN }}", job)
        self.assertIn('"https://api.github.com/user"', job)
        self.assertIn('method="GET"', job)
        self.assertIn('"Authorization": f"Bearer {token}"', job)
        self.assertIn('VALID_AUTHENTICATED_IDENTITY', job)
        self.assertIn('NOT_PROVEN_WRITE_PERMISSION_OR_EXPIRY_DATE', job)
        self.assertNotIn("--apply", job)
        self.assertNotIn("issues: write", job)
        self.assertNotIn('method="POST"', job)
        self.assertNotIn('method="PATCH"', job)
        self.assertNotIn('method="DELETE"', job)
        self.assertNotIn("schedule:", job)

    def test_other_workflows_do_not_reference_supply_secret(self):
        for workflow in (ROOT / ".github" / "workflows").glob("*.yml"):
            if workflow == WORKFLOW:
                continue
            with self.subTest(workflow=workflow.name):
                self.assertNotIn(
                    "MAINTENANCE_SUPPLY_TOKEN",
                    workflow.read_text(encoding="utf-8"),
                )

    def test_manual_publish_and_withdraw_cannot_be_selected_on_non_main_refs(self):
        self.assertIn(
            "inputs.mode == 'publish' && github.ref == 'refs/heads/main'",
            self.publish,
        )
        catalog = self.text.split("\n  catalog-maintenance-publish:\n", 1)[1].split(
            "\n  catalog-maintenance-complete:\n", 1
        )[0]
        self.assertIn(
            "(inputs.mode == 'maintenance-publish' || inputs.mode == 'maintenance-withdraw')"
            " && github.ref == 'refs/heads/main'",
            catalog,
        )

    def test_manual_trusted_catalog_completion_is_dispatch_only_and_fail_closed(self):
        self.assertIn('- maintenance-complete', self.text)
        self.assertIn("inputs.mode == 'maintenance-complete'", self.text)
        job = self.text.split('\n  catalog-maintenance-complete:\n', 1)[1].split(
            '\n  projection-cache:\n', 1
        )[0]
        self.assertIn("github.event_name == 'workflow_dispatch'", job)
        self.assertIn("github.ref == 'refs/heads/main'", job)
        self.assertNotIn('schedule:', job)
        self.assertIn('issues: read', job)
        self.assertNotIn('issues: write', job)
        self.assertIn('MAINTENANCE_SUPPLY_TOKEN: ${{ secrets.MAINTENANCE_SUPPLY_TOKEN }}', job)
        self.assertNotIn('GITHUB_TOKEN:', job)
        self.assertIn('python scripts/maintenance_audit.py complete-maintenance', job)
        self.assertIn('--token-env MAINTENANCE_SUPPLY_TOKEN', job)
        self.assertIn('--apply', job)
        self.assertIn('cancel-in-progress: false', job)
        self.assertIn(
            'group: devflow-control-writes-${{ github.repository }}',
            job,
        )
        self.assertIn('maintenance-completion-result.json', job)
        self.assertIn('Upload typed completion result', job)

    def test_completion_argument_boundary_uses_env_and_rejects_unbounded_inputs(self):
        job = self.text.split('\n  catalog-maintenance-complete:\n', 1)[1].split(
            '\n  projection-cache:\n', 1
        )[0]
        for field in ('repository', 'control', 'run_id', 'lens', 'result',
                      'findings_summary', 'evidence_ref', 'attempt_id'):
            self.assertIn('inputs.' + field, job)
        self.assertIn('invalid_input()', job)
        self.assertIn('"$MAINTENANCE_FINDINGS_SUMMARY" != *"@"*', job)
        self.assertIn('"$MAINTENANCE_FINDINGS_SUMMARY" != *"#"*', job)
        self.assertIn('INVALID_INPUT', job)
        self.assertIn('MAINTENANCE_EVIDENCE_REF', job)
        self.assertIn('MAINTENANCE_RUN_ID', job)
        self.assertIn('MAINTENANCE_RESULT', job)
        self.assertIn('MAINTENANCE_FINDINGS_SUMMARY: ${{ inputs.findings_summary }}', job)
        self.assertIn('${#MAINTENANCE_FINDINGS_SUMMARY} -le 512', job)
        self.assertIn('"$MAINTENANCE_EVIDENCE_REF"', job)
        self.assertIn('"$MAINTENANCE_FINDINGS_SUMMARY"', job)
        self.assertNotIn('${{ inputs.', job.split('        run: |', 1)[1])

    def test_dispatch_keeps_at_most_twenty_five_top_level_inputs(self):
        section = self.text.split('  workflow_dispatch:\n    inputs:\n', 1)[1].split('\npermissions:', 1)[0]
        keys = [line for line in section.splitlines() if line.startswith('      ') and line.rstrip().endswith(':') and not line.startswith('        ')]
        self.assertLessEqual(len(keys), 25)
        self.assertEqual(len(keys), 15)  # existing IDs plus optional exact maintenance plan digest
        self.assertIn("      initial_review_comment:", keys)
        self.assertIn("      initial_transition_comment:", keys)
        self.assertIn("      initial_reconcile_operation_id:", keys)
        self.assertEqual(len(keys), len(set(keys)))
    def test_initial_runtime_read_checkout_is_conditional_pinned_and_credential_free(self):
        job=self.publish
        self.assertEqual(job.count("repository: kinoko34077/execution-coordinator"),1)
        checkout=job.split("      - name: Checkout public EC",1)[1].split("      - name: Publish",1)[0]
        self.assertIn("inputs.initial_transition_comment != ''",checkout)
        self.assertIn("inputs.initial_review_comment != ''",checkout)
        self.assertIn("inputs.initial_reconcile_operation_id != ''",checkout)
        self.assertIn("ref: f7b9f9786c5d3591213976019603187c49de5f90",checkout)
        self.assertIn("persist-credentials: false",checkout)
        self.assertNotIn("secrets.",checkout)
        self.assertNotIn("pip install",job)
        self.assertIn('git -C consumer rev-parse HEAD',job)
        self.assertIn('export PYTHONPATH="$GITHUB_WORKSPACE/consumer/src"',job)
        self.assertIn("initial reconciliation inputs are exclusive",job)
        self.assertIn("initial retirement requires exact review and transition",job)
        self.assertIn('--initial-transition-comment "$SUPPLY_INITIAL_TRANSITION_COMMENT"',job)
        self.assertIn('--initial-reconcile-operation-id "$SUPPLY_INITIAL_RECONCILE_OPERATION_ID"',job)
        self.assertEqual(job.count("--apply"),1)

    @staticmethod
    def _completion_preflight_script(workflow):
        section = workflow.split('\n  catalog-maintenance-complete:\n', 1)[1].split(
            '\n  projection-cache:\n', 1
        )[0]
        body = section.split('        run: |\n', 1)[1].split(
            '      - name: Upload typed completion result', 1
        )[0]
        guard = body.split(
            '          python scripts/maintenance_audit.py complete-maintenance', 1
        )[0]
        return textwrap.dedent(guard) + "printf 'PREFLIGHT_OK\\n'\n"

    @staticmethod
    def _completion_test_env(values: dict[str, str]) -> dict[str, str]:
        # Windows' system32/bash.exe launches WSL: arbitrary Windows process
        # environment entries are not forwarded unless named in WSLENV.
        # Test fixtures use only fake credentials; do not alter host settings.
        env = os.environ.copy()
        env.update(values)
        if os.name == 'nt':
            keys = (
                'MAINTENANCE_SUPPLY_TOKEN', 'MAINTENANCE_REPOSITORY',
                'MAINTENANCE_CONTROL', 'MAINTENANCE_RUN_ID',
                'MAINTENANCE_LENS', 'MAINTENANCE_RESULT',
                'MAINTENANCE_FINDINGS_SUMMARY', 'MAINTENANCE_EVIDENCE_REF',
                'MAINTENANCE_ATTEMPT_ID',
            )
            additions = ':'.join(key + '/u' for key in keys)
            env['WSLENV'] = ':'.join(filter(None, (env.get('WSLENV', ''), additions)))
        return env

    def test_completion_preflight_rejects_invalid_requests_without_writes(self):
        if shutil.which('bash') is None:
            self.skipTest('bash is unavailable on this host')
        guard = self._completion_preflight_script(self.text)
        base_env = {
            'MAINTENANCE_SUPPLY_TOKEN': 'FAKE_TEST_TOKEN',
            'MAINTENANCE_REPOSITORY': 'kinoko34077/kinotch-repository-base',
            'MAINTENANCE_CONTROL': '20',
            'MAINTENANCE_RUN_ID': 'audit:kinoko34077/kinotch-repository-base:base.consumer-compatibility:1',
            'MAINTENANCE_LENS': 'spec-implementation-drift',
            'MAINTENANCE_RESULT': 'FINDINGS',
            'MAINTENANCE_FINDINGS_SUMMARY': 'P3 docs-only provenance label drift',
            'MAINTENANCE_EVIDENCE_REF': 'https://github.com/kinoko34077/kinotch-repository-base/issues/50#issuecomment-6100787142',
            'MAINTENANCE_ATTEMPT_ID': 'base49-20261011-native-complete-b1',
        }
        cases = (
            ('MAINTENANCE_SUPPLY_TOKEN', ''),
            ('MAINTENANCE_REPOSITORY', 'kinoko34077/../escape'),
            ('MAINTENANCE_CONTROL', '20;echo BAD'),
            ('MAINTENANCE_RUN_ID', 'audit:kinoko34077/other-repo:unrelated'),
            ('MAINTENANCE_LENS', 'spec-implementation-drift;echo BAD'),
            ('MAINTENANCE_RESULT', 'FINISHED'),
            ('MAINTENANCE_FINDINGS_SUMMARY', 'X' * 513),
            ('MAINTENANCE_FINDINGS_SUMMARY', 'bad @mention'),
            ('MAINTENANCE_FINDINGS_SUMMARY', 'bad #123 cross-reference'),
            ('MAINTENANCE_FINDINGS_SUMMARY', 'multi\nline'),
            ('MAINTENANCE_EVIDENCE_REF', 'https://evil.example/issues/50#issuecomment-1'),
            ('MAINTENANCE_ATTEMPT_ID', 'short'),
        )
        for key, invalid_value in cases:
            with self.subTest(key=key), tempfile.TemporaryDirectory() as tmp:
                env = self._completion_test_env(base_env)
                env[key] = invalid_value
                proc = subprocess.run(
                    ['bash', '-c', guard], cwd=tmp, env=env,
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertNotIn('PREFLIGHT_OK', proc.stdout)
                self.assertIn(
                    '"reason_code":"INVALID_INPUT"',
                    (pathlib.Path(tmp) / 'maintenance-completion-result.json').read_text(encoding='utf-8'),
                )

    def test_completion_preflight_accepts_bounded_example(self):
        if shutil.which('bash') is None:
            self.skipTest('bash is unavailable on this host')
        guard = self._completion_preflight_script(self.text)
        env = self._completion_test_env({
            'MAINTENANCE_SUPPLY_TOKEN': 'FAKE_TEST_TOKEN',
            'MAINTENANCE_REPOSITORY': 'kinoko34077/kinotch-repository-base',
            'MAINTENANCE_CONTROL': '20',
            'MAINTENANCE_RUN_ID': 'audit:kinoko34077/kinotch-repository-base:base.consumer-compatibility:1',
            'MAINTENANCE_LENS': 'spec-implementation-drift',
            'MAINTENANCE_RESULT': 'FINDINGS',
            'MAINTENANCE_FINDINGS_SUMMARY': 'P3 docs-only provenance label drift',
            'MAINTENANCE_EVIDENCE_REF': 'https://github.com/kinoko34077/kinotch-repository-base/issues/50#issuecomment-6100787142',
            'MAINTENANCE_ATTEMPT_ID': 'base49-20261011-native-complete-b1',
        })
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.run(
                ['bash', '-c', guard], cwd=tmp, env=env,
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn('PREFLIGHT_OK', proc.stdout)
            self.assertFalse((pathlib.Path(tmp) / 'maintenance-completion-result.json').exists())
    def test_completion_mode_does_not_modify_existing_read_only_audit(self):
        self.assertNotIn('complete-maintenance', self.audit)
        self.assertNotIn('MAINTENANCE_SUPPLY_TOKEN:', self.audit)
        self.assertNotIn('maintenance-complete', self.publish)

    def test_failure_evidence_remains_typed_and_uploaded(self):
        self.assertIn(
            "if: always() && hashFiles('maintenance-audit-report.json') != ''",
            self.audit,
        )
        self.assertIn("Upload machine report", self.audit)
        self.assertIn("maintenance-audit-report.json", self.audit)


if __name__ == "__main__":
    unittest.main()
