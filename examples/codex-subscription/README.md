# Subscription-only Codex routing (inactive example)

Use this reviewed template for a project that should use the owner's Codex
subscription for triage, planning, implementation, review and repair. It does
not enable any job or send a request to Forge.

- Copy the policy and profile into an operator-controlled, project-specific
  registry. Set the permitted repository allowlist explicitly.
- Set the model to an account-supported identifier, and configure the actual
  published Cloud environment ID separately. Confirm subscription authentication
  on the trusted coordinator (not an API-key login). Never copy credentials
  into a repository or worker.
- The profile starts unavailable, with zero observed capacity, context and
  quality. Set these only from verified account and executor observations;
  set the monthly price and shadow cost as explicit operator accounting
  inputs (the sample shadow cost is a routing weight, not billed dollars).
  Two simultaneous jobs is an operator ceiling, not a provider quota.
- Run the approved issue/lease and capacity checks before any dispatch, then
  use the supported subscription-cloud executor path. Do not set
  --codex-subscription-client merely to bypass the legacy API guard.
  That flag is for a caller that actually delivers a subscription job.
- Do not mix paid API profiles into this registry. This policy refuses
  non-Codex providers and disables automatic API billing fallback.
  If account capacity is exhausted, work remains blocked instead of silently
  switching to Claude or another paid provider.
- Keep review and publication independent: use a separate review session
  and the existing independent review and owner merge gates. Do not assume
  one model's implementation self-review satisfies those gates.
- Specialist missions requiring capabilities not declared by the profile
  continue to fail closed. Codex is a coding agent, not evidence of domain
  expertise or an independent validator by itself.

This is a routing configuration, not a scheduling daemon. Actual automated
label-driven execution additionally needs the trusted Cloud coordinator,
original task receipt and verified artifact handoff. The current legacy
GitHub Actions Codex step uses API authentication, and must not be pointed
at this template as if it were subscription-backed. The existing
codex-subscription-run / codex-subscription-deliver commands use a signed-in
trusted client for subscription-runner profiles; for provider-hosted jobs,
use the verified Cloud integration once it is integrated and enabled.
