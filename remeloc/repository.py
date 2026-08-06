"""Repository discovery, configuration, and graph lifecycle helpers."""

from __future__ import annotations

import hashlib
import json
import os
import pickle
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional


class ReMeLocError(RuntimeError):
    """Actionable error raised by the engineering runtime."""


@dataclass(frozen=True)
class RepoLayout:
    root: Path

    @property
    def state_dir(self) -> Path:
        return self.root / ".remeloc"

    @property
    def database(self) -> Path:
        return self.state_dir / "memory.sqlite3"

    @property
    def graph(self) -> Path:
        return self.state_dir / "graph.pkl"

    @property
    def config(self) -> Path:
        return self.state_dir / "config.json"

    @property
    def logs(self) -> Path:
        return self.state_dir / "logs"

    @property
    def inbox(self) -> Path:
        return self.state_dir / "inbox" / "agent-tasks"

    @property
    def imports(self) -> Path:
        return self.state_dir / "imports" / "agent-tasks"

    def create(self) -> None:
        for path in (self.state_dir, self.logs, self.inbox, self.imports):
            path.mkdir(parents=True, exist_ok=True)


def git(
    root: Path,
    arguments: List[str],
    *,
    check: bool = True,
    text: bool = True,
) -> subprocess.CompletedProcess:
    result = subprocess.run(
        ["git", "-C", str(root)] + arguments,
        check=False,
        capture_output=True,
        text=text,
        encoding="utf-8" if text else None,
        errors="replace" if text else None,
    )
    if check and result.returncode != 0:
        stderr = result.stderr.strip() if text else "git command failed"
        raise ReMeLocError(f"git {' '.join(arguments)}: {stderr}")
    return result


def find_repo_root(start: Optional[Path] = None) -> Path:
    candidate = Path(start or os.getcwd()).resolve()
    result = git(candidate, ["rev-parse", "--show-toplevel"], check=False)
    if result.returncode != 0:
        raise ReMeLocError(f"not a Git repository: {candidate}")
    return Path(result.stdout.strip()).resolve()


def repo_fingerprint(root: Path) -> str:
    """Fingerprint a repository without depending on GitHub availability."""

    remote = git(root, ["config", "--get", "remote.origin.url"], check=False)
    origin = remote.stdout.strip() if remote.returncode == 0 else ""
    first = git(root, ["rev-list", "--max-parents=0", "HEAD"], check=False)
    initial_sha = first.stdout.splitlines()[0].strip() if first.stdout.strip() else ""
    identity = f"{origin or root.as_posix()}\n{initial_sha}"
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]


def default_config(root: Path) -> Dict[str, Any]:
    return {
        "schema_version": 1,
        "repo_fingerprint": repo_fingerprint(root),
        "runtime": {
            "python_executable": sys.executable,
        },
        "components": {
            "graph": True,
            "commit_index": True,
            "agent_tasks": True,
            "issue_pr": False,
            "plugin": True,
        },
        "agent_tasks": {
            "require_commit": True,
            "require_nonempty_patch": True,
            "require_success": True,
            "max_structural_per_task": 15,
        },
        "post_run": {
            "enabled": True,
            "trigger": "session.idle",
            "quiet": True,
            "require_new_commit": True,
        },
    }


def read_config(layout: RepoLayout) -> Dict[str, Any]:
    if not layout.config.exists():
        raise ReMeLocError(
            f"ReMeLoc is not initialized in {layout.root}; run remeloc init"
        )
    with layout.config.open(encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ReMeLocError(f"invalid ReMeLoc config object: {layout.config}")
    return payload


def write_config(layout: RepoLayout, config: Dict[str, Any]) -> None:
    layout.create()
    temporary = layout.config.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(config, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    temporary.replace(layout.config)


def build_and_save_graph(layout: RepoLayout) -> Dict[str, int]:
    """Build the original Python graph and persist it repository-locally."""

    from utils.graph.builder import build_graph

    graph = build_graph(str(layout.root))
    temporary = layout.graph.with_suffix(".tmp")
    with temporary.open("wb") as handle:
        pickle.dump(graph, handle)
    temporary.replace(layout.graph)
    return {"nodes": graph.number_of_nodes(), "edges": graph.number_of_edges()}


def load_graph(layout: RepoLayout) -> Any:
    if not layout.graph.exists():
        raise ReMeLocError("graph is not initialized; run remeloc init --graph")
    with layout.graph.open("rb") as handle:
        return pickle.load(handle)
