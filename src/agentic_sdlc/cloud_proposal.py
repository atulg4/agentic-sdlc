"""Import a separately retrieved cloud patch into the existing proposal contract."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

from .artifact import ArtifactError, create_manifest, verify_manifest, write_manifest


def _sync(path: Path) -> None:
    with path.open("rb") as handle:
        os.fsync(handle.fileno())


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def import_cloud_proposal(
    run_dir: Path,
    *,
    task_id: str,
    repository: str,
    issue: int,
    base: str,
    patch: bytes | None,
    expected_sha256: str,
    max_patch_bytes: int,
) -> dict:
    """Save an untrusted exported patch in the caller's reserved, trusted run directory.

    Pass patch=None to resume only an already saved result, without re-exporting.
    The trusted caller must bind the provider task ID and export to its existing
    issue lease, verify account access, and supply the policy byte limit. This
    helper neither retrieves nor authenticates provider results, acquires leases,
    runs code, attests changes, nor grants publication authority. The source record
    is private provenance, not proof of provider execution. Only the patch and
    manifest are verifier inputs; normal scope, application and test gates remain.
    """
    if (
        not isinstance(task_id, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}", task_id)
        or not isinstance(repository, str)
        or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
        or type(issue) is not int
        or issue < 1
        or not isinstance(base, str)
        or not re.fullmatch(r"[0-9a-f]{40}", base)
    ):
        raise ArtifactError("cloud export requires a task ID and exact request identity")
    if (
        type(max_patch_bytes) is not int
        or max_patch_bytes < 1
        or not isinstance(expected_sha256, str)
        or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256)
        or (
            patch is not None
            and (
                not isinstance(patch, bytes)
                or not 0 < len(patch) <= max_patch_bytes
                or hashlib.sha256(patch).hexdigest() != expected_sha256
            )
        )
    ):
        raise ArtifactError("cloud export is empty, oversized or has an unexpected digest")
    if run_dir.is_symlink() or not run_dir.is_dir():
        raise ArtifactError("cloud import requires a reserved trusted run directory")

    source = {
        "schemaVersion": 1,
        "provider": "codex",
        "taskId": task_id,
        "repository": repository,
        "requestNumber": issue,
        "baseSha": base,
        "patchSha256": expected_sha256,
    }
    proposal = run_dir / "proposal"
    fd = os.open(run_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # The local subscription adapter uses these paths in the same run
        # directory. Do not import over an incomplete or ambiguous local turn.
        for name in ("request.json", "turn", "objects.git"):
            marker = run_dir / name
            if marker.exists() or marker.is_symlink():
                raise ArtifactError("run directory contains local subscription delivery state")
        if proposal.is_symlink():
            raise ArtifactError("cloud proposal must not be a symbolic link")
        if proposal.exists():
            files = [
                proposal / name for name in ("change.patch", "manifest.json", "cloud-source.json")
            ]
            if not proposal.is_dir() or any(f.is_symlink() or not f.is_file() for f in files):
                raise ArtifactError("existing proposal is not a complete cloud import")
            try:
                previous = json.loads(files[2].read_text(encoding="utf-8"))
            except (OSError, ValueError) as error:
                raise ArtifactError("saved cloud source record is unreadable") from error
            # Python considers bool and float equal to some integers. A saved
            # provenance record must retain the exact JSON integer types.
            if (
                not isinstance(previous, dict)
                or type(previous.get("schemaVersion")) is not int
                or type(previous.get("requestNumber")) is not int
                or previous != source
            ):
                raise ArtifactError("existing cloud proposal belongs to another result")
            if not 0 < files[0].stat().st_size <= max_patch_bytes:
                raise ArtifactError("saved cloud proposal is empty or oversized")
            manifest = verify_manifest(
                files[0],
                files[1],
                expected_base_sha=base,
                expected_repository=repository,
                expected_request_number=issue,
            )
            if manifest["patchSha256"] != expected_sha256:
                raise ArtifactError("saved cloud proposal digest does not match the export")
            # A previous attempt may have stopped just after rename.
            _sync_directory(run_dir)
            return manifest

        if patch is None:
            raise ArtifactError("no saved cloud proposal to resume")
        with tempfile.TemporaryDirectory(dir=run_dir) as temporary:
            stage = Path(temporary)
            patch_file = stage / "change.patch"
            patch_file.write_bytes(patch)
            manifest = create_manifest(
                patch_file, base_sha=base, repository=repository, request_number=issue
            )
            write_manifest(manifest, stage / "manifest.json")
            write_manifest(source, stage / "cloud-source.json")
            for file in stage.iterdir():
                _sync(file)
            _sync_directory(stage)
            stage.rename(proposal)
        _sync_directory(run_dir)
        return manifest
    finally:
        os.close(fd)
