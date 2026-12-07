# -*- coding: utf-8 -*-
"""A1 startup-readiness bootstrap and contract validation.

Design status: A1_PROVISIONAL_DESIGN.

This module is independent source scaffolding. It does not integrate with
``backend.main``, does not guard direct Uvicorn startup, and does not implement
Package B physical identity, SQLite connection binding, Package E trust roots,
D06 OS-level locks, or U1 schema-owner remediation.

Import boundary:
Only Python standard library, ``backend.startup_contract``, and
``backend.startup_readiness`` are imported. No settings, database, application,
model, service, API, or filesystem module may be imported here.

The default path fails closed: no Package B provider means StartupRefused.
"""

from __future__ import annotations

from backend.startup_contract import (
    ExpectedStartupContext,
    ReadinessStatus,
    StartupContractError,
    StartupContractViolation,
    StartupProviderFailure,
    StartupReadinessResult,
    StartupRefused,
)
from backend.startup_readiness import (
    EXPECTED_PROVIDER_KIND,
    StartupReadinessProvider,
    get_startup_readiness_provider,
)

__all__ = ["run_startup_readiness"]


def _safe_failure_detail(exc: BaseException) -> str:
    """Return only an exception type; never include provider messages/secrets."""

    return type(exc).__name__


def _validate_provider(provider: object) -> StartupReadinessProvider:
    if provider is None:
        raise StartupRefused("startup provider is None")

    provider_id = getattr(provider, "provider_id", None)
    provider_kind = getattr(provider, "provider_kind", None)
    probe = getattr(provider, "probe", None)

    if not isinstance(provider_id, str) or not provider_id.strip():
        raise StartupRefused("startup provider_id is missing")
    if provider_kind != EXPECTED_PROVIDER_KIND:
        raise StartupRefused("startup provider is not a Package B provider")
    if not callable(probe):
        raise StartupRefused("startup provider probe is missing")

    return provider  # type: ignore[return-value]


def _validate_readiness_result(
    result: object,
    expected: ExpectedStartupContext,
    provider_id: str,
) -> StartupReadinessResult:
    """Validate only the A1 contract and expected-value consistency.

    This is not proof of physical database identity, SQLite connection binding,
    attestation signature validity, or trust-root authenticity.
    """

    if not isinstance(result, StartupReadinessResult):
        raise StartupContractViolation("readiness result has an invalid type")

    if result.provider_id != provider_id:
        raise StartupRefused("provider_id does not match the loaded provider")

    if result.status is not ReadinessStatus.READY:
        raise StartupRefused("readiness status is not READY")

    target = result.target
    deployment = result.deployment
    attestation = result.attestation

    if target.fingerprint != expected.expected_target_fingerprint:
        raise StartupRefused("database target fingerprint does not match expected context")

    if deployment.deployment_id != expected.expected_deployment_id:
        raise StartupRefused("deployment_id does not match expected context")

    if deployment.environment != expected.expected_environment:
        raise StartupRefused("environment does not match expected context")

    if attestation.trust_root_id != expected.expected_trust_root_id:
        raise StartupRefused("trust_root_id does not match expected context")

    # A1 has no canonical attestation-payload serialization and no
    # cryptographic signature or trust-root verification. payload_digest is an
    # opaque provisional field; it must not be treated as target.fingerprint or
    # as proof of attestation authenticity.
    if attestation.subject != deployment.deployment_id:
        raise StartupRefused("attestation subject does not match deployment_id")

    return result


def run_startup_readiness(
    expected: ExpectedStartupContext,
) -> StartupReadinessResult:
    """Load, invoke, and validate the fixed Package B readiness provider.

    This public bootstrap path always uses the fixed factory
    ``get_startup_readiness_provider()``. There is no caller-supplied provider
    loader, environment-controlled module path, or mutable global registry.

    ``ExpectedStartupContext`` is caller-provided expectation data. A1 validates
    its structure and compares values only; it does not prove that the values
    came from Package E trusted deployment inputs.

    Raises:
        StartupRefused: any fail-closed condition.
        StartupContractViolation: structurally invalid provider output.
        StartupProviderFailure: provider invocation failed.
        StartupProviderUnavailable: no provider is installed.
    """

    try:
        provider = get_startup_readiness_provider()
    except StartupContractError:
        raise
    except Exception as exc:
        raise StartupRefused(
            f"startup provider loader failed: {_safe_failure_detail(exc)}"
        ) from None

    provider = _validate_provider(provider)

    try:
        result = provider.probe(expected)
    except StartupContractError:
        raise
    except Exception as exc:
        raise StartupProviderFailure(
            f"startup provider probe failed: {_safe_failure_detail(exc)}"
        ) from None

    return _validate_readiness_result(result, expected, provider.provider_id)