"""Retired #1050 fixture must not receive current-version write admission."""
from dataclasses import replace
from pathlib import Path
import unittest
from unittest.mock import patch

from tools.generated_artifact_contract import ArtifactRejected
from tools import generated_artifact_rollout as rollout
from tools import generated_artifact_rollout_admission as admission
from tools import generated_artifact_rollout_testapp_write as testapp_writer
from tools import generated_artifact_rollout_scoped_write as shared

REPOSITORY = "kinoko34077/devflow-writeback-bootstrap-e2e-20261118"
RECIPE = "bootstrap-writeback-e2e-v1"
SHA = "b" * 40


class RetiredBootstrapE2ETests(unittest.TestCase):
    def test_retired_recipe_and_cross_pair_rejected(self):
        for repository, recipe_id in (
            (REPOSITORY, RECIPE),
            ("kinoko34077/testapp", RECIPE),
            (REPOSITORY, "testapp-public-fixture-v1"),
            ("attacker/devflow-writeback-bootstrap-e2e-20261118", RECIPE),
        ):
            with self.subTest(repository=repository, recipe_id=recipe_id):
                with self.assertRaises(ArtifactRejected):
                    rollout.select_fixed_recipe(repository, recipe_id)
                with self.assertRaises(ArtifactRejected):
                    rollout.fixed_policy(repository, recipe_id, SHA)

    def test_retired_pair_denied_before_api_or_writer_activity(self):
        class ObserveOnly:
            repository = REPOSITORY

            def get(self, path):
                raise AssertionError("retired pair performed API read")

        api = ObserveOnly()
        branch = "artifact/writeback-bootstrap-e2e/pilot-1"
        with self.assertRaises(ArtifactRejected):
            admission.attest_authenticated_readonly(
                api, {}, repository=REPOSITORY, recipe_id=RECIPE,
                target_branch=branch, expected_head=SHA, source_head=SHA,
                devflow_sha=SHA, devflow_checkout_sha=SHA,
            )
        with self.assertRaises(ArtifactRejected):
            shared.execute_registered_write(
                api, {}, Path("unused"), repository=REPOSITORY,
                recipe_id=RECIPE, target_branch=branch, expected_head=SHA,
                devflow_sha=SHA, devflow_checkout_sha=SHA,
            )

    def test_current_privileged_job_has_no_retired_adapter_or_template(self):
        root = Path(__file__).resolve().parents[1]
        workflow = (root / ".github/workflows/generated-artifact-rollout.yml").read_text("utf-8")
        before, writer = workflow.split("\n  write:\n", 1)
        self.assertNotIn(REPOSITORY, workflow)
        self.assertNotIn(RECIPE, workflow)
        self.assertNotIn("generated_artifact_rollout_bootstrap_e2e_write", writer)
        self.assertNotIn(REPOSITORY, admission._TEMPLATES)
        self.assertFalse((root / "tools/generated_artifact_rollout_bootstrap_e2e_write.py").exists())
        self.assertFalse((root / "docs/operations/templates/verified-artifacts-rollout-bootstrap-e2e.yml").exists())
        self.assertIn("github.repository == 'kinoko34077/testapp' && inputs.recipe_id == 'testapp-public-fixture-v1'", writer)
        self.assertIn("MODE: dry-run", before.split("\n  verify:\n", 1)[1])
        self.assertTrue(issubclass(testapp_writer.NarrowTestappWriteApi, shared.NarrowRegisteredWriteApi))

    def test_generic_recipe_can_still_use_explicit_caller_path(self):
        recipe = replace(
            rollout._TESTAPP, repository="kinoko34077/synthetic-unit-fixture",
            recipe_id="synthetic-unit-v1",
            caller_path=".github/workflows/custom-caller.yml",
        )
        with patch.object(rollout, "_RECIPES", (*rollout._RECIPES, recipe)):
            policy = rollout.fixed_policy(recipe.repository, recipe.recipe_id, SHA)
            self.assertEqual(policy["producer_workflow_ref"],
                             f"{recipe.repository}/{recipe.caller_path}@{SHA}")


if __name__ == "__main__":
    unittest.main()
