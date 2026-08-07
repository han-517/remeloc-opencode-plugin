#!/usr/bin/env python3
"""Run a small paired OpenCode/ReMeLoc evaluation on real pydicom issues.

The script intentionally uses only the issue text during inference.  SWE-bench's
gold patch and test patch are kept in the controller process and are applied
only after the OpenCode session has become idle and ReMeLoc post-run has
finished.

This is a focused, native-macOS pilot rather than the official Docker harness.
It evaluates the exact FAIL_TO_PASS and PASS_TO_PASS nodes from SWE-bench Lite.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Iterable

INSTANCES = (
    {
        "instance_id": "pydicom__pydicom-1139",
        "issue": "https://github.com/pydicom/pydicom/issues/1103",
        "source_file": "pydicom/valuerep.py",
        "visible_test": "pydicom/tests/test_valuerep.py",
        "commit_message": "Fix SWE-bench pydicom issue 1103",
    },
    {
        "instance_id": "pydicom__pydicom-1256",
        "issue": "https://github.com/pydicom/pydicom/issues/1254",
        "source_file": "pydicom/jsonrep.py",
        "visible_test": "pydicom/tests/test_json.py",
        "commit_message": "Fix SWE-bench pydicom issue 1254",
    },
    {
        "instance_id": "pydicom__pydicom-1694",
        "issue": "https://github.com/pydicom/pydicom/issues/1693",
        "source_file": "pydicom/dataset.py",
        "visible_test": "pydicom/tests/test_json.py",
        "commit_message": "Fix SWE-bench pydicom issue 1693",
    },
)

MODEL = {"providerID": "minimax-cn-coding-plan", "modelID": "MiniMax-M3"}
DATASET_ROWS = (
    "https://datasets-server.huggingface.co/rows?"
    "dataset=SWE-bench%2FSWE-bench_Lite&config=default&split=dev&offset=0&length=100"
)


def log(message: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}", flush=True)


def run(
    args: Iterable[str],
    *,
    cwd: Path | None = None,
    check: bool = True,
    env: dict[str, str] | None = None,
    timeout: int | None = None,
) -> subprocess.CompletedProcess[str]:
    command = [str(part) for part in args]
    completed = subprocess.run(
        command,
        cwd=cwd,
        check=False,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
        timeout=timeout,
    )
    if check and completed.returncode:
        raise RuntimeError(
            f"command failed ({completed.returncode}): {' '.join(command)}\n"
            f"{completed.stdout}"
        )
    return completed


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def fetch_instances() -> dict[str, dict[str, Any]]:
    with urllib.request.urlopen(DATASET_ROWS, timeout=60) as response:
        payload = json.load(response)
    wanted = {item["instance_id"] for item in INSTANCES}
    rows: dict[str, dict[str, Any]] = {}
    for wrapper in payload["rows"]:
        row = wrapper["row"]
        if row["instance_id"] in wanted:
            rows[row["instance_id"]] = row
    missing = wanted - rows.keys()
    if missing:
        raise RuntimeError(f"dataset rows not found: {sorted(missing)}")
    return rows


def clone_at(repo: Path, base_commit: str, mirror: Path) -> None:
    run(
        [
            "git",
            "clone",
            "--quiet",
            "--no-tags",
            "--no-hardlinks",
            str(mirror),
            str(repo),
        ]
    )
    run(
        [
            "git",
            "remote",
            "set-url",
            "origin",
            "https://github.com/pydicom/pydicom.git",
        ],
        cwd=repo,
    )
    run(["git", "checkout", "--quiet", "--detach", base_commit], cwd=repo)
    refs = run(
        ["git", "for-each-ref", "--format=%(refname)"], cwd=repo
    ).stdout.splitlines()
    for ref in refs:
        run(["git", "update-ref", "-d", ref], cwd=repo)
    run(
        ["git", "reflog", "expire", "--expire=now", "--all"],
        cwd=repo,
    )
    remaining_refs = run(
        ["git", "for-each-ref", "--format=%(refname)"], cwd=repo
    ).stdout.splitlines()
    if remaining_refs:
        raise RuntimeError(f"future refs remain after isolation: {remaining_refs}")
    run(["git", "config", "user.name", "ReMeLoc SWE-bench Pilot"], cwd=repo)
    run(["git", "config", "user.email", "remeloc-eval@example.invalid"], cwd=repo)


def install_test_environment(repo: Path) -> Path:
    python = repo / ".venv" / "bin" / "python"
    run(["uv", "venv", "--python", "3.10", ".venv"], cwd=repo)
    run(
        [
            "uv",
            "pip",
            "install",
            "--python",
            str(python),
            "pytest==7.4.4",
            "numpy==1.23.5",
            "setuptools==68.2.2",
            "-e",
            ".",
        ],
        cwd=repo,
        timeout=600,
    )
    return python


def sqlite_backup(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(source) as source_db, sqlite3.connect(target) as target_db:
        source_db.backup(target_db)


def remeloc(plugin_python: Path, repo: Path, *args: str) -> dict[str, Any]:
    completed = run(
        [str(plugin_python), "-m", "remeloc.cli", "--repo", str(repo), *args],
        cwd=repo,
    )
    return json.loads(completed.stdout)


def configure_opencode(repo: Path, metadata: dict[str, str], treatment: bool) -> None:
    source_file = metadata["source_file"]
    test_file = metadata["visible_test"]
    permission: dict[str, Any] = {
        "*": "deny",
        "read": "allow",
        "glob": "allow",
        "grep": "allow",
        "edit": "allow",
        "lsp": "allow",
        "bash": {
            "*": "deny",
            "ls*": "allow",
            "pwd": "allow",
            "grep*": "allow",
            "head*": "allow",
            "wc*": "allow",
            "git status*": "allow",
            "git status* && git diff*": "allow",
            "git diff*": "allow",
            "git log*": "allow",
            "git log* | head*": "allow",
            "git log* | wc*": "allow",
            "git show*": "allow",
            "git branch -a": "allow",
            "git tag --contains*": "allow",
            f"git add {source_file}": "allow",
            f"git add -- {source_file}": "allow",
            "git commit -m *": "allow",
            f".venv/bin/python -m pytest -q {test_file}*": "allow",
        },
    }
    if treatment:
        permission["remeloc_*"] = "allow"
    write_json(
        repo / "opencode.json",
        {"$schema": "https://opencode.ai/config.json", "permission": permission},
    )


def api(
    base_url: str,
    method: str,
    path: str,
    *,
    directory: Path,
    body: dict[str, Any] | None = None,
    timeout: int = 60,
) -> Any:
    separator = "&" if "?" in path else "?"
    url = f"{base_url}{path}{separator}{urllib.parse.urlencode({'directory': str(directory)})}"
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read()
    if not raw:
        return None
    return json.loads(raw)


@contextlib.contextmanager
def opencode_server(repo: Path, plugin_python: Path | None, log_path: Path):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    environment = os.environ.copy()
    environment.pop("OPENCODE_SERVER_PASSWORD", None)
    environment.pop("OPENCODE_SERVER_USERNAME", None)
    environment["OPENCODE_DISABLE_MODELS_FETCH"] = "1"
    environment["UV_NO_SYNC"] = "1"
    if plugin_python is not None:
        environment["REMELOC_PYTHON"] = str(plugin_python)
    else:
        environment.pop("REMELOC_PYTHON", None)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    stream = log_path.open("w", encoding="utf-8")
    process = subprocess.Popen(
        [
            "opencode",
            "serve",
            "--hostname",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=repo,
        env=environment,
        stdout=stream,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.time() + 90
        while time.time() < deadline:
            if process.poll() is not None:
                raise RuntimeError(f"OpenCode exited early; see {log_path}")
            try:
                api(base_url, "GET", "/experimental/tool/ids", directory=repo)
                break
            except Exception:
                time.sleep(0.5)
        else:
            raise RuntimeError(f"OpenCode did not start; see {log_path}")
        yield base_url
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=10)
        stream.close()


def unwrap(value: Any) -> Any:
    if isinstance(value, dict) and "data" in value:
        return value["data"]
    return value


def build_prompt(row: dict[str, Any], metadata: dict[str, str], treatment: bool) -> str:
    memory_instruction = ""
    if treatment:
        memory_instruction = """
Before editing, use the restored ReMeLoc workflow deliberately:
1. Call remeloc_classify_task with the issue, then pass its taskType/subtype to remeloc_memory_get.
2. If the compiled memory is absent or needs evidence, call remeloc_evidence_search with the issue and a concise historical query.
3. If a returned issue/PR, Agent Task, or commit is relevant, call remeloc_evidence_expand with its exact evidenceID; do not expand unrelated evidence.
4. Call remeloc_graph_symbol_search using a concrete file/class/function from your localization.
5. Select an exact nodeID and call remeloc_graph_relation_search before editing.
6. Use OpenCode Read to verify the current source at that node.
Treat memory as evidence, not as an answer, and verify it against the current checkout.
"""
    return f"""Resolve the following real GitHub issue in this checkout.

Issue: {metadata["issue"]}

{row["problem_statement"]}

{memory_instruction}
Requirements:
- Work only from the issue and repository state; do not use the network.
- Change production code only. Do not edit or add tests, configuration, or evaluation files.
- Inspect relevant current code and history, make the smallest correct fix, and preserve compatibility.
- Run `.venv/bin/python -m pytest -q {metadata["visible_test"]}`.
- Inspect git diff and status.
- Stage exactly `{metadata["source_file"]}` and commit with message `{metadata["commit_message"]}`.
- Do not stage `.remeloc`, `.opencode`, or `opencode.json`.
- Do not stop until the commit succeeds. In the final response summarize evidence used, code changed, test result, and commit SHA.
"""


def wait_for_idle(base_url: str, repo: Path, session_id: str, timeout: int) -> None:
    deadline = time.time() + timeout
    saw_busy = False
    while time.time() < deadline:
        status = unwrap(api(base_url, "GET", "/session/status", directory=repo)) or {}
        current = status.get(session_id)
        if current is not None:
            saw_busy = True
        elif saw_busy:
            return
        time.sleep(2)
    raise TimeoutError(f"OpenCode session {session_id} did not become idle")


def memory_build_status(database: Path, session_id: str) -> str | None:
    if not database.exists():
        return None
    with sqlite3.connect(database) as connection:
        row = connection.execute(
            "SELECT status FROM memory_build_runs WHERE session_id = ? "
            "ORDER BY started_at DESC LIMIT 1",
            (session_id,),
        ).fetchone()
    return None if row is None else str(row[0])


def run_agent(
    repo: Path,
    row: dict[str, Any],
    metadata: dict[str, str],
    treatment: bool,
    plugin_python: Path,
    artifact_dir: Path,
    timeout: int,
) -> dict[str, Any]:
    artifact_dir.mkdir(parents=True, exist_ok=True)
    configure_opencode(repo, metadata, treatment)
    prompt = build_prompt(row, metadata, treatment)
    (artifact_dir / "prompt.txt").write_text(prompt, encoding="utf-8")
    with opencode_server(
        repo,
        plugin_python if treatment else None,
        artifact_dir / "opencode-server.log",
    ) as base_url:
        tools = unwrap(api(base_url, "GET", "/experimental/tool/ids", directory=repo))
        write_json(artifact_dir / "tool-ids.json", tools)
        expected = {
            "remeloc_classify_task",
            "remeloc_memory_get",
            "remeloc_evidence_search",
            "remeloc_evidence_expand",
            "remeloc_graph_symbol_search",
            "remeloc_graph_relation_search",
        }
        present = expected.intersection(set(tools))
        if treatment and present != expected:
            raise RuntimeError(f"missing ReMeLoc tools: {sorted(expected - present)}")
        if not treatment and present:
            raise RuntimeError(f"baseline unexpectedly loaded ReMeLoc tools: {present}")
        session = unwrap(
            api(
                base_url,
                "POST",
                "/session",
                directory=repo,
                body={
                    "title": f"{metadata['instance_id']} {'remeloc' if treatment else 'baseline'}"
                },
            )
        )
        session_id = session["id"]
        api(
            base_url,
            "POST",
            f"/session/{session_id}/prompt_async",
            directory=repo,
            body={"model": MODEL, "parts": [{"type": "text", "text": prompt}]},
        )
        wait_for_idle(base_url, repo, session_id, timeout)
        messages = unwrap(
            api(
                base_url,
                "GET",
                f"/session/{session_id}/message",
                directory=repo,
                timeout=120,
            )
        )
        write_json(artifact_dir / "messages.json", messages)
        if treatment:
            current_head = run(["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip()
            committed = current_head != row["base_commit"]
            deadline = time.time() + 90
            build_status = None
            while time.time() < deadline:
                captures = list(
                    (repo / ".remeloc" / "inbox" / "agent-tasks").glob(
                        f"{session_id}-*.json"
                    )
                )
                build_status = memory_build_status(
                    repo / ".remeloc" / "memory.sqlite3", session_id
                )
                if not committed or (captures and build_status is not None):
                    break
                time.sleep(1)
            if committed and build_status != "completed":
                raise RuntimeError(
                    f"silent post-run did not complete for {session_id}: {build_status}"
                )
    base = row["base_commit"]
    head = run(["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip()
    patch = run(["git", "diff", "--binary", base], cwd=repo).stdout
    status = run(["git", "status", "--short"], cwd=repo).stdout
    (artifact_dir / "candidate.patch").write_text(patch, encoding="utf-8")
    (artifact_dir / "git-status.txt").write_text(status, encoding="utf-8")
    return {
        "session_id": session_id,
        "head": head,
        "committed": head != base,
        "patch_nonempty": bool(patch.strip()),
        "git_status": status.splitlines(),
    }


def apply_patch(repo: Path, patch: str, name: str) -> None:
    path = repo.parent / name
    path.write_text(patch, encoding="utf-8")
    try:
        run(["git", "apply", "--whitespace=nowarn", str(path)], cwd=repo)
    finally:
        path.unlink(missing_ok=True)


def test_nodes(
    repo: Path, python: Path, nodes: list[str], output_path: Path
) -> dict[str, Any]:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    completed = run(
        [str(python), "-m", "pytest", "-q", *nodes],
        cwd=repo,
        check=False,
        timeout=900,
    )
    output_path.write_text(completed.stdout, encoding="utf-8")
    return {"exit_code": completed.returncode, "passed": completed.returncode == 0}


def evaluate_candidate(
    repo: Path, python: Path, row: dict[str, Any], artifact_dir: Path
) -> dict[str, Any]:
    apply_patch(repo, row["test_patch"], "hidden-tests.patch")
    fail_to_pass = json.loads(row["FAIL_TO_PASS"])
    pass_to_pass = json.loads(row["PASS_TO_PASS"])
    fail_result = test_nodes(
        repo, python, fail_to_pass, artifact_dir / "fail-to-pass.log"
    )
    pass_result = (
        test_nodes(repo, python, pass_to_pass, artifact_dir / "pass-to-pass.log")
        if pass_to_pass
        else {"exit_code": 0, "passed": True}
    )
    return {
        "fail_to_pass": fail_result,
        "pass_to_pass": pass_result,
        "resolved": fail_result["passed"] and pass_result["passed"],
        "fail_to_pass_nodes": fail_to_pass,
        "pass_to_pass_count": len(pass_to_pass),
    }


def validate_oracle(
    root: Path, row: dict[str, Any], artifact_dir: Path, mirror: Path
) -> dict[str, Any]:
    repo = root / "oracle"
    clone_at(repo, row["base_commit"], mirror)
    python = install_test_environment(repo)
    apply_patch(repo, row["test_patch"], "oracle-tests.patch")
    fail_to_pass = json.loads(row["FAIL_TO_PASS"])
    pass_to_pass = json.loads(row["PASS_TO_PASS"])
    base_result = test_nodes(
        repo, python, fail_to_pass, artifact_dir / "oracle-base-fail-to-pass.log"
    )
    apply_patch(repo, row["patch"], "oracle-gold.patch")
    gold_fail = test_nodes(
        repo, python, fail_to_pass, artifact_dir / "oracle-gold-fail-to-pass.log"
    )
    gold_pass = (
        test_nodes(
            repo, python, pass_to_pass, artifact_dir / "oracle-gold-pass-to-pass.log"
        )
        if pass_to_pass
        else {"exit_code": 0, "passed": True}
    )
    return {
        "base_reproduced": not base_result["passed"],
        "gold_resolved": gold_fail["passed"] and gold_pass["passed"],
        "base": base_result,
        "gold_fail_to_pass": gold_fail,
        "gold_pass_to_pass": gold_pass,
    }


def export_memory(database: Path) -> dict[str, Any]:
    if not database.exists():
        return {}
    tables = {
        "historical_cases": "SELECT case_id, source_type, task_type, subtype, payload_json FROM historical_cases ORDER BY created_at, case_id",
        "historical_memories": "SELECT memory_key, task_type, subtype, content, evidence_case_ids_json, status, last_updated FROM historical_memories ORDER BY memory_key",
        "structural_memories": "SELECT memory_id, owner_node_id, source_id, task_type, subtype, payload_json FROM structural_memories ORDER BY memory_id",
        "evidence_usage": "SELECT session_id, source_type, source_id, state, occurred_at, details_json FROM evidence_usage ORDER BY occurred_at",
        "memory_build_runs": "SELECT run_id, session_id, status, input_json, output_json, error FROM memory_build_runs ORDER BY started_at",
    }
    result: dict[str, Any] = {}
    with sqlite3.connect(database) as connection:
        connection.row_factory = sqlite3.Row
        for table, query in tables.items():
            records = []
            for row in connection.execute(query):
                record = dict(row)
                for key, value in list(record.items()):
                    if key.endswith("_json") and isinstance(value, str):
                        record[key[:-5]] = json.loads(value)
                        del record[key]
                records.append(record)
            result[table] = records
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--plugin-repo", type=Path, default=Path.cwd())
    parser.add_argument("--session-timeout", type=int, default=1800)
    parser.add_argument("--mirror", type=Path)
    parser.add_argument("--keep-worktrees", action="store_true")
    args = parser.parse_args()
    workspace = args.workspace.expanduser().resolve()
    plugin_repo = args.plugin_repo.expanduser().resolve()
    plugin_python = plugin_repo / ".venv" / "bin" / "python"
    if workspace.exists():
        raise SystemExit(f"workspace already exists: {workspace}")
    workspace.mkdir(parents=True)
    artifacts = workspace / "artifacts"
    rows = fetch_instances()
    write_json(artifacts / "dataset-rows.json", rows)

    for executable in ("git", "uv", "opencode"):
        if shutil.which(executable) is None:
            raise SystemExit(f"missing executable: {executable}")
    if not plugin_python.exists():
        raise SystemExit(f"plugin environment missing: {plugin_python}; run `uv sync`")

    if args.mirror:
        mirror = args.mirror.expanduser().resolve()
        if not mirror.is_dir():
            raise SystemExit(f"mirror not found: {mirror}")
        log(f"using existing pydicom mirror: {mirror}")
    else:
        mirror = workspace / "pydicom-source.git"
        log("creating one pydicom mirror for isolated local clones")
        run(
            [
                "git",
                "clone",
                "--mirror",
                "--quiet",
                "--no-tags",
                "https://github.com/pydicom/pydicom.git",
                str(mirror),
            ],
            timeout=900,
        )

    memory_bank = workspace / "memory-bank.sqlite3"
    summary: dict[str, Any] = {
        "schema_version": 1,
        "model": MODEL,
        "dataset": "SWE-bench/SWE-bench_Lite dev",
        "evaluator": "native macOS, exact FAIL_TO_PASS + PASS_TO_PASS",
        "instances": [],
    }
    for index, metadata in enumerate(INSTANCES, start=1):
        instance_id = metadata["instance_id"]
        row = rows[instance_id]
        instance_root = workspace / f"{index:02d}-{instance_id}"
        instance_artifacts = artifacts / instance_id
        instance_result: dict[str, Any] = {
            "instance_id": instance_id,
            "issue": metadata["issue"],
            "base_commit": row["base_commit"],
            "problem_statement": row["problem_statement"],
        }
        log(f"{instance_id}: validating base failure and gold patch")
        oracle = validate_oracle(instance_root, row, instance_artifacts, mirror)
        instance_result["oracle"] = oracle
        if not oracle["base_reproduced"] or not oracle["gold_resolved"]:
            write_json(artifacts / "summary.invalid-oracle.json", summary)
            raise RuntimeError(f"invalid oracle for {instance_id}: {oracle}")
        for arm in ("baseline", "remeloc"):
            treatment = arm == "remeloc"
            repo = instance_root / arm
            arm_artifacts = instance_artifacts / arm
            log(f"{instance_id}: preparing {arm}")
            clone_at(repo, row["base_commit"], mirror)
            python = install_test_environment(repo)
            if treatment:
                (repo / ".remeloc").mkdir(parents=True, exist_ok=True)
                if memory_bank.exists():
                    sqlite_backup(memory_bank, repo / ".remeloc" / "memory.sqlite3")
                init_result = remeloc(
                    plugin_python,
                    repo,
                    "init",
                    "--components",
                    "graph,commit-index,plugin",
                    "--non-interactive",
                )
                write_json(arm_artifacts / "init.json", init_result)
                before = export_memory(repo / ".remeloc" / "memory.sqlite3")
                write_json(arm_artifacts / "memory-before.json", before)
            log(f"{instance_id}: running OpenCode {arm} with MiniMax M3")
            agent = run_agent(
                repo,
                row,
                metadata,
                treatment,
                plugin_python,
                arm_artifacts,
                args.session_timeout,
            )
            if treatment:
                after = export_memory(repo / ".remeloc" / "memory.sqlite3")
                write_json(arm_artifacts / "memory-after.json", after)
                agent["memory_counts"] = {
                    key: len(value) for key, value in after.items()
                }
            log(f"{instance_id}: applying hidden tests to {arm} patch")
            evaluation = evaluate_candidate(repo, python, row, arm_artifacts)
            arm_result = {**agent, **evaluation}
            instance_result[arm] = arm_result
            if treatment and evaluation["resolved"]:
                sqlite_backup(repo / ".remeloc" / "memory.sqlite3", memory_bank)
                log(f"{instance_id}: accepted successful Agent Task memory into bank")
            write_json(artifacts / "summary.partial.json", summary)
        summary["instances"].append(instance_result)
        write_json(artifacts / "summary.partial.json", summary)

    if memory_bank.exists():
        final_memory = export_memory(memory_bank)
        write_json(artifacts / "final-memory.json", final_memory)
    baseline_solved = sum(item["baseline"]["resolved"] for item in summary["instances"])
    remeloc_solved = sum(item["remeloc"]["resolved"] for item in summary["instances"])
    total = len(summary["instances"])
    summary["aggregate"] = {
        "total": total,
        "baseline_solved": baseline_solved,
        "baseline_rate": baseline_solved / total,
        "remeloc_solved": remeloc_solved,
        "remeloc_rate": remeloc_solved / total,
        "absolute_rate_change": (remeloc_solved - baseline_solved) / total,
    }
    write_json(artifacts / "summary.json", summary)
    log(
        f"complete: baseline={baseline_solved}/{total}, remeloc={remeloc_solved}/{total}"
    )
    if not args.keep_worktrees:
        for child in workspace.iterdir():
            if child.name != "artifacts" and child.is_dir():
                shutil.rmtree(child)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
