"""No real gh invocation; account observation never grants execution authority."""
import json
import subprocess
import unittest
from unittest.mock import patch

from tools import local_github_owner_observation as observation


class LocalOwnerObservationTests(unittest.TestCase):
    def test_fixed_account_observation_is_minimal(self):
        payload = {"id": 79015263, "login": "kinoko34077", "type": "User",
                   "unneeded": "SECRET_PAYLOAD"}
        with patch.object(observation.subprocess, "run", return_value=
                          subprocess.CompletedProcess([], 0, json.dumps(payload), "SECRET_STDERR")) as run:
            result = observation.observe_local_owner_account()
        self.assertEqual(result, observation.LocalOwnerObservation("OWNER_ACCOUNT_OBSERVED", 79015263))
        run.assert_called_once_with(
            ["gh", "api", "--hostname", "github.com", "--method", "GET",
             "-H", "Accept: application/vnd.github+json", "user"],
            capture_output=True, text=True, encoding="utf-8", errors="strict",
            check=False, shell=False, timeout=15,
        )
        self.assertNotIn("SECRET", repr(result))
        self.assertFalse(hasattr(result, "claim_authority"))
        self.assertFalse(hasattr(result, "authenticated"))

    def test_malformed_and_ambiguous_responses_hold(self):
        valid = '{"id":79015263,"login":"kinoko34077","type":"User"}'
        variants = [
            valid[:-1] + ',"id":79015263}',
            valid[:-1] + ',"nested":{"key":1,"key":2}}',
            valid[:-1] + ',"extra":NaN}',
            valid[:-1] + ',"extra":"' + "あ" * 1400 + '"}',
            valid.replace("79015263", "true"),
            valid.replace("79015263", '"79015263"'),
            valid.replace('"kinoko34077"', "null"),
            valid.replace('"User"', '"Bot"'),
            valid.replace('"kinoko34077"', '"other"'),
            "[]", "{", None, b"not text",
        ]
        for value in variants:
            with self.subTest(value=str(value)[:80]), patch.object(
                    observation.subprocess, "run", return_value=
                    subprocess.CompletedProcess([], 0, value, "SECRET")):
                self.assertEqual(observation.observe_local_owner_account(),
                                 observation.LocalOwnerObservation("HOLD"))

    def test_transport_errors_hold_without_disclosure(self):
        for error in [OSError("SECRET"), subprocess.TimeoutExpired("gh", 15),
                      UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid")]:
            with self.subTest(error=type(error).__name__), patch.object(
                    observation.subprocess, "run", side_effect=error):
                self.assertEqual(observation.observe_local_owner_account(),
                                 observation.LocalOwnerObservation("HOLD"))
        with patch.object(observation.subprocess, "run", return_value=
                          subprocess.CompletedProcess([], 1, "SECRET", "SECRET")):
            self.assertEqual(observation.observe_local_owner_account(),
                             observation.LocalOwnerObservation("HOLD"))


if __name__ == "__main__":
    unittest.main()
