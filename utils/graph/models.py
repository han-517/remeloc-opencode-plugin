"""
Data models for knowledge graph nodes and edges.
"""

from enum import Enum
from typing import Any, Dict, List, Optional


class NodeType(str, Enum):
    """Types of nodes in the code knowledge graph."""
    DIRECTORY = 'directory'
    FILE = 'file'
    CLASS = 'class'
    FUNCTION = 'function'
    SUMMARY = 'summary'


class EdgeType(str, Enum):
    """Types of edges in the code knowledge graph."""
    CONTAINS = 'contains'
    INHERITS = 'inherits'
    INVOKES = 'invokes'
    IMPORTS = 'imports'
    HAS_SUMMARY = 'has_summary'


class Node:
    """Represents a node in the knowledge graph."""

    def __init__(self,
                 id: str,
                 type: NodeType,
                 properties: Optional[Dict[str, Any]] = None):
        self.id = id
        self.type = type
        self.properties = properties or {}

    def to_dict(self) -> Dict[str, Any]:
        """Convert node to dictionary representation."""
        return {
            'id': self.id,
            'type': self.type.value,
            'properties': self.properties
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'Node':
        """Create node from dictionary representation."""
        return cls(
            id=data['id'],
            type=NodeType(data['type']),
            properties=data.get('properties', {})
        )

    def __repr__(self):
        return f"Node(id='{self.id}', type={self.type}, properties={self.properties})"


class Edge:
    """Represents an edge in the knowledge graph."""

    def __init__(self,
                 source_id: str,
                 target_id: str,
                 type: EdgeType,
                 properties: Optional[Dict[str, Any]] = None):
        self.source_id = source_id
        self.target_id = target_id
        self.type = type
        self.properties = properties or {}

    def to_dict(self) -> Dict[str, Any]:
        """Convert edge to dictionary representation."""
        return {
            'source_id': self.source_id,
            'target_id': self.target_id,
            'type': self.type.value,
            'properties': self.properties
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'Edge':
        """Create edge from dictionary representation."""
        return cls(
            source_id=data['source_id'],
            target_id=data['target_id'],
            type=EdgeType(data['type']),
            properties=data.get('properties', {})
        )

    def __repr__(self):
        return f"Edge(source='{self.source_id}', target='{self.target_id}', type={self.type})"


class KnowledgeGraph:
    """In-memory representation of a knowledge graph."""

    def __init__(self):
        self.nodes: Dict[str, Node] = {}
        self.edges: List[Edge] = []

    def add_node(self, node: Node):
        """Add a node to the graph."""
        self.nodes[node.id] = node

    def add_edge(self, edge: Edge):
        """Add an edge to the graph."""
        self.edges.append(edge)

    def get_node(self, node_id: str) -> Optional[Node]:
        """Get node by ID."""
        return self.nodes.get(node_id)

    def get_edges(self, source_id: Optional[str] = None,
                  target_id: Optional[str] = None,
                  edge_type: Optional[EdgeType] = None) -> List[Edge]:
        """Get edges with optional filters."""
        result = self.edges
        if source_id:
            result = [e for e in result if e.source_id == source_id]
        if target_id:
            result = [e for e in result if e.target_id == target_id]
        if edge_type:
            result = [e for e in result if e.type == edge_type]
        return result

    def to_dict(self) -> Dict[str, Any]:
        """Convert graph to dictionary representation."""
        return {
            'nodes': [node.to_dict() for node in self.nodes.values()],
            'edges': [edge.to_dict() for edge in self.edges]
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'KnowledgeGraph':
        """Create graph from dictionary representation."""
        graph = cls()
        for node_data in data['nodes']:
            graph.add_node(Node.from_dict(node_data))
        for edge_data in data['edges']:
            graph.add_edge(Edge.from_dict(edge_data))
        return graph
