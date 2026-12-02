import asyncio
import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from agentic_sdlc.artifact import ArtifactError
from agentic_sdlc.codex_cloud_provider import (
    Backoff,
    CloudCLI,
    CodexCloudProvider,
    Job,
    ProviderError,
    Reconcile,
)
from agentic_sdlc.executors import RouteDecision, RouteStatus
from agentic_sdlc.subscription_handoff import (
    bind_cloud_export_digest,
    bind_cloud_task,
    reserve_cloud_capture,
)
from agentic_sdlc.worker_delivery import deliver_cloud_subscription


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cli = Mock()
        self.cli.run = AsyncMock()
        self.auth = Mock()
        self.job = Job("owner/repo", 13, 52, "a" * 40, "forge/issue-13", "Fix the approved defect")
        self.candidate = dict(
            executorId="cloud",
            provider="codex",
            eligible=True,
            executionType="subscription-cloud",
            executionSurface="provider-cloud",
            authMode="oauth",
        )
        self.route = Mock(
            return_value=RouteDecision(
                RouteStatus.SELECTED, "cloud", "policy", 0.9, 0, (self.candidate,), "selected"
            )
        )
        self.provider = CodexCloudProvider(
            self.cli,
            self.root,
            {"owner/repo": "env-x"},
            Mock(),
            self.auth,
            4096,
            select_route=self.route,
        )
        renew = patch("agentic_sdlc.subscription_handoff.renew")
        self.renew = renew.start()
        self.addCleanup(renew.stop)
        self.login = (b"", b"Logged in using ChatGPT\n")
        self.listed = (b'{"tasks":[]}', b"")
        self.receipt = (b"https://chatgpt.com/codex/tasks/task_e_123\n", b"")
        output = self.root / "actions-output"
        output.touch()
        self.actions_env = {
            "GITHUB_ACTIONS": "true",
            "GITHUB_REPOSITORY": self.job.repository,
            "GITHUB_RUN_ID": str(self.job.run_id),
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_OUTPUT": str(output),
        }

    async def test_submit_restart_status_and_export(self):
        diff = b"diff --git a/file b/file\n+value\r\n"
        self.cli.run.side_effect = [
            self.login,
            self.listed,
            self.receipt,
            (b"[READY] Task\n", b""),
            (diff, b""),
        ]
        self.assertEqual(await self.provider.submit_or_resume(self.job), "task_e_123")
        cli_calls = self.cli.run.call_args_list
        self.assertEqual(
            cli_calls[2].args,
            (
                "cloud",
                "exec",
                "--env",
                "env-x",
                "--branch",
                self.job.branch,
                "--attempts",
                "1",
                "--",
                self.job.prompt,
            ),
        )
        restarted = CodexCloudProvider(
            self.cli,
            self.root,
            {"owner/repo": "env-x"},
            Mock(),
            self.auth,
            4096,
            select_route=self.route,
        )
        self.assertEqual(await restarted.submit_or_resume(self.job), "task_e_123")
        self.assertEqual(await restarted.status(self.job), "ready")
        export = await restarted.export(self.job)
        self.assertEqual(export.patch, diff)
        self.assertEqual(export.sha256, hashlib.sha256(diff).hexdigest())
        self.assertEqual(self.cli.run.await_count, 5)

    async def test_uncertain_submissions_never_retry(self):
        for index, failure in enumerate([TimeoutError(), (b"unrecognized", b""), Backoff()]):
            job = Job("owner/repo", 13, 70 + index, self.job.base, self.job.branch, self.job.prompt)
            self.cli.run.side_effect = [self.login, self.listed, failure]
            with self.assertRaises((Reconcile, Backoff)):
                await self.provider.submit_or_resume(job)
            count = self.cli.run.await_count
            with self.assertRaises(ArtifactError):
                await self.provider.submit_or_resume(job)
            self.assertEqual(self.cli.run.await_count, count)

    async def test_legacy_task_id_cannot_resume_cloud_handoff(self):
        directory = reserve_cloud_capture(
            self.root,
            run_id=self.job.run_id,
            repository=self.job.repository,
            issue=self.job.issue,
            gh=self.provider.gh,
        )
        bind_cloud_task(
            self.root, **self.job.identity(), task_id="legacy-session-123", gh=self.provider.gh
        )
        (directory / "cloud-export.json").touch()
        self.renew.reset_mock()
        with patch("agentic_sdlc.worker_delivery.resume_cloud_actions_handoff") as resume:
            with self.assertRaisesRegex(ProviderError, "invalid Codex Cloud task ID"):
                await deliver_cloud_subscription(
                    self.provider,
                    self.job,
                    environ=self.actions_env,
                    importer=Mock(),
                )
            resume.assert_not_called()
        self.cli.run.assert_not_called()
        self.renew.assert_not_called()

    async def test_recover_digest_only_interruption_from_original_task(self):
        exported = b"diff --git a/test b/test\n"
        digest = hashlib.sha256(exported).hexdigest()
        self.cli.run.side_effect = [self.login, self.listed, self.receipt]
        task = await self.provider.submit_or_resume(self.job)
        bind_cloud_export_digest(
            self.root,
            **self.job.identity(),
            task_id=task,
            expected_sha256=digest,
            gh=self.provider.gh,
        )
        self.renew.reset_mock()
        for returned in (exported + b"changed", exported):
            self.cli.run.reset_mock(side_effect=True)
            self.cli.run.return_value = (returned, b"")
            with patch("agentic_sdlc.worker_delivery.capture_cloud_actions_handoff") as capture:
                if returned != exported:
                    with self.assertRaisesRegex(ProviderError, "original export digest"):
                        await deliver_cloud_subscription(
                            self.provider, self.job, environ=self.actions_env, importer=Mock()
                        )
                    capture.assert_not_called()
                    self.renew.assert_not_called()
                else:
                    result = await deliver_cloud_subscription(
                        self.provider, self.job, environ=self.actions_env, importer=Mock()
                    )
                    self.assertEqual(result, (task, "awaiting-verification", capture.return_value))
                    self.assertEqual(capture.call_args.kwargs["patch"], exported)
                    self.assertEqual(capture.call_args.kwargs["expected_sha256"], digest)
                    self.assertEqual(capture.call_args.kwargs["task_id"], task)
                self.cli.run.assert_awaited_once_with(
                    "cloud", "diff", task, "--attempt", "1", limit=4096
                )

    async def test_approval_denied(self):
        self.auth.side_effect = PermissionError()
        with self.assertRaises(PermissionError):
            await self.provider.submit_or_resume(self.job)
        self.cli.run.assert_not_called()

    async def test_lease_denied(self):
        self.cli.run.side_effect = [self.login, self.listed]
        self.renew.side_effect = PermissionError()
        with self.assertRaises(PermissionError):
            await self.provider.submit_or_resume(self.job)
        self.assertEqual(self.cli.run.await_count, 2)

    async def test_api_key_session_rejected(self):
        self.cli.run.return_value = (b"Logged in using an API key", b"")
        with self.assertRaises(ProviderError):
            await self.provider.submit_or_resume(self.job)
        self.assertEqual(self.cli.run.await_count, 1)

    async def test_inaccessible_inventory(self):
        self.cli.run.side_effect = [self.login, ProviderError("401")]
        with self.assertRaises(ProviderError):
            await self.provider.submit_or_resume(self.job)
        self.renew.assert_not_called()

    async def test_parallel_wakeups(self):
        async def run(*args):
            await asyncio.sleep(0)
            return {"login": self.login, "list": self.listed, "exec": self.receipt}[
                args[0] if args[0] == "login" else args[1]
            ]

        self.cli.run.side_effect = run
        result = await asyncio.gather(
            *(self.provider.submit_or_resume(self.job) for _ in range(2)), return_exceptions=True
        )
        self.assertIn("task_e_123", result)
        self.assertEqual(
            sum(c.args[:2] == ("cloud", "exec") for c in self.cli.run.call_args_list), 1
        )

    async def test_actual_subprocess_isolation_and_limit(self):
        cli = CloudCLI(Path(sys.executable), self.root)
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test", "GH_TOKEN": "test"}):
            out, _ = await cli.run(
                "-c", "import os; print('OPENAI_API_KEY' in os.environ,'GH_TOKEN' in os.environ)"
            )
        self.assertEqual(out.strip(), b"False False")
        with self.assertRaises(ProviderError):
            await cli.run("-c", "print('x' * 1000000)", limit=100)

    async def test_actual_subprocess_throttling(self):
        cli = CloudCLI(Path(sys.executable), self.root)
        with self.assertRaises(Backoff):
            await cli.run("-c", "import sys; sys.stderr.write('HTTP 429'); sys.exit(1)")

    async def test_non_cloud_route_cannot_start_local_execution(self):
        self.cli.run.side_effect = [self.login, self.listed]
        self.candidate["executionType"] = "subscription-runner"
        with self.assertRaisesRegex(ProviderError, "selected Forge route"):
            await self.provider.submit_or_resume(self.job)
        self.renew.assert_not_called()
        self.assertEqual(self.cli.run.await_count, 2)

    async def test_capture_refuses_other_run(self):
        with self.assertRaisesRegex(ProviderError, "different coordinator run"):
            await deliver_cloud_subscription(
                self.provider,
                self.job,
                environ={
                    "GITHUB_ACTIONS": "true",
                    "GITHUB_REPOSITORY": self.job.repository,
                    "GITHUB_RUN_ID": "999",
                },
                importer=Mock(),
            )
        self.cli.run.assert_not_called()

    async def test_invalid_handoff_context_never_invokes_worker(self):
        private_dir = self.root / "run-999"
        private_dir.mkdir()
        private_file = private_dir / "private"
        private_file.touch()
        for updates in (
            {"GITHUB_RUN_ATTEMPT": ""},
            {"GITHUB_RUN_ATTEMPT": "01"},
            {"GITHUB_OUTPUT": ""},
            {"GITHUB_OUTPUT": str(self.root / "missing")},
            {"GITHUB_OUTPUT": str(private_file)},
        ):
            with self.subTest(updates=updates), self.assertRaises(ArtifactError):
                await deliver_cloud_subscription(
                    self.provider,
                    self.job,
                    environ=self.actions_env | updates,
                    importer=Mock(),
                )
        self.cli.run.assert_not_called()
        self.auth.assert_not_called()
        self.renew.assert_not_called()

    async def test_accepted_id_survives_binding_error(self):
        self.cli.run.side_effect = [self.login, self.listed, self.receipt]
        with (
            patch("agentic_sdlc.codex_cloud_provider.bind_cloud_task", side_effect=OSError()),
            self.assertRaisesRegex(Reconcile, "task_e_123"),
        ):
            await self.provider.submit_or_resume(self.job)
        with self.assertRaises(ArtifactError):
            await self.provider.submit_or_resume(self.job)
        self.assertEqual(self.cli.run.await_count, 3)

    async def test_coordinator_resumes_pending_job_without_resubmission(self):
        self.cli.run.side_effect = [
            self.login,
            self.listed,
            self.receipt,
            (b"[PENDING] task", b""),
            (b"[ERROR] task", b""),
        ]
        env = self.actions_env
        importer = Mock()
        for expected in ("pending", "error"):
            task, status, handoff = await deliver_cloud_subscription(
                self.provider,
                self.job,
                environ=env,
                importer=importer,
            )
            self.assertEqual((task, status, handoff), ("task_e_123", expected, None))
        importer.assert_not_called()
        self.assertEqual(
            sum(c.args[:2] == ("cloud", "exec") for c in self.cli.run.call_args_list), 1
        )

    async def test_nonready_exit_code_is_a_provider_observation(self):
        program = self.root / "codex"
        program.write_text("#!/bin/sh\nprintf '[PENDING] task\\n'\nexit 1\n")
        program.chmod(0o700)
        cli = CloudCLI(program, self.root)
        out, _ = await cli.run("cloud", "status", "task_e_test")
        self.assertTrue(out.startswith(b"[PENDING] "))
        with self.assertRaises(ProviderError):
            await cli.run("cloud", "exec")

    async def test_ready_result_reaches_same_run_handoff(self):
        exported = b"diff --git a/test b/test\n"
        self.cli.run.side_effect = [
            self.login,
            self.listed,
            self.receipt,
            (b"[READY] task", b""),
            (exported, b""),
        ]
        env = self.actions_env
        with patch("agentic_sdlc.worker_delivery.capture_cloud_actions_handoff") as capture:
            task, state, result = await deliver_cloud_subscription(
                self.provider,
                self.job,
                environ=env,
                importer=Mock(),
            )
        self.assertEqual((task, state), ("task_e_123", "awaiting-verification"))
        self.assertIs(result, capture.return_value)
        self.assertEqual(capture.call_args.kwargs["patch"], exported)
        self.assertEqual(
            capture.call_args.kwargs["expected_sha256"], hashlib.sha256(exported).hexdigest()
        )
