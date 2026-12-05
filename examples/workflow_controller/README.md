# Coding workflow controller

This custom agent implements candidates in separate Git worktrees, runs three
review/fix passes, waits for your selection, then publishes only the selected
result. Review uses the existing implementation in its current worktree and skips
the implementation stage. Compare first explores designs without implementation
and waits for your approval. After implementation, it presents a second comparison from recorded
results and waits for a separate final selection. The controller is a packaged
Python policy in `omnigent.workflows`.
Omnigent supplies sessions, durable policy state, child events, and recovery.

The coordinator explains progress and calls the next permitted tool. The policy
supplies worktree paths and worker briefs, records dispatch intent, validates
completion reports, and enforces stage order. Workers cannot advance the run or
publish their changes. Each worker starts with its candidate worktree as the
actual runtime working directory. Active implementation and fix workers may use
ordinary `git worktree add` to create a new adjacent worktree of that repository.
The permission requires local Git metadata and an unused destination. Forced
creation, branch replacement, moving/removing worktrees, and writes outside the
assigned candidate remain blocked. Creation does not assign another repository or
advance a review gate. Review and analysis workers cannot create worktrees.
Read-only `git merge-base` ancestry checks are allowed in implementation, fix,
and review stages.

Implementation, review, and fix workers start a Claude Code goal for
their assigned stage report. Exploration and result comparison do not start goals.
Each worker reads the full task and prior evidence through `workflow_stage`, so
long briefs fit within the native goal objective limit. Claude continues until
the report is ready. The goal ends with a `COMPLETE`, `NEEDS_INPUT`, or `BLOCKED`
report.
The controller decides whether that report passes the stage gate. A missing
user decision stops dependent work and leaves the controller waiting for an
answer. Answers and retries start a fresh worker for the same stage.

Workers can read files and list directories throughout the original repository
with `workflow_read`. The controller supplies the source path; the tool resolves
session subfolders to the Git root. Absolute paths and paths relative to that
root are accepted. When the source is a linked worktree, absolute paths into
Git's main checkout are also readable. This includes shared local instructions
and other monorepo services. External evidence files named in the task belong in
`workflow_draft.evidence_files`. Drafting validates and resolves those files, and
the prepared workflow lists them before Start. Active workers can read these
exact files with `workflow_read` or native file-read tools in all three workflows.
They cannot add files to the approved list or write to external evidence. Evidence
stays outside candidates and publication. Other linked worktrees and paths outside
the source roots and approved files remain blocked, including symlink and traversal escapes. Source
writes and commands remain restricted to the assigned candidate. Paused or
inactive workers cannot use this read access. Reads do not advance any gate.

Beads journaling uses the bundled `workflow_journal` tool. It resolves a session
subfolder to its Git worktree root, then uses that root's existing `.beads`, or
Git's main checkout journal when absent locally.
Its `instructions` action returns `.beads/PRIME.md`. It lists, reads, creates,
claims, comments on, and optionally closes session journals labeled
`session,agent-journal`. It does not initialize journals or edit ordinary tracker
tasks. If neither checkout has a journal, journaling is skipped.
The controller can journal at any state once its repository is known. Active
workers, including review and comparison workers, can record journal entries.
Stopped or inactive workers remain blocked. Journaling grants no source-write
access and does not count as approval or change workflow state.

## Start a run

In the Web UI, select the installed `workflow-controller` agent. Use `implement`
for one approach, `compare` for alternatives, or `review` for an existing
implementation. Describe your task and send it. Answer any missing-input questions,
review the prepared details, then click **Start workflow**. No JSON copying or
separate controller process is needed.

For Review, select the local project, click `review`, and enter either a PR URL
or, for example, "Review my current changes against main." For a PR, the controller
reads its metadata and prepares a clean checkout with `workflow_review_checkout`.
It reuses the PR branch's matching worktree or fetches and creates one. It derives
the target branch and Git merge-base itself. Worktree preparation does not start
review; click **Start workflow** after checking the draft. A Git fetch can wait
for your hardware-key touch. Dirty or conflicting checkouts require your decision.
For current local changes, the controller reviews committed and uncommitted task
changes in that worktree. If the scope or baseline is unclear, it asks before starting.
Routine defects proceed to fixes within the approved scope in the same worktree.
Review defaults to no publication unless you request it.

For Compare, the coordinator shows stable design IDs, expected benefits and
disadvantages, complexity, maintenance cost, risks, assumptions, open questions,
and a reasoned recommendation. These are expectations, not implementation results.
There is no fixed candidate count. Even one design needs your explicit approval.

Use the revision number shown in the comparison. For revision 1:

- `/workflow designs 1 all` approves every remaining design for implementation.
- `/workflow designs 1 select simple cache` approves only those IDs.
- `/workflow designs 1 reject cache` rejects that proposal without starting work.
- `/workflow designs 1 revise Avoid a new dependency` requests revised proposals.
- `/workflow cancel` cancels at a stopped decision gate and preserves the record.

After a rejection, the coordinator presents the remaining choices again. A
revision creates a new approval number; old approvals cannot authorize it. A
material design change discovered during implementation stops that candidate for
new proposals and approval. `/workflow answer` cannot approve a design change.
Only approved designs receive isolated worktrees and the existing review stages.
Earlier proposal rounds, decisions, evidence, and worktrees remain available.
Worker briefs include the current proposal revision and design-selection decisions.
Earlier answers retain their question and stage scope. Once selected, a design does
not need a second implementation approval because an older report or journal still
says selection is pending. Other task limits and accepted exceptions remain binding.

When implementation and review finish, the coordinator presents actual behavior,
recorded test and review evidence, tradeoffs, limitations, rejected or unsuccessful
candidates, and a recommendation. Send `/workflow select simple` only after this
second comparison to make the final choice. Implementation approval is not final
selection and does not add publication permission. Ordinary messages, runtime
wakes, goal continuations, and elapsed time never approve either gate.

To launch the packaged agent from a checkout instead:

```sh
/usr/bin/env uv run --no-sync omnigent run examples/workflow_controller --server http://127.0.0.1:6767
```

For a new workflow session, choose **Coordinator: Codex** or **Coordinator: Claude**.
The default is Codex. This selects the controller harness without replacing the
workflow agent or its tools. Configure Codex and/or Claude Code
on the runner for the providers you use. Both server and runner need an
Omnigent installation that includes `omnigent.workflows`.

### Provider, model, and reasoning effort

Choose Codex or Claude in the worker provider selector when preparing a workflow.
The controller passes
`provider="codex"` (default) or `provider="claude"` to `workflow_draft`.
This choice controls worker harnesses and stage models. The coordinator's
harness and model stay fixed after launch; a Codex coordinator can
run Claude workers, and a Claude coordinator can run Codex workers.

| Profile | Worker harness | Implement / fix / verify | Explore / compare / review |
| --- | --- | --- | --- |
| Codex | `codex-native` | `gpt-6.2-sol` | `gpt-6.2-astra` |
| Claude | `claude-native` | `claude-opus-5[1m]` | `claude-fable-5-2[1m]` |

Fix stages use high effort. Other worker stages use xhigh effort.
The controller defaults to Sol at high effort. Configure access to the chosen
models on the runner. No extra journal or publication sessions are created.

The bundle's `guardrails.policies.workflow.factory_params` holds the default
Codex `worker_defaults` and `stages`, plus the Claude settings under
`profiles.claude`. Each run can override `harness`, `model`, and
`reasoning_effort` through `worker_defaults` or a named stage. For example:

```yaml
provider: claude
stages:
  implement:
    reasoning_effort: high
```

Stage settings override worker defaults. Use exact stage names: `explore`,
`compare-results`, `implement`, `review-a`, `fix-a`, `verify-a`,
`review-b-standards`, `review-b-spec`, `fix-b`, `verify-b-standards`, and
`verify-b-spec`. Unknown profiles, harnesses, stages, or settings are rejected.
The worker explicitly allows both native harnesses. Other providers are not
supported by this bundle yet.

The resolved configuration is saved with the approved draft and workflow run.
Each fresh worker gets its stage's harness, model, and effort. Resume and reconciliation
reuse existing workers without changing either setting. A retry creates a new
worker with the saved stage settings. Reinstalling the bundle changes defaults
for new runs, not settings already saved in a run. Model selection does not
guarantee prompt-cache hits.

The coordinator prepares the start command for you. For direct API/CLI use,
send a JSON definition with the repository and task. Implement and Compare need
a clean repository so candidate ownership is unambiguous. Review accepts the
existing worktree, including uncommitted changes. `baseline` fixes the comparison
starting point; `base` is the intended PR target branch.

```text
/workflow start {"workflow":"compare-review-fix","repository":"/absolute/path/to/repository","task":"Implement the requested behavior and run its acceptance checks.","baseline":"main","base":"main","candidates":[{"id":"simple","task":"Use the simplest existing helper."},{"id":"alternative","task":"Implement the agreed alternative."}],"publish":true}
```

For Compare, `candidates` are optional initial suggestions, never approval.
Use `workflow: implement-review-fix` with a candidate when the implementation
approach is already clear. It retains the existing review and selection behavior.
Use `workflow: review-fix` with exactly one candidate to review the existing
implementation in `repository`. The baseline must precede the changes to review;
preparation preserves the current branch, files, index, and commits. Detached HEAD
is refused because the reviewed branch must remain identifiable across resume.
Each workflow button highlights its choice and replaces earlier workflow prefixes
in the draft. Send prepares the request; it does not start implementation.
The controller calls `workflow_status` for preparation guidance, asks for missing
inputs, and uses `workflow_draft` to validate the command with the same parser
used at startup. The validated draft is saved across restarts without filesystem
or worker side effects. The Web UI shows its task, repository, baseline, target
branch, candidate branch, and publication permission. **Start workflow** submits
`/workflow start-draft <token>` for that specific draft. New user instructions or
a replacement draft invalidate the previous token. GitHub source, PR and discussion
reads are available to the controller in every state and to active workers.
Both the connected GitHub app and the `GitHub` MCP server are supported,
including native hook names and JavaScript tool aliases.
GitHub mutations remain blocked; publication still uses its separate gate.
Only an idle Review controller may prepare a PR checkout. It requires an existing
local repository whose origin matches the PR repository. Compare and Implement
continue to create candidate worktrees through their approved preparation stage.

Known Linear reads and ticket creation/editing are available to the controller in
every state, including paused, complete and cancelled states. Availability does not
authorize a ticket change: each change must follow an explicit user request or
applicable repository instructions. Active implementation/fix workers have the same
ticket operations within their assigned scope. Active review, verification,
exploration and comparison workers may read only and must report proposed edits
to the controller. Paused, stopped and inactive workers have no Linear access.
Deletion, comment writes and unrelated mutations remain blocked. Both JavaScript
aliases and native hook names are supported. Linear calls and results do not change
workflow state, approve designs, start implementation, or authorize publication. Pass an exact requested
branch through `workflow_draft`'s `branch` argument for Implement or Review; Compare
assigns separate branches after design approval. The separate
`omnigent-workflow` skill is not this controller's command reference.
Each button records its choice so the prepared start message cannot silently
switch workflows. Direct definitions with multiple candidates
and no workflow name also select Compare. New Compare runs use these gates;
already-running workflows retain their saved workflow kind. `publish: true`
authorizes the final signed commit, branch push, and PR creation after selection.
Use `publish: false` to stop with the selected reviewed worktree. The completion
handoff for Implement, Compare, and Review includes the exact
`/workflow publish <selected-id>` command as an optional next step (for Review,
normally `/workflow publish current`). Send it in the same chat to publish later.
This explicitly authorizes the existing signed commit, push, and PR stages.
It does not authorize merge or deployment.
The controller rechecks the reviewed contents; relevant changes require fresh reviews and
selection. Ordinary messages and worker output cannot grant this permission.
Commit-only requests do not authorize this command. Starting a run
does not authorize merging or deployment.

Implement and Compare preparation create dedicated candidate branches and
worktrees. Preparation records ownership under the repository's common Git directory in `omnigent-workflows/`.
It reuses worktrees already owned by the same run and preserves other worktrees.
Implement candidate entries can specify `branch` and `workspace` before the run
begins. Compare derives owned paths from the approved proposal revision.
Existing unrelated branches or paths are refused rather than taken over.
If preparation fails before a worker starts, **Answer** accepts recovery instructions.
The coordinator can validate a revised draft in the same session; **Start workflow**
approves its new branch, baseline and publication settings. Prior worktrees and
ownership records are preserved. Use `/workflow retry` when only a setup problem
was repaired and the original inputs still apply. Once a worker has started,
recovery remains scoped to its stage; a new draft cannot replace the run.

If `~/bin/setup-worktree.py` exists, preparation invokes it for the candidate
worktree. Set `worktree_setup` to an absolute helper path when needed. An explicit
missing helper is an error. `worktree_setup: false` is for disposable test repos;
it must not override repository instructions requiring local setup.

## Stages and evidence

Analysis reports use nonempty strings for top-level `evidence`, `checks`, and
`recommendation.reasons`. Result-row `evidence` remains a list of recorded stage
keys. Invalid reports identify the field, remain saved across restart, and return
to the worker on retry so completed research can be reused. Correcting a report
does not approve a design or authorize implementation or publication.

Each candidate receives three review roles. Review skips `implement`:

```text
implement
review-a (Ponytail)
review-b-standards + review-b-spec (independent parallel workers)
```

A uses the installed `ponytail` and `ponytail-review` skills. B uses the
installed `code-review` skill. The worker's
`agents/worker/config.yaml` lists each allowed global skill directory under
`os_env.sandbox.read_paths`. It includes the current installations under
`~/.agents/skills`, `~/.codex/skills` and `~/.claude/skills`, including individual
Codex system skills. Claude workers read a skill and its references with `Read`
using absolute paths. Codex workers use a plain `cat` or `sed -n 'N,Mp'`
command after the brief's `cd` prefix. The controller allows reads of entries
installed under `~/.agents/skills`, `~/.codex/skills` (including `.system`) and
`~/.claude/skills`. Symlink targets are supported; paths escaping an installed
skill and writes to skills are denied. The `read_paths` list applies only to
Omnigent `sys_os_read`, which native workers do not get.
Reading a skill does not authorize its actions or bypass workflow gates.
The Standards and Spec subreviews must remain independent. The controller
dispatches each pair in parallel to separate fresh worker sessions and waits
for both reports. Missing required skills block the
stage. Reviews inspect the complete
working-tree change and connected code against the saved baseline. They do not
require an intermediate commit.

Clean reviews start no fix or verification workers. Actionable findings route to
`fix-a` or `fix-b`. Each actual fix receives an independent targeted recheck
(`verify-a`, or the B axes that reported findings). Rechecks confirm resolutions,
affected behavior, and checks required for the actual change. They retain
unresolved findings and loop back to fixes within the attempt limit. A fix that
changes no relevant contents cannot resolve source findings. Graphify housekeeping
findings must include generated `paths`. When every outstanding finding names
only generated graph files and only those files changed, the controller accepts
the update without test or review verification. Missing finding paths receive
the normal source-finding safeguards.

Completed review evidence is retained. Full reviews reopen only when a targeted
recheck reports `reopen_reviews: [{role, reason, paths}]` for a material effect on
previously reviewed behavior. The controller requires an existing review role,
a nonempty concrete reason, and affected paths from the actual fix. It persists
the reason and scheduling decision. Unexpected non-graph edits outside a fix
invalidate the previous reviews conservatively. No final full review repeats.

Implementation and fix workers perform required Graphify updates before handoff.
Host snapshots record per-path fingerprints. The controller compares them and
recognizes generated Graphify artifacts. Changes only to those artifacts preserve
code-review and test evidence and start no tests, graph validation, or review
workers. Source, tests, build configuration, instructions (including instruction
files inside graphify-out), and mixed changes retain their applicable checks.
Unknown path evidence never qualifies for the Graphify-only exemption.

Content snapshots still include generated graph files, tracked and nonignored
untracked files, staged and unstaged working contents, symlinks, and executable
bits. The full publication hash changes when generated files change; only review
scheduling receives the exemption. Selection rechecks this full snapshot. Graph-only
updates retain selection and update the authorized publication snapshot. Mixed or
non-graph changes require review and selection again.

Findings, original reports, targeted recheck evidence, snapshot fingerprints, and
scheduling decisions are saved in session state across pause/resume and restart.
All applicable review roles and all existing user and publication gates are
required for completion. The host also compares the working contents with the
saved Git baseline, including nonignored untracked files. A candidate whose
entire task diff is generated Graphify output has no applicable code reviews.
Missing baseline path evidence keeps all three reviews required. Explicitly accepted
exceptions stay in saved decisions; the controller adds none.

New runs use scheduler version 2. Existing in-progress runs retain their state and
worker settings; this change does not migrate, repair, or advance them. New worker
dispatch from a previous-scheduler run is refused. Complete such a run with its
original runtime, or start a new workflow after preserving its work and decisions.
Retired C and final-B stages cannot be dispatched. No finish or override action is
provided. Updating the installed bundle alone does not reload imported Python
policy code. Activate the code and bundle in both server and host on the next
user-controlled restart, then create a new workflow. Do not restart shared services
as part of verification.

## Questions, selection, and recovery

All workflows separate review from fixing. Every initial review and verification
routes actionable defects within the approved scope to fixes.
Only real decisions, missing information, conflicting instructions, additional
authorization, or missing capabilities pause dependent work. Questions identify
what is needed and why the worker cannot proceed. The parallel Standards and Spec
reviews collect both reports; a decision in either report pauses the pair, including
mixed reports with routine defects. No fix starts while that decision is pending.
Explicitly accepted exceptions remain in saved decisions and worker briefs across
answers and restart. Reviews cannot create or broaden exceptions.

The coordinator presents the findings and questions. In the web UI, click **Answer**,
enter your decision, then click **Submit answer**. Nothing resumes until you submit.
An answer to a replaced question is refused. Text clients can reply with
`/workflow answer <decision and instructions>`, for example:
`/workflow answer Keep the existing API and fix the missing validation`.
Completed reviews then proceed to their fix stage. Incomplete or blocked reviews
run again with your answer. Review decisions and evidence survive restart.
A materially different Compare design still requires new proposal approval.

After a restart, `workflow_status` and `workflow_reconcile` can recover a saved
`NEEDS_INPUT` report from the assigned idle native worker. Recovery opens the user
decision gate; it never treats idle alone as completion or advances successful work.

Other workers also wait when they need a decision. A stopped stage in `blocked`
shows **Answer** too. Submit recovery instructions to retry the same stage through
its snapshot checks. The answer records instructions; it does not itself grant
access, change the baseline, or assign a companion repository. Resolve those
capability blockers before retrying. Pending or uncertain workers require
reconciliation first. Design and final-selection gates retain their own commands.
Unrelated messages, runtime wakes, and goal continuations are not answers. `/workflow retry` cannot bypass a
review decision; it only retries a blocked terminal stage after you resolve its
blocker. Automatic attempts are bounded by `max_attempts` in config. An explicit
Answer, retry, or reconciled retry-dispatch permits one additional attempt of the
same stage. Completed parallel siblings are reused when relevant contents are
unchanged. This permission survives restart and
is consumed by dispatch. It does not reset the attempt history, approve a new
design, or bypass a review or publication gate.
To abandon a candidate blocked or waiting at review, send
`/workflow reject <id> <reason>`. The controller preserves its worktree and
advances to the next candidate. Rejected
candidates cannot be selected.

After the result comparison is presented, send an exact final selection:

```text
/workflow select simple
```

The other candidate worktrees remain available. The controller does not copy the
selected files into the original checkout. Review already operates in the
original worktree; its fixes are present there.

Explicit workflow workers wake the controller when they finish.
If a worker returns an invalid stage ID, the workflow blocks and preserves its
question and evidence. Use **Answer** to supply recovery instructions or
`/workflow retry` to request a corrected report. Either repeats the stage;
neither accepts the invalid evidence as completion.

Resume the original coordinator session after interruption. Ask it to drain its
inbox and report the saved workflow state. `workflow_status` reads its durable
state, including proposals, approval decisions, and both waits.
`workflow_present` renders the saved comparison again after reconnect. Failed or
cancelled workers can be retried after their terminal event and stopped state are
confirmed. `workflow_reconcile` looks for the child belonging to an
uncertain dispatch before another send is allowed. A recovered child is observed
through its existing inbox; it is not dispatched again. If no child exists,
inspect and stop any old in-flight dispatch before explicitly authorizing
`/workflow retry-dispatch`. This avoids competing writers when the original send
has an unknown outcome.

Publication runs on the local host. It preserves signing settings, obtains the
active graphical pinentry environment, and allows Git's hardware-key interaction
to wait. The operation saves publication progress and checks local HEAD, the pinned push
destination, and existing PRs before repeating work after interruption. A follow-up
at the last published commit archives the completed record and starts a new one
for the same branch and destination. Incomplete records remain pinned for retry.
Open PRs can advance to the reviewed commit by a normal fast-forward push; the
operation verifies the remote branch and PR head afterward. Closed or merged PRs
never cause their deleted branches to be recreated. Do not
start a second publication process while the first is waiting for your key.

The coordinator supplies commit/PR text from the final diff. The host operation
checks the repository PR template, stages the owned candidate files, and runs
pre-commit when the candidate contains `.pre-commit-config.yaml`. New files are
included in these checks. Configured repositories require `.venv/bin/pre-commit`
or `pre-commit` on PATH. Other repositories use their native Git commit hooks;
the workflow does not impose an unrelated check framework. Repository-required
checks remain part of review and verification. Publication failures leave
the run blocked; fix the cause, then retry the same run. Native approval prompts
must be answered through their native UI.

## Verify in isolation

Run in the repository's development environment:

```sh
/usr/bin/env uv run --no-sync pytest \
  tests/policies/test_workflow_controller.py \
  tests/policies/test_workflow_comparison.py \
  tests/policies/test_workflow_review_scheduling.py \
  tests/tools/test_workflow_operations.py \
  tests/e2e/test_workflow_controller_e2e.py \
  tests/e2e/test_workflow_review_routing_e2e.py -v
```

The tests use temporary repositories, a real isolated server and runner, and a
scripted model endpoint. They do not call a model provider or change the running
Omnigent installation. The coding end-to-end test creates a candidate worktree,
executes worker file tools, checks reviewer and out-of-worktree write denial,
reads the assigned stage brief, resumes a question after restart, completes the
parallel review pairs, restarts the runner again, and requires selection before
publication. The Review case uses the current dirty worktree, skips implementation,
and exercises the same review waits and recovery. The Compare case also checks
read-only exploration, complete proposal presentation, revision, rejection, subset approval, no early worktree
creation, durable design waiting, and the final result comparison. Policy tests
cover all-design approval, single-design approval, cancellation, unsuccessful
candidates, stale decisions, and invalid evidence. A separate isolated server
restart check reloads both the design wait and the recorded approval from disk. Only
the external publication effect is replaced in that test; operation tests cover
Git state and mocked GitHub interactions separately.

For a manual check, run a small change in a disposable repository. Confirm that
the original checkout stays unchanged, direct reviewer file writes are denied,
and each review leaves the content snapshot unchanged. Confirm that no commit
or PR exists before selection and only the selected candidate is published.
Restart the isolated runner while waiting for selection and verify the evidence
and selected state remain intact.

## Runtime contract and scope

Delayed child-result policies receive `event.request_data.subagent` containing
terminal `status` and `work_id`. Failed and cancelled turns cannot pass with
success-looking text. Delivery IDs, deterministic dispatch titles, and saved
child IDs prevent duplicate or stale completion events from advancing the run.
The trusted `root_conversation_id` identifies inherited worker policy calls.
The controller also supplies a trusted `workspace` on each named child creation.
Omnigent binds the child's runtime and OS tools to that directory before its
first turn. A continuation cannot change an existing child's workspace.
Worker briefs supply an explicit `cd` prefix for native shell calls because native
hooks omit `workdir`. Workers use their harness's own tools; native harnesses do
not get `sys_os_*`. The controller checks every file path before the tool runs:

| Harness | Edits | Reads |
| --- | --- | --- |
| `codex-native` | `apply_patch` | Shell after the brief's `cd` prefix |
| `claude-native` | `Write`, `Edit` | `Read`, `Glob`, `Grep`, shell |

The controller parses each `apply_patch`, including one run from the shell, and
allows it only when every Add, Update, Delete, and Move-to path is absolute and
inside the stage's candidate worktrees. `Write` and `Edit` follow the same rule. `Glob` and `Grep`
need an absolute `path` and a relative pattern. Reviews and rechecks cannot edit.
Exploration and comparison allow the exact brief commands plus plain `cat`,
`head`, `tail`, `wc`, `ls`, and `sed -n 'N,Mp'` reads of absolute candidate,
skill, or evidence paths, with only simple count and listing options. Both bundles set `tool_groups.journal: false`, so
Omnigent's built-in journal and workflow tools do not reach them.

Workers run as the local user with `os_env.sandbox.type: none`. Policy guards
constrain declared paths, deny reviewer write tools, and reject publication commands. They are workflow controls, not a security sandbox
for arbitrary shell code: in implement, fix, and review stages a shell command
can still write outside the candidate. Use a trusted local repository and runner.

This controller targets one local server and its runner. It does not provide a
multi-server distributed lock. The quality of proposed designs, recommendations,
and native Claude reviews requires manual provider-backed verification. Deterministic
tests validate the tool and state transitions. Keep the coordinator session and candidate worktrees until
publication and its evidence are complete.
