"""Native ZIP identity, opaque Pages transfer and protected read boundary."""
import hashlib
import io
import tarfile
import unittest
import zipfile
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from tools.devflow_mcp_core import GitHubReader

from tools.ci_retained_artifact import (
    ArtifactRejected, read_verified_pages_tar, discover_retained_pages_source,
    observe_retained_pages_for_target, validate_retained_pages_for_target,
)
from tools.ci_github_evidence import ArtifactProducer


def tar_bytes(entries):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as archive:
        for name, kind, data in entries:
            item = tarfile.TarInfo(name)
            item.type = kind
            item.size = len(data)
            archive.addfile(item, io.BytesIO(data))
    return out.getvalue()


def zip_bytes(payload, name="artifact.tar", extra=False, special=False):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        if special:
            info = zipfile.ZipInfo(name)
            info.create_system = 3
            info.external_attr = 0o120777 << 16
            archive.writestr(info, payload)
        else:
            archive.writestr(name, payload)
        if extra:
            archive.writestr("extra", b"extra")
    return out.getvalue()


def native(raw):
    return {"id": 51, "size_in_bytes": len(raw), "digest": "sha256:" + hashlib.sha256(raw).hexdigest()}


class RetainedPagesTests(unittest.TestCase):
    def setUp(self):
        self.tar = tar_bytes([("./", tarfile.DIRTYPE, b""), ("./index.html", tarfile.REGTYPE, b"site"),
                              ("./app.wasm", tarfile.REGTYPE, b"wasm")])
        self.raw = zip_bytes(self.tar)
        self.artifact = native(self.raw)

    def read(self, raw, artifact=None, **kwargs):
        return read_verified_pages_tar(
            raw, native(raw) if artifact is None else artifact,
            max_archive_bytes=100000, max_tar_bytes=kwargs.pop("max_tar_bytes", 100000),
            **kwargs,
        )

    def test_opaque_tar_identity_and_required_files(self):
        self.assertEqual(self.read(self.raw, required_files=("index.html", "app.wasm")), self.tar)
        with self.assertRaises(ArtifactRejected):
            self.read(self.raw, required_files=("missing.html",))

    def test_native_digest_size_and_member_bound(self):
        for artifact in (dict(self.artifact, digest="sha256:" + "0"*64),
                         dict(self.artifact, size_in_bytes=len(self.raw)+1),
                         dict(self.artifact, size_in_bytes=True)):
            with self.subTest(artifact=artifact), self.assertRaises(ArtifactRejected):
                self.read(self.raw, artifact)
        with self.assertRaises(ArtifactRejected):
            self.read(self.raw, max_tar_bytes=100)

    def test_zip_member_identity(self):
        for raw in (zip_bytes(self.tar, extra=True), zip_bytes(self.tar, "../artifact.tar"),
                    zip_bytes(self.tar, special=True)):
            with self.subTest(raw_size=len(raw)), self.assertRaises(ArtifactRejected):
                self.read(raw)

    def test_unsafe_tar_and_trailing_archive(self):
        for entries in ([("../index.html", tarfile.REGTYPE, b"x")],
                        [("/index.html", tarfile.REGTYPE, b"x")],
                        [("x\\y", tarfile.REGTYPE, b"x")],
                        [("x\x01y", tarfile.REGTYPE, b"x")],
                        [("C:/index.html", tarfile.REGTYPE, b"x")],
                        [("./", tarfile.DIRTYPE, b"")],
                        [("x", tarfile.SYMTYPE, b"")],
                        [("x", tarfile.LNKTYPE, b"")],
                        [("x", tarfile.REGTYPE, b"x"), ("./x", tarfile.REGTYPE, b"y")],
                        [("x", tarfile.REGTYPE, b"x"), ("x/y", tarfile.REGTYPE, b"y")]):
            with self.subTest(entries=entries), self.assertRaises(ArtifactRejected):
                self.read(zip_bytes(tar_bytes(entries)))
        with self.assertRaises(ArtifactRejected):
            self.read(zip_bytes(self.tar + self.tar))
        with self.assertRaises(ArtifactRejected):
            self.read(zip_bytes(self.tar[:-1] + b"x"))

    def test_validate_native_archive_and_reobserve(self):
        candidate = {"status": "OBSERVED", "candidate_kind": "MERGED_COMMIT",
                     "decision": {"action": "REUSE_CANDIDATE"}, "artifact": self.artifact,
                     "can_skip_verification": False, "can_authorize_publication": False}
        observation = {"pr_number": 7, "run_id": 42, "candidate": candidate}
        kwargs = dict(max_archive_bytes=100000, max_tar_bytes=100000)
        args = (None, "kinoko34077/demo", "1"*40, None, observation, self.raw)
        with patch("tools.ci_retained_artifact.observe_retained_pages_for_target",
                   return_value=observation) as observe:
            self.assertEqual(validate_retained_pages_for_target(*args, **kwargs),
                             (observation, self.tar))
            observe.assert_called_once()
        for bad in (dict(observation, run_id=43),
                    dict(observation, candidate=dict(candidate, artifact=dict(self.artifact, id=52)))):
            with patch("tools.ci_retained_artifact.observe_retained_pages_for_target", return_value=bad):
                with self.assertRaises(ArtifactRejected):
                    validate_retained_pages_for_target(*args, **kwargs)
        with patch("tools.ci_retained_artifact.observe_retained_pages_for_target") as observe:
            with self.assertRaises(ArtifactRejected):
                validate_retained_pages_for_target(*args[:-1], self.raw + b"x", **kwargs)
            observe.assert_not_called()

    def test_observation_requires_merged_reuse_candidate(self):
        result = {"status": "OBSERVED", "candidate_kind": "MERGED_COMMIT",
                  "decision": {"action": "REUSE_CANDIDATE"}, "artifact": self.artifact}
        args = (None, "kinoko34077/demo", "1"*40, None)
        with patch("tools.ci_retained_artifact.discover_retained_pages_source", return_value=(7, 42)), patch(
                "tools.ci_retained_artifact.read_retained_artifact_candidate", return_value=result):
            self.assertEqual(observe_retained_pages_for_target(*args),
                             {"pr_number": 7, "run_id": 42, "candidate": result})
        for bad in (dict(result, candidate_kind="SYNTHETIC_MERGE"),
                    dict(result, decision={"action": "RUN"})):
            with patch("tools.ci_retained_artifact.discover_retained_pages_source", return_value=(7, 42)), patch(
                    "tools.ci_retained_artifact.read_retained_artifact_candidate", return_value=bad):
                with self.assertRaises(ArtifactRejected):
                    observe_retained_pages_for_target(*args)


class NativeSourceDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.repo = "kinoko34077/demo"
        self.target, self.head = "1"*40, "2"*40
        self.producer = ArtifactProducer(100, "main", 13, ".github/workflows/pages.yml",
                                         "3"*40, "verify", "checkout ", "upload ", "github-pages")
        self.reader = Mock()
        self.reader.get_commit_pull_requests.return_value = [
            {"number": 7, "state": "closed", "merge_commit_sha": self.target},
            {"number": 8, "state": "open", "merge_commit_sha": self.target},
        ]
        self.reader.get_branch_head.return_value = self.target
        self.pr = {"status": "OBSERVED", "head_sha": self.head,
                   "candidate": {"kind": "MERGED_COMMIT", "sha": self.target},
                   "source_identity": {"base_ref": "main", "head_ref": "feature",
                                       "head_repository_id": 100, "base_repository_id": 100}}
        self.run = {"id": 42, "run_number": 12, "event": "pull_request", "head_sha": self.head,
                    "head_branch": "feature", "workflow_id": 13, "path": self.producer.workflow_path,
                    "repository": {"id": 100}, "head_repository": {"id": 100},
                    "status": "completed", "conclusion": "success"}

    def discover(self, records, count=None):
        self.reader.get_fixed_pr_workflow_runs.return_value = {
            "workflow_runs": records, "total_count": len(records) if count is None else count}
        with patch("tools.ci_retained_artifact.read_pr_verification", return_value=self.pr):
            return discover_retained_pages_source(self.reader, self.repo, self.target, self.producer)

    def test_native_lookup_requests_pull_request_event_not_push(self):
        def transport(url, headers):
            query = parse_qs(urlsplit(url).query)
            self.assertEqual(query["event"], ["pull_request"])
            self.assertEqual(query["head_sha"], [self.head])
            self.assertEqual(query["branch"], ["feature"])
            self.assertTrue(urlsplit(url).path.endswith("/actions/workflows/13/runs"))
            return {"workflow_runs": [self.run], "total_count": 1}
        reader = GitHubReader(transport=transport)
        self.assertEqual(reader.get_fixed_pr_workflow_runs(
            self.repo, 13, self.head, "feature")["workflow_runs"], [self.run])

    def test_newest_exact_head_run_not_list_order(self):
        self.assertEqual(self.discover([dict(self.run, id=41, run_number=11), self.run]), (7, 42))
        self.reader.get_fixed_pr_workflow_runs.assert_called_once_with(self.repo, 13, self.head, "feature")

    def test_newer_failure_or_ambiguity_never_falls_back_to_older_success(self):
        for rows, count in (([self.run, dict(self.run, id=43, run_number=13, conclusion="failure")], 2),
                            ([self.run, dict(self.run, id=43, run_number=13, status="in_progress")], 2),
                            ([self.run], 2), ([self.run, dict(self.run, id=43)], 2),
                            ([dict(self.run, head_repository={"id": 200})], 1)):
            with self.subTest(rows=rows, count=count), self.assertRaises(ArtifactRejected):
                self.discover(rows, count)

    def test_wrong_producer_event_head_path_or_repository(self):
        for row in (dict(self.run, event="push"),
                    dict(self.run, head_sha="4"*40),
                    dict(self.run, path=".github/workflows/other.yml"),
                    dict(self.run, repository={"id": 200}),
                    dict(self.run, workflow_id=14)):
            with self.subTest(row=row), self.assertRaises(ArtifactRejected):
                self.discover([row])

    def test_wrong_pr_source_or_merge_commit(self):
        original = self.pr["source_identity"]
        for source in (dict(original, base_ref="other"),
                       dict(original, head_repository_id=200),
                       dict(original, base_repository_id=200)):
            with self.subTest(source=source):
                self.pr["source_identity"] = source
                with self.assertRaises(ArtifactRejected):
                    self.discover([self.run])
        self.pr["source_identity"] = original
        self.reader.get_commit_pull_requests.return_value = [
            {"number": 7, "state": "closed", "merge_commit_sha": self.head}]
        with self.assertRaises(ArtifactRejected):
            self.discover([self.run])

    def test_ambiguous_merge_and_changed_target(self):
        self.reader.get_commit_pull_requests.return_value.append(
            {"number": 9, "state": "closed", "merge_commit_sha": self.target})
        with self.assertRaises(ArtifactRejected):
            self.discover([self.run])
        self.reader.get_commit_pull_requests.return_value.pop()
        self.reader.get_branch_head.return_value = self.head
        with self.assertRaises(ArtifactRejected):
            self.discover([self.run])

    def test_new_run_during_observation_refuses_candidate(self):
        candidate = {"status": "OBSERVED", "candidate_kind": "MERGED_COMMIT",
                     "decision": {"action": "REUSE_CANDIDATE"}}
        with patch("tools.ci_retained_artifact.discover_retained_pages_source",
                   side_effect=[(7, 42), (7, 43)]), patch(
                       "tools.ci_retained_artifact.read_retained_artifact_candidate", return_value=candidate):
            with self.assertRaises(ArtifactRejected):
                observe_retained_pages_for_target(self.reader, self.repo, self.target, self.producer)


if __name__ == "__main__":
    unittest.main()
