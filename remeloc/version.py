"""Runtime version and reproducible build identification."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Dict

from remeloc import __version__

MEMORY_PIPELINE_VERSION = "2"


def runtime_build_id() -> str:
    """Identify the installed runtime by the code that affects memory builds."""

    package = Path(__file__).resolve().parent
    paths = [
        package / "agent_tasks.py",
        package / "assets" / "remeloc.ts",
        package / "compiler.py",
        package / "post_run.py",
        package / "store.py",
    ]
    digest = hashlib.sha256()
    for path in paths:
        digest.update(path.relative_to(package).as_posix().encode("utf-8"))
        digest.update(b"\0")
        try:
            digest.update(path.read_bytes())
        except OSError:
            digest.update(b"missing")
        digest.update(b"\0")
    return digest.hexdigest()[:16]


def runtime_build_info() -> Dict[str, Any]:
    return {
        "package_version": __version__,
        "memory_pipeline_version": MEMORY_PIPELINE_VERSION,
        "build_id": runtime_build_id(),
    }
