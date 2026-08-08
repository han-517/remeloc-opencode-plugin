"""
Graph construction functions for building code knowledge graphs.
"""

import ast
import os
from collections import defaultdict
from typing import Any, Dict, List, Optional

import networkx as nx

from utils.graph.analyzer import (
    analyze_file,
    find_imports,
    is_skip_dir,
)
from utils.graph.models import EdgeType, NodeType


def resolve_module(module_name: str, repo_path: str) -> Optional[str]:
    """
    Resolve a module name to a file path in the repo.

    Args:
        module_name: Module name (e.g., 'module.submodule')
        repo_path: Path to repository root

    Returns:
        File path if found, None otherwise
    """
    # Try to resolve as a .py file
    module_path = os.path.join(repo_path, module_name.replace(".", "/") + ".py")
    if os.path.isfile(module_path):
        return module_path

    # Try to resolve as a package (__init__.py)
    init_path = os.path.join(repo_path, module_name.replace(".", "/"), "__init__.py")
    if os.path.isfile(init_path):
        return init_path

    return None


def add_imports(
    root_node: str,
    imports: List[Dict[str, Any]],
    graph: nx.MultiDiGraph,
    repo_path: str,
):
    """
    Add import edges to the graph.

    Args:
        root_node: Node ID that contains the imports
        imports: List of import dictionaries
        graph: NetworkX graph
        repo_path: Path to repository root
    """
    for imp in imports:
        if imp["type"] == "import":
            # Handle 'import module' statements
            module_name = imp["module"]
            module_path = resolve_module(module_name, repo_path)
            if module_path:
                imp_filename = os.path.relpath(module_path, repo_path)
                if graph.has_node(imp_filename):
                    graph.add_edge(
                        root_node,
                        imp_filename,
                        type=EdgeType.IMPORTS.value,
                        alias=imp["alias"],
                    )
        elif imp["type"] == "from":
            # Handle 'from module import entity' statements
            module_name = imp["module"]
            entities = imp["entities"]

            if len(entities) == 1 and entities[0]["name"] == "*":
                # Handle 'from module import *' as 'import module' statement
                module_path = resolve_module(module_name, repo_path)
                if module_path:
                    imp_filename = os.path.relpath(module_path, repo_path)
                    if graph.has_node(imp_filename):
                        graph.add_edge(
                            root_node,
                            imp_filename,
                            type=EdgeType.IMPORTS.value,
                            alias=None,
                        )
                continue  # Skip further processing for 'import *'

            for entity in entities:
                entity_name, entity_alias = entity["name"], entity["alias"]
                entity_module_name = f"{module_name}.{entity_name}"
                entity_module_path = resolve_module(entity_module_name, repo_path)
                if entity_module_path:
                    # Entity is a submodule
                    entity_filename = os.path.relpath(entity_module_path, repo_path)
                    if graph.has_node(entity_filename):
                        graph.add_edge(
                            root_node,
                            entity_filename,
                            type=EdgeType.IMPORTS.value,
                            alias=entity_alias,
                        )
                else:
                    # Entity might be an attribute inside the module
                    module_path = resolve_module(module_name, repo_path)
                    if module_path:
                        imp_filename = os.path.relpath(module_path, repo_path)
                        node = f"{imp_filename}:{entity_name}"
                        if graph.has_node(node):
                            graph.add_edge(
                                root_node,
                                node,
                                type=EdgeType.IMPORTS.value,
                                alias=entity_alias,
                            )
                        elif graph.has_node(imp_filename):
                            graph.add_edge(
                                root_node,
                                imp_filename,
                                type=EdgeType.IMPORTS.value,
                                alias=entity_alias,
                            )


def get_inner_nodes(
    query_node: str, src_node: str, graph: nx.MultiDiGraph
) -> List[str]:
    """Get all inner nodes contained within a parent node."""
    inner_nodes = []
    for _, dst_node, attr in graph.edges(src_node, data=True):
        if attr["type"] == EdgeType.CONTAINS.value and dst_node != query_node:
            inner_nodes.append(dst_node)
            if (
                graph.nodes[dst_node]["type"] == NodeType.CLASS.value
            ):  # only include class's inner nodes
                inner_nodes.extend(get_inner_nodes(query_node, dst_node, graph))
    return inner_nodes


def find_all_possible_callee(node: str, graph: nx.MultiDiGraph):
    """Find all possible callee nodes for a given node."""
    callee_nodes, callee_alias = [], {}
    cur_node = node
    pre_node = node

    def find_parent(_cur_node: str) -> Optional[str]:
        """Find parent node via CONTAINS edge."""
        for predecessor in graph.predecessors(_cur_node):
            for _key, attr in graph.get_edge_data(predecessor, _cur_node).items():
                if attr["type"] == EdgeType.CONTAINS.value:
                    return predecessor
        return None

    while True:
        callee_nodes.extend(get_inner_nodes(pre_node, cur_node, graph))

        if graph.nodes[cur_node]["type"] == NodeType.FILE.value:
            # check recursive imported files
            file_list = []
            file_stack = [cur_node]
            while len(file_stack) > 0:
                for _, dst_node, attr in graph.edges(file_stack.pop(), data=True):
                    if attr[
                        "type"
                    ] == EdgeType.IMPORTS.value and dst_node not in file_list + [
                        cur_node
                    ]:
                        if graph.nodes[dst_node][
                            "type"
                        ] == NodeType.FILE.value and dst_node.endswith("__init__.py"):
                            file_list.append(dst_node)
                            file_stack.append(dst_node)

            for file in file_list:
                callee_nodes.extend(get_inner_nodes(cur_node, file, graph))
                for _, dst_node, attr in graph.edges(file, data=True):
                    if attr["type"] == EdgeType.IMPORTS.value:
                        if attr["alias"] is not None:
                            callee_alias[attr["alias"]] = dst_node
                        if graph.nodes[dst_node]["type"] in [
                            NodeType.FILE.value,
                            NodeType.CLASS.value,
                        ]:
                            callee_nodes.extend(get_inner_nodes(file, dst_node, graph))
                        if graph.nodes[dst_node]["type"] in [
                            NodeType.FUNCTION.value,
                            NodeType.CLASS.value,
                        ]:
                            callee_nodes.append(dst_node)

            # check imported functions and classes
            for _, dst_node, attr in graph.edges(cur_node, data=True):
                if attr["type"] == EdgeType.IMPORTS.value:
                    if attr["alias"] is not None:
                        callee_alias[attr["alias"]] = dst_node
                    if graph.nodes[dst_node]["type"] in [
                        NodeType.FILE.value,
                        NodeType.CLASS.value,
                    ]:
                        callee_nodes.extend(get_inner_nodes(cur_node, dst_node, graph))
                    if graph.nodes[dst_node]["type"] in [
                        NodeType.FUNCTION.value,
                        NodeType.CLASS.value,
                    ]:
                        callee_nodes.append(dst_node)

            break

        pre_node = cur_node
        cur_node = find_parent(cur_node)
        if cur_node is None:
            break

    return callee_nodes, callee_alias


def analyze_init(node: str, code_tree: ast.AST, graph: nx.MultiDiGraph, repo_path: str):
    """Analyze class __init__ method for invocations and inheritance."""
    caller_name = node.split(":")[-1].split(".")[-1]
    file_path = os.path.join(repo_path, node.split(":")[0])

    invocations = []
    inheritances = []

    def add_invoke(func_name: str):
        invocations.append(func_name)

    def add_inheritance(class_name: str):
        inheritances.append(class_name)

    def process_decorator_node(_decorator_node: ast.AST):
        if isinstance(_decorator_node, ast.Name):
            add_invoke(_decorator_node.id)
        else:
            for _sub_node in ast.walk(_decorator_node):
                if isinstance(_sub_node, ast.Call) and isinstance(
                    _sub_node.func, ast.Name
                ):
                    add_invoke(_sub_node.func.id)
                elif isinstance(_sub_node, ast.Attribute):
                    add_invoke(_sub_node.attr)

    def process_inheritance_node(_inheritance_node: ast.AST):
        if isinstance(_inheritance_node, ast.Attribute):
            add_inheritance(_inheritance_node.attr)
        if isinstance(_inheritance_node, ast.Name):
            add_inheritance(_inheritance_node.id)

    for ast_node in ast.walk(code_tree):
        if isinstance(ast_node, ast.ClassDef) and ast_node.name == caller_name:
            # add imports
            imports = find_imports(file_path, repo_path, tree=ast_node)
            add_imports(node, imports, graph, repo_path)

            for inheritance_node in ast_node.bases:
                process_inheritance_node(inheritance_node)

            for decorator_node in ast_node.decorator_list:
                process_decorator_node(decorator_node)

            for body_item in ast_node.body:
                if (
                    isinstance(body_item, ast.FunctionDef)
                    and body_item.name == "__init__"
                ):
                    # add imports
                    imports = find_imports(file_path, repo_path, tree=body_item)
                    add_imports(node, imports, graph, repo_path)

                    for decorator_node in body_item.decorator_list:
                        process_decorator_node(decorator_node)

                    for sub_node in ast.walk(body_item):
                        if isinstance(sub_node, ast.Call):
                            if isinstance(sub_node.func, ast.Name):  # function or class
                                add_invoke(sub_node.func.id)
                            if isinstance(
                                sub_node.func, ast.Attribute
                            ):  # member function
                                add_invoke(sub_node.func.attr)
                    break
            break

    return invocations, inheritances


def analyze_invokes(
    node: str, code_tree: ast.AST, graph: nx.MultiDiGraph, repo_path: str
):
    """Analyze function for invocations."""
    caller_name = node.split(":")[-1].split(".")[-1]
    file_path = os.path.join(repo_path, node.split(":")[0])

    # store all the invokes found
    invocations = []

    def add_invoke(func_name: str):
        invocations.append(func_name)

    def process_decorator_node(_decorator_node: ast.AST):
        if isinstance(_decorator_node, ast.Name):
            add_invoke(_decorator_node.id)
        else:
            for _sub_node in ast.walk(_decorator_node):
                if isinstance(_sub_node, ast.Call) and isinstance(
                    _sub_node.func, ast.Name
                ):
                    add_invoke(_sub_node.func.id)
                elif isinstance(_sub_node, ast.Attribute):
                    add_invoke(_sub_node.attr)

    def traverse_call(_node: ast.AST):
        for child in ast.iter_child_nodes(_node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                # Skip inner function/class definition
                continue
            elif isinstance(child, ast.Call):
                if isinstance(child.func, ast.Name):
                    add_invoke(child.func.id)
                elif isinstance(child.func, ast.Attribute):
                    add_invoke(child.func.attr)
            # Recursively traverse child nodes
            traverse_call(child)

    # Traverse AST nodes to find invokes
    for ast_node in ast.walk(code_tree):
        if (
            isinstance(ast_node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and ast_node.name == caller_name
        ):
            # Add imports
            imports = find_imports(file_path, repo_path, tree=ast_node)
            add_imports(node, imports, graph, repo_path)

            # Traverse decorators
            for decorator_node in ast_node.decorator_list:
                process_decorator_node(decorator_node)

            # Traverse all the invokes nodes inside the function body, excluding inner functions and classes
            traverse_call(ast_node)
            break

    return invocations


def build_graph(
    repo_path: str, fuzzy_search: bool = True, global_import: bool = False
) -> nx.MultiDiGraph:
    """
    Build a code knowledge graph from a repository.

    Args:
        repo_path: Path to repository directory
        fuzzy_search: Whether to use fuzzy search for callee resolution
        global_import: Whether to search globally for imported names

    Returns:
        NetworkX MultiDiGraph representing the code knowledge graph
    """
    graph = nx.MultiDiGraph()
    file_nodes = {}

    ## add nodes
    graph.add_node("/", type=NodeType.DIRECTORY.value)
    dir_stack: List[str] = []
    dir_include_stack: List[bool] = []
    for root, _, files in os.walk(repo_path):
        # add directory nodes and edges
        dirname = os.path.relpath(root, repo_path)
        if dirname == ".":
            dirname = "/"
        elif is_skip_dir(dirname):
            continue
        else:
            graph.add_node(dirname, type=NodeType.DIRECTORY.value)
            parent_dirname = os.path.dirname(dirname)
            if parent_dirname == "":
                parent_dirname = "/"
            graph.add_edge(parent_dirname, dirname, type=EdgeType.CONTAINS.value)

        # in reverse step, remove directories that do not contain .py file
        while len(dir_stack) > 0 and not dirname.startswith(dir_stack[-1]):
            if not dir_include_stack[-1]:
                graph.remove_node(dir_stack[-1])
            dir_stack.pop()
            dir_include_stack.pop()
        if dirname != "/":
            dir_stack.append(dirname)
            dir_include_stack.append(False)

        dir_has_py = False
        for file in files:
            if file.endswith(".py"):
                dir_has_py = True

                # add file nodes
                try:
                    file_path = os.path.join(root, file)
                    filename = os.path.relpath(file_path, repo_path)
                    if os.path.islink(file_path):
                        continue
                    else:
                        with open(file_path, "r") as f:
                            file_content = f.read()

                    graph.add_node(
                        filename, type=NodeType.FILE.value, code=file_content
                    )
                    file_nodes[filename] = file_path

                    nodes = analyze_file(file_path)
                except (UnicodeDecodeError, SyntaxError):
                    # Skip the file that cannot decode or parse
                    continue

                # add function/class nodes
                for node in nodes:
                    full_name = f"{filename}:{node['name']}"
                    graph.add_node(
                        full_name,
                        type=node["type"].value,
                        code=node["code"],
                        start_line=node["start_line"],
                        end_line=node["end_line"],
                    )

                # add edges with type=contains
                graph.add_edge(dirname, filename, type=EdgeType.CONTAINS.value)
                for node in nodes:
                    full_name = f"{filename}:{node['name']}"
                    name_list = node["name"].split(".")
                    if len(name_list) == 1:
                        graph.add_edge(
                            filename, full_name, type=EdgeType.CONTAINS.value
                        )
                    else:
                        parent_name = ".".join(name_list[:-1])
                        full_parent_name = f"{filename}:{parent_name}"
                        graph.add_edge(
                            full_parent_name, full_name, type=EdgeType.CONTAINS.value
                        )

        # keep all parent directories
        if dir_has_py:
            for i in range(len(dir_include_stack)):
                dir_include_stack[i] = True

    # check last traversed directory
    while len(dir_stack) > 0:
        if not dir_include_stack[-1]:
            graph.remove_node(dir_stack[-1])
        dir_stack.pop()
        dir_include_stack.pop()

    ## add imports edges (file -> class/function)
    for filename, filepath in file_nodes.items():
        try:
            imports = find_imports(filepath, repo_path)
        except SyntaxError:
            continue
        add_imports(filename, imports, graph, repo_path)

    global_name_dict = defaultdict(list)
    if global_import:
        for node in graph.nodes():
            node_name = node.split(":")[-1].split(".")[-1]
            global_name_dict[node_name].append(node)

    ## add edges start from class/function
    for node, attributes in graph.nodes(data=True):
        if attributes.get("type") not in [
            NodeType.CLASS.value,
            NodeType.FUNCTION.value,
        ]:
            continue

        caller_code_tree = ast.parse(graph.nodes[node]["code"])

        # construct possible callee dict (name -> node) based on graph connectivity
        callee_nodes, callee_alias = find_all_possible_callee(node, graph)
        if fuzzy_search:
            # for nodes with the same suffix, keep every nodes
            callee_name_dict = defaultdict(list)
            for callee_node in set(callee_nodes):
                callee_name = callee_node.split(":")[-1].split(".")[-1]
                callee_name_dict[callee_name].append(callee_node)
            for alias, callee_node in callee_alias.items():
                callee_name_dict[alias].append(callee_node)
        else:
            # for nodes with the same suffix, only keep the nearest node
            callee_name_dict = {
                callee_node.split(":")[-1].split(".")[-1]: callee_node
                for callee_node in callee_nodes[::-1]
            }
            callee_name_dict.update(callee_alias)

        # analysis invokes and inherits, add (top-level) imports edges (class/function -> class/function)
        if attributes.get("type") == NodeType.CLASS.value:
            invocations, inheritances = analyze_init(
                node, caller_code_tree, graph, repo_path
            )
        else:
            invocations = analyze_invokes(node, caller_code_tree, graph, repo_path)
            inheritances = []

        # add invokes edges (class/function -> class/function)
        for callee_name in set(invocations):
            callee_node = callee_name_dict.get(callee_name)
            if callee_node:
                if isinstance(callee_node, list):
                    for callee in callee_node:
                        graph.add_edge(node, callee, type=EdgeType.INVOKES.value)
                else:
                    graph.add_edge(node, callee_node, type=EdgeType.INVOKES.value)
            elif global_import:
                # search from global name dict
                global_fuzzy_nodes = global_name_dict.get(callee_name)
                if global_fuzzy_nodes:
                    for global_fuzzy_node in global_fuzzy_nodes:
                        graph.add_edge(
                            node, global_fuzzy_node, type=EdgeType.INVOKES.value
                        )

        # add inherits edges (class -> class)
        for callee_name in set(inheritances):
            callee_node = callee_name_dict.get(callee_name)
            if callee_node:
                if isinstance(callee_node, list):
                    for callee in callee_node:
                        graph.add_edge(node, callee, type=EdgeType.INHERITS.value)
                else:
                    graph.add_edge(node, callee_node, type=EdgeType.INHERITS.value)
            elif global_import:
                # search from global name dict
                global_fuzzy_nodes = global_name_dict.get(callee_name)
                if global_fuzzy_nodes:
                    for global_fuzzy_node in global_fuzzy_nodes:
                        graph.add_edge(
                            node, global_fuzzy_node, type=EdgeType.INHERITS.value
                        )

    return graph


# Keep the original helpers and relation semantics above. The public builder now
# delegates to the file-owned implementation so full and incremental runs share
# one indexed graph format.
_legacy_build_graph = build_graph


def build_graph(
    repo_path: str, fuzzy_search: bool = True, global_import: bool = False
) -> nx.MultiDiGraph:
    from utils.graph.incremental import build_graph as build_indexed_graph

    return build_indexed_graph(repo_path, fuzzy_search, global_import)
