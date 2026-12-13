"""Which observational families may acquire under a storage pressure state (ADR-0076 section 2).

The state comes from the ADR-0028 pressure decision of the storage root, composed
by the application layer (``quant_platform.application.observation_pressure``);
this module only maps a state to a permission. Nothing here deletes data.
"""

from __future__ import annotations

from dataclasses import dataclass

# The two families whose volume dominates the tier (ADR-0076 F3, section 2).
LARGE_FAMILIES = frozenset({"option-chain", "depth-sample"})

PRESSURE_STATES = frozenset({"NORMAL", "PRESSURE", "CRITICAL", "EXHAUSTED", "UNAVAILABLE"})


@dataclass(frozen=True, slots=True)
class PressureReading:
    """One pressure state of the storage root, with the decision that produced it.

    ``UNAVAILABLE`` means no ADR-0028 decision could be made (capacity missing,
    stale or malformed); ``detail`` then carries the reason.
    """

    state: str
    decision_identity: str | None = None
    detail: str | None = None

    def __post_init__(self) -> None:
        if self.state not in PRESSURE_STATES:
            raise ValueError(f"unknown pressure state: {self.state!r}")

    def stable_dict(self) -> dict[str, str | None]:
        return {"state": self.state, "decision_identity": self.decision_identity, "detail": self.detail}


def acquisition_allowed(family: str, reading: PressureReading) -> bool:
    """Whether ``family`` may keep acquiring under ``reading``.

    ``EXHAUSTED`` stops every family. ``CRITICAL`` stops the large families.
    ``UNAVAILABLE`` is treated as ``CRITICAL`` (fail-closed for the large
    families, while the small, least recoverable families keep collecting).
    ``NORMAL`` and ``PRESSURE`` stop nothing.
    """

    if reading.state == "EXHAUSTED":
        return False
    if reading.state in {"CRITICAL", "UNAVAILABLE"}:
        return family not in LARGE_FAMILIES
    return True
