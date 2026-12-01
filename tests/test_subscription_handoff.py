"""The coordinator's upload inputs are bound to the same live publishing run."""

import hashlib
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from agentic_sdlc.artifact import ArtifactError, create_manifest, write_manifest
from agentic_sdlc.leases import Lease, LeaseError
from agentic_sdlc.subscription_handoff import (
    bind_cloud_task,
    prepare_handoff,
    proposal_run_dir,
    reserve_cloud_capture,
)

REPO = "owner/project"
BASE = "a" * 40
RUN = 123
ISSUE = 17
DIGEST = hashlib.sha256(b"saved patch").hexdigest()


@pytest.fixture
def saved(tmp_path):
    directory = proposal_run_dir(tmp_path, run_id=RUN, issue=ISSUE) / "proposal"
    directory.mkdir(parents=True)
    proposed = directory / "change.patch"
    proposed.write_bytes(b"saved patch")
    manifest = create_manifest(proposed, base_sha=BASE, repository=REPO, request_number=ISSUE)
    write_manifest(manifest, directory / "manifest.json")
    return directory, manifest


def prepare(root, **overrides):
    options = {
        "run_id": RUN,
        "run_attempt": 1,
        "repository": REPO,
        "issue": ISSUE,
        "base": BASE,
        "expected_sha256": DIGEST,
        "max_patch_bytes": 1024,
        "gh": object(),
    }
    return prepare_handoff(root, **(options | overrides))


def test_same_run_handoff_and_retry(tmp_path, saved):
    directory, manifest = saved
    lease = Lease(
        ISSUE,
        "forge-actions",
        "run-123",
        "agent/issue-17-123",
        datetime.now(UTC) + timedelta(minutes=10),
    )
    with patch("agentic_sdlc.subscription_handoff.renew", return_value=lease) as renew:
        first = prepare(tmp_path)
        second = prepare(tmp_path, run_attempt=2)
    assert renew.call_count == 2
    assert all(call.kwargs["session"] == "run-123" for call in renew.call_args_list)
    assert first.artifact_name == "subscription-proposal-17-123-1"
    assert second.artifact_name == "subscription-proposal-17-123-2"
    assert first.patch_sha256 == second.patch_sha256 == manifest["patchSha256"]
    assert first.files == (directory / "change.patch", directory / "manifest.json")


@pytest.mark.parametrize(
    "overrides",
    [
        {"run_id": 124},
        {"run_id": 0},
        {"run_attempt": 0},
        {"issue": 18},
        {"repository": "other/project"},
        {"base": "b" * 40},
        {"expected_sha256": "0" * 64},
        {"expected_sha256": "malformed"},
        {"max_patch_bytes": 0},
        {"max_patch_bytes": True},
    ],
)
def test_wrong_identity_never_renews(tmp_path, saved, overrides):
    with (
        patch("agentic_sdlc.subscription_handoff.renew") as renew,
        pytest.raises(ArtifactError),
    ):
        prepare(tmp_path, **overrides)
    renew.assert_not_called()


def test_corrupt_patch_never_renews(tmp_path, saved):
    directory, _ = saved
    (directory / "change.patch").write_bytes(b"changed after capture")
    with (
        patch("agentic_sdlc.subscription_handoff.renew") as renew,
        pytest.raises(ArtifactError),
    ):
        prepare(tmp_path)
    renew.assert_not_called()


def test_symlink_input_never_renews(tmp_path, saved):
    directory, _ = saved
    file = directory / "change.patch"
    other = tmp_path / "other.patch"
    file.rename(other)
    file.symlink_to(other)
    with (
        patch("agentic_sdlc.subscription_handoff.renew") as renew,
        pytest.raises(ArtifactError),
    ):
        prepare(tmp_path)
    renew.assert_not_called()


def test_expired_or_unowned_lease_stops_handoff(tmp_path, saved):
    with (
        patch("agentic_sdlc.subscription_handoff.renew", side_effect=LeaseError("not leased")),
        pytest.raises(LeaseError),
    ):
        prepare(tmp_path)


def test_replaced_pair_cannot_override_capture_digest(tmp_path, saved):
    directory, _ = saved
    proposed = directory / "change.patch"
    proposed.write_bytes(b"different but internally consistent patch")
    replacement = create_manifest(proposed, base_sha=BASE, repository=REPO, request_number=ISSUE)
    write_manifest(replacement, directory / "manifest.json")
    with (
        patch("agentic_sdlc.subscription_handoff.renew") as renew,
        pytest.raises(ArtifactError, match="capture digest"),
    ):
        prepare(tmp_path, run_attempt=2)
    renew.assert_not_called()


def test_oversized_saved_patch_stops_before_hash_or_lease(tmp_path, saved):
    with (
        patch("agentic_sdlc.subscription_handoff.verify_manifest") as verify,
        patch("agentic_sdlc.subscription_handoff.renew") as renew,
        pytest.raises(ArtifactError, match="policy patch byte limit"),
    ):
        prepare(tmp_path, max_patch_bytes=len(b"saved patch") - 1)
    verify.assert_not_called()
    renew.assert_not_called()


def test_patch_at_policy_limit_is_eligible(tmp_path, saved):
    with patch("agentic_sdlc.subscription_handoff.renew") as renew:
        result = prepare(tmp_path, max_patch_bytes=len(b"saved patch"))
    renew.assert_called_once()
    assert result.patch_sha256 == DIGEST


def reserve(root, **overrides):
    options = {"run_id": RUN, "repository": REPO, "issue": ISSUE, "gh": object()}
    return reserve_cloud_capture(root, **(options | overrides))


def test_reserve_cloud_capture_requires_existing_lease(tmp_path):
    with (
        patch("agentic_sdlc.subscription_handoff.renew", side_effect=LeaseError("not leased")),
        pytest.raises(LeaseError),
    ):
        reserve(tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_reserve_cloud_capture_and_resume(tmp_path):
    with patch("agentic_sdlc.subscription_handoff.renew") as renew:
        directory = reserve(tmp_path)
        assert directory == proposal_run_dir(tmp_path, run_id=RUN, issue=ISSUE)
        assert directory.is_dir()
        assert directory.stat().st_mode & 0o077 == 0
        with pytest.raises(ArtifactError, match="already reserved"):
            reserve(tmp_path)
        assert reserve(tmp_path, resume=True) == directory
    assert renew.call_count == 2
    assert all(call.kwargs["session"] == "run-123" for call in renew.call_args_list)


def test_reservation_missing_on_resume_does_not_renew(tmp_path):
    with (
        patch("agentic_sdlc.subscription_handoff.renew") as renew,
        pytest.raises(ArtifactError, match="no reserved"),
    ):
        reserve(tmp_path, resume=True)
    renew.assert_not_called()
    assert list(tmp_path.iterdir()) == []


def test_reservation_refuses_symlinked_run_parent(tmp_path):
    destination = tmp_path / "other"
    destination.mkdir()
    (tmp_path / "run-123").symlink_to(destination, target_is_directory=True)
    with (
        patch("agentic_sdlc.subscription_handoff.renew") as renew,
        pytest.raises(ArtifactError),
    ):
        reserve(tmp_path)
    renew.assert_not_called()
    assert list(destination.iterdir()) == []


def bind(root, **overrides):
    options = {
        "run_id": RUN,
        "repository": REPO,
        "issue": ISSUE,
        "base": BASE,
        "task_id": "task-original",
        "gh": object(),
    }
    return bind_cloud_task(root, **(options | overrides))


def test_bind_original_cloud_task_and_resume(tmp_path):
    with patch("agentic_sdlc.subscription_handoff.renew") as renew:
        directory = reserve(tmp_path)
        record = bind(tmp_path)
        assert record == directory / "cloud-task.json"
        before = (record.stat().st_ino, record.read_bytes())
        assert bind(tmp_path) == record
        assert (record.stat().st_ino, record.read_bytes()) == before
        assert record.stat().st_mode & 0o077 == 0
    assert renew.call_count == 3


@pytest.mark.parametrize(
    "overrides",
    [{"task_id": "task-replacement"}, {"base": "b" * 40}, {"repository": "owner/other"}],
)
def test_bound_task_cannot_be_replaced(tmp_path, overrides):
    with patch("agentic_sdlc.subscription_handoff.renew") as renew:
        reserve(tmp_path)
        record = bind(tmp_path)
        before = record.read_bytes()
        with pytest.raises(ArtifactError, match="another cloud task"):
            bind(tmp_path, **overrides)
        assert record.read_bytes() == before
    assert renew.call_count == 2


def test_cloud_task_binding_requires_reservation_and_lease(tmp_path):
    with (
        patch("agentic_sdlc.subscription_handoff.renew") as renew,
        pytest.raises(ArtifactError, match="no reserved"),
    ):
        bind(tmp_path)
    renew.assert_not_called()
    with patch("agentic_sdlc.subscription_handoff.renew"):
        directory = reserve(tmp_path)
    with (
        patch("agentic_sdlc.subscription_handoff.renew", side_effect=LeaseError("not leased")),
        pytest.raises(LeaseError),
    ):
        bind(tmp_path)
    assert not (directory / "cloud-task.json").exists()


def test_corrupt_cloud_task_record_blocks_recovery(tmp_path):
    with patch("agentic_sdlc.subscription_handoff.renew") as renew:
        directory = reserve(tmp_path)
        record = directory / "cloud-task.json"
        record.write_text("{")
        with pytest.raises(ArtifactError, match="unreadable"):
            bind(tmp_path)
        assert record.read_text() == "{"
    renew.assert_called_once()
