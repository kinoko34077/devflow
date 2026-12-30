import copy
import io
import json
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from tools import devflow_read_cli as cli, native_owner_work_view as native
from tools.devflow_mcp_core import DevflowMCPError

_OWNER = {"id": 79015263, "login": "kinoko34077"}
_ACCOUNT = SimpleNamespace(status="OWNER_ACCOUNT_OBSERVED", principal_id=79015263)
_REPO = dict(id=1385584542, full_name=native.REPOSITORY,
             private=False, visibility="public", owner=_OWNER, open_issues_count=2)


def issue(n):
    return {
        "number": n, "title": "[REPO] devflow" if n == 16 else "ordinary",
        "state": "open", "user": _OWNER,
        "repository_url": f"https://api.github.com/repos/{native.REPOSITORY}",
        "url": f"https://api.github.com/repos/{native.REPOSITORY}/issues/{n}",
        "html_url": f"https://github.com/{native.REPOSITORY}/issues/{n}",
    }


def response(body, headers=b"", status=b"HTTP/2.0 200 OK"):
    return SimpleNamespace(returncode=0, stdout=status + b"\r\n" + headers
                           + b"\r\n\r\n" + body)


class NativeOwnerWorkViewTests(unittest.TestCase):
    def read(self, repo=None, rows=None, owner=_ACCOUNT):
        if repo is None:
            repo = copy.deepcopy(_REPO)
        if rows is None:
            rows = [issue(16), issue(885)]
        with patch.object(native, "observe_local_owner_account", return_value=owner), \
             patch.object(native, "_get", side_effect=[(repo, ""), (rows, ""), (repo, "")]) as get:
            return native._NativeOwnerListing().list_issues(native.REPOSITORY), get.call_args_list

    def test_exact_owner_and_immutable_repo_and_control(self):
        rows, calls = self.read()
        self.assertEqual([r["number"] for r in rows], [16, 885])
        self.assertEqual([c.args[0] for c in calls], [
            "repositories/1385584542",
            "repositories/1385584542/issues?state=open&per_page=100&page=1",
            "repositories/1385584542",
        ])

    def test_pr_counted_but_not_a_task(self):
        pr = issue(885)
        pr.update(pull_request={}, html_url=f"https://github.com/{native.REPOSITORY}/pull/885")
        rows, _ = self.read(rows=[issue(16), pr])
        self.assertEqual([r["number"] for r in rows], [16])

    def test_wrong_account_or_scope_stops_without_http(self):
        with patch.object(native, "observe_local_owner_account", return_value=SimpleNamespace(
            status="OWNER_ACCOUNT_OBSERVED", principal_id=1)), patch.object(native, "_get") as get:
            with self.assertRaises(DevflowMCPError):
                native._NativeOwnerListing().list_issues(native.REPOSITORY)
            with self.assertRaises(DevflowMCPError):
                native._NativeOwnerListing().list_issues("kinoko34077/other")
            get.assert_not_called()

    def test_identity_privacy_count_and_control_drift_denied(self):
        for edits in ({"id": 1}, {"full_name": "other/devflow"}, {"private": True},
                      {"visibility": "private"}, {"owner": {"id": 1, "login": "kinoko34077"}},
                      {"open_issues_count": 3}, {"open_issues_count": True}):
            with self.subTest(edits=edits), self.assertRaises(DevflowMCPError):
                self.read(repo=dict(_REPO, **edits))
        for rows in ([issue(16), issue(16)], [issue(17), issue(885)],
                     [dict(issue(16), user={"id": 1}), issue(885)],
                     [issue(16), dict(issue(885), state="closed")],
                     [issue(16), dict(issue(885), repository_url="https://api.github.com/repos/other/devflow")],
                     [issue(16), dict(issue(885), html_url="https://other/secret")]):
            with self.subTest(rows=rows), self.assertRaises(DevflowMCPError):
                self.read(rows=rows)

    def test_pagination_never_follows_link_and_public_postcheck(self):
        first = [issue(16)] + [issue(n) for n in range(100, 199)]
        last = [issue(885)]
        repo = dict(_REPO, open_issues_count=101)
        with patch.object(native, "observe_local_owner_account", return_value=_ACCOUNT), \
             patch.object(native, "_get", side_effect=[
                (repo, ""), (first, '<https://untrusted.example/secret>; rel="next"'),
                (last, ""), (repo, ""),
             ]) as get:
            rows = native._NativeOwnerListing().list_issues(native.REPOSITORY)
        self.assertEqual(len(rows), 101)
        self.assertEqual(get.call_args_list[2].args[0],
                         "repositories/1385584542/issues?state=open&per_page=100&page=2")
        with patch.object(native, "observe_local_owner_account", return_value=_ACCOUNT), \
             patch.object(native, "_get", side_effect=[
                (repo, ""), (first, '<https://untrusted.example/secret>; rel="next"'),
                (last, ""), (dict(repo, private=True), ""),
             ]), self.assertRaises(DevflowMCPError):
            native._NativeOwnerListing().list_issues(native.REPOSITORY)

    def test_transport_http_and_json_fails_closed(self):
        good = response(b'{"id":1}', b"X-GitHub-Request-Id: example")
        with patch.object(native.subprocess, "run", return_value=good) as run:
            self.assertEqual(native._get("repositories/1385584542"), ({"id": 1}, ""))
            self.assertEqual(run.call_args.args[0], [
                *native.GH_GET, "--include", "-H", "Accept: application/vnd.github+json",
                "repositories/1385584542"])
            self.assertFalse(run.call_args.kwargs["shell"])
            with self.assertRaises(DevflowMCPError):
                native._get("https://example.com/private")
            self.assertEqual(run.call_count, 1)
        for bad in (
            response(b'{}', status=b"HTTP/2.0 302 Found"),
            response(b'{}', headers=b"Location: https://other/private"),
            response(b'{"x":1,"x":2}'),
            response(b'{}', headers=b'Link: broken'),
            SimpleNamespace(returncode=1, stdout=b"secret"),
        ):
            with self.subTest(bad=bad), patch.object(native.subprocess, "run", return_value=bad):
                with self.assertRaises(DevflowMCPError):
                    native._get("repositories/1385584542")

    def test_management_only_distinct_cli_operation(self):
        with patch.object(native, "DevflowService") as service:
            service.return_value.get_repository_work_view.return_value = {"coverage_status": "INCOMPLETE"}
            packet = native.observe_native_owner_work_view(native.REPOSITORY)
        for field in ("strict_no_redirect_transport_verified", "worker_identity_verified",
                      "atomic_snapshot", "can_authorize_execution", "can_replace_manual_active_work"):
            self.assertIs(packet[field], False)
        with patch.object(cli, "observe_native_owner_work_view", return_value=packet) as source, \
             patch.object(cli, "default_service") as strict, redirect_stdout(io.StringIO()) as out:
            code = cli.main(["native-owner-work-view", "--repository", native.REPOSITORY])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue()), packet)
        source.assert_called_once_with(native.REPOSITORY)
        strict.assert_not_called()


if __name__ == "__main__":
    unittest.main()
