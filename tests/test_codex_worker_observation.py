"""Observed Codex CLI identifiers are bounded metadata, not resume authority."""

from __future__ import annotations

import json

import pytest

from agentic_sdlc.codex_subscription import run_subscription
from agentic_sdlc.executors import AuthMode, ExecutionType, ExecutorProfile, TaskClass

THREAD = "0199a213-81c0-7800-8aa1-bbab2a035a53"


@pytest.mark.parametrize(
    ("thread_ids", "expected", "status"),
    [
        ([THREAD], THREAD, "completed"),
        ([THREAD, THREAD], THREAD, "completed"),
        ([], None, "completed"),
        (["credential-shaped-untrusted-input"], None, "failed"),
        ([THREAD, "0199a213-81c0-7800-8aa1-bbab2a035a54"], THREAD, "failed"),
    ],
)
def test_worker_observed_thread_and_timestamps(tmp_path, thread_ids, expected, status):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / ".git").mkdir()
    profile = ExecutorProfile(
        executor_id="subscription",
        provider="codex",
        adapter="codex-cli",
        adapter_version="1",
        execution_type=ExecutionType.SUBSCRIPTION_RUNNER,
        auth_mode=AuthMode.OAUTH,
        model="codex",
        model_alias="codex",
        model_family="codex",
        task_classes=(TaskClass.IMPLEMENTATION,),
        capabilities=("edit-code",),
    )
    events = [{"type": "thread.started", "thread_id": value} for value in thread_ids]
    events.extend(
        [
            {"type": "turn.started"},
            {
                "type": "item.started",
                "item": {"type": "command_execution", "command": "private command"},
            },
            {"type": "turn.completed"},
        ]
    )
    executable = tmp_path / "codex-stub"
    executable.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "if 'login' in sys.argv:\n"
        "    print('Logged in using ChatGPT'); sys.exit(0)\n"
        "assert '--ephemeral' in sys.argv\n"
        f"for event in {events!r}:\n"
        "    print(json.dumps(event), flush=True)\n"
    )
    executable.chmod(0o700)
    target = tmp_path / "run"
    report = run_subscription(
        profile,
        worktree=checkout,
        prompt="private task",
        run_dir=target,
        codex_path=str(executable),
    )
    assert report["status"] == status
    assert report["observedThreadId"] == expected
    assert report["firstCommandObservedAt"] is not None
    assert report["turnCompletedObservedAt"] is not None
    assert report["startedAt"] <= report["firstCommandObservedAt"]
    assert report["firstCommandObservedAt"] <= report["turnCompletedObservedAt"]
    assert report["turnCompletedObservedAt"] <= report["finishedAt"]
    saved = (target / "status.json").read_text()
    assert json.loads(saved) == report
    assert "private" not in saved
    assert "credential-shaped-untrusted-input" not in saved
