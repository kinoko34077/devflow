"""Real Git base object selection for the common native edit host entry."""
import copy
from dataclasses import asdict
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tools.ci_metadata_edit_gate import native_metadata_edit_entry
from tests.test_ci_github_evidence import MetadataEditAdmissionTests, REPO, MERGE


class NativeMetadataEntryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = MetadataEditAdmissionTests()
        self.fixture.setUp()
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve() / "base"
        self.root.mkdir()
        self.git("init", "-q", "--template=")
        self.descriptor = asdict(self.fixture.producer)
        self.descriptor.pop("workflow_blob_sha")
        self.descriptor_path = self.root / ".devflow/native-ci-producer.json"
        self.descriptor_path.parent.mkdir()
        self.recipe = self.root / self.descriptor["workflow_path"]
        self.recipe.parent.mkdir(parents=True)
        self.recipe.write_text("reviewed recipe\n", encoding="utf-8")
        self.event = copy.deepcopy(self.fixture.event)
        self.event_path = self.root.parent / "event.json"
        self.env = {"GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "pull_request",
                    "GITHUB_REPOSITORY": REPO, "GITHUB_SHA": MERGE,
                    "GITHUB_EVENT_PATH": str(self.event_path)}
        self.commit_descriptor()

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.root), *args], stderr=subprocess.DEVNULL
        ).decode("utf-8").strip()

    def commit_descriptor(self):
        self.descriptor_path.write_text(json.dumps(self.descriptor), encoding="utf-8")
        self.git("add", ".")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "-c", "commit.gpgsign=false", "commit", "-qm", "fixture")
        self.event["pull_request"]["base"]["sha"] = self.git("rev-parse", "HEAD")
        self.event_path.write_text(json.dumps(self.event), encoding="utf-8")

    def run_entry(self):
        return native_metadata_edit_entry(self.fixture.reader, self.root, self.env,
                                          now=datetime.now(timezone.utc))

    def test_reads_committed_descriptor_and_recipe_not_working_tree(self):
        expected = self.git("rev-parse", "HEAD:" + self.descriptor["workflow_path"])
        descriptor_blob = self.git("rev-parse", "HEAD:.devflow/native-ci-producer.json")
        self.descriptor_path.write_text("invalid working tree", encoding="utf-8")
        self.recipe.write_text("uncommitted recipe", encoding="utf-8")
        with patch("tools.ci_metadata_edit_gate.assess_metadata_edit_admission",
                   return_value={"action": "KEEP_NATIVE_CHECK"}) as check:
            result = self.run_entry()
        self.assertEqual(result["action"], "KEEP_NATIVE_CHECK")
        self.assertEqual(result["workflow_blob_sha"], expected)
        self.assertEqual(result["producer_blob_sha"], descriptor_blob)
        self.assertEqual(check.call_args.args[4].workflow_blob_sha, expected)
        self.assertEqual(check.call_args.args[4].required_jobs, self.fixture.producer.required_jobs)
        self.assertEqual(self.fixture.f.calls, [])

    def test_bad_context_base_checkout_and_unsafe_recipe_reject_before_read(self):
        with patch("tools.ci_metadata_edit_gate.assess_metadata_edit_admission") as check:
            self.env["GITHUB_EVENT_NAME"] = "push"
            self.assertEqual(self.run_entry()["reason"], "EDIT_HOST_CONTEXT_UNPROVEN")
            self.env["GITHUB_EVENT_NAME"] = "pull_request"
            self.event["pull_request"]["base"]["sha"] = "1" * 40
            self.event_path.write_text(json.dumps(self.event), encoding="utf-8")
            self.assertEqual(self.run_entry()["reason"], "EDIT_BASE_CHECKOUT_UNPROVEN")
            self.descriptor["workflow_path"] = "../secret"
            self.commit_descriptor()
            self.assertEqual(self.run_entry()["reason"], "EDIT_PRODUCER_DECLARATION_INVALID")
            check.assert_not_called()
        self.assertEqual(self.fixture.f.calls, [])

    def test_rejects_producer_identity_and_explicit_blob_override(self):
        with patch("tools.ci_metadata_edit_gate.assess_metadata_edit_admission") as check:
            self.descriptor["repository_id"] = 999
            self.commit_descriptor()
            self.assertEqual(self.run_entry()["reason"], "EDIT_PRODUCER_DECLARATION_INVALID")
            self.descriptor["workflow_blob_sha"] = "f" * 40
            self.commit_descriptor()
            self.assertEqual(self.run_entry()["reason"], "EDIT_PRODUCER_DECLARATION_INVALID")
            check.assert_not_called()
