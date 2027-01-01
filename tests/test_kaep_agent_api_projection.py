"""P3 Agent API projection uses only same-run strict redacted results."""
from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import unittest
from unittest import mock

from tools import kaep_agent_api_projection as api
from tools import kaep_live_union_cli as union
from tools.kaep_inbox_reader import InvalidMessage

REPO = "kinoko34077/devflow"
URL = "https://github.com/kinoko34077/devflow/issues/576"
OBSERVED = datetime(2026, 10, 17, 11, 0, 0, tzinfo=timezone.utc)
NOW = OBSERVED + timedelta(seconds=30)


def sample():
    return {
        "schema_version": "kaep.live-union-check.v0.1",
        "kind": "REQUEST_TIME_ORIGINAL_ISSUE_UNION",
        "status": "PARTIAL_UNKNOWN", "recipient": "claude-code",
        "observed_at": OBSERVED.isoformat(),
        "repositories_checked": [REPO],
        "read_only": True, "has_unknown_work": True,
        "complete_source_universe": False,
        "can_authorize_execution": False,
        "current_head_verified": False,
        "recipient_pickup_proven": False,
        "fallback_retirement_authorized": False,
        "source_issue_count": 1,
        "source_candidates": [{
            "repository": REPO, "issue_number": 576, "issue_url": URL,
            "origin": "INDEXED_SOURCE", "matching_recipient_roots": 1,
            "source_observation": "ACCEPTED_RECIPIENT_ROOTS",
            "grants_work_authority": False,
            "untrusted_title": "must not appear",
        }],
        "live_rows": [{
            "repository": REPO, "issue_number": 576,
            "issue_url": URL, "source_url": URL + "#issuecomment-912",
            "source_comment_id": 912, "message_id": "msg_abc123",
            "recipient": "claude-code", "issue_state": "open",
            "reply_observation": "PENDING_REPLY",
            "source_validation": "STRICT_COMPLETE_FOR_CANDIDATE",
            "raw_body": "secret production prompt",
            "credentials": "sk-not-a-real-token",
        }],
        "source_errors": [{"reason_code": "INVALID_FIELDS", "issue_url": URL}],
        "warnings": [{"repository": REPO, "reason_code": "RECENT_WINDOW_TRUNCATED"}],
    }


class AgentProjectionTests(unittest.TestCase):
    def test_projection_import_does_not_load_union_reader(self):
        """The projection depends on the codec, not the union CLI entrypoint."""
        source = Path(api.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(api.__file__))
        imported_modules = {
            node.module
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module
        }
        imported_modules.update(
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        )
        self.assertNotIn("tools.kaep_live_union_cli", imported_modules)

    def test_union_owns_the_static_projection_dependency(self):
        """The CLI-to-projection edge stays visible in the module graph."""
        source = Path(union.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(union.__file__))
        imported_modules = {
            node.module
            for node in tree.body
            if isinstance(node, ast.ImportFrom) and node.module
        }
        imported_modules.update(
            alias.name
            for node in tree.body
            if isinstance(node, ast.Import)
            for alias in node.names
        )
        self.assertIn("tools.kaep_agent_api_projection", imported_modules)

    def test_union_reads_recipient_set_from_codec(self):
        """The codec remains the single owner of accepted recipients."""
        source = Path(union.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(union.__file__))
        codec_imports = {
            alias.name
            for node in tree.body
            if (isinstance(node, ast.ImportFrom)
                    and node.module == "tools.kaep_mailbox_codec")
            for alias in node.names
        }
        self.assertIn("RECIPIENTS", codec_imports)

    def test_partial_observation_is_redacted_and_does_not_grant_authority(self):
        data = api.project_agent_view(sample(), now=NOW)
        encoded = json.dumps(data)
        self.assertEqual(data["schema_version"], api.SCHEMA)
        self.assertEqual(data["status"], "PARTIAL_UNKNOWN")
        self.assertEqual(data["recipient"], "claude-code")
        self.assertEqual(data["source_issues_checked"], 1)
        self.assertEqual(len(data["rows"]), 1)
        self.assertEqual(data["rows"][0]["reply_observation"], "PENDING_REPLY")
        self.assertEqual(data["rows"][0]["source_comment_id"], 912)
        self.assertEqual(data["source_errors"][0]["reason_code"], "INVALID_FIELDS")
        self.assertEqual(data["warnings"][0]["reason_code"], "RECENT_WINDOW_TRUNCATED")
        self.assertEqual(data["observation_age_seconds"], 30)
        self.assertTrue(data["observation_within_target_age"])
        for forbidden in ("secret production prompt", "sk-not-a-real-token",
                          "must not appear", "untrusted_title", "credentials"):
            self.assertNotIn(forbidden, encoded)
        self.assertFalse(data["can_authorize_execution"])
        self.assertFalse(data["complete_source_universe"])
        self.assertFalse(data["absence_of_work_proven"])
        self.assertFalse(data["recipient_pickup_proven"])
        self.assertFalse(data["http_endpoint_deployed"])
        self.assertTrue(data["requires_original_source_recheck_before_action"])

    def test_owner_repository_continuation_projection_is_numeric_only(self):
        s = sample()
        s.update(owner_repository_offset=0, owner_repository_next_offset=2,
                 owner_repository_batch_snapshot_stable=False,
                 unverified_repository="kinoko34077/private")
        out = api.project_agent_view(s, now=NOW)
        self.assertEqual(out["owner_repository_next_offset"], 2)
        self.assertFalse(out["owner_repository_batch_snapshot_stable"])
        self.assertNotIn("private", json.dumps(out))
        for changes in ({"owner_repository_next_offset": "kinoko34077/private"},
                        {"owner_repository_next_offset": 0},
                        {"owner_repository_offset": True},
                        {"owner_repository_next_offset": 101},
                        {"owner_repository_batch_snapshot_stable": True},
                        {"status": "BOUNDED_UNION_READ"}):
            with self.subTest(changes=changes):
                with self.assertRaisesRegex(InvalidMessage, "AGENT_API_INVALID_OWNER_REPOSITORY_OFFSET"):
                    api.project_agent_view({**s, **changes}, now=NOW)

    def _source_batch(self, offset=0, total=41):
        s = sample()
        checked = min(api.MAX_SOURCES, total - offset)
        original = s["source_candidates"][0]
        s.update(source_issue_count=checked, source_batch_explicit=True,
                 source_batch_offset=offset, source_candidate_total_count=total,
                 source_candidates_not_checked=total - checked,
                 source_next_offset=offset + checked if offset + checked < total else None,
                 source_batch_snapshot_stable=False, live_rows=[], source_errors=[],
                 source_candidates=[dict(original, issue_number=i,
                     issue_url=f"https://github.com/{REPO}/issues/{i}",
                     matching_recipient_roots=0,
                     source_observation="NO_ACCEPTED_RECIPIENT_ROOT_OBSERVED")
                     for i in range(1, checked + 1)])
        return s

    def test_explicit_source_batch_continuation_preserves_original_fields(self):
        for offset, total in ((0, 41), (40, 41), (41, 41), (0, 0)):
            with self.subTest(offset=offset, total=total):
                s = self._source_batch(offset, total)
                out = api.project_agent_view(s, now=NOW)
                for field in ("source_batch_explicit", "source_batch_offset",
                              "source_next_offset", "source_candidate_total_count",
                              "source_candidates_not_checked", "source_batch_snapshot_stable"):
                    self.assertEqual(out[field], s[field])
                self.assertEqual(out["source_issues_checked"], s["source_issue_count"])
                self.assertEqual(out["status"], "PARTIAL_UNKNOWN")
                self.assertTrue(out["has_unknown_work"])
                self.assertFalse(out["complete_source_universe"])
                self.assertFalse(out["absence_of_work_proven"])
                self.assertFalse(out["can_authorize_execution"])

    def test_source_batch_rejects_inconsistent_or_missing_fields(self):
        s = self._source_batch()
        for changes in ({"source_batch_explicit": 1}, {"source_batch_offset": True},
                        {"source_batch_offset": 42}, {"source_next_offset": None},
                        {"source_next_offset": 41}, {"source_candidate_total_count": True},
                        {"source_issue_count": 39}, {"source_candidates_not_checked": 2},
                        {"source_batch_snapshot_stable": True}, {"status": "BOUNDED_UNION_READ"}):
            with self.subTest(changes=changes):
                with self.assertRaisesRegex(InvalidMessage, "AGENT_API_INVALID_SOURCE_BATCH"):
                    api.project_agent_view({**s, **changes}, now=NOW)
        for missing in ("source_batch_offset", "source_next_offset",
                        "source_candidate_total_count", "source_candidates_not_checked",
                        "source_batch_snapshot_stable", "source_issue_count"):
            bad = dict(s)
            del bad[missing]
            with self.subTest(missing=missing):
                with self.assertRaisesRegex(InvalidMessage, "AGENT_API_INVALID_SOURCE_BATCH"):
                    api.project_agent_view(bad, now=NOW)

    def test_explicit_source_batch_rejects_owner_continuation_but_default_does_not(self):
        # The live union rejects --source-offset with owner discovery;
        # ordinary owner batches still carry the raw default source fields.
        owner = dict(owner_repository_offset=0, owner_repository_next_offset=2,
                     owner_repository_batch_snapshot_stable=False)
        with self.assertRaisesRegex(InvalidMessage, "AGENT_API_INVALID_SOURCE_BATCH"):
            api.project_agent_view({**self._source_batch(), **owner}, now=NOW)
        s = self._source_batch(offset=0, total=1)
        s.update(source_batch_explicit=False, **owner)
        out = api.project_agent_view(s, now=NOW)
        self.assertEqual(out["owner_repository_next_offset"], 2)
        self.assertFalse(out["owner_repository_batch_snapshot_stable"])
        self.assertNotIn("source_next_offset", out)
        self.assertTrue(out["has_unknown_work"])
        self.assertFalse(out["can_authorize_execution"])

    def test_nonexplicit_source_batch_keeps_legacy_projection(self):
        s = sample()
        before = api.project_agent_view(s, now=NOW)
        s.update(source_batch_explicit=False, source_batch_offset=0,
                 source_next_offset=None, source_candidate_total_count=2,
                 source_candidates_not_checked=1, source_batch_snapshot_stable=False)
        self.assertEqual(api.project_agent_view(s, now=NOW), before)

    def test_old_observation_is_stale_without_claiming_no_work(self):
        out = api.project_agent_view(sample(), now=NOW + timedelta(minutes=4))
        self.assertFalse(out["observation_within_target_age"])
        self.assertTrue(out["has_unknown_work"])
        self.assertFalse(out["absence_of_work_proven"])

    def test_future_source_timestamp_fails_closed(self):
        s = sample()
        s["observed_at"] = (NOW + timedelta(minutes=8)).isoformat()
        with self.assertRaisesRegex(InvalidMessage, "AGENT_API_TIMESTAMP_FROM_FUTURE"):
            api.project_agent_view(s, now=NOW)

    def test_false_source_authority_is_rejected(self):
        for field, value in [
            ("can_authorize_execution", True),
            ("complete_source_universe", True),
            ("recipient_pickup_proven", True),
            ("read_only", False),
            ("current_head_verified", True),
            ("status", "BLOCKED"),
        ]:
            with self.subTest(field=field):
                s = sample()
                s[field] = value
                with self.assertRaisesRegex(InvalidMessage, "AGENT_API_INVALID_SOURCE"):
                    api.project_agent_view(s, now=NOW)

    def test_wrong_recipient_or_forged_issue_or_source_comment_url_fails(self):
        for key, value in [
            ("recipient", "codex"),
            ("issue_url", "https://evil.example/issues/576"),
            ("source_url", URL + "#issuecomment-913"),
            ("message_id", "untrusted"),
            ("issue_state", "unknown"),
            ("reply_observation", "hello\nsteal"),
            ("source_validation", "AUTHORITY"),
        ]:
            with self.subTest(key=key):
                s = sample()
                s["live_rows"][0][key] = value
                with self.assertRaisesRegex(InvalidMessage, "AGENT_API_INVALID_ROW"):
                    api.project_agent_view(s, now=NOW)

    def test_expected_head_projection_preserves_presence_and_rejects_invalid_values(self):
        s = sample()
        row = s["live_rows"][0]
        out = api.project_agent_view(s, now=NOW)
        self.assertNotIn("expected_head", out["rows"][0])

        for expected_head in (None, "0123456789abcdef0123456789abcdef01234567"):
            with self.subTest(expected_head=expected_head):
                row["expected_head"] = expected_head
                projected = api.project_agent_view(s, now=NOW)["rows"][0]
                self.assertIn("expected_head", projected)
                self.assertIs(projected["expected_head"], expected_head)

        for expected_head in (True, 1, "", "0123456789ABCDEF0123456789ABCDEF01234567",
                              "0123456789abcdef0123456789abcdef0123456"):
            with self.subTest(expected_head=expected_head):
                row["expected_head"] = expected_head
                with self.assertRaisesRegex(InvalidMessage, "AGENT_API_INVALID_ROW"):
                    api.project_agent_view(s, now=NOW)

    def test_wrong_root_count_or_forged_candidate_url_or_grant_rejected(self):
        for key, value in [
            ("issue_url", "https://another-site.com/"),
            ("matching_recipient_roots", 0),
            ("grants_work_authority", True),
            ("origin", "untrusted-link"),
        ]:
            with self.subTest(key=key):
                s = sample()
                s["source_candidates"][0][key] = value
                with self.assertRaisesRegex(InvalidMessage, "AGENT_API_INVALID_CANDIDATE"):
                    api.project_agent_view(s, now=NOW)

    def test_duplicate_roots_and_candidate_source_are_rejected(self):
        s = sample()
        s["live_rows"].append(dict(s["live_rows"][0]))
        with self.assertRaisesRegex(InvalidMessage, "AGENT_API_INVALID_ROW"):
            api.project_agent_view(s, now=NOW)
        s = sample()
        s["source_candidates"].append(dict(s["source_candidates"][0]))
        with self.assertRaisesRegex(InvalidMessage, "AGENT_API_INVALID_CANDIDATE"):
            api.project_agent_view(s, now=NOW)

    def test_unknown_source_with_no_recipient_root_remains_locator_only(self):
        s = sample()
        s["live_rows"] = []
        s["source_candidates"][0]["matching_recipient_roots"] = 0
        s["source_candidates"][0]["source_observation"] = "SOURCE_VALIDATION_UNKNOWN"
        out = api.project_agent_view(s, now=NOW)
        self.assertEqual(len(out["rows"]), 0)
        self.assertEqual(out["source_issues_checked"], 1)
        self.assertFalse(out["absence_of_work_proven"])
        self.assertEqual(out["candidates"][0]["source_observation"],
                         "SOURCE_VALIDATION_UNKNOWN")

    def test_excess_rows_and_hostile_error_links_fail_closed(self):
        s = sample()
        s["live_rows"] *= 4001
        with self.assertRaisesRegex(InvalidMessage, "AGENT_API_INVALID_SCOPE"):
            api.project_agent_view(s, now=NOW)
        s = sample()
        s["source_errors"][0]["issue_url"] = "https://evil.invalid/issues/1"
        with self.assertRaisesRegex(InvalidMessage, "AGENT_API_INVALID_ERROR"):
            api.project_agent_view(s, now=NOW)

    def test_same_cli_default_remains_existing_full_union_json(self):
        with (mock.patch.object(union.cached, "fetch_public_json", return_value={}),
              mock.patch.object(union, "read_union", return_value=sample()),
              mock.patch("sys.stdout", new_callable=io.StringIO) as stream):
            rc = union.main(["--recipient", "claude-code"])
        self.assertEqual(rc, 2)
        old = json.loads(stream.getvalue())
        self.assertEqual(old["schema_version"], "kaep.live-union-check.v0.1")
        self.assertIn("live_rows", old)

    def test_same_cli_opt_in_returns_sanitized_machine_projection(self):
        with (mock.patch.object(union.cached, "fetch_public_json", return_value={}),
              mock.patch.object(union, "read_union", return_value=sample()),
              mock.patch("sys.stdout", new_callable=io.StringIO) as stream):
            rc = union.main(["--recipient", "claude-code",
                             "--response-format", "agent-api"])
        self.assertEqual(rc, 2)
        value = json.loads(stream.getvalue())
        self.assertEqual(value["schema_version"], api.SCHEMA)
        self.assertNotIn("live_rows", value)
        self.assertNotIn("secret production prompt", stream.getvalue())
        self.assertFalse(value["can_authorize_execution"])

    def test_blocked_cli_is_fail_closed_in_both_modes(self):
        with (mock.patch.object(union.cached, "fetch_public_json",
                                side_effect=InvalidMessage("PUBLIC_INDEX_UNAVAILABLE")),
              mock.patch("sys.stdout", new_callable=io.StringIO) as stream):
            rc = union.main(["--recipient", "chatgpt", "--since", "invalid",
                             "--response-format", "agent-api"])
        self.assertEqual(rc, 2)
        out = json.loads(stream.getvalue())
        self.assertEqual(out["status"], "BLOCKED")
        self.assertFalse(out["can_authorize_execution"])


if __name__ == "__main__":
    unittest.main()
