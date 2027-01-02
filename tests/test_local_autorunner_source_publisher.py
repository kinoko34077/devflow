import hashlib
from contextlib import redirect_stderr
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tools import devflow_mcp_release_manager as manager
from tools import local_autorunner_source_publisher as publisher
from tools import local_autorunner as runner

SOURCE = Path(__file__).resolve().parents[1]
SHA = "a" * 40
OWNER = {"id": 79015263, "login": "kinoko34077"}


class FixedPublisherTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.repo = base / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "user.name", "fixture")
        self.runner = self.repo / publisher.RUNNER
        self.runner.parent.mkdir()
        self.runner.write_bytes((SOURCE / publisher.RUNNER).read_bytes())
        self.initial = self.commit("baseline")
        self.fallback = base / "fixed" / "tools" / "local_autorunner.py"
        self.fallback.parent.mkdir(parents=True)
        self.fallback.write_bytes(self.runner.read_bytes())
        self.root = base / publisher.ROOT_NAME
        self.root.mkdir(mode=0o700)
        self.state = base / "state"
        self.state.mkdir()
        (self.state / "jobs.json").write_text(json.dumps({"schema_version": 1, "jobs": []}))

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True,
                              text=True, check=True).stdout.strip()

    def commit(self, message):
        self.git("add", ".")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def promote(self, latest):
        with mock.patch.object(manager, "trusted_main", return_value=latest), mock.patch.object(
            publisher, "reviewed_merge", side_effect=lambda repo, sha, gh, readers: {"sha": sha}
        ) as proofs:
            result = publisher.promote(root=self.root, repo=self.repo, fallback=self.fallback,
                                       fallback_sha=self.initial, gh=Path("/unused"),
                                       python=Path(sys.executable), state_dir=self.state, readers=(None, None))
        return result, [call.args[1] for call in proofs.call_args_list]

    def test_no_source_change_has_no_ci_or_owner_review(self):
        (self.repo / "unrelated").write_text("unrelated")
        current = self.commit("unrelated")
        result, proofs = self.promote(current)
        self.assertEqual(result, "UP_TO_DATE " + self.initial)
        self.assertEqual(proofs, [])
        self.assertIsNone(manager.read_marker(self.root))

    def test_only_real_runner_changes_adopted_and_rollback_reuses_manager(self):
        self.runner.write_bytes(self.runner.read_bytes() + b"\n# change A\n")
        change_a = self.commit("change runner A")
        (self.repo / "unrelated").write_text("unrelated")
        tip = self.commit("unrelated")
        result, proofs = self.promote(tip)
        self.assertEqual((result, proofs), ("ACTIVATED " + change_a, [change_a]))
        self.assertEqual(manager.read_marker(self.root)["sha"], change_a)
        self.assertEqual(publisher.runner_entrypoint(self.root, change_a).read_bytes(), self.runner.read_bytes())
        self.runner.write_bytes(self.runner.read_bytes() + b"\n# change B\n")
        change_b = self.commit("change runner B")
        result, proofs = self.promote(change_b)
        self.assertEqual((result, proofs), ("ACTIVATED " + change_b, [change_b]))
        self.assertEqual(manager.rollback(self.root, self.fallback,
                                          check_entrypoint=publisher.runner_entrypoint), "ROLLED_BACK " + change_a)
        self.assertTrue(manager.updates_held(self.root))
        self.assertEqual(manager.read_marker(self.root)["sha"], change_a)
        # Already verified candidate remains on disk; no cleanup/replay.
        self.assertTrue(publisher.runner_entrypoint(self.root, change_b).exists())

    def test_rollback_can_recover_from_corrupted_active_scope(self):
        self.runner.write_bytes(self.runner.read_bytes() + b"\n# change A\n")
        a = self.commit("A")
        self.promote(a)
        self.runner.write_bytes(self.runner.read_bytes() + b"\n# change B\n")
        b = self.commit("B")
        self.promote(b)
        (self.root / "releases" / b / "extra").write_text("invalid active scope")
        result = publisher.main(["rollback", "--release-root", str(self.root),
                                 "--repo", str(self.repo), "--fallback", str(self.fallback),
                                 "--fallback-sha", self.initial,
                                 "--fallback-sha256", hashlib.sha256(self.fallback.read_bytes()).hexdigest(),
                                 "--state-dir", str(self.state), "--runner-python", sys.executable])
        self.assertEqual(result, 0)
        self.assertEqual(manager.read_marker(self.root)["sha"], a)

    def publisher_args(self, mode):
        return [mode, "--release-root", str(self.root),
                "--repo", str(self.repo), "--fallback", str(self.fallback),
                "--fallback-sha", self.initial,
                "--fallback-sha256", hashlib.sha256(self.fallback.read_bytes()).hexdigest(),
                "--state-dir", str(self.state), "--runner-python", sys.executable]

    def test_check_fixed_failure_codes_are_durable_without_raw_output(self):
        cases = (
            (manager.ReleaseError("required independent review not declared"), 7),
            (manager.ReleaseError("formal source review unavailable"), 8),
            (manager.ReleaseError("required main-push workflow has not succeeded"), 11),
            (manager.ReleaseError("required local Git or GitHub operation failed"), 15),
            (manager.ReleaseError("private unexpected output"), 3),
            (RuntimeError("private unexpected output"), 3),
        )
        for error, expected in cases:
            with self.subTest(expected=expected), mock.patch.object(
                publisher, "observe_local_owner_account",
                return_value=mock.Mock(status="OWNER_ACCOUNT_OBSERVED")
            ), mock.patch.object(publisher.shutil, "which", return_value="/unused/gh"), mock.patch.object(
                publisher.review, "_github_source_readers", return_value=(None, None)
            ), mock.patch.object(publisher, "promote", side_effect=error) as promote, redirect_stderr(StringIO()) as stderr:
                code = publisher.main(self.publisher_args("check"))
                self.assertEqual(code, expected)
                self.assertEqual(stderr.getvalue(), "AutoRunner source adoption held; existing runner retained.\n")
                promote.assert_called_once()
                self.assertIsNone(manager.read_marker(self.root))
        job = {"id": "source-check", "enabled": True, "schedule": {"type": "once"}}
        self.assertEqual(runner.dispatch([job], self.state, run=lambda _: 14), 1)
        saved = json.loads((self.state / "state.json").read_text())
        activity = json.loads((self.state / "activity.jsonl").read_text())
        self.assertEqual((saved["source-check"]["status"], saved["source-check"]["exit_code"]), ("FAILED", 14))
        self.assertEqual(activity["exit_code"], 14)

    def test_non_check_failure_preserves_legacy_exit_three(self):
        with mock.patch.object(manager, "status", side_effect=manager.ReleaseError(
            "unexpected Owner"
        )), redirect_stderr(StringIO()) as stderr:
            self.assertEqual(publisher.main(self.publisher_args("status")), 3)
        self.assertEqual(stderr.getvalue(), "AutoRunner source adoption held; existing runner retained.\n")

    def reviewed_fixture(self, mismatch=False, drift=False, subject="formal squash"):
        main = self.git("branch", "--show-current")
        self.git("checkout", "-b", "reviewed")
        self.runner.write_bytes(self.runner.read_bytes() + b"\n# reviewed\n")
        head = self.commit("reviewed change")
        self.git("checkout", main)
        parent = self.initial
        if drift:
            self.runner.write_bytes(b"# unrelated base change\n" + self.runner.read_bytes())
            parent = self.commit("base drift")
        self.git("merge", "--squash", "reviewed")
        if mismatch:
            self.runner.write_bytes(self.runner.read_bytes() + b"\n# unreviewed\n")
        merged = self.commit(subject)
        self.git("update-ref", "refs/pull/7/head", head)
        self.git("remote", "add", "origin", str(self.repo))
        tree = self.git("rev-parse", merged + "^{tree}")
        pr = {"number": 7, "html_url": publisher.WEB + "/pull/7",
              "state": "closed", "merged": True, "merged_at": "2027-01-01T04:54:44Z",
              "merge_commit_sha": merged, "head": {"sha": head},
              "base": {"ref": "main", "repo": {"full_name": publisher.REPO, "id": 1385584542}},
              "body": "- Owning-Issue: #1416\n- Formal review required: yes\n- Different reviewer required: yes"}
        def read(url):
            if "/pulls?" in url:
                return [pr]
            if "/git/commits/" in url:
                return {"sha": merged, "tree": {"sha": tree}, "parents": [{"sha": parent}]}
            raise AssertionError("no further GitHub read is needed: " + url)
        return merged, pr, read

    def test_actual_git_squash_delta_and_tree_are_bound_to_formal_proof(self):
        merged, pr, read = self.reviewed_fixture()
        with mock.patch.object(publisher.review, "_github_review_packet_with_reader",
                               return_value=((pr, [], [], set()), read, None)), mock.patch.object(
            publisher.review, "evaluate", return_value=publisher.review.ReadinessResult(True, "ready", 4)
        ), mock.patch.object(publisher.scope, "_native_review_blockers", return_value=(False, False)), mock.patch.object(
            manager, "github_gate"
        ) as ci:
            result = publisher.reviewed_merge(self.repo, merged, Path("/gh"), (read, None))
        self.assertEqual(result, {"sha": merged, "pr": 7, "review": 4})
        ci.assert_called_once_with(Path("/gh"), merged)

    def test_missing_or_irrelevant_index_uses_only_one_exact_pr_hint(self):
        merged, pr, original = self.reviewed_fixture(subject="formal squash (#7)")
        unrelated = {**pr, "number": 8, "merge_commit_sha": "b" * 40}
        foreign = {**pr, "number": 9, "base": {"ref": "main", "repo": {
            "full_name": "other/repo", "id": 10}}}
        for rows in ([], [unrelated], [unrelated, foreign], [unrelated, pr]):
            with self.subTest(rows=rows):
                read = mock.Mock(side_effect=lambda url: rows if "/pulls?" in url else original(url))
                with mock.patch.object(publisher.review, "_github_review_packet_with_reader",
                        return_value=((pr, [], [], set()), read, None)) as packet, mock.patch.object(
                    publisher.review, "evaluate", return_value=publisher.review.ReadinessResult(True, "ready", 4)
                ), mock.patch.object(publisher.scope, "_native_review_blockers", return_value=(False, False)):
                    result = publisher.reviewed_merge(self.repo, merged, Path("/gh"), (read, None),
                                                      ci_gate=lambda *a: None)
                self.assertEqual(result["pr"], 7)
                packet.assert_called_once_with(publisher.REPO, 7, readers=(read, None))
                self.assertEqual(sum("/pulls?" in call.args[0] for call in read.call_args_list), 1)

    def test_a_squash_hint_does_not_authorize_a_wrong_native_pr(self):
        merged, pr, original = self.reviewed_fixture(subject="formal squash (#7)")
        for invalid in ({**pr, "merge_commit_sha": "b" * 40},
                        {**pr, "number": 8},
                        {**pr, "merged": False},
                        {**pr, "base": {"ref": "main", "repo": {"full_name": publisher.REPO, "id": 10}}}):
            with self.subTest(invalid=invalid):
                def read(url):
                    return [] if "/pulls?" in url else original(url)
                with mock.patch.object(publisher.review, "_github_review_packet_with_reader",
                                       return_value=((invalid, [], [], set()), read, None)), mock.patch.object(
                    publisher.review, "evaluate"
                ) as evaluate, mock.patch.object(manager, "github_gate") as ci:
                    with self.assertRaisesRegex(manager.ReleaseError, "native merged PR mismatch"):
                        publisher.reviewed_merge(self.repo, merged, Path("/gh"), (read, None))
                evaluate.assert_not_called()
                ci.assert_not_called()

    def test_ambiguous_index_or_absent_hint_is_not_authority(self):
        merged, pr, _ = self.reviewed_fixture()
        for rows, error in (([], "source PR identity unavailable"),
                            ([pr, {**pr, "number": 8}], "ambiguous source PR discovery")):
            with self.subTest(rows=rows), mock.patch.object(
                publisher.review, "_github_review_packet_with_reader"
            ) as packet:
                with self.assertRaisesRegex(manager.ReleaseError, error):
                    publisher.reviewed_merge(self.repo, merged, Path("/gh"), (lambda _: rows, None))
                packet.assert_not_called()

    def test_exact_reviewed_object_ignores_stale_fetch_head(self):
        merged, pr, read = self.reviewed_fixture()
        self.git("fetch", "--no-tags", "origin", self.initial)
        self.assertEqual(self.git("rev-parse", "FETCH_HEAD"), self.initial)
        with mock.patch.object(publisher.review, "_github_review_packet_with_reader",
                               return_value=((pr, [], [], set()), read, None)), mock.patch.object(
            publisher.review, "evaluate", return_value=publisher.review.ReadinessResult(True, "ready", 4)
        ), mock.patch.object(publisher.scope, "_native_review_blockers", return_value=(False, False)), mock.patch.object(
            publisher, "git", wraps=publisher.git
        ) as git:
            result = publisher.reviewed_merge(self.repo, merged, Path("/gh"), (read, None), ci_gate=lambda *a: None)
        self.assertEqual(result["pr"], 7)
        self.assertFalse(any(call.args[1] == "fetch" for call in git.call_args_list))
        self.assertEqual(self.git("rev-parse", "FETCH_HEAD"), self.initial)

    def test_missing_reviewed_object_fetches_exact_sha_once(self):
        merged, pr, read = self.reviewed_fixture()
        consumer = self.repo.parent / "consumer"
        subprocess.run(["git", "clone", "--quiet", "--no-local", "--single-branch", "--no-tags",
                        str(self.repo), str(consumer)], check=True, capture_output=True)
        head = pr["head"]["sha"]
        with self.assertRaises(manager.ReleaseError):
            publisher.git(consumer, "cat-file", "-t", head)
        with mock.patch.object(publisher.review, "_github_review_packet_with_reader",
                               return_value=((pr, [], [], set()), read, None)), mock.patch.object(
            publisher.review, "evaluate", return_value=publisher.review.ReadinessResult(True, "ready", 4)
        ), mock.patch.object(publisher.scope, "_native_review_blockers", return_value=(False, False)), mock.patch.object(
            publisher, "git", wraps=publisher.git
        ) as git:
            result = publisher.reviewed_merge(consumer, merged, Path("/gh"), (read, None), ci_gate=lambda *a: None)
        self.assertEqual(result["pr"], 7)
        fetch = [call.args[1:] for call in git.call_args_list if call.args[1] == "fetch"]
        self.assertEqual(fetch, [("fetch", "--no-tags", "origin", head)])
        self.assertEqual(publisher.git(consumer, "cat-file", "-t", head), "commit")

    def test_noncommit_object_is_not_reviewed_head(self):
        head = self.git("rev-parse", "HEAD:" + publisher.RUNNER)
        with mock.patch.object(publisher, "git", wraps=publisher.git) as git:
            with self.assertRaisesRegex(manager.ReleaseError, "reviewed head changed"):
                publisher._ensure_reviewed_commit(self.repo, head)
        self.assertFalse(any(call.args[1] == "fetch" for call in git.call_args_list))

    def test_reviewed_merge_tree_accepts_unrelated_base_drift(self):
        merged, pr, read = self.reviewed_fixture(drift=True)
        parent = self.git("rev-parse", merged + "^1")
        head = pr["head"]["sha"]
        base = self.git("merge-base", parent, head)
        self.assertNotEqual(publisher.git_bytes(self.repo, "diff", "--binary", "--full-index", base, head),
                            publisher.git_bytes(self.repo, "diff", "--binary", "--full-index", parent, merged))
        with mock.patch.object(publisher.review, "_github_review_packet_with_reader",
                               return_value=((pr, [], [], set()), read, None)), mock.patch.object(
            publisher.review, "evaluate", return_value=publisher.review.ReadinessResult(True, "ready", 4)
        ), mock.patch.object(publisher.scope, "_native_review_blockers", return_value=(False, False)):
            result = publisher.reviewed_merge(self.repo, merged, Path("/gh"), (read, None),
                                              ci_gate=lambda *a: None)
        self.assertEqual(result["pr"], 7)

    def test_fixed_owner_profile_still_binds_the_owning_issue(self):
        merged, pr, read = self.reviewed_fixture()
        pr["base"]["repo"] = {"full_name": "kinoko34077/execution-coordinator", "id": 1389535500}
        pr["html_url"] = "https://github.com/kinoko34077/execution-coordinator/pull/7"
        with mock.patch.object(publisher.review, "_github_review_packet_with_reader",
                               return_value=((pr, [], [], set()), read, None)), mock.patch.object(
            publisher.review, "evaluate", return_value=publisher.review.ReadinessResult(True, "ready", 4)
        ), mock.patch.object(publisher.scope, "_native_review_blockers", return_value=(False, False)):
            with self.assertRaisesRegex(manager.ReleaseError, "unexpected Owner"):
                publisher.reviewed_merge(self.repo, merged, Path("/gh"), (read, None),
                                         repository="kinoko34077/execution-coordinator",
                                         repository_id=1389535500, fixed_owner=162,
                                         ci_gate=lambda *a: None)

    def test_fixed_owner_profile_accepts_every_canonical_owner_declaration(self):
        merged, pr, read = self.reviewed_fixture()
        repository = "kinoko34077/execution-coordinator"
        pr["base"]["repo"] = {"full_name": repository, "id": 1389535500}
        pr["html_url"] = f"https://github.com/{repository}/pull/7"
        for line in (f"- Owning-Issue: https://github.com/{repository}/issues/162",
                     "Owning-Issue: #162", "- Closes #162"):
            pr["body"] = line + "\n- Formal review required: yes\n- Different reviewer required: yes"
            with self.subTest(line=line), mock.patch.object(
                publisher.review, "_github_review_packet_with_reader",
                return_value=((pr, [], [], set()), read, None)), mock.patch.object(
                publisher.review, "evaluate", return_value=publisher.review.ReadinessResult(True, "ready", 4)
            ), mock.patch.object(publisher.scope, "_native_review_blockers", return_value=(False, False)), mock.patch.object(
                publisher, "native_merged_receipt"
            ):
                result = publisher.reviewed_merge(self.repo, merged, Path("/gh"), (read, None),
                                                  repository=repository, repository_id=1389535500,
                                                  fixed_owner=162, ci_gate=lambda *a: None)
                self.assertEqual(result["pr"], 7)

    def test_unreviewed_squash_delta_cannot_reach_ci_or_publish(self):
        merged, pr, read = self.reviewed_fixture(mismatch=True)
        with mock.patch.object(publisher.review, "_github_review_packet_with_reader",
                               return_value=((pr, [], [], set()), read, None)), mock.patch.object(
            publisher.review, "evaluate", return_value=publisher.review.ReadinessResult(True, "ready", 4)
        ), mock.patch.object(publisher.scope, "_native_review_blockers", return_value=(False, False)), mock.patch.object(
            manager, "github_gate"
        ) as ci:
            with self.assertRaisesRegex(manager.ReleaseError, "real first-parent merge tree mismatch"):
                publisher.reviewed_merge(self.repo, merged, Path("/gh"), (read, None))
        ci.assert_not_called()

    def test_symlink_source_is_not_materialized_as_runner_program(self):
        self.runner.unlink()
        # "pass" as a symlink target is also a no-op Python program if the
        # target string is copied into a regular file by mistake.
        (self.runner.parent / "pass").write_bytes(self.fallback.read_bytes())
        try:
            self.runner.symlink_to("pass")
        except OSError:
            self.skipTest("symlink support unavailable")
        changed = self.commit("runner symlink")
        with self.assertRaises(manager.ReleaseError):
            self.promote(changed)
        self.assertIsNone(manager.read_marker(self.root))

    def test_candidate_scope_cannot_include_mcp_or_other_file(self):
        self.runner.write_bytes(self.runner.read_bytes() + b"\n# change\n")
        change = self.commit("change")
        self.promote(change)
        (self.root / "releases" / change / "tools" / "devflow_mcp.py").write_text("not runner scope")
        with self.assertRaises(manager.ReleaseError):
            publisher.runner_entrypoint(self.root, change)


if __name__ == "__main__":
    unittest.main()
