"""Repository discovery, configuration, and graph lifecycle helpers."""

from __future__ import annotations

import hashlib
import json
import os
import pickle
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import urlsplit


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
        ["git", "-C", str(root), *arguments],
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


def _canonical_remote(remote: str) -> str:
    """Normalize equivalent Git transports to one repository identity."""

    value = remote.strip().replace("\\", "/")
    scp_style = re.match(r"^(?:[^@/\s]+@)?([^:/\s]+):(.+)$", value)
    if scp_style and "://" not in value:
        host = scp_style.group(1).lower()
        path = scp_style.group(2)
        canonical = f"{host}/{path}"
    elif "://" in value:
        parsed = urlsplit(value)
        if parsed.hostname:
            canonical = f"{parsed.hostname.lower()}/{parsed.path.lstrip('/')}"
        else:
            canonical = f"local:{parsed.path}"
    else:
        try:
            canonical = "local:" + Path(value).expanduser().resolve().as_posix()
        except OSError:
            canonical = f"local:{value}"
    canonical = canonical.rstrip("/")
    if canonical.lower().endswith(".git"):
        canonical = canonical[:-4]
    return canonical


def repository_identity(root: Path) -> str:
    """Return a revision-independent repository identity when a remote exists."""

    remote = git(root, ["config", "--get", "remote.origin.url"], check=False)
    origin = remote.stdout.strip() if remote.returncode == 0 else ""
    if origin:
        return f"remote:{_canonical_remote(origin)}"
    first = git(root, ["rev-list", "--max-parents=0", "HEAD"], check=False)
    initial_sha = first.stdout.splitlines()[0].strip() if first.stdout.strip() else ""
    if initial_sha:
        return f"root:{initial_sha}"
    local_path = root.resolve().as_posix()
    if os.name == "nt":
        local_path = local_path.casefold()
    return f"path:{local_path}"


def legacy_repo_fingerprint(root: Path) -> str:
    """Compute the pre-v2 fingerprint solely for verified local migration."""

    remote = git(root, ["config", "--get", "remote.origin.url"], check=False)
    origin = remote.stdout.strip() if remote.returncode == 0 else ""
    first = git(root, ["rev-list", "--max-parents=0", "HEAD"], check=False)
    initial_sha = first.stdout.splitlines()[0].strip() if first.stdout.strip() else ""
    identity = f"{origin or root.as_posix()}\n{initial_sha}"
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]


def repositories_share_history(left: Path, right: Path) -> bool:
    """Verify repository lineage without requiring either remote to be present."""

    roots: List[set[str]] = []
    for candidate in (left, right):
        result = git(candidate, ["rev-list", "--max-parents=0", "HEAD"], check=False)
        if result.returncode != 0:
            return False
        roots.append(
            {line.strip() for line in result.stdout.splitlines() if line.strip()}
        )
    return bool(roots[0] and roots[1] and roots[0].intersection(roots[1]))


def repo_fingerprint(root: Path) -> str:
    """Fingerprint stable repository identity, never the checked-out revision."""

    return hashlib.sha256(repository_identity(root).encode("utf-8")).hexdigest()[:24]


def default_config(root: Path) -> Dict[str, Any]:
    return {
        "schema_version": 1,
        "repo_fingerprint": repo_fingerprint(root),
        "runtime": {"python_executable": sys.executable},
        "agent_hosts": ["opencode"],
        "components": {
            "graph": True,
            "commit_index": True,
            "agent_tasks": True,
            "issue_pr": False,
            "plugin": True,
        },
        "graph": {
            "schema_version": 3,
            "languages": ["python", "arkts", "typescript", "javascript"],
            "incremental_boundary": "file_content_hash",
        },
        "agent_tasks": {
            "require_commit": True,
            "require_nonempty_patch": True,
            "require_success": True,
            "max_structural_per_task": 5,
        },
        "post_run": {
            "enabled": True,
            "trigger": "session.idle",
            "quiet": True,
            "require_new_commit": True,
            "auto_validate": True,
            "max_structural_from_commits": 2,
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


def _save_graph(layout: RepoLayout, graph: Any) -> None:
    layout.create()
    temporary = layout.graph.with_suffix(".tmp")
    with temporary.open("wb") as handle:
        pickle.dump(graph, handle)
    temporary.replace(layout.graph)


def _graph_stats(graph: Any) -> Dict[str, Any]:
    parse_errors = [
        str(node)
        for node, attributes in graph.nodes(data=True)
        if attributes.get("type") == "file" and attributes.get("parse_error")
    ]
    recovered = [
        str(node)
        for node, attributes in graph.nodes(data=True)
        if attributes.get("type") == "file"
        and attributes.get("parse_quality") == "recovered"
    ]
    diagnostics = [
        str(node)
        for node, attributes in graph.nodes(data=True)
        if attributes.get("type") == "file" and attributes.get("raw_parse_error")
    ]
    return {
        "nodes": graph.number_of_nodes(),
        "edges": graph.number_of_edges(),
        "files": len(graph.graph.get("file_hashes") or {}),
        "languages": list(graph.graph.get("languages") or []),
        "parse_error_files": parse_errors,
        "recovered_parse_files": recovered,
        "raw_parse_diagnostic_files": diagnostics,
        "graph_schema_version": graph.graph.get("schema_version"),
    }


def build_and_save_graph(layout: RepoLayout) -> Dict[str, Any]:
    """Build the unified Python/ArkTS graph and persist it atomically."""

    from utils.graph.builder import build_graph

    graph = build_graph(str(layout.root))
    _save_graph(layout, graph)
    return _graph_stats(graph)


def update_and_save_graph(
    layout: RepoLayout, changed_paths: Sequence[str] = ()
) -> Dict[str, Any]:
    """Incrementally update dirty graph files and persist the result atomically."""

    from utils.graph.builder import build_graph, update_graph

    if layout.graph.exists():
        graph = load_graph(layout)
        graph, update = update_graph(str(layout.root), graph, changed_paths)
    else:
        graph = build_graph(str(layout.root))
        update = {
            "full_rebuild": True,
            "reason": "graph_missing",
            "files_reparsed": len(graph.graph.get("file_hashes") or {}),
            "files_removed": 0,
        }
    _save_graph(layout, graph)
    return {**_graph_stats(graph), **update}


def load_graph(layout: RepoLayout) -> Any:
    if not layout.graph.exists():
        raise ReMeLocError("graph is not initialized; run remeloc init --graph")
    with layout.graph.open("rb") as handle:
        return pickle.load(handle)
