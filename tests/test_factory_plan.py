from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from agentic_sdlc.cli import main
from agentic_sdlc.factory_plan import build_factory_plan, default_factory_plan
from agentic_sdlc.policy import load_policy
from agentic_sdlc.work_graph import WorkGraphError, WorkUnitSpec

REQUEST = "a" * 64


def _unit(key: str, **changes) -> WorkUnitSpec:
    unit = WorkUnitSpec(
        unit_id=key,
        mission_id="implementation-worker",
        mission_version="1.0.0",
        output_artifact="patch",
        write_paths=(f"src/{key}.py",),
    )
    return replace(unit, **changes)


def test_default_plan_is_bound_to_issue_and_revision(policy_file: Path) -> None:
    policy = load_policy(policy_file)
    options = {
        "issue_number": 120,
        "request_digest": REQUEST,
        "mission_id": "implementation-worker",
        "mission_version": "1.0.0",
        "write_paths": ("src/one.py",),
    }
    first = default_factory_plan(policy, **options)
    assert first == default_factory_plan(policy, **options)
    assert first["schemaVersion"] == 1
    assert first["projectId"] == policy.project_id
    assert first["issueNumber"] == 120
    assert first["requestDigest"] == REQUEST
    assert first["order"] == ["implement"]
    unit = first["units"][0]
    assert unit["writePaths"] == ["src/one.py"]
    assert unit["stages"] == ["context", "implement", "verify", "review"]
    changed_revision = default_factory_plan(policy, **(options | {"request_digest": "b" * 64}))
    assert first["planDigest"] != changed_revision["planDigest"]
    changed_issue = default_factory_plan(policy, **(options | {"issue_number": 121}))
    assert first["planDigest"] != changed_issue["planDigest"]


def test_plan_reuses_validated_graph_and_preserves_dependencies(policy_file: Path) -> None:
    policy = load_policy(policy_file)
    alpha = _unit("alpha", concurrency_group="backend")
    beta = _unit("beta", depends_on=("alpha",), concurrency_group="backend")
    first = build_factory_plan(policy, (beta, alpha), issue_number=120, request_digest=REQUEST)
    second = build_factory_plan(policy, (alpha, beta), issue_number=120, request_digest=REQUEST)
    assert first == second
    assert first["order"] == ["alpha", "beta"]
    assert first["units"][1]["dependsOn"] == ["alpha"]
    assert first["units"][1]["concurrencyGroup"] == "backend"


@pytest.mark.parametrize(
    "units",
    [
        (_unit("alpha", depends_on=("beta",)), _unit("beta", depends_on=("alpha",))),
        (_unit("alpha", depends_on=("absent",)),),
        (_unit("alpha"), _unit("beta", write_paths=("src/alpha.py",))),
    ],
)
def test_plan_does_not_bypass_graph_validation(policy_file: Path, units) -> None:
    with pytest.raises(WorkGraphError):
        build_factory_plan(
            load_policy(policy_file),
            units,
            issue_number=120,
            request_digest=REQUEST,
        )


def test_plan_rejects_invalid_identity_and_missing_default_scope(policy_file: Path) -> None:
    policy = load_policy(policy_file)
    for number, digest in ((0, REQUEST), (True, REQUEST), (120, "invalid")):
        with pytest.raises(WorkGraphError):
            build_factory_plan(
                policy,
                (_unit("alpha"),),
                issue_number=number,
                request_digest=digest,
            )
    with pytest.raises(WorkGraphError, match="write scope"):
        default_factory_plan(
            policy,
            issue_number=120,
            request_digest=REQUEST,
            mission_id="implementation-worker",
            mission_version="1.0.0",
            write_paths=(),
        )


def test_plan_factory_cli_matches_library(policy_file: Path, tmp_path: Path, capsys) -> None:
    output = tmp_path / "plan.json"
    args = [
        "plan-factory",
        "--config",
        str(policy_file),
        "--issue",
        "120",
        "--request-digest",
        REQUEST,
        "--mission-id",
        "implementation-worker",
        "--mission-version",
        "1.0.0",
        "--write-path",
        "src/one.py",
        "--write-path",
        "tests/test_one.py",
    ]
    assert main([*args, "--output", str(output)]) == 0
    expected = default_factory_plan(
        load_policy(policy_file),
        issue_number=120,
        request_digest=REQUEST,
        mission_id="implementation-worker",
        mission_version="1.0.0",
        write_paths=("src/one.py", "tests/test_one.py"),
    )
    assert json.loads(output.read_text(encoding="utf-8")) == expected
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out) == expected


@pytest.mark.parametrize("issue, digest", [("0", REQUEST), ("120", "invalid")])
def test_plan_factory_cli_rejects_invalid_identity(
    policy_file: Path, tmp_path: Path, capsys, issue: str, digest: str
) -> None:
    output = tmp_path / "plan.json"
    result = main(
        [
            "plan-factory",
            "--config",
            str(policy_file),
            "--issue",
            issue,
            "--request-digest",
            digest,
            "--mission-id",
            "implementation-worker",
            "--mission-version",
            "1.0.0",
            "--write-path",
            "src/one.py",
            "--output",
            str(output),
        ]
    )
    assert result == 2
    assert "ERROR:" in capsys.readouterr().err
    assert not output.exists()


def test_expand_factory_plan_replays_after_restore(policy_file: Path) -> None:
    from agentic_sdlc.factory_plan import expand_factory_plan
    from agentic_sdlc.orchestration import Orchestrator

    policy = load_policy(policy_file)
    alpha = _unit("alpha", concurrency_group="backend")
    beta = _unit("beta", depends_on=("alpha",), concurrency_group="backend")
    plan = build_factory_plan(policy, (beta, alpha), issue_number=120, request_digest=REQUEST)
    engine = Orchestrator()
    ids = expand_factory_plan(engine, policy, plan, timestamp="2026-11-30T12:00:00Z")
    assert len(ids) == 2
    assert engine.get(ids["beta"]).depends_on == (ids["alpha"],)
    assert engine.get(ids["alpha"]).concurrency_group == "backend"
    assert engine.get(ids["beta"]).concurrency_group == "backend"
    assert engine.get(ids["alpha"]).state.value == "intake"
    restored = Orchestrator.from_dict(engine.as_dict())
    before = restored.as_dict()
    assert expand_factory_plan(restored, policy, plan, timestamp="2026-11-30T13:00:00Z") == ids
    assert restored.as_dict() == before

    revised = build_factory_plan(policy, (alpha, beta), issue_number=120, request_digest="b" * 64)
    other = expand_factory_plan(restored, policy, revised, timestamp="2026-11-30T13:00:00Z")
    assert set(other.values()).isdisjoint(ids.values())


def test_expand_rejects_mutated_plan_before_creating_units(policy_file: Path) -> None:
    from agentic_sdlc.factory_plan import expand_factory_plan
    from agentic_sdlc.orchestration import Orchestrator

    policy = load_policy(policy_file)
    plan = build_factory_plan(policy, (_unit("alpha"),), issue_number=120, request_digest=REQUEST)
    plan["units"][0]["writePaths"] = ["src/changed.py"]
    engine = Orchestrator()
    before = engine.as_dict()
    with pytest.raises(WorkGraphError):
        expand_factory_plan(engine, policy, plan, timestamp="2026-11-30T12:00:00Z")
    assert engine.as_dict() == before


def test_expand_rejects_conflicting_existing_unit_before_any_creation(policy_file: Path) -> None:
    from agentic_sdlc.factory_plan import expand_factory_plan
    from agentic_sdlc.orchestration import Orchestrator

    policy = load_policy(policy_file)
    plan = build_factory_plan(
        policy, (_unit("alpha"), _unit("beta")), issue_number=120, request_digest=REQUEST
    )
    timestamp = "2026-11-30T12:00:00Z"
    ids = expand_factory_plan(Orchestrator(), policy, plan, timestamp=timestamp)
    engine = Orchestrator()
    engine.create_unit(ids["beta"], event_key="unrelated", timestamp=timestamp)
    before = engine.as_dict()
    with pytest.raises(WorkGraphError):
        expand_factory_plan(engine, policy, plan, timestamp=timestamp)
    assert engine.as_dict() == before


def test_orchestrate_expand_plan_cli_persists_intake_and_replays(
    policy_file: Path, tmp_path: Path
) -> None:
    policy = load_policy(policy_file)
    alpha = _unit("alpha", concurrency_group="backend")
    beta = _unit("beta", depends_on=("alpha",), concurrency_group="backend")
    plan = build_factory_plan(policy, (beta, alpha), issue_number=120, request_digest=REQUEST)
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(plan), encoding="utf-8")
    state = tmp_path / "state.json"
    args = [
        "orchestrate",
        "--action",
        "expand-plan",
        "--state",
        str(state),
        "--config",
        str(policy_file),
        "--plan",
        str(plan_file),
        "--timestamp",
        "2026-11-30T12:00:00Z",
    ]
    assert main(args) == 0
    before = state.read_bytes()
    units = json.loads(before)["units"]
    assert len(units) == 2
    prefix = f"factory:{plan['issueNumber']}:{plan['planDigest']}"
    assert units[f"{prefix}:beta"]["dependsOn"] == [f"{prefix}:alpha"]
    for unit in units.values():
        assert unit["state"] == "intake"
        assert unit["concurrencyGroup"] == "backend"
        assert unit["runs"] == []
    assert main([*args[:-1], "2026-11-30T13:00:00Z"]) == 0
    assert state.read_bytes() == before

    plan["units"][0]["writePaths"] = ["src/changed.py"]
    plan_file.write_text(json.dumps(plan), encoding="utf-8")
    assert main(args) == 2
    assert state.read_bytes() == before


def test_orchestrate_expand_plan_cli_requires_inputs(
    policy_file: Path, tmp_path: Path, capsys
) -> None:
    state = tmp_path / "state.json"
    args = [
        "orchestrate",
        "--action",
        "expand-plan",
        "--state",
        str(state),
        "--timestamp",
        "2026-11-30T12:00:00Z",
        "--config",
        str(policy_file),
    ]
    assert main(args) == 2
    assert "--plan" in capsys.readouterr().err
    assert not state.exists()
