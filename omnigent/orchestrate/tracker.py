"""Run-scoped access to an existing Beads tracker: the authoritative task graph.

Fixed argv only (never ``--force``), explicit IDs, and every write checks that the issue carries
this run's
label, so session journals and unrelated issues stay untouched.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ISSUE_ID = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]*$")
JOURNAL_LABELS = frozenset({"session", "agent-journal"})
# br exit codes observed with br 0.5.2 (experiments/beads_semantics.sh).
EXIT_BLOCKED, EXIT_CONFLICT, EXIT_CYCLE = 3, 4, 5


class TrackerError(RuntimeError):
    """A Beads command failed or an issue is outside this run."""

    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Issue:
    """The fields the controller reads from one issue."""

    id: str
    title: str
    status: str
    labels: frozenset[str]
    assignee: str | None
    description: str = ""


def beads_database(repository: Path) -> Path:
    """Return the repository's existing Beads database; never initializes one.

    :param repository: Any path inside the repository's main checkout, e.g.
    ``Path("~/repos/demo")``.
    :returns: Absolute path of the ``.beads`` database file.
    :raises TrackerError: When no local Beads database exists.
    """
    beads = repository.expanduser().resolve() / ".beads"
    if not beads.is_dir() or beads.is_symlink():
        raise TrackerError(f"no local Beads tracker in {repository}")
    metadata = beads / "metadata.json"
    name = (
        json.loads(metadata.read_text()).get("database", "beads.db")
        if metadata.is_file()
        else "beads.db"
    )
    database = beads / str(name)
    if Path(str(name)).name != name or not database.is_file():
        raise TrackerError(f"no Beads database {name!r} in {beads}")
    return database


class Tracker:
    """Beads operations for one orchestration run.

    :param repository: Repository whose existing tracker holds the run.
    :param run_id: Run identifier; issues carry the label ``orch-run:<run_id>``.
    """

    def __init__(self, repository: Path, run_id: str) -> None:
        self.repository = repository.expanduser().resolve()
        self.database = beads_database(self.repository)
        self.run_label = f"orch-run:{run_id}"
        self.actor = f"omnigent-orch:{run_id}"
        self._env = {k: v for k, v in os.environ.items() if not k.startswith(("BEADS_", "BR_"))}

    def _br(self, *args: str) -> Any:
        completed = subprocess.run(
            [
                "/usr/bin/env",
                "br",
                "--db",
                str(self.database),
                "--json",
                "--actor",
                self.actor,
                *args,
            ],
            cwd=self.repository,
            env=self._env,
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode:
            raise TrackerError(
                (completed.stdout or completed.stderr).strip()[:500], completed.returncode
            )
        return json.loads(completed.stdout) if completed.stdout.strip() else None

    @staticmethod
    def _issue(data: object) -> Issue:
        record = data[0] if isinstance(data, list) else data
        if not isinstance(record, dict) or "id" not in record:
            raise TrackerError(f"unexpected br output: {str(data)[:200]}")
        return Issue(
            record["id"],
            record.get("title", ""),
            record.get("status", ""),
            frozenset(record.get("labels") or ()),
            record.get("assignee"),
            record.get("description") or "",
        )

    def show(self, issue_id: str) -> Issue:
        """Read one issue of this run.

        :raises TrackerError: For a malformed ID or an issue outside this run.
        """
        if not ISSUE_ID.match(issue_id):
            raise TrackerError(f"invalid issue id {issue_id!r}")
        issue = self._issue(self._br("show", issue_id))
        if self.run_label not in issue.labels or issue.labels & JOURNAL_LABELS:
            raise TrackerError(f"{issue_id} is not an issue of this run")
        return issue

    def run_issues(self) -> list[Issue]:
        """Every issue of this run (epic and tasks), any status."""
        return self._labelled()

    def _labelled(self) -> list[Issue]:
        data = self._br("list", "--all", "--label", self.run_label, "--limit", "500")
        records = data if isinstance(data, list) else (data or {}).get("issues", [])
        return [self._issue(r) for r in records]

    def find(self, label: str) -> Issue | None:
        """Return the run issue carrying ``label``, e.g. ``"orch-task:parser"``."""
        matches = [i for i in self._labelled() if label in i.labels]
        if len(matches) > 1:
            raise TrackerError(f"several issues carry {label}")
        return matches[0] if matches else None

    def ensure_epic(self, goal: str) -> Issue:
        """Return the run's epic, creating it once."""
        existing = self.find("orch-epic")
        if existing:
            return existing
        created = self._issue(
            self._br(
                "create",
                f"--title={' '.join(goal.split())[:200]}",
                "-t",
                "epic",
                "-l",
                f"orch,orch-epic,{self.run_label}",
                "-d",
                goal,
            )
        )
        return self.show(created.id)

    def ensure_task(
        self, epic: Issue, key: str, title: str, description: str, split_of: str | None = None
    ) -> Issue:
        """Return the task issue for ``key``, creating it once under the epic.

        :param split_of: Key of the task whose split proposed this one, recorded as a label.
        """
        existing = self.find(f"orch-task:{key}")
        if existing:
            return existing
        labels = f"orch,{self.run_label},orch-task:{key}" + (
            f",orch-split-of:{split_of}" if split_of else ""
        )
        created = self._issue(
            self._br(
                "create",
                f"--title={title}",
                "-t",
                "task",
                "--parent",
                epic.id,
                "-l",
                labels,
                "-d",
                description,
            )
        )
        return self.show(created.id)

    def add_dependency(self, issue_id: str, prerequisite_id: str) -> None:
        """Make ``issue_id`` wait for ``prerequisite_id``; idempotent; a cycle raises (code 5)."""
        self.show(issue_id), self.show(prerequisite_id)
        try:
            self._br("dep", "add", issue_id, prerequisite_id)
        except TrackerError as error:
            if error.code == EXIT_CYCLE or "already" not in str(error).lower():
                raise

    def ready_ids(self) -> set[str]:
        """IDs of this run's open, unblocked, unclaimed tasks."""
        data = self._br("ready", "--label", self.run_label, "--limit", "500")
        records = data if isinstance(data, list) else (data or {}).get("issues", [])
        return {r["id"] for r in records if "orch-epic" not in (r.get("labels") or [])}

    def claim(self, issue_id: str) -> bool:
        """Claim for this controller; ``False`` when another actor holds it."""
        issue = self.show(issue_id)
        if issue.assignee == self.actor and issue.status == "in_progress":
            return True
        try:
            self._br("update", issue_id, "--claim")
        except TrackerError as error:
            if error.code == EXIT_CONFLICT:
                return False
            raise
        return self.show(issue_id).assignee == self.actor

    def release(self, issue_id: str) -> None:
        """Return a claimed task to the open pool, e.g. after it was split into subtasks."""
        self.show(issue_id)
        self._br("update", issue_id, "--status", "open", "--assignee", "")

    def describe(self, issue_id: str, description: str) -> None:
        """Replace a run task's description (its stored spec)."""
        self.show(issue_id)
        self._br("update", issue_id, "--description", description)

    def comment(self, issue_id: str, text: str) -> None:
        """Record a handoff or outcome reference on a run issue."""
        self.show(issue_id)
        self._br("comments", "add", issue_id, "--message", text[:4000])

    def close(self, issue_id: str, reason: str) -> bool:
        """Close a task; ``False`` when Beads still sees an open blocker."""
        self.show(issue_id)
        try:
            self._br("close", issue_id, "--reason", reason[:500])
        except TrackerError as error:
            if error.code == EXIT_BLOCKED:
                return False
            raise
        return True

    def block(self, issue_id: str, reason: str) -> None:
        """Mark a task blocked with a reason; the run stops dispatching it."""
        self.show(issue_id)
        self._br("update", issue_id, "--status", "blocked", "--assignee", "")
        self.comment(issue_id, f"blocked: {reason}")

    def epic_flags(self, epic: Issue) -> frozenset[str]:
        """Run-control labels on the epic: ``orch-paused`` and ``orch-cancelled``."""
        return self.show(epic.id).labels & {"orch-paused", "orch-cancelled"}

    def set_flag(self, epic: Issue, flag: str, on: bool) -> None:
        """Set or clear a run-control flag; it survives controller restarts."""
        if flag not in ("orch-paused", "orch-cancelled"):
            raise TrackerError(f"unknown flag {flag}")
        self.show(epic.id)
        self._br("update", epic.id, "--add-label" if on else "--remove-label", flag)
