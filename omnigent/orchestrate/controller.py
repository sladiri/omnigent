"""Deterministic orchestration loop: Beads owns the task graph, session labels own the attempts.

Every pass rebuilds its view from those stores and the task branches, so a restarted controller
continues where it stopped without a second state database. Only the controller claims and closes.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx

from omnigent.orchestrate.plan import PLAN_TASK_KEY, PlanError, RunPlan, TaskSpec, parse_tasks
from omnigent.orchestrate.sessions import Attempt, SessionApi, SessionError, message_id
from omnigent.orchestrate.tracker import Issue, Tracker, TrackerError
from omnigent.orchestrate.workspace import (
    Handoff,
    WorkspaceError,
    committed_handoff,
    handoff_file,
    is_ancestor,
    prepare_worktree,
    pull_remote_branch,
    push_remote_branch,
    run_check,
    task_branch,
    uncommitted_changes,
    worktree_path,
)

# "fencing": the attempt ended but its runner is not confirmed offline; it still counts as live.
LIVE_STATES = frozenset({"dispatched", "rotating", "fencing"})
RETRY_STATES = frozenset({"failed", "cancelled", "blocked"})
TURN_GRACE_S = 20.0
MAX_PASS_ERRORS = 10
PASS_ERRORS = (
    SessionError,
    TrackerError,
    WorkspaceError,
    httpx.HTTPError,
    OSError,
    subprocess.SubprocessError,
    ValueError,
)

PROTOCOL = """When you finish, write {handoff} (in the worktree) and commit everything
({save}); the work must be committed, not only on disk:
{{"status": "done" | "blocked" | "split" | "partial", "summary": "...", "changed_files": [...],
"tests": "...", "next": "..."}}
Use "blocked" with the reason in "summary" if you cannot proceed. If the task is too large for one
session, do not start it: use "split" with "subtasks": [{{"key": "short-key", "title": "...",
"brief": "...", "depends_on": [...], "check": "optional shell command"}}]. Work only in this
worktree. Do not push, merge, or edit the task tracker."""

CHECKPOINT = """Context limit for this worker is reached. Stop at the next safe point.
Do not start new work. Commit your work in progress, then write {handoff} with status "partial",
a summary of what is done and the concrete next steps, commit it ({save}), and end your turn.
A fresh worker continues from your commit and summary."""


class RunBusyError(RuntimeError):
    """Another controller process holds this run."""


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
    if limit <= 0:
        return ""
    return text if len(text) <= limit else text[: max(limit - 20, 0)] + "\n[... truncated]"


def dependents(key: str, tasks: dict[str, TaskView]) -> set[str]:
    """Keys that depend on ``key`` directly or transitively."""
    found: set[str] = set()
    frontier = {key}
    while frontier:
        nxt = {k for k, v in tasks.items() if set(v.spec.depends_on) & frontier} - found
        found |= nxt
        frontier = nxt
    return found


class Controller:
    """One run's orchestration loop.

    :param plan: The approved run definition.
    :param tracker: Run-scoped Beads adapter.
    :param sessions: Omnigent session API.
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
        # Binds attempts to this repository: another checkout reusing the run ID is not adopted.
        self.repo_tag = hashlib.sha256(str(plan.repo).encode()).hexdigest()[:16]

    # ---- setup and the loop ------------------------------------------------------------------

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

    @contextmanager
    def exclusive(self) -> Iterator[None]:
        """Hold the run's lock: a second controller on the same run refuses to start."""
        root = worktree_path(self.plan.repo, self.plan.run_id, "_").parent
        root.mkdir(parents=True, exist_ok=True)
        with open(root / ".controller.lock", "w") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise RunBusyError(f"another controller holds run {self.plan.run_id}") from error
            yield

    def run(self, poll_s: float = 5.0) -> str:
        """Pass until the run finishes, stops or hits a ceiling; transient errors are retried."""
        with self.exclusive():
            errors = 0
            while True:
                try:
                    if self.epic is None:
                        self.setup()
                    if not self.step():
                        return self.outcome
                    errors = 0
                except PASS_ERRORS as error:
                    errors += 1
                    self.log(f"pass failed ({errors}/{MAX_PASS_ERRORS}): {str(error)[:300]}")
                    if errors >= MAX_PASS_ERRORS:
                        self._stop(f"error: {str(error)[:200]}")
                        return self.outcome
                time.sleep(poll_s)

    def step(self) -> bool:
        """One reconciliation pass; ``False`` when the run has stopped (see ``outcome``)."""
        assert self.epic is not None
        flags = self.tracker.epic_flags(self.epic)
        live = [a for a in self.attempts() if a.state in LIVE_STATES]
        if "orch-cancelled" in flags:
            self.cancel_live()
            return self._stop("cancelled")
        tasks = self._tasks()
        for attempt in live:
            view = tasks.get(attempt.task_key)
            if view is not None:
                self._monitor(attempt, view)
        tasks = self._tasks()
        if all(v.issue.status == "closed" for v in tasks.values()):
            self.tracker.close(self.epic.id, "all run tasks accepted")
            return self._stop("completed")
        dispatched = 0 if "orch-paused" in flags else self._dispatch_ready(tasks, self.attempts())
        attempts = self.attempts()
        if any(a.state in LIVE_STATES for a in attempts) or dispatched:
            return True
        tasks = self._tasks()
        blocked = sorted(k for k, v in tasks.items() if v.issue.status == "blocked")
        if "orch-paused" in flags:
            return self._stop("paused")
        if blocked:
            return self._stop(f"blocked: {', '.join(blocked)}")
        if len(attempts) >= self.plan.limits.max_launches:
            return self._stop("launch ceiling reached")
        waiting = sorted(k for k, v in tasks.items() if v.issue.status != "closed")
        return self._stop(f"stalled: {', '.join(waiting)}")

    def attempts(self) -> list[Attempt]:
        return [
            a
            for a in self.sessions.run_attempts(self.plan.run_id)
            if a.labels.get("orch.repo") == self.repo_tag
        ]

    def cancel_live(self) -> None:
        """Fence every live attempt; a failed fence stays ``fencing`` and is retried later."""
        for attempt in self.attempts():
            if attempt.state in LIVE_STATES:
                self._finish(attempt, "cancelled", reason="run cancelled")

    def _stop(self, outcome: str) -> bool:
        self.outcome = outcome
        self.log(f"run {self.plan.run_id}: {outcome}")
        return False

    # ---- graph ------------------------------------------------------------------------------

    def _create_tasks(
        self, specs: tuple[TaskSpec, ...], split_of: str | None = None
    ) -> dict[str, Issue]:
        assert self.epic is not None
        created = {
            s.key: self.tracker.ensure_task(
                self.epic, s.key, s.title, spec_description(s), split_of
            )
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

    def _save(self, key: str) -> str:
        """How a worker makes work durable: a commit, plus a push when it runs in a sandbox VM."""
        if self.plan.remote:
            branch = task_branch(self.plan.run_id, key)
            return f"git add -A && git commit && git push origin HEAD:{branch}"
        return "git add -A && git commit"

    def _path(self, key: str) -> Path:
        return worktree_path(self.plan.repo, self.plan.run_id, key)

    # ---- dispatch ---------------------------------------------------------------------------

    def _dispatch_ready(self, tasks: dict[str, TaskView], attempts: list[Attempt]) -> int:
        by_key: dict[str, list[Attempt]] = {}
        for attempt in attempts:
            by_key.setdefault(attempt.task_key, []).append(attempt)
        live = sum(a.state in LIVE_STATES for a in attempts)
        launches, dispatched = len(attempts), 0
        ready = self.tracker.ready_ids()
        for key, view in sorted(tasks.items()):
            if (
                live >= self.plan.limits.max_concurrency
                or launches >= self.plan.limits.max_launches
            ):
                break
            own = sorted(by_key.get(key, []), key=lambda a: a.number)
            if any(a.state in LIVE_STATES for a in own):
                continue
            ours = view.issue.status == "in_progress" and view.issue.assignee == self.tracker.actor
            if view.issue.id not in ready and not ours:
                continue
            if own and not self._may_continue(view, own):
                continue
            if self._dispatch(view, len(own) + 1, own[-1] if own else None):
                live, launches, dispatched = live + 1, launches + 1, dispatched + 1
        return dispatched

    def _may_continue(self, view: TaskView, own: list[Attempt]) -> bool:
        """Whether a task whose last attempt ended may get another one."""
        last = own[-1]
        if last.state == "done":  # accepted earlier, but the close did not land
            self.tracker.close(view.issue.id, f"accepted by attempt {last.number}")
            return False
        rotations = sum(a.state == "partial" for a in own)
        failures = sum(a.state in RETRY_STATES for a in own)
        if last.state == "partial" and rotations > self.plan.limits.max_rotations:
            self._block(view, f"rotation ceiling ({self.plan.limits.max_rotations}) reached")
            return False
        if last.state in RETRY_STATES and failures > self.plan.limits.max_retries:
            self._block(view, f"retry ceiling ({self.plan.limits.max_retries}) reached")
            return False
        return last.state in RETRY_STATES | {"partial", "split"}

    def _dispatch(self, view: TaskView, number: int, previous: Attempt | None) -> bool:
        key = view.spec.key
        if not self.tracker.claim(view.issue.id):
            self.log(f"{key}: claimed by another actor; skipped")
            return False
        try:
            path = prepare_worktree(
                self.plan.repo, self.plan.base, self.plan.run_id, key, list(view.spec.depends_on)
            )
            if self.plan.remote:  # the sandbox clones this branch: publish the prepared state
                branch = task_branch(self.plan.run_id, key)
                pull_remote_branch(path, self.plan.remote, branch)  # an earlier attempt's pushes
                push_remote_branch(path, self.plan.remote, branch)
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
        existing = [a for a in self.attempts() if a.title == title]
        if (
            existing
        ):  # a lost create response: adopt the session instead of starting a second writer
            session_id = existing[0].session_id
        else:
            self._agent_id = self._agent_id or self.sessions.agent_id(self.plan.agent)
            session_id = self.sessions.create(
                agent_id=self._agent_id,
                host_id=self.plan.host_id,
                workspace=f"{self.plan.remote}#{task_branch(self.plan.run_id, key)}"
                if self.plan.remote
                else str(path),
                managed=bool(self.plan.remote),
                title=title,
                labels={
                    "orch.run": self.plan.run_id,
                    "orch.repo": self.repo_tag,
                    "orch.key": key,
                    "orch.task": view.issue.id,
                    "orch.attempt": str(number),
                    "orch.state": "dispatched",
                    "orch.start_commit": start,
                    "orch.dispatched_at": str(int(self.clock())),
                },
            )
        self._send_brief(session_id, view, number, path, previous, failures=0)
        self.log(f"{key}: attempt {number} dispatched as {session_id}")
        return True

    def _send_brief(
        self,
        session_id: str,
        view: TaskView,
        number: int,
        path: Path,
        previous: Attempt | None,
        failures: int,
    ) -> None:
        """Deliver the brief; a label records delivery, so a restart resends only a lost brief."""
        status = self.sessions.send(
            session_id,
            self._brief(view, path, previous),
            message_id(self.plan.run_id, view.spec.key, number, "brief"),
        )
        if status in (200, 201, 202):
            self.sessions.set_labels(
                session_id, {"orch.brief": "sent", "orch.dispatched_at": str(int(self.clock()))}
            )
        elif self.sessions.get(session_id).get("runner_online"):
            self.sessions.set_labels(session_id, {"orch.brief_failures": str(failures + 1)})
        # else: a managed sandbox is still provisioning; retry later without counting a failure

    def _brief(self, view: TaskView, path: Path, previous: Attempt | None) -> str:
        limits, spec = self.plan.limits, view.spec
        head = [
            f"You are a worker in automated run {self.plan.run_id}. "
            f"Overall goal: {self.plan.goal}",
            f"Your task ({spec.key}): {spec.title}\n{spec.brief}",
        ]
        if spec.key == PLAN_TASK_KEY and not spec.depends_on:
            head.append(
                f"Decompose the goal into at most {limits.max_tasks - 1} dependency-linked "
                "tasks that fresh workers can each finish in one session, each with a "
                "concrete acceptance check. Answer with status split; do not implement "
                "anything yourself."
            )
        elif spec.key == PLAN_TASK_KEY:
            head.append(
                "All planned tasks are accepted and merged into this worktree. Verify that "
                "the overall goal is met; fix only small integration gaps; report done, or "
                "blocked with the gap."
            )
        if spec.check:
            head.append(
                f"Acceptance: `{spec.check}` must exit 0 in this worktree, on committed work."
            )
        # A managed worker works in its own clone; the controller's path does not exist there.
        workspace = "the current directory" if self.plan.remote else str(path)
        tail = (
            f"Your worktree: {workspace} (branch {task_branch(self.plan.run_id, spec.key)}).\n"
            + PROTOCOL.format(handoff=handoff_file(spec.key), save=self._save(spec.key))
        )
        fixed = "\n\n".join([*head, tail])
        sections = []
        handoffs = []
        for dependency in spec.depends_on:
            found = committed_handoff(self._path(dependency), dependency)
            if found:
                summary = json.dumps(
                    {k: found.data.get(k) for k in ("summary", "changed_files", "tests")}
                )
                handoffs.append((dependency, found.head, summary))
        budget = limits.brief_chars - len(fixed) - 200
        if handoffs:  # predecessor summaries share what remains after the fixed parts
            share = min(limits.handoff_chars, budget // (len(handoffs) + (previous is not None)))
            sections.append(
                "Accepted predecessor work:\n"
                + "\n".join(
                    f"- {key} (commit {commit[:12]}, merged here): {_clip(text, share)}"
                    for key, commit, text in handoffs
                )
            )
        if previous is not None:
            found = committed_handoff(path, spec.key)
            note = json.dumps(found.data) if found else "no committed handoff"
            share = min(limits.handoff_chars, budget - sum(map(len, sections)))
            sections.append(
                f"A previous worker on this task stopped ({previous.state}). Its handoff: "
                f"{_clip(note, share)}\nContinue from the committed state; do not redo "
                "finished parts."
            )
        return "\n\n".join([*head, *sections, tail])

    # ---- monitoring -------------------------------------------------------------------------

    def _monitor(self, attempt: Attempt, view: TaskView) -> None:
        if attempt.state == "fencing":
            self._retry_fence(attempt)
            return
        path = self._path(attempt.task_key)
        dispatched = float(attempt.labels.get("orch.dispatched_at", "0"))
        if self.clock() - dispatched > self.plan.limits.attempt_timeout_s:
            self._finish(attempt, "failed", reason="attempt timed out without progress")
            return
        if (
            attempt.labels.get("orch.brief") != "sent"
        ):  # stopped between create and send, or refused
            failures = int(attempt.labels.get("orch.brief_failures", "0"))
            if failures >= self.plan.limits.max_brief_retries:
                self._finish(attempt, "failed", reason="brief could not be delivered")
                return
            own = [a for a in self.attempts() if a.task_key == attempt.task_key]
            previous = next((a for a in own if a.number == attempt.number - 1), None)
            self._send_brief(attempt.session_id, view, attempt.number, path, previous, failures)
            return
        if self.sessions.get(attempt.session_id).get("status") == "running":
            self._maybe_rotate(attempt)
            return
        if self.clock() - dispatched < TURN_GRACE_S or not self.sessions.turn_finished(
            attempt.session_id
        ):
            return
        if (
            self.plan.remote
        ):  # the worker pushed from its VM: judge exactly what reached the remote
            pull_remote_branch(
                path, self.plan.remote, task_branch(self.plan.run_id, attempt.task_key)
            )
        found = committed_handoff(path, attempt.task_key)
        start = attempt.labels.get("orch.start_commit", "")
        if found is None or (start and is_ancestor(path, found.commit, start)):
            self._nudge(attempt, f"no new committed {handoff_file(attempt.task_key)}")
            return
        status = found.data["status"]
        if status == "done":
            dirty = uncommitted_changes(path)
            if dirty:
                self._nudge(attempt, f"uncommitted changes: {', '.join(dirty[:10])}")
                return
            if view.spec.check:
                passed, output = run_check(path, view.spec.check)
                if not passed:
                    self._nudge(attempt, f"acceptance check `{view.spec.check}` failed:\n{output}")
                    return
            self._finish(attempt, "done", found=found)
        elif status in ("partial", "blocked"):
            self._finish(attempt, status, found=found)
        else:
            self._split(attempt, view, found)

    def _maybe_rotate(self, attempt: Attempt) -> None:
        if attempt.state != "dispatched":
            return
        labels = self.sessions.labels(attempt.session_id)
        tokens = labels.get("omnigent.last_context_tokens", "")
        window = labels.get("omnigent.last_context_window", "")
        if not (tokens.isdigit() and window.isdigit() and int(window) > 0):
            return  # absent telemetry never triggers a rotation; task handoffs still work
        occupancy = int(tokens) / int(window)
        base = labels.get("orch.ctx_base", "")
        if not base.isdigit():  # first reading of this attempt: its starting context
            self.sessions.set_labels(attempt.session_id, {"orch.ctx_base": tokens})
            if occupancy >= self.plan.limits.context_threshold:
                self.log(
                    f"{attempt.task_key}: a fresh attempt already uses {occupancy:.0%} of the "
                    "context; the threshold is below the starting context"
                )
            return
        grown = (int(tokens) - int(base)) / int(window)
        # Rotating without growth would only restart the same starting context: a rotation loop.
        if (
            occupancy < self.plan.limits.context_threshold
            or grown < self.plan.limits.min_rotation_growth
        ):
            return
        # Send before recording: a crash in between repeats the send, which the stable ID dedupes.
        self.sessions.send(
            attempt.session_id,
            CHECKPOINT.format(
                handoff=handoff_file(attempt.task_key), save=self._save(attempt.task_key)
            ),
            message_id(self.plan.run_id, attempt.title, "checkpoint"),
        )
        self.sessions.set_labels(
            attempt.session_id, {"orch.state": "rotating", "orch.rotation_at": tokens}
        )
        self.log(
            f"{attempt.task_key}: attempt {attempt.number} at {occupancy:.0%} context; "
            "checkpoint requested"
        )

    def _nudge(self, attempt: Attempt, reason: str) -> None:
        nudges = int(attempt.labels.get("orch.nudges", "0"))
        if nudges >= self.plan.limits.max_nudges:
            self._finish(attempt, "failed", reason=reason)
            return
        self.sessions.send(
            attempt.session_id,
            f"Not finished: {reason}\n\n"
            + PROTOCOL.format(
                handoff=handoff_file(attempt.task_key), save=self._save(attempt.task_key)
            ),
            message_id(self.plan.run_id, attempt.title, "nudge", nudges + 1),
        )
        self.sessions.set_labels(
            attempt.session_id,
            {"orch.nudges": str(nudges + 1), "orch.dispatched_at": str(int(self.clock()))},
        )
        self.log(f"{attempt.task_key}: attempt {attempt.number} nudged ({reason[:80]})")

    # ---- ending an attempt ------------------------------------------------------------------

    def _finish(
        self, attempt: Attempt, state: str, *, reason: str = "", found: Handoff | None = None
    ) -> None:
        """Record the end, fence the worker, and act only once it is confirmed offline."""
        labels = {"orch.end_state": state, "orch.end_reason": reason[:500]}
        if found is not None:
            labels["orch.result_commit"] = found.head
        self.sessions.set_labels(attempt.session_id, labels)
        if self.sessions.fence(attempt.session_id):
            self._ended(attempt, state, reason, found)
        else:
            self.sessions.set_labels(attempt.session_id, {"orch.state": "fencing"})
            self.log(f"{attempt.task_key}: runner of {attempt.session_id} still online; fencing")

    def _retry_fence(self, attempt: Attempt) -> None:
        if not self.sessions.fence(attempt.session_id):
            return
        state = attempt.labels.get("orch.end_state", "failed")
        found = committed_handoff(self._path(attempt.task_key), attempt.task_key)
        self._ended(attempt, state, attempt.labels.get("orch.end_reason", ""), found)

    def _ended(self, attempt: Attempt, state: str, reason: str, found: Handoff | None) -> None:
        """Effects of a fenced attempt's end; each is safe to repeat after a crash."""
        self.sessions.set_labels(attempt.session_id, {"orch.state": state})
        view = self._tasks().get(attempt.task_key)
        if view is None:
            return
        summary = str((found.data if found else {}).get("summary", ""))
        if state == "done":
            commit = found.head if found else attempt.labels.get("orch.result_commit", "")
            self.tracker.comment(
                view.issue.id,
                f"accepted {commit[:12]} on "
                f"{task_branch(self.plan.run_id, view.spec.key)}: {summary[:1500]}",
            )
            if self.tracker.close(view.issue.id, f"accepted by attempt {attempt.number}"):
                self.log(f"{view.spec.key}: accepted and closed")
            else:
                self.log(f"{view.spec.key}: accepted but Beads still sees an open blocker")
        elif state == "partial":
            self.tracker.comment(view.issue.id, f"partial handoff from attempt {attempt.number}")
        elif state == "blocked":
            self._block(view, summary[:400] or "worker reported blocked")
        elif state == "split":
            self.tracker.comment(
                view.issue.id, f"split; waits for {', '.join(view.spec.depends_on)}"
            )
            self.tracker.release(view.issue.id)
            self.log(f"{view.spec.key}: split; now waits for its subtasks")
        elif reason:
            self.tracker.comment(
                view.issue.id, f"attempt {attempt.number} {state}: {reason[:500]}"
            )

    def _split(self, attempt: Attempt, view: TaskView, found: Handoff) -> None:
        """Create the proposed subtasks once; resumable after a crash at any step."""
        tasks = self._tasks()  # fresh: another split may have run earlier in this pass
        parent = view.spec.key
        proposed = found.data.get("subtasks")
        if not isinstance(proposed, list) or not proposed:
            self._nudge(attempt, "invalid split: subtasks must be a non-empty list")
            return
        already = {k for k, v in tasks.items() if f"orch-split-of:{parent}" in v.issue.labels}
        fresh = [t for t in proposed if not (isinstance(t, dict) and t.get("key") in already)]
        try:
            specs = (
                parse_tasks(fresh, existing=set(tasks), limits=self.plan.limits) if fresh else ()
            )
            forbidden = {parent} | dependents(parent, tasks)
            for spec in specs:
                if set(spec.depends_on) & forbidden:
                    raise PlanError(
                        f"subtask {spec.key} depends on {parent} or a task waiting for it"
                    )
        except PlanError as error:
            self._nudge(attempt, f"invalid split: {error}")
            return
        keys = [str(t["key"]) for t in proposed if isinstance(t, dict) and t.get("key") in already]
        keys += [s.key for s in specs]
        try:
            self._create_tasks(tuple(specs), split_of=parent)
            tasks = self._tasks()
            for key in keys:
                self.tracker.add_dependency(view.issue.id, tasks[key].issue.id)
            waits = TaskSpec(
                parent,
                view.spec.title,
                view.spec.brief,
                tuple(dict.fromkeys([*view.spec.depends_on, *keys])),
                view.spec.check,
            )
            self.tracker.describe(view.issue.id, spec_description(waits))
        except TrackerError as error:
            self._nudge(attempt, f"split rejected by the tracker: {error}")
            return
        self.log(f"{parent}: split into {', '.join(keys)}")
        self._finish(attempt, "split", found=found)

    def _block(self, view: TaskView, reason: str) -> None:
        self.tracker.block(view.issue.id, reason)
        self.log(f"{view.spec.key}: blocked ({reason[:120]})")
