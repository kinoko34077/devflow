"""Native ZIP identity, opaque Pages transfer and protected read boundary."""
import hashlib
import io
import tarfile
import unittest
import urllib.error
import zipfile
from unittest.mock import patch

from tools.ci_retained_artifact import (
    ArtifactRejected, download_retained_archive, prepare_retained_pages,
    read_verified_pages_tar,
)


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


class Response(io.BytesIO):
    status = 200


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
                        [("x", tarfile.SYMTYPE, b"")],
                        [("x", tarfile.LNKTYPE, b"")],
                        [("x", tarfile.REGTYPE, b"x"), ("./x", tarfile.REGTYPE, b"y")],
                        [("x", tarfile.REGTYPE, b"x"), ("x/y", tarfile.REGTYPE, b"y")]):
            with self.subTest(entries=entries), self.assertRaises(ArtifactRejected):
                self.read(zip_bytes(tar_bytes(entries)))
        with self.assertRaises(ArtifactRejected):
            self.read(zip_bytes(self.tar + self.tar))

    def test_download_is_one_native_read_then_unsigned_storage_request(self):
        def transport(req, *, timeout):
            if req.full_url.startswith("https://api.github.com/"):
                self.assertEqual(req.get_header("Authorization"), "Bearer fixture-token")
                self.assertTrue(req.full_url.endswith("/actions/artifacts/51/zip"))
                raise urllib.error.HTTPError(req.full_url, 302, "redirect", {
                    "Location": "https://productionresultssa14.blob.core.windows.net/example?sig=fixture"
                }, None)
            self.assertIsNone(req.get_header("Authorization"))
            self.assertEqual(req.full_url, "https://productionresultssa14.blob.core.windows.net/example?sig=fixture")
            return Response(self.raw)
        with patch("tools.ci_retained_artifact.open_no_redirect", side_effect=transport) as call:
            self.assertEqual(download_retained_archive("kinoko34077/demo", self.artifact,
                             token="fixture-token", max_archive_bytes=100000), self.raw)
            self.assertEqual(call.call_count, 2)

    def test_download_rejects_wrong_storage_without_second_request(self):
        for location in ("http://productionresultssa14.blob.core.windows.net/a?x=1",
                         "https://productionresultssa14.blob.core.windows.net.evil.example/a?x=1",
                         "https://user@productionresultssa14.blob.core.windows.net/a?x=1",
                         "https://productionresultssa14.blob.core.windows.net/a"):
            error = urllib.error.HTTPError("https://api.github.com/test", 302, "redirect",
                                           {"Location": location}, None)
            with self.subTest(location=location), patch(
                    "tools.ci_retained_artifact.open_no_redirect", side_effect=error) as call:
                with self.assertRaises(ArtifactRejected):
                    download_retained_archive("kinoko34077/demo", self.artifact,
                                              token="fixture-token", max_archive_bytes=100000)
                self.assertEqual(call.call_count, 1)

    def test_stage_requires_merged_current_candidate_and_recheck(self):
        result = {"status": "OBSERVED", "candidate_kind": "MERGED_COMMIT",
                  "decision": {"action": "REUSE_CANDIDATE"}, "artifact": self.artifact,
                  "can_skip_verification": False, "can_authorize_publication": False}
        kwargs = dict(token="fixture-token", max_archive_bytes=100000, max_tar_bytes=100000)
        args = (None, "kinoko34077/demo", 7, "1"*40, 42, None)
        with patch("tools.ci_retained_artifact.read_retained_artifact_candidate",
                   side_effect=[result, result]), patch(
                       "tools.ci_retained_artifact.download_retained_archive", return_value=self.raw) as download:
            self.assertEqual(prepare_retained_pages(*args, **kwargs), (result, self.tar))
            download.assert_called_once()
        for bad in (dict(result, candidate_kind="SYNTHETIC_MERGE"),
                    dict(result, decision={"action": "RUN"})):
            with patch("tools.ci_retained_artifact.read_retained_artifact_candidate", return_value=bad), patch(
                    "tools.ci_retained_artifact.download_retained_archive") as download:
                with self.assertRaises(ArtifactRejected):
                    prepare_retained_pages(*args, **kwargs)
                download.assert_not_called()
        with patch("tools.ci_retained_artifact.read_retained_artifact_candidate",
                   side_effect=[result, {"status": "UNKNOWN"}]), patch(
                       "tools.ci_retained_artifact.download_retained_archive", return_value=self.raw):
            with self.assertRaises(ArtifactRejected):
                prepare_retained_pages(*args, **kwargs)


if __name__ == "__main__":
    unittest.main()
