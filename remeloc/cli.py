"""Command line interface used directly and by the OpenCode plugin."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Sequence

from remeloc.agent_tasks import discover_opencode_sessions, export_opencode_session
from remeloc.initialize import VALID_COMPONENTS, initialize_repository
from remeloc.post_run import run_post_run
from remeloc.repository import (
    ReMeLocError,
    RepoLayout,
    build_and_save_graph,
    find_repo_root,
    read_config,
    read_graph_status,
    update_and_save_graph,
)
from remeloc.retrieval import (
    classify_task_details,
    evidence_expand,
    evidence_search,
    graph_relation_search,
    graph_symbol_search,
    memory_get,
)

DEFAULT_COMPONENTS = ["graph", "commit-index", "agent-tasks", "plugin"]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="remeloc")
    parser.add_argument("--repo", type=Path, help="Git repository root")
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser(
        "init", help="initialize selected repository-memory components"
    )
    init.add_argument(
        "--components",
        help="comma-separated: graph,commit-index,agent-tasks,issue-pr,plugin",
    )
    init.add_argument("--non-interactive", action="store_true")
    init.add_argument("--agent-task", action="append", type=Path, default=[])
    init.add_argument("--opencode-session", action="append", default=[])
    init.add_argument("--issue-pr-file", action="append", type=Path, default=[])
    init.add_argument("--commit-limit", type=int, default=5000)

    classify = sub.add_parser("classify-task")
    classify.add_argument("--task", required=True)

    memory = sub.add_parser("memory-get")
    memory.add_argument("--task-type", required=True)
    memory.add_argument("--subtype", required=True)
    memory.add_argument("--include-drafts", action="store_true")

    evidence = sub.add_parser("evidence-search")
    evidence.add_argument("--query", required=True)
    evidence.add_argument("--session-id", required=True)
    evidence.add_argument("--sources", default="issue_pr,agent_task,commit")
    evidence.add_argument("--task-type")
    evidence.add_argument("--subtype")
    evidence.add_argument("--limit", type=int, default=8)
    evidence.add_argument("--include-drafts", action="store_true")

    expand = sub.add_parser("evidence-expand")
    expand.add_argument("--evidence-id", required=True)
    expand.add_argument("--session-id", required=True)
    expand.add_argument("--max-chars", type=int, default=60000)

    symbol = sub.add_parser("graph-symbol-search")
    symbol.add_argument("--query", required=True)
    symbol.add_argument("--limit", type=int, default=8)
    symbol.add_argument("--include-drafts", action="store_true")

    relation = sub.add_parser("graph-relation-search")
    relation.add_argument("--node-id", required=True)
    relation.add_argument("--max-depth", type=int, default=2)
    relation.add_argument("--max-children", type=int, default=8)
    relation.add_argument(
        "--relations",
        default="invokes,invoked,contains,contained,imports",
    )
    relation.add_argument("--max-chars", type=int, default=20000)
    relation.add_argument("--include-drafts", action="store_true")

    graph_update = sub.add_parser("graph-update")
    graph_update.add_argument(
        "--path",
        action="append",
        default=[],
        help="changed repository-relative or absolute Python path",
    )
    graph_update.add_argument("--reason", default="file_watcher")

    graph_sync = sub.add_parser("graph-sync")
    graph_sync.add_argument("--reason", default="manual_sync")

    sub.add_parser("graph-rebuild")
    sub.add_parser("graph-status")

    post = sub.add_parser("post-run")
    post.add_argument("--session-file", required=True, type=Path)

    sub.add_parser("status")
    return parser


def _layout(value: Path) -> RepoLayout:
    return RepoLayout(find_repo_root(value))


def _parse_components(value: str) -> List[str]:
    components = [part.strip() for part in value.split(",") if part.strip()]
    unknown = set(components) - VALID_COMPONENTS
    if unknown:
        raise ReMeLocError(f"unknown components: {', '.join(sorted(unknown))}")
    return components


def _interactive_components() -> List[str]:
    options = [
        ("1", "graph", "build the original repository code graph"),
        ("2", "commit-index", "index commit messages and paths only"),
        ("3", "agent-tasks", "select completed agent tasks to convert"),
        ("4", "issue-pr", "import available issue/PR case exports"),
        ("5", "plugin", "install the project-level OpenCode plugin"),
    ]
    print("Select init components (comma-separated; Enter = 1,2,3,5):", file=sys.stderr)
    for number, _, description in options:
        print(f"  {number}. {description}", file=sys.stderr)
    raw = input("> ").strip() or "1,2,3,5"
    chosen = {part.strip() for part in raw.split(",")}
    return [name for number, name, _ in options if number in chosen or name in chosen]


def _write_session_import(layout: RepoLayout, session_id: str) -> Path:
    payload = export_opencode_session(layout.root, session_id)
    path = layout.imports / f"opencode-{session_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    wrapper = {
        "schema_version": 1,
        "export": payload,
        "capture": {"session_id": session_id},
    }
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(wrapper, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    temporary.replace(path)
    return path


def _interactive_agent_tasks(layout: RepoLayout) -> List[Path]:
    local = sorted(layout.inbox.glob("*.json")) + sorted(layout.imports.glob("*.json"))
    sessions = discover_opencode_sessions(layout.root)
    if not local and not sessions:
        print(
            "No local captures or OpenCode sessions were discovered.", file=sys.stderr
        )
        return []
    choices: List[Any] = []
    print(
        "Select agent tasks to initialize (comma-separated; Enter = none):",
        file=sys.stderr,
    )
    for path in local:
        choices.append(("file", path))
        print(f"  {len(choices)}. [capture] {path.name}", file=sys.stderr)
    for session in sessions:
        choices.append(("session", str(session.get("id"))))
        title = session.get("title") or session.get("id")
        updated = (session.get("time") or {}).get("updated", "")
        summary = session.get("summary") or {}
        print(
            f"  {len(choices)}. [OpenCode] {title} | updated={updated} | files={summary.get('files', '?')}",
            file=sys.stderr,
        )
    raw = input("> ").strip()
    if not raw:
        return []
    selected: List[Path] = []
    for token in raw.split(","):
        index = int(token.strip()) - 1
        kind, value = choices[index]
        selected.append(
            value if kind == "file" else _write_session_import(layout, value)
        )
    return selected


def _run_init(args: argparse.Namespace, layout: RepoLayout) -> Dict[str, Any]:
    if args.components:
        components = _parse_components(args.components)
    elif args.non_interactive:
        components = list(DEFAULT_COMPONENTS)
    else:
        components = _interactive_components()

    task_files = [path.resolve() for path in args.agent_task]
    task_files.extend(
        _write_session_import(layout, session_id)
        for session_id in args.opencode_session
    )
    if "agent-tasks" in components and not args.non_interactive and not task_files:
        layout.create()
        task_files.extend(_interactive_agent_tasks(layout))
    return initialize_repository(
        layout,
        components=components,
        agent_task_files=task_files,
        issue_pr_files=args.issue_pr_file,
        commit_limit=args.commit_limit,
    )


def _status(layout: RepoLayout) -> Dict[str, Any]:
    config = read_config(layout)
    with sqlite3.connect(str(layout.database)) as connection:
        counts = {
            table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in (
                "commit_candidates",
                "historical_cases",
                "historical_memories",
                "structural_memories",
                "imported_agent_tasks",
                "memory_build_runs",
            )
        }
    return {
        "root": str(layout.root),
        "config": config,
        "graph_exists": layout.graph.exists(),
        "graph_status": read_graph_status(layout) if layout.graph.exists() else None,
        "counts": counts,
    }


def run(arguments: Sequence[str] = ()) -> Dict[str, Any]:
    args = _parser().parse_args(list(arguments) if arguments else None)
    layout = _layout(args.repo or Path.cwd())
    if args.command == "init":
        return _run_init(args, layout)
    if args.command == "classify-task":
        return classify_task_details(args.task)
    if args.command == "memory-get":
        return memory_get(
            layout,
            args.task_type,
            args.subtype,
            include_drafts=args.include_drafts,
        )
    if args.command == "evidence-search":
        return evidence_search(
            layout,
            args.query,
            args.session_id,
            source_types=[
                item.strip() for item in args.sources.split(",") if item.strip()
            ],
            task_type=args.task_type,
            subtype=args.subtype,
            limit=args.limit,
            include_drafts=args.include_drafts,
        )
    if args.command == "evidence-expand":
        return evidence_expand(
            layout,
            args.evidence_id,
            args.session_id,
            max_chars=args.max_chars,
        )
    if args.command == "graph-symbol-search":
        return graph_symbol_search(
            layout,
            args.query,
            limit=args.limit,
            include_drafts=args.include_drafts,
        )
    if args.command == "graph-relation-search":
        return graph_relation_search(
            layout,
            args.node_id,
            max_depth=args.max_depth,
            max_children=args.max_children,
            relations=[
                item.strip() for item in args.relations.split(",") if item.strip()
            ],
            max_chars=args.max_chars,
            include_drafts=args.include_drafts,
        )
    if args.command == "graph-update":
        return update_and_save_graph(
            layout, changed_paths=args.path, reason=args.reason
        )
    if args.command == "graph-sync":
        return update_and_save_graph(layout, reason=args.reason)
    if args.command == "graph-rebuild":
        return build_and_save_graph(layout)
    if args.command == "graph-status":
        return read_graph_status(layout)
    if args.command == "post-run":
        return run_post_run(layout, args.session_file.resolve())
    if args.command == "status":
        return _status(layout)
    raise AssertionError(args.command)


def main() -> None:
    try:
        result = run()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if result.get("ok") is False:
            raise SystemExit(1)
    except (ReMeLocError, FileNotFoundError, ValueError, IndexError) as error:
        print(
            json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False),
            file=sys.stderr,
        )
        raise SystemExit(2) from error


if __name__ == "__main__":
    main()
