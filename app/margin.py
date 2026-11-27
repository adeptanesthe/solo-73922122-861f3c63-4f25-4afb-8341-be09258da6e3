"""期货跨期保证金演练 —— 保证金计算引擎（纯函数，无 Flask 依赖）。

规则（全部以人民币元为单位）：

1. 每个合约月（近月 near / 远月 far）的净持仓每手计 100 元，
   即单边保证金 = 100 * |净持仓手数|。
2. 近月与远月方向相反的持仓，每配成一对可减收 80 元（跨期对冲优惠）：
   配对数 = min(|近月净持仓|, |远月净持仓|)，但仅在两者符号相反时成立。
3. 总保证金 = 100*(|near| + |far|) - 80*配对数。

上限试算（找“最高保证金”）：
    给定当前净持仓与全部活动挂单，考虑每张单“从 0 手到剩余手数”的任意成交
    手数组合，返回其中的最高保证金及一组达到该值的成交手数。

线性时间精确算法（活动单数 N 至多 200，计算量 O(N)）：
    把 (近月, 远月) 平面按象限与对冲区分成 6 个区域，保证金 M 在每个区域内
    都是线性函数（见 LINEAR_PIECES），且凸性保证 M 在全平面上恰好等于这 6 个
    线性片的逐点最大值：M(x, y) = max_k L_k(x, y)。

    每张挂单成交 q_i ∈ [0, remaining_i]（整数），最终持仓
    (x, y) = (near0, far0) + Σ q_i·(Δnear_i, Δfar_i) 是 q 的线性函数，
    代入任一线性片 L_k 后得到关于 q 的线性函数：

        L_k(x, y) = 常数项 + Σ_i c_{k,i}·q_i,  c_{k,i} = a_k·Δnear_i + b_k·Δfar_i

    线性函数在盒子 ∏[0, remaining_i] 上的最大值在顶点取得，且各维相互独立：
    c_{k,i} > 0 取 q_i = remaining_i，否则取 q_i = 0。于是每片只需对 N 张单
    做一次线性扫描即可求出该片在盒子上的最大值与达成手数；再对 6 片取最大，
    就是 M 在整个盒子（含全部整数格点）上的严格最大值。

    总工作量为 6 次 O(N) 扫描，即 O(N)，随活动单数线性增长；返回的成交手数
    与顶点枚举同构（每张单要么 0 手、要么全部剩余手数）。测试中另用
    ``worst_case_bruteforce`` 对随机小场景做逐手全枚举交叉验证。
"""

from __future__ import annotations

from typing import Sequence

#: 每手单边保证金（元）
MARGIN_PER_LOT = 100
#: 每对反向跨期持仓的减收金额（元）
SPREAD_DISCOUNT_PER_PAIR = 80

#: 保证金函数的 6 个线性片：(片名称, 近月系数 a, 远月系数 b)。
#:
#: 按 (x, y) = (近月净持仓, 远月净持仓) 所在区域划分：
#:   1. 双多 x>=0, y>=0：                M = 100x + 100y
#:   2. 双空 x<=0, y<=0：                M = -100x - 100y
#:   3. 近多远空、对冲区 0<=x<=-y：      M = -20x + 100y（y 为负）
#:   4. 近多远空、远月净空主导 -y<=x：   M = 100x - 20y
#:   5. 近空远多、对冲区 0<=y<=-x：      M = 100x - 20y（x 为负）
#:   6. 近空远多、近月净空主导 -x<=y：   M = -20x + 100y
#:
#: 凸性保证 M(x, y) 在全平面等于这 6 个线性函数的逐点最大值（边界上相邻片
#: 取值相等），因此逐片求盒子最大值再取最大，即得全局精确最大值。
LINEAR_PIECES: tuple[tuple[str, int, int], ...] = (
    ("both_long", 100, 100),       # x >= 0, y >= 0
    ("both_short", -100, -100),    # x <= 0, y <= 0
    ("near_long_hedged", -20, 100),    # x >= 0 >= y, x <= -y
    ("far_short_dominant", 100, -20),  # x >= 0 >= y, -y <= x
    ("near_short_hedged", 100, -20),   # y >= 0 >= x, y <= -x
    ("near_short_dominant", -20, 100),  # y >= 0 >= x, -x <= y
)


def spread_pairs(near: int, far: int) -> int:
    """近月、远月净持仓中可配成跨期对冲的对数（方向相反才配对）。"""
    if near == 0 or far == 0:
        return 0
    if (near > 0) == (far > 0):
        return 0  # 同向不配对
    return min(abs(near), abs(far))


def margin_requirement(near: int, far: int) -> int:
    """给定两月净持仓（手，带方向），返回应缴保证金（元）。"""
    pairs = spread_pairs(near, far)
    return MARGIN_PER_LOT * (abs(near) + abs(far)) - SPREAD_DISCOUNT_PER_PAIR * pairs


def apply_fills(
    near0: int,
    far0: int,
    orders: Sequence[dict],
    quantities: Sequence[int],
) -> tuple[int, int]:
    """在期初净持仓上叠加一组成交手数，返回新的 (近月, 远月) 净持仓。

    orders 中每张单为带 ``near_delta`` / ``far_delta``（每手对净持仓的带符号
    增量）与剩余手数字段的 dict；quantities 为与之一一对应的成交手数。
    """
    near, far = near0, far0
    for order, qty in zip(orders, quantities):
        near += order["near_delta"] * qty
        far += order["far_delta"] * qty
    return near, far


def worst_case(
    near0: int,
    far0: int,
    orders: Sequence[dict],
) -> dict:
    """线性时间精确求最高保证金（6 次线性扫描，复杂度 O(N)）。

    返回 dict::

        {
          "max_margin": int,            # 最高保证金（元）
          "fills": [int, ...],          # 一组达到该值的成交手数（与 orders 对齐）
          "near_position": int,         # 该组合下的近月净持仓
          "far_position": int,          # 该组合下的远月净持仓
          "pairs": int,                 # 该组合下的对冲配对数
          "evaluations": int,           # 评估的线性片数（固定 6，与单数无关）
          "active_orders": int,         # 参与试算的活动挂单数
        }

    每张单的成交手数只会取 0 或其剩余手数（盒子顶点）；没有活动挂单时
    fills 为空，结果就是当前持仓的保证金。
    """
    n = len(orders)
    best = {
        "max_margin": -1,
        "fills": [0] * n,
        "near_position": near0,
        "far_position": far0,
        "pairs": spread_pairs(near0, far0),
        "evaluations": len(LINEAR_PIECES),
        "active_orders": n,
    }

    # 对每个线性片 L(x, y) = a*x + b*y，代入持仓关于成交手数的线性式后，
    # 第 i 张单每手的系数为 c_i = a*Δnear_i + b*Δfar_i；c_i > 0 时全成交
    # 才能最大化该片，否则不成交。各维独立，一次扫描即可。
    for _name, a_coef, b_coef in LINEAR_PIECES:
        near, far = near0, far0
        quantities = [0] * n
        for i, order in enumerate(orders):
            coefficient = a_coef * order["near_delta"] + b_coef * order["far_delta"]
            if coefficient > 0:
                qty = order["remaining"]
                quantities[i] = qty
                near += order["near_delta"] * qty
                far += order["far_delta"] * qty
        value = margin_requirement(near, far)
        if value > best["max_margin"]:
            best.update(
                max_margin=value,
                fills=quantities,
                near_position=near,
                far_position=far,
                pairs=spread_pairs(near, far),
            )

    # 防御性自检：6 片逐点最大必然等于真实保证金公式的结果
    check_near, check_far = apply_fills(near0, far0, orders, best["fills"])
    assert margin_requirement(check_near, check_far) == best["max_margin"]
    return best


def worst_case_bruteforce(
    near0: int,
    far0: int,
    orders: Sequence[dict],
) -> dict:
    """逐手枚举每张单 0..remaining 的所有成交组合（仅用于测试交叉验证）。

    复杂度为乘积级，只应在小 remaining / 小单数场景下调用。
    """
    n = len(orders)
    quantities = [0] * n
    best = {
        "max_margin": -1,
        "fills": [0] * n,
        "near_position": near0,
        "far_position": far0,
        "pairs": spread_pairs(near0, far0),
        "combinations": 0,
        "active_orders": n,
    }

    def enumerate_recursive(index: int) -> None:
        if index == n:
            near, far = apply_fills(near0, far0, orders, quantities)
            value = margin_requirement(near, far)
            best["combinations"] += 1
            if value > best["max_margin"]:
                best.update(
                    max_margin=value,
                    fills=list(quantities),
                    near_position=near,
                    far_position=far,
                    pairs=spread_pairs(near, far),
                )
            return
        for lots in range(orders[index]["remaining"] + 1):
            quantities[index] = lots
            enumerate_recursive(index + 1)

    enumerate_recursive(0)
    return best


def order_delta(kind: str, direction: str) -> tuple[int, int]:
    """返回 (近月每手增量, 远月每手增量)，带符号。

    kind: ``single``（单腿单）或 ``spread``（跨期单）
    direction: ``buy``（买入，净持仓增加）或 ``sell``（卖出，净持仓减少）
    """
    sign = 1 if direction == "buy" else -1
    if kind == "single":
        # 挂单时通过 leg 字段指定 near/far，由调用方决定落点
        raise ValueError("单腿单请使用 single_leg_delta")
    # 跨期单一买一卖：近月与远月方向相反、等量
    return sign, -sign


def single_leg_delta(leg: str, direction: str) -> tuple[int, int]:
    """单腿单的每手 (近月增量, 远月增量)。"""
    sign = 1 if direction == "buy" else -1
    if leg == "near":
        return sign, 0
    if leg == "far":
        return 0, sign
    raise ValueError(f"未知合约月: {leg!r}")


def describe_legs(kind: str, leg: str | None, direction: str) -> str:
    """供界面展示的合约腿文字，例如“近月买 +1 / 远月卖 -1（每手）”。"""
    cn_dir = {"buy": "买", "sell": "卖"}
    sign = "+" if direction == "buy" else "-"
    if kind == "spread":
        # 跨期单一买一卖：近月与远月方向相反、等量
        if direction == "buy":
            return "近月买 +1 / 远月卖 -1（每手）"
        return "近月卖 -1 / 远月买 +1（每手）"
    month = "近月" if leg == "near" else "远月"
    return f"{month}{cn_dir[direction]} {sign}1（每手）"
