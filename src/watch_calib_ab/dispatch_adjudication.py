"""Top-level convenience facade for the dispatch adjudication feature.

The canonical implementation lives in the
:mod:`watch_calib_ab.dispatch_adjudicator` subpackage.  This module re-exports
its public surface under the short ``dispatch_adjudication`` name and provides
semantic aliases (``ComboAdjudicatorService`` / ``DispatchVerdict``) so the
feature is reachable from both the domain-package layout and the top-level
support-file layout used by ``pipeline`` / ``server`` / ``cli``.
"""

from __future__ import annotations

from watch_calib_ab.dispatch_adjudicator.contracts import (
    ADJUDICATION_EVENT_KIND,
    BASELINE_ARM,
    BASELINE_EXP_ID,
    BASELINE_LAYER_ID,
    CascadeBinding,
    DispatchAdjudication,
    DispatchAdjudicationPolicy,
    GuardrailCheck,
    LayerAdjudication,
    LayerGuardrailVerdict,
    SafetyAttestation,
    adjudication_to_dict,
)
from watch_calib_ab.dispatch_adjudicator.service import (
    AdjudicatorService,
    ComboAdjudicatorService,
    DispatchAdjudicator,
    DispatchAdjudicatorService,
    adjudicate_dispatch,
    canonical_combo_hash,
    deterministic_adjudication_id,
)

# Semantic aliases for callers that think in terms of "combo verdict".
ComboGuardrailService = DispatchAdjudicatorService
DispatchVerdict = DispatchAdjudication
AdjudicationSheet = DispatchAdjudication
RecommendedCombo = tuple  # documented shape: tuple[dict[str, Any], ...]

__all__ = [
    "ADJUDICATION_EVENT_KIND",
    "AdjudicationSheet",
    "AdjudicatorService",
    "BASELINE_ARM",
    "BASELINE_EXP_ID",
    "BASELINE_LAYER_ID",
    "CascadeBinding",
    "ComboAdjudicatorService",
    "ComboGuardrailService",
    "DispatchAdjudication",
    "DispatchAdjudicationPolicy",
    "DispatchAdjudicator",
    "DispatchAdjudicatorService",
    "DispatchVerdict",
    "GuardrailCheck",
    "LayerAdjudication",
    "LayerGuardrailVerdict",
    "RecommendedCombo",
    "SafetyAttestation",
    "adjudicate_dispatch",
    "adjudication_to_dict",
    "canonical_combo_hash",
    "deterministic_adjudication_id",
]
