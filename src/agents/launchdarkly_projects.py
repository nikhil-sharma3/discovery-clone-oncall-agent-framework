"""Owner-approved LaunchDarkly project keys shared by every agent."""

from typing import Literal

LaunchDarklyProject = Literal[
    "hs-core-page-composi",
    "core-server-cache",
    "seceng-gateway-np",
    "seceng-gateway-prod",
    "hs-core-pc-error-lib",
    "error-library",
    "entitlement-prod",
    "entitlement-np",
]

SERVICE_PROJECTS = {
    "hs-core-page-composi": "PComp and widget binders, prod and nonprod",
    "core-server-cache": "PComp server-side caching",
    "seceng-gateway-np": "Auth services, nonprod",
    "seceng-gateway-prod": "Auth services, prod",
    "hs-core-pc-error-lib": "Error library, prod (display name hs-core-pc-error-library-prod)",
    "error-library": "Error library, nonprod",
    "entitlement-prod": "Entitlement dependency, prod",
    "entitlement-np": "Entitlement dependency, nonprod",
}


def project_guidance() -> str:
    return "\n".join(f"- {key}: {service}" for key, service in SERVICE_PROJECTS.items())
