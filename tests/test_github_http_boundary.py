import email.message
import io
import unittest
import urllib.error
import urllib.request
import urllib.response
from unittest.mock import patch

from tools.github_http_boundary import open_no_redirect, require_github_api_url


class FixtureHTTPS(urllib.request.HTTPSHandler):
    def __init__(self, status, target):
        super().__init__()
        self.status = status
        self.target = target
        self.calls = []

    def https_open(self, request):
        self.calls.append((request.full_url, request.get_method(), request.data, request.get_header("Authorization")))
        fields = email.message.Message()
        status = self.status if len(self.calls) == 1 else 200
        if 300 <= status < 400:
            fields["Location"] = self.target
        response = urllib.response.addinfourl(
            io.BytesIO(b"fixture"), fields, request.full_url, status
        )
        response.msg = "fixture"
        return response


class GitHubHTTPBoundaryTests(unittest.TestCase):
    def test_destination_admission(self):
        for url in (
            "https://api.github.com",
            "https://api.github.com/repos/o/r?per_page=100&page=2",
            "https://api.github.com:443/repositories/123/issues",
            "https://API.GITHUB.COM/graphql",
        ):
            self.assertEqual(require_github_api_url(url), url)
        for url in (
            "http://api.github.com",
            "https://api.github.com:444/",
            "https://api.github.com:8443/",
            "https://api.github.com.synthetic.invalid/",
            "https://api.github.com@synthetic.invalid/",
            "https://fixture@api.github.com/",
            "https://api.github.com./",
            "https://api.github.com/#",
            "https://api.github.com/fixture#marker",
            "https://api.github.com\\@synthetic.invalid/",
            "https://api.github.com/\nfixture",
            "https://api.github.com/\x00fixture",
            "https://api.github.com/\x7ffixture",
            " https://api.github.com/",
            "//api.github.com/",
            "/repos/o/r",
        ):
            with self.subTest(url=url):
                with self.assertRaisesRegex(ValueError, "^GitHub API destination rejected$"):
                    require_github_api_url(url)

    def test_native_opener_redirects_and_normal_errors(self):
        start = "https://api.github.com/fixture"
        original_build = urllib.request.build_opener
        for method in ("GET", "POST", "PATCH"):
            data = None if method == "GET" else b"synthetic"
            for status in (200, 301, 302, 303, 307, 308, 401, 403, 404, 500):
                for target in ("https://api.github.com/next", "https://synthetic.invalid/next"):
                    with self.subTest(method=method, status=status, target=target):
                        fixture = FixtureHTTPS(status, target)

                        def build(*handlers):
                            return original_build(urllib.request.ProxyHandler({}), fixture, *handlers)

                        request = urllib.request.Request(start, data=data, method=method,
                                                         headers={"Authorization": "Bearer SYNTHETIC_ONLY"})
                        with patch("urllib.request.build_opener", side_effect=build):
                            if status == 200:
                                with open_no_redirect(request, timeout=7) as response:
                                    self.assertEqual(response.read(), b"fixture")
                            else:
                                with self.assertRaises(urllib.error.HTTPError) as ctx:
                                    open_no_redirect(request, timeout=7)
                                self.assertEqual(ctx.exception.code, status)
                                ctx.exception.close()
                        self.assertEqual(fixture.calls, [(start, method, data, "Bearer SYNTHETIC_ONLY")])

    def test_timeout_preserved(self):
        request = urllib.request.Request("https://api.github.com/fixture")
        with patch("urllib.request.build_opener") as build:
            open_no_redirect(request, timeout=12.5)
        build.return_value.open.assert_called_once_with(request, timeout=12.5)
