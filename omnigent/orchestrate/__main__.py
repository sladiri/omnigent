"""Command line: python -m omnigent.orchestrate start|status|pause|resume|cancel RUN_FILE."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from omnigent.orchestrate.controller import Controller, RunBusyError
from omnigent.orchestrate.plan import load_plan
from omnigent.orchestrate.sessions import OmnigentSessions
from omnigent.orchestrate.tracker import Tracker


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m omnigent.orchestrate")
    parser.add_argument("command", choices=["start", "status", "pause", "resume", "cancel"])
    parser.add_argument("run_file", type=Path)
    parser.add_argument(
        "--poll", type=float, default=5.0, help="seconds between reconciliation passes"
    )
    args = parser.parse_args(argv)
    plan = load_plan(args.run_file)
    tracker = Tracker(plan.repo, plan.run_id)
    controller = Controller(
        plan, tracker, OmnigentSessions(plan.server), log=lambda line: print(line, flush=True)
    )
    if args.command == "start":
        try:
            outcome = controller.run(args.poll)
        except RunBusyError as error:
            print(error)
            return 2
        return 0 if outcome == "completed" else 1
    epic = tracker.ensure_epic(plan.goal)
    if args.command in ("pause", "resume"):
        tracker.set_flag(epic, "orch-paused", args.command == "pause")
    elif args.command == "cancel":
        tracker.set_flag(epic, "orch-cancelled", True)
        controller.cancel_live()  # also when no controller is running
    controller.epic = epic
    tasks = {key: view.issue.status for key, view in controller._tasks().items()}
    attempts = [
        {"title": a.title, "state": a.state, "status": a.status}
        for a in controller.sessions.run_attempts(plan.run_id)
    ]
    print(
        json.dumps(
            {"flags": sorted(tracker.epic_flags(epic)), "tasks": tasks, "attempts": attempts},
            indent=1,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
