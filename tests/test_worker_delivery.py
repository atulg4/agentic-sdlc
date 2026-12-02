import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agentic_sdlc.artifact import ArtifactError, create_manifest, verify_manifest, write_manifest
from agentic_sdlc.executors import AuthMode, ExecutionType, ExecutorProfile, TaskClass
from agentic_sdlc.git_diff import collect_git_diff
from agentic_sdlc.policy import evaluate_diff, load_policy
from agentic_sdlc.trusted_exec import use_trust_mode
from agentic_sdlc.trusted_git import strict_trusted_git
from agentic_sdlc.worker_delivery import _sync, deliver_subscription


class WorkerDeliveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.checkout = self.root / "worker"
        self.git("init", "-q", str(self.checkout), cwd=self.root)
        (self.checkout / ".gitignore").write_text("ignored\n")
        self.git("add", ".")
        self.git(
            "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "base"
        )
        self.base = self.git("rev-parse", "HEAD").strip()
        self.clean = self.root / "verifier"
        self.git("clone", "-q", str(self.checkout), str(self.clean))
        self.program = self.root / "stub"
        self.stub('Path("payload").write_bytes(b"\\x00\\xffnew")')
        self.profile = ExecutorProfile(
            executor_id="subscription",
            provider="codex",
            adapter="codex-cli",
            adapter_version="1",
            execution_type=ExecutionType.SUBSCRIPTION_RUNNER,
            auth_mode=AuthMode.OAUTH,
            model="codex",
            model_alias="codex",
            model_family="codex",
            task_classes=(TaskClass.IMPLEMENTATION,),
            capabilities=("edit-code",),
        )
        self.run_dir = self.root / "run"

    def git(self, *args, cwd=None):
        return subprocess.check_output(["git", *args], cwd=cwd or self.checkout, text=True)

    def stub(self, change):
        self.program.write_text(
            "#!/usr/bin/env python3\nfrom pathlib import Path\nimport sys\n"
            "if 'login' in sys.argv:\n    print('Logged in using ChatGPT'); sys.exit()\n"
            + change
            + "\n"
            + """print('{"type":"turn.completed"}')\n"""
        )
        self.program.chmod(0o700)

    def deliver(self, **changes):
        args = dict(
            worktree=self.checkout,
            run_dir=self.run_dir,
            repository="org/repo",
            issue=8,
            base=self.base,
            prompt="test",
            codex_path=str(self.program),
        )
        # The test container may map /usr/bin/git to a non-root host uid.  Production resolution
        # remains strict; substitute only the already located test Git executable here.
        with patch("agentic_sdlc.worker_delivery.strict_trusted_git", return_value="/usr/bin/git"):
            return deliver_subscription(self.profile, **(args | changes))

    def test_restart_after_checkout_loss_and_binary_application(self):
        receipt = self.deliver()
        self.assertEqual(receipt["status"], "awaiting-verification")
        shutil.rmtree(self.checkout)
        self.program.unlink()
        self.assertEqual(self.deliver(resume=True), receipt)
        patch = self.run_dir / "proposal" / "change.patch"
        self.git("apply", "--index", str(patch), cwd=self.clean)
        self.assertEqual((self.clean / "payload").read_bytes(), b"\x00\xffnew")
        with self.assertRaises(ArtifactError):
            self.deliver(resume=True, issue=9)
        patch.write_text("tamper")
        with self.assertRaises(ArtifactError):
            self.deliver(resume=True)

    def test_refuse_duplicate_dispatch_and_recover_completed_turn(self):
        receipt = self.deliver()
        with self.assertRaises(FileExistsError):
            self.deliver()
        shutil.rmtree(self.run_dir / "proposal")
        self.program.unlink()
        self.assertEqual(self.deliver(resume=True), receipt)
        shutil.rmtree(self.run_dir / "proposal")
        status = self.run_dir / "turn" / "status.json"
        status.write_text(json.dumps({"status": "running"}))
        with self.assertRaisesRegex(ArtifactError, "reconcile"):
            self.deliver(resume=True)

    def test_resume_ignores_stale_private_index_lock(self):
        receipt = self.deliver()
        shutil.rmtree(self.run_dir / "proposal")
        # A previous implementation shared this index between attempts.  Simulate both an old
        # stale lock and unrelated abandoned stage locks; collection must use a fresh index.
        (self.run_dir / "objects.git" / "index.lock").write_text("stale")
        abandoned = self.run_dir / "tmp-abandoned"
        abandoned.mkdir()
        (abandoned / "change.patch.index.lock").write_text("stale")
        self.assertEqual(self.deliver(resume=True), receipt)

    def test_strict_git_ignores_local_trust_mode_and_git_override(self):
        wrapper = self.root / "git"
        wrapper.write_text("#!/bin/sh\nexit 99\n")
        wrapper.chmod(0o700)
        use_trust_mode("local")
        try:
            with (
                patch.dict(
                    "os.environ",
                    {"PATH": f"{self.root}:/usr/bin:/bin", "AGENTIC_SDLC_GIT": str(wrapper)},
                ),
                patch("agentic_sdlc.trusted_git.candidate_reason", return_value=None),
            ):
                self.assertEqual(strict_trusted_git(), str(Path("/usr/bin/git").resolve()))
        finally:
            use_trust_mode(None)

    def test_durable_proposal_sync_order(self):
        synced = []
        proposal = self.run_dir / "proposal"

        def record(path):
            synced.append((path, proposal.exists()))
            _sync(path)

        with patch("agentic_sdlc.worker_delivery._sync", side_effect=record):
            receipt = self.deliver()
        self.assertEqual(receipt["status"], "awaiting-verification")
        self.assertEqual(
            synced[:3],
            [
                (self.run_dir / "request.json", False),
                (self.run_dir, False),
                (self.root, False),
            ],
        )
        self.assertIn((self.run_dir / "turn" / "status.json", False), synced)
        stage_files = [
            path for path, published in synced if not published and path.name == "change.patch"
        ]
        self.assertEqual(len(stage_files), 1)
        stage = stage_files[0].parent
        self.assertEqual(
            synced[-8:],
            [
                (stage / "change.patch", False),
                (stage / "manifest.json", False),
                (stage, False),
                (proposal / "change.patch", True),
                (proposal / "manifest.json", True),
                (proposal, True),
                (self.run_dir, True),
                (self.root, True),
            ],
        )

    def test_sync_failure_before_worker_blocks_dispatch(self):
        with (
            patch("agentic_sdlc.worker_delivery.os.fsync", side_effect=OSError("disk error")),
            self.assertRaisesRegex(ArtifactError, "durably sync"),
        ):
            self.deliver()
        self.assertFalse((self.checkout / "payload").exists())
        self.assertFalse((self.run_dir / "proposal").exists())

    def test_sync_failure_after_rename_can_resume_without_worker(self):
        proposal = self.run_dir / "proposal"

        def fail_after_rename(path):
            if path == self.run_dir and proposal.exists():
                raise ArtifactError("simulated interrupted durability barrier")
            _sync(path)

        with (
            patch("agentic_sdlc.worker_delivery._sync", side_effect=fail_after_rename),
            self.assertRaisesRegex(ArtifactError, "interrupted durability barrier"),
        ):
            self.deliver()
        self.assertTrue((proposal / "change.patch").is_file())
        shutil.rmtree(self.checkout)
        self.program.unlink()
        receipt = self.deliver(resume=True)
        self.assertEqual(receipt["status"], "awaiting-verification")

    def test_empty_proposal_cannot_advance(self):
        self.stub('Path("ignored").write_text("local cache")')
        with self.assertRaisesRegex(ArtifactError, "empty"):
            self.deliver()
        self.assertFalse((self.run_dir / "proposal").exists())

    def test_dirty_input_before_dispatch(self):
        (self.checkout / "dirty").touch()
        with self.assertRaisesRegex(ArtifactError, "already contains changes"):
            self.deliver()
        self.assertFalse((self.checkout / "payload").exists())

    def test_noninteger_issue_rejected_before_worker_dispatch(self):
        for invalid in (True, 8.0, "8", 0):
            with self.subTest(issue=invalid):
                with (
                    patch("agentic_sdlc.worker_delivery.run_subscription") as worker,
                    self.assertRaises(ArtifactError),
                ):
                    self.deliver(issue=invalid)
                worker.assert_not_called()
                self.assertFalse(self.run_dir.exists())

    def test_resume_rejects_noncanonical_saved_request_identity(self):
        self.deliver(issue=1)
        request = self.run_dir / "request.json"
        original = json.loads(request.read_text())
        invalid_records = (
            {**original, "requestNumber": True},
            {**original, "requestNumber": 1.0},
            [],
        )
        for invalid in invalid_records:
            with self.subTest(saved=invalid):
                content = json.dumps(invalid)
                request.write_text(content)
                with (
                    patch("agentic_sdlc.worker_delivery.run_subscription") as worker,
                    self.assertRaisesRegex(ArtifactError, "saved delivery"),
                ):
                    self.deliver(issue=1, resume=True)
                worker.assert_not_called()
                self.assertEqual(request.read_text(), content)

    def test_wrong_base_before_dispatch(self):
        with self.assertRaisesRegex(ArtifactError, "authorized base"):
            self.deliver(base="0" * 40)
        self.assertFalse((self.checkout / "payload").exists())

    def test_recovered_proposal_reconstructed_by_existing_verifier(self):
        self.stub(
            'Path("payload").write_bytes(b"\\x00\\xffnew")\n'
            'Path("readme.txt").write_text("hello\\n")'
        )
        attester = self.root / "attester"
        self.git("clone", "-q", str(self.checkout), str(attester))
        publisher = self.root / "publisher"
        self.git("clone", "-q", str(self.checkout), str(publisher))
        receipt = self.deliver()
        shutil.rmtree(self.checkout)
        self.program.unlink()
        self.assertEqual(self.deliver(resume=True), receipt)
        proposal = self.run_dir / "proposal"
        identity = dict(
            expected_base_sha=self.base,
            expected_repository="org/repo",
            expected_request_number=8,
        )
        for checkout in (self.clean, attester):
            verify_manifest(proposal / "change.patch", proposal / "manifest.json", **identity)
            self.git("apply", "--check", str(proposal / "change.patch"), cwd=checkout)
            self.git("apply", "--index", str(proposal / "change.patch"), cwd=checkout)
        # A fresh attester reconstructs its own patch rather than trusting verifier output.
        (self.clean / "readme.txt").write_text("modified by verifier\n")
        snapshot = collect_git_diff(attester, self.base)
        self.assertEqual(snapshot.paths, ("payload", "readme.txt"))
        policy = load_policy(
            Path(__file__).resolve().parents[1] / "examples/marketmaestro/agentic-sdlc.toml"
        )
        decision = evaluate_diff(
            snapshot.paths,
            snapshot.added_lines,
            snapshot.deleted_lines,
            policy,
            patch_bytes=len(snapshot.patch),
        )
        self.assertTrue(decision.allowed)
        verified = self.root / "verified.patch"
        verified.write_bytes(snapshot.patch)
        manifest = self.root / "verified.json"
        write_manifest(
            create_manifest(verified, base_sha=self.base, repository="org/repo", request_number=8),
            manifest,
        )
        verify_manifest(verified, manifest, **identity)
        self.git("apply", "--index", str(verified), cwd=publisher)
        self.assertEqual((publisher / "payload").read_bytes(), b"\x00\xffnew")
        self.assertEqual((publisher / "readme.txt").read_text(), "hello\n")
        self.assertEqual(
            self.git("write-tree", cwd=publisher), self.git("write-tree", cwd=attester)
        )

    def test_recovered_proposal_still_subject_to_trusted_path_policy(self):
        self.stub('Path(".github").mkdir()\nPath(".github/forbidden").write_text("blocked")')
        self.deliver()
        proposal = self.run_dir / "proposal"
        self.git("apply", "--index", str(proposal / "change.patch"), cwd=self.clean)
        snapshot = collect_git_diff(self.clean, self.base)
        policy = load_policy(
            Path(__file__).resolve().parents[1] / "examples/marketmaestro/agentic-sdlc.toml"
        )
        decision = evaluate_diff(
            snapshot.paths,
            snapshot.added_lines,
            snapshot.deleted_lines,
            policy,
            patch_bytes=len(snapshot.patch),
        )
        self.assertFalse(decision.allowed)
