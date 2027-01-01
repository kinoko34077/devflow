import unittest
from urllib.parse import urlsplit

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


if __name__ == "__main__":
    unittest.main()


class CheckedCodexVerdictTests(unittest.TestCase):
    def test_uses_newest_ci_verdict_only_for_current_clean_summary(self):
        from tests.test_review_readiness import HEAD, codex_summary
        from tools.review_readiness import _checked_codex_result

        def run(conclusion, started, app="github-actions"):
            return {"id": 1, "app": {"slug": app}, "started_at": started, "conclusion": conclusion}

        body = pr(1, "yes")["body"]

        def check(comment, *runs, reviews=()):
            return _checked_codex_result(
                "o/r", {"head": {"sha": HEAD}, "body": body}, list(reviews), [comment],
                lambda url: {"total_count": len(runs), "check_runs": list(runs)})

        self.assertTrue(check(codex_summary(), run("failure", "1"), run("success", "2")).ready)
        self.assertIsNone(check(codex_summary(), run("success", "1"), run("failure", "2")))
        self.assertIsNone(check(codex_summary(), run("success", "1", app="other")))
        self.assertIsNone(check(codex_summary(unresolved=True), run("success", "1")))
        self.assertIsNone(check(codex_summary(head="f" * 40), run("success", "1")))
        # A blocker submitted after the successful check still wins.
        self.assertIsNone(check(codex_summary(), run("success", "1"),
                                reviews=[{"state": "CHANGES_REQUESTED", "body": ""}]))
