"""Utilities for collecting repository diffs from benchmark worktrees."""

from __future__ import annotations

import subprocess
from pathlib import Path


def _run_git(
    repo_path: Path,
    *args: str,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo_path,
        check=check,
        text=True,
        capture_output=True,
    )


def collect_worktree_diff(repo_path: str | Path) -> str:
    """Return tracked changes plus untracked file additions as a unified diff.

    ``git diff`` omits untracked files, which makes new-file feature requests look
    like empty patches. This helper appends a ``git diff --no-index`` patch for
    each untracked file reported by ``git status --short``. Untracked directories
    are intentionally skipped to avoid accidentally capturing generated trees.
    """
    root = Path(repo_path).resolve()
    parts: list[str] = []

    tracked = _run_git(root, "diff").stdout
    if tracked:
        parts.append(tracked.rstrip("\n"))

    status = _run_git(root, "status", "--short").stdout
    for line in status.splitlines():
        if not line.startswith("?? "):
            continue
        rel_path = line[3:].strip()
        if not rel_path:
            continue
        candidate = root / rel_path
        if not candidate.is_file():
            continue
        diff = _run_git(
            root,
            "diff",
            "--no-index",
            "--",
            "/dev/null",
            rel_path,
            check=False,
        )
        if diff.stdout:
            parts.append(diff.stdout.rstrip("\n"))

    return "\n".join(parts) + ("\n" if parts else "")
