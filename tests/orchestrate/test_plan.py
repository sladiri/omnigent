"""Run definitions and proposed task graphs are validated before anything reaches the tracker."""

import pytest

from omnigent.orchestrate.plan import Limits, PlanError, load_plan, parse_tasks


def _task(key, *depends, **extra):
    return {
        "key": key,
        "title": f"Task {key}",
        "brief": f"Do {key}.",
        "depends_on": list(depends),
        **extra,
    }


def test_graph_with_fan_in_is_accepted():
    tasks = parse_tasks(
        [_task("a"), _task("b"), _task("c", "a", "b", check="test -f c.txt")], limits=Limits()
    )
    assert [t.key for t in tasks] == ["a", "b", "c"]
    assert tasks[2].depends_on == ("a", "b") and tasks[2].check == "test -f c.txt"


@pytest.mark.parametrize(
    ("raw", "existing", "message"),
    [
        ([_task("a", "b"), _task("b", "a")], set(), "cycle"),
        ([_task("a", "missing")], set(), "unknown"),
        ([_task("a"), _task("a")], set(), "unique"),
        ([_task("a")], {"a"}, "unique"),
        ([_task("plan")], set(), "invalid task key"),
        ([_task("Bad Key")], set(), "invalid task key"),
        ([{"key": "a", "title": "", "brief": "x"}], set(), "title"),
        ([_task(f"t{n}") for n in range(3)], {"x", "y"}, "max_tasks"),
        ([], set(), "non-empty"),
        ([_task("a") | {"depends_on": "b"}], set(), "list of keys"),
        ([_task("a") | {"check": ["rm"]}], set(), "check must be"),
        ([_task("a") | {"title": "--force"}], set(), "invalid title"),
        ([_task("a") | {"brief": "x" * 5000}], set(), "brief exceeds"),
        ([{"key": 7, "title": "t", "brief": "b"}], set(), "invalid task key"),
    ],
)
def test_invalid_graphs_are_rejected(raw, existing, message):
    with pytest.raises(PlanError, match=message):
        parse_tasks(raw, existing=existing, limits=Limits(max_tasks=4))


def test_new_tasks_may_depend_on_existing_ones():
    tasks = parse_tasks([_task("b", "a")], existing={"a"}, limits=Limits())
    assert tasks[0].depends_on == ("a",)


def test_load_plan_reads_yaml_and_rejects_unknown_limits(tmp_path):
    run = tmp_path / "run.yaml"
    run.write_text(
        "run_id: demo-1\ngoal: Build it\nrepo: .\nbase: main\n"
        "server: http://127.0.0.1:8799/\nhost_id: h1\n"
        "limits: {context_threshold: 0.2, max_concurrency: 3}\ntasks:\n"
        "  - {key: a, title: A, brief: Do A}\n"
    )
    plan = load_plan(run)
    assert plan.server == "http://127.0.0.1:8799" and plan.limits.context_threshold == 0.2
    assert plan.limits.max_concurrency == 3 and plan.tasks[0].key == "a"
    run.write_text(run.read_text().replace("max_concurrency: 3", "max_speed: 3"))
    with pytest.raises(PlanError, match="unknown limits"):
        load_plan(run)


def test_a_managed_run_needs_a_credential_free_repository_url(tmp_path):
    base = "run_id: m1\ngoal: g\nrepo: .\nbase: main\nserver: http://s\n"
    run = tmp_path / "run.yaml"
    run.write_text(base + "remote: https://github.com/org/sandbox\n")
    plan = load_plan(run)
    assert plan.remote == "https://github.com/org/sandbox" and plan.host_id == ""
    for bad in ("https://user:token@github.com/org/sandbox", "/srv/repo.git"):
        run.write_text(base + f"remote: {bad}\n")
        with pytest.raises(PlanError, match="remote must be"):
            load_plan(run)
    run.write_text(base)
    with pytest.raises(PlanError, match="missing host_id"):
        load_plan(run)
