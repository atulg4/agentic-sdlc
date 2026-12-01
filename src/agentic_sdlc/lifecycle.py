"""Deterministic autonomous lifecycle advancement for Forge-managed work.

The driver never performs repository, deployment, or broker side effects. It only
advances the trusted orchestration state machine when explicit evidence permits
that transition. External workflow adapters remain responsible for executing
Claude Max OAuth stages and for repository-protected merge operations.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from .autonomy import AutonomyGateEvidence, AutonomyPhase, evaluate_autonomy
from .orchestration import AgentRunRecord, Orchestrator, WorkUnitState

__all__ = [
    "AutonomousLifecycleDriver",
    "LifecycleAdvance",
    "StageResult",
]


class StageResult(StrEnum):
    PENDING = "pending"
    PASSED = "passed"
    FAILED = "failed"
    CHANGES_REQUESTED = "changes-requested"


@dataclass(frozen=True)
class LifecycleAdvance:
    unit_id: str
    from_state: WorkUnitState
    to_state: WorkUnitState
    advanced: bool
    reason: str


class AutonomousLifecycleDriver:
    """Advance one work unit by at most one auditable lifecycle transition."""

    def __init__(self, orchestrator: Orchestrator) -> None:
        self._orchestrator = orchestrator

    def _transition(
        self,
        unit_id: str,
        target: WorkUnitState,
        *,
        timestamp: str,
        event_key: str,
        reason: str,
    ) -> LifecycleAdvance:
        unit = self._orchestrator.get(unit_id)
        before = unit.state
        self._orchestrator.transition(
            unit_id,
            target,
            actor="forge-lifecycle",
            actor_kind="system",
            event_key=event_key,
            timestamp=timestamp,
            reason=reason,
        )
        return LifecycleAdvance(unit_id, before, unit.state, before != unit.state, reason)

    def _waiting(self, unit_id: str, reason: str) -> LifecycleAdvance:
        unit = self._orchestrator.get(unit_id)
        return LifecycleAdvance(unit_id, unit.state, unit.state, False, reason)

    def _worker_outcome_matches(
        self,
        unit_id: str,
        kind: str,
        outcome: StageResult,
        candidate_head: str,
    ) -> bool:
        """Require the current recorded worker result, not an event's assertion alone."""
        unit = self._orchestrator.get(unit_id)
        run = next((run for run in reversed(unit.runs) if run.kind == kind), None)
        if run is None or run.repair_cycle != unit.repair_count or not run.finished_at:
            return False
        if outcome is StageResult.FAILED:
            return run.result == "failed"
        return (
            outcome is StageResult.PASSED
            and run.result == "succeeded"
            and re.fullmatch(r"[0-9a-f]{40}", candidate_head) is not None
            and run.commit_sha == candidate_head
        )

    @staticmethod
    def _completed_before(prerequisite: AgentRunRecord, dependent: AgentRunRecord) -> bool:
        """Require valid, ordered timestamps, not merely run insertion order."""
        try:
            times = [
                datetime.fromisoformat(value)
                for value in (
                    prerequisite.started_at,
                    prerequisite.finished_at,
                    dependent.started_at,
                    dependent.finished_at,
                )
            ]
            if any(value.utcoffset() is None for value in times):
                return False
            return times[0] <= times[1] <= times[2] <= times[3]
        except (TypeError, ValueError, OverflowError):
            return False

    def _candidate_stage_matches(
        self,
        unit_id: str,
        kind: str,
        outcome: StageResult,
        candidate_head: str,
    ) -> bool:
        """Require current-cycle, head-bound evidence in worker/verify/review order."""
        unit = self._orchestrator.get(unit_id)
        if re.fullmatch(r"[0-9a-f]{40}", candidate_head) is None:
            return False
        worker = next(
            (run for run in reversed(unit.runs) if run.kind in {"implementation", "repair"}),
            None,
        )
        if (
            worker is None
            or worker.repair_cycle != unit.repair_count
            or not worker.finished_at
            or worker.result != "succeeded"
            or worker.commit_sha != candidate_head
        ):
            return False
        stage = next((run for run in reversed(unit.runs) if run.kind == kind), None)
        expected = "failed" if outcome is StageResult.FAILED else "succeeded"
        if (
            stage is None
            or stage.repair_cycle != unit.repair_count
            or not stage.finished_at
            or stage.result != expected
            or stage.commit_sha != candidate_head
            or unit.runs.index(stage) <= unit.runs.index(worker)
            or not self._completed_before(worker, stage)
        ):
            return False
        if kind == "review":
            if not self._candidate_stage_matches(
                unit_id, "verification", StageResult.PASSED, candidate_head
            ):
                return False
            verifier = next(run for run in reversed(unit.runs) if run.kind == "verification")
            return (
                stage.agent_id != worker.agent_id
                and unit.runs.index(stage) > unit.runs.index(verifier)
                and self._completed_before(verifier, stage)
            )
        return True

    def advance(
        self,
        unit_id: str,
        *,
        timestamp: str,
        event_key: str,
        autonomy: AutonomyGateEvidence,
        plan: StageResult = StageResult.PENDING,
        context: StageResult = StageResult.PENDING,
        implementation: StageResult = StageResult.PENDING,
        verification: StageResult = StageResult.PENDING,
        review: StageResult = StageResult.PENDING,
        repair: StageResult = StageResult.PENDING,
        candidate_head: str = "",
    ) -> LifecycleAdvance:
        """Advance one state from trusted evidence, or return a waiting decision.

        Context success must be supplied at both approval and dispatch. This
        driver does not build or validate context packets or launch a worker.
        Successful implementation and repair require a finished run whose
        recorded commit matches the caller's current trusted candidate head.
        Verification and review must also be recorded against that head and
        repair cycle. Review outcomes remain trusted caller inputs: the
        external role-aware acceptance gate is responsible for deriving them.
        """

        unit = self._orchestrator.get(unit_id)
        state = unit.state

        if state is WorkUnitState.TRIAGED:
            return self._transition(
                unit_id,
                WorkUnitState.SPECIFIED,
                timestamp=timestamp,
                event_key=event_key,
                reason="forge-managed work normalized for autonomous planning",
            )
        if state is WorkUnitState.SPECIFIED:
            if plan is StageResult.PASSED:
                return self._transition(
                    unit_id,
                    WorkUnitState.PLANNED,
                    timestamp=timestamp,
                    event_key=event_key,
                    reason="deterministic planning stage completed",
                )
            if plan is StageResult.FAILED:
                return self._transition(
                    unit_id,
                    WorkUnitState.BLOCKED,
                    timestamp=timestamp,
                    event_key=event_key,
                    reason="planning failed; autonomous progress stopped",
                )
            return self._waiting(unit_id, "waiting for planning result")
        if state in {WorkUnitState.PLANNED, WorkUnitState.APPROVED}:
            decision = evaluate_autonomy(AutonomyPhase.IMPLEMENTATION, autonomy)
            if not decision.allowed:
                return self._transition(
                    unit_id,
                    WorkUnitState.BLOCKED,
                    timestamp=timestamp,
                    event_key=event_key,
                    reason="; ".join(decision.reasons),
                )
            if context is StageResult.PENDING:
                return self._waiting(unit_id, "waiting for context preparation result")
            if context is not StageResult.PASSED:
                return self._transition(
                    unit_id,
                    WorkUnitState.BLOCKED,
                    timestamp=timestamp,
                    event_key=event_key,
                    reason="context preparation did not pass; autonomous progress stopped",
                )
            if state is WorkUnitState.PLANNED:
                return self._transition(
                    unit_id,
                    WorkUnitState.APPROVED,
                    timestamp=timestamp,
                    event_key=event_key,
                    reason="context preparation and autonomous implementation policy gates passed",
                )
            return self._transition(
                unit_id,
                WorkUnitState.DISPATCHED,
                timestamp=timestamp,
                event_key=event_key,
                reason="implementation dispatch authorized by context and current policy",
            )
        if state is WorkUnitState.DISPATCHED:
            # The execution adapter must use Orchestrator.start_run to record
            # the start and enforce concurrency before entering IMPLEMENTING.
            return self._waiting(unit_id, "waiting for recorded implementation worker start")
        if state is WorkUnitState.IMPLEMENTING:
            if implementation in {StageResult.PASSED, StageResult.FAILED} and not (
                self._worker_outcome_matches(
                    unit_id, "implementation", implementation, candidate_head
                )
            ):
                return self._waiting(unit_id, "waiting for matching recorded implementation result")
            if implementation is StageResult.PASSED:
                return self._transition(
                    unit_id,
                    WorkUnitState.VERIFYING,
                    timestamp=timestamp,
                    event_key=event_key,
                    reason="implementation completed; deterministic verification required",
                )
            if implementation is StageResult.FAILED:
                return self._transition(
                    unit_id,
                    WorkUnitState.FAILED,
                    timestamp=timestamp,
                    event_key=event_key,
                    reason="implementation failed",
                )
            return self._waiting(unit_id, "waiting for implementation result")
        if state in {WorkUnitState.VERIFYING, WorkUnitState.RE_REVIEWING}:
            if verification in {StageResult.PASSED, StageResult.FAILED} and not (
                self._candidate_stage_matches(unit_id, "verification", verification, candidate_head)
            ):
                return self._waiting(unit_id, "waiting for matching recorded verification")
            if state is WorkUnitState.VERIFYING and verification is StageResult.PASSED:
                return self._transition(
                    unit_id,
                    WorkUnitState.REVIEWING,
                    timestamp=timestamp,
                    event_key=event_key,
                    reason="deterministic verification passed",
                )
            if verification is StageResult.FAILED:
                if unit.repair_count >= self._orchestrator.max_repair_cycles:
                    return self._transition(
                        unit_id,
                        WorkUnitState.BLOCKED,
                        timestamp=timestamp,
                        event_key=event_key,
                        reason="deterministic verification failed; repair budget exhausted",
                    )
                return self._transition(
                    unit_id,
                    WorkUnitState.REPAIR_NEEDED,
                    timestamp=timestamp,
                    event_key=event_key,
                    reason="deterministic verification failed; bounded repair required",
                )
            if state is WorkUnitState.VERIFYING:
                return self._waiting(unit_id, "waiting for deterministic verification")
        if state in {WorkUnitState.REVIEWING, WorkUnitState.RE_REVIEWING}:
            if review is not StageResult.PENDING and not self._candidate_stage_matches(
                unit_id, "review", review, candidate_head
            ):
                return self._waiting(unit_id, "waiting for matching verified independent review")
            if review is StageResult.PASSED:
                return self._transition(
                    unit_id,
                    WorkUnitState.READY_FOR_HUMAN_MERGE,
                    timestamp=timestamp,
                    event_key=event_key,
                    reason="independent review approved exact verified change",
                )
            if review is StageResult.CHANGES_REQUESTED:
                if unit.repair_count >= self._orchestrator.max_repair_cycles:
                    return self._transition(
                        unit_id,
                        WorkUnitState.BLOCKED,
                        timestamp=timestamp,
                        event_key=event_key,
                        reason="independent review requested changes; repair budget exhausted",
                    )
                return self._transition(
                    unit_id,
                    WorkUnitState.REPAIR_NEEDED,
                    timestamp=timestamp,
                    event_key=event_key,
                    reason="independent review requested bounded repair",
                )
            if review is StageResult.FAILED:
                return self._transition(
                    unit_id,
                    WorkUnitState.FAILED,
                    timestamp=timestamp,
                    event_key=event_key,
                    reason="independent review execution failed",
                )
            return self._waiting(unit_id, "waiting for independent review")
        if state is WorkUnitState.REPAIR_NEEDED:
            # start_run enforces the repair budget and records the cycle.
            return self._waiting(unit_id, "waiting for recorded repair worker start")
        if state is WorkUnitState.REPAIRING:
            if repair in {StageResult.PASSED, StageResult.FAILED} and not (
                self._worker_outcome_matches(unit_id, "repair", repair, candidate_head)
            ):
                return self._waiting(unit_id, "waiting for matching recorded repair result")
            if repair is StageResult.PASSED:
                return self._transition(
                    unit_id,
                    WorkUnitState.RE_REVIEWING,
                    timestamp=timestamp,
                    event_key=event_key,
                    reason="repair completed; independent re-review required",
                )
            if repair is StageResult.FAILED:
                return self._transition(
                    unit_id,
                    WorkUnitState.FAILED,
                    timestamp=timestamp,
                    event_key=event_key,
                    reason="bounded repair failed",
                )
            return self._waiting(unit_id, "waiting for bounded repair")
        if state is WorkUnitState.READY_FOR_HUMAN_MERGE:
            merge = evaluate_autonomy(AutonomyPhase.MERGE, autonomy)
            if merge.allowed:
                return self._waiting(
                    unit_id,
                    "merge policy gates passed; protected repository merge executor required",
                )
            return self._transition(
                unit_id,
                WorkUnitState.BLOCKED,
                timestamp=timestamp,
                event_key=event_key,
                reason="; ".join(merge.reasons),
            )

        return self._waiting(unit_id, f"no autonomous transition from {state.value}")
