"""Preserve one subscription worker's proposed patch outside its writable checkout."""

from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path

from .artifact import ArtifactError, create_manifest, verify_manifest, write_manifest
from .codex_cloud_provider import CodexCloudProvider, Job, ProviderError
from .codex_subscription import run_subscription
from .executors import ExecutorProfile
from .subscription_handoff import (
    CloudProposalImporter,
    Handoff,
    _actions_handoff_context,
    capture_cloud_actions_handoff,
    proposal_run_dir,
    recover_cloud_export_digest,
    resume_cloud_actions_handoff,
)
from .trusted_git import strict_trusted_git


def _git(
    cwd: Path,
    args: list[str],
    *,
    output=None,
    capture: bool = False,
    index: Path | None = None,
) -> bytes:
    # Never load worker-controlled git configuration, hooks or filter commands when
    # reading the final working tree. Use only the private index and object store.
    command = [
        strict_trusted_git(),
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
    ]
    env = {
        "PATH": "/usr/bin:/bin",
        "LC_ALL": "C",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_ALLOW_PROTOCOL": "file",
        "GIT_TERMINAL_PROMPT": "0",
    }
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    try:
        result = subprocess.run(
            command + args,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if capture else output or subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=120,
            check=True,
        )
    except subprocess.SubprocessError as exc:
        raise ArtifactError("Git could not prepare or collect the proposed change") from exc
    return result.stdout or b""


def _capture(directory: Path, checkout: Path, base: str, output: Path) -> None:
    options = [f"--git-dir={directory / 'objects.git'}", f"--work-tree={checkout}"]
    # Every attempt gets an independent index.  A killed Git child may leave its .lock, but that
    # lock is confined to this disposable stage and can never poison a later resume.
    index = output.with_name(output.name + ".index")
    _git(directory, [*options, "read-tree", "--reset", base], index=index)
    _git(directory, [*options, "add", "--all", "--", ":/"], index=index)
    with output.open("wb") as stream:
        _git(
            directory,
            [*options, "diff", "--cached", "--binary", "--full-index", "--no-renames", base, "--"],
            output=stream,
            index=index,
        )


def deliver_subscription(
    executor: ExecutorProfile,
    *,
    repository: str,
    issue: int,
    base: str,
    worktree: Path,
    run_dir: Path,
    prompt: str,
    resume: bool = False,
    timeout_seconds: float = 900,
    codex_path: str = "codex",
) -> dict:
    """Capture a proposal. The trusted caller owns the lease, verification and publication."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) or issue < 1:
        raise ArtifactError("delivery requires a repository and positive issue number")
    if not re.fullmatch(r"[0-9a-f]{40}", base):
        raise ArtifactError("delivery requires the exact base commit")
    directory = run_dir.resolve()
    checkout = worktree.resolve()
    if directory.is_relative_to(checkout) or checkout.is_relative_to(directory):
        raise ArtifactError("delivery and worker checkout must be separate directories")
    identity = {"repository": repository, "requestNumber": issue, "baseSha": base}
    if not resume:
        directory.mkdir(mode=0o700)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        request = directory / "request.json"
        artifact = directory / "proposal"
        if not resume:
            head = (
                _git(checkout, ["rev-parse", "--verify", "HEAD^{commit}"], capture=True)
                .decode("ascii")
                .strip()
            )
            if head != base:
                raise ArtifactError("worker checkout does not start at the authorized base")
            stat = checkout.stat()
            write_manifest(
                {**identity, "checkout": str(checkout), "inode": [stat.st_dev, stat.st_ino]},
                request,
            )
            _git(directory, ["init", "--bare", "--template=", "objects.git"])
            _git(directory, ["--git-dir=objects.git", "fetch", "--depth=1", str(checkout), base])
            with tempfile.TemporaryDirectory(dir=directory) as stage:
                initial = Path(stage) / "initial.patch"
                _capture(directory, checkout, base, initial)
                if initial.stat().st_size:
                    raise ArtifactError("worker checkout already contains changes")
            turn = run_subscription(
                executor,
                worktree=checkout,
                prompt=prompt,
                run_dir=directory / "turn",
                sandbox="workspace-write",
                timeout_seconds=timeout_seconds,
                codex_path=codex_path,
            )
        else:
            stored = json.loads(request.read_text())
            if any(stored.get(key) != value for key, value in identity.items()):
                raise ArtifactError("saved delivery belongs to a different request or base")
            turn = json.loads((directory / "turn" / "status.json").read_text())
        if turn.get("status") != "completed":
            status = turn.get("status")
            raise ArtifactError(f"worker status is {status!r}; reconcile this attempt")
        if not artifact.exists():
            stored = json.loads(request.read_text())
            stat = checkout.stat()
            original = (stored["checkout"], stored["inode"])
            if (str(checkout), [stat.st_dev, stat.st_ino]) != original:
                raise ArtifactError("original worker checkout unavailable for collection")
            with tempfile.TemporaryDirectory(dir=directory) as stage:
                patch = Path(stage) / "change.patch"
                _capture(directory, checkout, base, patch)
                manifest = create_manifest(
                    patch, base_sha=base, repository=repository, request_number=issue
                )
                verification_index = Path(stage) / "verification.index"
                _git(
                    directory,
                    ["--git-dir=objects.git", "read-tree", base],
                    index=verification_index,
                )
                _git(
                    directory,
                    ["--git-dir=objects.git", "apply", "--cached", "--check", str(patch)],
                    index=verification_index,
                )
                write_manifest(manifest, Path(stage) / "manifest.json")
                Path(stage).rename(artifact)
        manifest = verify_manifest(
            artifact / "change.patch",
            artifact / "manifest.json",
            expected_base_sha=base,
            expected_repository=repository,
            expected_request_number=issue,
        )
        if manifest["patchBytes"] < 1:
            raise ArtifactError("saved proposal is empty")
        return {"status": "awaiting-verification", "manifest": manifest}
    finally:
        os.close(fd)


async def deliver_cloud_subscription(
    provider: CodexCloudProvider,
    job: Job,
    *,
    environ: Mapping[str, str],
    importer: CloudProposalImporter,
) -> tuple[str, str, Handoff | None]:
    """Run one coordinator tick. A returned handoff is ready for isolated verification."""
    if (
        environ.get("GITHUB_ACTIONS") != "true"
        or environ.get("GITHUB_REPOSITORY") != job.repository
        or environ.get("GITHUB_RUN_ID") != str(job.run_id)
    ):
        raise ProviderError("capture belongs to a different coordinator run")
    # Refuse an unusable same-run publication context before consuming worker capacity.
    _actions_handoff_context(provider.root, issue=job.issue, environ=environ)
    task = await provider.submit_or_resume(job)
    directory = proposal_run_dir(provider.root, run_id=job.run_id, issue=job.issue)
    params = dict(
        issue=job.issue,
        base=job.base,
        max_patch_bytes=provider.max_patch_bytes,
        gh=provider.gh,
        environ=environ,
        importer=importer,
    )
    record = directory / "cloud-export.json"
    if record.exists() or record.is_symlink():
        provider.authorize(job, "export")
        # The digest is committed before the patch. A crash in that interval
        # leaves no local bytes, but the original provider task can be read
        # again. Never replace an existing (even invalid) saved artifact.
        if all(
            not path.exists() and not path.is_symlink()
            for path in (directory / "cloud-export.patch", directory / "proposal")
        ):
            digest = recover_cloud_export_digest(provider.root, **job.identity())
            result = await provider.export(job)
            if result.task_id != task or result.sha256 != digest:
                raise ProviderError("recovered task does not match the original export digest")
            handoff = capture_cloud_actions_handoff(
                provider.root,
                task_id=task,
                patch=result.patch,
                expected_sha256=digest,
                **params,
            )
        else:
            handoff = resume_cloud_actions_handoff(provider.root, **params)
    else:
        status = await provider.status(job)
        if status != "ready":
            return task, status, None
        result = await provider.export(job)
        handoff = capture_cloud_actions_handoff(
            provider.root,
            task_id=result.task_id,
            patch=result.patch,
            expected_sha256=result.sha256,
            **params,
        )
    return task, "awaiting-verification", handoff
