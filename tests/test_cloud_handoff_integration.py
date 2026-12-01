"""Exercise the real cloud importer and coordinator together, without provider access."""

import hashlib
from unittest.mock import patch

import pytest

from agentic_sdlc.artifact import ArtifactError, verify_manifest
from agentic_sdlc.cloud_proposal import import_cloud_proposal
from agentic_sdlc.subscription_handoff import (
    bind_cloud_task,
    import_cloud_handoff,
    recover_cloud_export_digest,
    reserve_cloud_capture,
)

REPO = "owner/project"
ISSUE = 17
RUN = 123
BASE = "a" * 40
TASK = "task-original"
PATCH = (
    b"diff --git a/fixture.txt b/fixture.txt\n"
    b"new file mode 100644\n"
    b"--- /dev/null\n"
    b"+++ b/fixture.txt\n"
    b"@@ -0,0 +1 @@\n"
    b"+worker result\n"
)
DIGEST = hashlib.sha256(PATCH).hexdigest()


def identity():
    return {"run_id": RUN, "repository": REPO, "issue": ISSUE, "base": BASE}


def setup_capture(root):
    directory = reserve_cloud_capture(
        root, run_id=RUN, repository=REPO, issue=ISSUE, gh=object()
    )
    bind_cloud_task(root, **identity(), task_id=TASK, gh=object())
    return directory


def handoff(root, *, attempt=1, exported=PATCH, digest=DIGEST):
    return import_cloud_handoff(
        root,
        **identity(),
        run_attempt=attempt,
        task_id=TASK,
        patch=exported,
        expected_sha256=digest,
        max_patch_bytes=1024,
        gh=object(),
        importer=import_cloud_proposal,
    )


def test_real_import_and_restart_reuse_same_verified_pair(tmp_path):
    with patch("agentic_sdlc.subscription_handoff.renew") as renew:
        directory = setup_capture(tmp_path)
        first = handoff(tmp_path)
        before = [(file.stat().st_ino, file.read_bytes()) for file in first.files]
        second = handoff(tmp_path, attempt=2, exported=None)
    assert first.files == second.files
    assert first.artifact_name == "subscription-proposal-17-123-1"
    assert second.artifact_name == "subscription-proposal-17-123-2"
    assert [(file.stat().st_ino, file.read_bytes()) for file in second.files] == before
    assert first.files == (
        directory / "proposal" / "change.patch",
        directory / "proposal" / "manifest.json",
    )
    manifest = verify_manifest(
        *second.files,
        expected_base_sha=BASE,
        expected_repository=REPO,
        expected_request_number=ISSUE,
    )
    assert manifest["patchSha256"] == first.patch_sha256 == second.patch_sha256 == DIGEST
    assert all(call.kwargs["session"] == "run-123" for call in renew.call_args_list)


def test_real_import_failure_keeps_original_digest_and_rejects_replacement(tmp_path):
    with patch("agentic_sdlc.subscription_handoff.renew"):
        directory = setup_capture(tmp_path)
        with (
            patch("pathlib.Path.rename", side_effect=OSError("interrupted")),
            pytest.raises(OSError, match="interrupted"),
        ):
            handoff(tmp_path)
        assert not (directory / "proposal").exists()
        assert recover_cloud_export_digest(tmp_path, **identity()) == DIGEST
        replacement = b"replacement"
        with pytest.raises(ArtifactError, match="another cloud export"):
            handoff(tmp_path, exported=replacement, digest=hashlib.sha256(replacement).hexdigest())
        recovered = handoff(tmp_path, attempt=2)
        assert recovered.files[0].read_bytes() == PATCH
        assert recovered.patch_sha256 == DIGEST
        recovered.files[0].write_bytes(replacement)
        with pytest.raises(ArtifactError):
            handoff(tmp_path, attempt=3, exported=None)
