import unittest
from unittest import mock
from urllib.parse import urlsplit

from tests.test_review_readiness import codex_summary, pr as formal_pr
from tools import review_readiness
from tools.review_readiness import open_review_queue


def readers(pulls):
    def get_json(url):
        path = urlsplit(url).path
        if path.endswith("/pulls"):
            return pulls
        if "/pulls/" in path and path.rsplit("/", 1)[-1].isdigit():
            return pulls[int(path.rsplit("/", 1)[-1]) - 1]
        return []

    return get_json, lambda query, variables: {}


def pr(number, required):
    body = (f"- Formal review required: {required}\n- Different reviewer required: {required}\n"
            "- Implementer-System: Dot\n- Implementer-Model: unknown\n")
    return {"number": number, "body": body, "draft": False, "head": {"sha": str(number) * 40}}


class ReviewQueueTests(unittest.TestCase):
    def test_lists_each_open_pr_with_readiness(self):
        rows = open_review_queue("o/r", readers=readers([pr(1, "yes"), pr(2, "no")]))
        self.assertEqual([(r["pr"], r["ready"]) for r in rows], [(1, False), (2, True)])
        self.assertEqual(rows[0]["implementer_system"], "Dot")
        self.assertEqual(rows[0]["head"], "1" * 40)

    def test_full_page_is_reported_not_truncated(self):
        with self.assertRaises(ValueError):
            open_review_queue("o/r", readers=readers([pr(1, "no")] * 100))



class AwaitCodexTests(unittest.TestCase):
    def test_waits_for_verified_editor_history_after_clean_summary(self):
        pr = formal_pr()
        comment = codex_summary()
        unverified = (pr, [], [comment], set())
        verified = (pr, [], [comment], {comment["id"]})
        with mock.patch.object(review_readiness.time, "sleep") as sleep:
            result = review_readiness._await_codex(unverified, lambda: verified, 480)
        self.assertIs(result, verified)
        sleep.assert_called_once_with(20)

    def test_completed_findings_do_not_wait_for_clean_evidence(self):
        packet = (formal_pr(), [], [codex_summary(unresolved=True, has_findings=True)], set())
        with mock.patch.object(review_readiness.time, "sleep") as sleep:
            self.assertIs(review_readiness._await_codex(packet, self.fail, 480), packet)
        sleep.assert_not_called()

    def test_waits_only_while_this_head_review_is_outstanding(self):
        def packet(comments, verified=None):
            return (formal_pr(), [], comments, verified or set())

        running, done = packet([codex_summary(status="running")]), packet([codex_summary()], {801})
        pages = [running, done]
        with mock.patch.object(review_readiness.time, "sleep") as sleep:
            result = review_readiness._await_codex(packet([]), lambda: pages.pop(0), 480)
        self.assertEqual((result, sleep.call_count, pages), (done, 2, []))
        with mock.patch.object(review_readiness.time, "sleep") as sleep:
            self.assertIs(review_readiness._await_codex(done, self.fail, 480), done)
        sleep.assert_not_called()

if __name__ == "__main__":
    unittest.main()


class UnverifiedCodexReasonTests(unittest.TestCase):
    def test_names_clean_codex_without_ever_reporting_ready(self):
        from tests.test_review_readiness import HEAD, codex_summary
        from tools.review_readiness import _codex_clean_unverified

        target = {"head": {"sha": HEAD}, "body": pr(1, "yes")["body"]}
        result = _codex_clean_unverified(target, [], [codex_summary()])
        self.assertFalse(result.ready)
        self.assertIn("review-readiness", result.reason)
        self.assertIsNone(_codex_clean_unverified(target, [], [codex_summary(unresolved=True)]))
        self.assertIsNone(_codex_clean_unverified(target, [], [codex_summary(head="f" * 40)]))
        self.assertIsNone(_codex_clean_unverified(
            target, [{"state": "CHANGES_REQUESTED", "body": ""}], [codex_summary()]))
