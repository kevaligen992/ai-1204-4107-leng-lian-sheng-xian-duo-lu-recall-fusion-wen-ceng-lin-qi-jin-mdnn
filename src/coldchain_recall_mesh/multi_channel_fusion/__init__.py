"""M2 生鲜多路候选异构分数校准与 RRF 秩融合子系统。"""

from coldchain_recall_mesh.multi_channel_fusion.contracts import (
    ChannelCandidate,
    ChannelConfig,
    FusedCandidate,
    FusionBatchResult,
    FusionDiagnostics,
)
from coldchain_recall_mesh.multi_channel_fusion.service import MultiChannelFusionService

__all__ = [
    "ChannelCandidate",
    "ChannelConfig",
    "FusedCandidate",
    "FusionBatchResult",
    "FusionDiagnostics",
    "MultiChannelFusionService",
]
