"""Public exports for caliber_ortho_matrix."""

from __future__ import annotations

from .contracts import (
    VALID_LAYER_MODES,
    ArbitratedLayerMatrix,
    ConflictSuppression,
    LayerCandidateExp,
    MatrixCacheStats,
)
from .service import (
    CaliberOrthoMatrixService,
    compute_candidate_signature,
    slots_to_candidates,
)

__all__ = [
    "ArbitratedLayerMatrix",
    "CaliberOrthoMatrixService",
    "ConflictSuppression",
    "LayerCandidateExp",
    "MatrixCacheStats",
    "VALID_LAYER_MODES",
    "compute_candidate_signature",
    "slots_to_candidates",
]
