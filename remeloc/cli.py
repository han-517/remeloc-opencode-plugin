"""Command line interface used directly and by the OpenCode plugin."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List, Sequence

from remeloc.agent_tasks import (
    discover_agent_sessions,
    export_agent_session,
)
from remeloc.compiler import review_memory_build
from remeloc.initialize import (
    SUPPORTED_PLUGIN_HOSTS,
    VALID_COMPONENTS,
    initialize_repository,
)
from remeloc.post_run import run_post_run
from remeloc.repository import (
    ReMeLocError,
    RepoLayout,
    find_repo_root,
    load_graph,
    read_config,
    update_and_save_graph,
)
from remeloc.retrieval import (
    classify_current_task,
    commit_confirm,
    commit_expand,
    commit_search,
    get_experience,
    graph_node_source,
    graph_path_context,
    graph_relation_search,
    graph_search,
    graph_symbol_search,
    historical_case_search,
    memory_search,
)
from remeloc.store import MemoryStore
from remeloc.version import runtime_build_info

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
    init.add_argument(
        "--host",
        action="append",
        choices=(*SUPPORTED_PLUGIN_HOSTS, "both"),
        dest="hosts",
        help="plugin host to install: opencode, deveco, or both (default: opencode)",
    )
    init.add_argument(
        "--agent-session",
        action="append",
        nargs=2,
        metavar=("HOST", "SESSION_ID"),
        default=[],
        help="import a completed session from opencode or deveco",
    )
    init.add_argument(
        "--opencode-session", action="append", default=[], help=argparse.SUPPRESS
    )
    init.add_argument("--issue-pr-file", action="append", type=Path, default=[])
    init.add_argument("--commit-limit", type=int, default=5000)

    graph = sub.add_parser("graph-search")
    graph.add_argument("--query", required=True)
    graph.add_argument("--max-depth", type=int, default=2)
    graph.add_argument("--limit", type=int, default=5)

    symbol = sub.add_parser("graph-symbol-search")
    symbol.add_argument("--query", required=True)
    symbol.add_argument("--limit", type=int, default=10)

    path_context = sub.add_parser(
        "graph-path-context",
        help="return bounded structural context for exact repository paths",
    )
    path_context.add_argument(
        "--path",
        action="append",
        required=True,
        help="exact repository-relative POSIX path; repeat for multiple paths",
    )
    path_context.add_argument("--max-neighbors", type=int, default=3)
    path_context.add_argument("--max-facts", type=int, default=6)

    relation = sub.add_parser("graph-relation-search")
    relation.add_argument("--symbol", required=True)
    relation.add_argument("--max-depth", type=int, default=2)

    source = sub.add_parser("graph-node-source")
    source.add_argument("--node-id", required=True)
    source.add_argument("--max-lines", type=int, default=80)

    graph_update = sub.add_parser(
        "graph-update", help="incrementally update changed graph files"
    )
    graph_update.add_argument(
        "--path",
        action="append",
        default=[],
        help="changed repository path; repeat for multiple paths (omit to auto-detect)",
    )

    memory = sub.add_parser("memory-search")
    memory.add_argument("--query", required=True)
    memory.add_argument("--task-type")
    memory.add_argument("--subtype")
    memory.add_argument("--limit", type=int, default=8)

    commits = sub.add_parser("commit-search")
    commits.add_argument("--query", required=True)
    classify = sub.add_parser("classify-task")
    classify.add_argument("--problem-statement", required=True)
    classify.add_argument("--hints-text", default="")

    experience = sub.add_parser("get-experience")
    experience.add_argument("--query", required=True)
    experience.add_argument("--task-type", required=True)
    experience.add_argument("--subtype", required=True)

    history = sub.add_parser("historical-search")
    history.add_argument("--query", required=True)
    history.add_argument("--task-type")
    history.add_argument("--subtype")
    history.add_argument("--limit", type=int, default=3)
    history.add_argument("--include-patch", action="store_true")
    history.add_argument("--case-id", action="append", default=[])

    commits.add_argument("--session-id", required=True)
    commits.add_argument("--limit", type=int, default=8)

    expand = sub.add_parser("commit-expand")
    expand.add_argument("--sha", required=True)
    expand.add_argument("--session-id", required=True)

    confirm = sub.add_parser("commit-confirm")
    confirm.add_argument("--sha", required=True)
    confirm.add_argument("--session-id", required=True)

    post = sub.add_parser("post-run")
    post.add_argument("--session-file", required=True, type=Path)

    post.add_argument("--force", action="store_true")
    review = sub.add_parser(
        "memory-review", help="validate or reject one silent post-run candidate"
    )
    review.add_argument("--run-id", required=True)
    review.add_argument("--decision", required=True, choices=("validated", "rejected"))
    review.add_argument("--reviewer", required=True)
    review.add_argument("--reason", default="")
    rebuild = sub.add_parser("memory-rebuild")
    rebuild.add_argument("--session-file", required=True, type=Path)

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
        ("1", "graph", "build the repository code graph (Python/ArkTS/TypeScript)"),
        ("2", "commit-index", "index commit messages and paths only"),
        ("3", "agent-tasks", "select completed agent tasks to convert"),
        ("4", "issue-pr", "import available issue/PR case exports"),
        ("5", "plugin", "install the project-level agent plugin"),
    ]
    print("Select init components (comma-separated; Enter = 1,2,3,5):", file=sys.stderr)
    for number, _, description in options:
        print(f"  {number}. {description}", file=sys.stderr)
    raw = input("> ").strip() or "1,2,3,5"
    chosen = {part.strip() for part in raw.split(",")}
    return [name for number, name, _ in options if number in chosen or name in chosen]


def _write_session_import(layout: RepoLayout, host: str, session_id: str) -> Path:
    payload = export_agent_session(layout.root, session_id, host=host)
    path = layout.imports / f"{host}-{session_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    wrapper = {
        "schema_version": 1,
        "export": payload,
        "capture": {"session_id": session_id, "agent_host": host},
    }
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(wrapper, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    temporary.replace(path)
    return path


def _interactive_agent_tasks(layout: RepoLayout, hosts: Sequence[str]) -> List[Path]:
    local = sorted(layout.inbox.glob("*.json")) + sorted(layout.imports.glob("*.json"))
    sessions: List[tuple[str, Dict[str, Any]]] = []
    for host in hosts:
        sessions.extend(
            (host, session)
            for session in discover_agent_sessions(layout.root, host=host)
        )
    if not local and not sessions:
        print(
            "No local captures or agent-host sessions were discovered.", file=sys.stderr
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
    for host, session in sessions:
        choices.append(("session", (host, str(session.get("id")))))
        title = session.get("title") or session.get("id")
        updated = (session.get("time") or {}).get("updated", "")
        summary = session.get("summary") or {}
        print(
            f"  {len(choices)}. [{host}] {title} | updated={updated} | files={summary.get('files', '?')}",
            file=sys.stderr,
        )
    raw = input("> ").strip()
    if not raw:
        return []
    selected: List[Path] = []
    for token in raw.split(","):
        index = int(token.strip()) - 1
        kind, value = choices[index]
        if kind == "file":
            selected.append(value)
        else:
            selected.append(_write_session_import(layout, value[0], value[1]))
    return selected


def _run_init(args: argparse.Namespace, layout: RepoLayout) -> Dict[str, Any]:
    requested_hosts = list(dict.fromkeys(args.hosts or ["opencode"]))
    hosts = (
        list(SUPPORTED_PLUGIN_HOSTS) if "both" in requested_hosts else requested_hosts
    )
    if args.components:
        components = _parse_components(args.components)
    elif args.non_interactive:
        components = list(DEFAULT_COMPONENTS)
    else:
        components = _interactive_components()

    task_files = [path.resolve() for path in args.agent_task]
    task_files.extend(
        _write_session_import(layout, "opencode", session_id)
        for session_id in args.opencode_session
    )
    invalid_session_hosts = {
        host for host, _ in args.agent_session if host not in SUPPORTED_PLUGIN_HOSTS
    }
    if invalid_session_hosts:
        raise ReMeLocError(
            "unsupported agent session hosts: "
            + ", ".join(sorted(invalid_session_hosts))
        )
    task_files.extend(
        _write_session_import(layout, host, session_id)
        for host, session_id in args.agent_session
    )
    if "agent-tasks" in components and not args.non_interactive and not task_files:
        layout.create()
        task_files.extend(_interactive_agent_tasks(layout, hosts))
    return initialize_repository(
        layout,
        components=components,
        agent_task_files=task_files,
        issue_pr_files=args.issue_pr_file,
        commit_limit=args.commit_limit,
        plugin_hosts=hosts,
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
    graph_status: Dict[str, Any] = {"exists": layout.graph.exists()}
    if layout.graph.exists():
        graph = load_graph(layout)
        graph_status.update(
            {
                "schema_version": graph.graph.get("schema_version"),
                "languages": graph.graph.get("languages") or [],
                "files": len(graph.graph.get("file_hashes") or {}),
                "parse_error_files": [
                    str(node)
                    for node, attributes in graph.nodes(data=True)
                    if attributes.get("type") == "file"
                    and attributes.get("parse_error")
                ],
                "recovered_parse_files": [
                    str(node)
                    for node, attributes in graph.nodes(data=True)
                    if attributes.get("type") == "file"
                    and attributes.get("parse_quality") == "recovered"
                ],
                "raw_parse_diagnostic_files": [
                    str(node)
                    for node, attributes in graph.nodes(data=True)
                    if attributes.get("type") == "file"
                    and attributes.get("raw_parse_error")
                ],
            }
        )
    return {
        "root": str(layout.root),
        "config": config,
        "runtime": runtime_build_info(),
        "graph_exists": layout.graph.exists(),
        "graph": graph_status,
        "counts": counts,
    }


def run(arguments: Sequence[str] = ()) -> Dict[str, Any]:
    args = _parser().parse_args(list(arguments) if arguments else None)
    layout = _layout(args.repo or Path.cwd())
    if args.command == "init":
        return _run_init(args, layout)
    if args.command == "graph-search":
        return graph_search(
            layout, args.query, max_depth=args.max_depth, max_results=args.limit
        )
    if args.command == "graph-update":
        return update_and_save_graph(layout, args.path)
    if args.command == "memory-search":
        return memory_search(
            layout,
            args.query,
            task_type=args.task_type,
            subtype=args.subtype,
            limit=args.limit,
        )
    if args.command == "graph-symbol-search":
        return graph_symbol_search(layout, args.query, max_results=args.limit)
    if args.command == "graph-path-context":
        return graph_path_context(
            layout,
            args.path,
            max_neighbors=args.max_neighbors,
            max_facts=args.max_facts,
        )
    if args.command == "graph-relation-search":
        return graph_relation_search(layout, args.symbol, max_depth=args.max_depth)
    if args.command == "graph-node-source":
        return graph_node_source(layout, args.node_id, max_lines=args.max_lines)
    if args.command == "classify-task":
        return classify_current_task(args.problem_statement, args.hints_text)
    if args.command == "get-experience":
        return get_experience(
            layout,
            args.query,
            task_type=args.task_type,
            subtype=args.subtype,
        )
    if args.command == "historical-search":
        return historical_case_search(
            layout,
            args.query,
            task_type=args.task_type,
            subtype=args.subtype,
            limit=args.limit,
            include_patch=args.include_patch,
            case_ids=args.case_id,
        )
    if args.command == "commit-search":
        return commit_search(layout, args.query, args.session_id, limit=args.limit)
    if args.command == "commit-expand":
        return commit_expand(layout, args.sha, args.session_id)
    if args.command == "commit-confirm":
        return commit_confirm(layout, args.sha, args.session_id)
    if args.command == "post-run":
        return run_post_run(layout, args.session_file.resolve(), force=args.force)
    if args.command == "memory-rebuild":
        return run_post_run(layout, args.session_file.resolve(), force=True)
    if args.command == "memory-review":
        store = MemoryStore(layout.database)
        store.initialize()
        return review_memory_build(
            store=store,
            run_id=args.run_id,
            decision=args.decision,
            reviewer=args.reviewer,
            reason=args.reason,
        )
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
