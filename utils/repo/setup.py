"""
Repository setup utilities for loading instance data and setting up repositories.
"""

import os
from typing import Any, Dict, Optional

from utils.repo.git_manager import setup_github_repo


def _load_dataset(dataset_name: str, split: str):
    """Import datasets lazily to avoid optional heavy imports at module load time."""

    from datasets import load_dataset

    return load_dataset(dataset_name, split=split)


def load_instances(
    dataset_name: str = "princeton-nlp/SWE-bench_Lite",
    split: str = "test",
) -> Dict[str, Dict[str, Any]]:
    """
    Load instances from a dataset.

    Args:
        dataset_name: HuggingFace dataset name
        split: Dataset split

    Returns:
        Dictionary mapping instance_id to instance data
    """
    data = _load_dataset(dataset_name, split)
    return {d["instance_id"]: d for d in data}


def load_instance(
    instance_id: str,
    dataset_name: str = "princeton-nlp/SWE-bench_Lite",
    split: str = "test",
) -> Dict[str, Any]:
    """
    Load a single instance from dataset.

    Args:
        instance_id: Instance ID to load
        dataset_name: HuggingFace dataset name
        split: Dataset split

    Returns:
        Instance data dictionary
    """
    data = load_instances(dataset_name, split=split)
    return data[instance_id]


def setup_repo(
    instance_data: Optional[Dict[str, Any]] = None,
    instance_id: str = None,
    repo_base_dir: Optional[str] = None,
    dataset: str = "princeton-nlp/SWE-bench_Lite",
    split: str = "test",
) -> str:
    """
    Setup a repository for an instance.

    Args:
        instance_data: Instance data dictionary (optional)
        instance_id: Instance ID (optional, used if instance_data not provided)
        repo_base_dir: Base directory for repositories
        dataset: Dataset name
        split: Dataset split

    Returns:
        Path to the setup repository

    Raises:
        AssertionError: If neither instance_data nor instance_id is provided
    """
    assert (
        instance_data or instance_id
    ), "Either instance_data or instance_id must be provided"
    if not instance_data:
        instance_data = load_instance(instance_id, dataset, split)

    if not repo_base_dir:
        repo_base_dir = os.getenv("REPO_DIR", "/tmp/repos")

    if dataset == "princeton-nlp/SWE-bench_Lite" and split == "test":
        repo_dir_name = instance_data["repo"].replace("/", "__")
        github_repo_path = f"swe-bench/{repo_dir_name}"
    else:
        github_repo_path = instance_data["repo"]

    return setup_github_repo(
        repo=github_repo_path,
        base_commit=instance_data["base_commit"],
        base_dir=repo_base_dir,
    )
