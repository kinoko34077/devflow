"""Immutable channel observations: no publication or execution grants."""
from dataclasses import replace
import hashlib
import unittest
from pathlib import Path
import tempfile
import subprocess
from unittest.mock import Mock, call, patch

from tools.devflow_mcp_core import DevflowMCPError, GitHubReader
from tools.reference_host_policy import (
    ReleaseChannel, observe_immutable_release_source, release_source_pointer_matches,
    read_central_policy_snapshot, central_policy_scope_matches, FixedPolicyError,
)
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
        self.reader.get_release_by_tag.return_value = self.release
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

    def approved_policy(self, commit=COMMIT, tree=TREE):
        policy = f"""schema_version = 1
[[sources]]
repository = "{REPO}"
repository_id = {CHANNEL.repository_id}
channel = "{CHANNEL.channel}"
commit = "{commit}"
tree_sha = "{tree}"
branch = "{CHANNEL.branch}"
workflow_id = {CHANNEL.workflow_id}
workflow_path = "{CHANNEL.workflow_path}"
required_jobs = ["verify", "mcp-stdio-python311"]
""".encode()
        return policy, hashlib.sha256(policy).hexdigest()

    def test_approved_policy_matches_exact_source_without_extra_ci_read(self):
        # Another release can be published without interrupting the selected
        # one. The protected policy alone selects the source revision.
        self.reader.get_latest_release.return_value = dict(self.release, id=43)
        with patch("tools.reference_host_policy.read_fixed_source_verification",
                   return_value=self.native) as check:
            packet = self.approved_policy()
            candidate = observe_immutable_release_source(
                self.reader, CHANNEL, approved_policy=packet)
            self.assertEqual(candidate["status"], "RELEASE_SOURCE_CANDIDATE")
            self.assertEqual(candidate["approved_policy_digest"], packet[1])
            self.assertFalse(candidate["can_authorize_execution"])
            check.assert_called_once()
            self.assertEqual(self.reader.get_release_by_tag.call_args_list, [call(REPO, TAG)] * 2)
            self.assertTrue(release_source_pointer_matches(
                self.reader, CHANNEL, candidate, selected_by_policy=True))
            self.assertEqual(self.reader.get_release_by_tag.call_args_list, [call(REPO, TAG)] * 3)
            self.reader.get_latest_release.assert_not_called()

    def test_missing_selected_release_or_mismatched_policy_is_rejected_before_ci_or_fetch(self):
        packet = self.approved_policy(commit="4" * 40)
        good = self.approved_policy()
        # The exact selected tag is absent even though latest exists.
        self.reader.get_release_by_tag.return_value = None
        for channel, approval, reason in (
            (CHANNEL, packet, "RELEASE_CHANNEL_UNAVAILABLE"),
            (CHANNEL, (good[0], "0" * 64), "RELEASE_POLICY_NOT_APPROVED"),
            (replace(CHANNEL, workflow_id=1), good, "RELEASE_POLICY_NOT_APPROVED"),
            (replace(CHANNEL, required_jobs=("verify",)), good, "RELEASE_POLICY_NOT_APPROVED"),
            (replace(CHANNEL, channel="other-v1"), good, "RELEASE_POLICY_NOT_APPROVED"),
        ):
            with self.subTest(reason=reason, channel=channel):
                self.reader.reset_mock()
                with patch("tools.reference_host_policy.read_fixed_source_verification") as check:
                    result = observe_immutable_release_source(
                        self.reader, channel, approved_policy=approval)
                self.assertEqual(result["reason"], reason)
                check.assert_not_called()
                self.reader.get_release_tag_commit.assert_not_called()
                self.reader.get_latest_release.assert_not_called()
        with tempfile.TemporaryDirectory() as name:
            runner = Mock()
            with patch("tools.reference_host_policy.read_fixed_source_verification") as check:
                with self.assertRaises(native_host.NativeVerifyError):
                    with native_host.staged_release_source(
                        self.reader, CHANNEL, Path(name).resolve(), runner, approved_policy=packet):
                        self.fail("Unselected release staged")
                check.assert_not_called()
                runner.assert_not_called()

    def test_selected_release_drift_and_no_fallback(self):
        packet = self.approved_policy()
        for changed in (None, dict(self.release, id=43), dict(self.release, prerelease=True),
                        dict(self.release, immutable=False), dict(self.release, author={"id": 2})):
            with self.subTest(changed=changed):
                self.reader.reset_mock()
                self.reader.get_release_by_tag.side_effect = [self.release, changed]
                with patch("tools.reference_host_policy.read_fixed_source_verification",
                           return_value=self.native):
                    result = observe_immutable_release_source(
                        self.reader, CHANNEL, approved_policy=packet)
                self.assertEqual(result["reason"], "RELEASE_SOURCE_CHANGED")
                self.reader.get_latest_release.assert_not_called()
        self.reader.get_release_by_tag.side_effect = None

    def test_policy_tree_mismatch_and_match(self):
        with patch("tools.reference_host_policy.read_fixed_source_verification",
                   return_value=self.native) as check:
            result = observe_immutable_release_source(
                self.reader, CHANNEL, approved_policy=self.approved_policy(tree="4" * 40))
            self.assertEqual(result["reason"], "RELEASE_POLICY_TREE_MISMATCH")
            result = observe_immutable_release_source(
                self.reader, CHANNEL, approved_policy=self.approved_policy())
            self.assertEqual(result["status"], "RELEASE_SOURCE_CANDIDATE")
            self.assertFalse(result["can_authorize_execution"])
            self.assertEqual(check.call_count, 2)

    def test_pointer_match_rejects_mismatched_candidate_before_reads(self):
        candidate, _ = self.observe()
        for key, value in (
            ("repository", "other/repo"), ("repository_id", 1), ("channel", "other-v1"),
            ("publisher_id", 1), ("tag", CHANNEL.channel + "-" + "4" * 40),
            ("commit", "4" * 40), ("can_authorize_execution", True),
        ):
            with self.subTest(key=key):
                self.reader.reset_mock()
                self.assertFalse(release_source_pointer_matches(
                    self.reader, CHANNEL, dict(candidate, **{key: value})))
                self.reader.get_latest_release.assert_not_called()
        for error in (DevflowMCPError("unavailable"), TypeError(), ValueError(), KeyError()):
            with self.subTest(error=type(error)):
                self.reader.get_latest_release.side_effect = error
                self.assertFalse(release_source_pointer_matches(self.reader, CHANNEL, candidate))

    def test_staging_context_and_candidate_identity_denied_before_fetch(self):
        candidate, _ = self.observe()
        runner = Mock()
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            for channel, host in (
                (replace(CHANNEL, repository="other/repo"), root),
                (replace(CHANNEL, repository_id=1), root),
                (CHANNEL, root / ".." / root.name),
            ):
                with self.subTest(channel=channel, host=host):
                    with patch("tools.reference_host_policy.observe_immutable_release_source") as observe:
                        with self.assertRaises(native_host.NativeVerifyError):
                            with native_host.staged_release_source(self.reader, channel, host, runner):
                                self.fail("Invalid context")
                        observe.assert_not_called()
            for key, value in (
                ("repository", "other/repo"), ("repository_id", 1), ("channel", "other-v1"),
                ("publisher_id", 1), ("can_authorize_execution", True),
            ):
                with self.subTest(key=key):
                    with patch("tools.reference_host_policy.observe_immutable_release_source",
                               return_value=dict(candidate, **{key: value})):
                        with self.assertRaises(native_host.NativeVerifyError):
                            with native_host.staged_release_source(self.reader, CHANNEL, root, runner):
                                self.fail("Invalid candidate")
            runner.assert_not_called()
            self.assertEqual(list(root.iterdir()), [])

    def test_exact_checkout_rejects_other_repository_and_existing_destination(self):
        runner = Mock()
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            for repository, destination in ((REPO, root), ("other/repo", root / "new")):
                with self.subTest(repository=repository):
                    with self.assertRaises(native_host.NativeVerifyError):
                        native_host._checkout_exact_source(runner, destination, repository, COMMIT, TREE)
            runner.assert_not_called()

    def test_malformed_approved_policy_is_held(self):
        raw = b"schema_version = ["
        for packet in (raw, (raw,), (raw, "0" * 64, None),
                       (raw, hashlib.sha256(raw).hexdigest())):
            with self.subTest(packet=packet):
                with patch("tools.reference_host_policy.read_fixed_source_verification") as check:
                    result = observe_immutable_release_source(
                        self.reader, CHANNEL, approved_policy=packet)
                self.assertEqual(result["reason"], "RELEASE_POLICY_NOT_APPROVED")
                check.assert_not_called()
        self.reader.get_latest_release.assert_not_called()

    def test_explicit_rollback_selects_only_the_admitted_existing_release(self):
        older = "4" * 40
        packet = self.approved_policy(commit=older)
        original_latest = dict(self.release)
        self.reader.get_latest_release.return_value = original_latest
        self.reader.get_release_by_tag.return_value = None
        with patch("tools.reference_host_policy.read_fixed_source_verification",
                   return_value=self.native) as check:
            self.assertEqual(observe_immutable_release_source(
                self.reader, CHANNEL, approved_policy=packet)["reason"],
                "RELEASE_CHANNEL_UNAVAILABLE")
            check.assert_not_called()
            tag = CHANNEL.channel + "-" + older
            self.reader.get_release_by_tag.return_value = dict(
                self.release, tag_name=tag, html_url=f"https://github.com/{REPO}/releases/tag/{tag}")
            self.reader.get_release_tag_commit.return_value = older
            self.native.update(commit=older, policy_revision=f"release:42:{tag}")
            result = observe_immutable_release_source(
                self.reader, CHANNEL, approved_policy=packet)
            self.assertEqual(result["commit"], older)
            self.assertFalse(result["can_authorize_execution"])
            self.reader.get_latest_release.assert_not_called()
            self.assertEqual(self.reader.get_release_by_tag.call_args_list, [call(REPO, tag)] * 3)

    def central_fixture(self):
        from tools.reference_host_policy import _CENTRAL_POLICY_PATHS
        policy, digest = self.approved_policy()
        blobs = {}
        files = {}
        for path, data in zip(_CENTRAL_POLICY_PATHS, (policy, digest.encode() + b"\n")):
            # Independent Git implementation: never duplicate the production
            # blob hash formula in this fixture.
            oid = subprocess.check_output(
                ["git", "hash-object", "--stdin"], input=data,
            ).decode("ascii").strip()
            blobs[path] = oid
            files[path] = {"sha": oid, "content": data.decode()}
        self.reader.get_branch_head.return_value = COMMIT
        self.reader.get_file.side_effect = lambda repo, path, *, ref: files[path]
        scope = {"status": "OBSERVED", "repository": REPO, "commit_sha": COMMIT,
                 "entries": [{"path": path, "present": True, "mode": "100644",
                              "type": "blob", "sha": oid} for path, oid in blobs.items()]}
        return policy, digest, files, scope

    def test_central_policy_snapshot_binds_exact_blob_bytes(self):
        policy, digest, files, scope = self.central_fixture()
        with patch("tools.reference_host_policy.read_scoped_tree_identity",
                   return_value=scope):
            actual, checksum, snapshot = read_central_policy_snapshot(self.reader)
            self.assertEqual((actual, checksum), (policy, digest))
            self.assertTrue(central_policy_scope_matches(self.reader, snapshot))
            self.reader.get_branch_head.return_value = "5" * 40
            scope["commit_sha"] = "5" * 40
            self.assertTrue(central_policy_scope_matches(self.reader, snapshot))
            scope["entries"][0]["sha"] = "6" * 40
            self.assertFalse(central_policy_scope_matches(self.reader, snapshot))
            with self.assertRaises(FixedPolicyError):
                read_central_policy_snapshot(self.reader)

    def test_central_policy_rejects_symlink_and_malformed_contents(self):
        policy, digest, files, scope = self.central_fixture()
        with patch("tools.reference_host_policy.read_scoped_tree_identity",
                   return_value=scope):
            scope["entries"][0]["mode"] = "120000"
            with self.assertRaises(FixedPolicyError):
                read_central_policy_snapshot(self.reader)
            self.reader.get_file.assert_not_called()
            scope["entries"][0]["mode"] = "100644"
            next(iter(files.values()))["content"] += "tampered"
            with self.assertRaises(FixedPolicyError):
                read_central_policy_snapshot(self.reader)

    def test_central_stage_rechecks_policy_before_yield(self):
        from contextlib import contextmanager
        policy, digest, files, scope = self.central_fixture()
        @contextmanager
        def stage(reader, channel, root, runner, *, approved_policy):
            self.assertEqual(approved_policy, (policy, digest))
            yield root, {"can_authorize_execution": False}
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            with patch("tools.reference_host_policy.read_scoped_tree_identity", return_value=scope), \
                 patch("tools.reference_verify_native.staged_release_source", side_effect=stage), \
                 patch("tools.reference_host_policy.central_policy_scope_matches",
                       side_effect=[False, True]):
                with self.assertRaises(native_host.NativeVerifyError):
                    with native_host.staged_central_policy_release(self.reader, CHANNEL, root, Mock()):
                        self.fail("Revoked policy yielded")
                with native_host.staged_central_policy_release(
                        self.reader, CHANNEL, root, Mock()) as (_, receipt):
                    self.assertFalse(receipt["can_authorize_execution"])
                    self.assertFalse(receipt["policy_authority_verified"])
                    self.assertEqual(receipt["policy_commit"], COMMIT)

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

    def test_exact_release_lookup_and_no_unrelated_tag(self):
        prefix = f"https://api.github.com/repos/{REPO}/"
        release = {"id": 42, "tag_name": TAG}
        transport = Mock(return_value=release)
        reader = GitHubReader(transport=transport)
        self.assertEqual(reader.get_release_by_tag(REPO, TAG), release)
        self.assertEqual(transport.call_args.args[0], prefix + "releases/tags/" + TAG)
        transport.return_value = dict(release, tag_name="other")
        with self.assertRaises(DevflowMCPError):
            reader.get_release_by_tag(REPO, TAG)
        transport.reset_mock()
        with self.assertRaises(DevflowMCPError):
            reader.get_release_by_tag(REPO, "../main")
        transport.assert_not_called()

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
