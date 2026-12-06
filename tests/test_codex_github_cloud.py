"""Subscription issue dispatch must survive retries and distinguish evidence from acceptance."""

import json
import os
import sqlite3
import stat
from concurrent.futures import ThreadPoolExecutor

import pytest

from agentic_sdlc.codex_github_cloud import CloudIssue, dispatch, refresh
from agentic_sdlc.onboard import OnboardError

SHA = "a" * 40
BOT = {"id": 199175422, "login": "chatgpt-codex-connector[bot]"}
ACTOR = {"id": 42, "login": "owner"}
LINK = "https://chatgpt.com/s/cd_" + "c" * 32


class GitHub:
    def __init__(self):
        self.comments = []
        self.lose_response = False

    def __call__(self, args, input=None):
        path = args[1]
        if path == "user":
            return json.dumps(ACTOR)
        if "--input" in args:
            comment = {"id": 201, "user": ACTOR, **json.loads(input)}
            self.comments.append(comment)
            if self.lose_response:
                raise OnboardError("unavailable")
            return json.dumps(comment)
        if "--paginate" in args:
            return json.dumps([[], self.comments])
        if "/commits/" in path:
            return json.dumps({"sha": SHA})
        return json.dumps({"state": "open", "number": int(path.rsplit("/", 1)[1])})


def issue(number=1):
    return CloudIssue("Atul/Market", number, SHA, "Run the two offline tests.")


def test_ambiguous_post_recovered_without_duplicate(tmp_path):
    gh = GitHub()
    gh.lose_response = True
    path = tmp_path / "runs.db"
    task = issue()
    with pytest.raises(ValueError, match="ambiguous"):
        dispatch(path, task, gh=gh)
    record = dispatch(path, task, gh=gh)
    assert record["state"] == "reserved"
    assert len(gh.comments) == 1
    record = refresh(path, task.request_id, gh=gh)
    assert record["state"] == "submitted"
    assert record["trigger_id"] == 201


def test_terminal_receipt_requires_sender_task_revision_and_link(tmp_path):
    gh = GitHub()
    path = tmp_path / "runs.db"
    task = issue()
    dispatch(path, task, gh=gh)
    line = f"FORGE_RESULT {task.request_id} {SHA} FAILED"
    body = f"{line}\nTests failed\n[View task →]({LINK})"
    for n, (user, content) in enumerate(
        [
            (BOT, body.replace(line, f"Message excerpt:\n```text\n{line}\n```")),
            (BOT, body.replace(line, "> " + line)),
            (BOT, body.replace(line, "    " + line)),
            (BOT, body.replace(line, line + "\nFORGE_RESULT " + "b" * 64 + f" {SHA} DONE")),
            (BOT, body.replace(line, line + "\n> FORGE_RESULT " + "b" * 64 + f" {SHA} DONE")),
            (ACTOR, body),
            (BOT, body.replace(SHA, "b" * 40)),
            (BOT, body.replace("chatgpt.com/", "chatgpt.com.example/")),
            (BOT, body.replace(task.request_id, "0" * 64)),
        ],
        start=202,
    ):
        gh.comments.append({"id": n, "user": user, "body": content})
    assert refresh(path, task.request_id, gh=gh)["state"] == "submitted"
    gh.comments.append({"id": 210, "user": BOT, "body": body})
    result = refresh(path, task.request_id, gh=gh)
    assert result["state"] == "reported_failed"
    assert result["task_url"] == LINK
    assert result["report"] == body
    assert result["cost_usd"] is None
    gh.comments.clear()
    assert refresh(path, task.request_id, gh=gh) == result


def test_parallel_budget_and_duplicate_suppression(tmp_path):
    path = tmp_path / "runs.db"
    gh = GitHub()

    def submit(n):
        try:
            return dispatch(path, issue(n), gh=gh, max_active=2, max_daily=2)["state"]
        except ValueError as exc:
            assert "budget" in str(exc)
            return "held"

    with ThreadPoolExecutor(4) as pool:
        outcomes = list(pool.map(submit, [1, 2, 3, 4]))
    assert outcomes.count("submitted") == len(gh.comments) == 2

    task = issue(5)
    path = tmp_path / "second.db"
    gh.comments.clear()
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda _: dispatch(path, task, gh=gh), range(4)))
    assert len(gh.comments) == 1


def test_revised_briefs_cannot_dispatch_concurrently_for_one_issue(tmp_path):
    path = tmp_path / "runs.db"
    gh = GitHub()
    tasks = [
        issue(),
        CloudIssue("ATUL/Market", 1, SHA, "Revised approved brief."),
    ]

    def submit(task):
        try:
            return dispatch(path, task, gh=gh, max_active=2)
        except ValueError as exc:
            assert "outstanding request" in str(exc)
            return None

    # The real issue lease is enforced by the caller. Within this journal, even
    # changed request IDs must not use two slots for the same issue.
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(submit, tasks))
    records = [record for record in results if record is not None]
    assert len(records) == len(gh.comments) == 1
    record = records[0]
    original = next(task for task in tasks if task.request_id == record["id"])
    revised = next(task for task in tasks if task != original)
    assert dispatch(path, original, gh=gh, max_active=2) == record

    gh.comments.append(
        {
            "id": 205,
            "user": BOT,
            "body": f"FORGE_RESULT {original.request_id} {original.head_sha} DONE\n"
            f"[View task →]({LINK})",
        }
    )
    assert refresh(path, original.request_id, gh=gh)["state"] == "reported_done"
    with pytest.raises(ValueError, match="outstanding request"):
        dispatch(path, revised, gh=gh, max_active=2)

    assert (
        refresh(
            path, original.request_id, gh=gh, confirmed_trigger_id=201, confirmed_task_url=LINK
        )["state"]
        == "confirmed_done"
    )
    assert dispatch(path, revised, gh=gh, max_active=2)["state"] == "submitted"


def test_rolling_budget_remains_after_terminal_and_rejection_releases_capacity(tmp_path):
    from agentic_sdlc.onboard import GhCommandError

    path = tmp_path / "runs.db"
    gh = GitHub()

    def rejected(args, input=None):
        if input:
            raise GhCommandError("permission denied", http_status=403)
        return gh(args)

    first = dispatch(path, issue(1), max_daily=2, gh=rejected)
    assert first["state"] == "rejected"
    assert first["github_http_status"] == 403
    assert dispatch(path, issue(1), gh=gh) == first
    second = issue(2)
    dispatch(path, second, max_daily=2, gh=gh)
    gh.comments.append(
        {
            "id": 205,
            "user": BOT,
            "body": f"FORGE_RESULT {second.request_id} {SHA} DONE\n[View task →]({LINK})",
        }
    )
    assert (
        refresh(path, second.request_id, gh=gh, confirmed_trigger_id=201, confirmed_task_url=LINK)[
            "state"
        ]
        == "confirmed_done"
    )
    with pytest.raises(ValueError, match="budget"):
        dispatch(path, issue(3), max_daily=2, gh=gh)


def test_cli_preview_needs_no_credentials_or_journal(tmp_path, capsys):
    from agentic_sdlc.cli import main

    brief = tmp_path / "brief.txt"
    brief.write_text(issue().brief)
    assert (
        main(
            [
                "codex-cloud-dispatch",
                "--project",
                "Atul/Market",
                "--issue",
                "1",
                "--head-sha",
                SHA,
                "--brief-file",
                str(brief),
            ]
        )
        == 0
    )
    preview = json.loads(capsys.readouterr().out)
    assert preview["dry_run"] and preview["comment"] == issue().body
    assert preview["request_id"] == issue().request_id


def test_worker_echo_cannot_release_capacity_and_wrong_task_can_be_reconciled(tmp_path):
    path = tmp_path / "runs.db"
    gh = GitHub()
    task = issue()
    dispatch(path, task, gh=gh)
    line = f"FORGE_RESULT {task.request_id} {SHA} DONE"
    other_link = LINK.replace("c" * 32, "b" * 32)
    gh.comments.append(
        {"id": 212, "user": BOT, "body": f"{line}\nother job\n[View task →]({other_link})"}
    )
    assert refresh(path, task.request_id, gh=gh)["state"] == "reported_done"
    with pytest.raises(ValueError, match="budget"):
        dispatch(path, issue(2), gh=gh)
    gh.comments.append({"id": 213, "user": BOT, "body": f"{line}\nthis job\n[View task →]({LINK})"})
    verified = refresh(
        path, task.request_id, gh=gh, confirmed_trigger_id=201, confirmed_task_url=LINK
    )
    assert verified["state"] == "confirmed_done"
    assert verified["receipt_url"].endswith("213")
    assert dispatch(path, issue(2), gh=gh)["state"] == "submitted"
    with pytest.raises(ValueError, match="different"):
        refresh(
            path, task.request_id, gh=gh, confirmed_trigger_id=201, confirmed_task_url=other_link
        )


def test_confirmation_requires_independent_pair_and_unique_provider_task(tmp_path):
    path = tmp_path / "runs.db"
    gh = GitHub()
    tasks = [issue(1), issue(2)]
    for i, task in enumerate(tasks):
        dispatch(path, task, gh=gh, max_active=2)
        gh.comments.append(
            {
                "id": 220 + i,
                "user": BOT,
                "body": f"FORGE_RESULT {task.request_id} {SHA} DONE\n[View task →]({LINK})",
            }
        )
    with pytest.raises(ValueError, match="together"):
        refresh(path, tasks[0].request_id, gh=gh, confirmed_task_url=LINK)
    with pytest.raises(ValueError, match="trigger"):
        refresh(path, tasks[0].request_id, gh=gh, confirmed_task_url=LINK, confirmed_trigger_id=123)
    assert (
        refresh(
            path, tasks[0].request_id, gh=gh, confirmed_task_url=LINK, confirmed_trigger_id=201
        )["state"]
        == "confirmed_done"
    )
    with pytest.raises(ValueError, match="already bound"):
        refresh(path, tasks[1].request_id, gh=gh, confirmed_task_url=LINK, confirmed_trigger_id=201)


def test_journal_created_private_even_under_normal_umask(tmp_path):
    path = tmp_path / "runs.db"
    prior_umask = os.umask(0o022)
    try:
        dispatch(path, issue(), gh=GitHub())
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        with sqlite3.connect(path) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE codex_issue_runs SET created=0")
            for suffix in ("-wal", "-shm"):
                sidecar = path.with_name(path.name + suffix)
                assert sidecar.exists()
                assert stat.S_IMODE(sidecar.stat().st_mode) & 0o077 == 0
    finally:
        os.umask(prior_umask)


def test_journal_refuses_existing_public_file(tmp_path):
    path = tmp_path / "runs.db"
    path.touch(mode=0o644)
    path.chmod(0o644)
    gh = GitHub()
    with pytest.raises(ValueError, match="owner-only"):
        dispatch(path, issue(), gh=gh)
    assert not gh.comments


def test_journal_refuses_symlink_and_public_sidecar(tmp_path):
    path = tmp_path / "runs.db"
    other = tmp_path / "other.db"
    other.touch(mode=0o600)
    path.symlink_to(other)
    gh = GitHub()
    with pytest.raises(ValueError, match="regular"):
        dispatch(path, issue(), gh=gh)
    path.unlink()
    dispatch(path, issue(), gh=gh)
    sidecar = path.with_name(path.name + "-wal")
    sidecar.touch(mode=0o644)
    sidecar.chmod(0o644)
    with pytest.raises(ValueError, match="owner-only"):
        refresh(path, issue().request_id, gh=gh)
