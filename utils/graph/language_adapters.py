"""Language-neutral source analysis for the repository knowledge graph.

The graph deliberately keeps the paper's canonical file/class/function node
types.  Language-specific constructs are retained in the ``symbol_kind``
attribute so adding ArkTS does not change the memory model.
"""

from __future__ import annotations

import ast
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from utils.graph.models import NodeType


@dataclass
class ImportReference:
    source: str
    kind: str
    names: List[Dict[str, Optional[str]]] = field(default_factory=list)
    level: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class SymbolAnalysis:
    name: str
    type: NodeType
    symbol_kind: str
    code: str
    start_line: int
    end_line: int
    parent: Optional[str] = None
    invocations: List[str] = field(default_factory=list)
    inheritances: List[str] = field(default_factory=list)


@dataclass
class FileAnalysis:
    language: str
    parser: str
    symbols: List[SymbolAnalysis]
    imports: List[ImportReference]
    parse_error: bool = False
    error_count: int = 0
    parse_quality: str = "clean"
    recovered_symbol_count: int = 0


SOURCE_SUFFIXES: Tuple[str, ...] = (
    ".d.ets", ".d.ts", ".ets", ".tsx", ".ts",
    ".jsx", ".mjs", ".cjs", ".js", ".py",
)


def detect_language(path: Path) -> Optional[str]:
    lowered = path.name.lower()
    if lowered.endswith(".py"):
        return "python"
    if lowered.endswith((".ets", ".d.ets")):
        return "arkts"
    if lowered.endswith((".ts", ".tsx", ".d.ts")):
        # ArkTS-derived repositories can also contain ordinary TypeScript; use
        # its dedicated grammar rather than the ArkTS extension grammar.
        return "typescript"
    if lowered.endswith((".js", ".jsx", ".mjs", ".cjs")):
        return "javascript"
    return None


def analyze_source(path: Path, code: str) -> FileAnalysis:
    language = detect_language(path)
    if language == "python":
        return analyze_python(path, code)
    if language == "arkts":
        return analyze_arkts(path, code)
    if language == "typescript":
        return analyze_typescript(path, code)
    if language == "javascript":
        return analyze_javascript(path, code)
    raise ValueError(f"unsupported source file: {path}")


class _PythonAnalyzer(ast.NodeVisitor):
    def __init__(self, code: str) -> None:
        self.code = code
        self.symbols: List[SymbolAnalysis] = []
        self.names: List[str] = []
        self.types: List[NodeType] = []

    def _source(self, node: ast.AST) -> str:
        return ast.get_source_segment(self.code, node) or ""

    @staticmethod
    def _call_name(call: ast.Call) -> Optional[str]:
        current: ast.AST = call.func
        if isinstance(current, ast.Name):
            return current.id
        if isinstance(current, ast.Attribute):
            return current.attr
        return None

    def _calls(self, node: ast.AST) -> List[str]:
        result: List[str] = []

        class Visitor(ast.NodeVisitor):
            def __init__(self, outer: "_PythonAnalyzer", root: ast.AST) -> None:
                self.outer = outer
                self.root = root

            def visit_Call(self, call: ast.Call) -> None:
                name = self.outer._call_name(call)
                if name:
                    result.append(name)
                self.generic_visit(call)

            def visit_FunctionDef(self, child: ast.FunctionDef) -> None:
                if child is self.root:
                    self.generic_visit(child)

            def visit_AsyncFunctionDef(self, child: ast.AsyncFunctionDef) -> None:
                if child is self.root:
                    self.generic_visit(child)

            def visit_ClassDef(self, child: ast.ClassDef) -> None:
                if child is self.root:
                    self.generic_visit(child)

        Visitor(self, node).visit(node)
        return _ordered_unique(result)

    @staticmethod
    def _inheritances(node: ast.ClassDef) -> List[str]:
        result: List[str] = []
        for base in node.bases:
            if isinstance(base, ast.Name):
                result.append(base.id)
            elif isinstance(base, ast.Attribute):
                result.append(base.attr)
            elif isinstance(base, ast.Subscript):
                value = base.value
                if isinstance(value, ast.Name):
                    result.append(value.id)
                elif isinstance(value, ast.Attribute):
                    result.append(value.attr)
        return _ordered_unique(result)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        name = ".".join([*self.names, node.name])
        constructor = next(
            (
                child
                for child in node.body
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                and child.name == "__init__"
            ),
            None,
        )
        invocations = self._calls(constructor) if constructor is not None else []
        self.symbols.append(
            SymbolAnalysis(
                name=name,
                type=NodeType.CLASS,
                symbol_kind="class",
                code=self._source(node),
                start_line=node.lineno,
                end_line=node.end_lineno or node.lineno,
                parent=".".join(self.names) or None,
                invocations=invocations,
                inheritances=self._inheritances(node),
            )
        )
        self.names.append(node.name)
        self.types.append(NodeType.CLASS)
        self.generic_visit(node)
        self.types.pop()
        self.names.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        if self.types and self.types[-1] == NodeType.CLASS and node.name == "__init__":
            return
        self._visit_function(node, "method" if self.types and self.types[-1] == NodeType.CLASS else "function")

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node, "async_method" if self.types and self.types[-1] == NodeType.CLASS else "async_function")

    def _visit_function(
        self, node: ast.FunctionDef | ast.AsyncFunctionDef, symbol_kind: str
    ) -> None:
        name = ".".join([*self.names, node.name])
        self.symbols.append(
            SymbolAnalysis(
                name=name,
                type=NodeType.FUNCTION,
                symbol_kind=symbol_kind,
                code=self._source(node),
                start_line=node.lineno,
                end_line=node.end_lineno or node.lineno,
                parent=".".join(self.names) or None,
                invocations=self._calls(node),
            )
        )
        self.names.append(node.name)
        self.types.append(NodeType.FUNCTION)
        self.generic_visit(node)
        self.types.pop()
        self.names.pop()


def analyze_python(path: Path, code: str) -> FileAnalysis:
    try:
        tree = ast.parse(code, filename=str(path))
    except Exception as exc:
        raise SyntaxError(f"Cannot parse file {path}: {exc}") from exc
    analyzer = _PythonAnalyzer(code)
    try:
        analyzer.visit(tree)
    except RecursionError:
        pass

    imports: List[ImportReference] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append(
                    ImportReference(
                        source=alias.name,
                        kind="python",
                        names=[
                            {
                                "name": "*",
                                "alias": alias.asname or alias.name.split(".", 1)[0],
                            }
                        ],
                    )
                )
        elif isinstance(node, ast.ImportFrom):
            imports.append(
                ImportReference(
                    source=node.module or "",
                    kind="python",
                    level=node.level,
                    names=[
                        {"name": alias.name, "alias": alias.asname or alias.name}
                        for alias in node.names
                    ],
                )
            )
    return FileAnalysis(
        language="python",
        parser="python-ast",
        symbols=analyzer.symbols,
        imports=imports,
    )


ARKTS_CLASS_KINDS: Dict[str, str] = {
    "component_declaration": "component",
    "struct_declaration": "component",
    "class_declaration": "class",
    "abstract_class_declaration": "abstract_class",
    "interface_declaration": "interface",
    "enum_declaration": "enum",
    "type_declaration": "type_alias",
    "type_alias_declaration": "type_alias",
    "annotation_declaration": "annotation",
}
ARKTS_FUNCTION_KINDS: Dict[str, str] = {
    "function_declaration": "function",
    "decorated_function_declaration": "decorated_function",
    "method_declaration": "method",
    "method_definition": "method",
    "build_method": "build_method",
}
ARKTS_WRAPPER_KINDS = {"decorated_export_declaration"}
ARKTS_NESTED_DECLARATIONS = set(ARKTS_CLASS_KINDS) | set(ARKTS_FUNCTION_KINDS) | {
    "function_expression",
    *ARKTS_WRAPPER_KINDS,
}
ARKTS_CALL_NODES = {
    "call_expression",
    "ui_custom_component_statement",
    "arkui_component_expression",
    "new_expression",
}


def _node_text(node: Any, source: bytes) -> str:
    return source[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _direct_identifier(node: Any, source: bytes) -> Optional[str]:
    for child in node.named_children:
        if child.type in {"identifier", "property_identifier", "type_identifier"}:
            return _node_text(child, source)
    return None


def _first_identifier(node: Any, source: bytes) -> Optional[str]:
    stack = list(reversed(node.named_children))
    while stack:
        current = stack.pop()
        if current.type in {"identifier", "property_identifier", "type_identifier"}:
            return _node_text(current, source)
        stack.extend(reversed(current.named_children))
    return None


def _arkts_decl_kind(node: Any, text: str) -> Optional[Tuple[NodeType, str, str]]:
    if node.type in ARKTS_CLASS_KINDS:
        return NodeType.CLASS, ARKTS_CLASS_KINDS[node.type], ""
    if node.type in ARKTS_FUNCTION_KINDS:
        name = "build" if node.type == "build_method" else ""
        return NodeType.FUNCTION, ARKTS_FUNCTION_KINDS[node.type], name
    if node.type == "function_expression" and re.match(
        r"\s*(?:export\s+)?(?:async\s+)?function\b", text
    ):
        return NodeType.FUNCTION, "function", ""
    if node.type in ARKTS_WRAPPER_KINDS:
        if re.search(r"\bstruct\b", text):
            return NodeType.CLASS, "component", ""
        if re.search(r"\bclass\b", text):
            return NodeType.CLASS, "class", ""
        if re.search(r"\bfunction\b", text):
            return NodeType.FUNCTION, "decorated_function", ""
    return None


def _inheritance_names(text: str) -> List[str]:
    header = text.split("{", 1)[0]
    result: List[str] = []
    for match in re.finditer(r"\b(?:extends|implements)\s+([^\{]+)", header):
        fragment = match.group(1)
        fragment = re.split(r"\b(?:implements|extends)\b", fragment, maxsplit=1)[0]
        for name in re.findall(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*", fragment):
            if name not in {"extends", "implements"}:
                result.append(name.rsplit(".", 1)[-1])
    return _ordered_unique(result)


def _call_name(node: Any, source: bytes) -> Optional[str]:
    if node.type in {"ui_custom_component_statement", "arkui_component_expression"}:
        return _first_identifier(node, source)
    text = _node_text(node, source)
    if node.type == "new_expression":
        match = re.match(r"\s*new\s+([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*)", text)
    else:
        match = re.match(
            r"\s*([A-Za-z_$][\w$]*(?:\s*\.\s*[A-Za-z_$][\w$]*)*)\s*(?:<[^;{}()]*>)?\s*\(",
            text,
        )
    if not match:
        return None
    return re.sub(r"\s+", "", match.group(1)).rsplit(".", 1)[-1]


def _arkts_calls(node: Any, source: bytes) -> List[str]:
    result: List[str] = []

    def walk(current: Any, *, root: bool = False) -> None:
        if not root and current.type in ARKTS_NESTED_DECLARATIONS:
            return
        if current.type in ARKTS_CALL_NODES:
            name = _call_name(current, source)
            if name:
                result.append(name)
        elif current.type == "ui_component":
            # Built-in components are anonymous grammar tokens.  A named
            # identifier here therefore denotes a repository custom component.
            name = _direct_identifier(current, source)
            if name:
                result.append(name)
        for child in current.named_children:
            walk(child)

    walk(node, root=True)
    return _ordered_unique(result)


def _constructor_calls(node: Any, source: bytes) -> List[str]:
    result: List[str] = []
    stack = list(node.named_children)
    while stack:
        current = stack.pop()
        if current.type == "constructor_declaration":
            result.extend(_arkts_calls(current, source))
            continue
        if current.type in ARKTS_NESTED_DECLARATIONS:
            continue
        stack.extend(current.named_children)
    return _ordered_unique(result)


def _tree_sitter_imports(
    root: Any, source: bytes, *, language: str
) -> List[ImportReference]:
    imports: List[ImportReference] = []
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type not in {"import_declaration", "import_statement"}:
            stack.extend(reversed(node.named_children))
            continue
        text = _node_text(node, source)
        strings = [
            _node_text(child, source).strip("'\"")
            for child in node.named_children
            if child.type in {"string_literal", "string"}
        ]
        if not strings:
            continue
        specifier = strings[-1]
        names: List[Dict[str, Optional[str]]] = []
        prefix = re.sub(r"^\s*import\s+(?:lazy\s+)?", "", text)
        prefix = re.split(r"\s+from\s+", prefix, maxsplit=1)[0].strip()
        namespace = re.search(r"\*\s+as\s+([A-Za-z_$][\w$]*)", prefix)
        if namespace:
            names.append({"name": "*", "alias": namespace.group(1)})
        braces = re.search(r"\{(.*?)\}", prefix, flags=re.S)
        if braces:
            for item in braces.group(1).split(","):
                parts = re.split(r"\s+as\s+", item.strip())
                if parts and parts[0]:
                    names.append(
                        {
                            "name": parts[0].strip(),
                            "alias": (parts[1].strip() if len(parts) > 1 else parts[0].strip()),
                        }
                    )
        default = re.match(r"([A-Za-z_$][\w$]*)", prefix)
        if default and not prefix.startswith("{"):
            names.insert(0, {"name": "default", "alias": default.group(1)})
        if not names:
            names.append({"name": "*", "alias": None})
        imports.append(ImportReference(source=specifier, kind=language, names=names))
    return imports


def _count_tree_errors(root: Any) -> int:
    count = 0
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type == "ERROR" or node.is_missing:
            count += 1
        stack.extend(node.children)
    return count


@dataclass(frozen=True)
class _ArkUIComponentRegion:
    name: str
    start_byte: int
    end_byte: Optional[int]
    start_line: int
    end_line: Optional[int]


_ARKUI_COMPONENT_HEADER = re.compile(
    r"(?m)(?P<decorators>(?:^[ \t]*@[^\r\n]*(?:\r?\n|$))+?)"
    r"^[ \t]*(?:(?:export|default)\s+)*struct\s+"
    r"(?P<name>[A-Za-z_$][\w$]*)[^\r\n{]*\{"
)


def _matching_brace(code: str, opening: int) -> Optional[int]:
    """Find a component's closing brace without changing source offsets."""

    depth = 0
    quote: Optional[str] = None
    line_comment = False
    block_comment = False
    escaped = False
    index = opening
    while index < len(code):
        current = code[index]
        following = code[index + 1] if index + 1 < len(code) else ""
        if line_comment:
            if current in "\r\n":
                line_comment = False
        elif block_comment:
            if current == "*" and following == "/":
                block_comment = False
                index += 1
        elif quote is not None:
            if escaped:
                escaped = False
            elif current == "\\":
                escaped = True
            elif current == quote:
                quote = None
        elif current == "/" and following == "/":
            line_comment = True
            index += 1
        elif current == "/" and following == "*":
            block_comment = True
            index += 1
        elif current in {"'", '"', "`"}:
            quote = current
        elif current == "{":
            depth += 1
        elif current == "}":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return None


def _arkui_component_regions(code: str) -> List[_ArkUIComponentRegion]:
    regions: List[_ArkUIComponentRegion] = []
    for match in _ARKUI_COMPONENT_HEADER.finditer(code):
        decorators = match.group("decorators")
        if not re.search(r"(?m)^\s*@(Component(?:V2)?|CustomDialog)\b", decorators):
            continue
        opening = match.end() - 1
        closing = _matching_brace(code, opening)
        regions.append(
            _ArkUIComponentRegion(
                name=match.group("name"),
                start_byte=match.start(),
                end_byte=(closing + 1 if closing is not None else None),
                start_line=code.count("\n", 0, match.start()) + 1,
                end_line=(
                    code.count("\n", 0, closing) + 1 if closing is not None else None
                ),
            )
        )
    return regions


def _recover_arkui_component_owners(analysis: FileAnalysis, code: str) -> None:
    """Recover canonical owners when the ArkTS grammar loses ComponentV2."""

    regions = _arkui_component_regions(code)
    recovered = 0
    for region in regions:
        if region.end_byte is None or region.end_line is None:
            continue
        existing_owner = next(
            (
                symbol
                for symbol in analysis.symbols
                if symbol.type == NodeType.CLASS and symbol.name == region.name
            ),
            None,
        )
        if existing_owner is None:
            analysis.symbols.append(
                SymbolAnalysis(
                    name=region.name,
                    type=NodeType.CLASS,
                    symbol_kind="component",
                    code=code[region.start_byte : region.end_byte],
                    start_line=region.start_line,
                    end_line=region.end_line,
                )
            )
            recovered += 1
        for symbol in analysis.symbols:
            if (
                symbol.type == NodeType.FUNCTION
                and symbol.parent is None
                and region.start_line <= symbol.start_line <= region.end_line
                and not symbol.name.startswith(f"{region.name}.")
            ):
                symbol.name = f"{region.name}.{symbol.name}"
                symbol.parent = region.name
                recovered += 1
    analysis.symbols.sort(key=lambda symbol: (symbol.start_line, symbol.name))
    analysis.recovered_symbol_count += recovered


def _finalize_arkui_quality(analysis: FileAnalysis, code: str) -> FileAnalysis:
    _recover_arkui_component_owners(analysis, code)
    if not analysis.parse_error:
        analysis.parse_quality = "clean"
        return analysis
    regions = _arkui_component_regions(code)
    owner_names = {
        symbol.name
        for symbol in analysis.symbols
        if symbol.type == NodeType.CLASS and symbol.symbol_kind == "component"
    }
    incomplete = any(region.end_byte is None for region in regions)
    missing_owner = any(region.name not in owner_names for region in regions)
    analysis.parse_quality = (
        "fatal" if incomplete or missing_owner or not analysis.symbols else "recovered"
    )
    return analysis


def _tree_sitter_language(language: str) -> Tuple[Any, str]:
    """Load the grammar matching the file language without changing graph semantics."""

    try:
        from tree_sitter import Language
    except ImportError as exc:  # pragma: no cover - dependency is installed normally
        raise RuntimeError("ArkTS/TypeScript support requires tree-sitter") from exc

    if language == "arkts":
        try:
            import tree_sitter_arkts
        except ImportError as exc:  # pragma: no cover - installed normally
            raise RuntimeError(
                "ArkTS support requires tree-sitter-arkts-open"
            ) from exc
        return Language(tree_sitter_arkts.language()), "tree-sitter-arkts-open@0.1.7"

    if language == "typescript":
        try:
            import tree_sitter_typescript
        except ImportError as exc:  # pragma: no cover - installed normally
            raise RuntimeError(
                "TypeScript support requires tree-sitter-typescript"
            ) from exc
        return (
            Language(tree_sitter_typescript.language_typescript()),
            "tree-sitter-typescript@0.23.2",
        )

    if language == "typescript_tsx":
        import tree_sitter_typescript

        return (
            Language(tree_sitter_typescript.language_tsx()),
            "tree-sitter-typescript-tsx@0.23.2",
        )
    if language == "javascript":
        import tree_sitter_javascript

        return Language(tree_sitter_javascript.language()), "tree-sitter-javascript@0.25.0"
    raise ValueError(f"unsupported tree-sitter language: {language}")



def _analyze_tree_sitter(
    path: Path, code: str, *, language: str, grammar_language: Optional[str] = None
) -> FileAnalysis:
    try:
        from tree_sitter import Parser
    except ImportError as exc:  # pragma: no cover - dependency is installed normally
        raise RuntimeError("ArkTS/TypeScript support requires tree-sitter") from exc

    source = code.encode("utf-8")
    grammar, parser_name = _tree_sitter_language(grammar_language or language)
    parser = Parser(grammar)
    tree = parser.parse(source)
    symbols: List[SymbolAnalysis] = []
    seen: set[Tuple[int, int, str]] = set()

    def visit(node: Any, parents: Sequence[str]) -> None:
        text = _node_text(node, source)
        kind = _arkts_decl_kind(node, text)
        next_parents = list(parents)
        if kind is not None:
            node_type, symbol_kind, fixed_name = kind
            name = fixed_name or _direct_identifier(node, source) or _first_identifier(node, source)
            if name:
                full_name = ".".join([*parents, name])
                key = (node.start_byte, node.end_byte, full_name)
                if key not in seen:
                    seen.add(key)
                    symbols.append(
                        SymbolAnalysis(
                            name=full_name,
                            type=node_type,
                            symbol_kind=symbol_kind,
                            code=text,
                            start_line=node.start_point[0] + 1,
                            end_line=node.end_point[0] + 1,
                            parent=".".join(parents) or None,
                            invocations=(
                                _constructor_calls(node, source)
                                if node_type == NodeType.CLASS
                                else _arkts_calls(node, source)
                            ),
                            inheritances=(
                                _inheritance_names(text)
                                if node_type == NodeType.CLASS
                                else []
                            ),
                        )
                    )
                next_parents = [*parents, name]
        for child in node.named_children:
            visit(child, next_parents)

    visit(tree.root_node, [])
    errors = _count_tree_errors(tree.root_node)
    return FileAnalysis(
        language=language,
        parser=parser_name,
        symbols=symbols,
        imports=_tree_sitter_imports(tree.root_node, source, language=language),
        parse_error=bool(tree.root_node.has_error),
        error_count=errors,
        parse_quality="fatal" if tree.root_node.has_error else "clean",
    )


def analyze_arkts(path: Path, code: str) -> FileAnalysis:
    primary = _analyze_tree_sitter(path, code, language="arkts")
    if _contains_arkui_syntax(primary, code):
        return _finalize_arkui_quality(primary, code)
    if not primary.parse_error:
        return primary

    # Many Harmony repositories keep ordinary TypeScript utilities in .ets
    # files.  The ArkTS grammar is authoritative for ArkUI DSL, but for a
    # non-ArkUI file a lower-error TypeScript tree preserves more canonical
    # declarations without changing the graph's ArkTS language identity.
    fallback = _analyze_tree_sitter(
        path,
        code,
        language="arkts",
        grammar_language="typescript",
    )
    if (fallback.parse_error, fallback.error_count) < (primary.parse_error, primary.error_count):
        fallback.parser = "tree-sitter-typescript-fallback@0.23.2"
        return fallback
    primary.parse_quality = "fatal"
    return primary


def _contains_arkui_syntax(analysis: FileAnalysis, code: str) -> bool:
    arkui_kinds = {"component", "build_method"}
    if any(symbol.symbol_kind in arkui_kinds for symbol in analysis.symbols):
        return True
    return bool(re.search(r"(?m)^\s*@(?:Entry|Component|CustomDialog|Builder|Reusable|ComponentV2)\b|\bstruct\s+[A-Za-z_$]|\bbuild\s*\(", code))


def analyze_typescript(path: Path, code: str) -> FileAnalysis:
    grammar_language = "typescript_tsx" if path.name.lower().endswith(".tsx") else None
    return _analyze_tree_sitter(
        path,
        code,
        language="typescript",
        grammar_language=grammar_language,
    )


def analyze_javascript(path: Path, code: str) -> FileAnalysis:
    return _analyze_tree_sitter(path, code, language="javascript")


def _ordered_unique(values: Iterable[str]) -> List[str]:
    result: List[str] = []
    for value in values:
        if value and value not in result:
            result.append(value)
    return result
