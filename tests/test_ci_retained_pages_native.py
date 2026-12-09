"""Native runner adapter wiring, with no network, upload or deploy."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, sentinel

from tools.ci_retained_pages_native import native_handoff, _native_context
from tools.ci_retained_artifact import ArtifactRejected

SOURCE = Path(__file__).resolve().parents[1]
SHA = "a" * 40


class RetainedNativeTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.base = Path(self.directory.name).resolve()
        self.workspace = self.base / "workspace"
        self.workspace.mkdir()
        self.temp = self.base / "runner"
        self.temp.mkdir()
        self.profile = self.workspace / "profile.json"
        self.profile.write_text("{}")
        self.env = {
            "GITHUB_ACTIONS": "true", "RUNNER_OS": "Linux", "GITHUB_EVENT_NAME": "push",
            "GITHUB_REF": "refs/heads/main", "GITHUB_REF_PROTECTED": "true",
            "GITHUB_SHA": SHA, "GITHUB_REPOSITORY": "kinoko34077/demo",
            "KNT_ACTION_REF": "b" * 40, "KNT_ACTION_PATH": str(SOURCE / "actions/retained-pages"),
            "KNT_PROFILE": str(self.profile), "KNT_PROFILE_DIGEST": "c" * 64,
            "GITHUB_WORKSPACE": str(self.workspace), "RUNNER_TEMP": str(self.temp),
            "DEVFLOW_GITHUB_TOKEN": "fixture-not-a-real-token",
        }
        self.checkout = patch("tools.ci_retained_pages_native.subprocess.check_output",
                              return_value=SHA + "\n")
        self.checkout.start()
        self.addCleanup(self.checkout.stop)

    @unittest.skipUnless(os.name == "posix", "Linux native entry")
    def test_native_context_and_fail_closed_before_read(self):
        with patch("tools.ci_retained_pages_native.sys.platform", "linux"):
            self.assertEqual(_native_context(self.env), (self.temp, self.profile))
            for key, value in (
                ("GITHUB_EVENT_NAME", "pull_request"), ("GITHUB_REF", "refs/heads/feature"),
                ("GITHUB_REF_PROTECTED", "false"), ("KNT_ACTION_REF", "main"),
                ("GITHUB_REPOSITORY", "other/demo"), ("GITHUB_SHA", "main"),
                ("KNT_PROFILE_DIGEST", "unknown"), ("DEVFLOW_GITHUB_TOKEN", ""),
                ("KNT_ACTION_PATH", str(self.workspace)), ("GITHUB_WORKSPACE", str(self.temp)),
            ):
                with self.subTest(key=key), patch(
                        "tools.ci_retained_pages_native.prepare_handoff") as prepare:
                    self.assertEqual(native_handoff("observe", self.env | {key: value}, sentinel.reader),
                                     {"candidate": "false"})
                    prepare.assert_not_called()
            with patch("tools.ci_retained_pages_native.subprocess.check_output", return_value="f"*40):
                self.assertEqual(native_handoff("observe", self.env, sentinel.reader), {"candidate": "false"})

    def test_two_phases_share_exact_root_and_preserve_no_authority(self):
        authority = {"can_skip_verification": False, "can_authorize_publication": False}
        with patch("tools.ci_retained_pages_native._native_context",
                   return_value=(self.temp, self.profile)), patch(
                       "tools.ci_retained_pages_native.prepare_handoff") as prepare:
            prepare.return_value = dict(authority, status="DOWNLOAD_CANDIDATE", artifact_id=51, run_id=42)
            result = native_handoff("observe", self.env, sentinel.reader)
            self.assertEqual((result["candidate"], result["artifact_id"], result["run_id"]),
                             ("true", "51", "42"))
            root = Path(result["root"])
            self.assertEqual(root.parent, self.temp)
            prepare.assert_called_once_with(sentinel.reader, phase="observe",
                                            repository="kinoko34077/demo", target_sha=SHA,
                                            profile=self.profile, digest="c"*64, root=root)
            env = self.env | {"KNT_ROOT": str(root)}
            prepare.return_value = dict(authority, status="STAGED_CANDIDATE")
            self.assertEqual(native_handoff("stage", env, sentinel.reader), {"staged": "false"})
            (root / "staged").mkdir()
            tar = root / "staged/artifact.tar"
            tar.write_bytes(b"original")
            self.assertEqual(native_handoff("stage", env, sentinel.reader),
                             {"staged": "true", "tar_path": str(tar)})
            prepare.return_value["can_skip_verification"] = True
            self.assertEqual(native_handoff("stage", env, sentinel.reader), {"staged": "false"})
            prepare.reset_mock()
            self.assertEqual(native_handoff("stage", self.env | {"KNT_ROOT": str(self.workspace)},
                                            sentinel.reader), {"staged": "false"})
            prepare.assert_not_called()

    def test_absence_or_malformed_candidate_never_enables_download(self):
        with patch("tools.ci_retained_pages_native._native_context",
                   return_value=(self.temp, self.profile)), patch(
                       "tools.ci_retained_pages_native.prepare_handoff") as prepare:
            for result in ({"status": "HOLD"}, {"status": "DOWNLOAD_CANDIDATE",
                           "artifact_id": True, "run_id": 42,
                           "can_skip_verification": False, "can_authorize_publication": False}):
                prepare.return_value = result
                self.assertEqual(native_handoff("observe", self.env, sentinel.reader),
                                 {"candidate": "false"})
            prepare.side_effect = ArtifactRejected("unavailable")
            self.assertEqual(native_handoff("observe", self.env, sentinel.reader),
                             {"candidate": "false"})

    def test_native_action_transfer_contract(self):
        import yaml
        action = yaml.safe_load((SOURCE / "actions/retained-pages/action.yml").read_text())
        steps = {s["id"]: s for s in action["runs"]["steps"]}
        download = steps["download"]
        self.assertEqual(download["with"]["repository"], "${{ github.repository }}")
        self.assertEqual(download["with"]["github-token"], "${{ github.token }}")
        self.assertIs(download["with"]["skip-decompress"], True)
        self.assertEqual(download["with"]["digest-mismatch"], "error")
        self.assertTrue(download["continue-on-error"])
        self.assertIn("candidate == 'true'", download["if"])
        self.assertIn("download.outcome == 'success'", steps["stage"]["if"])
        upload = steps["upload"]
        self.assertNotIn("continue-on-error", upload)
        self.assertIn("staged == 'true'", upload["if"])
        self.assertEqual(upload["with"]["name"], "github-pages")
        self.assertEqual(upload["with"]["path"], "${{ steps.stage.outputs.tar_path }}")
        self.assertFalse(upload["with"]["overwrite"])
        self.assertIn("KNT_UPLOADED", steps["complete"]["run"])
        self.assertNotIn("deploy-pages", str(action))


if __name__ == "__main__":
    unittest.main()
