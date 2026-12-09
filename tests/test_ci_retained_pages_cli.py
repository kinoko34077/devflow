"""Two-step local native handoff, using the existing artifact validator."""
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools.ci_github_evidence import ArtifactProducer
from tools.ci_retained_artifact import ArtifactRejected
from tools.ci_retained_pages_cli import prepare_handoff, read_profile
from tests.test_ci_retained_artifact import tar_bytes, zip_bytes, native
import tarfile

REPO = "kinoko34077/demo"
TARGET = "1"*40
PRODUCER = ArtifactProducer(100, "main", 13, ".github/workflows/pages.yml",
                            "3"*40, "verify", "checkout ", "upload ", "github-pages")


class NativeHandoffTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name).resolve()
        self.root = base / "handoff"
        self.root.mkdir()
        self.profile = base / "profile.json"
        self.profile_data = {"schema_version": 1, "repository": REPO,
                             "producer": asdict(PRODUCER), "max_archive_bytes": 100000,
                             "max_tar_bytes": 100000, "required_files": ["index.html"]}
        self.write_profile()
        self.tar = tar_bytes([("index.html", tarfile.REGTYPE, b"site")])
        self.raw = zip_bytes(self.tar)
        self.observation = {"pr_number": 7, "run_id": 42, "candidate": {
            "status": "OBSERVED", "candidate_kind": "MERGED_COMMIT",
            "decision": {"action": "REUSE_CANDIDATE", "evidence_refs": ("native",)},
            "artifact": native(self.raw),
        }}

    def write_profile(self):
        raw = json.dumps(self.profile_data).encode("utf-8")
        self.profile.write_bytes(raw)
        self.digest = hashlib.sha256(raw).hexdigest()

    def phase(self, phase, **override):
        kwargs = dict(phase=phase, repository=REPO, target_sha=TARGET,
                      profile=self.profile, digest=self.digest, root=self.root)
        kwargs.update(override)
        return prepare_handoff(None, **kwargs)

    def observe(self):
        with patch("tools.ci_retained_pages_cli.observe_retained_pages_for_target",
                   return_value=self.observation):
            return self.phase("observe")

    def stage(self, observation=None):
        with patch("tools.ci_retained_artifact.observe_retained_pages_for_target",
                   return_value=self.observation if observation is None else observation):
            return self.phase("stage")

    def test_real_bytes_json_round_trip_and_exclusive_staging(self):
        result = self.observe()
        self.assertEqual((result["status"], result["artifact_id"], result["run_id"]),
                         ("DOWNLOAD_CANDIDATE", 51, 42))
        self.assertFalse(result["can_skip_verification"])
        (self.root / "raw/site.zip").write_bytes(self.raw)
        result = self.stage()
        self.assertEqual(result["status"], "STAGED_CANDIDATE")
        self.assertEqual((self.root / "staged/artifact.tar").read_bytes(), self.tar)
        self.assertFalse(result["can_authorize_publication"])
        with self.assertRaises(ArtifactRejected):
            self.stage()

    def test_changed_profile_or_repo_or_nonfresh_root_refused(self):
        for kwargs in ({"digest": "0"*64}, {"repository": "kinoko34077/other"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ArtifactRejected):
                self.phase("observe", **kwargs)
        (self.root / "existing").touch()
        with self.assertRaises(ArtifactRejected):
            self.observe()

    def test_bad_or_multiple_zip_never_stages(self):
        self.observe()
        file = self.root / "raw/site.zip"
        file.write_bytes(self.raw + b"x")
        with self.assertRaises(ArtifactRejected):
            self.stage()
        self.assertFalse((self.root / "staged").exists())
        file.write_bytes(self.raw)
        (self.root / "raw/other.zip").write_bytes(self.raw)
        with self.assertRaises(ArtifactRejected):
            self.stage()
        self.assertFalse((self.root / "staged").exists())

    def test_changed_native_identity_never_stages(self):
        self.observe()
        (self.root / "raw/site.zip").write_bytes(self.raw)
        with self.assertRaises(ArtifactRejected):
            self.stage(dict(self.observation, run_id=43))
        self.assertFalse((self.root / "staged").exists())

    def test_packet_context_tampering_never_stages(self):
        self.observe()
        (self.root / "raw/site.zip").write_bytes(self.raw)
        record = self.root / "observation.json"
        original = json.loads(record.read_text())
        for key, value in (("profile_sha256", "0"*64),
                           ("repository", "kinoko34077/other"),
                           ("target_sha", "f"*40)):
            with self.subTest(key=key):
                record.write_text(json.dumps(dict(original, **{key: value})))
                with self.assertRaises(ArtifactRejected):
                    self.stage()
                self.assertFalse((self.root / "staged").exists())

    def test_raw_symlink_or_directory_never_stages(self):
        self.observe()
        raw = self.root / "raw/site.zip"
        outside = self.root / "outside.zip"
        outside.write_bytes(self.raw)
        raw.mkdir()
        with self.assertRaises(ArtifactRejected):
            self.stage()
        raw.rmdir()
        try:
            raw.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("symlink unavailable")
        with self.assertRaises(ArtifactRejected):
            self.stage()
        self.assertFalse((self.root / "staged").exists())

    def test_native_archive_bound_checked_before_download_and_stage(self):
        self.profile_data["max_archive_bytes"] = len(self.raw) - 1
        self.write_profile()
        with self.assertRaises(ArtifactRejected):
            self.observe()
        self.assertFalse((self.root / "raw").exists())
        self.profile_data["max_archive_bytes"] = len(self.raw)
        self.write_profile()
        self.observe()
        (self.root / "raw/site.zip").write_bytes(self.raw + b"x")
        with self.assertRaises(ArtifactRejected):
            self.stage()
        self.assertFalse((self.root / "staged").exists())

    def test_wrong_bounds_or_duplicate_profile_keys_refused(self):
        self.profile_data["max_archive_bytes"] = True
        self.write_profile()
        with self.assertRaises(ArtifactRejected):
            read_profile(self.profile, self.digest, REPO, TARGET)
        self.profile.write_bytes(b'{"repository":"a","repository":"b"}')
        with self.assertRaises(ValueError):
            read_profile(self.profile, hashlib.sha256(self.profile.read_bytes()).hexdigest(), REPO, TARGET)


if __name__ == "__main__":
    unittest.main()
