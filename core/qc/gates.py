"""入库质检卡点：定义与状态常量。

这条链路回答的是「货从哪里开始算数」：在通过卡点之前，货已经存在（在工厂、
在海上、在月台），但**不能在账上变成可售**。系统此前的做法是到货即入账、
入账即可售，中间没有任何一道能卡住的地方，于是"标签贴错""内物装错"这类
问题只能在客户投诉时才被发现，代价是一次退货加一次差评。

八道卡点分两个阶段，顺序不可跳：

发货前（PRE_SHIP，货还在工厂/海外仓）
  1 入仓资格与商品状态核查  未使用/未开封/原包装完整/品类有 FBA 权限
  2 标签质检                FNSKU 覆盖 UPC/EAN、可扫、覆膜平整；外箱标与 Shipment ID/箱号对应
  3 包装合规                防窒息孔/警告、袋厚≥1.5 密耳、外箱牢固、重量尺寸达标
  4 抽样自检                仓管抽检≥10%、运营抽检 3%–5%，标签与实物一致

到仓（RECEIVING，货已在亚马逊仓月台）
  5 接收扫描                逐箱扫外箱标、逐件扫 FNSKU/UPC、核对数量
  6 外箱完好性              破损/水渍/严重变形 → 拒收或记 Shortage/Damaged
  7 内物一致性抽检          实物与 FNSKU 对应产品一致
  8 状态与合规复核          包装完整无磨损、标签位置正确、保质期≥3 个月

不合格不是"打个红标"就完了，必须落到三条回流路径之一——因为三者的下一步
完全不同：返工是自家车间能解决，调查要找平台/承运商取证，拒收只能转运重来。
把三者混成一个"异常"状态，运营就不知道该等谁。
"""

from __future__ import annotations

from dataclasses import dataclass

PHASE_PRE_SHIP = "pre_ship"
PHASE_RECEIVING = "receiving"

PHASE_LABELS = {
    PHASE_PRE_SHIP: "发货前",
    PHASE_RECEIVING: "到仓",
}

# 三条回流路径。命名按「谁动手」而不是按「出了什么问题」：
# 问题类型有几十种，但要动手的人只有三类（自己、平台/承运商、货代）。
ROUTE_REWORK = "rework"
ROUTE_INVESTIGATION = "investigation"
ROUTE_REJECTION = "rejection"

ROUTE_LABELS = {
    ROUTE_REWORK: "返工整改",
    ROUTE_INVESTIGATION: "调查取证",
    ROUTE_REJECTION: "拒收转运",
}

ROUTE_DESCRIPTIONS = {
    ROUTE_REWORK: "重贴标 / 换箱 / 补包装后回到同一卡点重检",
    ROUTE_INVESTIGATION: "货件 Closed 后提交 STN / EPOD 等证据，向平台或承运商追责",
    ROUTE_REJECTION: "拒收或严重破损，转运海外仓返工后重建货件、重新预约",
}

# 入库行的质检状态机。
# 一个刻意的设计：`ready_for_listing` 与 `sellable` 分开。
# 卡点全过只是"允许上架"，真正转可售是一个要留痕的人工动作——
# 合在一起会导致"最后一关点完的瞬间库存就变了"，事后查不出是谁放的货。
STATE_PRE_SHIP_QC = "pre_ship_qc"
STATE_READY_TO_SHIP = "ready_to_ship"
STATE_IN_TRANSIT = "in_transit"
STATE_RECEIVING_QC = "receiving_qc"
STATE_READY_FOR_LISTING = "ready_for_listing"
STATE_SELLABLE = "sellable"
STATE_REWORK = "rework"
STATE_INVESTIGATING = "investigating"
STATE_REJECTED = "rejected"

STATE_LABELS = {
    STATE_PRE_SHIP_QC: "发货前质检中",
    STATE_READY_TO_SHIP: "待建货件/预约",
    STATE_IN_TRANSIT: "在途",
    STATE_RECEIVING_QC: "到仓质检中",
    STATE_READY_FOR_LISTING: "待上架",
    STATE_SELLABLE: "可售",
    STATE_REWORK: "返工中",
    STATE_INVESTIGATING: "调查中",
    STATE_REJECTED: "拒收待转运",
}

# 异常态：卡点暂停，必须先关掉异常单才能继续检。
BLOCKED_STATES = (STATE_REWORK, STATE_INVESTIGATING, STATE_REJECTED)

# 阶段 → 该阶段的"进行中"状态。返工完成、异常关闭后回到这里。
PHASE_OPEN_STATE = {
    PHASE_PRE_SHIP: STATE_PRE_SHIP_QC,
    PHASE_RECEIVING: STATE_RECEIVING_QC,
}

# 阶段全过之后进入的状态。
PHASE_DONE_STATE = {
    PHASE_PRE_SHIP: STATE_READY_TO_SHIP,
    PHASE_RECEIVING: STATE_READY_FOR_LISTING,
}


@dataclass(frozen=True)
class Gate:
    """一道卡点。`requirement` 是判定口径，会原样返回给前端与审计。"""

    code: str
    phase: str
    seq: int
    name: str
    requirement: str
    default_route: str
    allowed_routes: tuple[str, ...]

    def as_dict(self) -> dict:
        return {
            "code": self.code,
            "phase": self.phase,
            "phase_label": PHASE_LABELS[self.phase],
            "seq": self.seq,
            "name": self.name,
            "requirement": self.requirement,
            "default_route": self.default_route,
            "allowed_routes": list(self.allowed_routes),
        }


GATES: tuple[Gate, ...] = (
    Gate(
        code="eligibility",
        phase=PHASE_PRE_SHIP,
        seq=1,
        name="入仓资格与商品状态核查",
        requirement="未使用 / 未开封 / 原包装完整 / 品类具备 FBA 权限",
        default_route=ROUTE_REWORK,
        allowed_routes=(ROUTE_REWORK,),
    ),
    Gate(
        code="label",
        phase=PHASE_PRE_SHIP,
        seq=2,
        name="标签质检",
        requirement="FNSKU 完全覆盖 UPC/EAN、可扫、平整覆膜；外箱标与 Shipment ID / 箱号一一对应",
        default_route=ROUTE_REWORK,
        allowed_routes=(ROUTE_REWORK,),
    ),
    Gate(
        code="packaging",
        phase=PHASE_PRE_SHIP,
        seq=3,
        name="包装合规",
        requirement="防窒息孔 / 警告齐全、袋厚 ≥1.5 密耳、外箱牢固无破损、重量尺寸达标",
        default_route=ROUTE_REWORK,
        allowed_routes=(ROUTE_REWORK,),
    ),
    Gate(
        code="sample_check",
        phase=PHASE_PRE_SHIP,
        seq=4,
        name="抽样自检",
        requirement="仓管抽检 ≥10%、运营抽检 3%–5%，核对标签与实物一致",
        default_route=ROUTE_REWORK,
        allowed_routes=(ROUTE_REWORK,),
    ),
    Gate(
        code="receive_scan",
        phase=PHASE_RECEIVING,
        seq=5,
        name="接收扫描",
        requirement="逐箱扫外箱标、开箱逐件扫 FNSKU / UPC、核对实收数量与货件申报",
        default_route=ROUTE_INVESTIGATION,
        allowed_routes=(ROUTE_INVESTIGATION,),
    ),
    Gate(
        code="carton_condition",
        phase=PHASE_RECEIVING,
        seq=6,
        name="外箱完好性检查",
        requirement="破损 / 水渍 / 严重变形 → 拒收，或标记 Shortage / Damaged 后继续",
        default_route=ROUTE_REJECTION,
        allowed_routes=(ROUTE_REJECTION, ROUTE_REWORK),
    ),
    Gate(
        code="inner_consistency",
        phase=PHASE_RECEIVING,
        seq=7,
        name="内物一致性抽检",
        requirement="实物与 FNSKU 对应产品一致，无错发、混装、缺件",
        default_route=ROUTE_INVESTIGATION,
        allowed_routes=(ROUTE_INVESTIGATION, ROUTE_REJECTION),
    ),
    Gate(
        code="compliance",
        phase=PHASE_RECEIVING,
        seq=8,
        name="状态与合规复核",
        requirement="包装完整无磨损、标签位置正确、保质期 ≥3 个月",
        default_route=ROUTE_REWORK,
        allowed_routes=(ROUTE_REWORK, ROUTE_REJECTION),
    ),
)

GATE_BY_CODE: dict[str, Gate] = {gate.code: gate for gate in GATES}
GATES_BY_PHASE: dict[str, tuple[Gate, ...]] = {
    phase: tuple(gate for gate in GATES if gate.phase == phase) for phase in (PHASE_PRE_SHIP, PHASE_RECEIVING)
}

RESULT_PASS = "pass"
RESULT_FAIL = "fail"
RESULT_NA = "na"  # 不适用（例如整批同款无外箱标），视同通过但要在证据里写理由
RESULTS = (RESULT_PASS, RESULT_FAIL, RESULT_NA)
PASSING_RESULTS = (RESULT_PASS, RESULT_NA)

# 不合格原因码。**判不合格必须选一个**，不接受只写一句备注：
# 原因码是回流路径与统计口径的入口——"标签不可扫"和"内物装错"都叫"不合格"，
# 但一个能返工、一个要向平台取证，混在一起就没人能统计"我们到底哪儿最常出问题"。
REASONS: dict[str, str] = {
    "not_new": "商品非全新 / 已开封",
    "no_fba_permission": "品类无 FBA 权限",
    "original_pack_damaged": "原包装破损",
    "fnsku_missing": "FNSKU 缺失或未覆盖 UPC/EAN",
    "label_unscannable": "标签不可扫",
    "label_mismatch": "标签与实物不符",
    "carton_label_mismatch": "外箱标与 Shipment ID / 箱号不符",
    "packaging_noncompliant": "包装不合规（袋厚 / 警告 / 尺寸）",
    "sample_inconsistent": "抽检标签与实物不一致",
    "quantity_mismatch": "实收数量与申报不符",
    "carton_damaged": "外箱破损",
    "carton_wet": "外箱水渍",
    "carton_deformed": "外箱严重变形",
    "inner_mismatch": "内物与 FNSKU 不一致",
    "shelf_life_short": "保质期不足 3 个月",
    "worn": "商品磨损 / 非新品状态",
    "other": "其他（在备注里说明）",
}


def gates_of(phase: str) -> tuple[Gate, ...]:
    return GATES_BY_PHASE[phase]


def first_pending_gate(phase: str, passed: set[str]) -> Gate | None:
    """按顺序找该阶段第一个没过的卡点。

    顺序强制的实现点：不允许跳过 A 直接检 B——不是"建议按顺序"，
    而是 C 的口径依赖 B 的结论（标签没过就检查内物一致性，等于假设标签是对的）。
    """
    for gate in gates_of(phase):
        if gate.code not in passed:
            return gate
    return None
