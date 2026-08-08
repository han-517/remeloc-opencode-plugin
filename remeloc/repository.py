"""Repository discovery, configuration, and graph lifecycle helpers."""

from __future__ import annotations

import hashlib
import json
import os
import pickle
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence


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
    def graph_lock(self) -> Path:
        return self.state_dir / "graph.lock"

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
        "graph_update": {
            "debounce_ms": 750,
            "max_direct_files": 64,
            "max_affected_files": 256,
            "max_affected_ratio": 0.2,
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


@contextmanager
def graph_write_lock(
    layout: RepoLayout, timeout_seconds: float = 30.0
) -> Iterator[None]:
    """Serialize graph writers across OpenCode sessions and manual CLI calls."""

    layout.create()
    deadline = time.monotonic() + timeout_seconds
    descriptor: Optional[int] = None
    while descriptor is None:
        try:
            descriptor = os.open(
                layout.graph_lock,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
            )
        except FileExistsError as exc:
            try:
                age = time.time() - layout.graph_lock.stat().st_mtime
            except FileNotFoundError:
                continue
            if age > 300:
                layout.graph_lock.unlink(missing_ok=True)
                continue
            if time.monotonic() >= deadline:
                raise ReMeLocError(
                    f"timed out waiting for graph writer lock: {layout.graph_lock}"
                ) from exc
            time.sleep(0.05)
    try:
        os.write(descriptor, f"{os.getpid()}\n".encode("ascii"))
        yield
    finally:
        os.close(descriptor)
        layout.graph_lock.unlink(missing_ok=True)


def save_graph(layout: RepoLayout, graph: Any) -> None:
    """Atomically publish a complete graph snapshot."""

    temporary = layout.graph.with_suffix(".tmp")
    with temporary.open("wb") as handle:
        pickle.dump(graph, handle, protocol=pickle.HIGHEST_PROTOCOL)
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(layout.graph)


def _append_graph_log(layout: RepoLayout, payload: Dict[str, Any]) -> None:
    layout.logs.mkdir(parents=True, exist_ok=True)
    path = layout.logs / "graph-updates.jsonl"
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")


def build_and_save_graph(layout: RepoLayout) -> Dict[str, Any]:
    """Build and atomically persist the file-owned Python graph."""

    from utils.graph.builder import build_graph
    from utils.graph.incremental import GRAPH_INDEX_KEY

    with graph_write_lock(layout):
        previous_revision = 0
        if layout.graph.exists():
            try:
                previous = load_graph(layout)
                previous_index = getattr(previous, "graph", {}).get(GRAPH_INDEX_KEY, {})
                previous_revision = int(previous_index.get("revision", 0))
            except (AttributeError, EOFError, pickle.UnpicklingError, ValueError):
                previous_revision = 0
        graph = build_graph(str(layout.root))
        index = graph.graph.get(GRAPH_INDEX_KEY, {})
        index["revision"] = previous_revision + 1
        if previous_revision:
            index["last_update"] = {
                "reason": "full_rebuild",
                "direct_files": sorted(index.get("files", {})),
                "affected_files": sorted(index.get("files", {})),
            }
        save_graph(layout, graph)
        result = {
            "mode": "full",
            "revision": index.get("revision", 1),
            "nodes": graph.number_of_nodes(),
            "edges": graph.number_of_edges(),
            "files": len(index.get("files", {})),
            "stale_files": index.get("stale_files", []),
        }
        _append_graph_log(layout, {"event": "graph_build", **result})
        return result


def update_and_save_graph(
    layout: RepoLayout,
    *,
    changed_paths: Optional[Sequence[str]] = None,
    reason: str = "manual_sync",
    force_full: bool = False,
) -> Dict[str, Any]:
    """Reconcile working-tree Python files and publish one complete snapshot."""

    from utils.graph.incremental import update_graph

    settings = (
        read_config(layout).get("graph_update", {}) if layout.config.exists() else {}
    )
    max_direct_files = max(1, int(settings.get("max_direct_files", 64)))
    max_affected_files = max(1, int(settings.get("max_affected_files", 256)))
    max_affected_ratio = min(
        1.0, max(0.01, float(settings.get("max_affected_ratio", 0.2)))
    )

    with graph_write_lock(layout):
        graph = load_graph(layout)
        updated, result = update_graph(
            str(layout.root),
            graph,
            changed_paths=changed_paths,
            reason=reason,
            force_full=force_full,
            max_direct_files=max_direct_files,
            max_affected_files=max_affected_files,
            max_affected_ratio=max_affected_ratio,
        )
        payload = result.to_dict()
        if result.changed:
            save_graph(layout, updated)
        _append_graph_log(layout, {"event": "graph_update", **payload})
        return payload


def read_graph_status(layout: RepoLayout) -> Dict[str, Any]:
    from utils.graph.incremental import graph_status

    return graph_status(load_graph(layout), str(layout.root))


def load_graph(layout: RepoLayout) -> Any:
    if not layout.graph.exists():
        raise ReMeLocError("graph is not initialized; run remeloc init --graph")
    with layout.graph.open("rb") as handle:
        return pickle.load(handle)
