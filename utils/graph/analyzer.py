"""
Code analyzer for extracting classes and functions from Python code.
"""

import ast
import os
import re
import tokenize
from typing import Any, Dict, List, Optional

from utils.graph.models import NodeType

SKIP_DIRS = {
    ".git",
    ".github",
    ".mypy_cache",
    ".opencode",
    ".pytest_cache",
    ".remeloc",
    ".ruff_cache",
    ".venv",
    "__pycache__",
    "build",
    "dist",
    "node_modules",
}


def is_skip_dir(dirname: str) -> bool:
    """Check if directory should be skipped."""
    normalized = dirname.replace("\\", "/")
    return any(part in SKIP_DIRS for part in normalized.split("/"))


def handle_edge_cases(code: str) -> str:
    """Handle edge cases in Python code that cause syntax errors."""
    code = code.replace("\ufeff", "")
    code = code.replace("constants.False", "_False")
    code = code.replace("constants.True", "_True")
    code = code.replace("False", "_False")
    code = code.replace("True", "_True")
    code = code.replace("DOMAIN\\username", "DOMAIN\\\\username")
    code = code.replace("Error, ", "Error as ")
    code = code.replace("Exception, ", "Exception as ")
    code = code.replace("print ", "yield ")
    pattern = r"except\s+\(([^,]+)\s+as\s+([^)]+)\):"
    # Replace 'as' with ','
    code = re.sub(pattern, r"except (\1, \2):", code)
    code = code.replace("raise AttributeError as aname", "raise AttributeError")
    return code


class CodeAnalyzer(ast.NodeVisitor):
    """AST analyzer for extracting classes and functions from Python code."""

    def __init__(self, filename: str, source_code: Optional[str] = None):
        self.filename = filename
        self.source_code = source_code
        self.nodes: List[Dict[str, Any]] = []
        self.node_name_stack: List[str] = []
        self.node_type_stack: List[NodeType] = []

    def visit_ClassDef(self, node: ast.ClassDef):
        """Extract class definitions."""
        class_name = node.name
        full_class_name = ".".join(self.node_name_stack + [class_name])
        self.nodes.append(
            {
                "name": full_class_name,
                "type": NodeType.CLASS,
                "code": self._get_source_segment(node),
                "start_line": node.lineno,
                "end_line": node.end_lineno,
            }
        )

        self.node_name_stack.append(class_name)
        self.node_type_stack.append(NodeType.CLASS)
        self.generic_visit(node)
        self.node_name_stack.pop()
        self.node_type_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef):
        """Extract function definitions."""
        if (
            self.node_type_stack
            and self.node_type_stack[-1] == NodeType.CLASS
            and node.name == "__init__"
        ):
            return
        self._visit_func(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef):
        """Extract async function definitions."""
        self._visit_func(node)

    def _visit_func(self, node: ast.FunctionDef):
        """Common function extraction logic."""
        function_name = node.name
        full_function_name = ".".join(self.node_name_stack + [function_name])
        self.nodes.append(
            {
                "name": full_function_name,
                "parent_type": self.node_type_stack[-1]
                if self.node_type_stack
                else None,
                "type": NodeType.FUNCTION,
                "code": self._get_source_segment(node),
                "start_line": node.lineno,
                "end_line": node.end_lineno,
            }
        )

        self.node_name_stack.append(function_name)
        self.node_type_stack.append(NodeType.FUNCTION)
        self.generic_visit(node)
        self.node_name_stack.pop()
        self.node_type_stack.pop()

    def _get_source_segment(self, node: ast.AST) -> str:
        """Get source code segment for an AST node."""
        source_code = self.source_code
        if source_code is None:
            with tokenize.open(self.filename) as file:
                source_code = file.read()
        return ast.get_source_segment(source_code, node)


def read_python_source(filepath: str) -> str:
    """Read Python source while respecting a PEP 263 encoding cookie."""

    with tokenize.open(filepath) as file:
        return file.read()


def analyze_source(code: str, filename: str = "<unknown>") -> List[Dict[str, Any]]:
    """Analyze already-decoded Python source without reopening the file per node."""

    try:
        tree = ast.parse(code, filename=filename)
    except Exception as exc:
        raise SyntaxError(f"Cannot parse file {filename}: {exc}") from exc

    analyzer = CodeAnalyzer(filename, code)
    try:
        analyzer.visit(tree)
    except RecursionError:
        pass
    return analyzer.nodes


def analyze_file(filepath: str) -> List[Dict[str, Any]]:
    """
    Analyze a Python file and extract classes and functions.

    Args:
        filepath: Path to Python file

    Returns:
        List of extracted nodes (classes and functions)

    Raises:
        SyntaxError: If file cannot be parsed
    """
    return analyze_source(read_python_source(filepath), filepath)


def find_imports(
    filepath: str, repo_path: str, tree: Optional[ast.AST] = None
) -> List[Dict[str, Any]]:
    """
    Find import statements in a Python file.

    Args:
        filepath: Path to Python file
        repo_path: Path to repository root
        tree: Optional pre-parsed AST tree

    Returns:
        List of import dictionaries
    """
    if tree is None:
        try:
            tree = ast.parse(read_python_source(filepath), filename=filepath)
        except Exception as exc:
            raise SyntaxError(f"Cannot parse file {filepath}") from exc
        # include all imports for file
        candidates = ast.walk(tree)
    else:
        # only include top level import for classes/functions
        candidates = ast.iter_child_nodes(tree)

    imports = []
    for node in candidates:
        if isinstance(node, ast.Import):
            # Handle 'import module' and 'import module as alias'
            for alias in node.names:
                module_name = alias.name
                asname = alias.asname
                imports.append(
                    {"type": "import", "module": module_name, "alias": asname}
                )
        elif isinstance(node, ast.ImportFrom):
            # Handle 'from ... import ...' statements
            import_entities = []
            for alias in node.names:
                if alias.name == "*":
                    import_entities = [{"name": "*", "alias": None}]
                    break
                else:
                    entity_name = alias.name
                    asname = alias.asname
                    import_entities.append({"name": entity_name, "alias": asname})

            # Calculate the module name for relative imports
            if node.level == 0:
                # Absolute import
                module_name = node.module
            else:
                # Relative import
                rel_path = os.path.relpath(filepath, repo_path)
                package_parts = rel_path.split(os.sep)

                # Adjust for the level of relative import
                if len(package_parts) >= node.level:
                    package_parts = package_parts[: -node.level]
                else:
                    package_parts = []

                if node.module:
                    module_name = ".".join(package_parts + [node.module])
                else:
                    module_name = ".".join(package_parts)

            imports.append(
                {"type": "from", "module": module_name, "entities": import_entities}
            )

    return imports
