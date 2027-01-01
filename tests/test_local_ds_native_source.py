import subprocess
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from tools import local_ds_native_source as ds
from tools import devflow_mcp_release_manager as release


class NativeSource(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        self.current = root / "current"
        self.current.mkdir()
        self.stage = root / "stage"
        self.stage.mkdir()
        self.git("init", "-q")
        self.git("config", "user.email", "fixture@example.invalid")
        self.git("config", "user.name", "fixture")
        for name in ds.NATIVE_PATHS:
            for base in (self.repo, self.current):
                target = base / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(name)
        self.first = self.commit("baseline")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], text=True).strip()

    def commit(self, message):
        self.git("add", ".")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def prepare(self, latest):
        with patch.object(release, "trusted_main", return_value=latest), patch.object(
            ds, "reviewed_merge", side_effect=lambda repo, sha, gh, readers: {"sha": sha}
        ) as proof:
            result = ds.prepare(repo=self.repo, baseline=self.first, current=self.current,
                                destination=self.stage, gh=Path("/gh"), readers=(None, None))
        return result, [c.args[1] for c in proof.call_args_list]

    def test_no_change_no_formal_queries(self):
        (self.repo / "unrelated").write_text("other")
        latest = self.commit("unrelated")
        result, calls = self.prepare(latest)
        self.assertEqual(result, {"status": "UP_TO_DATE", "sha": self.first})
        self.assertEqual(calls, [])
        self.assertFalse(list(self.stage.iterdir()))

    def test_exact_native_changes_only(self):
        selected = self.repo / ds.NATIVE_PATHS[1]
        selected.write_text("new")
        a = self.commit("change A")
        (self.repo / "unrelated").write_text("other")
        self.commit("other")
        (self.repo / ds.NATIVE_PATHS[2]).write_text("newer")
        b = self.commit("change B")
        result, calls = self.prepare(b)
        self.assertEqual(calls, [a,b])
        self.assertEqual(result["sha"], b)
        self.assertEqual(result["status"], "PREPARED")
        self.assertEqual({p.relative_to(self.stage).as_posix() for p in self.stage.rglob("*") if p.is_file()},
                         set(ds.NATIVE_PATHS))
        self.assertEqual(len(ds.NATIVE_PATHS), 17)
        self.assertEqual(result["tree_sha256"], release.release_tree_digest(self.stage))

    def test_invalid_source_retained_not_prepared(self):
        src = self.repo / ds.NATIVE_PATHS[1]
        src.unlink()
        src.symlink_to("pass")
        b = self.commit("symlink")
        with self.assertRaises(release.ReleaseError):
            self.prepare(b)

    def test_untrusted_profile_cannot_reach_ci(self):
        with patch.object(release, "gh_json") as read:
            with self.assertRaises(release.ReleaseError):
                release.github_gate(Path("/gh"), self.first, repository=ds.REPO,
                                    workflow_name="verify.yml", required_checks=frozenset())
            read.assert_not_called()
        with self.assertRaises(release.ReleaseError):
            ds.formal.reviewed_merge(self.repo, self.first, Path("/gh"), (None, None),
                                     repository=ds.REPO, repository_id=1389535500, fixed_owner=999)

    def test_native_baseline_mismatch_no_preparation(self):
        (self.current / ds.NATIVE_PATHS[1]).write_text("not accepted")
        with self.assertRaises(release.ReleaseError):
            self.prepare(self.first)
        self.assertFalse(list(self.stage.iterdir()))

    def test_native_profile_fixed(self):
        with patch.object(ds.formal, "reviewed_merge", return_value={}) as proof:
            ds.reviewed_merge(self.repo, self.first, Path("/gh"), (None,None))
        self.assertEqual(proof.call_args.kwargs, {
            "repository": ds.REPO, "repository_id": 1389535500, "fixed_owner": 162, "ci_gate": ds.ec_ci})
        with patch.object(release, "github_gate") as gate:
            ds.ec_ci(Path("/gh"), self.first)
        gate.assert_called_once_with(Path("/gh"), self.first, repository=ds.REPO,
                                     workflow_name="verify.yml", required_checks=frozenset({"verify"}))


if __name__ == "__main__":
    unittest.main()

