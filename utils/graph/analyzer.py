"""Legacy Python analyzer API and shared repository traversal policy."""

from __future__ import annotations

import ast
import os
import re
from pathlib import PurePath
from typing import Any, Dict, List, Optional

from utils.graph.models import NodeType

# Exact generated names retained for compatibility and readability.
# ``is_skip_path`` additionally excludes every dot-prefixed path segment.
SKIP_DIRS = {
    ".git",
    ".github",
    ".remeloc",
    ".opencode",
    ".deveco",
    ".idea",
    ".vscode",
    ".venv",
    ".hvigor",
    "oh_modules",
    "node_modules",
    "miniprogram_npm",
    "build",
    "dist",
    "out",
    "coverage",
    "intermediates",
    "outputs",
    "preview",
    "__pycache__",
}


def is_skip_path(pathname: str) -> bool:
    """Return true for generated paths or repository-hidden path segments."""

    normalized = pathname.replace("\\", "/")
    return any(
        part in SKIP_DIRS or (part.startswith(".") and part not in {".", ".."})
        for part in PurePath(normalized).parts
    )


def is_skip_dir(dirname: str) -> bool:
    """Backward-compatible alias for the shared path exclusion policy."""

    return is_skip_path(dirname)


def handle_edge_cases(code: str) -> str:
    """Retain the research implementation's Python-2 compatibility cleanup."""

    code = code.replace("\ufeff", "")
    code = code.replace("constants.False", "_False")
    code = code.replace("constants.True", "_True")
    code = code.replace("False", "_False")
    code = code.replace("True", "_True")
    code = code.replace("DOMAIN\\username", "DOMAIN\\\\username")
    code = code.replace("Error, ", "Error as ")
    code = code.replace("Exception, ", "Exception as ")
    code = code.replace("print ", "yield ")
    code = re.sub(r"except\s+\(([^,]+)\s+as\s+([^)]+)\):", r"except (\1, \2):", code)
    return code.replace("raise AttributeError as aname", "raise AttributeError")


class CodeAnalyzer(ast.NodeVisitor):
    """Backwards-compatible Python class/function extractor."""

    def __init__(self, filename: str):
        self.filename = filename
        self.source = open(filename, encoding="utf-8-sig").read()
        self.nodes: List[Dict[str, Any]] = []
        self.node_name_stack: List[str] = []
        self.node_type_stack: List[NodeType] = []

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        name = ".".join([*self.node_name_stack, node.name])
        self.nodes.append(
            {
                "name": name,
                "type": NodeType.CLASS,
                "code": ast.get_source_segment(self.source, node) or "",
                "start_line": node.lineno,
                "end_line": node.end_lineno,
            }
        )
        self.node_name_stack.append(node.name)
        self.node_type_stack.append(NodeType.CLASS)
        self.generic_visit(node)
        self.node_type_stack.pop()
        self.node_name_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        if self.node_type_stack and self.node_type_stack[-1] == NodeType.CLASS and node.name == "__init__":
            return
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        name = ".".join([*self.node_name_stack, node.name])
        self.nodes.append(
            {
                "name": name,
                "parent_type": self.node_type_stack[-1] if self.node_type_stack else None,
                "type": NodeType.FUNCTION,
                "code": ast.get_source_segment(self.source, node) or "",
                "start_line": node.lineno,
                "end_line": node.end_lineno,
            }
        )
        self.node_name_stack.append(node.name)
        self.node_type_stack.append(NodeType.FUNCTION)
        self.generic_visit(node)
        self.node_type_stack.pop()
        self.node_name_stack.pop()


def analyze_file(filepath: str) -> List[Dict[str, Any]]:
    with open(filepath, encoding="utf-8-sig") as handle:
        code = handle.read()
    try:
        tree = ast.parse(code, filename=filepath)
    except Exception as exc:
        raise SyntaxError(f"Cannot parse file {filepath}: {exc}") from exc
    analyzer = CodeAnalyzer(filepath)
    try:
        analyzer.visit(tree)
    except RecursionError:
        pass
    return analyzer.nodes


def find_imports(
    filepath: str, repo_path: str, tree: Optional[ast.AST] = None
) -> List[Dict[str, Any]]:
    if tree is None:
        try:
            with open(filepath, encoding="utf-8-sig") as handle:
                tree = ast.parse(handle.read(), filename=filepath)
        except Exception as exc:
            raise SyntaxError(f"Cannot parse file {filepath}") from exc
        candidates = ast.walk(tree)
    else:
        candidates = ast.iter_child_nodes(tree)
    imports: List[Dict[str, Any]] = []
    for node in candidates:
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append(
                    {"type": "import", "module": alias.name, "alias": alias.asname}
                )
        elif isinstance(node, ast.ImportFrom):
            entities = [
                {"name": alias.name, "alias": alias.asname} for alias in node.names
            ]
            if node.level == 0:
                module = node.module
            else:
                relative = os.path.relpath(filepath, repo_path)
                parts = relative.split(os.sep)
                parts = parts[: -node.level] if len(parts) >= node.level else []
                module = ".".join([*parts, *([node.module] if node.module else [])])
            imports.append({"type": "from", "module": module, "entities": entities})
    return imports
