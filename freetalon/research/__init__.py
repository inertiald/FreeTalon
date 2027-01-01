"""Generic three-track statistical & classical-ML research pipeline.

Layer-rule compliant: contains only generic mechanisms for:
- Track 1: Rapid event/signal association mining with FDR control.
- Track 2: Rigorous pre-event market-model event studies (CAR).
- Track 3: Synthetic null calibration & antagonistic paper-promotion gates.

Domain-specific datasets (market series, EDGAR filings, OSINT signals) plug in
as data. Paper-only: never places orders or touches live accounts.
"""

from .association import (
    AssociationResult,
    ProvenanceError,
    SeriesPoint,
    SignalEvent,
    benjamini_hochberg,
    mine_signal_associations,
    validate_provenance,
)
from .event_study import (
    EventStudyReport,
    EventStudySpec,
    EventWindowResult,
    run_event_study,
)
from .null_calibration import (
    AntagonisticGateConfig,
    AntagonisticGateResult,
    NullCalibrationConfig,
    NullCalibrationReport,
    evaluate_antagonistic_gate,
    run_synthetic_null_calibration,
)

__all__ = [
    "AntagonisticGateConfig",
    "AntagonisticGateResult",
    "AssociationResult",
    "EventStudyReport",
    "EventStudySpec",
    "EventWindowResult",
    "NullCalibrationConfig",
    "NullCalibrationReport",
    "ProvenanceError",
    "SeriesPoint",
    "SignalEvent",
    "benjamini_hochberg",
    "evaluate_antagonistic_gate",
    "mine_signal_associations",
    "run_event_study",
    "run_synthetic_null_calibration",
    "validate_provenance",
]
