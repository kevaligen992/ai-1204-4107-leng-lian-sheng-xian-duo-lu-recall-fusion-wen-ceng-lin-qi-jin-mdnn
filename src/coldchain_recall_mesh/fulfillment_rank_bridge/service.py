"""M6 端到端冷链召回重排编排公开服务门面。"""

from __future__ import annotations

from typing import Any

from coldchain_recall_mesh.depot_capacity_filter.contracts import DepotSlotState, VehicleColdPolicy
from coldchain_recall_mesh.depot_capacity_filter.service import DepotCapacityFilterService
from coldchain_recall_mesh.expiry_embargo_gate.contracts import EmbargoDirective
from coldchain_recall_mesh.expiry_embargo_gate.service import ExpiryEmbargoGateService
from coldchain_recall_mesh.fresh_query_encoder.contracts import FreshQueryRequest
from coldchain_recall_mesh.fresh_query_encoder.service import FreshQueryEncoderService
from coldchain_recall_mesh.fulfillment_rank_bridge.contracts import (
    PipelineRecallRequest,
    PipelineRecallResponse,
    RerankWeights,
)
from coldchain_recall_mesh.fulfillment_rank_bridge.fulfillment_reranker import (
    compute_safe_fulfillment_metrics,
    rerank_fulfillable_candidates,
)
from coldchain_recall_mesh.multi_channel_fusion.contracts import ChannelCandidate
from coldchain_recall_mesh.multi_channel_fusion.service import MultiChannelFusionService
from coldchain_recall_mesh.recall_drop_ledger.service import RecallDropLedgerService
from coldchain_recall_mesh.temp_zone_validator.service import TempZoneValidatorService


class FulfillmentRankBridgeService:
    """串联 M1..M5 与 M7，执行生鲜冷链多路召回、温层/临期/仓容三门禁拦截、重排与归因入账。"""

    def __init__(
        self,
        query_encoder: FreshQueryEncoderService,
        channel_fusion: MultiChannelFusionService,
        thermal_validator: TempZoneValidatorService,
        expiry_gate: ExpiryEmbargoGateService,
        depot_filter: DepotCapacityFilterService,
        drop_ledger: RecallDropLedgerService,
        rerank_weights: RerankWeights | None = None,
    ) -> None:
        self.query_encoder = query_encoder
        self.channel_fusion = channel_fusion
        self.thermal_validator = thermal_validator
        self.expiry_gate = expiry_gate
        self.depot_filter = depot_filter
        self.drop_ledger = drop_ledger
        self.rerank_weights = rerank_weights or RerankWeights()

    def bootstrap_scenario(self, scenario: dict[str, Any], as_of_ts: int | None = None) -> dict[str, int]:
        """从场景字典加载语料、温层节点、规则、批次档案、初始禁售与前置仓槽位状态。"""
        now_ts = int(as_of_ts if as_of_ts is not None else scenario.get("as_of_ts", 1733290000))
        corpus_cnt = self.query_encoder.load_corpus_dicts(list(scenario.get("corpus_docs", [])))
        node_cnt = self.thermal_validator.register_mesh_nodes(list(scenario.get("thermal_mesh_nodes", [])))
        rule_cnt = self.thermal_validator.register_rules(list(scenario.get("thermal_rules", [])))
        lot_cnt = self.expiry_gate.register_lots(list(scenario.get("batch_lots", [])))

        embargo_cnt = 0
        for raw_emb in scenario.get("initial_embargoes", []):
            self.expiry_gate.publish_embargo(EmbargoDirective.from_dict(raw_emb))
            embargo_cnt += 1

        depot_cnt = 0
        for raw_slot in scenario.get("depot_slots", []):
            slot = DepotSlotState.from_dict(raw_slot)
            self.depot_filter.upsert_depot_slot(slot, updated_at=now_ts)
            depot_cnt += 1

        if "vehicle_policy" in scenario:
            self.depot_filter.update_policy(VehicleColdPolicy.from_dict(scenario["vehicle_policy"]))

        return {
            "corpus_docs": corpus_cnt,
            "mesh_nodes": node_cnt,
            "thermal_rules": rule_cnt,
            "batch_lots": lot_cnt,
            "initial_embargoes": embargo_cnt,
            "depot_slots": depot_cnt,
        }

    def execute_recall_pipeline(
        self,
        request: PipelineRecallRequest,
        raw_candidates: list[ChannelCandidate],
        record_to_ledger: bool = True,
    ) -> PipelineRecallResponse:
        """执行完整冷链召回重排漏斗：编码 -> 多路融合 -> 温层 -> 临期禁售 -> 仓容 -> 重排 -> 归因台账。"""
        encoded = self.query_encoder.encode_query(
            FreshQueryRequest(
                request_id=request.request_id,
                query_text=request.query_text,
                as_of_ts=request.as_of_ts,
                depot_id=request.depot_id,
                user_tier=request.user_tier,
            )
        )

        fusion_res = self.channel_fusion.fuse_channels(
            candidates=raw_candidates,
            encoded_query=encoded,
        )
        fused_list = list(fusion_res.candidates)
        fused_by_sku = {item.sku_id: item for item in fused_list}

        # 阶段 1：温层履约网格校验与多规则冲突仲裁（M3）
        thermal_report = self.thermal_validator.evaluate_thermal_mesh(fused_list)
        thermal_passed_map = {dec.sku_id: dec for dec in thermal_report.passed_decisions}
        after_thermal = [fused_by_sku[sku] for sku in thermal_passed_map]

        # 阶段 2：批次半开保质期窗口与 SQLite WAL 临期禁售锁定（M4）
        expiry_summary = self.expiry_gate.evaluate_candidates(
            candidates=after_thermal,
            now_ts=request.as_of_ts,
        )
        expiry_passed_map = {v.sku_id: v for v in expiry_summary.passed_verdicts}
        after_expiry = [fused_by_sku[sku] for sku in expiry_passed_map]

        # 阶段 3：前置仓温层槽位与冷媒车厢载重过滤（M5）
        depot_summary = self.depot_filter.filter_by_depot_capacity(after_expiry)
        depot_passed_map = {v.sku_id: v for v in depot_summary.passed_verdicts}

        # 阶段 4：履约感知重排与零可履约安全指标计算（M6）
        ranked_items = rerank_fulfillable_candidates(
            fused_candidates=fused_list,
            thermal_passed=thermal_passed_map,
            expiry_passed=expiry_passed_map,
            depot_passed=depot_passed_map,
            weights=self.rerank_weights,
            top_k=request.top_k,
        )
        all_grades = [c.relevance_grade for c in fused_list]
        metrics = compute_safe_fulfillment_metrics(
            ranked_items=ranked_items,
            total_fused_candidates=len(fused_list),
            all_relevance_grades=all_grades,
            top_k=request.top_k,
        )

        # 阶段 5：跨三阶段折损归因写入 SQLite WAL 台账（M7）
        if record_to_ledger:
            funnel_snapshot = self.drop_ledger.record_stage_drops(
                request_id=request.request_id,
                query_text=request.query_text,
                total_fused_input=len(fused_list),
                survived_count=len(ranked_items),
                thermal_rejects=thermal_report.rejected_decisions,
                expiry_rejects=expiry_summary.rejected_verdicts,
                depot_rejects=depot_summary.rejected_verdicts,
                embargo_checksum=expiry_summary.embargo_checksum,
                policy_hash=depot_summary.policy_hash,
                recorded_at=request.as_of_ts,
            )
        else:
            funnel_snapshot = self.drop_ledger.record_stage_drops(
                request_id=request.request_id,
                query_text=request.query_text,
                total_fused_input=len(fused_list),
                survived_count=len(ranked_items),
                thermal_rejects=(),
                expiry_rejects=(),
                depot_rejects=(),
                embargo_checksum=expiry_summary.embargo_checksum,
                policy_hash=depot_summary.policy_hash,
                recorded_at=request.as_of_ts,
            )

        return PipelineRecallResponse(
            request_id=request.request_id,
            encoded_query=encoded,
            fusion_diagnostics=fusion_res.diagnostics,
            fulfillable_items=tuple(ranked_items),
            metrics=metrics,
            funnel_attribution=funnel_snapshot,
        )
