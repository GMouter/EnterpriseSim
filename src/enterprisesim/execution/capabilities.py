"""Database capability policy for revised production-order release."""

from typing import TypedDict


class RevisedReleaseCapability(TypedDict):
    backend: str
    backend_certified: bool
    release_enabled: bool
    safety_gate_active: bool
    reason: str


def revised_release_capability(dialect_name: str) -> RevisedReleaseCapability:
    """Report backend certification without enabling the active safety gate."""
    backend = dialect_name.lower()
    if backend == "sqlite":
        certified = False
        reason = "sqlite_integrity_certification_incomplete"
    else:
        certified = False
        reason = "database_backend_not_certified"
    return {
        "backend": backend,
        "backend_certified": certified,
        "release_enabled": False,
        "safety_gate_active": True,
        "reason": reason,
    }
