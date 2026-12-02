"""Prepare the saved-proposal upload on the trusted coordinator, never on a worker."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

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
        if (
            not isinstance(previous, dict)
            or type(previous.get("schemaVersion")) is not int
            or type(previous.get("requestNumber")) is not int
            or type(previous.get("runId")) is not int
            or previous != identity
        ):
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


def _export_identity(
    *, task_id: str, repository: str, issue: int, base: str, run_id: int, digest: str
) -> dict:
    return {
        "schemaVersion": 1,
        "provider": "codex",
        "taskId": task_id,
        "repository": repository,
        "requestNumber": issue,
        "baseSha": base,
        "runId": run_id,
        "patchSha256": digest,
    }


def recover_cloud_export_digest(
    root: Path,
    *,
    run_id: int,
    repository: str,
    issue: int,
    base: str,
) -> str:
    """Recover the trusted capture digest independently of the imported proposal."""
    task_id = recover_cloud_task(root, run_id=run_id, repository=repository, issue=issue, base=base)
    record = proposal_run_dir(root, run_id=run_id, issue=issue) / "cloud-export.json"
    if record.is_symlink() or not record.is_file():
        raise ArtifactError("no saved cloud export digest")
    try:
        saved = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ArtifactError("saved cloud export record is unreadable") from error
    digest = saved.get("patchSha256") if isinstance(saved, dict) else None
    if (
        not isinstance(digest, str)
        or not re.fullmatch(r"[0-9a-f]{64}", digest)
        or type(saved.get("schemaVersion")) is not int
        or type(saved.get("requestNumber")) is not int
        or type(saved.get("runId")) is not int
        or saved
        != _export_identity(
            task_id=task_id,
            repository=repository,
            issue=issue,
            base=base,
            run_id=run_id,
            digest=digest,
        )
    ):
        raise ArtifactError("saved cloud export does not match the original task")
    return digest


def bind_cloud_export_digest(
    root: Path,
    *,
    run_id: int,
    repository: str,
    issue: int,
    base: str,
    task_id: str,
    expected_sha256: str,
    gh: GhRunner,
    ttl_minutes: int = DEFAULT_TTL_MINUTES,
) -> Path:
    """Persist a trusted provider export digest before importing the patch.

    The caller obtains this digest from the authenticated original task's
    export, never from a proposal or worker receipt. This record is not an
    attestation or provider observation. Resume may only reuse the same digest.
    """
    original = recover_cloud_task(
        root, run_id=run_id, repository=repository, issue=issue, base=base
    )
    if task_id != original:
        raise ArtifactError("export must belong to the original cloud task")
    if not isinstance(expected_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise ArtifactError("export requires the original capture digest")
    directory = proposal_run_dir(root, run_id=run_id, issue=issue)
    record = directory / "cloud-export.json"
    identity = _export_identity(
        task_id=original,
        repository=repository,
        issue=issue,
        base=base,
        run_id=run_id,
        digest=expected_sha256,
    )

    def check_existing() -> bool:
        if record.exists() or record.is_symlink():
            prior = recover_cloud_export_digest(
                root, run_id=run_id, repository=repository, issue=issue, base=base
            )
            if prior != expected_sha256:
                raise ArtifactError("reservation belongs to another cloud export")
            return True
        proposal = directory / "proposal"
        if proposal.exists() or proposal.is_symlink():
            raise ArtifactError("cloud export digest must be recorded before import")
        return False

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
                    raise ArtifactError("cloud export binding disappeared") from None
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    return record


def _read_captured_patch(path: Path, *, digest: str, limit: int) -> bytes | None:
    """Read only the original bounded export from trusted coordinator storage."""
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ArtifactError("saved cloud patch is not a regular file")
    if not path.exists():
        return None
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        data = stream.read(limit + 1)
    if not 0 < len(data) <= limit or hashlib.sha256(data).hexdigest() != digest:
        raise ArtifactError("saved cloud patch does not match the original export")
    return data


def _save_captured_patch(path: Path, data: bytes, *, digest: str, limit: int) -> None:
    """Expose the original bytes atomically, without replacing a prior capture."""
    if _read_captured_patch(path, digest=digest, limit=limit) is None:
        with tempfile.NamedTemporaryFile(dir=path.parent) as stage:
            stage.write(data)
            stage.flush()
            os.fsync(stage.fileno())
            try:
                os.link(stage.name, path)
            except FileExistsError:
                if _read_captured_patch(path, digest=digest, limit=limit) is None:
                    raise ArtifactError("saved cloud patch disappeared") from None
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class CloudProposalImporter(Protocol):
    """Existing cloud proposal importer contract (separate PR #216)."""

    def __call__(
        self,
        run_dir: Path,
        *,
        task_id: str,
        repository: str,
        issue: int,
        base: str,
        patch: bytes | None,
        expected_sha256: str,
        max_patch_bytes: int,
    ) -> dict: ...


def import_cloud_handoff(
    root: Path,
    *,
    run_id: int,
    run_attempt: int,
    repository: str,
    issue: int,
    base: str,
    task_id: str,
    patch: bytes | None,
    expected_sha256: str,
    max_patch_bytes: int,
    gh: GhRunner,
    importer: CloudProposalImporter,
    ttl_minutes: int = DEFAULT_TTL_MINUTES,
) -> Handoff:
    """Coordinate an original authenticated export through the existing importer.

    The trusted caller obtains the task ID, bytes and digest from its provider
    session, and supplies the existing cloud_proposal.import_cloud_proposal
    adapter. Before import, the original bytes are durably captured under the
    same lease. On restart, patch=None reuses a saved proposal or the saved
    export; a missing capture still requires reconciliation of the original task.
    No submission, authentication, upload or publish is performed here; the
    returned Handoff is the verified upload contract.
    """
    _positive(run_attempt)
    original = recover_cloud_task(
        root, run_id=run_id, repository=repository, issue=issue, base=base
    )
    if task_id != original:
        raise ArtifactError("import must belong to the original cloud task")
    if (
        type(max_patch_bytes) is not int
        or max_patch_bytes < 1
        or not isinstance(expected_sha256, str)
        or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256)
    ):
        raise ArtifactError("import requires the original digest and policy byte limit")
    directory = proposal_run_dir(root, run_id=run_id, issue=issue)
    capture = directory / "cloud-export.patch"
    if patch is not None:
        if (
            not isinstance(patch, bytes)
            or not 0 < len(patch) <= max_patch_bytes
            or hashlib.sha256(patch).hexdigest() != expected_sha256
        ):
            raise ArtifactError("cloud export is empty, oversized or has an unexpected digest")
        bind_cloud_export_digest(
            root,
            run_id=run_id,
            repository=repository,
            issue=issue,
            base=base,
            task_id=original,
            expected_sha256=expected_sha256,
            gh=gh,
            ttl_minutes=ttl_minutes,
        )
        _save_captured_patch(capture, patch, digest=expected_sha256, limit=max_patch_bytes)
    else:
        digest = recover_cloud_export_digest(
            root, run_id=run_id, repository=repository, issue=issue, base=base
        )
        if digest != expected_sha256:
            raise ArtifactError("import digest differs from the original cloud export")
        # An unavailable export cannot justify extending the publishing lease.
        # Read only the trusted, bounded capture before renewal; still require
        # the existing live lease before invoking the importer.
        proposal = directory / "proposal"
        if proposal.exists() or proposal.is_symlink():
            _validate_cloud_handoff(
                root,
                run_id=run_id,
                run_attempt=run_attempt,
                repository=repository,
                issue=issue,
                base=base,
                expected_sha256=expected_sha256,
                max_patch_bytes=max_patch_bytes,
            )
        else:
            patch = _read_captured_patch(capture, digest=expected_sha256, limit=max_patch_bytes)
            if patch is None:
                raise ArtifactError("no saved cloud patch; reconcile the original export")
        reserve_cloud_capture(
            root,
            run_id=run_id,
            repository=repository,
            issue=issue,
            gh=gh,
            resume=True,
            ttl_minutes=ttl_minutes,
        )
    importer(
        directory,
        task_id=original,
        repository=repository,
        issue=issue,
        base=base,
        patch=patch,
        expected_sha256=expected_sha256,
        max_patch_bytes=max_patch_bytes,
    )
    return prepare_cloud_handoff(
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


def _validate_cloud_handoff(
    root: Path,
    *,
    run_id: int,
    run_attempt: int,
    repository: str,
    issue: int,
    base: str,
    expected_sha256: str,
    max_patch_bytes: int,
) -> Handoff:
    """Bridge the saved cloud import to the same-run verifier inputs.

    The caller supplies the original trusted capture digest and policy cap.
    The digest must also match the independently persisted export record.
    This read-only check cannot establish provider authentication or renew a lease.
    """
    task_id = recover_cloud_task(root, run_id=run_id, repository=repository, issue=issue, base=base)
    digest = recover_cloud_export_digest(
        root, run_id=run_id, repository=repository, issue=issue, base=base
    )
    if expected_sha256 != digest:
        raise ArtifactError("handoff digest differs from the original cloud export")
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
    return _validate_handoff(
        root,
        run_id=run_id,
        run_attempt=run_attempt,
        repository=repository,
        issue=issue,
        base=base,
        expected_sha256=expected_sha256,
        max_patch_bytes=max_patch_bytes,
    )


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
    """Validate the original cloud proposal and renew its existing publishing lease."""
    handoff = _validate_cloud_handoff(
        root,
        run_id=run_id,
        run_attempt=run_attempt,
        repository=repository,
        issue=issue,
        base=base,
        expected_sha256=expected_sha256,
        max_patch_bytes=max_patch_bytes,
    )
    renew(repository, issue, session=f"run-{run_id}", ttl_minutes=ttl_minutes, gh=gh)
    return handoff


def _validate_handoff(
    root: Path,
    *,
    run_id: int,
    run_attempt: int,
    repository: str,
    issue: int,
    base: str,
    expected_sha256: str,
    max_patch_bytes: int,
) -> Handoff:
    """Return verified upload inputs without changing the publishing lease.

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
    return Handoff(
        artifact_name=f"subscription-proposal-{issue}-{run_id}-{run_attempt}",
        patch_sha256=verified["patchSha256"],
        files=(patch, manifest),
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
    """Return verified upload inputs after renewing the existing publishing lease."""
    handoff = _validate_handoff(
        root,
        run_id=run_id,
        run_attempt=run_attempt,
        repository=repository,
        issue=issue,
        base=base,
        expected_sha256=expected_sha256,
        max_patch_bytes=max_patch_bytes,
    )
    renew(repository, issue, session=f"run-{run_id}", ttl_minutes=ttl_minutes, gh=gh)
    return handoff


def _actions_handoff_context(
    root: Path, *, issue: int, environ: Mapping[str, str]
) -> tuple[int, int, str, Path]:
    """Validate trusted runner identity and output destination before any lease or import."""
    if environ.get("GITHUB_ACTIONS") != "true":
        raise ArtifactError("handoff requires trusted Actions context")
    raw_run = environ.get("GITHUB_RUN_ID", "")
    raw_attempt = environ.get("GITHUB_RUN_ATTEMPT", "")
    if not all(re.fullmatch(r"[1-9][0-9]{0,19}", v) for v in (raw_run, raw_attempt)):
        raise ArtifactError("handoff requires canonical Actions run and attempt")
    run_id, run_attempt = int(raw_run), int(raw_attempt)
    repository = environ.get("GITHUB_REPOSITORY", "")
    output = Path(environ.get("GITHUB_OUTPUT", ""))
    _positive(issue)
    # The upload action interprets paths as glob patterns. Permit only literal
    # paths, with no control characters or output-file line delimiters.
    if not root.is_absolute() or any(
        c in "*?[]!{}\\" or ord(c) < 32 or ord(c) == 127 for c in str(root)
    ):
        raise ArtifactError("upload requires a literal absolute capture path")
    if not output.is_absolute() or output.is_symlink() or not output.is_file():
        raise ArtifactError("handoff requires a separate runner output file")
    resolved_root = root.resolve()
    resolved_output = output.resolve()
    # Keep output writes out of every run's private capture, not just this
    # issue's directory. Reject hardlinks that could alias a private file.
    if output.stat().st_nlink != 1 or (
        resolved_output.is_relative_to(resolved_root)
        and resolved_output.relative_to(resolved_root).parts[0].startswith("run-")
    ):
        raise ArtifactError("handoff requires a separate runner output file")
    return run_id, run_attempt, repository, output


def write_cloud_actions_outputs(
    root: Path,
    *,
    issue: int,
    base: str,
    max_patch_bytes: int,
    gh: GhRunner,
    environ: Mapping[str, str],
    ttl_minutes: int = DEFAULT_TTL_MINUTES,
) -> Handoff:
    """Emit exact same-run upload inputs for an owner-controlled Actions producer.

    Only a trusted caller may supply the real runner environment and policy
    inputs. Recover the digest from the original export, not the manifest.
    The caller uses the two explicit paths with the native upload-artifact
    action, then passes proposal_sha256 to the saved-proposal receiver.
    This step neither acquires a lease nor uploads or publishes anything.
    """
    run_id, run_attempt, repository, output = _actions_handoff_context(
        root, issue=issue, environ=environ
    )
    digest = recover_cloud_export_digest(
        root, run_id=run_id, repository=repository, issue=issue, base=base
    )
    handoff = prepare_cloud_handoff(
        root,
        run_id=run_id,
        run_attempt=run_attempt,
        repository=repository,
        issue=issue,
        base=base,
        expected_sha256=digest,
        max_patch_bytes=max_patch_bytes,
        gh=gh,
        ttl_minutes=ttl_minutes,
    )
    patch, manifest = handoff.files
    lines = (
        f"artifact_name={handoff.artifact_name}\n"
        f"proposal_sha256={handoff.patch_sha256}\n"
        f"patch_path={patch}\n"
        f"manifest_path={manifest}\n"
    )
    fd = os.open(output, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
    with os.fdopen(fd, "a", encoding="utf-8") as stream:
        stream.write(lines)
    return handoff


def capture_cloud_actions_handoff(
    root: Path,
    *,
    issue: int,
    base: str,
    task_id: str,
    patch: bytes,
    expected_sha256: str,
    max_patch_bytes: int,
    gh: GhRunner,
    environ: Mapping[str, str],
    importer: CloudProposalImporter,
    ttl_minutes: int = DEFAULT_TTL_MINUTES,
) -> Handoff:
    """Capture an authenticated original export and prepare this attempt's upload.

    The trusted caller must already have reserved the run, bound the observed
    provider task, and obtained the actual bytes and digest from that task.
    This entrypoint never submits a task, authenticates, or uploads anything.
    After an interruption use resume_cloud_actions_handoff instead of
    obtaining a new result. Both paths derive identity from Actions context.
    """
    run_id, run_attempt, repository, _ = _actions_handoff_context(
        root, issue=issue, environ=environ
    )
    if not isinstance(patch, bytes):
        raise ArtifactError("capture requires the original provider patch bytes")
    import_cloud_handoff(
        root,
        run_id=run_id,
        run_attempt=run_attempt,
        repository=repository,
        issue=issue,
        base=base,
        task_id=task_id,
        patch=patch,
        expected_sha256=expected_sha256,
        max_patch_bytes=max_patch_bytes,
        gh=gh,
        importer=importer,
        ttl_minutes=ttl_minutes,
    )
    return write_cloud_actions_outputs(
        root,
        issue=issue,
        base=base,
        max_patch_bytes=max_patch_bytes,
        gh=gh,
        environ=environ,
        ttl_minutes=ttl_minutes,
    )


def resume_cloud_actions_handoff(
    root: Path,
    *,
    issue: int,
    base: str,
    max_patch_bytes: int,
    gh: GhRunner,
    environ: Mapping[str, str],
    importer: CloudProposalImporter,
    ttl_minutes: int = DEFAULT_TTL_MINUTES,
) -> Handoff:
    """Recover a captured cloud result and produce upload inputs for this Actions attempt.

    The original task and digest come only from trusted durable records. Resume
    never submits a task or asks a provider to regenerate an export. Missing
    capture requires reconciliation by the authorized caller. The existing
    importer, lease, verifier and output checks remain in force. No artifact is
    uploaded and no PR is published by this function.
    """
    run_id, run_attempt, repository, _ = _actions_handoff_context(
        root, issue=issue, environ=environ
    )
    task_id = recover_cloud_task(root, run_id=run_id, repository=repository, issue=issue, base=base)
    digest = recover_cloud_export_digest(
        root, run_id=run_id, repository=repository, issue=issue, base=base
    )
    import_cloud_handoff(
        root,
        run_id=run_id,
        run_attempt=run_attempt,
        repository=repository,
        issue=issue,
        base=base,
        task_id=task_id,
        patch=None,
        expected_sha256=digest,
        max_patch_bytes=max_patch_bytes,
        gh=gh,
        importer=importer,
        ttl_minutes=ttl_minutes,
    )
    return write_cloud_actions_outputs(
        root,
        issue=issue,
        base=base,
        max_patch_bytes=max_patch_bytes,
        gh=gh,
        environ=environ,
        ttl_minutes=ttl_minutes,
    )
