"""The coordinator's upload inputs are bound to the same live publishing run."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from agentic_sdlc.artifact import ArtifactError, create_manifest, write_manifest
from agentic_sdlc.leases import Lease, LeaseError
from agentic_sdlc.subscription_handoff import (
    bind_cloud_export_digest,
    bind_cloud_task,
    capture_cloud_actions_handoff,
    import_cloud_handoff,
    prepare_cloud_handoff,
    prepare_handoff,
    proposal_run_dir,
    recover_cloud_export_digest,
    recover_cloud_task,
    reserve_cloud_capture,
    resume_cloud_actions_handoff,
    write_cloud_actions_outputs,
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


@pytest.mark.parametrize(
    "overrides",
    [
        {"schemaVersion": True},
        {"schemaVersion": 1.0},
        {"requestNumber": float(ISSUE)},
        {"runId": float(RUN)},
    ],
)
def test_cloud_task_rebind_rejects_noninteger_saved_identity(tmp_path, overrides):
    with patch("agentic_sdlc.subscription_handoff.renew") as renew:
        reserve(tmp_path)
        record = bind(tmp_path)
        saved = json.loads(record.read_text())
        record.write_text(json.dumps(saved | overrides))
        before = record.read_bytes()
        with pytest.raises(ArtifactError, match="another cloud task"):
            bind(tmp_path)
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


def recover(root, **overrides):
    options = {"run_id": RUN, "repository": REPO, "issue": ISSUE, "base": BASE}
    return recover_cloud_task(root, **(options | overrides))


def test_recovery_requires_original_task_record(tmp_path):
    with patch("agentic_sdlc.subscription_handoff.renew") as renew:
        reserve(tmp_path)
        with pytest.raises(ArtifactError, match="reconcile the original"):
            recover(tmp_path)
        bind(tmp_path)
        assert recover(tmp_path) == "task-original"
        with pytest.raises(ArtifactError, match="does not match"):
            recover(tmp_path, base="b" * 40)
    assert renew.call_count == 2


@pytest.fixture
def cloud_saved(tmp_path):
    with patch("agentic_sdlc.subscription_handoff.renew"):
        run_dir = reserve(tmp_path)
        bind(tmp_path)
        bind_export(tmp_path)
    directory = run_dir / "proposal"
    directory.mkdir()
    proposed = directory / "change.patch"
    proposed.write_bytes(b"saved patch")
    manifest = create_manifest(proposed, base_sha=BASE, repository=REPO, request_number=ISSUE)
    write_manifest(manifest, directory / "manifest.json")
    source = {
        "schemaVersion": 1,
        "provider": "codex",
        "taskId": "task-original",
        "repository": REPO,
        "requestNumber": ISSUE,
        "baseSha": BASE,
        "patchSha256": DIGEST,
    }
    write_manifest(source, directory / "cloud-source.json")
    return directory, source


def cloud_prepare(root, **overrides):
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
    return prepare_cloud_handoff(root, **(options | overrides))


def test_cloud_handoff_reuses_original_task_on_retry(tmp_path, cloud_saved):
    directory, _ = cloud_saved
    with patch("agentic_sdlc.subscription_handoff.renew") as renew:
        result = cloud_prepare(tmp_path, run_attempt=2)
    renew.assert_called_once()
    assert result.artifact_name == "subscription-proposal-17-123-2"
    assert result.patch_sha256 == DIGEST
    assert result.files == (directory / "change.patch", directory / "manifest.json")


@pytest.mark.parametrize(
    "replacement",
    [{"taskId": "other-task"}, {"patchSha256": "b" * 64}, {"requestNumber": ISSUE + 1}],
)
def test_cloud_handoff_rejects_wrong_provenance(tmp_path, cloud_saved, replacement):
    directory, source = cloud_saved
    write_manifest(source | replacement, directory / "cloud-source.json")
    with (
        patch("agentic_sdlc.subscription_handoff.renew") as renew,
        pytest.raises(ArtifactError, match="original task and digest"),
    ):
        cloud_prepare(tmp_path)
    renew.assert_not_called()


def test_cloud_handoff_refuses_missing_source(tmp_path, cloud_saved):
    directory, _ = cloud_saved
    (directory / "cloud-source.json").unlink()
    with (
        patch("agentic_sdlc.subscription_handoff.renew") as renew,
        pytest.raises(ArtifactError, match="source record is unavailable"),
    ):
        cloud_prepare(tmp_path)
    renew.assert_not_called()


def test_recovery_rejects_malformed_record(tmp_path):
    with patch("agentic_sdlc.subscription_handoff.renew") as renew:
        reserve(tmp_path)
        record = bind(tmp_path)
        record.write_text(json.dumps({"taskId": "task-original"}))
        with pytest.raises(ArtifactError, match="does not match"):
            recover(tmp_path)
    assert renew.call_count == 2


def bind_export(root, **overrides):
    options = {
        "run_id": RUN,
        "repository": REPO,
        "issue": ISSUE,
        "base": BASE,
        "task_id": "task-original",
        "expected_sha256": DIGEST,
        "gh": object(),
    }
    return bind_cloud_export_digest(root, **(options | overrides))


def recover_export(root):
    return recover_cloud_export_digest(root, run_id=RUN, repository=REPO, issue=ISSUE, base=BASE)


def test_capture_digest_is_durable_and_immutable(tmp_path):
    with patch("agentic_sdlc.subscription_handoff.renew") as renew:
        run_dir = reserve(tmp_path)
        bind(tmp_path)
        record = bind_export(tmp_path)
        before = (record.stat().st_ino, record.read_bytes())
        assert record == run_dir / "cloud-export.json"
        assert recover_export(tmp_path) == DIGEST
        assert bind_export(tmp_path) == record
        with pytest.raises(ArtifactError, match="another cloud export"):
            bind_export(tmp_path, expected_sha256="b" * 64)
        assert (record.stat().st_ino, record.read_bytes()) == before
    assert renew.call_count == 4


def test_export_binding_rejects_wrong_task_and_denied_lease(tmp_path):
    with patch("agentic_sdlc.subscription_handoff.renew"):
        run_dir = reserve(tmp_path)
        bind(tmp_path)
    with patch("agentic_sdlc.subscription_handoff.renew") as renew:
        with pytest.raises(ArtifactError, match="original cloud task"):
            bind_export(tmp_path, task_id="task-other")
        renew.assert_not_called()
    with (
        patch("agentic_sdlc.subscription_handoff.renew", side_effect=LeaseError("not leased")),
        pytest.raises(LeaseError),
    ):
        bind_export(tmp_path)
    assert not (run_dir / "cloud-export.json").exists()


def test_missing_original_digest_does_not_trust_existing_proposal(tmp_path, cloud_saved):
    directory, _ = cloud_saved
    (directory.parent / "cloud-export.json").unlink()
    with patch("agentic_sdlc.subscription_handoff.renew") as renew:
        with pytest.raises(ArtifactError, match="saved cloud export"):
            cloud_prepare(tmp_path)
        with pytest.raises(ArtifactError, match="before import"):
            bind_export(tmp_path)
        renew.assert_not_called()


def test_cloud_handoff_refuses_replaced_digest_and_proposal(tmp_path, cloud_saved):
    directory, source = cloud_saved
    proposed = directory / "change.patch"
    proposed.write_bytes(b"replacement patch")
    replacement = create_manifest(proposed, base_sha=BASE, repository=REPO, request_number=ISSUE)
    write_manifest(replacement, directory / "manifest.json")
    digest = replacement["patchSha256"]
    write_manifest(source | {"patchSha256": digest}, directory / "cloud-source.json")
    with (
        patch("agentic_sdlc.subscription_handoff.renew") as renew,
        pytest.raises(ArtifactError, match="original cloud export"),
    ):
        cloud_prepare(tmp_path, expected_sha256=digest)
    renew.assert_not_called()


def test_corrupt_export_record_blocks_recovery(tmp_path, cloud_saved):
    directory, _ = cloud_saved
    record = directory.parent / "cloud-export.json"
    record.write_text("{")
    with (
        patch("agentic_sdlc.subscription_handoff.renew") as renew,
        pytest.raises(ArtifactError, match="saved cloud export"),
    ):
        cloud_prepare(tmp_path)
    renew.assert_not_called()


def import_handoff(root, importer, **overrides):
    options = {
        "run_id": RUN,
        "run_attempt": 1,
        "repository": REPO,
        "issue": ISSUE,
        "base": BASE,
        "task_id": "task-original",
        "patch": b"saved patch",
        "expected_sha256": DIGEST,
        "max_patch_bytes": 1024,
        "gh": object(),
        "importer": importer,
    }
    return import_cloud_handoff(root, **(options | overrides))


def test_import_handoff_preserves_digest_before_import_and_reuses_saved_proposal(tmp_path):
    calls = []

    def importer(run_dir, **kwargs):
        assert recover_export(tmp_path) == DIGEST
        assert kwargs["task_id"] == "task-original"
        assert kwargs["expected_sha256"] == DIGEST
        calls.append(kwargs["patch"])
        proposal = run_dir / "proposal"
        if kwargs["patch"] is not None:
            proposal.mkdir()
            proposed = proposal / "change.patch"
            proposed.write_bytes(kwargs["patch"])
            manifest = create_manifest(
                proposed, base_sha=BASE, repository=REPO, request_number=ISSUE
            )
            write_manifest(manifest, proposal / "manifest.json")
            write_manifest(
                {
                    "schemaVersion": 1,
                    "provider": "codex",
                    "taskId": "task-original",
                    "repository": REPO,
                    "requestNumber": ISSUE,
                    "baseSha": BASE,
                    "patchSha256": DIGEST,
                },
                proposal / "cloud-source.json",
            )
        return {}

    with patch("agentic_sdlc.subscription_handoff.renew") as renew:
        reserve(tmp_path)
        bind(tmp_path)
        first = import_handoff(tmp_path, importer)
        second = import_handoff(tmp_path, importer, patch=None, run_attempt=2)
    assert calls == [b"saved patch", None]
    assert first.files == second.files
    assert first.patch_sha256 == second.patch_sha256 == DIGEST
    assert second.artifact_name == "subscription-proposal-17-123-2"
    assert all(call.kwargs["session"] == "run-123" for call in renew.call_args_list)


@pytest.mark.parametrize(
    "overrides",
    [
        {"task_id": "other-task"},
        {"patch": b"wrong bytes"},
        {"max_patch_bytes": 2},
        {"run_attempt": 0},
        {"patch": None},
    ],
)
def test_import_handoff_rejects_invalid_or_missing_capture_before_import(tmp_path, overrides):
    with patch("agentic_sdlc.subscription_handoff.renew") as renew:
        directory = reserve(tmp_path)
        bind(tmp_path)
        with (
            patch("agentic_sdlc.subscription_handoff.prepare_cloud_handoff") as prepare,
            pytest.raises(ArtifactError),
        ):
            import_handoff(tmp_path, prepare, **overrides)
        prepare.assert_not_called()
    assert renew.call_count == 2
    assert not (directory / "cloud-export.json").exists()


def test_import_interruption_preserves_original_digest(tmp_path):
    def interrupted(*args, **kwargs):
        raise OSError("interrupted import")

    with patch("agentic_sdlc.subscription_handoff.renew") as renew:
        directory = reserve(tmp_path)
        bind(tmp_path)
        with pytest.raises(OSError, match="interrupted"):
            import_handoff(tmp_path, interrupted)
        assert recover_export(tmp_path) == DIGEST
        replacement = b"replacement"
        with pytest.raises(ArtifactError, match="another cloud export"):
            import_handoff(
                tmp_path,
                interrupted,
                patch=replacement,
                expected_sha256=hashlib.sha256(replacement).hexdigest(),
            )
    assert renew.call_count == 3
    assert not (directory / "proposal").exists()


def test_import_handoff_lease_refusal_never_invokes_importer(tmp_path):
    with patch("agentic_sdlc.subscription_handoff.renew"):
        reserve(tmp_path)
        bind(tmp_path)
    with (
        patch("agentic_sdlc.subscription_handoff.renew", side_effect=LeaseError("not leased")),
        patch("agentic_sdlc.subscription_handoff.prepare_cloud_handoff") as importer,
        pytest.raises(LeaseError),
    ):
        import_handoff(tmp_path, importer)
    importer.assert_not_called()


def actions_context(root, **overrides):
    output = root / "github-output.txt"
    output.touch()
    return {
        "GITHUB_ACTIONS": "true",
        "GITHUB_RUN_ID": str(RUN),
        "GITHUB_RUN_ATTEMPT": "2",
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_OUTPUT": str(output),
    } | overrides


def actions_handoff(root, context):
    return write_cloud_actions_outputs(
        root,
        issue=ISSUE,
        base=BASE,
        max_patch_bytes=1024,
        gh=object(),
        environ=context,
    )


def test_actions_outputs_match_receiver_and_exclude_private_records(tmp_path, cloud_saved):
    directory, _ = cloud_saved
    context = actions_context(tmp_path)
    output = tmp_path / "github-output.txt"
    output.write_text("prior=value\n")
    with patch("agentic_sdlc.subscription_handoff.renew") as renew:
        handoff = actions_handoff(tmp_path, context)
    renew.assert_called_once()
    assert renew.call_args.kwargs["session"] == "run-123"
    assert handoff.files == (directory / "change.patch", directory / "manifest.json")
    assert output.read_text().splitlines() == [
        "prior=value",
        "artifact_name=subscription-proposal-17-123-2",
        f"proposal_sha256={DIGEST}",
        f"patch_path={directory / 'change.patch'}",
        f"manifest_path={directory / 'manifest.json'}",
    ]


@pytest.mark.parametrize(
    "overrides",
    [
        {"GITHUB_ACTIONS": "false"},
        {"GITHUB_RUN_ID": "124"},
        {"GITHUB_RUN_ID": "0123"},
        {"GITHUB_RUN_ATTEMPT": "0"},
        {"GITHUB_RUN_ATTEMPT": "1\ninjected=value"},
        {"GITHUB_REPOSITORY": "owner/other"},
        {"GITHUB_OUTPUT": "relative"},
    ],
)
def test_actions_context_mismatch_does_not_emit_outputs(tmp_path, cloud_saved, overrides):
    context = actions_context(tmp_path, **overrides)
    with (
        patch("agentic_sdlc.subscription_handoff.renew") as renew,
        pytest.raises(ArtifactError),
    ):
        actions_handoff(tmp_path, context)
    renew.assert_not_called()
    assert (tmp_path / "github-output.txt").read_text() == ""


def test_actions_output_cannot_overwrite_saved_proposal(tmp_path, cloud_saved):
    directory, _ = cloud_saved
    proposed = directory / "change.patch"
    before = proposed.read_bytes()
    context = actions_context(tmp_path, GITHUB_OUTPUT=str(proposed))
    with (
        patch("agentic_sdlc.subscription_handoff.renew") as renew,
        pytest.raises(ArtifactError, match="separate runner output"),
    ):
        actions_handoff(tmp_path, context)
    renew.assert_not_called()
    assert proposed.read_bytes() == before


def test_actions_refuses_glob_capture_path(tmp_path):
    root = tmp_path / "glob[1]"
    root.mkdir()
    context = actions_context(tmp_path)
    with (
        patch("agentic_sdlc.subscription_handoff.renew") as renew,
        pytest.raises(ArtifactError, match="literal absolute"),
    ):
        actions_handoff(root, context)
    renew.assert_not_called()


def test_actions_lease_refusal_emits_no_outputs(tmp_path, cloud_saved):
    context = actions_context(tmp_path)
    with (
        patch("agentic_sdlc.subscription_handoff.renew", side_effect=LeaseError("not leased")),
        pytest.raises(LeaseError),
    ):
        actions_handoff(tmp_path, context)
    assert (tmp_path / "github-output.txt").read_text() == ""


def test_actions_recovers_digest_instead_of_trusting_replaced_manifest(tmp_path, cloud_saved):
    directory, _ = cloud_saved
    proposed = directory / "change.patch"
    proposed.write_bytes(b"replacement")
    replacement = create_manifest(proposed, base_sha=BASE, repository=REPO, request_number=ISSUE)
    write_manifest(replacement, directory / "manifest.json")
    context = actions_context(tmp_path)
    with (
        patch("agentic_sdlc.subscription_handoff.renew") as renew,
        pytest.raises(ArtifactError, match="original capture digest"),
    ):
        actions_handoff(tmp_path, context)
    renew.assert_not_called()
    assert (tmp_path / "github-output.txt").read_text() == ""


def test_interrupted_import_recovers_saved_bytes_without_provider_export(tmp_path):
    def interrupted(*args, **kwargs):
        raise OSError("interrupted")

    with patch("agentic_sdlc.subscription_handoff.renew"):
        directory = reserve(tmp_path)
        bind(tmp_path)
        with pytest.raises(OSError, match="interrupted"):
            import_handoff(tmp_path, interrupted)
        capture = directory / "cloud-export.patch"
        assert capture.read_bytes() == b"saved patch"
        assert capture.stat().st_mode & 0o077 == 0
        before = capture.stat().st_ino
        with (
            patch("agentic_sdlc.subscription_handoff.prepare_cloud_handoff") as prepare,
            patch("agentic_sdlc.subscription_handoff._save_captured_patch") as save,
        ):
            calls = []

            def importer(run_dir, **kwargs):
                calls.append((run_dir, kwargs["patch"], kwargs["expected_sha256"]))

            result = import_handoff(tmp_path, importer, patch=None, run_attempt=2)
            assert result == prepare.return_value
            save.assert_not_called()
        assert calls == [(directory, b"saved patch", DIGEST)]
        assert capture.stat().st_ino == before


@pytest.mark.parametrize("corruption", ["replace", "symlink", "oversize", "missing"])
def test_interrupted_import_refuses_corrupt_saved_bytes(tmp_path, corruption):
    def interrupted(*args, **kwargs):
        raise OSError("interrupted")

    with patch("agentic_sdlc.subscription_handoff.renew") as renew:
        directory = reserve(tmp_path)
        bind(tmp_path)
        with pytest.raises(OSError):
            import_handoff(tmp_path, interrupted)
        capture = directory / "cloud-export.patch"
        if corruption == "symlink":
            capture.unlink()
            target = tmp_path / "target"
            target.write_bytes(b"saved patch")
            capture.symlink_to(target)
        elif corruption == "missing":
            capture.unlink()
        else:
            capture.write_bytes(b"x" * (1025 if corruption == "oversize" else 1))
        renew.reset_mock()
        with (
            patch("agentic_sdlc.subscription_handoff.prepare_cloud_handoff") as importer,
            pytest.raises(ArtifactError, match="saved cloud patch"),
        ):
            import_handoff(tmp_path, importer, patch=None)
        importer.assert_not_called()
        renew.assert_not_called()


def test_actions_resume_recovers_original_capture_and_emits_current_attempt(tmp_path):
    def interrupted(*args, **kwargs):
        raise OSError("interrupted")

    with patch("agentic_sdlc.subscription_handoff.renew"):
        directory = reserve(tmp_path)
        bind(tmp_path)
        context = actions_context(tmp_path)
        with pytest.raises(OSError, match="interrupted"):
            capture_cloud_actions_handoff(
                tmp_path,
                issue=ISSUE,
                base=BASE,
                task_id="task-original",
                patch=b"saved patch",
                expected_sha256=DIGEST,
                max_patch_bytes=1024,
                gh=object(),
                environ=context,
                importer=interrupted,
            )
        assert (tmp_path / "github-output.txt").read_text() == ""

    calls = []

    def importer(run_dir, **kwargs):
        calls.append((run_dir, kwargs["task_id"], kwargs["patch"], kwargs["expected_sha256"]))
        proposal = run_dir / "proposal"
        if not proposal.exists():
            proposal.mkdir()
            proposed = proposal / "change.patch"
            proposed.write_bytes(kwargs["patch"])
            manifest = create_manifest(
                proposed, base_sha=BASE, repository=REPO, request_number=ISSUE
            )
            write_manifest(manifest, proposal / "manifest.json")
            write_manifest(
                {
                    "schemaVersion": 1,
                    "provider": "codex",
                    "taskId": "task-original",
                    "repository": REPO,
                    "requestNumber": ISSUE,
                    "baseSha": BASE,
                    "patchSha256": DIGEST,
                },
                proposal / "cloud-source.json",
            )
        return {}

    context = actions_context(tmp_path)
    with patch("agentic_sdlc.subscription_handoff.renew") as renew:
        result = resume_cloud_actions_handoff(
            tmp_path,
            issue=ISSUE,
            base=BASE,
            max_patch_bytes=1024,
            gh=object(),
            environ=context,
            importer=importer,
        )
        context = actions_context(tmp_path, GITHUB_RUN_ATTEMPT="3")
        again = resume_cloud_actions_handoff(
            tmp_path,
            issue=ISSUE,
            base=BASE,
            max_patch_bytes=1024,
            gh=object(),
            environ=context,
            importer=importer,
        )
    assert calls == [
        (directory, "task-original", b"saved patch", DIGEST),
        (directory, "task-original", None, DIGEST),
    ]
    assert all(call.kwargs["session"] == "run-123" for call in renew.call_args_list)
    assert result.files == again.files
    assert result.artifact_name == "subscription-proposal-17-123-2"
    assert again.artifact_name == "subscription-proposal-17-123-3"
    assert (tmp_path / "github-output.txt").read_text().splitlines()[-4:] == [
        "artifact_name=subscription-proposal-17-123-3",
        f"proposal_sha256={DIGEST}",
        f"patch_path={again.files[0]}",
        f"manifest_path={again.files[1]}",
    ]


@pytest.mark.parametrize("failure", ["context", "missing-export", "denied-lease"])
def test_actions_resume_fails_without_import_or_output(tmp_path, cloud_saved, failure):
    directory, _ = cloud_saved
    context = actions_context(tmp_path)
    if failure == "context":
        context["GITHUB_OUTPUT"] = str(directory / "change.patch")
    elif failure == "missing-export":
        (directory.parent / "cloud-export.json").unlink()
    with (
        patch("agentic_sdlc.subscription_handoff.renew", side_effect=LeaseError("not leased")),
        patch("agentic_sdlc.subscription_handoff.prepare_cloud_handoff") as importer,
        pytest.raises(LeaseError if failure == "denied-lease" else ArtifactError),
    ):
        resume_cloud_actions_handoff(
            tmp_path,
            issue=ISSUE,
            base=BASE,
            max_patch_bytes=1024,
            gh=object(),
            environ=context,
            importer=importer,
        )
    importer.assert_not_called()
    assert (tmp_path / "github-output.txt").read_text() == ""
    assert (directory / "change.patch").read_bytes() == b"saved patch"


def test_actions_capture_emits_verified_inputs(tmp_path, cloud_saved):
    directory, _ = cloud_saved
    context = actions_context(tmp_path)
    with (
        patch("agentic_sdlc.subscription_handoff.renew") as renew,
        patch("agentic_sdlc.subscription_handoff.CloudProposalImporter") as importer,
    ):
        result = capture_cloud_actions_handoff(
            tmp_path,
            issue=ISSUE,
            base=BASE,
            task_id="task-original",
            patch=b"saved patch",
            expected_sha256=DIGEST,
            max_patch_bytes=1024,
            gh=object(),
            environ=context,
            importer=importer,
        )
    importer.assert_called_once_with(
        directory.parent,
        task_id="task-original",
        repository=REPO,
        issue=ISSUE,
        base=BASE,
        patch=b"saved patch",
        expected_sha256=DIGEST,
        max_patch_bytes=1024,
    )
    assert all(call.kwargs["session"] == "run-123" for call in renew.call_args_list)
    assert result.artifact_name == "subscription-proposal-17-123-2"
    assert result.files == (directory / "change.patch", directory / "manifest.json")
    assert (tmp_path / "github-output.txt").read_text().splitlines()[-4:] == [
        "artifact_name=subscription-proposal-17-123-2",
        f"proposal_sha256={DIGEST}",
        f"patch_path={result.files[0]}",
        f"manifest_path={result.files[1]}",
    ]


@pytest.mark.parametrize("failure", ["context", "task", "bytes", "lease"])
def test_actions_capture_refuses_untrusted_input(tmp_path, failure):
    with patch("agentic_sdlc.subscription_handoff.renew"):
        directory = reserve(tmp_path)
        bind(tmp_path)
    context = actions_context(tmp_path)
    if failure == "context":
        context["GITHUB_OUTPUT"] = "relative"
    with (
        patch("agentic_sdlc.subscription_handoff.renew", side_effect=LeaseError("not leased")),
        patch("agentic_sdlc.subscription_handoff.CloudProposalImporter") as importer,
        pytest.raises(LeaseError if failure == "lease" else ArtifactError),
    ):
        capture_cloud_actions_handoff(
            tmp_path,
            issue=ISSUE,
            base=BASE,
            task_id="task-other" if failure == "task" else "task-original",
            patch=b"replacement" if failure == "bytes" else b"saved patch",
            expected_sha256=DIGEST,
            max_patch_bytes=1024,
            gh=object(),
            environ=context,
            importer=importer,
        )
    importer.assert_not_called()
    assert not (directory / "cloud-export.patch").exists()
    assert (tmp_path / "github-output.txt").read_text() == ""


@pytest.mark.parametrize("alias", ["other-run", "other-issue", "hardlink"])
def test_actions_output_cannot_corrupt_another_capture(tmp_path, cloud_saved, alias):
    directory, _ = cloud_saved
    if alias == "hardlink":
        protected = directory / "change.patch"
        output = tmp_path / "alias-output"
        output.hardlink_to(protected)
    else:
        other = proposal_run_dir(
            tmp_path,
            run_id=RUN + (alias == "other-run"),
            issue=ISSUE + (alias == "other-issue"),
        )
        protected = other / "cloud-task.json"
        protected.parent.mkdir(parents=True)
        protected.write_bytes(b"private original record")
        output = protected
    before = protected.read_bytes()
    context = actions_context(tmp_path, GITHUB_OUTPUT=str(output))
    with (
        patch("agentic_sdlc.subscription_handoff.renew") as renew,
        pytest.raises(ArtifactError, match="separate runner output"),
    ):
        actions_handoff(tmp_path, context)
    renew.assert_not_called()
    assert protected.read_bytes() == before


@pytest.mark.parametrize(
    "corruption", ["patch", "missing-manifest", "source", "oversize", "symlink"]
)
def test_resume_rejects_invalid_existing_proposal_before_renewal(
    tmp_path, cloud_saved, corruption
):
    directory, source = cloud_saved
    if corruption == "patch":
        (directory / "change.patch").write_bytes(b"corrupt")
    elif corruption == "missing-manifest":
        (directory / "manifest.json").unlink()
    elif corruption == "source":
        write_manifest(source | {"taskId": "other-task"}, directory / "cloud-source.json")
    elif corruption == "oversize":
        (directory / "change.patch").write_bytes(b"x" * 1025)
    else:
        target = directory.with_name("original-proposal")
        directory.rename(target)
        directory.symlink_to(target, target_is_directory=True)
    before = {file.name: file.read_bytes() for file in directory.iterdir()}
    with (
        patch("agentic_sdlc.subscription_handoff.renew") as renew,
        patch("agentic_sdlc.subscription_handoff.CloudProposalImporter") as importer,
        pytest.raises(ArtifactError),
    ):
        import_handoff(tmp_path, importer, patch=None)
    renew.assert_not_called()
    importer.assert_not_called()
    assert {file.name: file.read_bytes() for file in directory.iterdir()} == before
