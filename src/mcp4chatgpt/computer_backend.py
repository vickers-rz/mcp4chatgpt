"""Owned, serial macOS helper process for native computer operations."""
from __future__ import annotations

import atexit
import hashlib
import json
import os
import platform
import plistlib
import re
import selectors
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any


IO_TIMEOUT = 30.0
MAX_LINE = 12 * 1024 * 1024
SNAPSHOT_TTL = 45.0
HELPER_APP_NAME = "MCP4ChatGPT Computer Use"
HELPER_BUNDLE_ID = "uk.runzhe.mcp4chatgpt.computeruse"
HELPER_EXECUTABLE = "mcp4chatgpt-computer-use"
_lock = threading.RLock()
_process: subprocess.Popen[bytes] | None = None
_in_flight = 0
_last_activity_at = 0.0
_last_snapshot_at = 0.0


class ComputerBackendError(RuntimeError):
    def __init__(self, code: str, effect: str = "not_started") -> None:
        self.code = code
        self.effect = effect
        super().__init__(code)


def _source() -> Path:
    return Path(__file__).resolve().parent / "native" / "ComputerUseHelper.swift"


SIGNING_METADATA_VERSION = 1
_IDENTITY_LINE = re.compile(r'^\s*\d+\)\s+([0-9A-F]{40})\s+"([^"]+)"', re.MULTILINE)





@dataclass(frozen=True)
class _CodeSignIdentity:
    fingerprint: str
    name: str


@dataclass(frozen=True)
class _CodeSignature:
    authority: str
    team_identifier: str
    fingerprint: str
    certificate_trusted: bool


def _valid_codesign_identities() -> list[_CodeSignIdentity]:
    try:
        found = subprocess.run(
            ["security", "find-identity", "-v", "-p", "codesigning"],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise ComputerBackendError("helper_codesign_identity_lookup_failed") from exc

    return [
        _CodeSignIdentity(fingerprint=match.group(1), name=match.group(2))
        for match in _IDENTITY_LINE.finditer(found)
        if match.group(2).startswith(("Apple Development:", "Developer ID Application:"))
    ]


def _signature_details(app: Path) -> _CodeSignature | None:
    """Read the embedded leaf certificate and evaluate its code-signing trust."""
    try:
        result = subprocess.run(
            ["codesign", "--display", "--verbose=4", str(app)],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    output = f"{result.stderr}\n{result.stdout}"
    authority = re.search(r"^Authority=(.+)$", output, re.MULTILINE)
    team = re.search(r"^TeamIdentifier=([A-Z0-9]+)$", output, re.MULTILINE)
    if not authority or not team:
        return None

    try:
        with tempfile.TemporaryDirectory(prefix="mcp4chatgpt-codesign-") as temp_dir:
            prefix = Path(temp_dir) / "embedded-cert"
            extracted = subprocess.run(
                ["codesign", "--display", f"--extract-certificates={prefix}", str(app)],
                check=False,
                capture_output=True,
                text=True,
                timeout=20,
            )
            leaf_certificate = Path(f"{prefix}0")
            if extracted.returncode != 0 or not leaf_certificate.is_file():
                return None
            fingerprint_result = subprocess.run(
                [
                    "/usr/bin/openssl", "x509", "-inform", "DER", "-in", str(leaf_certificate),
                    "-noout", "-fingerprint", "-sha1",
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )
            fingerprint_match = re.search(
                r"SHA1 Fingerprint=([0-9A-F:]{40,})",
                fingerprint_result.stdout,
                re.IGNORECASE,
            )
            if fingerprint_result.returncode != 0 or not fingerprint_match:
                return None
            fingerprint = fingerprint_match.group(1).replace(":", "").upper()
            trust_result = subprocess.run(
                [
                    "/usr/bin/security", "verify-cert", "-c", str(leaf_certificate),
                    "-p", "codeSign", "-R", "ocsp", "-R", "require",
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=60,
            )
            return _CodeSignature(
                authority=authority.group(1).strip(),
                team_identifier=team.group(1),
                fingerprint=fingerprint,
                certificate_trusted=trust_result.returncode == 0,
            )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _identity_team_identifier(identity: _CodeSignIdentity) -> str | None:
    """Resolve the certificate OU (the actual Team ID), matched by leaf SHA-1."""
    try:
        found = subprocess.run(
            ["security", "find-certificate", "-a", "-c", identity.name, "-p"],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if found.returncode != 0:
        return None

    certificates = re.findall(
        r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----",
        found.stdout,
        re.DOTALL,
    )
    for certificate in certificates:
        try:
            with tempfile.TemporaryDirectory(prefix="mcp4chatgpt-identity-") as temp_dir:
                cert_path = Path(temp_dir) / "identity.pem"
                cert_path.write_text(certificate + "\n", encoding="ascii")
                details = subprocess.run(
                    [
                        "/usr/bin/openssl", "x509", "-inform", "PEM", "-in", str(cert_path),
                        "-noout", "-fingerprint", "-sha1", "-subject",
                    ],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
        except (OSError, UnicodeError, subprocess.TimeoutExpired):
            continue
        if details.returncode != 0:
            continue
        fingerprint = re.search(
            r"SHA1 Fingerprint=([0-9A-F:]{40,})",
            details.stdout,
            re.IGNORECASE,
        )
        subject = re.search(r"^subject\s*=\s*(.+)$", details.stdout, re.MULTILINE)
        if not fingerprint or not subject:
            continue
        actual_fingerprint = fingerprint.group(1).replace(":", "").upper()
        if actual_fingerprint != identity.fingerprint.upper():
            continue
        team = re.search(r"(?:^|/)OU=([A-Z0-9]{10})(?:/|$)", subject.group(1))
        return team.group(1) if team else None
    return None


def _codesign_identity(app: Path | None = None) -> _CodeSignIdentity:
    """Choose a currently valid identity without silently changing the app's team."""
    identities = _valid_codesign_identities()
    explicit = os.environ.get("MCP_COMPUTER_CODESIGN_IDENTITY", "").strip()
    if explicit:
        matches = [
            identity for identity in identities
            if identity.fingerprint.casefold() == explicit.casefold() or identity.name == explicit
        ]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise ComputerBackendError("helper_codesign_identity_not_valid")
        raise ComputerBackendError("helper_codesign_identity_ambiguous")

    previous = _signature_details(app) if app is not None and app.exists() and not app.is_symlink() else None
    if previous is not None:
        matches = [identity for identity in identities if identity.name == previous.authority]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            # Do not silently switch to a different Apple Developer identity: the
            # bundle ID + Team ID form part of the macOS TCC code identity.
            raise ComputerBackendError("helper_codesign_identity_rotation_requires_explicit_selection")
        raise ComputerBackendError("helper_codesign_identity_ambiguous")

    if len(identities) == 1:
        return identities[0]
    if not identities:
        raise ComputerBackendError("helper_codesign_identity_unavailable")
    raise ComputerBackendError("helper_codesign_identity_ambiguous")


def _codesign_app(app: Path, identity: _CodeSignIdentity) -> None:
    try:
        subprocess.run(
            ["codesign", "--force", "--sign", identity.fingerprint, "--timestamp=none", str(app)],
            check=True,
            capture_output=True,
            timeout=60,
        )
    except subprocess.TimeoutExpired as exc:
        raise ComputerBackendError("helper_codesign_timeout") from exc
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ComputerBackendError("helper_codesign_failed") from exc


def _codesign_verify(app: Path) -> bool:
    """Verify the sealed code resources independently from certificate trust."""
    try:
        result = subprocess.run(
            ["codesign", "--verify", "--strict", "--verbose=2", str(app)],
            check=False,
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _gatekeeper_assess(app: Path) -> bool:
    try:
        result = subprocess.run(
            ["/usr/sbin/spctl", "--assess", "--type", "execute", "--verbose=4", str(app)],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _has_quarantine(app: Path, binary: Path) -> bool:
    for path in (app, binary):
        try:
            result = subprocess.run(
                ["/usr/bin/xattr", "-p", "com.apple.quarantine", str(path)],
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            # An inability to inspect quarantine state must not be treated as safe.
            return True
        if result.returncode == 0:
            return True
        if result.returncode != 1:
            return True
    return False


def _gatekeeper_policy_allows(app: Path, binary: Path, identity: _CodeSignIdentity) -> bool:
    if _gatekeeper_assess(app):
        return True
    # Apple Development identities are for local development, not distribution.
    # Gatekeeper's distribution assessment rejects a non-notarized development
    # build even when its signature and certificate chain are valid. Such a helper
    # is only accepted from our private, non-quarantined per-user build cache.
    if identity.name.startswith("Apple Development:"):
        return not _has_quarantine(app, binary)
    # Developer ID builds must satisfy Gatekeeper (including notarization policy).
    return False


def _cache_is_valid(
    app: Path,
    binary: Path,
    source_stamp: Path,
    signing_stamp: Path,
    digest: str,
    identity: _CodeSignIdentity,
) -> bool:
    if app.is_symlink() or not app.is_dir() or binary.is_symlink():
        return False
    if not binary.is_file() or source_stamp.is_symlink() or signing_stamp.is_symlink():
        return False
    try:
        if source_stamp.read_text(encoding="utf-8").strip() != digest:
            return False
        metadata = json.loads(signing_stamp.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return False
    if not isinstance(metadata, dict):
        return False
    if metadata.get("schema_version") != SIGNING_METADATA_VERSION:
        return False
    if metadata.get("source_sha256") != digest:
        return False
    if metadata.get("identity_sha1") != identity.fingerprint:
        return False
    if metadata.get("identity_name") != identity.name:
        return False
    expected_team = _identity_team_identifier(identity)
    if expected_team is not None and metadata.get("team_identifier") != expected_team:
        return False
    if metadata.get("architecture") != platform.machine().lower():
        return False
    signature = _signature_details(app)
    if signature is None:
        return False
    if signature.authority != identity.name:
        return False
    if signature.fingerprint != identity.fingerprint:
        return False
    if not signature.certificate_trusted:
        return False
    if signature.team_identifier != metadata.get("team_identifier"):
        return False
    if expected_team is not None and signature.team_identifier != expected_team:
        return False
    if not _codesign_verify(app):
        return False
    return _gatekeeper_policy_allows(app, binary, identity)


def _binary() -> Path:
    source = _source()
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    root = Path.home() / "Library" / "Application Support" / "MCP4ChatGPT" / "ComputerUse"
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    root_stat = root.lstat()
    if root.is_symlink() or root_stat.st_uid != os.getuid() or root_stat.st_mode & 0o077:
        raise ComputerBackendError("helper_cache_permissions_invalid")

    app = root / f"{HELPER_APP_NAME}.app"
    binary = app / "Contents" / "MacOS" / HELPER_EXECUTABLE
    resources = app / "Contents" / "Resources"
    source_stamp = resources / "source.sha256"
    signing_stamp = resources / "signing.json"
    if app.is_symlink():
        raise ComputerBackendError("helper_cache_bundle_permissions_invalid")
    if binary.exists():
        binary_stat = binary.lstat()
        if binary.is_symlink() or not binary.is_file() or binary_stat.st_uid != os.getuid() or binary_stat.st_mode & 0o022:
            raise ComputerBackendError("helper_binary_permissions_invalid")
    previous_signature = _signature_details(app) if app.exists() else None
    identity = _codesign_identity(app if app.exists() else None)
    if _cache_is_valid(app, binary, source_stamp, signing_stamp, digest, identity):
        return binary

    candidate = root / f".{HELPER_APP_NAME}-{uuid.uuid4().hex}.app"
    backup = root / f".{HELPER_APP_NAME}-{uuid.uuid4().hex}.old"
    contents = candidate / "Contents"
    macos = contents / "MacOS"
    candidate_resources = contents / "Resources"
    candidate_binary = macos / HELPER_EXECUTABLE
    try:
        macos.mkdir(parents=True, mode=0o755)
        candidate_resources.mkdir(parents=True, mode=0o755)
        with (contents / "Info.plist").open("wb") as handle:
            plistlib.dump(
                {
                    "CFBundleDevelopmentRegion": "en",
                    "CFBundleExecutable": HELPER_EXECUTABLE,
                    "CFBundleIdentifier": HELPER_BUNDLE_ID,
                    "CFBundleInfoDictionaryVersion": "6.0",
                    "CFBundleName": HELPER_APP_NAME,
                    "CFBundlePackageType": "APPL",
                    "CFBundleShortVersionString": "1.0",
                    "CFBundleVersion": "1",
                    "LSUIElement": True,
                },
                handle,
            )
        try:
            subprocess.run(
                [
                    "xcrun",
                    "swiftc",
                    "-O",
                    "-target",
                    "arm64-apple-macosx14.0" if platform.machine() == "arm64" else "x86_64-apple-macosx14.0",
                    str(source),
                    "-o",
                    str(candidate_binary),
                ],
                check=True,
                capture_output=True,
                timeout=120,
            )
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            raise ComputerBackendError("helper_compile_failed") from exc
        candidate_binary.chmod(0o755)
        (candidate_resources / "source.sha256").write_text(digest + "\n", encoding="utf-8")
        _codesign_app(candidate, identity)
        signature = _signature_details(candidate)
        if (
            signature is None
            or signature.authority != identity.name
            or signature.fingerprint != identity.fingerprint
        ):
            raise ComputerBackendError("helper_codesign_identity_mismatch")
        if not signature.certificate_trusted:
            raise ComputerBackendError("helper_codesign_certificate_untrusted")
        expected_team = _identity_team_identifier(identity)
        if expected_team is not None and signature.team_identifier != expected_team:
            raise ComputerBackendError("helper_codesign_team_mismatch")
        if previous_signature is not None and signature.team_identifier != previous_signature.team_identifier:
            raise ComputerBackendError("helper_codesign_team_mismatch")

        signing_metadata = {
            "schema_version": SIGNING_METADATA_VERSION,
            "source_sha256": digest,
            "identity_sha1": identity.fingerprint,
            "identity_name": identity.name,
            "team_identifier": signature.team_identifier,
            "architecture": platform.machine().lower(),
        }
        (candidate_resources / "signing.json").write_text(
            json.dumps(signing_metadata, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        # The metadata is part of the signed bundle, so seal it after writing.
        _codesign_app(candidate, identity)
        if not _codesign_verify(candidate):
            raise ComputerBackendError("helper_signature_verification_failed")
        if not _gatekeeper_policy_allows(candidate, candidate_binary, identity):
            raise ComputerBackendError("helper_gatekeeper_assessment_failed")
        verified_signature = _signature_details(candidate)
        if (
            verified_signature is None
            or verified_signature.authority != identity.name
            or verified_signature.fingerprint != identity.fingerprint
            or not verified_signature.certificate_trusted
            or verified_signature.team_identifier != signature.team_identifier
        ):
            raise ComputerBackendError("helper_codesign_identity_mismatch")

        if app.exists():
            app.replace(backup)
        candidate.replace(app)
        shutil.rmtree(backup, ignore_errors=True)
    except ComputerBackendError:
        if backup.exists() and not app.exists():
            backup.replace(app)
        raise
    except OSError as exc:
        if backup.exists() and not app.exists():
            backup.replace(app)
        raise ComputerBackendError("helper_install_failed") from exc
    finally:
        shutil.rmtree(candidate, ignore_errors=True)
        if app.exists():
            shutil.rmtree(backup, ignore_errors=True)
    return binary


def is_running() -> bool:
    return _process is not None and _process.poll() is None


def stop() -> None:
    global _process, _last_activity_at, _last_snapshot_at
    with _lock:
        proc, _process = _process, None
        _last_activity_at = 0.0
        _last_snapshot_at = 0.0
        if proc is None:
            return
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3)
        for stream in (proc.stdin, proc.stdout):
            if stream:
                stream.close()


def stop_if_idle(idle_seconds: float = 120.0) -> bool:
    """Stop the owned helper only when idle and past the 45s snapshot TTL."""
    if idle_seconds <= 0 or not _lock.acquire(blocking=False):
        return False
    try:
        if _in_flight > 0:
            return False
        if _process is None or _process.poll() is not None:
            if _process is not None:
                stop()
            return False
        now = time.monotonic()
        effective_idle = max(idle_seconds, SNAPSHOT_TTL)
        if _last_activity_at > 0 and (now - _last_activity_at) < effective_idle:
            return False
        if _last_snapshot_at > 0 and (now - _last_snapshot_at) < SNAPSHOT_TTL:
            return False
        stop()
        return True
    finally:
        _lock.release()


atexit.register(stop)


def call(operation: str, args: dict[str, Any], *, effectful: bool = False) -> dict[str, Any]:
    """Bound both write and read; never replay an uncertain dispatched operation."""
    global _process, _in_flight, _last_activity_at, _last_snapshot_at
    if platform.system() != "Darwin":
        raise ComputerBackendError("unsupported_platform")
    request_id = uuid.uuid4().hex
    payload = json.dumps({"request_id": request_id, "operation": operation, "args": args}, ensure_ascii=False).encode() + b"\n"
    if len(payload) > 100_000:
        raise ComputerBackendError("request_too_large")
    if not _lock.acquire(timeout=IO_TIMEOUT):
        raise ComputerBackendError("helper_busy")
    _in_flight += 1
    dispatched = False

    def failure(code: str) -> ComputerBackendError:
        stop()
        return ComputerBackendError(code, "outcome_unknown" if effectful and dispatched else "not_started")

    try:
        if _process is None or _process.poll() is not None:
            stop()
            try:
                _process = subprocess.Popen([str(_binary())], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
            except OSError as exc:
                raise ComputerBackendError("helper_start_failed") from exc
        proc = _process
        assert proc.stdin is not None and proc.stdout is not None
        deadline = time.monotonic() + IO_TIMEOUT
        chunks = bytearray()
        try:
            os.set_blocking(proc.stdin.fileno(), False)
            os.set_blocking(proc.stdout.fileno(), False)
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdin, selectors.EVENT_WRITE)
                sent = 0
                while sent < len(payload):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise failure("helper_timeout")
                    try:
                        # Even a failed write can be partial: classify conservatively.
                        dispatched = True
                        count = os.write(proc.stdin.fileno(), payload[sent:])
                    except BlockingIOError:
                        continue
                    if count <= 0:
                        raise failure("helper_disconnected")
                    sent += count
                selector.unregister(proc.stdin)
                selector.register(proc.stdout, selectors.EVENT_READ)
                while b"\n" not in chunks:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise failure("helper_timeout")
                    try:
                        part = os.read(proc.stdout.fileno(), 65536)
                    except BlockingIOError:
                        continue
                    if not part:
                        raise failure("helper_protocol_error")
                    chunks.extend(part)
                    if len(chunks) > MAX_LINE:
                        raise failure("helper_protocol_error")
        except OSError as exc:
            raise failure("helper_disconnected") from exc
        if not chunks.endswith(b"\n"):
            raise failure("helper_protocol_error")
        try:
            response = json.loads(chunks)
        except (ValueError, UnicodeError) as exc:
            raise failure("helper_protocol_error") from exc
        if not isinstance(response, dict) or response.get("request_id") != request_id:
            raise failure("helper_protocol_error")
        if response.get("ok") is False:
            effect = response.get("effect")
            error = response.get("error")
            # Only the helper's explicit, well-formed failure is a no-effect proof.
            if effect not in {"not_started", "outcome_unknown"} or not isinstance(error, str) or not re.fullmatch(r"[a-z0-9_]{1,100}", error):
                raise failure("helper_protocol_error")
            raise ComputerBackendError(error, effect)
        if response.get("ok") is not True or not isinstance(response.get("result"), dict):
            raise failure("helper_protocol_error")
        result = response["result"]
        if (
            operation in {"get_state", "screenshot", "screenshot_display", "list_windows", "select_window_background"}
            or "snapshot_id" in result
            or "display_snapshot_id" in result
            or "windows" in result
        ):
            _last_snapshot_at = time.monotonic()
        return result
    finally:
        _in_flight -= 1
        _last_activity_at = time.monotonic()
        _lock.release()
