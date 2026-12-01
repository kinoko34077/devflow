"""Thin caller of the separately protected Base host seed CLI.

The trusted executor composition, not a Bootstrap Request, owns the absolute
executable/entry and the explicitly supplied host environment. This is not
host authentication, installation, policy selection, or a production binding.
"""
from __future__ import annotations

import base64
import json
import math
import subprocess
from pathlib import Path
from typing import Mapping

from tools.repository_bootstrap import BootstrapContext, BootstrapError, BootstrapRequest, SHA_RE


def make_reference_seed_provider(
    powershell: Path,
    entry: Path,
    *,
    host_env: Mapping[str, str],
    timeout_seconds: float,
):
    """Construct an internal provider using an already trusted host installation.

    No caller/request data selects a program, profile, Verify or environment.
    Host protection and read-only credential scope are separate prerequisites.
    The provisioning process environment is deliberately not inherited.
    """
    if (not powershell.is_absolute() or not powershell.is_file()
            or not entry.is_absolute() or not entry.is_file()
            or entry.name != "reference-cli.ps1"
            or tuple(p.name for p in (entry.parent, entry.parent.parent, entry.parent.parent.parent))
            != ("src", "project", "base-source")):
        raise BootstrapError("trusted reference seed executable or entry unavailable")
    if (type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0):
        raise BootstrapError("invalid trusted reference seed timeout")
    environment = dict(host_env)
    if any(
        not isinstance(key, str) or not isinstance(value, str)
        or key.upper() in {"REPOSITORY_BOOTSTRAP_TOKEN", "DEVFLOW_TOKEN"}
        for key, value in environment.items()
    ):
        raise BootstrapError("invalid trusted reference seed environment")
    command = [
        str(powershell), "-NoProfile", "-NonInteractive", "-File", str(entry), "--seed",
    ]

    def encode(value: str) -> str:
        return base64.b64encode(value.encode("utf-8")).decode("ascii")

    def provider(request: BootstrapRequest, _context: BootstrapContext) -> dict[str, str]:
        if request.reference_base is None:
            raise BootstrapError("reference seed requires explicit Project data")
        try:
            packet = {
                "manifest_b64": encode(json.dumps(request.reference_base["manifest"], ensure_ascii=False, allow_nan=False)),
                "defaults_b64": encode(json.dumps(request.reference_base["defaults"], ensure_ascii=False, allow_nan=False)),
                "specification_b64": encode(request.specification or ""),
            }
            process = subprocess.run(
                command, input=json.dumps(packet).encode("ascii"),
                capture_output=True, check=True, shell=False,
                cwd=entry.parent, env=environment, timeout=timeout_seconds,
            )
            result = json.loads(process.stdout.decode("utf-8"))
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            # Never relay host output, paths or possibly sensitive errors.
            raise BootstrapError("trusted reference seed process failed") from None
        # The protected host owns identity/approval/doctor; this only checks
        # the wire result. Existing BootstrapExecutor owns the ten-path,
        # explicit Project data, retry and protection contracts.
        if (process.returncode != 0 or not isinstance(result, dict)
                or set(result) != {"repository", "repository_id", "channel", "policy_revision",
                                   "commit", "mode", "files", "doctor_exit_code"}
                or not all(isinstance(result[key], str) and result[key].strip()
                           for key in ("repository", "channel", "policy_revision"))
                or type(result["repository_id"]) is not int or result["repository_id"] <= 0
                or not isinstance(result["commit"], str) or not SHA_RE.fullmatch(result["commit"])
                or result["mode"] != "CURRENT" or type(result["doctor_exit_code"]) is not int
                or result["doctor_exit_code"] != 0 or not isinstance(result["files"], dict)):
            raise BootstrapError("invalid trusted reference seed result")
        return result["files"]

    return provider
