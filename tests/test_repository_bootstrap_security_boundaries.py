import io
import unittest
import urllib.request
from unittest.mock import patch

from tools import repository_bootstrap as rb
from tests.test_repository_bootstrap import issue_body, request_payload
from tests.test_github_http_boundary import FixtureHTTPS


class RecordingGitHubApi(rb.GitHubApi):
    def __init__(self, login="kinoko34077", created_full_name="kinoko34077/example-repo"):
        super().__init__("test-token")
        self.login = login
        self.created_full_name = created_full_name
        self.calls = []

    def _request(self, method, path, payload=None, *, allow_404=False):
        self.calls.append((method, path, payload))
        if method == "GET" and path == "/user":
            return {
                "id": 79015263 if self.login == "kinoko34077" else 123456789,
                "login": self.login,
            }
        if method == "POST" and path == "/user/repos":
            return {
                "full_name": self.created_full_name,
                "html_url": f"https://github.com/{self.created_full_name}",
                "default_branch": "main",
            }
        raise AssertionError(f"unexpected request: {method} {path}")


class RepositoryBootstrapSecurityBoundaryTests(unittest.TestCase):
    def test_non_null_license_is_rejected_in_v1_instead_of_silently_ignored(self):
        payload = request_payload()
        payload["initial_content"]["license"] = "MIT"
        with self.assertRaises(rb.BootstrapError):
            rb.normalize_request(
                rb.parse_request_body(issue_body(payload)),
                "[REPO CREATE] example-repo",
            )

    def test_create_repository_verifies_authenticated_owner_before_post(self):
        api = RecordingGitHubApi(login="wrong-owner")
        with self.assertRaises(rb.BootstrapError):
            api.create_repository(
                "kinoko34077", "example-repo", "Example", "private"
            )
        self.assertEqual(api.calls, [("GET", "/user", None)])

    def test_create_repository_rejects_mismatched_created_repository_identity(self):
        api = RecordingGitHubApi(created_full_name="someone-else/example-repo")
        with self.assertRaises(rb.GitHubApiError):
            api.create_repository(
                "kinoko34077", "example-repo", "Example", "private"
            )
        self.assertEqual(api.calls[0], ("GET", "/user", None))
        self.assertEqual(api.calls[1][0:2], ("POST", "/user/repos"))


class RepositoryBootstrapTransportTests(unittest.TestCase):
    def test_redirect_never_sends_second_request(self):
        original_build = urllib.request.build_opener
        start = "https://api.github.com/fixture"
        for method, authenticate in (("GET", True), ("GET", False), ("POST", True), ("PUT", True)):
            payload = None if method == "GET" else {"fixture": True}
            expected_data = None if payload is None else b'{"fixture": true}'
            expected_auth = "Bearer SYNTHETIC_ONLY" if authenticate else None
            for status in (301, 302, 303, 307, 308):
                for target in ("https://api.github.com/next", "https://synthetic.invalid/next"):
                    with self.subTest(method=method, authenticate=authenticate, status=status, target=target):
                        handler = FixtureHTTPS(status, target)

                        def build(*handlers):
                            return original_build(urllib.request.ProxyHandler({}), handler, *handlers)

                        with patch("urllib.request.urlopen", side_effect=AssertionError("legacy opener")), \
                                patch("urllib.request.build_opener", side_effect=build):
                            api = rb.GitHubApi("SYNTHETIC_ONLY")
                            with self.assertRaises(rb.GitHubApiError) as caught:
                                api._request(method, "/fixture", payload, authenticate=authenticate)
                        self.assertEqual(caught.exception.status_code, status)
                        self.assertNotIn("SYNTHETIC_ONLY", str(caught.exception))
                        self.assertNotIn(target, str(caught.exception))
                        self.assertEqual(handler.calls, [(start, method, expected_data, expected_auth)])

    def test_rejects_noncanonical_base_and_final_url_before_send(self):
        with patch.object(rb, "open_no_redirect") as opener:
            for base in (
                None, "http://api.github.com", "https://synthetic.invalid",
                "https://api.github.com:444", "https://fixture@api.github.com",
                "https://api.github.com/api", "https://api.github.com?",
                "https://api.github.com/#fragment", "https://api.github.com/\n",
            ):
                with self.subTest(base=base):
                    with self.assertRaisesRegex(rb.BootstrapError, "^GitHub API destination rejected$"):
                        rb.GitHubApi("SYNTHETIC_ONLY", api_url=base)
            api = rb.GitHubApi("SYNTHETIC_ONLY")
            for path in (None, "", "https://synthetic.invalid", "/fixture#fragment",
                         "/fixture\n", "/fixture\t", "/fixture\\other"):
                with self.subTest(path=path):
                    with self.assertRaisesRegex(rb.GitHubApiError, "^GitHub API destination rejected$"):
                        api._request("GET", path)
            opener.assert_not_called()

    def test_anonymous_check_runs_and_timeout_contract(self):
        api = rb.GitHubApi("SYNTHETIC_ONLY", api_url="https://api.github.com:443/", timeout=12.5)
        with patch.object(rb, "open_no_redirect", return_value=io.BytesIO(b'{"check_runs": []}')) as opener:
            self.assertEqual(api.get_check_runs("kinoko34077/fixture", "a" * 40), [])
            request = opener.call_args.args[0]
            self.assertIsNone(request.get_header("Authorization"))
            self.assertEqual(request.full_url, "https://api.github.com:443/repos/kinoko34077/fixture/commits/" + "a" * 40 + "/check-runs?per_page=100")
            self.assertEqual(opener.call_args.kwargs, {"timeout": 12.5})
        with patch.object(rb, "open_no_redirect", side_effect=TimeoutError("synthetic")):
            with self.assertRaisesRegex(rb.GitHubApiError, "transport failed: TimeoutError"):
                api.get_repository("kinoko34077/fixture")


if __name__ == "__main__":
    unittest.main()
