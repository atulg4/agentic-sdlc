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
            {**graph.get(unit_id).as_dict(), "stages": list(_STAGES)}
            for unit_id in graph.order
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
