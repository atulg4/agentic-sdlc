"""Subscription-backed Codex Cloud transport for Forge's trusted coordinator."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import signal
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from .executors import RouteDecision, RouteStatus
from .leases import GhRunner
from .subscription_handoff import (
    bind_cloud_task,
    proposal_run_dir,
    recover_cloud_task,
    reserve_cloud_capture,
)


class ProviderError(RuntimeError):
    pass


class Backoff(ProviderError):
    """Stop dispatch for this account until Forge's provider backoff expires."""


class Reconcile(ProviderError):
    """A submit may have succeeded. Keep the reservation and recover the original."""


@dataclass(frozen=True)
class Job:
    repository: str
    issue: int
    run_id: int
    base: str
    branch: str
    prompt: str

    def identity(self) -> dict:
        return {
            "repository": self.repository,
            "issue": self.issue,
            "run_id": self.run_id,
            "base": self.base,
        }


@dataclass(frozen=True)
class Export:
    task_id: str
    patch: bytes
    sha256: str


class CloudCLI:
    """Run a trusted CLI in an operator-owned directory, outside candidate checkouts."""

    def __init__(self, executable: Path, cwd: Path, timeout: float = 90):
        if not executable.is_absolute() or not cwd.is_absolute():
            raise ValueError("absolute executable and coordinator directory required")
        self.executable, self.cwd, self.timeout = executable, cwd, timeout

    async def run(self, *args: str, limit: int = 65536) -> tuple[bytes, bytes]:
        # Only the operator's CLI session and runtime paths cross this boundary.
        env = {
            k: os.environ[k]
            for k in ("HOME", "PATH", "CODEX_HOME", "TMPDIR", "LANG")
            if k in os.environ
        }
        proc = await asyncio.create_subprocess_exec(
            str(self.executable),
            *args,
            cwd=self.cwd,
            env=env,
            start_new_session=True,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        async def read(stream, maximum):
            data = bytearray()
            while block := await stream.read(min(65536, maximum + 1 - len(data))):
                data.extend(block)
                if len(data) > maximum:
                    raise ProviderError("CLI output exceeds configured limit")
            return bytes(data)

        readers = [
            asyncio.create_task(read(proc.stdout, limit)),
            asyncio.create_task(read(proc.stderr, 32768)),
        ]
        try:
            async with asyncio.timeout(self.timeout):
                out, err = await asyncio.gather(*readers)
                code = await proc.wait()
        finally:
            if proc.returncode is None or any(
                r.cancelled() or not r.done() or r.exception() is not None for r in readers
            ):
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
            for reader in readers:
                reader.cancel()
            await asyncio.gather(*readers, return_exceptions=True)
            # Drain remaining pipe data before waiting for process cleanup.
            await proc.communicate()
        if code:
            if re.search(rb"\b429\b|rate.limit|too many requests", err, re.I):
                raise Backoff("Codex Cloud throttled this account")
            if re.search(rb"\b401\b|unauthenticated", err, re.I):
                raise ProviderError("Codex Cloud rejected the coordinator's login")
            # Codex reports a valid non-ready summary on stdout with exit status one.
            if not (
                code == 1
                and args[:2] == ("cloud", "status")
                and re.match(rb"^\[(PENDING|ERROR|APPLIED)\] ", out)
            ):
                raise ProviderError(f"Codex CLI exited with status {code}")
        return out, err


class CodexCloudProvider:
    """Use only with a trusted Forge job, stable run identity and shared capture root.

    authorize(job, action) must raise on denial. It enforces live policy, scope,
    caller identity, lease and, for submit, branch/base and provider capacity.
    The repository/environment map comes from operator configuration.
    """

    def __init__(
        self,
        cli: CloudCLI,
        root: Path,
        environments: dict[str, str],
        gh: GhRunner,
        authorize: Callable[[Job, str], None],
        max_patch_bytes: int,
        *,
        select_route: Callable[[Job], RouteDecision],
    ):
        if type(max_patch_bytes) is not int or max_patch_bytes <= 0:
            raise ValueError("positive patch size policy required")
        self.select_route = select_route
        self.cli, self.root, self.environments = cli, root, dict(environments)
        self.gh, self.authorize, self.max_patch_bytes = gh, authorize, max_patch_bytes

    async def submit_or_resume(self, job: Job) -> str:
        self.authorize(job, "read")
        identity = job.identity()
        directory = proposal_run_dir(self.root, run_id=job.run_id, issue=job.issue)
        if directory.exists() or directory.is_symlink():
            # Reject invalid provider identity before either export or handoff recovery.
            return self._recover_task(job)
        env = self.environments[job.repository]
        if (
            not env
            or not job.branch
            or not job.prompt.strip()
            or not re.fullmatch("[0-9a-f]{40}", job.base)
        ):
            raise ValueError("configured environment, branch, base and approved task required")
        self.authorize(job, "submit")
        out, err = await self.cli.run("login", "status")
        if b"Logged in using ChatGPT" not in (out + err).splitlines():
            raise ProviderError("ChatGPT subscription login required")
        # Test the actual Cloud session before consuming the one-shot reservation.
        out, _ = await self.cli.run("cloud", "list", "--env", env, "--limit", "1", "--json")
        if not isinstance(json.loads(out).get("tasks"), list):
            raise ProviderError("unexpected cloud inventory response")
        self.authorize(job, "submit")
        route = self.select_route(job)
        selected = [c for c in route.candidates if c["executorId"] == route.selected_executor_id]
        if route.status != RouteStatus.SELECTED or len(selected) != 1:
            raise ProviderError("Forge has no eligible selected executor")
        candidate = selected[0]
        if (
            candidate.get("eligible") is not True
            or candidate.get("provider") != "codex"
            or candidate.get("executionType") != "subscription-cloud"
            or candidate.get("executionSurface") != "provider-cloud"
            or candidate.get("authMode") != "oauth"
        ):
            raise ProviderError("the selected Forge route cannot execute this Codex Cloud job")
        reserve_cloud_capture(
            self.root, run_id=job.run_id, repository=job.repository, issue=job.issue, gh=self.gh
        )
        try:
            out, _ = await self.cli.run(
                "cloud",
                "exec",
                "--env",
                env,
                "--branch",
                job.branch,
                "--attempts",
                "1",
                "--",
                job.prompt,
            )
            # Parse a provider task URL or standalone ID. Never infer from the latest listing.
            ids = set(
                re.findall(
                    rb"(?m)^(?:https://chatgpt\.com/codex/tasks/)?"
                    rb"(task_[A-Za-z0-9_-]+)\s*$",
                    out,
                )
            )
            if len(ids) != 1:
                raise ProviderError("missing or ambiguous task receipt")
            task = ids.pop().decode("ascii")

        except Backoff:
            raise
        except Exception as exc:
            raise Reconcile("submission reserved; reconcile original task before retry") from exc

        try:
            bind_cloud_task(self.root, **identity, task_id=task, gh=self.gh)
        except Exception as exc:
            raise Reconcile(f"reconcile accepted Codex task {task} before retry") from exc
        return task

    def _bound_task(self, job: Job, action: str) -> str:
        self.authorize(job, action)
        return self._recover_task(job)

    def _recover_task(self, job: Job) -> str:
        task = recover_cloud_task(self.root, **job.identity())
        if not re.fullmatch(r"task_[A-Za-z0-9_-]+", task):
            raise ProviderError("invalid Codex Cloud task ID")
        return task

    async def status(self, job: Job) -> str:
        task = self._bound_task(job, "read")
        out, _ = await self.cli.run("cloud", "status", task)
        match = re.match(rb"^\[(PENDING|READY|ERROR|APPLIED)\] ", out)
        if not match:
            raise ProviderError("unrecognized Codex Cloud status")
        return match[1].decode("ascii").lower()

    async def export(self, job: Job) -> Export:
        task = self._bound_task(job, "export")
        patch, _ = await self.cli.run(
            "cloud", "diff", task, "--attempt", "1", limit=self.max_patch_bytes
        )
        if not patch.startswith(b"diff --git "):
            raise ProviderError("no unified patch available for the bound task")
        return Export(task, patch, hashlib.sha256(patch).hexdigest())
