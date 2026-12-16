"""Immutable channel observations: no publication or execution grants."""
from dataclasses import replace
import unittest
from pathlib import Path
import tempfile
import subprocess
from unittest.mock import Mock, patch

from tools.devflow_mcp_core import DevflowMCPError, GitHubReader
from tools.reference_host_policy import ReleaseChannel, observe_immutable_release_source
from tools import reference_verify_native as native_host

REPO = "kinoko34077/devflow"
COMMIT, TREE, TAG_OBJECT = "1"*40, "2"*40, "3"*40
CHANNEL = ReleaseChannel(REPO, 1385584542, "ci-runtime-v1", 79015263, "main",
                         366716152, ".github/workflows/project-sync-tests.yml",
                         ("verify", "mcp-stdio-python311"))
TAG = CHANNEL.channel + "-" + COMMIT


class ReleaseSourceTests(unittest.TestCase):
    def setUp(self):
        self.reader = Mock()
        self.release = {"id": 42, "author": {"id": CHANNEL.publisher_id}, "tag_name": TAG,
                        "html_url": f"https://github.com/{REPO}/releases/tag/{TAG}",
                        "immutable": True, "draft": False, "prerelease": False,
                        "published_at": "2026-12-09T00:00:00Z"}
        self.reader.get_latest_release.return_value = self.release
        self.reader.get_release_tag_commit.return_value = COMMIT
        self.native = {"status": "NATIVE_SOURCE_CANDIDATE", "repository": REPO,
                       "repository_id": CHANNEL.repository_id, "channel": CHANNEL.channel,
                       "policy_revision": f"release:42:{TAG}", "commit": COMMIT, "tree_sha": TREE,
                       "source_ref": "native", "job_source_refs": ("verify", "stdio")}

    def observe(self, channel=CHANNEL):
        with patch("tools.reference_host_policy.read_fixed_source_verification", return_value=self.native) as check:
            result = observe_immutable_release_source(self.reader, channel)
        return result, check

    def test_resolves_exact_source_using_existing_guarantee_not_execution_grant(self):
        result, check = self.observe()
        self.assertEqual(result["status"], "RELEASE_SOURCE_CANDIDATE")
        self.assertEqual((result["commit"], result["tree_sha"]), (COMMIT, TREE))
        self.assertFalse(result["can_authorize_execution"])
        self.assertTrue(result["requires_source_revalidation"])
        required = check.call_args.args[1]
        self.assertEqual((required.commit, required.repository_id, required.required_jobs),
                         (COMMIT, CHANNEL.repository_id, CHANNEL.required_jobs))
        self.assertEqual(self.reader.get_latest_release.call_count, 2)
        self.assertEqual(self.reader.get_release_tag_commit.call_count, 2)

    def test_no_release_or_wrong_release_never_searches_older_release(self):
        for row in (None, dict(self.release, immutable=False), dict(self.release, draft=True),
                    dict(self.release, prerelease=True), dict(self.release, author={"id": 1}),
                    dict(self.release, id=True), dict(self.release, tag_name="another-v1-" + COMMIT),
                    dict(self.release, html_url="https://example.invalid"),
                    dict(self.release, published_at="2026-12-09")):
            with self.subTest(row=row):
                self.reader.get_latest_release.return_value = row
                result, check = self.observe()
                self.assertEqual(result["status"], "HOLD")
                check.assert_not_called()

    def test_tag_mismatch_invalid_policy_or_wrong_native_source(self):
        self.reader.get_release_tag_commit.return_value = "4"*40
        result, check = self.observe()
        self.assertEqual(result["reason"], "RELEASE_TAG_COMMIT_MISMATCH")
        check.assert_not_called()
        self.reader.get_release_tag_commit.return_value = COMMIT
        self.native["repository_id"] = 5
        self.assertEqual(self.observe()[0]["reason"], "RELEASE_NATIVE_EVIDENCE_UNPROVEN")
        self.assertEqual(self.observe(replace(CHANNEL, publisher_id=True))[0]["reason"],
                         "RELEASE_CHANNEL_INVALID")

    def test_malformed_or_mismatched_native_evidence_is_held(self):
        original = self.native
        for value in (None, [], dict(original, channel="other"),
                      dict(original, policy_revision="other"), dict(original, commit="4"*40),
                      dict(original, tree_sha="invalid"), dict(original, repository="other/repo")):
            with self.subTest(value=value):
                self.native = value
                result, _ = self.observe()
                self.assertEqual(result["reason"], "RELEASE_NATIVE_EVIDENCE_UNPROVEN")
                self.assertFalse(result["can_authorize_execution"])

    def test_invalid_channel_and_tag_rejected_before_native_lookup(self):
        for channel in (None, replace(CHANNEL, channel="bad/channel"),
                        replace(CHANNEL, repository_id=0)):
            with self.subTest(channel=channel):
                result, check = self.observe(channel)
                self.assertEqual(result["reason"], "RELEASE_CHANNEL_INVALID")
                check.assert_not_called()
        self.reader.get_latest_release.assert_not_called()
        bad_tag = CHANNEL.channel + "-not-a-commit"
        self.reader.get_latest_release.return_value = dict(
            self.release, tag_name=bad_tag,
            html_url=f"https://github.com/{REPO}/releases/tag/{bad_tag}")
        result, check = self.observe()
        self.assertEqual(result["reason"], "RELEASE_CHANNEL_IDENTITY_UNPROVEN")
        check.assert_not_called()

    def test_latest_release_changed_during_read(self):
        self.reader.get_latest_release.side_effect = [self.release, dict(self.release, id=43)]
        self.assertEqual(self.observe()[0]["reason"], "RELEASE_SOURCE_CHANGED")

    def test_stages_exact_release_git_snapshot_and_rechecks_pointer(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            remote = root / "fixture-origin"
            remote.mkdir()
            def git(*args):
                return subprocess.check_output(["git", *map(str, args)],
                                               stderr=subprocess.DEVNULL).decode("ascii").strip()
            git("-C", remote, "init", "-q", "--template=")
            (remote / "fixture.txt").write_text("source only", encoding="utf-8")
            git("-C", remote, "add", ".")
            git("-C", remote, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-qm", "fixture")
            commit, tree = git("-C", remote, "rev-parse", "HEAD"), git("-C", remote, "rev-parse", "HEAD^{tree}")
            tag = CHANNEL.channel + "-" + commit
            self.release.update(tag_name=tag, html_url=f"https://github.com/{REPO}/releases/tag/{tag}")
            self.reader.get_release_tag_commit.return_value = commit
            self.native.update(commit=commit, tree_sha=tree, policy_revision=f"release:42:{tag}")
            host = root / "host"
            host.mkdir()
            def fixture_git(*args):
                args = list(args)
                if "fetch" in args:
                    self.assertEqual(args[-2:], [f"https://github.com/{REPO}.git", commit])
                    self.assertIn("--no-recurse-submodules", args)
                    args[-2] = remote.as_uri()  # local fixture only
                return git(*args)
            with patch("tools.reference_host_policy.read_fixed_source_verification",
                       return_value=self.native) as check:
                with native_host.staged_release_source(self.reader, CHANNEL, host, fixture_git) as (source, receipt):
                    self.assertEqual((source / "fixture.txt").read_text(encoding="utf-8"), "source only")
                    self.assertEqual(receipt["status"], "RELEASE_SOURCE_STAGED")
                    self.assertEqual((receipt["commit"], receipt["tree_sha"]), (commit, tree))
                    self.assertTrue(receipt["checkout_identity_verified"])
                    self.assertFalse(receipt["can_authorize_execution"])
                check.assert_called_once()
            self.assertEqual(self.reader.get_latest_release.call_count, 3)
            self.assertEqual(self.reader.get_release_tag_commit.call_count, 3)
            self.assertEqual(list(host.iterdir()), [])

    def test_staging_rejects_wrong_tree_and_pointer_change_and_cleans(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            for bad_tree, changed in (("4" * 40, False), (TREE, True)):
                with self.subTest(bad_tree=bad_tree, changed=changed):
                    self.reader.reset_mock()
                    self.reader.get_latest_release.side_effect = [
                        self.release, self.release,
                        dict(self.release, id=43) if changed else self.release,
                    ]
                    def fixture_git(*args):
                        if args[-1] == "HEAD":
                            return COMMIT
                        if args[-1] == "HEAD^{tree}":
                            return bad_tree
                        return ""
                    with patch("tools.reference_host_policy.read_fixed_source_verification",
                               return_value=self.native), self.assertRaises(native_host.NativeVerifyError):
                        with native_host.staged_release_source(self.reader, CHANNEL, root, fixture_git):
                            self.fail("Invalid staged source was yielded")
                    self.assertEqual(list(root.iterdir()), [])
                    self.assertEqual(self.reader.get_latest_release.call_count, 3 if changed else 2)

    def test_staging_missing_release_does_not_fetch_or_fallback(self):
        self.reader.get_latest_release.return_value = None
        runner = Mock()
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            with patch("tools.reference_host_policy.read_fixed_source_verification") as check:
                with self.assertRaises(native_host.NativeVerifyError):
                    with native_host.staged_release_source(self.reader, CHANNEL, root, runner):
                        self.fail("Missing release was yielded")
            runner.assert_not_called()
            check.assert_not_called()
            self.assertEqual(list(root.iterdir()), [])

    def test_native_failure_not_admitted(self):
        self.native["status"] = "NOT_SUCCESSFUL"
        self.assertEqual(self.observe()[0]["reason"], "RELEASE_NATIVE_EVIDENCE_UNPROVEN")


class ReleaseReaderTests(unittest.TestCase):
    def test_exact_lightweight_and_annotated_tag(self):
        prefix = f"https://api.github.com/repos/{REPO}/"
        release = {"id": 42}
        def transport(url, headers):
            if url == prefix + "releases/latest":
                return release
            if url == prefix + "git/ref/tags/" + TAG:
                return {"ref": "refs/tags/" + TAG,
                        "object": {"type": "tag", "sha": TAG_OBJECT}}
            if url == prefix + "git/tags/" + TAG_OBJECT:
                return {"sha": TAG_OBJECT, "tag": TAG,
                        "object": {"type": "commit", "sha": COMMIT}}
            self.fail("unexpected endpoint")
        reader = GitHubReader(transport=transport)
        self.assertEqual(reader.get_latest_release(REPO), release)
        self.assertEqual(reader.get_release_tag_commit(REPO, TAG), COMMIT)
        light = GitHubReader(transport=lambda url, headers: {
            "ref": "refs/tags/" + TAG, "object": {"type": "commit", "sha": COMMIT}})
        self.assertEqual(light.get_release_tag_commit(REPO, TAG), COMMIT)

    def test_annotated_tag_identity_and_target_type(self):
        prefix = f"https://api.github.com/repos/{REPO}/"
        annotated = {"sha": TAG_OBJECT, "tag": TAG,
                     "object": {"type": "commit", "sha": COMMIT}}
        for value in (dict(annotated, sha="4"*40), dict(annotated, tag="other"),
                      dict(annotated, object={"type": "tree", "sha": COMMIT}),
                      dict(annotated, object={"type": "blob", "sha": COMMIT})):
            with self.subTest(value=value):
                def transport(url, headers):
                    if url == prefix + "git/ref/tags/" + TAG:
                        return {"ref": "refs/tags/" + TAG,
                                "object": {"type": "tag", "sha": TAG_OBJECT}}
                    if url == prefix + "git/tags/" + TAG_OBJECT:
                        return value
                    self.fail("unexpected endpoint")
                with self.assertRaises(DevflowMCPError):
                    GitHubReader(transport=transport).get_release_tag_commit(REPO, TAG)

    def test_tag_invalid_or_unrelated_ref(self):
        reader = GitHubReader(transport=lambda url, headers: {
            "ref": "refs/heads/main", "object": {"type": "commit", "sha": COMMIT}})
        for tag in ("../main", TAG):
            with self.assertRaises(DevflowMCPError):
                reader.get_release_tag_commit(REPO, tag)


if __name__ == "__main__":
    unittest.main()
