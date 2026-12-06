"""The opt-in Codex preset must never route unavailable or paid workers."""
import json
from dataclasses import replace
from pathlib import Path

import pytest

from agentic_sdlc.executors import (
    AuthMode,
    ExecutionType,
    RouteRequest,
    RouteStatus,
    RuntimeStatus,
    TaskClass,
    load_executors,
    load_routing_policy,
    route_executor,
)
from agentic_sdlc.models import RiskLevel

ROOT = Path(__file__).resolve().parents[1] / "examples" / "codex-subscription"


@pytest.fixture
def config():
    profile, = load_executors(json.loads((ROOT / "executors.json").read_text()))
    policy = load_routing_policy(json.loads((ROOT / "routing-policy.json").read_text()))
    return profile, policy


@pytest.mark.parametrize(
    ("task_class", "capability"),
    [
        (TaskClass.TRIAGE, "specify"),
        (TaskClass.PLANNING, "plan"),
        (TaskClass.IMPLEMENTATION, "edit-code"),
        (TaskClass.REVIEW, "review-code"),
        (TaskClass.REPAIR, "repair"),
    ],
)
def test_subscription_only_routes_after_explicit_activation(config, task_class, capability):
    profile, policy = config
    request = RouteRequest("owner/example", task_class, RiskLevel.HIGH, (capability,), budget_usd=2)
    ready = replace(
        profile, available=True, runtime_status=RuntimeStatus.READY,
        subscription_capacity_remaining=2, quality_lower_bound=0.95,
        model="verified-account-model", permitted_repositories=("owner/example",),
    )
    paid = replace(
        ready, executor_id="paid", execution_type=ExecutionType.DIRECT_API,
        auth_mode=AuthMode.API_KEY, direct_cost_usd=0.1, shadow_cost_usd=0,
    )
    claude = replace(paid, executor_id="claude", provider="anthropic", model_alias="claude")
    blocked = route_executor(request, (profile, paid, claude), policy)
    assert blocked.status is RouteStatus.INSUFFICIENT_BUDGET_OR_ASSURANCE
    result = route_executor(request, (ready, paid, claude), policy)
    assert result.selected_executor_id == profile.executor_id
    assert result.execution_surface == "provider-cloud"
    exhausted = replace(ready, subscription_capacity_remaining=0)
    assert not route_executor(request, (exhausted, paid, claude), policy).selected_executor_id


def test_unknown_specialist_capability_not_assumed(config):
    profile, policy = config
    ready = replace(
        profile, available=True, runtime_status=RuntimeStatus.READY,
        subscription_capacity_remaining=2, quality_lower_bound=0.99,
    )
    request = RouteRequest(
        "owner/example", TaskClass.SPECIALIST_VALIDATION, RiskLevel.HIGH,
        ("review-quantitative",), budget_usd=2,
    )
    assert not route_executor(request, (ready,), policy).selected_executor_id
