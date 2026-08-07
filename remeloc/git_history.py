"""Git commit candidate indexing and lazy evidence expansion."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

from remeloc.models import HistoricalCase
from remeloc.repository import git

FIELD = "\x1f"
RECORD = "\x1e"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def scan_commit_candidates(root: Path, limit: int = 5000) -> List[Dict[str, Any]]:
    """Read metadata and touched paths only; do not create experience."""

    pretty = RECORD + FIELD.join(["%H", "%aI", "%an <%ae>", "%s", "%b", "%P"])
    result = git(
        root,
        [
            "log",
            f"--max-count={limit}",
            f"--pretty=format:{pretty}",
            "--name-only",
            "--no-renames",
        ],
    )
    commits: List[Dict[str, Any]] = []
    for raw_record in str(result.stdout).split(RECORD):
        record = raw_record.strip("\r\n")
        if not record:
            continue
        fields = record.split(FIELD)
        if len(fields) < 6:
            continue
        sha, authored_at, author, subject = fields[:4]
        body = FIELD.join(fields[4:-1]).strip()
        tail = fields[-1].splitlines()
        parents = tail[0].split() if tail else []
        files = sorted({line.strip() for line in tail[1:] if line.strip()})
        commits.append(
            {
                "sha": sha,
                "authored_at": authored_at,
                "author": author,
                "subject": subject,
                "body": body,
                "files": files,
                "parents": parents,
            }
        )
    return commits


def commit_patch(root: Path, sha: str) -> str:
    """Load the full patch only after a current task explicitly uses a commit."""

    result = git(
        root,
        ["show", "--format=fuller", "--find-renames", "--find-copies", sha],
    )
    return str(result.stdout)


def commit_to_case(
    *,
    root: Path,
    repo_fingerprint: str,
    candidate: Dict[str, Any],
    session_id: str,
    task_text: str,
    task_type: str = "feature_request",
    subtype: str = "general",
    verification_status: str = "draft",
) -> HistoricalCase:
    """Convert an actually-used commit to paper-compatible case evidence."""

    sha = str(candidate["sha"])
    patch = commit_patch(root, sha)
    digest = hashlib.sha256(f"commit:{sha}".encode("utf-8")).hexdigest()[:20]
    return HistoricalCase(
        case_id=f"commit:{digest}",
        source_type="commit",
        repo_fingerprint=repo_fingerprint,
        created_at=str(candidate.get("authored_at") or utc_now()),
        task_text=task_text or str(candidate.get("subject", "")),
        title=str(candidate.get("subject", "")),
        description=str(candidate.get("body", "")),
        task_type=task_type,
        subtype=subtype,
        changed_files=list(candidate.get("files", [])),
        patch_surface=list(candidate.get("files", [])),
        patch=patch,
        commit_shas=[sha],
        source_session_id=session_id,
        evidence_quality=0.9 if verification_status == "verified" else 0.75,
        verification_status=verification_status,
    )
