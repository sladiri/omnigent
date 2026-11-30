"""Controller against real Git worktrees and a throwaway Beads tracker; workers are scripted."""

import itertools
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from omnigent.orchestrate.controller import Controller
from omnigent.orchestrate.plan import Limits, RunPlan, TaskSpec
from omnigent.orchestrate.sessions import Attempt
from omnigent.orchestrate.tracker import Tracker
from omnigent.orchestrate.workspace import handoff_file
from tests.tools.test_workflow_operations import repository as repository

pytestmark = pytest.mark.skipif(shutil.which("br") is None, reason="needs the Beads CLI (br)")


def commit(path: Path, status: str, files: dict[str, str] | None = None, **handoff) -> None:
    for name, text in (files or {}).items():
        (path / name).write_text(text)
    target = path / handoff_file(path.name)  # worktrees are named after their task key
    target.parent.mkdir(exist_ok=True)
    target.write_text(json.dumps({"status": status, "summary": f"{status} work", **handoff}))
    for args in (
        ["add", "-A"],
        ["-c", "commit.gpgsign=false", "commit", "-qm", f"worker: {status}"],
    ):
        subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)


class FakeSessions:
    """The controller's session API, with scripted workers keyed by task key."""

    def __init__(self, behaviors):
        self.behaviors, self.sessions, self.created = behaviors, {}, []

    def agent_id(self, name):
        return "agent-1"

    def create(self, *, agent_id, host_id, workspace, title, labels):
        session_id = f"s{len(self.sessions) + 1}"
        siblings = [
            s for s in self.sessions.values() if s["labels"]["orch.key"] == labels["orch.key"]
        ]
        self.created.append(
            {"title": title, "siblings_fenced": all(s["fenced"] for s in siblings)}
        )
        self.sessions[session_id] = {
            "title": title,
            "labels": dict(labels),
            "status": "idle",
            "fenced": False,
            "items": [],
            "seen": set(),
            "path": Path(workspace),
            "messages": [],
        }
        return session_id

    def send(self, session_id, text, stable_id):
        session = self.sessions[session_id]
        if session["fenced"]:
            return 409
        if stable_id in session["seen"]:
            return 202
        session["seen"].add(stable_id)
        session["messages"].append(text)
        session["items"].append("user")
        if self.behaviors[session["labels"]["orch.key"]](session, text) == "running":
            session["status"] = "running"
        else:
            session["status"] = "idle"
            session["items"].append("assistant")
        return 202

    def get(self, session_id):
        session = self.sessions[session_id]
        return {"status": session["status"], "runner_online": not session["fenced"]}

    def labels(self, session_id):
        return dict(self.sessions[session_id]["labels"])

    def set_labels(self, session_id, labels):
        self.sessions[session_id]["labels"].update(labels)

    def fence(self, session_id, *, timeout=60.0):
        session = self.sessions[session_id]
        session.update(fenced=True, status="idle")
        session["labels"]["omnigent.closed"] = "true"
        return True

    def turn_finished(self, session_id):
        items = self.sessions[session_id]["items"]
        return bool(items) and items[-1] == "assistant"

    def run_attempts(self, run_id):
        return [
            Attempt(sid, s["title"], s["status"], not s["fenced"], dict(s["labels"]))
            for sid, s in self.sessions.items()
            if s["labels"].get("orch.run") == run_id
        ]


@pytest.fixture
def tracked_repository(repository):
    subprocess.run(
        ["br", "init", "--prefix", "t"], cwd=repository, check=True, capture_output=True
    )
    return repository


def br_json(repository, *args):
    return json.loads(
        subprocess.run(
            ["br", "--json", *args], cwd=repository, check=True, capture_output=True, text=True
        ).stdout
    )


def make_controller(repository, behaviors, tasks=(), **limits):
    plan = RunPlan(
        "r1",
        "Ship the feature",
        repository,
        "main",
        "http://fake",
        "h1",
        tasks=tuple(tasks),
        limits=Limits(**{"max_concurrency": 2, **limits}),
    )
    sessions = FakeSessions(behaviors)
    clock = itertools.count(1_000, 30)  # every reading is past the turn grace period
    controller = Controller(
        plan, Tracker(repository, "r1"), sessions, log=lambda _: None, clock=lambda: next(clock)
    )
    return controller, sessions


def drive(controller, limit=40):
    controller.setup()
    for _ in range(limit):
        if not controller.step():
            return controller.outcome
    raise AssertionError("run did not stop")


def statuses(controller):
    return {key: view.issue.status for key, view in controller._tasks().items()}


def test_fan_in_task_gets_both_handoffs_and_merged_work(tracked_repository):
    unrelated = br_json(tracked_repository, "create", "unrelated", "-t", "task")["id"]
    journal = br_json(
        tracked_repository, "create", "Session: x", "-t", "task", "-l", "session,agent-journal"
    )["id"]
    briefs = {}

    def worker(name):
        def act(session, text):
            briefs[name] = text
            if name == "c":
                assert (session["path"] / "a.txt").exists() and (
                    session["path"] / "b.txt"
                ).exists()
            commit(session["path"], "done", {f"{name}.txt": name})

        return act

    tasks = [
        TaskSpec("a", "A", "Write a.txt"),
        TaskSpec("b", "B", "Write b.txt"),
        TaskSpec(
            "c",
            "C",
            "Combine",
            ("a", "b"),
            check="test -f a.txt && test -f b.txt && test -f c.txt",
        ),
    ]
    controller, sessions = make_controller(
        tracked_repository, {k: worker(k) for k in "abc"}, tasks
    )

    assert drive(controller) == "completed"
    assert set(statuses(controller).values()) == {"closed"}
    assert controller.epic is not None
    assert controller.tracker.show(controller.epic.id).status == "closed"
    assert (
        "- a (commit" in briefs["c"]
        and "- b (commit" in briefs["c"]
        and "Accepted predecessor work" not in briefs["a"]
    )
    assert [c["title"] for c in sessions.created][:2] == ["orch:r1:a:a1", "orch:r1:b:a1"]
    assert br_json(tracked_repository, "show", unrelated)[0]["status"] == "open"
    assert br_json(tracked_repository, "show", journal)[0].get("assignee") is None


def test_context_rotation_fences_the_worker_and_continues_from_its_commit(tracked_repository):
    def big(session, text):
        if text.startswith("Context limit"):
            commit(session["path"], "partial", {"part1.txt": "1"}, next="write part2.txt")
            return "idle"
        if session["labels"]["orch.attempt"] == "1":
            session["labels"].update(
                {"omnigent.last_context_tokens": "600", "omnigent.last_context_window": "1000"}
            )
            return "running"
        assert "previous worker" in text and "write part2.txt" in text
        assert (session["path"] / "part1.txt").exists()
        commit(session["path"], "done", {"part2.txt": "2"})
        return "idle"

    controller, sessions = make_controller(
        tracked_repository,
        {"big": big},
        [TaskSpec("big", "Big", "Do both parts")],
        context_threshold=0.5,
    )

    assert drive(controller) == "completed"
    first, second = sessions.sessions["s1"], sessions.sessions["s2"]
    assert sum(m.startswith("Context limit") for m in first["messages"]) == 1
    assert first["labels"]["orch.state"] == "partial"
    assert second["labels"]["orch.state"] == "done"
    assert sessions.created[1]["siblings_fenced"], (
        "the successor started beside an unfenced writer"
    )


def test_missing_telemetry_never_rotates(tracked_repository):
    calls = []

    def slow(session, text):
        calls.append(text)
        if len(calls) == 1:
            return "running"
        commit(session["path"], "done")
        return "idle"

    controller, sessions = make_controller(
        tracked_repository, {"t": slow}, [TaskSpec("t", "T", "Work")], context_threshold=0.01
    )
    controller.setup()
    controller.step()
    controller.step()
    assert sessions.sessions["s1"]["labels"]["orch.state"] == "dispatched"
    assert not any(m.startswith("Context limit") for m in sessions.sessions["s1"]["messages"])


def test_split_creates_subtasks_and_the_plan_task_verifies_the_result(tracked_repository):
    def plan(session, text):
        if "All planned tasks are accepted" not in text:
            commit(
                session["path"],
                "split",
                subtasks=[
                    {"key": "x", "title": "X", "brief": "Write x.txt", "check": "test -f x.txt"},
                    {"key": "y", "title": "Y", "brief": "Write y.txt", "depends_on": ["x"]},
                ],
            )
        else:
            assert (
                "- x (commit" in text
                and "- y (commit" in text
                and (session["path"] / "y.txt").exists()
            )
            commit(session["path"], "done")

    def write(name):
        return lambda session, text: commit(session["path"], "done", {f"{name}.txt": name})

    controller, sessions = make_controller(
        tracked_repository, {"plan": plan, "x": write("x"), "y": write("y")}
    )

    assert drive(controller) == "completed"
    assert [c["title"] for c in sessions.created] == [
        "orch:r1:plan:a1",
        "orch:r1:x:a1",
        "orch:r1:y:a1",
        "orch:r1:plan:a2",
    ]


def test_invalid_split_is_rejected_without_touching_the_graph(tracked_repository):
    answers = iter(
        [{"subtasks": [{"key": "x", "title": "X", "brief": "b", "depends_on": ["x"]}]}, None]
    )

    def plan(session, text):
        proposal = next(answers)
        if proposal:
            commit(session["path"], "split", **proposal)
        else:
            assert "invalid split" in text and "cycle" in text
            commit(session["path"], "blocked", summary="cannot split")

    controller, _ = make_controller(tracked_repository, {"plan": plan})
    assert drive(controller) == "blocked: plan"
    assert set(statuses(controller)) == {"plan"}


def test_retry_ceiling_blocks_a_task_that_never_hands_off(tracked_repository):
    controller, sessions = make_controller(
        tracked_repository,
        {"t": lambda session, text: "idle"},
        [TaskSpec("t", "T", "Work")],
        max_retries=1,
        max_nudges=1,
    )
    assert drive(controller) == "blocked: t"
    assert len(sessions.sessions) == 2 and all(s["fenced"] for s in sessions.sessions.values())
    assert [s["labels"]["orch.state"] for s in sessions.sessions.values()] == ["failed", "failed"]


def test_restart_adopts_live_and_lost_attempts_instead_of_duplicating(tracked_repository):
    behaviors = {"t": lambda session, text: "running", "u": lambda session, text: "running"}
    tasks = [TaskSpec("t", "T", "Work"), TaskSpec("u", "U", "Other work")]
    first, sessions = make_controller(tracked_repository, behaviors, tasks)
    original_create, calls = sessions.create, []

    def lost_response(**kwargs):
        session_id = original_create(**kwargs)
        calls.append(session_id)
        if kwargs["title"].startswith("orch:r1:u:"):
            raise TimeoutError("response lost after the session was created")
        return session_id

    sessions.create = lost_response
    first.setup()
    with pytest.raises(TimeoutError):
        first.step()
    restarted = Controller(
        first.plan,
        Tracker(tracked_repository, "r1"),
        sessions,
        log=lambda _: None,
        clock=first.clock,
    )
    sessions.create = original_create
    restarted.setup()
    restarted.step()
    assert sorted(s["title"] for s in sessions.sessions.values()) == [
        "orch:r1:t:a1",
        "orch:r1:u:a1",
    ]
    lost = next(s for s in sessions.sessions.values() if s["title"] == "orch:r1:u:a1")
    assert len(lost["messages"]) == 1, "the adopted session received its brief exactly once"


def test_cancel_fences_live_workers_and_survives_restart(tracked_repository):
    controller, sessions = make_controller(
        tracked_repository, {"t": lambda session, text: "running"}, [TaskSpec("t", "T", "Work")]
    )
    controller.setup()
    controller.step()
    assert controller.epic is not None
    controller.tracker.set_flag(controller.epic, "orch-cancelled", True)
    assert controller.step() is False and controller.outcome == "cancelled"
    assert (
        sessions.sessions["s1"]["fenced"]
        and sessions.sessions["s1"]["labels"]["orch.state"] == "cancelled"
    )
    restarted = Controller(
        controller.plan,
        Tracker(tracked_repository, "r1"),
        sessions,
        log=lambda _: None,
        clock=controller.clock,
    )
    assert drive(restarted) == "cancelled" and len(sessions.sessions) == 1


def test_pause_stops_new_dispatches(tracked_repository):
    controller, sessions = make_controller(
        tracked_repository, {"t": lambda session, text: "running"}, [TaskSpec("t", "T", "Work")]
    )
    controller.setup()
    assert controller.epic is not None
    controller.tracker.set_flag(controller.epic, "orch-paused", True)
    assert controller.step() is False and controller.outcome == "paused" and not sessions.sessions
