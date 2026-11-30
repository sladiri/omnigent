"""Run definition for the orchestrate controller: goal, task graph and safety limits."""

from __future__ import annotations

import json
import re
from collections.abc import Set
from dataclasses import dataclass, field
from pathlib import Path

import yaml

KEY_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
PLAN_TASK_KEY = "plan"
MAX_TITLE_CHARS, MAX_BRIEF_CHARS, MAX_CHECK_CHARS = 200, 4000, 500


class PlanError(ValueError):
    """A run definition or a proposed task graph is invalid."""


@dataclass(frozen=True)
class TaskSpec:
    """One unit of work: a fresh worker session per attempt.

    :param key: Stable task key within the run, e.g. ``"parser"``.
    :param title: Short title for the tracker.
    :param brief: What the worker must achieve and how it is accepted.
    :param depends_on: Keys of tasks that must close first.
    :param check: Optional shell command run in the task worktree; exit 0 accepts the work.
    """

    key: str
    title: str
    brief: str
    depends_on: tuple[str, ...] = ()
    check: str | None = None


@dataclass(frozen=True)
class Limits:
    """Safety ceilings; every count survives a controller restart."""

    max_concurrency: int = 2
    max_launches: int = 12
    max_retries: int = 1
    max_rotations: int = 2
    max_nudges: int = 1
    max_tasks: int = 12
    context_threshold: float = 0.5
    handoff_chars: int = 3000
    brief_chars: int = 12000
    attempt_timeout_s: int = 3600
    min_rotation_growth: float = 0.05
    max_brief_retries: int = 3


@dataclass(frozen=True)
class RunPlan:
    """An approved goal with its scope and limits.

    :param run_id: Run identifier, e.g. ``"demo-1"``; scopes tracker labels, branches and sessions.
    :param goal: The approved objective.
    :param repo: Git repository the tasks work in (its main checkout).
    :param base: Branch the task worktrees start from.
    :param server: Omnigent server URL.
    :param host_id: Host that runs the workers.
    :param agent: Worker agent name, e.g. ``"claude-native-ui"``.
    :param tasks: Static graph; empty means a planner task decomposes the goal.
    """

    run_id: str
    goal: str
    repo: Path
    base: str
    server: str
    host_id: str
    agent: str = "claude-native-ui"
    tasks: tuple[TaskSpec, ...] = ()
    limits: Limits = field(default_factory=Limits)
    # Managed placement: workers run in sandbox VMs that clone task branches from this remote.
    remote: str | None = None


def parse_tasks(
    raw: list[dict], *, existing: Set[str] = frozenset(), limits: Limits
) -> tuple[TaskSpec, ...]:
    """Validate a proposed task list against keys already in the run.

    :param raw: Task dicts with ``key``, ``title``, ``brief`` and optional ``depends_on`` and
    ``check``.
    :param existing: Keys already in the run; new tasks may depend on them but not reuse them.
    :param limits: The run's limits (``max_tasks`` bounds the whole graph).
    :returns: The parsed tasks.
    :raises PlanError: On a bad key, duplicate, unknown dependency, cycle or too many tasks.
    """
    if not isinstance(raw, list) or not raw:
        raise PlanError("a task list must be a non-empty list")
    tasks = []
    for item in raw:  # proposals come from agents: validate types and sizes, never trust them
        if not isinstance(item, dict):
            raise PlanError(f"task entry is not an object: {str(item)[:80]!r}")
        key, title, brief = item.get("key"), item.get("title"), item.get("brief")
        if not isinstance(key, str) or not KEY_PATTERN.match(key) or key == PLAN_TASK_KEY:
            raise PlanError(f"invalid task key {str(key)[:60]!r}")
        if (
            not isinstance(title, str)
            or not isinstance(brief, str)
            or not title.strip()
            or not brief.strip()
        ):
            raise PlanError(f"task {key} needs a title and a brief (strings)")
        title = title.strip()
        if (
            title.startswith("-")
            or any(ord(c) < 32 for c in title)
            or len(title) > MAX_TITLE_CHARS
        ):
            raise PlanError(f"task {key} has an invalid title")
        if len(brief) > MAX_BRIEF_CHARS:
            raise PlanError(f"task {key} brief exceeds {MAX_BRIEF_CHARS} characters")
        depends = item.get("depends_on") or []
        if not isinstance(depends, list) or not all(isinstance(d, str) for d in depends):
            raise PlanError(f"task {key} depends_on must be a list of keys")
        check = item.get("check")
        if check is not None and (not isinstance(check, str) or len(check) > MAX_CHECK_CHARS):
            raise PlanError(
                f"task {key} check must be a command of at most {MAX_CHECK_CHARS} chars"
            )
        tasks.append(TaskSpec(key, title, brief.strip(), tuple(depends), check or None))
    keys = [t.key for t in tasks]
    if len(set(keys)) != len(keys) or set(keys) & set(existing):
        raise PlanError("task keys must be unique within the run")
    if len(keys) + len(existing) > limits.max_tasks:
        raise PlanError(f"the graph would exceed max_tasks={limits.max_tasks}")
    known = set(keys) | set(existing)
    for task in tasks:
        unknown = set(task.depends_on) - known
        if unknown:
            raise PlanError(f"task {task.key} depends on unknown {sorted(unknown)}")
    _reject_cycles(tasks)
    return tuple(tasks)


def _reject_cycles(tasks: tuple[TaskSpec, ...] | list[TaskSpec]) -> None:
    edges = {t.key: [d for d in t.depends_on if d in {x.key for x in tasks}] for t in tasks}
    state: dict[str, int] = {}

    def visit(key: str) -> None:
        if state.get(key) == 1:
            raise PlanError(f"dependency cycle through {key}")
        if state.get(key) == 2:
            return
        state[key] = 1
        for dep in edges[key]:
            visit(dep)
        state[key] = 2

    for key in edges:
        visit(key)


def load_plan(path: Path) -> RunPlan:
    """Load a run definition from YAML or JSON.

    :param path: File path, e.g. ``Path("run.yaml")``.
    :returns: The validated plan.
    :raises PlanError: When required fields are missing or the graph is invalid.
    """
    data = (
        yaml.safe_load(path.read_text())
        if path.suffix in (".yaml", ".yml")
        else json.loads(path.read_text())
    )
    if not isinstance(data, dict):
        raise PlanError("run definition must be a mapping")
    remote = data.get("remote")
    for name in ("run_id", "goal", "repo", "base", "server") + (() if remote else ("host_id",)):
        if not data.get(name):
            raise PlanError(f"missing {name}")
    if remote and not (
        str(remote).startswith(("https://", "git@")) and "@" not in str(remote)[8:]
    ):
        raise PlanError("remote must be an https:// or git@ repository URL without credentials")
    run_id = str(data["run_id"])
    if not KEY_PATTERN.match(run_id):
        raise PlanError(f"invalid run_id {run_id!r}")
    known = {f.name for f in Limits.__dataclass_fields__.values()}
    raw_limits = data.get("limits") or {}
    if set(raw_limits) - known:
        raise PlanError(f"unknown limits {sorted(set(raw_limits) - known)}")
    limits = Limits(**raw_limits)
    if not 0 < limits.context_threshold <= 1:
        raise PlanError("context_threshold must be in (0, 1]")
    tasks = parse_tasks(data["tasks"], limits=limits) if data.get("tasks") else ()
    return RunPlan(
        run_id,
        str(data["goal"]),
        Path(data["repo"]).expanduser().resolve(),
        str(data["base"]),
        str(data["server"]).rstrip("/"),
        str(data.get("host_id") or ""),
        str(data.get("agent") or "claude-native-ui"),
        tasks,
        limits,
        str(remote) if remote else None,
    )
