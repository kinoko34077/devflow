"""Fixed AutoRunner tick from an operator-approved verified release publisher.

This selector never fetches, promotes, schedules, or grants execution rights.
The root must be protected by the existing operator and explicitly approved
for AutoRunner source (formally reviewed main, CI, Owner adoption); an MCP marker alone is
not that approval. A one-time protected unit configuration is separate.
"""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import sys

# Standalone protected entry, like the existing stable MCP launcher. No code
# is imported from the selected candidate until its tree has been checked.
if not __package__:
    if not sys.flags.isolated:
        raise SystemExit("AutoRunner release selector requires isolated Python")
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from devflow_mcp_stable_launcher import selection_revision
    from devflow_mcp_release_manager import (
        ReleaseError, read_marker, require_integrity, rollback_epoch, rollback_pending,
    )
else:
    from .devflow_mcp_stable_launcher import selection_revision
    from .devflow_mcp_release_manager import (
        ReleaseError, read_marker, require_integrity, rollback_epoch, rollback_pending,
    )


def _fixed_file(path: Path, name: str) -> Path:
    if not path.is_absolute() or path.name != name or not path.is_file() or path.resolve() != path:
        raise ValueError("invalid fixed runner path")
    return path


def select_runner(root: Path, fallback: Path, fallback_digest: str) -> tuple[Path, str]:
    """Reject the candidate rather than treating bad evidence as authorization.

    The original fixed runner is independently pinned and already accepted.
    It can keep maintenance (including the existing updater) available before
    any candidate attempt. Never retry the legacy runner after actual execution.
    """
    fallback = _fixed_file(fallback, "local_autorunner.py")
    if hashlib.sha256(fallback.read_bytes()).hexdigest() != fallback_digest:
        raise ValueError("fixed fallback integrity mismatch")
    if not root.is_absolute() or root.resolve() != root:
        raise ValueError("invalid protected release root")
    try:
        revision = selection_revision(root)
        epoch = rollback_epoch(root)
        if revision == "LEGACY" or rollback_pending(root):
            return fallback, "FIXED_FALLBACK"
        marker = read_marker(root)
        if marker is None:
            return fallback, "FIXED_FALLBACK"
        sha = marker["sha"]
        require_integrity(root, sha, marker["tree_sha256"])
        candidate = _fixed_file(root / "releases" / sha / "tools" / "local_autorunner.py",
                                "local_autorunner.py")
        if (selection_revision(root) != revision or rollback_epoch(root) != epoch
                or rollback_pending(root)):
            return fallback, "FIXED_FALLBACK"
        return candidate, "VERIFIED_RELEASE"
    except (ReleaseError, ValueError, OSError):
        # No candidate was attempted. Preserve the explicitly pinned original.
        return fallback, "FIXED_FALLBACK"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("release-root", "fallback", "state-dir", "runner-python"):
        p.add_argument("--" + name, type=Path, required=True)
    p.add_argument("--fallback-sha256", required=True)
    args = p.parse_args(argv)
    try:
        if (not args.state_dir.is_absolute() or not args.state_dir.is_dir()
                or not args.runner_python.is_absolute() or not args.runner_python.is_file()):
            raise ValueError("invalid fixed launcher parameters")
        runner, source = select_runner(args.release_root, args.fallback, args.fallback_sha256)
        version = " " + runner.parent.parent.name if source == "VERIFIED_RELEASE" else ""
        print("AutoRunner source: " + source + version, flush=True)
        # Preserve the existing fixed interpreter, state path, tick semantics,
        # systemd timeout, and runner-owned lock. No fallback after this boundary.
        os.chdir(runner.parent.parent)
        os.execv(str(args.runner_python), [str(args.runner_python), "-I", "-B",
                 str(runner), "tick", "--state-dir", str(args.state_dir)])
    except (ValueError, OSError):
        print("AutoRunner release selection/exec failed; no retry.", file=sys.stderr)
        return 3
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
