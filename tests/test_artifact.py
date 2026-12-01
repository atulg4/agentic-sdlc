from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from agentic_sdlc.artifact import (
    ArtifactError,
    create_manifest,
    verify_manifest,
    write_manifest,
)


def test_manifest_binds_patch_to_base_repository_and_request(tmp_path: Path) -> None:
    patch = tmp_path / "change.patch"
    manifest = tmp_path / "manifest.json"
    patch.write_bytes(b"diff --git a/a b/a\n")
    document = create_manifest(
        patch,
        base_sha="a" * 40,
        repository="owner/repository",
        request_number=17,
    )
    write_manifest(document, manifest)

    verified = verify_manifest(
        patch,
        manifest,
        expected_base_sha="a" * 40,
        expected_repository="owner/repository",
        expected_request_number=17,
    )
    assert verified["patchSha256"] == document["patchSha256"]


def test_manifest_rejects_changed_patch(tmp_path: Path) -> None:
    patch = tmp_path / "change.patch"
    manifest = tmp_path / "manifest.json"
    patch.write_bytes(b"original")
    write_manifest(
        create_manifest(
            patch,
            base_sha="b" * 40,
            repository="owner/repository",
            request_number=2,
        ),
        manifest,
    )
    patch.write_bytes(b"tampered")

    with pytest.raises(ArtifactError, match="patch manifest mismatch"):
        verify_manifest(patch, manifest)


def test_verify_manifest_rejects_self_consistent_empty_patch(tmp_path: Path) -> None:
    patch = tmp_path / "change.patch"
    manifest = tmp_path / "manifest.json"
    patch.write_bytes(b"")
    # An untrusted artifact can supply a matching hash and byte count without
    # using create_manifest. Verification must enforce the same nonempty rule.
    write_manifest(
        {
            "schemaVersion": 1,
            "baseSha": "a" * 40,
            "repository": "owner/repository",
            "requestNumber": 17,
            "patchBytes": 0,
            "patchSha256": hashlib.sha256(b"").hexdigest(),
        },
        manifest,
    )
    with pytest.raises(ArtifactError, match="patch artifact is empty"):
        verify_manifest(
            patch,
            manifest,
            expected_base_sha="a" * 40,
            expected_repository="owner/repository",
            expected_request_number=17,
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("schemaVersion", True),
        ("schemaVersion", 1.0),
        ("requestNumber", True),
        ("requestNumber", 1.0),
        ("patchBytes", True),
        ("patchBytes", 1.0),
    ],
)
def test_manifest_rejects_noncanonical_integer_fields(
    tmp_path: Path, field: str, value: bool | float
) -> None:
    patch = tmp_path / "change.patch"
    manifest = tmp_path / "manifest.json"
    patch.write_bytes(b"x")
    document = create_manifest(
        patch, base_sha="a" * 40, repository="owner/repository", request_number=1
    )
    document[field] = value
    write_manifest(document, manifest)

    with pytest.raises(ArtifactError):
        verify_manifest(
            patch,
            manifest,
            expected_base_sha="a" * 40,
            expected_repository="owner/repository",
            expected_request_number=1,
        )


@pytest.mark.parametrize("request_number", [True, 1.0])
def test_create_manifest_rejects_noninteger_request(
    tmp_path: Path, request_number: bool | float
) -> None:
    patch = tmp_path / "change.patch"
    patch.write_bytes(b"x")
    with pytest.raises(ArtifactError, match="request number"):
        create_manifest(
            patch,
            base_sha="a" * 40,
            repository="owner/repository",
            request_number=request_number,
        )
