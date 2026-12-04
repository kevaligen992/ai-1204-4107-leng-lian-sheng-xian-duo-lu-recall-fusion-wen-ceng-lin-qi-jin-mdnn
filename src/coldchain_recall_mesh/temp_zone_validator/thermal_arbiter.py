"""温层履约网格兼容性矩阵与多规则冲突确定性优先级仲裁算法（TRAP-19）。"""

from __future__ import annotations

from coldchain_recall_mesh.multi_channel_fusion.contracts import FusedCandidate
from coldchain_recall_mesh.temp_zone_validator.contracts import (
    ThermalBatchReport,
    ThermalDecision,
    ThermalMeshNode,
    ThermalRuleSpec,
    ThermalZone,
)

# 显式优先级晶格（数值越大优先级越高），严禁依赖规则输入顺序或 dict 迭代顺序（TRAP-19）
RULE_PRIORITY_LATTICE: dict[str, int] = {
    "MANDATORY_HAZARD_LOCK": 100,
    "COLD_CHAIN_BREAK_BLOCK": 90,
    "SUMMER_AMBIENT_SURGE_GUARD": 80,
    "TRANSIT_SLA_GUARD": 70,
    "INSULATED_PACK_OVERRIDE": 50,
    "AMBIENT_TOLERANT_OVERRIDE": 40,
    "DEFAULT_MESH_COMPAT": 10,
}

# 动作冲突兜底优先级：同等级规则下安全拦截优先于放行（BLOCK > ALLOW_WITH_INSULATION > ALLOW）
ACTION_SAFETY_RANK: dict[str, int] = {
    "BLOCK": 3,
    "ALLOW_WITH_INSULATION": 2,
    "ALLOW": 1,
}

# 温层向下兼容矩阵：所需温层 -> 前置仓可承接的温层集合（例如常温品可由冷藏仓代管，冻品不可由冷藏/常温仓承接）
DIRECT_ZONE_COMPAT: dict[str, tuple[str, ...]] = {
    ThermalZone.FROZEN.value: (ThermalZone.FROZEN.value,),
    ThermalZone.CHILLED.value: (ThermalZone.CHILLED.value,),
    ThermalZone.AMBIENT.value: (ThermalZone.AMBIENT.value, ThermalZone.CHILLED.value),
}

DEFAULT_TRANSIT_LIMITS: dict[str, float] = {
    ThermalZone.FROZEN.value: 45.0,
    ThermalZone.CHILLED.value: 65.0,
    ThermalZone.AMBIENT.value: 120.0,
}


def rule_matches_candidate(
    rule: ThermalRuleSpec,
    candidate: FusedCandidate,
    mesh_node: ThermalMeshNode,
) -> bool:
    """判断单条温层规则是否命中当前候选商品与前置仓节点状态。"""
    if rule.target_sku_id is not None and rule.target_sku_id != candidate.sku_id:
        return False
    if rule.target_zone is not None and rule.target_zone.lower() != candidate.temp_zone.lower():
        return False
    if rule.min_ambient_temp_c is not None and mesh_node.ambient_temp_c < rule.min_ambient_temp_c:
        return False
    if rule.max_transit_min is not None and mesh_node.estimated_transit_min <= rule.max_transit_min:
        return False
    return True


def compute_thermal_margin(
    required_zone: str,
    mesh_node: ThermalMeshNode,
    transit_limits: dict[str, float],
) -> float:
    """计算温层履约安全裕度（0.0~1.0），综合在途时长与高温衰减。"""
    limit = max(float(transit_limits.get(required_zone, 60.0)), 1.0)
    ambient_penalty = 0.0
    if required_zone in {ThermalZone.FROZEN.value, ThermalZone.CHILLED.value} and mesh_node.ambient_temp_c > 28.0:
        ambient_penalty = min(0.35, (mesh_node.ambient_temp_c - 28.0) * 0.025)
    time_ratio = mesh_node.estimated_transit_min / limit
    raw_margin = 1.0 - 0.75 * time_ratio - ambient_penalty
    return max(0.0, min(1.0, raw_margin))


def build_intrinsic_mesh_rules(
    candidate: FusedCandidate,
    mesh_node: ThermalMeshNode,
    transit_limits: dict[str, float],
) -> list[ThermalRuleSpec]:
    """根据前置仓硬件温区能力与在途时效生成基础温层网格规则。"""
    req_zone = ThermalZone.parse(candidate.temp_zone).value
    compat_zones = DIRECT_ZONE_COMPAT[req_zone]
    supported = set(mesh_node.supported_zones)
    intrinsic: list[ThermalRuleSpec] = []

    direct_ok = any(z in supported for z in compat_zones)
    if direct_ok:
        intrinsic.append(
            ThermalRuleSpec(
                rule_id=f"MESH_COMPAT_{mesh_node.depot_id}_{req_zone}",
                rule_kind="DEFAULT_MESH_COMPAT",
                action="ALLOW",
                reason_code="THERMAL_MESH_COMPATIBLE",
            )
        )
    elif (
        req_zone == ThermalZone.CHILLED.value
        and ThermalZone.AMBIENT.value in supported
        and mesh_node.insulated_pack_available
        and mesh_node.estimated_transit_min <= mesh_node.max_insulated_transit_min
    ):
        intrinsic.append(
            ThermalRuleSpec(
                rule_id=f"INSULATED_FALLBACK_{mesh_node.depot_id}",
                rule_kind="INSULATED_PACK_OVERRIDE",
                action="ALLOW_WITH_INSULATION",
                reason_code="THERMAL_INSULATED_FALLBACK",
            )
        )
    else:
        intrinsic.append(
            ThermalRuleSpec(
                rule_id=f"COLD_BREAK_{mesh_node.depot_id}_{req_zone}",
                rule_kind="COLD_CHAIN_BREAK_BLOCK",
                action="BLOCK",
                reason_code="THERMAL_ZONE_UNSUPPORTED",
            )
        )

    limit_min = float(transit_limits.get(req_zone, DEFAULT_TRANSIT_LIMITS[req_zone]))
    if mesh_node.estimated_transit_min > limit_min:
        intrinsic.append(
            ThermalRuleSpec(
                rule_id=f"TRANSIT_OVERFLOW_{mesh_node.depot_id}_{req_zone}",
                rule_kind="TRANSIT_SLA_GUARD",
                action="BLOCK",
                reason_code="THERMAL_TRANSIT_TIMEOUT",
            )
        )
    return intrinsic


def arbitrate_thermal_rules(
    candidate: FusedCandidate,
    mesh_node: ThermalMeshNode,
    custom_rules: list[ThermalRuleSpec],
    transit_limits: dict[str, float] | None = None,
) -> tuple[ThermalDecision, bool]:
    """对命中的所有温层规则按显式优先级晶格做确定性冲突仲裁（TRAP-19）。

    排序键为 `(rule_priority 降序, action_safety_rank 降序, rule_id 升序)`，
    保证无论规则列表以何种顺序传入，高风险拦截规则恒压倒宽松放行规则。
    """
    limits = transit_limits or DEFAULT_TRANSIT_LIMITS
    req_zone = ThermalZone.parse(candidate.temp_zone).value
    matched: list[ThermalRuleSpec] = build_intrinsic_mesh_rules(candidate, mesh_node, limits)
    for rule in custom_rules:
        if rule_matches_candidate(rule, candidate, mesh_node):
            matched.append(rule)

    def _priority_key(rule: ThermalRuleSpec) -> tuple[int, int, str]:
        base_prio = RULE_PRIORITY_LATTICE.get(rule.rule_kind, 20)
        action_rank = ACTION_SAFETY_RANK.get(rule.action, 1)
        return (-base_prio, -action_rank, rule.rule_id)

    ordered = sorted(matched, key=_priority_key)
    winner = ordered[0]
    win_priority = RULE_PRIORITY_LATTICE.get(winner.rule_kind, 20)

    distinct_actions = {r.action for r in matched}
    had_conflict = ("BLOCK" in distinct_actions) and (
        "ALLOW" in distinct_actions or "ALLOW_WITH_INSULATION" in distinct_actions
    )

    passed = winner.action != "BLOCK"
    requires_insulation = winner.action == "ALLOW_WITH_INSULATION"
    margin = compute_thermal_margin(req_zone, mesh_node, limits) if passed else 0.0
    if requires_insulation:
        margin = round(margin * 0.85, 4)

    decision = ThermalDecision(
        sku_id=candidate.sku_id,
        lot_id=candidate.lot_id,
        depot_id=candidate.depot_id,
        required_zone=req_zone,
        passed=passed,
        reason_code=winner.reason_code,
        winning_rule_id=winner.rule_id,
        winning_priority=win_priority,
        thermal_margin_score=margin,
        matched_rule_ids=tuple(r.rule_id for r in ordered),
        requires_insulated_pack=requires_insulation,
    )
    return decision, had_conflict


def evaluate_thermal_batch(
    candidates: list[FusedCandidate],
    mesh_nodes: dict[str, ThermalMeshNode],
    custom_rules: list[ThermalRuleSpec],
    transit_limits: dict[str, float] | None = None,
) -> ThermalBatchReport:
    """批量校验候选集合的温层网格兼容性并汇总冲突仲裁次数。"""
    passed: list[ThermalDecision] = []
    rejected: list[ThermalDecision] = []
    conflicts = 0

    for cand in candidates:
        node = mesh_nodes.get(cand.depot_id)
        if node is None:
            rejected.append(
                ThermalDecision(
                    sku_id=cand.sku_id,
                    lot_id=cand.lot_id,
                    depot_id=cand.depot_id,
                    required_zone=cand.temp_zone,
                    passed=False,
                    reason_code="THERMAL_DEPOT_NODE_MISSING",
                    winning_rule_id="MISSING_MESH_NODE",
                    winning_priority=100,
                    thermal_margin_score=0.0,
                    matched_rule_ids=("MISSING_MESH_NODE",),
                    requires_insulated_pack=False,
                )
            )
            continue

        decision, had_conflict = arbitrate_thermal_rules(
            candidate=cand,
            mesh_node=node,
            custom_rules=custom_rules,
            transit_limits=transit_limits,
        )
        if had_conflict:
            conflicts += 1
        if decision.passed:
            passed.append(decision)
        else:
            rejected.append(decision)

    return ThermalBatchReport(
        passed_decisions=tuple(passed),
        rejected_decisions=tuple(rejected),
        conflict_arbitrations=conflicts,
    )
