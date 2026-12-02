# Run a Forge job on Codex Cloud

Forge's trusted backend submits an approved job to a published Codex Cloud
environment. The hosted worker checks out the selected branch and runs the
coding task there. The coordinator only submits, polls and collects output.

Use the existing Forge publishing run and its live issue lease. The service
runs a pinned Codex CLI with its own ChatGPT login. Configure an explicit
repository-to-environment-ID map and an operator-owned capture directory shared
by retries of that run. An environment label from task history is insufficient.
Verify that the Cloud environment has the intended repository, sandbox policy
and no production or publication credentials. Do not place the coordinator's
login in a job payload or forward a personal login cache.

## Coordinator entry point

Call this from the trusted implementation handler for its selected Cloud job:

```python
from agentic_sdlc.codex_cloud_provider import CloudCLI, CodexCloudProvider, Job
from agentic_sdlc.worker_delivery import deliver_cloud_subscription

provider = CodexCloudProvider(
    CloudCLI(codex_path, private_coordinator_dir),
    persistent_capture_root,
    environments_by_repository,
    gh_runner,
    authorize_live_job,
    policy_patch_limit,
    select_route=select_current_forge_route,
)
job = Job(repository, issue_number, original_run_id, base_sha, branch, approved_prompt)
task_id, state, handoff = await deliver_cloud_subscription(
    provider,
    job,
    environ=trusted_actions_environment,
    importer=import_cloud_proposal,
)
```

Supply the existing typed decision from Forge's router for that job. The backend
requires an eligible, selected Codex subscription-cloud OAuth route. The
authorization callback must raise on denial and bind the exact job to its
approved request and original run. For submit, it must recheck current policy,
dependencies, branch head against the approved base, and an owned account
capacity reservation. Unknown capacity or an active cooldown blocks new work.
For read and export, recheck job ownership. Route selection alone does not
reserve account capacity. Never construct a job or these callbacks directly
from a webhook payload. The CLI selects a branch by name. The isolated verifier
must independently check the patch against the approved base before publication.

Each call advances the original job once. A pending task can be polled again
with the same run ID. Error, applied, or unknown provider states require
reconciliation. A ready task yields a same-run artifact handoff. Its next stage
is isolated verification. An ambiguous submission or failed receipt binding
retains the reservation. A 429 raises Backoff for Forge's account-wide
cooldown. A successful task-list query establishes authenticated reads only.
No status, task count or patch proves available quota, test success or merge
authority.

The optional OpenAI Agents SDK binding in `codex_cloud_tools.tools_for_job`
exposes only submission/resumption and status for one pre-authorized job.
Calling the backend directly uses the Codex CLI and requires no model API key.
The original export importer is supplied by the existing cloud-proposal
integration. Enabling a live workflow requires the authorized host, published
environment, importer and same-run artifact receiver.
