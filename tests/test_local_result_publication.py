import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from tools import local_result_publication as publication
from tools.control_semantic_postmerge_event import validate_pr_owner_metadata_event

SIGNED = "Signed: Claude Code headless claude-main run-1"
# Assembled so this file does not itself match the patterns.
TOKEN = "gh" + "p_" + "a" * 36


class LocalResultPublicationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Claude")
        self.git("config", "user.email", "noreply@anthropic.com")
        self.git("config", "commit.gpgsign", "false")
        self.commit({"tools/a.py": "x = 1\n"}, "base")
        self.base = self.git("rev-parse", "HEAD")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, files, subject="change", signature=SIGNED):
        for name, text in files.items():
            path = self.root / name
            if text is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", subject + "\n\n" + signature)

    def check(self):
        return publication.check(str(self.root), self.base, "HEAD")

    def test_signed_in_scope_text_change_passes(self):
        self.commit({"tools/a.py": "x = 2\n", "tests/t.py": "y = 1\n"})
        result = self.check()
        self.assertEqual((result["verdict"], result["reasons"]), ("PASS", []))
        self.assertEqual(result["files"], ["tests/t.py", "tools/a.py"])

    def test_size_limit_counts_only_what_becomes_public(self):
        self.commit({"tools/big.py": "x = 1\n" * 100_000}, "big base")
        self.base = self.git("rev-parse", "HEAD")
        for value in ("2", "3"):
            self.commit({"tools/big.py": "x = 1\n" * 100_000 + "y = " + value + "\n"})
        self.assertEqual(self.check()["reasons"], [])
        self.commit({"tools/new.py": "z = 1\n" * 100_000})
        self.assertEqual(self.check()["reasons"], ["TOO_LARGE"])

    def test_git_remote_address_is_not_an_email(self):
        self.commit({"docs/b.md": "git" + "@" + "github.com:owner/repo.git\n"})
        self.assertEqual(self.check()["reasons"], [])

    def test_each_rule_blocks(self):
        cases = {
            "TOKEN": {"tools/b.py": TOKEN + "\n"},
            "HOME_PATH": {"docs/b.md": "/ho" + "me/someone/notes\n"},
            "EMAIL": {"docs/b.md": "someone" + "@" + "mail.test\n"},
            "PATH_OUTSIDE_SCOPE": {".github/workflows/x.yml": "on: push\n"},
            "NOT_TEXT": {"tools/b.bin": "a\0b"},
        }
        for reason, files in cases.items():
            with self.subTest(reason):
                self.git("reset", "-q", "--hard", self.base)
                self.commit(files)
                self.assertIn(reason, self.check()["reasons"])

    def test_deletion_publishes_nothing_new_and_stays_in_scope(self):
        self.commit({"tools/a.py": None})
        result = self.check()
        self.assertEqual((result["verdict"], result["files"]), ("PASS", ["tools/a.py"]))
        self.commit({"AGENTS.md": "x\n"})
        self.base = self.git("rev-parse", "HEAD")
        self.commit({"AGENTS.md": None})
        self.assertEqual(self.check()["reasons"], ["PATH_OUTSIDE_SCOPE"])

    def test_google_credentials_are_tokens(self):
        # Built here so that this file holds nothing a scanner would flag.
        for value in ("AI" + "za" + "x" * 35, "ya" + "29." + "x" * 20):
            self.assertTrue(publication._PRIVATE["TOKEN"].search(value))

    def test_diff_attribute_cannot_hide_added_text(self):
        self.commit({"tools/.gitattributes": "*.py -diff\n", "tools/a.py": TOKEN + "\n"})
        self.assertIn("TOKEN", self.check()["reasons"])

    def test_carriage_return_cannot_hide_added_text(self):
        self.commit({"tools/a.py": "x = 2\r" + TOKEN + "\n"})
        self.assertIn("TOKEN", self.check()["reasons"])

    def test_shallow_boundary_cannot_hide_an_ancestor(self):
        self.commit({"tools/a.py": TOKEN + "\n"})
        self.commit({"tools/a.py": "x = 2\n"})
        (self.root / ".git" / "shallow").write_text(self.git("rev-parse", "HEAD") + "\n")
        self.assertIn("TOKEN", self.check()["reasons"])

    def test_content_removed_by_a_later_commit_still_blocks(self):
        self.commit({"tools/a.py": TOKEN + "\n"})
        self.commit({"tools/a.py": "x = 2\n"})
        self.assertIn("TOKEN", self.check()["reasons"])

    def test_unsigned_commit_and_empty_range_block(self):
        self.assertIn("NO_COMMITS", self.check()["reasons"])
        self.commit({"tools/a.py": "x = 2\n"}, signature="")
        self.assertIn("UNSIGNED_COMMIT", self.check()["reasons"])

    def test_publish_pushes_only_the_checked_commit_and_opens_a_reviewable_pr(self):
        self.commit({"tools/a.py": "x = 2\n"}, "Fix a")
        head, calls = self.git("rev-parse", "HEAD"), []

        self.git("config", "url./elsewhere/.insteadOf", "https://github.com/")

        def run(argv, cwd):
            if argv[0] == "git":
                local = subprocess.run(["git", "config", "--local", "--list"], cwd=cwd,
                                       check=True, capture_output=True, text=True).stdout
                self.assertNotIn("insteadof", local.lower())
                subprocess.run(["git", "cat-file", "-e", head + "^{commit}"],
                               cwd=cwd, check=True)
            if argv[-1] == ".sha":
                return self.base.encode()
            if "state=all" in argv[-1] or "matching-refs" in argv[-1]:
                return b"[]"
            calls.append(argv)
            return json.dumps({"number": 7}).encode()

        result = publication.publish(str(self.root), "HEAD", "o/r", 541, head, run=run)
        self.assertEqual((result["verdict"], result["pull_request"]), ("PUBLISHED", 7))
        self.assertEqual(calls[0][-2:], ["https://github.com/o/r.git",
                                         head + ":refs/heads/claude/direct-" + head[:12]])
        self.assertIn("--no-follow-tags", calls[0])
        # A draft would start no review; the body must pass the required gate.
        self.assertFalse([arg for arg in calls[1] if arg.startswith("draft=")])
        event = {"repository": {"full_name": "o/r"},
                 "pull_request": {"number": 7, "base": {"ref": "main"},
                                  "body": calls[1][-1].partition("body=")[2]}}
        self.assertEqual(
            validate_pr_owner_metadata_event(event, "o/r")["status"], "VALID")
        self.assertIn("title=Fix a", calls[1])
        self.assertIn(SIGNED, calls[1][-1])
        # Another repository gets no review request.
        self.assertEqual((len(calls), result["review_request"]), (2, "NOT_ATTEMPTED"))

    def test_review_request_follows_the_accepted_route_and_never_fails_publish(self):
        calls = []

        def posted(argv, cwd):
            calls.append(argv)
            return json.dumps({"id": 9}).encode()

        ask = lambda run: publication._request_review(
            ".", "kinoko34077/devflow", 541, 7, "a" * 40, SIGNED, run)
        self.assertEqual(ask(posted), 9)
        self.assertIn("repos/kinoko34077/devflow/issues/7/comments", calls[0])
        self.assertTrue(calls[0][-1].startswith("body=@Dot(ChatGPT)宛のレビュー依頼です。#541"))
        self.assertIn("a" * 40, calls[0][-1])
        for error in (RuntimeError(), OSError(), subprocess.TimeoutExpired("gh", 1)):
            def failed(argv, cwd, error=error):
                raise error
            self.assertEqual(ask(failed), "UNKNOWN")

    def test_review_request_names_other_open_loop_prs_on_the_same_files(self):
        pulls = [{"number": n, "head": {"ref": ref}} for n, ref in (
            (7, "claude/direct-new"), (5, "claude/direct-old"),
            (6, "claude/direct-other"), (4, "dot/manual"))]
        posted = []

        def run(argv, cwd, broken=False):
            if "state=open" in argv[2]:
                if broken:
                    raise RuntimeError()
                return json.dumps(pulls).encode()
            if "/files?" in argv[2]:
                self.assertNotIn("/pulls/4/", argv[2])
                name = "tools/a.py" if "/pulls/5/" in argv[2] else "tools/z.py"
                return json.dumps([{"filename": name}]).encode()
            posted.append(argv[-1])
            return json.dumps({"id": 9}).encode()

        ask = lambda run: publication._request_review(
            ".", "kinoko34077/devflow", 541, 7, "a" * 40, SIGNED, run, ["tools/a.py"])
        self.assertEqual(ask(run), 9)
        self.assertIn("PR: #5。", posted[-1])
        self.assertTrue(posted[-1].endswith(SIGNED))
        # An unreadable list never holds back the request.
        self.assertEqual(ask(lambda argv, cwd: run(argv, cwd, broken=True)), 9)
        self.assertNotIn("未統合", posted[-1])

    def test_unreviewed_head_is_not_pushed(self):
        self.commit({"tools/a.py": "x = 2\n"})

        def run(argv, cwd):
            self.fail("must not run")

        unread = publication.publish(str(self.root), "HEAD", "o/r", 541, self.base, run=run)
        self.assertEqual(unread["reasons"], ["NOT_REVIEWED_HEAD"])

    def test_head_behind_a_moved_main_is_published_after_checking_all_it_adds(self):
        with tempfile.TemporaryDirectory() as remote:
            subprocess.run(["git", "clone", "-q", str(self.root), remote], check=True,
                           capture_output=True)
            subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=noreply@anthropic.com",
                            "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty",
                            "-m", "merged elsewhere"], cwd=remote, check=True)
            main = subprocess.run(["git", "rev-parse", "HEAD"], cwd=remote, check=True,
                                  capture_output=True, text=True).stdout.strip()
            pushed = []

            def run(argv, cwd):
                if "state=all" in argv[-1] or "matching-refs" in argv[-1]:
                    return b"[]"
                if argv[-1] == ".sha":
                    return main.encode()
                if argv[1] == "fetch":
                    # The destination's main, which the checkout has never seen.
                    return publication._run([*argv[:-2], remote, argv[-1]], cwd)
                if argv[0] == "git":
                    pushed.append(argv)
                    return b""
                return json.dumps({"number": 8}).encode()

            self.commit({"tools/a.py": "x = 2\n"})
            result = publication.publish(str(self.root), "HEAD", "o/r", 541,
                                         self.git("rev-parse", "HEAD"), run=run)
            self.assertEqual((result["verdict"], result["base"]), ("PUBLISHED", main))
            self.assertEqual(len(pushed), 1)
            self.git("reset", "-q", "--hard", self.base)
            self.commit({"tools/a.py": TOKEN + "\n"})
            self.commit({"tools/a.py": "x = 3\n"})
            result = publication.publish(str(self.root), "HEAD", "o/r", 541,
                                         self.git("rev-parse", "HEAD"), run=run)
            self.assertEqual(result["reasons"], ["TOKEN"])
            self.assertEqual(len(pushed), 1)

    def test_head_that_conflicts_with_main_is_not_pushed(self):
        self.git("checkout", "-q", "-b", "work")
        self.commit({"tools/a.py": "x = 2\n"})
        head = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "main")
        self.commit({"tools/a.py": "x = 3\n"})
        main = self.git("rev-parse", "HEAD")

        def run(argv, cwd):
            if "state=all" in argv[-1] or "matching-refs" in argv[-1]:
                return b"[]"
            if argv[-1] != ".sha":
                self.fail("must not run")
            return main.encode()

        result = publication.publish(str(self.root), head, "o/r", 541, head, run=run)
        self.assertEqual(result["reasons"], ["CONFLICTS_WITH_MAIN"])

    def test_earlier_attempt_is_read_back_and_never_written_over(self):
        self.commit({"tools/a.py": "x = 2\n"})
        head = self.git("rev-parse", "HEAD")
        exact = {"number": 9, "base": {"ref": "main"},
                 "head": {"sha": head, "repo": {"full_name": "o/r"}}}
        other = {**exact, "head": {"sha": self.base, "repo": {"full_name": "o/r"}}}
        name = "refs/heads/claude/direct-" + head[:12]
        ref = [{"ref": name, "object": {"sha": head}}]
        moved = [{"ref": name, "object": {"sha": self.base}}]
        for pulls, refs, expected in (([exact], ref, "PUBLISHED"), ([other], ref, "BLOCK"),
                                      ([exact, exact], ref, "BLOCK"), ([], ref, "BLOCK"),
                                      ([exact], moved, "BLOCK"), ([exact], [], "PUBLISHED")):
            with self.subTest(expected=expected, pulls=len(pulls)):
                def run(argv, cwd):
                    # Reads only: a moved main is irrelevant once the PR exists.
                    if "state=all" in argv[-1]:
                        return json.dumps(pulls).encode()
                    if "matching-refs" in argv[-1]:
                        return json.dumps(refs).encode()
                    self.fail("must not write")

                result = publication.publish(str(self.root), head, "o/r", 541, head, run=run)
                self.assertEqual(result["verdict"], expected)

    def test_blocked_result_is_not_pushed(self):
        self.commit({"tools/a.py": TOKEN + "\n"})
        def run(argv, cwd):
            if "state=all" in argv[-1] or "matching-refs" in argv[-1]:
                return b"[]"
            if argv[-1] != ".sha":
                self.fail("must not run")
            return self.base.encode()

        result = publication.publish(str(self.root), "HEAD", "o/r", 541,
                                     self.git("rev-parse", "HEAD"), run=run)
        self.assertEqual(result["reasons"], ["TOKEN"])


if __name__ == "__main__":
    unittest.main()
