"""M6 端到端冷链召回重排编排公开服务门面。"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any

from coldchain_recall_mesh.core.mesh_state_db import MeshStateDB
from coldchain_recall_mesh.depot_capacity_filter.contracts import DepotSlotState, VehicleColdPolicy
from coldchain_recall_mesh.depot_capacity_filter.service import DepotCapacityFilterService
from coldchain_recall_mesh.expiry_embargo_gate.contracts import EmbargoDirective, EmbargoStateSnapshot
from coldchain_recall_mesh.expiry_embargo_gate.service import ExpiryEmbargoGateService
from coldchain_recall_mesh.fresh_query_encoder.contracts import FreshQueryRequest
from coldchain_recall_mesh.fresh_query_encoder.service import FreshQueryEncoderService
from coldchain_recall_mesh.fulfillment_rank_bridge.batch_merge import (
    build_batch_candidates,
    collect_lots_by_sku,
    merge_batches_by_sku,
)
from coldchain_recall_mesh.fulfillment_rank_bridge.contracts import (
    FulfillmentReceipt,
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


def compute_request_fingerprint(request: PipelineRecallRequest, raw_candidates: list[ChannelCandidate]) -> str:
    """生成与重试无关的请求指纹（排除与时间无关的可变字段，仅用于回执溯源）。"""
    canonical = json.dumps(
        {
            "query_text": request.query_text,
            "as_of_ts": int(request.as_of_ts),
            "depot_id": request.depot_id,
            "top_k": int(request.top_k),
            "user_tier": request.user_tier,
            "candidates": sorted(
                [
                    [c.sku_id, c.lot_id, c.channel, round(float(c.raw_score), 6)]
                    for c in raw_candidates
                ]
            ),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def compute_receipt_digest(
    embargo_checksum: str,
    policy_hash: str,
    lot_ids: tuple[str, ...],
) -> str:
    """对生效状态与可履约批次集做确定性摘要，供回执核验。"""
    payload = "|".join([embargo_checksum, policy_hash, ",".join(lot_ids)])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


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
        state_db: MeshStateDB | None = None,
    ) -> None:
        self.query_encoder = query_encoder
        self.channel_fusion = channel_fusion
        self.thermal_validator = thermal_validator
        self.expiry_gate = expiry_gate
        self.depot_filter = depot_filter
        self.drop_ledger = drop_ledger
        self.rerank_weights = rerank_weights or RerankWeights()
        # 允许显式注入状态库以复用共享连接；未注入时从门禁服务回退取用
        self.state_db = state_db or getattr(expiry_gate, "_db", None)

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
        replay_cached_receipt: bool = True,
    ) -> PipelineRecallResponse:
        """执行完整冷链召回重排漏斗：编码 -> 多路融合 -> 温层 -> 临期禁售 -> 归并 -> 仓容 -> 重排 -> 回执。

        关键顺序与一致性保障：
        1) 请求入口先读取“单一生效状态快照”（生效禁售集与校验和同源），后续 M4 严格按该快照裁决，
           避免禁售变更与召回请求并发时一半按旧单放行、一半按新禁售拦截；
        2) M3 保持 SKU 级温层裁决，融合秩仍按商品稳定；
        3) M4 按**批次**逐个裁决，临期旧批被禁后新鲜替补批不受牵连；
        4) 在 M4 之后、M5 之前按 SKU 归并出唯一代表批次（新鲜度最优者），融合秩不被打散，
           归并中点为 `after_expiry_embargo_gate_before_depot_capacity_filter`，逐 SKU 裁定依据写入诊断；
        5) 回执按 request_id 幂等落库：重试复用同一回执，不重复写拦截记录。
        """
        fingerprint = compute_request_fingerprint(request, raw_candidates)
        claimed = False
        if self.state_db is not None and replay_cached_receipt:
            status, existing = self.state_db.reserve_recall_receipt(
                request_id=request.request_id,
                request_fingerprint=fingerprint,
                created_at=request.as_of_ts,
            )
            if status == "conflict":
                # 同 request_id 携带不同请求内容：视为客户端复用了幂等键，拒绝混用回执。
                raise ValueError(
                    f"request_id={request.request_id} 已绑定不同请求内容，"
                    "禁止以同一幂等键返回另一份回执"
                )
            if status == "exists" and existing is not None:
                replay = PipelineRecallResponse.from_dict(json.loads(existing.response_json))
                return self._mark_receipt_reuse(replay)
            if status == "in_flight":
                # 同一请求正在被另一执行者处理：等待其完成回执后复用，绝不并行重复执行门禁。
                existing = self._await_in_flight_receipt(request.request_id)
                if existing is None:
                    raise ValueError(
                        f"request_id={request.request_id} 正由另一请求处理中，请稍后重试"
                    )
                replay = PipelineRecallResponse.from_dict(json.loads(existing.response_json))
                return self._mark_receipt_reuse(replay)
            claimed = True

        try:
            response = self._execute_pipeline(request, raw_candidates, record_to_ledger)
            if self.state_db is not None:
                stored = self._finalize_receipt(response, claimed)
                if not stored and claimed:
                    # 回填失败说明占位已被接管：回读先到者回执，避免二次对外承诺。
                    existing = self.state_db.get_recall_receipt(request.request_id)
                    if existing is not None and existing.response_json:
                        replay = PipelineRecallResponse.from_dict(
                            json.loads(existing.response_json)
                        )
                        return self._mark_receipt_reuse(replay)
            return response
        except Exception:
            if claimed and self.state_db is not None:
                self.state_db.release_recall_receipt(request.request_id, fingerprint)
            raise

    def _execute_pipeline(
        self,
        request: PipelineRecallRequest,
        raw_candidates: list[ChannelCandidate],
        record_to_ledger: bool,
    ) -> PipelineRecallResponse:
        """执行门禁与重排并构造回执响应（不含回执落库）。"""
        fingerprint = compute_request_fingerprint(request, raw_candidates)
        # 请求入口固定的单一生效状态快照，贯穿整条漏斗
        embargo_snapshot: EmbargoStateSnapshot = self.expiry_gate.read_effective_state()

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
        fused_order = [c.sku_id for c in fused_list]

        # 阶段 1：温层履约网格校验与多规则冲突仲裁（M3，保持 SKU 级融合秩）
        thermal_report = self.thermal_validator.evaluate_thermal_mesh(fused_list)
        thermal_passed_by_sku = {dec.sku_id: dec for dec in thermal_report.passed_decisions}

        # 阶段 2a：批次展开，供 M4 按批裁决（旧批与新鲜替补批各自独立受审）
        lots_by_sku = collect_lots_by_sku(raw_candidates)
        surviving_skus = [sku for sku in fused_order if sku in thermal_passed_by_sku]
        batch_candidates = build_batch_candidates(
            [fused_by_sku[sku] for sku in surviving_skus],
            lots_by_sku,
        )

        # 阶段 2b：批次半开保质期窗口与 SQLite WAL 临期禁售锁定（M4，按批 + 同一生效快照）
        expiry_summary = self.expiry_gate.evaluate_candidates(
            candidates=batch_candidates,
            now_ts=request.as_of_ts,
            embargo_snapshot=embargo_snapshot,
        )

        # 阶段 2c：M4 之后、M5 之前按 SKU 归并唯一代表批次（替补批在此保住）
        merged_candidates, selected_expiry_by_sku, merge_diagnostics = merge_batches_by_sku(
            batch_candidates=batch_candidates,
            expiry_verdicts=list(expiry_summary.passed_verdicts)
            + list(expiry_summary.rejected_verdicts),
            fused_order=surviving_skus,
        )

        # 阶段 3：前置仓温层槽位与冷媒车厢载重过滤（M5，作用于归并后的代表批次）
        depot_summary = self.depot_filter.filter_by_depot_capacity(merged_candidates)
        depot_passed_by_lot = {
            (v.sku_id, v.lot_id): v for v in depot_summary.passed_verdicts
        }
        thermal_passed_by_lot = {
            (dec.sku_id, dec.lot_id): dec for dec in thermal_report.passed_decisions
        }

        # 阶段 4：履约感知重排与零可履约安全指标计算（M6）
        ranked_items = rerank_fulfillable_candidates(
            fused_candidates=merged_candidates,
            thermal_passed=thermal_passed_by_sku,
            expiry_passed=selected_expiry_by_sku,
            depot_passed={v.sku_id: v for v in depot_summary.passed_verdicts},
            weights=self.rerank_weights,
            top_k=request.top_k,
            thermal_passed_by_lot=thermal_passed_by_lot,
            depot_passed_by_lot=depot_passed_by_lot,
        )
        all_grades = [c.relevance_grade for c in fused_list]
        metrics = compute_safe_fulfillment_metrics(
            ranked_items=ranked_items,
            total_fused_candidates=len(fused_list),
            all_relevance_grades=all_grades,
            top_k=request.top_k,
        )

        # 阶段 5：跨三阶段折损归因写入 SQLite WAL 台账（M7，按批拦截明细）
        expiry_rejects: tuple = ()
        if record_to_ledger:
            expiry_rejects = expiry_summary.rejected_verdicts
        funnel_snapshot = self.drop_ledger.record_stage_drops(
            request_id=request.request_id,
            query_text=request.query_text,
            total_fused_input=len(fused_list),
            survived_count=len(ranked_items),
            thermal_rejects=thermal_report.rejected_decisions if record_to_ledger else (),
            expiry_rejects=expiry_rejects,
            depot_rejects=depot_summary.rejected_verdicts if record_to_ledger else (),
            embargo_checksum=expiry_summary.embargo_checksum,
            policy_hash=depot_summary.policy_hash,
            recorded_at=request.as_of_ts,
        )

        fulfillable_lot_ids = tuple(item.lot_id for item in ranked_items)
        receipt_digest = compute_receipt_digest(
            embargo_checksum=expiry_summary.embargo_checksum,
            policy_hash=depot_summary.policy_hash,
            lot_ids=fulfillable_lot_ids,
        )

        response = PipelineRecallResponse(
            request_id=request.request_id,
            encoded_query=encoded,
            fusion_diagnostics=fusion_res.diagnostics,
            fulfillable_items=tuple(ranked_items),
            metrics=metrics,
            funnel_attribution=funnel_snapshot,
            batch_merge_diagnostics=merge_diagnostics,
            receipt=FulfillmentReceipt(
                request_id=request.request_id,
                request_fingerprint=fingerprint,
                status="FULFILLABLE" if ranked_items else "ZERO_FULFILLABLE",
                embargo_checksum=expiry_summary.embargo_checksum,
                policy_hash=depot_summary.policy_hash,
                fulfillable_lot_ids=fulfillable_lot_ids,
                receipt_digest=receipt_digest,
            ),
        )
        return response

    def _await_in_flight_receipt(self, request_id: str, timeout_seconds: float = 5.0) -> Any:
        """短暂轮询等待正在执行的同键回执落定。"""
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            record = self.state_db.get_recall_receipt(request_id)
            if record is not None and record.response_json:
                return record
            time.sleep(0.05)
        return None

    def _finalize_receipt(self, response: PipelineRecallResponse, claimed: bool) -> bool:
        """回填占位回执；无占位（如 replay 关闭）时退化为幂等写入。"""
        if self.state_db is None:
            return True
        response_json = json.dumps(response.to_dict(), ensure_ascii=False, sort_keys=True)
        if claimed:
            return self.state_db.finalize_recall_receipt(
                request_id=response.receipt.request_id,
                request_fingerprint=response.receipt.request_fingerprint,
                response_json=response_json,
                receipt_digest=response.receipt.receipt_digest,
                embargo_checksum=response.receipt.embargo_checksum,
                policy_hash=response.receipt.policy_hash,
                created_at=response.encoded_query.as_of_ts,
            )
        outcome = self.state_db.put_recall_receipt(
            request_id=response.receipt.request_id,
            request_fingerprint=response.receipt.request_fingerprint,
            response_json=response_json,
            receipt_digest=response.receipt.receipt_digest,
            embargo_checksum=response.receipt.embargo_checksum,
            policy_hash=response.receipt.policy_hash,
            created_at=response.encoded_query.as_of_ts,
        )
        return outcome.created

    @staticmethod
    def _mark_receipt_reuse(response: PipelineRecallResponse) -> PipelineRecallResponse:
        """复用回执时刷新 `idempotent_reuse` 标记，显式告知调用方未重复执行。"""
        return PipelineRecallResponse(
            request_id=response.request_id,
            encoded_query=response.encoded_query,
            fusion_diagnostics=response.fusion_diagnostics,
            fulfillable_items=response.fulfillable_items,
            metrics=response.metrics,
            funnel_attribution=response.funnel_attribution,
            batch_merge_diagnostics=response.batch_merge_diagnostics,
            receipt=FulfillmentReceipt(
                request_id=response.receipt.request_id,
                request_fingerprint=response.receipt.request_fingerprint,
                status=response.receipt.status,
                embargo_checksum=response.receipt.embargo_checksum,
                policy_hash=response.receipt.policy_hash,
                fulfillable_lot_ids=response.receipt.fulfillable_lot_ids,
                receipt_digest=response.receipt.receipt_digest,
                idempotent_reuse=True,
            ),
        )
