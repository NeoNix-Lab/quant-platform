"""Observational market-data tier (ADR-0076).

Observations are what a collector received from a public venue endpoint at a
known local instant. They are **not canonical**: this package writes no catalog
row, opens no canonical dataset and is read by no replay, feature, learning or
admission path. Its integrity rests on sealed raw files and their manifests.
"""

from __future__ import annotations

from quant_platform.observations.pressure_gate import (
    LARGE_FAMILIES,
    PressureReading,
    acquisition_allowed,
)
from quant_platform.observations.store import (
    END_REASONS,
    FAMILIES,
    MANIFEST_SCHEMA,
    ObservationStoreError,
    SourceBusyError,
    SourceStore,
    verify_sealed,
)

__all__ = [
    "END_REASONS",
    "FAMILIES",
    "LARGE_FAMILIES",
    "MANIFEST_SCHEMA",
    "ObservationStoreError",
    "PressureReading",
    "SourceBusyError",
    "SourceStore",
    "acquisition_allowed",
    "verify_sealed",
]
