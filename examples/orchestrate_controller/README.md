# Orchestrate controller (opt-in prototype)

`python -m omnigent.orchestrate` turns an approved goal into a Beads task graph and works it with fresh
agent sessions. It is separate from the workflow controller: Review, Compare and Implement, their
policies, the `workflow_journal` tool and the web UI are unchanged.

## Model

| Store | Holds | Authority |
| --- | --- | --- |
| Beads (the repository's existing tracker) | Run epic, tasks, dependencies, claims, handoff references | Task graph and completion |
| Worker session labels (`orch.run`, `orch.key`, `orch.task`, `orch.attempt`, `orch.state`, ...) | One Omnigent session per attempt | Execution ownership and ceilings |
| Git task branches (`orch/<run>/<task>`) | The work and `.orch/<task>.json` handoffs | Artifacts |

The controller is an external process that uses the session API with the stored CLI login. Each pass
rebuilds its view from the three stores, so a restarted controller continues the run. A file lock
lets only one controller work a run. Only the controller claims, closes or changes Beads issues.

- **Dispatch:** a ready task is claimed (`br update --claim`; a second actor is refused) and gets a
  worktree with every predecessor branch merged. The attempt is a new session titled
  `orch:<run>:<task>:a<n>`. A lost create response is adopted on the next pass, and the brief carries a
  deterministic `stable_id`.
- **Handoff:** the worker commits `.orch/<task>.json` (`done`, `partial`, `blocked` or `split`). A
  handoff counts only when that file changed after the attempt's start commit. `done` requires a
  clean worktree (all work committed) and must pass the task's `check` before the task closes. Successors receive each
  direct predecessor's summary (bounded), not transcripts.
- **Rotation:** while a worker runs, the controller reads `omnigent.last_context_tokens/window`. At
  `context_threshold` it sends one checkpoint request. The worker commits a `partial` handoff and the
  next attempt starts in the same worktree. Missing telemetry never rotates.
- **Fencing:** every attempt ends with the `omnigent.closed` label and `stop_session`. The end takes
  effect only once the runner is offline; until then the attempt stays `fencing` and no successor
  starts. An attempt without progress for `attempt_timeout_s` fails and counts toward retries.
- **Decomposition:** a run without tasks starts a `plan` task. Its `split` subtasks are validated (keys,
  dependencies, cycles, `max_tasks`) and added to Beads. The plan task then waits for them and runs again
  to verify the integrated result.
- **Control:** `pause`, `resume` and `cancel` set labels on the run epic, so they survive restarts.
  `cancel` fences live workers, also without a running controller. Launch, retry, rotation,
  concurrency and task ceilings are counted from the stores. A run that can make no progress stops
  with `blocked: ...` or `stalled: ...` instead of polling forever.

## Use

```sh
python -m omnigent.orchestrate start run.yaml      # runs until completed, blocked, paused or cancelled
python -m omnigent.orchestrate status run.yaml
python -m omnigent.orchestrate pause|resume|cancel run.yaml
```

```yaml
run_id: demo-1
goal: Build ...
repo: /path/to/repository     # main checkout with an existing .beads tracker
base: main
server: http://127.0.0.1:8799
host_id: <host that runs the workers>
agent: claude-native-ui
limits: {max_concurrency: 2, max_launches: 8, max_retries: 1, max_rotations: 2, context_threshold: 0.5}
tasks:                        # omit to let a planner decompose the goal
  - {key: a, title: A, brief: ..., check: "python3 -m unittest -q"}
  - {key: b, title: B, brief: ..., depends_on: [a]}
```

The login comes from `omnigent.cli_auth` for `server`; set `OMNIGENT_DATA_DIR` to use a separate grant.

## Experiment results (Aeon laptop, 2026-11-30)

Pinned stack: Omnigent fork 0.21.0, controller at this branch; Beads `br` 0.5.2; Claude Code with
`claude-opus-5-5` (1M window) on a local host connected to a separate server; disposable repositories.
Codex was not tested (no funded OpenAI key).

| Experiment | Result |
| --- | --- |
| D groundwork (`experiments/beads_semantics.sh`) | `ready --label/--epic` scope a run; a parent epic does not block children; `--claim` is exclusive (exit 4); closing a blocked task fails (exit 3) unless `--force`; cycles fail (exit 5); unrelated issues untouched. |
| A telemetry (`experiments/telemetry_probe.py`) | Context labels equal Claude Code's status line per turn (57,762 / 131,026 / 186,342 tokens; off by 199 in one turn). The window comes from the harness. After `stop_session` the labels keep the last value; the controller therefore reads them only while the attempt runs. |
| D static graph (run d1) | Two independent tasks ran concurrently, a fan-in task started after both closed with both handoffs merged (2,242-character brief); acceptance checks passed; unrelated issue untouched. |
| B rotation + E restart (run r1) | At threshold 0.12 the worker crossed at 13.6%, got one checkpoint, committed a partial handoff and was fenced. The controller was killed mid-rotation and restarted; it fenced the old attempt and started a fresh session that continued from the commit. Subagents' context does not count toward the main conversation. |
| Dynamic decomposition (run p1) | A goal-only run split into five tasks (two in parallel), each accepted; the plan task then verified the integrated result. |
| C fresh session, same workspace | Covered by rotation: the next attempt reuses the task worktree with committed and uncommitted work. Managed Microsandbox hosts: see the laptop proof of concept (a second session on a managed host works, but deleting either session removes the VM). |

## Limitations

- Worker scope (work only in the worktree, no push, no tracker edits) is requested in the brief, not
  enforced. Workers on a local host run as the user; isolation needs Microsandbox placement.
- Task `check` commands from a planner's split run on the controller's host. That adds no privilege
  while workers share the host, but must be revisited before workers move into isolated VMs.
- The controller does not start itself after a reboot: run `start` again; it continues the run.

- Write scopes are not validated: parallel tasks that create the same file make the fan-in merge
  conflict, and the dependent task is blocked then.
- Workers run on an external host; managed Microsandbox placement (git-URL workspaces and artifact
  transfer out of the VM) is not wired yet.
- Steering a busy native worker relies on queued delivery after the current turn; a long turn delays
  the checkpoint.
- No Herdr surface yet; use the command line.
