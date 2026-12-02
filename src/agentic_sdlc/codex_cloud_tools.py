"""Optional OpenAI Agents SDK bindings for a single Forge-approved job."""

from .codex_cloud_provider import CodexCloudProvider, Job


def tools_for_job(provider: CodexCloudProvider, job: Job):
    """Build tools inside a trusted handler after it resolves the approved job."""
    from agents import function_tool

    @function_tool(failure_error_function=None)
    async def submit_or_resume_codex_cloud() -> str:
        """Start or retrieve the Cloud task for the already approved Forge job."""
        return await provider.submit_or_resume(job)

    @function_tool(failure_error_function=None)
    async def read_codex_cloud_status() -> str:
        """Read the status of this job's original bound Cloud task."""
        return await provider.status(job)

    return [submit_or_resume_codex_cloud, read_codex_cloud_status]
