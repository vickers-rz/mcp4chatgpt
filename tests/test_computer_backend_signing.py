"""Signing identity selection and native-helper cache validation."""
import json
import subprocess

import pytest

from mcp4chatgpt import computer_backend as backend


IDENTITY_A = backend._CodeSignIdentity(
    fingerprint="A" * 40,
    name="Apple Development: first@example.com (TEAMAAAAAA)",
)
IDENTITY_B = backend._CodeSignIdentity(
    fingerprint="B" * 40,
    name="Apple Development: second@example.com (TEAMBBBBBB)",
)


def test_valid_codesign_identities_parses_only_supported_valid_identities(monkeypatch):
    output = (
        f'  1) {IDENTITY_A.fingerprint} "{IDENTITY_A.name}"\n'
        f'  2) {IDENTITY_B.fingerprint} "{IDENTITY_B.name}"\n'
        f'  3) {"C" * 40} "Mac Developer: Legacy Identity"\n'
        "     2 valid identities found\n"
    )
    monkeypatch.setattr(
        backend.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, stdout=output, stderr=""),
    )

    assert backend._valid_codesign_identities() == [IDENTITY_A, IDENTITY_B]


def test_codesign_identity_preserves_existing_authority(monkeypatch, tmp_path):
    monkeypatch.delenv("MCP_COMPUTER_CODESIGN_IDENTITY", raising=False)
    monkeypatch.setattr(backend, "_valid_codesign_identities", lambda: [IDENTITY_A, IDENTITY_B])
    (tmp_path / "existing.app").mkdir()
    monkeypatch.setattr(
        backend,
        "_signature_details",
        lambda app: backend._CodeSignature(
            authority=IDENTITY_B.name,
            team_identifier="TEAMBBBBBB",
            fingerprint=IDENTITY_B.fingerprint,
            certificate_trusted=True,
        ),
    )

    assert backend._codesign_identity(tmp_path / "existing.app") == IDENTITY_B


def test_codesign_identity_accepts_explicit_sha1_fingerprint(monkeypatch):
    monkeypatch.setenv("MCP_COMPUTER_CODESIGN_IDENTITY", IDENTITY_B.fingerprint.lower())
    monkeypatch.setattr(backend, "_valid_codesign_identities", lambda: [IDENTITY_A, IDENTITY_B])

    assert backend._codesign_identity() == IDENTITY_B


def test_codesign_identity_rejects_explicit_invalid_or_revoked_identity(monkeypatch):
    monkeypatch.setenv("MCP_COMPUTER_CODESIGN_IDENTITY", "D" * 40)
    monkeypatch.setattr(backend, "_valid_codesign_identities", lambda: [IDENTITY_A, IDENTITY_B])

    with pytest.raises(backend.ComputerBackendError) as error:
        backend._codesign_identity()

    assert error.value.code == "helper_codesign_identity_not_valid"


def test_codesign_identity_fails_closed_when_multiple_identities_are_ambiguous(monkeypatch):
    monkeypatch.delenv("MCP_COMPUTER_CODESIGN_IDENTITY", raising=False)
    monkeypatch.setattr(backend, "_valid_codesign_identities", lambda: [IDENTITY_A, IDENTITY_B])

    with pytest.raises(backend.ComputerBackendError) as error:
        backend._codesign_identity()

    assert error.value.code == "helper_codesign_identity_ambiguous"


def test_codesign_identity_does_not_silently_switch_team(monkeypatch, tmp_path):
    monkeypatch.delenv("MCP_COMPUTER_CODESIGN_IDENTITY", raising=False)
    monkeypatch.setattr(backend, "_valid_codesign_identities", lambda: [IDENTITY_A])
    (tmp_path / "existing.app").mkdir()
    monkeypatch.setattr(
        backend,
        "_signature_details",
        lambda app: backend._CodeSignature(
            authority=IDENTITY_B.name,
            team_identifier="TEAMBBBBBB",
            fingerprint=IDENTITY_B.fingerprint,
            certificate_trusted=True,
        ),
    )

    with pytest.raises(backend.ComputerBackendError) as error:
        backend._codesign_identity(tmp_path / "existing.app")

    assert error.value.code == "helper_codesign_identity_rotation_requires_explicit_selection"


def _make_cached_app(tmp_path, identity=IDENTITY_B):
    app = tmp_path / "MCP4ChatGPT Computer Use.app"
    binary = app / "Contents" / "MacOS" / "mcp4chatgpt-computer-use"
    resources = app / "Contents" / "Resources"
    resources.mkdir(parents=True)
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_bytes(b"test helper executable")
    digest = "f" * 64
    source_stamp = resources / "source.sha256"
    source_stamp.write_text(digest + "\n", encoding="utf-8")
    signing_stamp = resources / "signing.json"
    signing_stamp.write_text(
        json.dumps(
            {
                "schema_version": backend.SIGNING_METADATA_VERSION,
                "source_sha256": digest,
                "identity_sha1": identity.fingerprint,
                "identity_name": identity.name,
                "team_identifier": "TEAMBBBBBB",
                "architecture": backend.platform.machine().lower(),
            }
        ),
        encoding="utf-8",
    )
    return app, binary, source_stamp, signing_stamp, digest


def test_cache_rejects_bundle_signed_by_revoked_certificate(monkeypatch, tmp_path):
    app, binary, source_stamp, signing_stamp, digest = _make_cached_app(tmp_path)
    monkeypatch.setattr(
        backend,
        "_signature_details",
        lambda path: backend._CodeSignature(
            authority=IDENTITY_B.name,
            team_identifier="TEAMBBBBBB",
            fingerprint=IDENTITY_B.fingerprint,
            certificate_trusted=False,
        ),
    )
    monkeypatch.setattr(
        backend,
        "_codesign_verify",
        lambda path: pytest.fail("revoked certificate must fail before code-integrity acceptance"),
    )

    assert not backend._cache_is_valid(
        app, binary, source_stamp, signing_stamp, digest, IDENTITY_B
    )


def test_cache_accepts_only_verified_matching_identity(monkeypatch, tmp_path):
    app, binary, source_stamp, signing_stamp, digest = _make_cached_app(tmp_path)
    monkeypatch.setattr(
        backend,
        "_signature_details",
        lambda path: backend._CodeSignature(
            authority=IDENTITY_B.name,
            team_identifier="TEAMBBBBBB",
            fingerprint=IDENTITY_B.fingerprint,
            certificate_trusted=True,
        ),
    )
    verified = []
    monkeypatch.setattr(backend, "_codesign_verify", lambda path: verified.append(path) or True)

    assert backend._cache_is_valid(
        app, binary, source_stamp, signing_stamp, digest, IDENTITY_B
    )
    assert verified == [app]

    assert not backend._cache_is_valid(
        app, binary, source_stamp, signing_stamp, digest, IDENTITY_A
    )
    assert verified == [app]


def test_cache_rejects_same_common_name_with_old_leaf_fingerprint(monkeypatch, tmp_path):
    app, binary, source_stamp, signing_stamp, digest = _make_cached_app(tmp_path)
    monkeypatch.setattr(
        backend,
        "_signature_details",
        lambda path: backend._CodeSignature(
            authority=IDENTITY_B.name,
            team_identifier="TEAMBBBBBB",
            fingerprint="C" * 40,
            certificate_trusted=True,
        ),
    )

    assert not backend._cache_is_valid(
        app, binary, source_stamp, signing_stamp, digest, IDENTITY_B
    )


def test_gatekeeper_allows_only_nonquarantined_local_development_build(monkeypatch, tmp_path):
    app = tmp_path / "LocalHelper.app"
    binary = app / "Contents" / "MacOS" / "helper"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"helper")
    monkeypatch.setattr(backend, "_gatekeeper_assess", lambda path: False)
    monkeypatch.setattr(backend, "_has_quarantine", lambda app, binary: False)

    assert backend._gatekeeper_policy_allows(app, binary, IDENTITY_B)

    monkeypatch.setattr(backend, "_has_quarantine", lambda app, binary: True)
    assert not backend._gatekeeper_policy_allows(app, binary, IDENTITY_B)


def test_gatekeeper_rejection_blocks_developer_id_build(monkeypatch, tmp_path):
    app = tmp_path / "DistributionHelper.app"
    binary = app / "Contents" / "MacOS" / "helper"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"helper")
    developer_id = backend._CodeSignIdentity(
        fingerprint="E" * 40,
        name="Developer ID Application: Example (TEAMBBBBBB)",
    )
    monkeypatch.setattr(backend, "_gatekeeper_assess", lambda path: False)

    assert not backend._gatekeeper_policy_allows(app, binary, developer_id)


def test_identity_team_identifier_is_read_from_matching_certificate_ou(monkeypatch):
    pem = "-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----\n"
    outputs = iter(
        [
            subprocess.CompletedProcess(["security"], 0, stdout=pem, stderr=""),
            subprocess.CompletedProcess(
                ["openssl"],
                0,
                stdout=(
                    f"SHA1 Fingerprint={IDENTITY_B.fingerprint}\n"
                    "subject= /CN=Apple Development/OU=TEAMBBBBBB/O=Example"
                ),
                stderr="",
            ),
        ]
    )
    monkeypatch.setattr(backend.subprocess, "run", lambda *args, **kwargs: next(outputs))

    assert backend._identity_team_identifier(IDENTITY_B) == "TEAMBBBBBB"


def test_cache_rejects_team_identifier_mismatch(monkeypatch, tmp_path):
    app, binary, source_stamp, signing_stamp, digest = _make_cached_app(tmp_path)
    monkeypatch.setattr(
        backend,
        "_signature_details",
        lambda path: backend._CodeSignature(
            authority=IDENTITY_B.name,
            team_identifier="TEAMOTHER00",
            fingerprint=IDENTITY_B.fingerprint,
            certificate_trusted=True,
        ),
    )

    assert not backend._cache_is_valid(
        app, binary, source_stamp, signing_stamp, digest, IDENTITY_B
    )
