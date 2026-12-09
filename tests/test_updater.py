import hashlib
import io
import json
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import updater


REPO = "owner/repo"
TAG = "v1.10.0"
URL = f"https://github.com/{REPO}/releases/download/{TAG}/{updater.ASSET_NAME}"
PAYLOAD = bytes(range(256)) * 4096
DIGEST = hashlib.sha256(PAYLOAD).hexdigest()
RELEASE = updater.Release(TAG[1:], TAG, URL, len(PAYLOAD), DIGEST)
API_LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"
API_LIST = f"https://api.github.com/repos/{REPO}/releases?per_page=1"
FALLBACK_LATEST = updater.ACCELERATOR + API_LATEST
FALLBACK_LIST = updater.ACCELERATOR + API_LIST


def metadata(**changes):
    asset = {"name": updater.ASSET_NAME, "state": "uploaded", "digest": f"sha256:{DIGEST}",
             "size": len(PAYLOAD), "browser_download_url": URL}
    asset.update(changes)
    return {"tag_name": TAG, "draft": False, "prerelease": False, "assets": [asset]}


def json_response(data, url=None):
    def respond(request_url):
        return Response(200, json.dumps(data).encode(), url=url or request_url)
    return respond


def transport_failure(error):
    def fail(_url):
        raise error
    return fail


def http_failure(code):
    def fail(url):
        raise HTTPError(url, code, f"HTTP {code}", {}, io.BytesIO(b"{}"))
    return fail


not_found = http_failure(404)


@contextmanager
def routed_urlopen(routes, default=None):
    calls = []

    def open_url(request, timeout=None):
        url = getattr(request, "full_url", request)
        calls.append(url)
        handler = routes.get(url, default)
        if handler is None:
            raise AssertionError(f"unexpected update URL: {url}")
        return handler(url)

    with patch.object(updater, "urlopen", side_effect=open_url), \
            patch.object(updater.time, "sleep"):
        yield calls


class Response(io.BytesIO):
    def __init__(self, status, data, content_range=None, url=None):
        super().__init__(data)
        self.status = status
        self.headers = {"Content-Length": str(len(data))}
        if content_range:
            self.headers["Content-Range"] = content_range
        self.url = url

    def geturl(self):
        return self.url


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

    def test_check_update_uses_only_github_api_when_direct_route_succeeds(self):
        with routed_urlopen({API_LATEST: json_response(metadata())}) as calls:
            self.assertEqual(updater.check_update(REPO, "1.9.9"), RELEASE)
        self.assertEqual(calls, [API_LATEST])

    def test_check_update_recovers_from_direct_transport_failure_via_accelerator(self):
        for error in [URLError("offline"), TimeoutError("timed out")]:
            with self.subTest(error=type(error).__name__):
                with routed_urlopen({
                    API_LATEST: transport_failure(error),
                    FALLBACK_LATEST: json_response(metadata()),
                }) as calls:
                    self.assertEqual(updater.check_update(REPO, "1.9.9"), RELEASE)
                self.assertEqual(calls, [API_LATEST, FALLBACK_LATEST])

    def test_check_update_reports_error_when_both_routes_are_unavailable(self):
        for error in [URLError("offline"), TimeoutError("timed out")]:
            with self.subTest(error=type(error).__name__):
                with routed_urlopen({}, default=transport_failure(error)) as calls:
                    with self.assertRaises(updater.UpdateError):
                        updater.check_update(REPO, "1.9.9")
                self.assertEqual(calls, [API_LATEST, FALLBACK_LATEST])

    def test_missing_accelerated_latest_falls_back_to_empty_release_list(self):
        with routed_urlopen({
            API_LATEST: transport_failure(URLError("offline")),
            FALLBACK_LATEST: not_found,
            FALLBACK_LIST: json_response([]),
        }) as calls:
            self.assertIsNone(updater.check_update(REPO, "1.9.9"))
        self.assertEqual(calls, [API_LATEST, FALLBACK_LATEST, FALLBACK_LIST])

    def test_check_update_reports_both_http_statuses_when_both_routes_fail(self):
        with routed_urlopen({
            API_LATEST: http_failure(403),
            FALLBACK_LATEST: http_failure(429),
        }) as calls:
            with self.assertRaises(updater.UpdateError) as raised:
                updater.check_update(REPO, "1.9.9")
        self.assertIn("403", str(raised.exception))
        self.assertIn("429", str(raised.exception))
        self.assertEqual(calls, [API_LATEST, FALLBACK_LATEST])

    def test_missing_latest_with_accessible_release_list_returns_no_release(self):
        routes = {
            API_LATEST: not_found,
            API_LIST: json_response([]),
            FALLBACK_LATEST: not_found,
            FALLBACK_LIST: json_response([]),
        }
        with routed_urlopen(routes) as calls:
            self.assertIsNone(updater.check_update(REPO, "1.9.9"))
        self.assertIn(API_LATEST, calls)
        self.assertTrue(any(url.endswith("?per_page=1") for url in calls))

    def test_missing_repository_reports_error(self):
        routes = {
            API_LATEST: not_found,
            API_LIST: not_found,
            FALLBACK_LATEST: not_found,
            FALLBACK_LIST: not_found,
        }
        with routed_urlopen(routes) as calls:
            with self.assertRaises(updater.UpdateError):
                updater.check_update(REPO, "1.9.9")
        self.assertIn(API_LATEST, calls)
        self.assertTrue(any(url.endswith("?per_page=1") for url in calls))

    def test_untrusted_final_response_origins_are_rejected_directly_and_via_accelerator(self):
        origins = {
            "untrusted host": f"https://example.com/repos/{REPO}/releases/latest",
            "non-HTTPS": f"http://api.github.com/repos/{REPO}/releases/latest",
        }
        for label, final_url in origins.items():
            for fallback in (False, True):
                with self.subTest(origin=label, fallback=fallback):
                    routes = {API_LATEST: json_response(metadata(), final_url)}
                    if fallback:
                        routes[API_LATEST] = transport_failure(URLError("offline"))
                        routes[FALLBACK_LATEST] = json_response(metadata(), final_url)
                    with routed_urlopen(routes) as calls:
                        with self.assertRaises(updater.UpdateError):
                            updater.check_update(REPO, "1.9.9")
                    if fallback:
                        self.assertIn(FALLBACK_LATEST, calls)

    def test_invalid_installer_metadata_is_rejected_directly_and_via_accelerator(self):
        changes = [{"digest": None}, {"browser_download_url": "https://example.com/file.exe"},
                   {"size": 0}, {"name": "random.exe"}]
        for change in changes:
            for fallback in (False, True):
                with self.subTest(change=change, fallback=fallback):
                    data = metadata(**change)
                    routes = {API_LATEST: json_response(data)}
                    if fallback:
                        routes[API_LATEST] = transport_failure(URLError("offline"))
                        routes[FALLBACK_LATEST] = json_response(data)
                    with routed_urlopen(routes) as calls:
                        with self.assertRaises(updater.UpdateError):
                            updater.check_update(REPO, "1.9.9")
                    if fallback:
                        self.assertIn(FALLBACK_LATEST, calls)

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
