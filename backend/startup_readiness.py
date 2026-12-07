# -*- coding: utf-8 -*-
"""A1 fixed startup-readiness provider boundary.

Design status: A1_PROVISIONAL_DESIGN.

The original R7/R15 documents were not found in the searched roots. This module
defines the fixed provider module/factory boundary only. It does not implement
Package B physical identity, SQLite connection binding, or Package E trust-root
provisioning.

The default factory fails closed because no Package B provider is installed.
A future Package B provider may be supplied through the fixed optional module
``backend.startup_readiness_provider`` with a ``get_provider`` callable.

No global mutable registry is used. No settings, database, application, model,
service, API, or filesystem module is imported here.
"""

from __future__ import annotations

import importlib
from typing import Protocol, runtime_checkable

from backend.startup_contract import (
    ExpectedStartupContext,
    StartupProviderUnavailable,
    StartupReadinessResult,
)

__all__ = [
    "StartupReadinessProvider",
    "get_startup_readiness_provider",
    "PROVIDER_MODULE",
    "PROVIDER_FACTORY",
]

PROVIDER_MODULE = "backend.startup_readiness_provider"
PROVIDER_FACTORY = "get_provider"
EXPECTED_PROVIDER_KIND = "package_b"


@runtime_checkable
class StartupReadinessProvider(Protocol):
    """Package B provider protocol.

    A1 owns this interface only. Package B owns the real evidence generation.
    The provider must be a Package B implementation; A1 does not synthesize one.

    ``provider_kind == "package_b"`` is a self-asserted structural marker. It
    does not authenticate the provider module, code origin, or its evidence.
    A structurally valid provider that fabricates a READY result can pass A1;
    semantic No-op detection is not implemented.
    """

    provider_id: str
    provider_kind: str

    def probe(self, expected: ExpectedStartupContext) -> StartupReadinessResult:
        """Return readiness evidence bound to the expected startup context."""


def get_startup_readiness_provider() -> StartupReadinessProvider:
    """Return the fixed Package B provider or fail closed.

    The provider is loaded from the fixed optional module on each call. The
    import is intentionally lazy so importing this A1 module does not import
    any settings, database, application, model, service, or API module.

    The fixed module name proves only the path, not the module's provenance or
    authenticity. Provider code origin and evidence authenticity remain B/E
    responsibilities.

    Raises:
        StartupProviderUnavailable: if the Package B provider module, factory,
            or provider object is absent or malformed.
    """

    try:
        module = importlib.import_module(PROVIDER_MODULE)
    except ModuleNotFoundError as exc:
        if exc.name == PROVIDER_MODULE:
            raise StartupProviderUnavailable(
                "Package B startup readiness provider is not installed"
            ) from None
        raise StartupProviderUnavailable(
            "Startup readiness provider dependency is unavailable"
        ) from None
    except Exception:
        raise StartupProviderUnavailable(
            "Startup readiness provider could not be loaded"
        ) from None

    factory = getattr(module, PROVIDER_FACTORY, None)
    if not callable(factory):
        raise StartupProviderUnavailable(
            "Startup readiness provider factory is missing"
        )

    try:
        provider = factory()
    except Exception:
        raise StartupProviderUnavailable(
            "Startup readiness provider factory failed"
        ) from None

    if provider is None:
        raise StartupProviderUnavailable(
            "Startup readiness provider is None"
        )

    provider_id = getattr(provider, "provider_id", None)
    provider_kind = getattr(provider, "provider_kind", None)
    probe = getattr(provider, "probe", None)

    if not isinstance(provider_id, str) or not provider_id.strip():
        raise StartupProviderUnavailable(
            "Startup readiness provider_id is missing"
        )
    if provider_kind != EXPECTED_PROVIDER_KIND:
        raise StartupProviderUnavailable(
            "Startup readiness provider is not a Package B provider"
        )
    if not callable(probe):
        raise StartupProviderUnavailable(
            "Startup readiness provider probe is missing"
        )

    return provider