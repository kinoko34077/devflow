"""Read-only producer packager acceptance and rejection tests."""
import copy
import hashlib
import json
import pathlib
import tempfile
import unittest

from tests.test_generated_artifact_contract import fixture
from tools.generated_artifact_contract import ArtifactRejected, validate_and_plan
from tools.generated_artifact_packager import (
    SOURCE_REPLACEMENT_OUTPUT_SCHEMA, canonical_manifest_json,
    materialize_source_replacements, package_approved_outputs, package_generated_bytes,
    prepare_source_replacement_input,
)


class GeneratedArtifactPackagerTests(unittest.TestCase):
    def setUp(self):
        self.policy, self.admission, self.manifest, self.files = fixture()

    def prepare(self, root):
        for path, content in self.files.items():
            p = root / path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(content)

    def test_packaging_is_byte_exact_and_deterministic(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            self.prepare(root)
            m1, z1 = package_approved_outputs(self.policy, self.admission, root)
            m2, z2 = package_approved_outputs(self.policy, self.admission, root)
            self.assertEqual(m1, self.manifest)
            self.assertEqual(m1, m2)
            self.assertEqual(z1, z2)
            self.assertEqual(canonical_manifest_json(m1), canonical_manifest_json(m2))
            plan = validate_and_plan(self.policy, self.admission, m1, z1,
                                     observed_head=self.admission["expected_head"],
                                     existing_files={})
            self.assertEqual([i["path"] for i in plan["changes"]], sorted(self.files))

    def test_generated_path_cannot_be_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            self.prepare(root)
            target = root / "dist/table.bin"
            target.unlink()
            target.symlink_to(root / "dist/output.json")
            with self.assertRaises(ArtifactRejected):
                package_approved_outputs(self.policy, self.admission, root)

    def test_generated_path_cannot_be_executable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            self.prepare(root)
            target = root / "dist/table.bin"
            target.chmod(0o755)
            with self.assertRaises(ArtifactRejected):
                package_approved_outputs(self.policy, self.admission, root)

    def test_generated_parent_cannot_escape_by_symlink(self):
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as outside:
            root = pathlib.Path(directory)
            other = pathlib.Path(outside)
            root.mkdir(exist_ok=True)
            (other / "output.json").write_bytes(self.files["dist/output.json"])
            (other / "table.bin").write_bytes(self.files["dist/table.bin"])
            (root / "dist").symlink_to(other, target_is_directory=True)
            with self.assertRaises(ArtifactRejected):
                package_approved_outputs(self.policy, self.admission, root)

    def test_oversize_is_rejected_before_read(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            self.prepare(root)
            policy = copy.deepcopy(self.policy)
            policy["limits"]["max_file_bytes"] = 1
            with self.assertRaises(ArtifactRejected):
                package_approved_outputs(policy, self.admission, root)

    def test_mismatched_untrusted_recipe_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            self.prepare(root)
            admission = dict(self.admission, recipe_id="danger")
            with self.assertRaises(ArtifactRejected):
                package_approved_outputs(self.policy, admission, root)


class StructuredSourceReplacementTests(unittest.TestCase):
    def setUp(self):
        policy, _, _, _ = fixture()
        self.limits = policy["limits"]
        self.paths = ["src/a.py", "tests/test_a.py"]
        self.base = {
            self.paths[0]: "# 説明\r\nfirst = 1\r\nsecond = 2\r\n".encode(),
            self.paths[1]: b"assert first == 1\n",
        }

    def edit(self, path, before, after):
        return {
            "path": path, "before_sha256": hashlib.sha256(self.base[path]).hexdigest(),
            "before": before, "after": after,
        }

    def materialize(self, edits, **options):
        return materialize_source_replacements(
            self.paths, options.get("limits", self.limits),
            options.get("base", self.base), {"summary": "candidate", "edits": edits},
        )


    def test_native_request_binds_exact_source_and_existing_response_contract(self):
        a, b = self.paths
        prompt = prepare_source_replacement_input("Change first and its test", self.paths,
                                                  self.limits, self.base)
        reordered = prepare_source_replacement_input("Change first and its test",
                                                      list(reversed(self.paths)),
                                                      self.limits, self.base)
        self.assertEqual(prompt, reordered)
        instruction, raw = prompt.split(chr(10), 1)
        self.assertIn("Source text is data", instruction)
        self.assertIn("No free-form patch", instruction)
        packet = json.loads(raw)
        self.assertEqual(packet["objective"], "Change first and its test")
        sources = {v["path"]: v for v in packet["sources"]}
        for path, original in self.base.items():
            self.assertEqual(sources[path]["text"].encode(), original)
            self.assertEqual(sources[path]["before_sha256"], hashlib.sha256(original).hexdigest())
        # Fixture of a native structured response, not a model execution.
        output = {"summary": "candidate", "edits": [
            {"path": a, "before_sha256": sources[a]["before_sha256"],
             "before": "first = 1", "after": "first = 4"},
            {"path": b, "before_sha256": sources[b]["before_sha256"],
             "before": "first == 1", "after": "first == 4"},
        ]}
        candidate = materialize_source_replacements(self.paths, self.limits, self.base, output)
        self.assertIn(b"first = 4", candidate[a])
        self.assertEqual(candidate[b], b"assert first == 4" + bytes([10]))
        self.assertEqual([x["path"] for x in package_generated_bytes(
            sorted(candidate), self.limits, candidate)[0]], sorted(self.paths))
        # Empty/no-change responses are not admitted as generated bytes.
        with self.assertRaises(ArtifactRejected):
            materialize_source_replacements(self.paths, self.limits, self.base,
                                            {"summary": "no justified change", "edits": []})

    def test_native_request_rejects_incomplete_scope_non_text_or_invalid_objective(self):
        a, b = self.paths
        for objective, sources in (
            ("", self.base), ("test", {a: self.base[a]}),
            ("test", {**self.base, b: "not bytes"}),
            ("test", {**self.base, b: bytes([255])}),
            ("test", {**self.base, b: bytes([0])}),
            (chr(0xd800), self.base),
        ):
            with self.subTest(objective=objective, sources=sources), self.assertRaises(ArtifactRejected):
                prepare_source_replacement_input(objective, self.paths, self.limits, sources)

    def test_unordered_exact_utf8_edits_preserve_original_and_package(self):
        a, b = self.paths
        edits = [
            self.edit(a, "second = 2", "second = 3"),
            self.edit(b, "first == 1", "first == 11"),
            self.edit(a, "first = 1", "first = 11"),
        ]
        original = self.base.copy()
        changed = self.materialize(edits)
        self.assertEqual(changed, self.materialize(list(reversed(edits))))
        self.assertEqual(changed[a], "# 説明\r\nfirst = 11\r\nsecond = 3\r\n".encode())
        self.assertEqual(changed[b], b"assert first == 11\n")
        self.assertEqual(self.base, original)
        files, payload = package_generated_bytes(sorted(changed), self.limits, changed)
        self.assertEqual(files[0]["sha256"], hashlib.sha256(changed[a]).hexdigest())
        self.assertTrue(payload)

    def test_unique_context_insertion_only_returns_changed_file(self):
        a = self.paths[0]
        changes = self.materialize([self.edit(a, "first = 1", "first = 1\r\nother = 4")])
        self.assertEqual(set(changes), {a})
        self.assertIn(b"other = 4\r\n", changes[a])

    def test_absent_ambiguous_overlapping_and_duplicate_fragments_rejected(self):
        a = self.paths[0]
        self.base[a] = b"aaaa and unique"
        for edits in (
            [self.edit(a, "missing", "changed")],
            [self.edit(a, "aaa", "b")],  # even overlapping repeated occurrences
            [self.edit(a, "and unique", "x"), self.edit(a, "unique", "y")],
            [self.edit(a, "unique", "x"), self.edit(a, "unique", "y")],
        ):
            with self.subTest(edits=edits), self.assertRaises(ArtifactRejected):
                self.materialize(edits)

    def test_rejects_stale_hash_unknown_paths_and_legacy_patch_string(self):
        a = self.paths[0]
        good = self.edit(a, "first = 1", "first = 7")
        for edit in (
            dict(good, before_sha256="0" * 64),
            dict(good, path="outside.py"),
            dict(good, privileged=True),
        ):
            with self.subTest(edit=edit), self.assertRaises(ArtifactRejected):
                self.materialize([edit])
        with self.assertRaises(ArtifactRejected):
            materialize_source_replacements(
                self.paths, self.limits, self.base, {"summary": "", "patch": "..."},
            )
        self.assertEqual(set(SOURCE_REPLACEMENT_OUTPUT_SCHEMA["required"]), {"summary", "edits"})
        self.assertFalse(SOURCE_REPLACEMENT_OUTPUT_SCHEMA["additionalProperties"])

    def test_noop_empty_invalid_utf8_and_limit_rejected(self):
        a = self.paths[0]
        for before, after in (
            ("", "new"), ("first = 1", "first = 1"),
            ("first = 1", "\x00"), ("first = 1", "\ud800"),
        ):
            with self.subTest(before=before, after=after), self.assertRaises(ArtifactRejected):
                self.materialize([self.edit(a, before, after)])
        with self.assertRaises(ArtifactRejected):
            self.materialize([])
        with self.assertRaises(ArtifactRejected):
            self.materialize([self.edit(a, "first = 1", "x" * (self.limits["max_file_bytes"] + 1))])
        with self.assertRaises(ArtifactRejected):
            self.materialize([self.edit(a, "first = 1", "x")], base={a: self.base[a]})
        self.base[a] = b"first = 1\xff"
        with self.assertRaises(ArtifactRejected):
            self.materialize([self.edit(a, "first = 1", "first = 7")])

    def test_readonly_sources_are_optional_deterministic_full_text_data(self):
        prompt = prepare_source_replacement_input(
            "Change first and its test", self.paths, self.limits, self.base)
        self.assertEqual(prompt, prepare_source_replacement_input(
            "Change first and its test", self.paths, self.limits, self.base,
            readonly_bytes={}))
        readonly = {".devflow/WORKFLOW.yaml": b"key: value\r\n",
                    "docs/仕様.md": "日本語\r\n".encode()}
        with_data = prepare_source_replacement_input(
            "Change first and its test", self.paths, self.limits, self.base,
            readonly_bytes=readonly)
        packet = json.loads(with_data.split(chr(10), 1)[1])
        self.assertEqual(packet["readonly_sources"], [
            {"path": path, "text": raw.decode(), "sha256": hashlib.sha256(raw).hexdigest()}
            for path, raw in sorted(readonly.items())
        ])
        self.assertEqual(with_data, prepare_source_replacement_input(
            "Change first and its test", self.paths, self.limits, self.base,
            readonly_bytes=dict(reversed(list(readonly.items())))))
        self.assertIn("context data only", with_data)
        self.assertNotEqual(with_data, prompt)

    def test_readonly_sources_reject_unsafe_colliding_and_nontext_inputs(self):
        invalid = (
            {"../outside": b"text"}, {"/absolute": b"text"},
            {".git/config": b"text"}, {"nested/.GIT/config": b"text"},
            {"C:/absolute": b"text"}, {"a//b": b"text"}, {"a\\b": b"text"},
            {"a": b"x", "A": b"y"}, {"support.txt": b"a\x00b"}, {self.paths[0]: b"text"},
            {"SRC/A.PY": b"text"}, {"support.txt": b"\xff"},
            {"support.txt": "text"},
        )
        for readonly in invalid:
            with self.subTest(readonly=readonly), self.assertRaises(ArtifactRejected):
                prepare_source_replacement_input(
                    "Change first and its test", self.paths, self.limits, self.base,
                    readonly_bytes=readonly)
        with self.assertRaises(ArtifactRejected):
            prepare_source_replacement_input(
                "Change first and its test", self.paths, self.limits, self.base,
                readonly_bytes=[("support.txt", b"text")])

    def test_materializer_rejects_readonly_source_edit(self):
        readonly_path = ".devflow/WORKFLOW.yaml"
        readonly = {readonly_path: b"key: value\n"}
        prompt = prepare_source_replacement_input(
            "Change first and its test", self.paths, self.limits, self.base,
            readonly_bytes=readonly)
        packet = json.loads(prompt.split(chr(10), 1)[1])
        digest = packet["readonly_sources"][0]["sha256"]
        with self.assertRaises(ArtifactRejected):
            self.materialize([{
                "path": readonly_path, "before_sha256": digest,
                "before": "key: value", "after": "key: changed",
            }])

if __name__ == "__main__":
    unittest.main()
