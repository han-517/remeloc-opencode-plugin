"""
Pickle storage backend for knowledge graphs.
"""

import os
import pickle
from typing import Union

import networkx as nx

from utils.graph.models import KnowledgeGraph
from utils.storage.base import StorageBackend


class PickleBackend(StorageBackend):
    """Storage backend that saves graphs as pickle files."""

    def __init__(self, base_dir: str = "index_data/graph_index"):
        """
        Initialize pickle backend.

        Args:
            base_dir: Base directory for storing pickle files
        """
        self.base_dir = base_dir
        os.makedirs(base_dir, exist_ok=True)

    def _get_filepath(self, identifier: str) -> str:
        """Get file path for a graph identifier."""
        # Sanitize identifier for filename
        safe_id = identifier.replace('/', '__').replace(':', '_')
        return os.path.join(self.base_dir, f"{safe_id}.pkl")

    def save_graph(self,
                   graph: Union[nx.MultiDiGraph, KnowledgeGraph],
                   identifier: str,
                   **kwargs):
        """
        Save graph as pickle file.

        Args:
            graph: NetworkX graph or KnowledgeGraph object
            identifier: Unique identifier for the graph
            **kwargs: Additional arguments (ignored)
        """
        filepath = self._get_filepath(identifier)

        # Convert KnowledgeGraph to NetworkX if needed
        if isinstance(graph, KnowledgeGraph):
            graph = self.convert_to_networkx(graph)

        # Save as pickle
        with open(filepath, 'wb') as f:
            pickle.dump(graph, f)

    def load_graph(self,
                   identifier: str,
                   **kwargs) -> Union[nx.MultiDiGraph, KnowledgeGraph]:
        """
        Load graph from pickle file.

        Args:
            identifier: Unique identifier for the graph
            **kwargs: Additional arguments:
                - as_knowledge_graph: If True, return KnowledgeGraph object (default: False)

        Returns:
            NetworkX graph or KnowledgeGraph object
        """
        filepath = self._get_filepath(identifier)
        if not os.path.exists(filepath):
            raise FileNotFoundError(f"Graph file not found: {filepath}")

        with open(filepath, 'rb') as f:
            graph = pickle.load(f)

        # Convert to KnowledgeGraph if requested
        as_kg = kwargs.get('as_knowledge_graph', False)
        if as_kg and isinstance(graph, nx.MultiDiGraph):
            return self.convert_to_knowledge_graph(graph)

        return graph

    def delete_graph(self, identifier: str, **kwargs):
        """
        Delete pickle file.

        Args:
            identifier: Unique identifier for the graph
            **kwargs: Additional arguments (ignored)
        """
        filepath = self._get_filepath(identifier)
        if os.path.exists(filepath):
            os.remove(filepath)

    def graph_exists(self, identifier: str, **kwargs) -> bool:
        """
        Check if pickle file exists.

        Args:
            identifier: Unique identifier for the graph
            **kwargs: Additional arguments (ignored)

        Returns:
            True if file exists, False otherwise
        """
        filepath = self._get_filepath(identifier)
        return os.path.exists(filepath)

    def list_graphs(self, **kwargs) -> list:
        """
        List all graphs in storage.

        Args:
            **kwargs: Additional arguments (ignored)

        Returns:
            List of graph identifiers (without .pkl extension)
        """
        graphs = []
        for filename in os.listdir(self.base_dir):
            if filename.endswith('.pkl'):
                # Remove .pkl extension and restore original identifier
                # Note: This is an approximation since we sanitized the identifier
                identifier = filename[:-4]
                graphs.append(identifier)
        return graphs
