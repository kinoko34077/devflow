"""Source-scope identity observations, not a trusted verification receipt."""
from datetime import datetime, timezone
import unittest
from unittest.mock import Mock

from tools.ci_github_evidence import read_scoped_tree_identity
from tools.ci_verification_plan import Observation, Requirement, assess_verification
from tools.devflow_mcp_core import GitHubReader, DevflowMCPError

REPO = "kinoko34077/demo"
OLD, NEW = "a"*40, "b"*40
TREE_OLD, TREE_NEW, SUBTREE = "1"*40, "2"*40, "3"*40
CODE, OTHER_OLD, OTHER_NEW = "4"*40, "5"*40, "6"*40


def entry(path, sha, mode="100644", kind="blob"):
    return {"path": path, "mode": mode, "type": kind, "sha": sha}


class ScopedTreeTests(unittest.TestCase):
    def setUp(self):
        self.reader = Mock()
        self.trees = {
            TREE_OLD: [entry("code", SUBTREE, "040000", "tree"), entry("README.md", OTHER_OLD)],
            TREE_NEW: [entry("code", SUBTREE, "040000", "tree"), entry("README.md", OTHER_NEW)],
            SUBTREE: [entry("main.py", CODE)],
        }
        self.reader.get_git_commit.side_effect = lambda repo, sha: {
            "sha": sha, "tree": {"sha": TREE_OLD if sha == OLD else TREE_NEW}}
        self.reader.get_git_tree.side_effect = lambda repo, sha: {
            "sha": sha, "truncated": False, "tree": self.trees[sha]}

    def observe(self, sha, *paths):
        return read_scoped_tree_identity(self.reader, REPO, sha, paths)

    def test_unrelated_tree_change_retains_scope_identity_without_recursive_read(self):
        a, b = self.observe(OLD, "code"), self.observe(NEW, "code")
        self.assertNotEqual(a["tree_sha"], b["tree_sha"])
        self.assertEqual(a["scope_sha256"], b["scope_sha256"])
        self.assertFalse(a["can_skip_verification"])
        self.assertEqual(self.reader.get_git_tree.call_count, 2)
        self.assertNotIn(SUBTREE, [call.args[1] for call in self.reader.get_git_tree.call_args_list])
        # Existing comparator consumes a closed source scope as just one
        # identity dimension, not a replacement for trusted execution inputs.
        now = datetime.now(timezone.utc)
        old = Requirement(REPO, "code", {"scope": a["scope_sha256"], "recipe": "same"})
        new = Requirement(REPO, "code", {"scope": b["scope_sha256"], "recipe": "same"})
        receipt = Observation(old, "success", "fixture", None)
        self.assertEqual(assess_verification(new, [receipt], now=now).action, "REUSE_CANDIDATE")
        changed_recipe = Requirement(REPO, "code", {"scope": b["scope_sha256"], "recipe": "different"})
        self.assertEqual(assess_verification(changed_recipe, [receipt], now=now).action, "RUN")

    def test_relevant_blob_or_mode_or_type_change_changes_identity(self):
        a = self.observe(OLD, "code/main.py")
        self.trees[SUBTREE][0] = entry("main.py", CODE, "100755")
        b = self.observe(NEW, "code/main.py")
        self.assertNotEqual(a["scope_sha256"], b["scope_sha256"])
        self.trees[SUBTREE][0] = entry("main.py", OTHER_NEW)
        c = self.observe(NEW, "code/main.py")
        self.assertNotEqual(a["scope_sha256"], c["scope_sha256"])
        self.trees[SUBTREE][0] = entry("main.py", CODE, "120000")
        self.assertNotEqual(a["scope_sha256"], self.observe(NEW, "code/main.py")["scope_sha256"])

    def test_missing_distinct_from_present_and_non_tree_ancestor(self):
        a = self.observe(OLD, "code/new.py")
        self.assertEqual(a["entries"], [{"path": "code/new.py", "present": False}])
        self.trees[SUBTREE].append(entry("new.py", CODE))
        b = self.observe(NEW, "code/new.py")
        self.assertNotEqual(a["scope_sha256"], b["scope_sha256"])
        self.trees[TREE_NEW][0] = entry("code", CODE)
        c = self.observe(NEW, "code/new.py")
        self.assertEqual(c["entries"][0]["blocked_by"], "code")
        self.assertNotEqual(a["scope_sha256"], c["scope_sha256"])

    def test_whole_tree_and_redundant_paths(self):
        a = self.observe(OLD, "code")
        self.assertEqual(a["scope_sha256"], self.observe(OLD, "code/main.py", "code", "code")["scope_sha256"])
        self.assertNotEqual(self.observe(OLD, ".")["scope_sha256"], self.observe(NEW, ".")["scope_sha256"])
        self.assertEqual(self.observe(OLD, ".", "README.md")["scope_sha256"], self.observe(OLD, ".")["scope_sha256"])

    def test_unknown_is_not_absence(self):
        for path in ("", "code/../README.md", "/code", "code//main.py", "C:/file"):
            with self.subTest(path=path):
                self.assertEqual(self.observe(OLD, path)["status"], "UNKNOWN")
        self.reader.get_git_tree.side_effect = lambda repo, sha: {
            "sha": sha, "truncated": True, "tree": []}
        self.assertIsNone(self.observe(OLD, "missing")["scope_sha256"])
        self.reader.get_git_tree.side_effect = lambda repo, sha: {
            "sha": sha, "truncated": False, "tree": [entry("x", CODE), entry("x", CODE)]}
        self.assertEqual(self.observe(OLD, "missing")["status"], "UNKNOWN")
        self.reader.get_git_tree.side_effect = lambda repo, sha: {
            "sha": sha, "truncated": False, "tree": [entry("x", CODE, "unknown", None)]}
        self.assertEqual(self.observe(OLD, "missing")["status"], "UNKNOWN")
        self.reader.get_git_tree.side_effect = lambda repo, sha: {
            "sha": sha, "truncated": False, "tree": [entry("x" + chr(0), CODE)]}
        self.assertEqual(self.observe(OLD, "missing")["status"], "UNKNOWN")
        self.reader.get_git_tree.side_effect = DevflowMCPError("not available")
        self.assertEqual(self.observe(OLD, "code")["status"], "UNKNOWN")

    def test_native_reader_uses_nonrecursive_exact_endpoint(self):
        def get(url, headers):
            self.assertEqual(url, "https://api.github.com/repos/" + REPO + "/git/trees/" + TREE_OLD)
            return {"sha": TREE_OLD, "truncated": False, "tree": []}
        reader = GitHubReader(transport=get)
        self.assertEqual(reader.get_git_tree(REPO, TREE_OLD)["sha"], TREE_OLD)
        with self.assertRaises(DevflowMCPError):
            reader.get_git_tree(REPO, "main")


if __name__ == "__main__":
    unittest.main()
