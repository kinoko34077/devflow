"""Fixed read-only account observation through the existing host gh session.

An observation is not protected-host attestation, issuer authentication,
execution admission, or Claim authority. Invoke only inside the trusted host
adapter; never accept a provider-supplied observation as proof.
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass

from tools.github_issue_trust import is_trusted_principal
from tools.safe_dispatch_contract import parse_json_object

GH_GET = ("gh", "api", "--hostname", "github.com", "--method", "GET")
_MAX_USER_RESPONSE = 4096


@dataclass(frozen=True)
class LocalOwnerObservation:
    status: str
    principal_id: int | None = None


def observe_local_owner_account() -> LocalOwnerObservation:
    """Observe only the fixed GitHub owner; never return raw output or secrets."""
    hold = LocalOwnerObservation("HOLD")
    try:
        proc = subprocess.run(
            [*GH_GET, "-H", "Accept: application/vnd.github+json", "user"],
            capture_output=True, text=True, encoding="utf-8", errors="strict",
            check=False, shell=False, timeout=15,
        )
        if proc.returncode != 0:
            return hold
        user = parse_json_object(proc.stdout, max_bytes=_MAX_USER_RESPONSE)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return hold
    # Preserve the existing fixed-account restriction even if the shared
    # numeric principal allowlist later grows. Require login and human type.
    if (not is_trusted_principal({"user": user})
            or user.get("login") != "kinoko34077"
            or user.get("type") != "User"):
        return hold
    return LocalOwnerObservation("OWNER_ACCOUNT_OBSERVED", user["id"])
