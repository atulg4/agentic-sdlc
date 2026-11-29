"""Exercise the reusable implementation workflow's subscription proposal handoff."""

import hashlib
import json
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "reusable-implement.yml"


class SavedProposalTests(unittest.TestCase):
    def setUp(self):
        self.jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
        self.steps = {s["name"]: s for s in self.jobs["generate_patch"]["steps"]}

    def test_import_is_bound_to_this_run_and_uses_the_normal_verifier(self):
        download = self.steps["Restore saved subscription proposal"]
        self.assertEqual(
            download["if"], "needs.prepare.outputs.selected_provider == 'saved-proposal'"
        )
        self.assertEqual(
            download["with"]["name"],
            "subscription-proposal-${{ inputs.issue_number }}-"
            "${{ github.run_id }}-${{ github.run_attempt }}",
        )
        self.assertNotIn("run-id", download["with"])
        self.assertNotIn("github-token", download["with"])
        self.assertNotIn("secrets.", str(download))
        collector = self.steps["Collect and check proposed patch"]
        self.assertEqual(
            collector["if"], "needs.prepare.outputs.selected_provider != 'saved-proposal'"
        )
        self.assertIn("generate_patch", self.jobs["verify"]["needs"])
        self.assertIn("verify", self.jobs["attest_patch"]["needs"])
        self.assertIn("attest_patch", self.jobs["publish_draft"]["needs"])

    def test_explicit_source_and_digest_must_agree(self):
        steps = self.jobs["prepare"]["steps"]
        validate = next(s for s in steps if s["name"].startswith("Validate agent adapter"))["run"]

        def accepts(agent, digest):
            result = subprocess.run(
                ["bash", "-c", validate],
                env=os.environ
                | {"AGENT": agent, "PROPOSAL_SHA256": digest, "CLAUDE_AUTH_MODE": ""},
                capture_output=True,
            )
            return result.returncode == 0

        self.assertTrue(accepts("codex", ""))
        self.assertTrue(accepts("saved-proposal", "a" * 64))
        self.assertFalse(accepts("codex", "a" * 64))
        self.assertFalse(accepts("saved-proposal", ""))
        self.assertFalse(accepts("saved-proposal", "wrong"))

    def test_handoff_requires_an_existing_live_lease(self):
        preparer = self.jobs["prepare"]["steps"]
        claim = next(step for step in preparer if step.get("id") == "claim")
        shell = claim["run"]
        # The imported proposal can only continue the existing run's lease.
        begin = shell.index('if [ "$AGENT" = "saved-proposal" ]; then')
        end = shell.index("\nfi", begin)
        branch = shell[begin:end]
        self.assertIn("agentic_sdlc renew", branch)
        self.assertIn('--session "run-${GITHUB_RUN_ID}"', branch)
        self.assertIn("exit 0", branch)
        self.assertNotIn("agentic_sdlc claim", branch)

    def test_only_the_expected_nonempty_patch_reaches_the_verifier_input(self):
        step = self.steps["Stage saved subscription proposal"]
        with TemporaryDirectory() as td:
            root = Path(td)
            source = root / "incoming"
            output = root / "output"
            source.mkdir()
            output.mkdir()
            patch = (
                b"diff --git a/example.txt b/example.txt\nnew file mode 100644\n"
                b"--- /dev/null\n+++ b/example.txt\n@@ -0,0 +1 @@\n+from the worker\n"
            )
            digest = hashlib.sha256(patch).hexdigest()
            manifest = {
                "schemaVersion": 1,
                "repository": "owner/project",
                "requestNumber": 204,
                "baseSha": "a" * 40,
                "patchBytes": len(patch),
                "patchSha256": digest,
            }
            (source / "change.patch").write_bytes(patch)
            (source / "manifest.json").write_text(json.dumps(manifest))
            (source / "worker-notes").write_bytes(b"untrusted extra file")
            env = dict(
                os.environ,
                INCOMING=str(source),
                OUTPUT=str(output),
                EXPECTED_DIGEST=digest,
                BASE_SHA=manifest["baseSha"],
                GITHUB_REPOSITORY=manifest["repository"],
                ISSUE_NUMBER="204",
                ENGINE=str(ROOT / "src"),
            )

            def run(**updates):
                return subprocess.run(
                    ["bash", "-c", step["run"]], cwd=root, env=env | updates, capture_output=True
                ).returncode

            for mismatch in (
                {"EXPECTED_DIGEST": "b" * 64},
                {"ISSUE_NUMBER": "205"},
                {"BASE_SHA": "b" * 40},
                {"GITHUB_REPOSITORY": "other/project"},
            ):
                self.assertNotEqual(run(**mismatch), 0)
                self.assertEqual(list(output.iterdir()), [])
            self.assertEqual(run(), 0)
            self.assertEqual({f.name for f in output.iterdir()}, {"change.patch", "manifest.json"})
            self.assertEqual((output / "change.patch").read_bytes(), patch)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(
                ["git", "apply", "--check", output / "change.patch"], cwd=root, check=True
            )
            (source / "change.patch").write_bytes(b"")
            self.assertNotEqual(run(EXPECTED_DIGEST=hashlib.sha256(b"").hexdigest()), 0)
