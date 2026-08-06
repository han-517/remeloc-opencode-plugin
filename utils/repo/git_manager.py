"""
Git repository management utilities.
"""

import logging
import os
import shutil
import subprocess
import time

logger = logging.getLogger(__name__)

def get_repo_dir_name(repo: str) -> str:
    """Convert repository name to directory name."""
    return repo.replace("/", "_")

def setup_github_repo(repo: str, base_commit: str, base_dir: str = "/tmp/repos") -> str:
    """
    Setup a GitHub repository by cloning and checking out a specific commit.

    Args:
        repo: Repository name in format 'owner/name'
        base_commit: Commit hash to checkout
        base_dir: Base directory for cloning

    Returns:
        Path to the cloned repository
    """
    repo_name = get_repo_dir_name(repo)
    repo_url = f"https://github.com/{repo}.git"
    path = f"{base_dir}/{repo_name}"
    logger.info(
        f"Clone Github repo {repo_url} to {path} and checkout commit {base_commit}"
    )
    if not os.path.exists(path):
        os.makedirs(path)
        logger.info(f"Directory '{path}' was created.")
    maybe_clone(repo_url, path)
    checkout_commit(path, base_commit)
    return path

def maybe_clone(repo_url: str, repo_dir: str):
    """
    Clone a repository if it doesn't already exist.

    Args:
        repo_url: Git repository URL
        repo_dir: Directory to clone into

    Raises:
        ValueError: If cloning fails
    """
    if not os.path.exists(f"{repo_dir}/.git"):
        logger.info(f"Cloning repo '{repo_url}'")

        clone_cmds = [
            ["git", "clone", repo_url, repo_dir],
            ["git", "clone", "--filter=blob:none", repo_url, repo_dir],
            [
                "git",
                "-c",
                "http.version=HTTP/1.1",
                "clone",
                "--filter=blob:none",
                repo_url,
                repo_dir,
            ],
        ]

        last_error = None
        max_attempts = 3
        for cmd in clone_cmds:
            for attempt in range(1, max_attempts + 1):
                try:
                    subprocess.run(
                        cmd,
                        check=True,
                        text=True,
                        capture_output=True,
                    )
                except subprocess.CalledProcessError as exc:
                    last_error = exc
                    stderr = exc.stderr or ""
                    logger.warning(
                        "Clone command failed (attempt %d/%d) [%s]: %s",
                        attempt,
                        max_attempts,
                        " ".join(cmd),
                        stderr.strip(),
                    )
                    # Remove partially cloned directory so the next attempt is clean.
                    if os.path.exists(repo_dir) and not os.path.exists(
                        f"{repo_dir}/.git"
                    ):
                        shutil.rmtree(repo_dir, ignore_errors=True)
                    if attempt < max_attempts:
                        time.sleep(attempt)  # simple backoff
                        continue
                    break
                else:
                    logger.info("Repo '%s' was cloned to '%s'", repo_url, repo_dir)
                    return

        if last_error is not None:
            raise ValueError(
                f"Failed to clone repo '{repo_url}' to '{repo_dir}'"
            ) from last_error

def pull_latest(repo_dir: str):
    """Pull latest changes from remote."""
    subprocess.run(
        ["git", "pull"],
        cwd=repo_dir,
        check=True,
        text=True,
        capture_output=True,
    )

def clean_and_reset_state(repo_dir: str):
    """Clean and reset repository state."""
    subprocess.run(
        ["git", "clean", "-fd"],
        cwd=repo_dir,
        check=True,
        text=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "reset", "--hard"],
        cwd=repo_dir,
        check=True,
        text=True,
        capture_output=True,
    )

def create_branch(repo_dir: str, branch_name: str):
    """Create a new branch."""
    try:
        subprocess.run(
            ["git", "branch", branch_name],
            cwd=repo_dir,
            check=True,
            text=True,
            capture_output=True,
        )
    except subprocess.CalledProcessError as e:
        logger.error(e.stderr)
        raise e

def create_and_checkout_branch(repo_dir: str, branch_name: str):
    """Create and checkout a new branch if it doesn't exist."""
    try:
        branches = subprocess.run(
            ["git", "branch"],
            cwd=repo_dir,
            check=True,
            text=True,
            capture_output=True,
        ).stdout.split("\n")
        branches = [branch.strip() for branch in branches]
        if branch_name in branches:
            subprocess.run(
                ["git", "checkout", branch_name],
                cwd=repo_dir,
                check=True,
                text=True,
                capture_output=True,
            )
        else:
            subprocess.run(
                ["git", "checkout", "-b", branch_name],
                cwd=repo_dir,
                check=True,
                text=True,
                capture_output=True,
            )
    except subprocess.CalledProcessError as e:
        logger.error(e.stderr)
        raise e

def commit_changes(repo_dir: str, commit_message: str):
    """Commit changes with given message."""
    subprocess.run(
        ["git", "commit", "-m", commit_message, "--no-verify"],
        cwd=repo_dir,
        check=True,
        text=True,
        capture_output=True,
    )

def checkout_branch(repo_dir: str, branch_name: str):
    """Checkout an existing branch."""
    subprocess.run(
        ["git", "checkout", branch_name],
        cwd=repo_dir,
        check=True,
        text=True,
        capture_output=True,
    )

def push_branch(repo_dir: str, branch_name: str):
    """Push branch to remote."""
    subprocess.run(
        ["git", "push", "origin", branch_name, "--no-verify"],
        cwd=repo_dir,
        check=True,
        text=True,
        capture_output=True,
    )

def get_diff(repo_dir: str) -> str:
    """Get diff of current changes."""
    output = subprocess.run(
        ["git", "diff"], cwd=repo_dir, check=True, text=True, capture_output=True
    )
    return output.stdout

def stage_all_files(repo_dir: str):
    """Stage all files for commit."""
    subprocess.run(
        ["git", "add", "."], cwd=repo_dir, check=True, text=True, capture_output=True
    )

def checkout_commit(repo_dir: str, commit_hash: str):
    """
    Checkout a specific commit.

    Args:
        repo_dir: Repository directory
        commit_hash: Commit hash to checkout

    Raises:
        subprocess.CalledProcessError: If checkout fails
    """
    try:
        subprocess.run(
            ["git", "reset", "--hard", commit_hash],
            cwd=repo_dir,
            check=True,
            text=True,
            capture_output=True,
        )
    except subprocess.CalledProcessError as e:
        logger.error(e.stderr)
        raise e

def create_and_checkout_new_branch(repo_dir: str, branch_name: str):
    """Create and checkout a new branch."""
    try:
        subprocess.run(
            ["git", "checkout", "-b", branch_name],
            cwd=repo_dir,
            check=True,
            text=True,
            capture_output=True,
        )
    except subprocess.CalledProcessError as e:
        logger.error(e.stderr)
        raise e

def setup_repo_from_url(repo_url: str, repo_dir: str, branch_name: str = "master"):
    """Setup repository from URL."""
    maybe_clone(repo_url, repo_dir)
    clean_and_reset_state(repo_dir)
    checkout_branch(repo_dir, branch_name)
    pull_latest(repo_dir)

def clean_and_reset_repo(repo_dir: str, branch_name: str = "master"):
    """Clean and reset repository."""
    clean_and_reset_state(repo_dir)
    checkout_branch(repo_dir, branch_name)
    pull_latest(repo_dir)
