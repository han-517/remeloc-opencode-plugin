"""
Abstract base class for storage backends.
"""

from abc import ABC, abstractmethod
from typing import Union

import networkx as nx

from utils.graph.models import Edge, KnowledgeGraph, Node


class StorageBackend(ABC):
    """Abstract storage backend for knowledge graphs."""

    @abstractmethod
    def save_graph(self,
                   graph: Union[nx.MultiDiGraph, KnowledgeGraph],
                   identifier: str,
                   **kwargs):
        """
        Save a graph to storage.

        Args:
            graph: NetworkX graph or KnowledgeGraph object
            identifier: Unique identifier for the graph (e.g., repo name)
            **kwargs: Additional backend-specific arguments
        """
        pass

    @abstractmethod
    def load_graph(self,
                   identifier: str,
                   **kwargs) -> Union[nx.MultiDiGraph, KnowledgeGraph]:
        """
        Load a graph from storage.

        Args:
            identifier: Unique identifier for the graph
            **kwargs: Additional backend-specific arguments

        Returns:
            NetworkX graph or KnowledgeGraph object
        """
        pass

    @abstractmethod
    def delete_graph(self, identifier: str, **kwargs):
        """
        Delete a graph from storage.

        Args:
            identifier: Unique identifier for the graph
            **kwargs: Additional backend-specific arguments
        """
        pass

    @abstractmethod
    def graph_exists(self, identifier: str, **kwargs) -> bool:
        """
        Check if a graph exists in storage.

        Args:
            identifier: Unique identifier for the graph
            **kwargs: Additional backend-specific arguments

        Returns:
            True if graph exists, False otherwise
        """
        pass

    @abstractmethod
    def list_graphs(self, **kwargs) -> list:
        """
        List all graphs in storage.

        Args:
            **kwargs: Additional backend-specific arguments

        Returns:
            List of graph identifiers
        """
        pass

    def convert_to_knowledge_graph(self, nx_graph: nx.MultiDiGraph) -> KnowledgeGraph:
        """
        Convert NetworkX graph to KnowledgeGraph model.

        Args:
            nx_graph: NetworkX MultiDiGraph

        Returns:
            KnowledgeGraph object
        """
        kg = KnowledgeGraph()

        # Convert nodes
        for node_id, attrs in nx_graph.nodes(data=True):
            node_type = attrs.get('type', 'unknown')
            # Map node type string to NodeType enum
            try:
                from utils.graph.models import NodeType
                type_enum = NodeType(node_type)
            except ValueError:
                # Fallback to FILE for unknown types
                type_enum = NodeType.FILE

            properties = {k: v for k, v in attrs.items() if k != 'type'}
            kg.add_node(Node(id=node_id, type=type_enum, properties=properties))

        # Convert edges
        for u, v, _key, attrs in nx_graph.edges(keys=True, data=True):
            edge_type = attrs.get('type', 'unknown')
            try:
                from utils.graph.models import EdgeType
                type_enum = EdgeType(edge_type)
            except ValueError:
                # Fallback to IMPORTS for unknown types
                type_enum = EdgeType.IMPORTS

            properties = {k: v for k, v in attrs.items() if k != 'type'}
            kg.add_edge(Edge(source_id=u, target_id=v, type=type_enum, properties=properties))

        return kg

    def convert_to_networkx(self, kg: KnowledgeGraph) -> nx.MultiDiGraph:
        """
        Convert KnowledgeGraph model to NetworkX graph.

        Args:
            kg: KnowledgeGraph object

        Returns:
            NetworkX MultiDiGraph
        """
        nx_graph = nx.MultiDiGraph()

        # Add nodes
        for node in kg.nodes.values():
            attrs = {'type': node.type.value}
            attrs.update(node.properties)
            nx_graph.add_node(node.id, **attrs)

        # Add edges
        for edge in kg.edges:
            attrs = {'type': edge.type.value}
            attrs.update(edge.properties)
            nx_graph.add_edge(edge.source_id, edge.target_id, **attrs)

        return nx_graph
