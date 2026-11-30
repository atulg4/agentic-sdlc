"""Build a deterministic, issue-revision-bound plan without dispatching work.

This is a serialization contract, not an authorization decision. A trusted
caller must still check the live request, approvals, dependencies, policy,
lease and provider capacity before any execution or publication.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from typing import Any

from .orchestration import Orchestrator
from .policy import ProjectPolicy
from .work_graph import WorkGraphError, WorkUnitSpec, validate_graph

_STAGES = ("context", "implement", "verify", "review")
_REQUEST_DIGEST = re.compile(r"[0-9a-f]{64}")


def build_factory_plan(
    policy: ProjectPolicy,
    units: Sequence[WorkUnitSpec],
    *,
    issue_number: int,
    request_digest: str,
) -> dict[str, Any]:
    """Serialize an existing validated DAG in stable topological order."""
    if type(issue_number) is not int or issue_number < 1:
        raise WorkGraphError("issue number must be a positive integer")
    if not isinstance(request_digest, str) or not _REQUEST_DIGEST.fullmatch(request_digest):
        raise WorkGraphError("request digest must be a lowercase SHA-256 hex digest")

    graph = validate_graph(units, policy)
    document = {
        "schemaVersion": 1,
        "projectId": policy.project_id,
        "issueNumber": issue_number,
        "requestDigest": request_digest,
        "order": list(graph.order),
        "units": [
            {**graph.get(unit_id).as_dict(), "stages": list(_STAGES)} for unit_id in graph.order
        ],
    }
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return {**document, "planDigest": hashlib.sha256(canonical.encode("utf-8")).hexdigest()}


def default_factory_plan(
    policy: ProjectPolicy,
    *,
    issue_number: int,
    request_digest: str,
    mission_id: str,
    mission_version: str,
    write_paths: tuple[str, ...],
) -> dict[str, Any]:
    """Plan one implementation unit using the caller's explicit write scope."""
    if not write_paths or any(not path.strip() for path in write_paths):
        raise WorkGraphError("default implementation plan requires an explicit write scope")
    unit = WorkUnitSpec(
        unit_id="implement",
        mission_id=mission_id,
        mission_version=mission_version,
        output_artifact="patch",
        write_paths=write_paths,
    )
    return build_factory_plan(
        policy, (unit,), issue_number=issue_number, request_digest=request_digest
    )


def expand_factory_plan(
    engine: Orchestrator,
    policy: ProjectPolicy,
    plan: dict[str, Any],
    *,
    timestamp: str,
) -> dict[str, str]:
    """Revalidate a serialized plan and create intake units, never dispatch.

    The caller must supply trusted policy and separately authorize the live
    request and its revision before advancing any created unit.
    """
    string_fields = {
        "unitId": "unit_id",
        "missionId": "mission_id",
        "missionVersion": "mission_version",
        "outputArtifact": "output_artifact",
        "concurrencyGroup": "concurrency_group",
        "composition": "composition",
        "provider": "provider",
    }
    list_fields = {
        "dependsOn": "depends_on",
        "ownedPaths": "owned_paths",
        "readPaths": "read_paths",
        "writePaths": "write_paths",
        "sharedResources": "shared_resources",
        "verificationGates": "verification_gates",
    }
    int_fields = {
        "timeoutSeconds": "timeout_seconds",
        "maxRetries": "max_retries",
        "maxTokens": "max_tokens",
    }
    if not isinstance(plan, dict) or not isinstance(plan.get("units"), list):
        raise WorkGraphError("invalid factory plan")
    specs = []
    for raw in plan["units"]:
        if not isinstance(raw, dict):
            raise WorkGraphError("invalid factory plan unit")
        fields: dict[str, Any] = {}
        for key, name in string_fields.items():
            if not isinstance(raw.get(key), str):
                raise WorkGraphError(f"invalid factory plan field: {key}")
            fields[name] = raw[key]
        for key, name in list_fields.items():
            values = raw.get(key)
            if not isinstance(values, list) or any(not isinstance(v, str) for v in values):
                raise WorkGraphError(f"invalid factory plan field: {key}")
            fields[name] = tuple(values)
        for key, name in int_fields.items():
            if type(raw.get(key)) is not int:
                raise WorkGraphError(f"invalid factory plan field: {key}")
            fields[name] = raw[key]
        specs.append(WorkUnitSpec(**fields))

    expected = build_factory_plan(
        policy,
        specs,
        issue_number=plan.get("issueNumber"),
        request_digest=plan.get("requestDigest"),
    )

    # Compare canonical bytes rather than Python equality (True == 1).
    def canonical(value: dict[str, Any]) -> str:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)

    try:
        matches = canonical(plan) == canonical(expected)
    except (TypeError, ValueError) as exc:
        raise WorkGraphError("invalid factory plan serialization") from exc
    if not matches:
        raise WorkGraphError("factory plan identity, schema or digest mismatch")

    prefix = f"factory:{expected['issueNumber']}:{expected['planDigest']}"
    ids = {key: f"{prefix}:{key}" for key in expected["order"]}
    existing = engine.as_dict()["units"]
    pending = []
    for spec in specs:
        unit_id = ids[spec.unit_id]
        event_key = f"{unit_id}:create"
        group = spec.concurrency_group or unit_id
        dependencies = tuple(ids[key] for key in spec.depends_on)
        # create_unit alone silently accepts duplicate IDs or event keys.
        # Check every collision before creating even the first new unit.
        for other_id, other in existing.items():
            if other_id != unit_id and event_key in other["eventKeys"]:
                raise WorkGraphError("factory plan creation event collision")
        if unit_id in existing:
            current = existing[unit_id]
            if (
                event_key not in current["eventKeys"]
                or current["concurrencyGroup"] != group
                or current["dependsOn"] != list(dependencies)
            ):
                raise WorkGraphError("conflicting existing factory plan unit")
        else:
            pending.append((unit_id, event_key, group, dependencies))

    for unit_id, event_key, group, dependencies in pending:
        engine.create_unit(
            unit_id,
            event_key=event_key,
            timestamp=timestamp,
            concurrency_group=group,
            depends_on=dependencies,
        )
    return ids
