"""The owner's numeric ID is defined once for Python (#178).

YAML, JavaScript and one script that runs without the package cannot import it.
They are listed here, so a new copy or a forgotten one fails this test.
"""
import subprocess
import unittest
from pathlib import Path

from tools.github_issue_trust import OWNER_ID

ROOT = Path(__file__).resolve().parents[1]

CANNOT_IMPORT = {
    ".github/workflows/gpt-liveness-f8-manual.yml",
    ".github/workflows/gpt-liveness-pilot.yml",
    ".github/workflows/identity-oidc-issuer-pilot.yml",
    ".github/workflows/identity-oidc-recipient-pilot.yml",
    ".github/workflows/kinotch-fixed-audit-comment.yml",
    ".github/workflows/kinotch-fixed-maintenance-select-comment.yml",
    ".github/workflows/maintenance-audit.yml",
    ".github/workflows/mobile-actions-pages.yml",
    ".github/workflows/repository-bootstrap-token-probe.yml",
    ".github/workflows/review-readiness.yml",
    "templates/bootstrap/kinotch-repo-command.yml",
    "tools/bootstrap_token_probe.py",
    "tools/c3b_proof/kinotch_c3b_proof_20261011_hardened.cjs",
    "tools/c3b_proof/kinotch_c3b_proof_20261011_hardened.test.cjs",
    "tools/kaep_issue_list_html.py",  # JavaScript embedded in the page
}


class OwnerIdSingleSourceTests(unittest.TestCase):
    def test_literal_copies_are_only_where_import_is_impossible(self):
        found = subprocess.run(
            ["git", "grep", "-l", "--untracked", str(OWNER_ID), "--",
             ".github", "scripts", "templates", "tools"],
            cwd=ROOT, capture_output=True, text=True, check=True,
        ).stdout.split()
        self.assertEqual(set(found), CANNOT_IMPORT | {"tools/github_issue_trust.py"})


if __name__ == "__main__":
    unittest.main()
