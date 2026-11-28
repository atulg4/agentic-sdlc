"""Preserve one subscription worker's proposed patch outside its writable checkout."""

from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from .artifact import ArtifactError, create_manifest, verify_manifest, write_manifest
from .codex_subscription import run_subscription
from .executors import ExecutorProfile
from .git_diff import resolve_commit
from .trusted_git import trusted_git


def _git(cwd: Path, args: list[str], *, output=None) -> None:
    # Never load worker-controlled git configuration, hooks or filter commands when
    # reading the final working tree. Use only the private index and object store.
    command = [trusted_git(), "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"]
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
    try:
        subprocess.run(
            command + args,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=output or subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=120,
            check=True,
        )
    except subprocess.SubprocessError as exc:
        raise ArtifactError("Git could not prepare or collect the proposed change") from exc


def _capture(directory: Path, checkout: Path, base: str, output: Path) -> None:
    options = [f"--git-dir={directory / 'objects.git'}", f"--work-tree={checkout}"]
    _git(directory, [*options, "read-tree", "--reset", base])
    _git(directory, [*options, "add", "--all", "--", ":/"])
    with output.open("wb") as stream:
        _git(
            directory,
            [*options, "diff", "--cached", "--binary", "--full-index", "--no-renames", base, "--"],
            output=stream,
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
            if resolve_commit(checkout, "HEAD") != base:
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
                _git(directory, ["--git-dir=objects.git", "read-tree", base])
                _git(
                    directory,
                    ["--git-dir=objects.git", "apply", "--cached", "--check", str(patch)],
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
