"""Deterministic orchestration loop: Beads owns the task graph, worker session labels own the
attempts.

Every tick rebuilds its view from those two stores, so a restarted controller continues where it
stopped
without a second state database. Workers never touch the tracker; only the controller claims and
closes.
"""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from omnigent.orchestrate.plan import PLAN_TASK_KEY, PlanError, RunPlan, TaskSpec, parse_tasks
from omnigent.orchestrate.sessions import Attempt, SessionApi, message_id
from omnigent.orchestrate.tracker import Issue, Tracker, TrackerError
from omnigent.orchestrate.workspace import (
    WorkspaceError,
    committed_handoff,
    handoff_file,
    prepare_worktree,
    run_check,
    task_branch,
)

LIVE_STATES = frozenset({"dispatched", "rotating"})
TURN_GRACE_S = 20.0

PROTOCOL = """When you finish, write {handoff} (in the worktree) and commit everything
(git add -A && git commit):
{{"status": "done" | "blocked" | "split" | "partial", "summary": "...", "changed_files": [...],
"tests": "...", "next": "..."}}
Use "blocked" with the reason in "summary" if you cannot proceed. If the task is too large for one
session, do not
start it: use "split" with "subtasks": [{{"key": "short-key", "title": "...", "brief": "...",
"depends_on": [...],
"check": "optional shell command"}}]. Work only in this worktree. Do not push, merge, or edit the
task tracker."""

CHECKPOINT = """Context limit for this worker is reached. Stop at the next safe point.
Do not start new work.
Commit your work in progress, then write {handoff} with status "partial", a summary of what is done
and the
concrete next steps, commit it, and end your turn. A fresh worker continues from your commit and
summary."""


@dataclass
class TaskView:
    """A task issue with its spec, read back from the tracker."""

    issue: Issue
    spec: TaskSpec


def spec_description(spec: TaskSpec) -> str:
    return json.dumps(
        {"brief": spec.brief, "check": spec.check, "depends_on": list(spec.depends_on)}
    )


def spec_from_issue(key: str, issue: Issue) -> TaskSpec:
    try:
        data = json.loads(issue.description)
    except ValueError:
        data = {"brief": issue.description}
    return TaskSpec(
        key,
        issue.title,
        data.get("brief", ""),
        tuple(data.get("depends_on") or ()),
        data.get("check"),
    )


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 20] + "\n[... truncated]"


class Controller:
    """One run's orchestration loop.

    :param plan: The approved run definition.
    :param tracker: Run-scoped Beads adapter.
    :param sessions: Omnigent session client.
    :param log: Progress sink, e.g. ``print``.
    """

    def __init__(
        self,
        plan: RunPlan,
        tracker: Tracker,
        sessions: SessionApi,
        *,
        log: Callable[[str], None] = print,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.plan, self.tracker, self.sessions, self.log, self.clock = (
            plan,
            tracker,
            sessions,
            log,
            clock,
        )
        self.epic: Issue | None = None
        self._agent_id: str | None = None
        self.outcome = "running"

    # ---- setup
    # -------------------------------------------------------------------------------------------

    def setup(self) -> None:
        """Create the epic and the initial graph once; idempotent across restarts."""
        self.epic = self.tracker.ensure_epic(self.plan.goal)
        specs = self.plan.tasks or (
            TaskSpec(
                PLAN_TASK_KEY,
                "Plan and verify the goal",
                "Plan the work, then verify the integrated result.",
            ),
        )
        self._create_tasks(specs)

    def _create_tasks(self, specs: tuple[TaskSpec, ...]) -> dict[str, Issue]:
        assert self.epic is not None
        created = {
            s.key: self.tracker.ensure_task(self.epic, s.key, s.title, spec_description(s))
            for s in specs
        }
        known = self._tasks()
        for spec in specs:
            for dependency in spec.depends_on:
                self.tracker.add_dependency(created[spec.key].id, known[dependency].issue.id)
        return created

    def _tasks(self) -> dict[str, TaskView]:
        views = {}
        for issue in self.tracker.run_issues():
            keys = [
                label.split(":", 1)[1] for label in issue.labels if label.startswith("orch-task:")
            ]
            if keys:
                full = self.tracker.show(issue.id)
                views[keys[0]] = TaskView(full, spec_from_issue(keys[0], full))
        return views

    # ---- the loop
    # ----------------------------------------------------------------------------------------

    def run(self, poll_s: float = 5.0) -> str:
        """Set up, then tick until the run finishes, blocks, hits a ceiling or is cancelled."""
        self.setup()
        while self.step():
            time.sleep(poll_s)
        return self.outcome

    def step(self) -> bool:
        """One reconciliation pass; ``False`` when the run has stopped (see ``outcome``)."""
        assert self.epic is not None
        tasks = self._tasks()
        attempts = self.sessions.run_attempts(self.plan.run_id)
        flags = self.tracker.epic_flags(self.epic)
        live = [a for a in attempts if a.state in LIVE_STATES]
        if "orch-cancelled" in flags:
            for attempt in live:
                self._finish(attempt, "cancelled")
            return self._stop("cancelled")
        for attempt in live:
            view = tasks.get(attempt.task_key)
            if view is not None:
                self._monitor(attempt, view, tasks)
        attempts = self.sessions.run_attempts(self.plan.run_id)
        tasks = self._tasks()
        if all(v.issue.status == "closed" for v in tasks.values()):
            self.tracker.close(self.epic.id, "all run tasks accepted")
            return self._stop("completed")
        if "orch-paused" not in flags:
            self._dispatch_ready(tasks, attempts)
        attempts = self.sessions.run_attempts(self.plan.run_id)
        if not any(a.state in LIVE_STATES for a in attempts):
            blocked = [k for k, v in tasks.items() if v.issue.status == "blocked"]
            if "orch-paused" in flags:
                return self._stop("paused")
            if blocked:
                return self._stop(f"blocked: {', '.join(sorted(blocked))}")
            if len(attempts) >= self.plan.limits.max_launches:
                return self._stop("launch ceiling reached")
        return True

    def _stop(self, outcome: str) -> bool:
        self.outcome = outcome
        self.log(f"run {self.plan.run_id}: {outcome}")
        return False

    # ---- dispatch
    # ----------------------------------------------------------------------------------------

    def _dispatch_ready(self, tasks: dict[str, TaskView], attempts: list[Attempt]) -> None:
        by_key: dict[str, list[Attempt]] = {}
        for attempt in attempts:
            by_key.setdefault(attempt.task_key, []).append(attempt)
        live = sum(a.state in LIVE_STATES for a in attempts)
        launches = len(attempts)
        ready = self.tracker.ready_ids()
        for key, view in sorted(tasks.items()):
            if (
                live >= self.plan.limits.max_concurrency
                or launches >= self.plan.limits.max_launches
            ):
                return
            own = sorted(by_key.get(key, []), key=lambda a: a.number)
            if any(a.state in LIVE_STATES for a in own):
                continue
            ours = view.issue.status == "in_progress" and view.issue.assignee == self.tracker.actor
            if view.issue.id not in ready and not ours:
                continue
            previous = own[-1] if own else None
            if previous and not self._may_continue(view, own):
                continue
            if self._dispatch(view, len(own) + 1, previous):
                live += 1
                launches += 1

    def _may_continue(self, view: TaskView, own: list[Attempt]) -> bool:
        """Whether a task whose last attempt ended may get another one."""
        last = own[-1]
        rotations = sum(a.state == "partial" for a in own)
        failures = sum(a.state in ("failed", "cancelled") for a in own)
        if last.state == "partial" and rotations > self.plan.limits.max_rotations:
            self._block(view, f"rotation ceiling ({self.plan.limits.max_rotations}) reached")
            return False
        if last.state in ("failed", "cancelled") and failures > self.plan.limits.max_retries:
            self._block(view, f"retry ceiling ({self.plan.limits.max_retries}) reached")
            return False
        if last.state == "done":  # accepted earlier, but the close did not land (e.g. a crash)
            self._accept(last, view, record=False)
            return False
        return last.state in ("partial", "failed", "cancelled", "split")

    def _dispatch(self, view: TaskView, number: int, previous: Attempt | None) -> bool:
        key = view.spec.key
        if not self.tracker.claim(view.issue.id):
            self.log(f"{key}: claimed by another actor; skipped")
            return False
        try:
            path = prepare_worktree(
                self.plan.repo, self.plan.base, self.plan.run_id, key, list(view.spec.depends_on)
            )
        except WorkspaceError as error:
            self._block(view, str(error))
            return False
        start = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        title = f"orch:{self.plan.run_id}:{key}:a{number}"
        existing = [a for a in self.sessions.run_attempts(self.plan.run_id) if a.title == title]
        if (
            existing
        ):  # a lost create response: adopt the session instead of starting a second writer
            session_id = existing[0].session_id
        else:
            self._agent_id = self._agent_id or self.sessions.agent_id(self.plan.agent)
            session_id = self.sessions.create(
                agent_id=self._agent_id,
                host_id=self.plan.host_id,
                workspace=str(path),
                title=title,
                labels={
                    "orch.run": self.plan.run_id,
                    "orch.key": key,
                    "orch.task": view.issue.id,
                    "orch.attempt": str(number),
                    "orch.state": "dispatched",
                    "orch.start_commit": start,
                    "orch.dispatched_at": str(int(self.clock())),
                },
            )
        self._send_brief(session_id, view, number, path, previous)
        self.log(f"{key}: attempt {number} dispatched as {session_id}")
        return True

    def _send_brief(
        self,
        session_id: str,
        view: TaskView,
        number: int,
        path: Path,
        previous: Attempt | None,
    ) -> None:
        """Deliver the brief; a label records delivery so a restart resends only a lost brief."""
        status = self.sessions.send(
            session_id,
            self._brief(view, path, previous),
            message_id(self.plan.run_id, view.spec.key, number, "brief"),
        )
        if status in (200, 201, 202):
            self.sessions.set_labels(
                session_id, {"orch.brief": "sent", "orch.dispatched_at": str(int(self.clock()))}
            )

    def _brief(self, view: TaskView, path: Path, previous: Attempt | None) -> str:
        limits, spec = self.plan.limits, view.spec
        parts = [
            f"You are a worker in automated run {self.plan.run_id}. "
            f"Overall goal: {self.plan.goal}",
            f"Your task ({spec.key}): {spec.title}\n{spec.brief}",
        ]
        if spec.key == PLAN_TASK_KEY and not spec.depends_on:
            parts.append(
                f"Decompose the goal into at most {limits.max_tasks - 1} dependency-linked tasks "
                "that fresh workers can each finish in one session, each with a concrete "
                "acceptance check. "
                "Answer with status split; do not implement anything yourself."
            )
        elif spec.key == PLAN_TASK_KEY:
            parts.append(
                "All planned tasks are accepted and merged into this worktree. "
                "Verify that the overall goal "
                "is met; fix only small integration gaps; report done, or blocked with the gap."
            )
        if spec.check:
            parts.append(f"Acceptance: `{spec.check}` must exit 0 in this worktree.")
        handoffs = []
        for dependency in spec.depends_on:
            found = committed_handoff(
                self.plan.repo.parent
                / f".orch-{self.plan.repo.name}-{self.plan.run_id}"
                / dependency,
                dependency,
            )
            if found:
                summary = json.dumps(
                    {k: found[1].get(k) for k in ("summary", "changed_files", "tests")}
                )
                handoffs.append(
                    f"- {dependency} (commit {found[0][:12]}, merged here): "
                    f"{_clip(summary, limits.handoff_chars)}"
                )
        if handoffs:
            parts.append("Accepted predecessor work:\n" + "\n".join(handoffs))
        if previous is not None:
            found = committed_handoff(path, spec.key)
            note = (
                _clip(json.dumps(found[1]), limits.handoff_chars)
                if found
                else "no committed handoff"
            )
            parts.append(
                f"A previous worker on this task stopped ({previous.state}). Its handoff: {note}\n"
                "Continue from the committed state; do not redo finished parts."
            )
        parts.append(
            f"Your worktree: {path} (branch {task_branch(self.plan.run_id, spec.key)}).\n"
            + PROTOCOL.format(handoff=handoff_file(spec.key))
        )
        return _clip("\n\n".join(parts), limits.brief_chars)

    # ---- monitoring
    # --------------------------------------------------------------------------------------

    def _monitor(self, attempt: Attempt, view: TaskView, tasks: dict[str, TaskView]) -> None:
        path = (
            self.plan.repo.parent
            / f".orch-{self.plan.repo.name}-{self.plan.run_id}"
            / attempt.task_key
        )
        if (
            attempt.labels.get("orch.brief") != "sent"
        ):  # the controller stopped between create and send
            own = [
                a
                for a in self.sessions.run_attempts(self.plan.run_id)
                if a.task_key == attempt.task_key
            ]
            previous = next((a for a in own if a.number == attempt.number - 1), None)
            self._send_brief(attempt.session_id, view, attempt.number, path, previous)
            return
        session = self.sessions.get(attempt.session_id)
        if session.get("status") == "running":
            self._maybe_rotate(attempt)
            return
        dispatched = float(attempt.labels.get("orch.dispatched_at", "0"))
        if self.clock() - dispatched < TURN_GRACE_S or not self.sessions.turn_finished(
            attempt.session_id
        ):
            return
        found = committed_handoff(path, attempt.task_key)
        if found is None or found[0] == attempt.labels.get("orch.start_commit"):
            self._nudge(attempt, view, f"no new committed {handoff_file(attempt.task_key)}")
            return
        commit, handoff = found
        status = handoff["status"]
        if status == "done":
            if view.spec.check:
                passed, output = run_check(path, view.spec.check)
                if not passed:
                    self._nudge(
                        attempt, view, f"acceptance check `{view.spec.check}` failed:\n{output}"
                    )
                    return
            self._accept(attempt, view, commit=commit, handoff=handoff)
        elif status == "partial":
            self._finish(attempt, "partial")
            self.tracker.comment(
                view.issue.id, f"partial handoff {commit[:12]} from {attempt.session_id}"
            )
        elif status == "blocked":
            self._finish(attempt, "blocked")
            self._block(view, str(handoff.get("summary", "worker reported blocked"))[:400])
        elif status == "split":
            self._split(attempt, view, handoff, tasks)

    def _maybe_rotate(self, attempt: Attempt) -> None:
        if attempt.state != "dispatched":
            return
        labels = self.sessions.labels(attempt.session_id)
        tokens, window = (
            labels.get("omnigent.last_context_tokens"),
            labels.get("omnigent.last_context_window"),
        )
        if not (tokens and window and tokens.isdigit() and window.isdigit() and int(window) > 0):
            return  # absent telemetry never triggers a rotation; task handoffs still work
        occupancy = int(tokens) / int(window)
        if occupancy < self.plan.limits.context_threshold:
            return
        self.sessions.set_labels(
            attempt.session_id, {"orch.state": "rotating", "orch.rotation_at": tokens}
        )
        self.sessions.send(
            attempt.session_id,
            CHECKPOINT.format(handoff=handoff_file(attempt.task_key)),
            message_id(self.plan.run_id, attempt.title, "checkpoint"),
        )
        self.log(
            f"{attempt.task_key}: attempt {attempt.number} at {occupancy:.0%} context; "
            "checkpoint requested"
        )

    def _nudge(self, attempt: Attempt, view: TaskView, reason: str) -> None:
        nudges = int(attempt.labels.get("orch.nudges", "0"))
        if nudges >= self.plan.limits.max_nudges:
            self._finish(attempt, "failed")
            self.tracker.comment(view.issue.id, f"attempt {attempt.number} failed: {reason[:500]}")
            return
        self.sessions.set_labels(
            attempt.session_id,
            {"orch.nudges": str(nudges + 1), "orch.dispatched_at": str(int(self.clock()))},
        )
        self.sessions.send(
            attempt.session_id,
            f"Not finished: {reason}\n\n"
            + PROTOCOL.format(handoff=handoff_file(attempt.task_key)),
            message_id(self.plan.run_id, attempt.title, "nudge", nudges + 1),
        )
        self.log(f"{attempt.task_key}: attempt {attempt.number} nudged ({reason[:80]})")

    def _finish(self, attempt: Attempt, state: str) -> None:
        """Fence the worker before recording its end state; a successor never runs beside it."""
        if not self.sessions.fence(attempt.session_id):
            self.log(
                f"{attempt.task_key}: runner of {attempt.session_id} still online; "
                "keeping it fenced"
            )
        self.sessions.set_labels(attempt.session_id, {"orch.state": state})

    def _accept(
        self,
        attempt: Attempt,
        view: TaskView,
        *,
        commit: str | None = None,
        handoff: dict | None = None,
        record: bool = True,
    ) -> None:
        if record:
            self._finish(attempt, "done")
            self.tracker.comment(
                view.issue.id,
                f"accepted {commit[:12] if commit else ''} on "
                f"{task_branch(self.plan.run_id, view.spec.key)}: "
                f"{str((handoff or {}).get('summary', ''))[:1500]}",
            )
        if self.tracker.close(view.issue.id, f"accepted by attempt {attempt.number}"):
            self.log(f"{view.spec.key}: accepted and closed")
        else:
            self.log(f"{view.spec.key}: accepted but Beads still sees an open blocker")

    def _split(
        self, attempt: Attempt, view: TaskView, handoff: dict, tasks: dict[str, TaskView]
    ) -> None:
        try:
            specs = parse_tasks(
                handoff.get("subtasks") or [], existing=set(tasks), limits=self.plan.limits
            )
        except PlanError as error:
            self._nudge(attempt, view, f"invalid split: {error}")
            return
        try:
            created = self._create_tasks(specs)
            for issue in created.values():
                self.tracker.add_dependency(view.issue.id, issue.id)
            waits = TaskSpec(
                view.spec.key,
                view.spec.title,
                view.spec.brief,
                view.spec.depends_on + tuple(created),
                view.spec.check,
            )
            self.tracker.describe(view.issue.id, spec_description(waits))
        except TrackerError as error:
            self._nudge(attempt, view, f"split rejected by the tracker: {error}")
            return
        self._finish(attempt, "split")
        self.tracker.comment(
            view.issue.id, f"split into {', '.join(created)}; this task now waits for them"
        )
        self.tracker.release(view.issue.id)
        self.log(f"{view.spec.key}: split into {', '.join(created)}")

    def _block(self, view: TaskView, reason: str) -> None:
        self.tracker.block(view.issue.id, reason)
        self.log(f"{view.spec.key}: blocked ({reason[:120]})")
