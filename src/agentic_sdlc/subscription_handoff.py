"""Prepare the saved-proposal upload on the trusted coordinator, never on a worker."""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .artifact import ArtifactError, verify_manifest
from .leases import DEFAULT_TTL_MINUTES, GhRunner, renew


@dataclass(frozen=True)
class Handoff:
    artifact_name: str
    patch_sha256: str
    files: tuple[Path, Path]


def _positive(value: int) -> None:
    if type(value) is not int or value < 1:
        raise ArtifactError("handoff requires positive integer run, attempt and issue identifiers")


def proposal_run_dir(root: Path, *, run_id: int, issue: int) -> Path:
    """Use a persistent, operator-owned capture directory for this issue and Actions run."""
    _positive(run_id)
    _positive(issue)
    return root / f"run-{run_id}" / f"issue-{issue}"


def reserve_cloud_capture(
    root: Path,
    *,
    run_id: int,
    repository: str,
    issue: int,
    gh: GhRunner,
    resume: bool = False,
    ttl_minutes: int = DEFAULT_TTL_MINUTES,
) -> Path:
    """Reserve storage for a cloud export under the existing publishing lease.

    This is a trusted coordinator preflight, not authorization to submit a task.
    A fresh reservation is exclusive; resume only opens an existing reservation
    and must reconcile the original provider task, never launch a replacement.
    The caller still checks approval, policy, dependencies and account capacity.
    """
    if not isinstance(repository, str) or not re.fullmatch(
        r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository
    ):
        raise ArtifactError("capture requires a repository in owner/name form")
    directory = proposal_run_dir(root, run_id=run_id, issue=issue)
    if root.is_symlink() or not root.is_dir():
        raise ArtifactError("capture requires a trusted existing root")
    for path in (directory.parent, directory):
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise ArtifactError("capture path must be a real directory")
    if resume and not directory.is_dir():
        raise ArtifactError("no reserved cloud capture to resume")
    if not resume and directory.exists():
        raise ArtifactError("cloud capture already reserved; reconcile before resume")
    renew(repository, issue, session=f"run-{run_id}", ttl_minutes=ttl_minutes, gh=gh)
    if not resume:
        directory.parent.mkdir(mode=0o700, exist_ok=True)
        try:
            directory.mkdir(mode=0o700)
        except FileExistsError as error:
            raise ArtifactError(
                "cloud capture already reserved; reconcile before resume"
            ) from error
    # Ensure the reservation is durable before returning it to the coordinator.
    for path in (directory, directory.parent, root):
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return directory


def bind_cloud_task(
    root: Path,
    *,
    run_id: int,
    repository: str,
    issue: int,
    base: str,
    task_id: str,
    gh: GhRunner,
    ttl_minutes: int = DEFAULT_TTL_MINUTES,
) -> Path:
    """Persist the observed provider task ID before exporting its patch.

    The caller must obtain this ID from its authenticated provider session.
    A reservation without a task record is ambiguous after interruption: the
    caller must reconcile the original submission, not launch a replacement.
    This record is private provenance, not proof of execution or authority.
    """
    if (
        not isinstance(repository, str)
        or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
        or not isinstance(base, str)
        or not re.fullmatch(r"[0-9a-f]{40}", base)
        or not isinstance(task_id, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}", task_id)
    ):
        raise ArtifactError("cloud task binding requires exact request and task identity")
    directory = proposal_run_dir(root, run_id=run_id, issue=issue)
    if any(path.is_symlink() or not path.is_dir() for path in (root, directory.parent, directory)):
        raise ArtifactError("no reserved cloud capture to bind")
    record = directory / "cloud-task.json"
    identity = {
        "schemaVersion": 1,
        "provider": "codex",
        "taskId": task_id,
        "repository": repository,
        "requestNumber": issue,
        "baseSha": base,
        "runId": run_id,
    }

    def check_existing() -> bool:
        if record.is_symlink() or (record.exists() and not record.is_file()):
            raise ArtifactError("saved cloud task record is unreadable")
        if not record.exists():
            return False
        try:
            previous = json.loads(record.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ArtifactError("saved cloud task record is unreadable") from error
        if previous != identity:
            raise ArtifactError("reservation belongs to another cloud task")
        return True

    check_existing()
    reserve_cloud_capture(
        root,
        run_id=run_id,
        repository=repository,
        issue=issue,
        gh=gh,
        resume=True,
        ttl_minutes=ttl_minutes,
    )
    if not check_existing():
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory) as stage:
            json.dump(identity, stage, sort_keys=True)
            stage.flush()
            os.fsync(stage.fileno())
            try:
                os.link(stage.name, record)
            except FileExistsError:
                if not check_existing():
                    raise ArtifactError("cloud task binding disappeared") from None
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return record


def recover_cloud_task(
    root: Path,
    *,
    run_id: int,
    repository: str,
    issue: int,
    base: str,
) -> str:
    """Find the original task to reconcile; missing provenance is not permission to submit."""
    directory = proposal_run_dir(root, run_id=run_id, issue=issue)
    if any(path.is_symlink() or not path.is_dir() for path in (root, directory.parent, directory)):
        raise ArtifactError("no reserved cloud capture to recover")
    record = directory / "cloud-task.json"
    if record.is_symlink() or not record.is_file():
        raise ArtifactError("no saved cloud task; reconcile the original submission")
    try:
        saved = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ArtifactError("saved cloud task record is unreadable") from error
    task_id = saved.get("taskId") if isinstance(saved, dict) else None
    if (
        not isinstance(task_id, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,199}", task_id)
        or not isinstance(repository, str)
        or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)
        or not isinstance(base, str)
        or not re.fullmatch(r"[0-9a-f]{40}", base)
        or type(saved.get("schemaVersion")) is not int
        or type(saved.get("runId")) is not int
        or type(saved.get("requestNumber")) is not int
        or saved
        != {
            "schemaVersion": 1,
            "provider": "codex",
            "taskId": task_id,
            "repository": repository,
            "requestNumber": issue,
            "baseSha": base,
            "runId": run_id,
        }
    ):
        raise ArtifactError("saved cloud task does not match the request")
    return task_id


def prepare_cloud_handoff(
    root: Path,
    *,
    run_id: int,
    run_attempt: int,
    repository: str,
    issue: int,
    base: str,
    expected_sha256: str,
    max_patch_bytes: int,
    gh: GhRunner,
    ttl_minutes: int = DEFAULT_TTL_MINUTES,
) -> Handoff:
    """Bridge the saved cloud import to the same-run verifier inputs.

    The caller supplies the original trusted capture digest and policy cap.
    This read-only provenance check cannot establish provider authentication;
    only the existing handoff renews the lease, after validating the files.
    """
    task_id = recover_cloud_task(root, run_id=run_id, repository=repository, issue=issue, base=base)
    proposal = proposal_run_dir(root, run_id=run_id, issue=issue) / "proposal"
    source = proposal / "cloud-source.json"
    if (
        proposal.is_symlink()
        or not proposal.is_dir()
        or source.is_symlink()
        or not source.is_file()
    ):
        raise ArtifactError("saved cloud source record is unavailable")
    try:
        saved = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ArtifactError("saved cloud source record is unreadable") from error
    if (
        not isinstance(saved, dict)
        or type(saved.get("schemaVersion")) is not int
        or type(saved.get("requestNumber")) is not int
        or saved
        != {
            "schemaVersion": 1,
            "provider": "codex",
            "taskId": task_id,
            "repository": repository,
            "requestNumber": issue,
            "baseSha": base,
            "patchSha256": expected_sha256,
        }
    ):
        raise ArtifactError("saved cloud source does not match the original task and digest")
    return prepare_handoff(
        root,
        run_id=run_id,
        run_attempt=run_attempt,
        repository=repository,
        issue=issue,
        base=base,
        expected_sha256=expected_sha256,
        max_patch_bytes=max_patch_bytes,
        gh=gh,
        ttl_minutes=ttl_minutes,
    )


def prepare_handoff(
    root: Path,
    *,
    run_id: int,
    run_attempt: int,
    repository: str,
    issue: int,
    base: str,
    expected_sha256: str,
    max_patch_bytes: int,
    gh: GhRunner,
    ttl_minutes: int = DEFAULT_TTL_MINUTES,
) -> Handoff:
    """Return only verified upload inputs after renewing the existing publishing lease.

    The caller must derive run identity and base from trusted Actions context, reserve
    proposal_run_dir before invoking the worker, configure the existing lease trust,
    and keep root outside all worker-writable locations. The expected digest must
    come from the original trusted capture record, not from re-reading the staged
    manifest. The size limit must come from trusted base policy. The returned
    files remain in that trusted storage until uploaded. This function never claims a new lease,
    starts a worker, uploads an artifact, or grants publication authority.
    """
    _positive(run_attempt)
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise ArtifactError("handoff requires a repository in owner/name form")
    if not re.fullmatch(r"[0-9a-f]{40}", base):
        raise ArtifactError("handoff requires the exact base commit")
    if not isinstance(expected_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise ArtifactError("handoff requires the original capture digest")
    if type(max_patch_bytes) is not int or max_patch_bytes < 1:
        raise ArtifactError("handoff requires a positive policy patch byte limit")
    run_dir = proposal_run_dir(root, run_id=run_id, issue=issue)
    proposal = run_dir / "proposal"
    for directory in (root, run_dir.parent, run_dir, proposal):
        if directory.is_symlink() or not directory.is_dir():
            raise ArtifactError("same-run saved proposal directory is unavailable")
    patch = proposal / "change.patch"
    manifest = proposal / "manifest.json"
    for file in (patch, manifest):
        if file.is_symlink() or not file.is_file():
            raise ArtifactError("saved proposal must contain regular patch and manifest files")
    # Check the actual file before hashing it or touching the publishing lease.
    if not 0 < patch.stat().st_size <= max_patch_bytes:
        raise ArtifactError("saved proposal is empty or exceeds the policy patch byte limit")
    verified = verify_manifest(
        patch,
        manifest,
        expected_repository=repository,
        expected_request_number=issue,
        expected_base_sha=base,
    )
    if not 0 < verified["patchBytes"] <= max_patch_bytes:
        raise ArtifactError("saved proposal is empty or exceeds the policy patch byte limit")
    if verified["patchSha256"] != expected_sha256:
        raise ArtifactError("saved proposal does not match the original capture digest")
    renew(repository, issue, session=f"run-{run_id}", ttl_minutes=ttl_minutes, gh=gh)
    return Handoff(
        artifact_name=f"subscription-proposal-{issue}-{run_id}-{run_attempt}",
        patch_sha256=verified["patchSha256"],
        files=(patch, manifest),
    )
