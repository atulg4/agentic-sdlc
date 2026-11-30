"""Prepare the saved-proposal upload on the trusted coordinator, never on a worker."""

from __future__ import annotations

import re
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
