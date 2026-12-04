"""M3 温层履约网格校验公开服务门面。"""

from __future__ import annotations

from typing import Any

from coldchain_recall_mesh.multi_channel_fusion.contracts import FusedCandidate
from coldchain_recall_mesh.temp_zone_validator.contracts import (
    ThermalBatchReport,
    ThermalDecision,
    ThermalMeshNode,
    ThermalRuleSpec,
)
from coldchain_recall_mesh.temp_zone_validator.thermal_arbiter import (
    DEFAULT_TRANSIT_LIMITS,
    RULE_PRIORITY_LATTICE,
    arbitrate_thermal_rules,
    evaluate_thermal_batch,
)


class TempZoneValidatorService:
    """管理前置仓温层网格档案、温控规则集与多规则冲突仲裁。"""

    def __init__(
        self,
        transit_limits: dict[str, float] | None = None,
        mesh_nodes: dict[str, ThermalMeshNode] | None = None,
        rules: list[ThermalRuleSpec] | None = None,
    ) -> None:
        self._transit_limits = dict(transit_limits or DEFAULT_TRANSIT_LIMITS)
        self._mesh_nodes: dict[str, ThermalMeshNode] = dict(mesh_nodes or {})
        self._rules: list[ThermalRuleSpec] = list(rules or [])

    @classmethod
    def from_mesh_config(cls, mesh_cfg: dict[str, Any]) -> "TempZoneValidatorService":
        limits = {
            str(k): float(v)
            for k, v in dict(mesh_cfg.get("thermal_transit_limits_min", {})).items()
        }
        return cls(transit_limits=limits or DEFAULT_TRANSIT_LIMITS)

    def register_mesh_nodes(self, raw_nodes: list[dict[str, Any]]) -> int:
        """批量注册前置仓温层履约网格节点。"""
        for item in raw_nodes:
            node = ThermalMeshNode.from_dict(item)
            self._mesh_nodes[node.depot_id] = node
        return len(self._mesh_nodes)

    def register_rules(self, raw_rules: list[dict[str, Any]]) -> int:
        """批量替换生效的温层履约规则集。"""
        self._rules = [ThermalRuleSpec.from_dict(item) for item in raw_rules]
        return len(self._rules)

    def arbitrate_sku_rules(
        self,
        candidate: FusedCandidate,
        mesh_node: ThermalMeshNode | None = None,
        override_rules: list[ThermalRuleSpec] | None = None,
    ) -> ThermalDecision:
        """对单个候选 SKU 执行确定性多规则优先级仲裁。"""
        node = mesh_node or self._mesh_nodes.get(candidate.depot_id)
        if node is None:
            return ThermalDecision(
                sku_id=candidate.sku_id,
                lot_id=candidate.lot_id,
                depot_id=candidate.depot_id,
                required_zone=candidate.temp_zone,
                passed=False,
                reason_code="THERMAL_DEPOT_NODE_MISSING",
                winning_rule_id="MISSING_MESH_NODE",
                winning_priority=100,
                thermal_margin_score=0.0,
                matched_rule_ids=("MISSING_MESH_NODE",),
            )
        rules = self._rules if override_rules is None else override_rules
        decision, _ = arbitrate_thermal_rules(
            candidate=candidate,
            mesh_node=node,
            custom_rules=rules,
            transit_limits=self._transit_limits,
        )
        return decision

    def evaluate_thermal_mesh(
        self,
        candidates: list[FusedCandidate],
        override_nodes: dict[str, ThermalMeshNode] | None = None,
        override_rules: list[ThermalRuleSpec] | None = None,
    ) -> ThermalBatchReport:
        """对整批融合候选执行温层网格兼容性拦截与冲突仲裁。"""
        nodes = self._mesh_nodes if override_nodes is None else override_nodes
        rules = self._rules if override_rules is None else override_rules
        return evaluate_thermal_batch(
            candidates=candidates,
            mesh_nodes=nodes,
            custom_rules=rules,
            transit_limits=self._transit_limits,
        )

    def describe_priority_lattice(self) -> dict[str, int]:
        """返回温层冲突仲裁优先级晶格定义。"""
        return dict(RULE_PRIORITY_LATTICE)
