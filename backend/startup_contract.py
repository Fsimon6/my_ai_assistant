# -*- coding: utf-8 -*-
"""A1 startup-readiness contract types.

Design status: A1_PROVISIONAL_DESIGN.

The original R7/R15 contract documents were not found in the searched roots.
This module therefore defines the minimal, reviewable contract boundary for the
A1 source scaffolding only. It does not implement Package B physical database
identity, SQLite connection binding, or Package E trust-root provisioning.

Security boundaries:
- ``DatabaseTargetDescriptor.fingerprint`` is an opaque contract fingerprint. It
  is not proof of a physical database identity.
- ``StartupAttestation`` is an opaque structure. Its presence does not prove that
  its signature, issuer, or trust root is valid.
- A1 validates structure and expected-value consistency only.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Optional
import re

__all__ = [
    "ReadinessStatus",
    "DatabaseTargetDescriptor",
    "DeploymentDescriptor",
    "StartupAttestation",
    "ExpectedStartupContext",
    "StartupReadinessResult",
    "StartupContractError",
    "StartupContractViolation",
    "StartupProviderUnavailable",
    "StartupProviderFailure",
    "StartupRefused",
]

_TOKEN_RE = re.compile(r"^[A-Za-z0-9._:-]{1,160}$")
_DIGEST_RE = re.compile(r"^[A-Za-z0-9._:-]{8,256}$")
_SIGNATURE_MAX_LENGTH = 8192


class StartupContractError(Exception):
    """Base exception for A1 startup contract failures."""


class StartupContractViolation(StartupContractError):
    """The provider returned a structurally invalid readiness result."""


class StartupProviderUnavailable(StartupContractError):
    """No Package B startup-readiness provider is available."""


class StartupProviderFailure(StartupContractError):
    """The Package B provider failed while producing readiness evidence."""


class StartupRefused(StartupContractError):
    """Fail-closed startup decision; the formal process must not continue."""


class ReadinessStatus(str, Enum):
    """Readiness status values accepted by the A1 contract."""

    READY = "ready"
    NOT_READY = "not_ready"


def _require_token(field_name: str, value: object, max_length: int = 160) -> str:
    if not isinstance(value, str):
        raise StartupContractViolation(f"{field_name} must be a string")
    text = value.strip()
    if not text or len(text) > max_length or not _TOKEN_RE.fullmatch(text):
        raise StartupContractViolation(f"{field_name} is not a safe token")
    return text


def _require_digest(field_name: str, value: object) -> str:
    if not isinstance(value, str):
        raise StartupContractViolation(f"{field_name} must be a string")
    text = value.strip()
    if not text or len(text) > 256 or not _DIGEST_RE.fullmatch(text):
        raise StartupContractViolation(f"{field_name} is not a safe digest token")
    return text


def _require_reason(value: object) -> str:
    if not isinstance(value, str):
        raise StartupContractViolation("reason must be a string")
    text = value.strip()
    if len(text) > 240:
        raise StartupContractViolation("reason is too long")
    if any(ch in text for ch in ("\x00", "\r", "\n")):
        raise StartupContractViolation("reason contains control characters")
    return text


@dataclass(frozen=True)
class DatabaseTargetDescriptor:
    """Sanitized, non-authoritative description of a database target.

    The fingerprint is suitable for contract matching only. It must not be used
    as proof that a SQLite file, connection, or physical file identity is
    correct.
    """

    fingerprint: str
    display_name: str = "database-target"

    def __post_init__(self) -> None:
        _require_digest("fingerprint", self.fingerprint)
        _require_token("display_name", self.display_name, max_length=120)


@dataclass(frozen=True)
class DeploymentDescriptor:
    """Expected deployment identity supplied by the deployment/trust boundary."""

    deployment_id: str
    environment: str
    worker_id: str

    def __post_init__(self) -> None:
        _require_token("deployment_id", self.deployment_id)
        _require_token("environment", self.environment)
        _require_token("worker_id", self.worker_id)


@dataclass(frozen=True)
class StartupAttestation:
    """Opaque attestation envelope.

    A1 only validates non-empty structure. It does not verify the signature,
    issuer, trust root, or whether Package B actually produced the evidence.

    ``payload_digest`` is an A1 provisional field. There is no canonical payload
    serialization and it is not an alias of DatabaseTargetDescriptor.fingerprint.
    ``signature`` is only checked for non-empty text; no cryptographic signature
    verification is implemented here.
    """

    issuer: str
    subject: str
    payload_digest: str
    signature: str
    trust_root_id: str

    def __post_init__(self) -> None:
        _require_token("issuer", self.issuer)
        _require_token("subject", self.subject)
        _require_digest("payload_digest", self.payload_digest)
        _require_token("trust_root_id", self.trust_root_id)

        if not isinstance(self.signature, str) or not self.signature.strip():
            raise StartupContractViolation("signature must be a non-empty string")
        if len(self.signature) > _SIGNATURE_MAX_LENGTH:
            raise StartupContractViolation("signature is too long")
        if any(ch in self.signature for ch in ("\x00", "\r", "\n")):
            raise StartupContractViolation("signature contains control characters")


@dataclass(frozen=True)
class ExpectedStartupContext:
    """Caller-provided expected values for an A1 contract comparison.

    These values may be intended to come from Package E trusted deployment
    inputs, but Package E is not implemented. Any caller can construct this
    dataclass; A1 validates structure only and does not authenticate the source
    of the target, deployment, environment, or trust-root values.

    A provider result matching these values proves contract consistency only. If
    both sides come from the same untrusted caller, matching does not establish a
    trusted relationship.
    """

    expected_target_fingerprint: str
    expected_deployment_id: str
    expected_environment: str
    expected_trust_root_id: str

    def __post_init__(self) -> None:
        _require_digest(
            "expected_target_fingerprint",
            self.expected_target_fingerprint,
        )
        _require_token("expected_deployment_id", self.expected_deployment_id)
        _require_token("expected_environment", self.expected_environment)
        _require_token("expected_trust_root_id", self.expected_trust_root_id)


@dataclass(frozen=True)
class StartupReadinessResult:
    """Result returned by a Package B readiness provider.

    A1 checks structure and expected-value consistency. Every field is required
    even for NOT_READY so that no bool or partial object can be treated as a
    successful readiness proof.
    """

    status: ReadinessStatus
    provider_id: str
    target: DatabaseTargetDescriptor
    deployment: DeploymentDescriptor
    attestation: StartupAttestation
    reason: Optional[str] = None

    def __post_init__(self) -> None:
        if not isinstance(self.status, ReadinessStatus):
            raise StartupContractViolation("status must be ReadinessStatus")
        _require_token("provider_id", self.provider_id)

        if not isinstance(self.target, DatabaseTargetDescriptor):
            raise StartupContractViolation("target must be DatabaseTargetDescriptor")
        if not isinstance(self.deployment, DeploymentDescriptor):
            raise StartupContractViolation("deployment must be DeploymentDescriptor")
        if not isinstance(self.attestation, StartupAttestation):
            raise StartupContractViolation("attestation must be StartupAttestation")

        if self.reason is not None:
            _require_reason(self.reason)

    @property
    def is_ready(self) -> bool:
        """Convenience predicate only.

        This boolean is not proof of physical database identity, SQLite
        connection binding, attestation authenticity, or trust-root validity.
        """

        return self.status is ReadinessStatus.READY