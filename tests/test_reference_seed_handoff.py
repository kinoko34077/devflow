import base64
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import repository_bootstrap as cli
from tools import repository_bootstrap as rb
from tools.reference_seed_handoff import encode_prepared_seed, decode_prepared_seed
from tests.test_repository_bootstrap import issue_body, request_payload
from tests.test_repository_bootstrap_reference_base import MANIFEST, DEFAULTS, SPEC, fixture_seed, context
from tests.test_repository_bootstrap_stale_event import issue_event, OWNER_EVENT_ENV, FakeIssueReadApi, SequencedIssueReadApi


ENV = dict(OWNER_EVENT_ENV, GITHUB_ACTIONS="true", GITHUB_REPOSITORY="kinoko34077/devflow",
           GITHUB_REF="refs/heads/main", GITHUB_SHA="a"*40, GITHUB_RUN_ID="123",
           GITHUB_RUN_ATTEMPT="1", DEVFLOW_TOKEN="read-token")


class PreparedSeedHandoffTests(unittest.TestCase):
    def setUp(self):
        event = issue_event()
        payload = request_payload()
        payload["bootstrap"]["reference_base"] = {"manifest": MANIFEST, "defaults": DEFAULTS}
        payload["initial_content"]["specification"] = SPEC
        event["issue"]["body"] = issue_body(payload)
        self.event = event
        self.issue = event["issue"]
        self.req = rb.normalize_request(payload, self.issue["title"])
        self.files = fixture_seed(self.req, context())
        self.packet = encode_prepared_seed(self.req, self.issue, ENV, self.files)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "event.json"
        self.path.write_text(json.dumps(event), encoding="utf-8")

    def test_exact_run_bound_round_trip(self):
        self.assertEqual(decode_prepared_seed(self.req, self.issue, ENV, self.packet), self.files)
        for delta in ({"GITHUB_RUN_ID": "124"}, {"GITHUB_RUN_ATTEMPT": "2"},
                      {"GITHUB_SHA": "b"*40}, {"GITHUB_REF": "refs/heads/other"}):
            with self.subTest(delta=delta), self.assertRaises(rb.BootstrapError):
                decode_prepared_seed(self.req, self.issue, dict(ENV, **delta), self.packet)
        for delta in ({"body": self.issue["body"]+" "}, {"updated_at": "changed"},
                      {"number": 12}, {"id": 123}, {"title": "changed"}):
            with self.subTest(delta=delta), self.assertRaises(rb.BootstrapError):
                decode_prepared_seed(self.req, dict(self.issue, **delta), ENV, self.packet)

    def test_invalid_payload_and_capacity_fail_closed(self):
        for bad in ("", "not base64!", "x"*120001, base64.b64encode(b"{}").decode()):
            with self.subTest(bad=bad[:16]), self.assertRaises(rb.BootstrapError):
                decode_prepared_seed(self.req, self.issue, ENV, bad)
        with self.assertRaises(rb.BootstrapError):
            encode_prepared_seed(self.req, self.issue, ENV, dict(self.files, AGENTS="wrong"))
        with self.assertRaises(rb.BootstrapError):
            encode_prepared_seed(self.req, self.issue, ENV,
                                 dict(self.files, **{"AGENTS.md": "x"*120001}))
        changed = dict(self.files, **{"project/project.json": "{}"})
        with self.assertRaises(rb.BootstrapError):
            encode_prepared_seed(self.req, self.issue, ENV, changed)

    def test_writer_only_receives_data_and_preserves_current_issue_check(self):
        with patch.dict(os.environ, dict(ENV, REPOSITORY_BOOTSTRAP_TOKEN="fixture",
                                        REFERENCE_SEED_PACKET=self.packet), clear=True), \
             patch.object(cli, "GitHubApi", return_value=FakeIssueReadApi(self.issue)), \
             patch.object(cli, "prepared_reference_host") as host, \
             patch.object(cli, "BootstrapExecutor") as executor, \
             patch.object(cli, "asdict", return_value={}):
            self.assertEqual(cli.execute_event(self.path), 0)
            self.assertEqual(executor.call_args.kwargs["reference_seed_provider"](self.req, context()),
                             self.files)
            host.assert_not_called()
        for bad in ("", "bad", encode_prepared_seed(self.req, self.issue,
                                                   dict(ENV, GITHUB_RUN_ATTEMPT="2"), self.files)):
            with patch.dict(os.environ, dict(ENV, REPOSITORY_BOOTSTRAP_TOKEN="fixture",
                                            REFERENCE_SEED_PACKET=bad), clear=True), \
                 patch.object(cli, "GitHubApi", return_value=FakeIssueReadApi(self.issue)), \
                 patch.object(cli, "BootstrapExecutor") as executor:
                with self.assertRaises(rb.BootstrapError):
                    cli.execute_event(self.path)
                executor.assert_not_called()

    def test_prepare_rejects_write_credential_and_legacy(self):
        out = Path(self.temp.name) / "output"
        with patch.dict(os.environ, dict(ENV, REPOSITORY_BOOTSTRAP_TOKEN="fixture"), clear=True), \
             patch.object(cli, "prepared_reference_host") as host:
            with self.assertRaises(cli.EventError):
                cli.prepare_reference_event(self.path, out)
            host.assert_not_called()
        self.assertFalse(out.exists())
        legacy = issue_event()
        self.path.write_text(json.dumps(legacy), encoding="utf-8")
        with patch.dict(os.environ, ENV, clear=True), \
             patch.object(cli, "GitHubApi", return_value=FakeIssueReadApi(legacy["issue"])), \
             patch.object(cli, "prepared_reference_host") as host:
            with self.assertRaises(cli.EventError):
                cli.prepare_reference_event(self.path, out)
            host.assert_not_called()
        self.assertFalse(out.exists())

    def test_validation_routes_only_explicit_reference(self):
        out = Path(self.temp.name) / "output"
        with patch.dict(os.environ, ENV, clear=True), \
             patch.object(cli, "GitHubApi", return_value=FakeIssueReadApi(self.issue)):
            self.assertEqual(cli.validate_event(self.path, out), 0)
        self.assertIn("reference_base=true", out.read_text())

    def test_prepare_to_writer_uses_existing_provider_and_no_repository_writes(self):
        out = Path(self.temp.name) / "output"
        with patch.dict(os.environ, ENV, clear=True), \
             patch.object(cli, "GitHubApi", return_value=FakeIssueReadApi(self.issue)), \
             patch.object(cli, "prepared_reference_host") as host, \
             patch.object(cli, "make_reference_seed_provider") as provider, \
             patch.object(cli, "BootstrapExecutor") as executor:
            host.return_value.__enter__.return_value = (
                None, Path("/host/pwsh"), Path("/host/base-source"), None,
                {"PATH": "/trusted"}, None, None, None, None, None)
            provider.return_value.return_value = self.files
            self.assertEqual(cli.prepare_reference_event(self.path, out), 0)
            executor.assert_not_called()
            host.assert_called_once_with(dict(ENV), for_seed=True)
            self.assertEqual(provider.call_args.kwargs["host_env"], {"PATH": "/trusted"})
        self.assertEqual(out.read_text().strip(), "packet=" + self.packet)

    def test_prepare_rejects_untrusted_actor_author_or_title_before_host(self):
        out = Path(self.temp.name) / "output"
        for env, issue in (
            (dict(ENV, DEVFLOW_EVENT_ACTOR_ID="42"), self.issue),
            (ENV, dict(self.issue, user={"id": 42, "login": "untrusted"})),
            (ENV, dict(self.issue, title="unrelated")),
        ):
            event = dict(self.event, issue=issue)
            self.path.write_text(json.dumps(event), encoding="utf-8")
            with self.subTest(issue=issue["title"], actor=env["DEVFLOW_EVENT_ACTOR_ID"]), \
                 patch.dict(os.environ, env, clear=True), \
                 patch.object(cli, "GitHubApi", return_value=FakeIssueReadApi(issue)), \
                 patch.object(cli, "prepared_reference_host") as host:
                with self.assertRaises(cli.EventError):
                    cli.prepare_reference_event(self.path, out)
                host.assert_not_called()
            self.assertFalse(out.exists())

    def test_prepare_rechecks_original_snapshot_after_host(self):
        out = Path(self.temp.name) / "output"
        for change in ({"body": self.issue["body"] + " "}, {"updated_at": "changed"},
                       {"title": "changed"}, {"state": "closed"}, {"id": 42},
                       {"user": {"id": 42, "login": "untrusted"}}):
            api = SequencedIssueReadApi([self.issue, dict(self.issue, **change)])
            with self.subTest(change=change), patch.dict(os.environ, ENV, clear=True), \
                 patch.object(cli, "GitHubApi", return_value=api), \
                 patch.object(cli, "prepared_reference_host") as host, \
                 patch.object(cli, "make_reference_seed_provider") as provider:
                host.return_value.__enter__.return_value = (
                    None, Path("/host/pwsh"), Path("/host/base-source"), None,
                    {"PATH": "/trusted"}, None, None, None, None, None)
                provider.return_value.return_value = self.files
                with self.assertRaises(cli.EventError):
                    cli.prepare_reference_event(self.path, out)
                self.assertEqual(len(api.reads), 2)
                provider.return_value.assert_called_once()
            self.assertFalse(out.exists())

    def test_packet_context_and_wire_contract_fail_closed(self):
        for change in ({"GITHUB_ACTIONS": "false"}, {"GITHUB_REPOSITORY": "other/repo"},
                       {"DEVFLOW_EVENT_NAME": "push"}, {"GITHUB_RUN_ID": "0"},
                       {"GITHUB_RUN_ATTEMPT": "01"}):
            with self.subTest(change=change), self.assertRaises(rb.BootstrapError):
                encode_prepared_seed(self.req, self.issue, dict(ENV, **change), self.files)
        data = json.loads(base64.b64decode(self.packet))
        for bad in (
            base64.b64encode(json.dumps(data).encode()).decode(),
            base64.b64encode(json.dumps(dict(data, schema="wrong"), ensure_ascii=False,
                                        sort_keys=True, separators=(",", ":")).encode()).decode(),
            self.packet + "!",
        ):
            with self.assertRaises(rb.BootstrapError):
                decode_prepared_seed(self.req, self.issue, ENV, bad)

    def test_writer_rejects_packet_for_legacy_request(self):
        event = issue_event()
        self.path.write_text(json.dumps(event), encoding="utf-8")
        with patch.dict(os.environ, dict(ENV, REPOSITORY_BOOTSTRAP_TOKEN="fixture",
                                        REFERENCE_SEED_PACKET=self.packet), clear=True), \
             patch.object(cli, "GitHubApi", return_value=FakeIssueReadApi(event["issue"])), \
             patch.object(cli, "BootstrapExecutor") as executor, \
             patch.object(cli, "prepared_reference_host") as host:
            with self.assertRaises(cli.EventError):
                cli.execute_event(self.path)
            executor.assert_not_called()
            host.assert_not_called()
