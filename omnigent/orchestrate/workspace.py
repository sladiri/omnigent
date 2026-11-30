"""Task worktrees and handoffs: git branches are the durable, verifiable handoff channel."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

from omnigent.workflows.operations import _git

HANDOFF_DIR = ".orch"
HANDOFF_STATUSES = frozenset({"done", "partial", "blocked", "split"})
CHECK_TIMEOUT_S = 600
MAX_HANDOFF_BYTES = 64 * 1024


class WorkspaceError(RuntimeError):
    """A worktree could not be prepared, e.g. predecessor branches conflict."""


def handoff_file(key: str) -> str:
    """Per-task handoff path; distinct paths keep predecessor merges free of conflicts."""
    return f"{HANDOFF_DIR}/{key}.json"


def task_branch(run_id: str, key: str) -> str:
    """Branch that carries one task's work, e.g. ``orch/demo-1/parser``."""
    return f"orch/{run_id}/{key}"


def worktree_path(repository: Path, run_id: str, key: str) -> Path:
    """Sibling directory of the repository that holds the task's worktree."""
    return repository.parent / f".orch-{repository.name}-{run_id}" / key


def prepare_worktree(
    repository: Path, base: str, run_id: str, key: str, predecessors: list[str]
) -> Path:
    """Create the task worktree once: ``base`` plus every predecessor branch merged in.

    A later attempt of the same task reuses the worktree, so committed and uncommitted work
    survives rotation.

    :param repository: Main checkout of the run's repository.
    :param base: Branch to start from, e.g. ``"main"``.
    :param predecessors: Keys of the task's dependencies, whose branches carry their accepted work.
    :returns: The worktree path.
    :raises WorkspaceError: When a predecessor merge conflicts (the run blocks this task).
    """
    path = worktree_path(repository, run_id, key)
    if not (path / ".git").exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        branch = task_branch(run_id, key)
        exists = (
            subprocess.run(
                ["git", "-C", str(repository), "rev-parse", "--verify", "--quiet", branch],
                capture_output=True,
                check=False,
            ).returncode
            == 0
        )
        _git(
            repository,
            "worktree",
            "add",
            *(() if exists else ("-b", branch)),
            str(path),
            branch if exists else base,
        )
    for (
        predecessor
    ) in predecessors:  # also on reuse: a split task waits for subtasks created later
        merged_already = (
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(path),
                    "merge-base",
                    "--is-ancestor",
                    task_branch(run_id, predecessor),
                    "HEAD",
                ],
                capture_output=True,
                check=False,
            ).returncode
            == 0
        )
        if merged_already:
            continue
        merged = subprocess.run(
            [
                "git",
                "-C",
                str(path),
                "-c",
                "user.name=omnigent-orch",
                "-c",
                "user.email=orch@localhost",
                "-c",
                "commit.gpgsign=false",  # an unattended merge must never wait for a signing prompt
                "merge",
                "--no-edit",
                "--no-ff",
                task_branch(run_id, predecessor),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if merged.returncode:
            subprocess.run(
                ["git", "-C", str(path), "merge", "--abort"], capture_output=True, check=False
            )
            raise WorkspaceError(
                f"merging {predecessor} into {key} conflicts: {merged.stdout[-300:]}"
            )
    return path


@dataclass(frozen=True)
class Handoff:
    """A committed handoff: worktree HEAD, the commit that last changed the file, and its data."""

    head: str
    commit: str
    data: dict


def _git_out(path: Path, *args: str) -> str | None:
    done = subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, text=True, check=False
    )
    return done.stdout.strip() if done.returncode == 0 else None


def committed_handoff(path: Path, key: str) -> Handoff | None:
    """The handoff committed in the worktree; ``None`` when absent, oversized or malformed.

    Only committed handoffs count: an uncommitted file is not a durable artifact.
    """
    head = _git_out(path, "rev-parse", "HEAD")
    commit = _git_out(path, "log", "-1", "--format=%H", "--", handoff_file(key))
    size = _git_out(path, "cat-file", "-s", f"HEAD:{handoff_file(key)}")
    if not head or not commit or not size or int(size) > MAX_HANDOFF_BYTES:
        return None
    try:
        data = json.loads(_git_out(path, "show", f"HEAD:{handoff_file(key)}") or "")
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or data.get("status") not in HANDOFF_STATUSES:
        return None
    return Handoff(head, commit, data)


def is_ancestor(path: Path, older: str, newer: str) -> bool:
    """Whether ``older`` is ``newer`` or one of its ancestors."""
    return (
        subprocess.run(
            ["git", "-C", str(path), "merge-base", "--is-ancestor", older, newer],
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


def uncommitted_changes(path: Path) -> list[str]:
    """Paths with uncommitted or untracked changes; acceptance requires none."""
    status = _git_out(path, "status", "--porcelain") or ""
    return [line[3:] for line in status.splitlines() if line.strip()]


def run_check(path: Path, command: str) -> tuple[bool, str]:
    """Run a task's acceptance command in its worktree; returns ``(passed, output tail)``."""
    try:
        completed = subprocess.run(
            ["/bin/sh", "-c", command],
            cwd=path,
            capture_output=True,
            text=True,
            timeout=CHECK_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, f"check timed out after {CHECK_TIMEOUT_S}s"
    return completed.returncode == 0, (completed.stdout + completed.stderr)[-1500:]
