"""Compose the ADR-0028 pressure decision of the observational root into a reading (ADR-0076 section 2).

The observational store may not import ``operations`` (package boundaries): this
seam measures the root with K04, evaluates K05 and hands the store a
:class:`~quant_platform.observations.PressureReading`.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone

from quant_platform.observations.pressure_gate import PressureReading
from quant_platform.operations.capacity import CapacityObservation, CapacityUnavailable, StorageRoot, observe_capacity
from quant_platform.operations.pressure import PressureDecision, PressurePolicyDefinition, evaluate_pressure


def observation_pressure_reading(
    policy: PressurePolicyDefinition,
    storage_root: StorageRoot,
    *,
    as_of: datetime | None = None,
    _observe: Callable[[StorageRoot], CapacityObservation | CapacityUnavailable] = observe_capacity,
) -> PressureReading:
    """The pressure state of ``storage_root`` under ``policy`` now (or at ``as_of``)."""

    capacity = _observe(storage_root)
    decision = evaluate_pressure(policy=policy, capacity=capacity, as_of=as_of or datetime.now(timezone.utc))
    if isinstance(decision, PressureDecision):
        return PressureReading(decision.state.value, decision.decision_identity)
    return PressureReading("UNAVAILABLE", decision.decision_identity, decision.reason.value)
