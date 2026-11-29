"""An exported cloud diff can be recovered without starting a second worker."""

import hashlib

import pytest

from agentic_sdlc.artifact import ArtifactError
from agentic_sdlc.cloud_proposal import import_cloud_proposal

PATCH = b"diff --git a/example b/example\n--- a/example\n+++ b/example\n@@ -1 +1 @@\n-a\n+b\n"
DIGEST = hashlib.sha256(PATCH).hexdigest()


def recover(directory, **overrides):
    args = {
        "task_id": "task-original",
        "repository": "owner/project",
        "issue": 42,
        "base": "a" * 40,
        "patch": PATCH,
        "expected_sha256": DIGEST,
        "max_patch_bytes": 1024,
    }
    return import_cloud_proposal(directory, **(args | overrides))


def test_import_and_restart(tmp_path):
    first = recover(tmp_path)
    assert first["patchSha256"] == DIGEST
    assert (tmp_path / "proposal" / "change.patch").read_bytes() == PATCH
    assert recover(tmp_path) == first


def test_restart_after_interrupted_rename_barrier(tmp_path, monkeypatch):
    from agentic_sdlc import cloud_proposal

    sync_directory = cloud_proposal._sync_directory
    proposal = tmp_path / "proposal"

    def interrupt(path):
        if path == tmp_path and proposal.is_dir():
            raise OSError("interrupted final directory sync")
        sync_directory(path)

    with monkeypatch.context() as attempt:
        attempt.setattr(cloud_proposal, "_sync_directory", interrupt)
        with pytest.raises(OSError, match="interrupted final directory sync"):
            recover(tmp_path)

    files = {
        file.name: (file.stat().st_ino, file.read_bytes())
        for file in proposal.iterdir()
    }
    assert set(files) == {"change.patch", "manifest.json", "cloud-source.json"}

    def no_second_staging(*args, **kwargs):
        pytest.fail("recovery must reuse the previously renamed proposal")

    with monkeypatch.context() as retry:
        retry.setattr(cloud_proposal.tempfile, "TemporaryDirectory", no_second_staging)
        assert recover(tmp_path)["patchSha256"] == DIGEST
    assert files == {
        file.name: (file.stat().st_ino, file.read_bytes())
        for file in proposal.iterdir()
    }


@pytest.mark.parametrize(
    "overrides",
    [
        {"task_id": "task-other"},
        {"base": "b" * 40},
        {"repository": "owner/other"},
        {"issue": 43},
        {"patch": b"other", "expected_sha256": hashlib.sha256(b"other").hexdigest()},
    ],
)
def test_existing_result_cannot_be_replaced(tmp_path, overrides):
    first = recover(tmp_path)
    with pytest.raises(ArtifactError):
        recover(tmp_path, **overrides)
    assert recover(tmp_path) == first


@pytest.mark.parametrize(
    "overrides",
    [
        {"patch": b"", "expected_sha256": hashlib.sha256(b"").hexdigest()},
        {"max_patch_bytes": 1},
        {"expected_sha256": "0" * 64},
        {"task_id": "https://chatgpt.com/s/share-link"},
        {"issue": True},
    ],
)
def test_invalid_export_creates_no_proposal(tmp_path, overrides):
    with pytest.raises(ArtifactError):
        recover(tmp_path, **overrides)
    assert not (tmp_path / "proposal").exists()


def test_corrupt_saved_result_is_not_replaced(tmp_path):
    recover(tmp_path)
    patch = tmp_path / "proposal" / "change.patch"
    patch.write_bytes(b"corrupt")
    with pytest.raises(ArtifactError):
        recover(tmp_path)
    assert patch.read_bytes() == b"corrupt"


def test_other_capture_is_not_replaced(tmp_path):
    proposal = tmp_path / "proposal"
    proposal.mkdir()
    (proposal / "change.patch").write_bytes(PATCH)
    with pytest.raises(ArtifactError):
        recover(tmp_path)
    assert not (proposal / "cloud-source.json").exists()


def test_symlink_proposal_is_rejected(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    (tmp_path / "proposal").symlink_to(other, target_is_directory=True)
    with pytest.raises(ArtifactError):
        recover(tmp_path)
    assert not list(other.iterdir())
