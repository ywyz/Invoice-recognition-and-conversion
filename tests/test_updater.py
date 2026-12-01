import hashlib
import io
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import updater


REPO = "owner/repo"
TAG = "v1.10.0"
URL = f"https://github.com/{REPO}/releases/download/{TAG}/{updater.ASSET_NAME}"
PAYLOAD = bytes(range(256)) * 4096
DIGEST = hashlib.sha256(PAYLOAD).hexdigest()
RELEASE = updater.Release(TAG[1:], TAG, URL, len(PAYLOAD), DIGEST)


def metadata(**changes):
    asset = {"name": updater.ASSET_NAME, "state": "uploaded", "digest": f"sha256:{DIGEST}",
             "size": len(PAYLOAD), "browser_download_url": URL}
    asset.update(changes)
    return {"tag_name": TAG, "draft": False, "prerelease": False, "assets": [asset]}


class Response(io.BytesIO):
    def __init__(self, status, data, content_range=None):
        super().__init__(data)
        self.status = status
        self.headers = {"Content-Length": str(len(data))}
        if content_range:
            self.headers["Content-Range"] = content_range


class UpdateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)

    def test_only_newer_stable_official_installers_are_offered(self):
        with patch.object(updater, "_github_json", return_value=metadata()):
            self.assertEqual(updater.check_update(REPO, "1.9.9"), RELEASE)
            self.assertIsNone(updater.check_update(REPO, "1.10.0"))
            self.assertIsNone(updater.check_update(REPO, "2.0.0"))
        for change in [{"digest": None}, {"browser_download_url": "https://example.com/file.exe"},
                       {"size": 0}, {"name": "random.exe"}]:
            with self.subTest(change=change), patch.object(updater, "_github_json",
                                                          return_value=metadata(**change)):
                with self.assertRaises(updater.UpdateError):
                    updater.check_update(REPO, "1.0.0")

    def test_requested_ranges_cover_verified_payload_once_in_parallel(self):
        calls = []
        worker_barrier = threading.Barrier(3)

        def serve(url, headers):
            self.assertEqual(url, updater.ACCELERATOR + URL)
            first, last = map(int, headers["Range"][6:].split("-"))
            calls.append((first, last))
            if first:
                worker_barrier.wait(timeout=3)
            return Response(206, PAYLOAD[first:last+1], f"bytes {first}-{last}/{len(PAYLOAD)}")

        updates = []
        with patch.object(updater, "_request", side_effect=serve) as request:
            path = updater.download_update(RELEASE, self.directory, lambda n, _: updates.append(n))
            self.assertEqual(path.read_bytes(), PAYLOAD)
            self.assertEqual(sorted(calls), [(0, 262143), (262144, 524287),
                                             (524288, 786431), (786432, 1048575)])
            self.assertEqual(updates, sorted(updates))
            self.assertEqual(updates[-1], len(PAYLOAD))
            self.assertEqual(updater.download_update(RELEASE, self.directory), path)
            self.assertEqual(request.call_count, 4)

    def test_initial_ignored_range_uses_single_full_response(self):
        with patch.object(updater, "_request", return_value=Response(200, PAYLOAD)) as req:
            result = updater.download_update(RELEASE, self.directory)
            self.assertEqual(result.read_bytes(), PAYLOAD)
            self.assertEqual(req.call_count, 1)

    def test_late_ignored_range_restarts_full_file(self):
        def serve(url, headers):
            if "Range" not in headers or headers["Range"] != "bytes=0-262143":
                return Response(200, PAYLOAD)
            return Response(206, PAYLOAD[:262144], "bytes 0-262143/1048576")

        with patch.object(updater, "_request", side_effect=serve):
            result = updater.download_update(RELEASE, self.directory)
        self.assertEqual(result.read_bytes(), PAYLOAD)

    def test_integrity_failures_never_publish_installer(self):
        for status, payload, content_range in [(206, b"x", "bytes 0-0/1"),
                                               (200, PAYLOAD[:-1], None),
                                               (200, b"x" * len(PAYLOAD), None)]:
            with self.subTest(status=status, length=len(payload)), patch.object(
                updater, "_request", side_effect=lambda *args: Response(status, payload, content_range)
            ):
                with self.assertRaises(updater.UpdateError):
                    updater.download_update(RELEASE, self.directory)
                self.assertFalse(list(self.directory.rglob("*.exe")))

    def test_installer_must_match_publisher_and_digest(self):
        if updater.os.name != "nt":
            self.skipTest("Windows-only signature path")
        installer = self.directory / updater.ASSET_NAME
        installer.write_bytes(PAYLOAD)
        with patch.object(updater.sys, "frozen", True, create=True), patch.object(
            updater, "_signed_metadata", side_effect=[("publisher", "1.0.0"), ("different", RELEASE.version)]
        ), patch.object(updater.subprocess, "Popen") as launch:
            with self.assertRaises(updater.UpdateError):
                updater.apply_update(RELEASE, installer)
            launch.assert_not_called()
        installer.write_bytes(b"modified")
        with patch.object(updater.sys, "frozen", True, create=True), patch.object(
            updater, "_signed_metadata"
        ) as check, patch.object(updater.subprocess, "Popen") as launch:
            with self.assertRaises(updater.UpdateError):
                updater.apply_update(RELEASE, installer)
            check.assert_not_called()
            launch.assert_not_called()

    def test_installer_must_match_release_version(self):
        if updater.os.name != "nt":
            self.skipTest("Windows-only signature path")
        installer = self.directory / updater.ASSET_NAME
        installer.write_bytes(PAYLOAD)
        for version in ["0.9.0", RELEASE.version]:
            with self.subTest(version=version), patch.object(updater.sys, "frozen", True, create=True), patch.object(
                updater, "_signed_metadata", side_effect=[("publisher", "1.0.0"), ("publisher", version)]
            ), patch.object(updater.subprocess, "Popen") as launch:
                if version == RELEASE.version:
                    updater.apply_update(RELEASE, installer)
                    launch.assert_called_once_with([str(installer)], cwd=installer.parent)
                else:
                    with self.assertRaisesRegex(updater.UpdateError, "产品版本"):
                        updater.apply_update(RELEASE, installer)
                    launch.assert_not_called()

    def test_source_execution_cannot_launch_installer(self):
        with patch.object(updater.sys, "frozen", False, create=True):
            with self.assertRaises(updater.UpdateError):
                updater.apply_update(RELEASE, self.directory / updater.ASSET_NAME)


if __name__ == "__main__":
    unittest.main()
