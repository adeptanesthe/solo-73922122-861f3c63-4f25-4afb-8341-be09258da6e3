"""保证金引擎单元测试：公式、跨期配对、O(N) 上限求解与暴力枚举交叉验证。"""

import itertools
import random
import time

import pytest

from app import margin


def make_order(near_delta, far_delta, remaining):
    return {
        "near_delta": near_delta,
        "far_delta": far_delta,
        "remaining": remaining,
    }


def test_margin_formula_basic():
    # 只有近月 3 手：3 * 100
    assert margin.margin_requirement(3, 0) == 300
    # 近月 +2、远月 -1：100*3 - 80*1 = 220
    assert margin.margin_requirement(2, -1) == 220
    # 近月 -2、远月 +1：同样 220
    assert margin.margin_requirement(-2, 1) == 220
    # 完全配对的反向持仓：+3 / -3 -> 600 - 240 = 360
    assert margin.margin_requirement(3, -3) == 360
    # 同向不配对：+3 / +2 -> 500
    assert margin.margin_requirement(3, 2) == 500
    # 空仓为 0
    assert margin.margin_requirement(0, 0) == 0


def test_spread_pairs():
    assert margin.spread_pairs(3, -2) == 2
    assert margin.spread_pairs(-3, 2) == 2
    assert margin.spread_pairs(3, 2) == 0
    assert margin.spread_pairs(0, -2) == 0
    assert margin.spread_pairs(2, 0) == 0


def test_deltas():
    # 跨期单：买 -> 近月 +1 远月 -1；卖 -> 近月 -1 远月 +1
    assert margin.order_delta("spread", "buy") == (1, -1)
    assert margin.order_delta("spread", "sell") == (-1, 1)
    # 单腿单
    assert margin.single_leg_delta("near", "buy") == (1, 0)
    assert margin.single_leg_delta("near", "sell") == (-1, 0)
    assert margin.single_leg_delta("far", "buy") == (0, 1)
    assert margin.single_leg_delta("far", "sell") == (0, -1)
    with pytest.raises(ValueError):
        margin.order_delta("single", "buy")


def test_worst_case_no_orders_equals_current():
    worst = margin.worst_case(2, -1, [])
    assert worst["max_margin"] == 220
    assert worst["fills"] == []
    assert worst["evaluations"] == len(margin.LINEAR_PIECES)
    assert worst["active_orders"] == 0


def test_worst_case_single_leg_order():
    # 期初空仓，挂一张近月买单 3 手：不成交 0 元，全成交 300 元 -> 上限 300
    orders = [make_order(1, 0, 3)]
    worst = margin.worst_case(0, 0, orders)
    assert worst["max_margin"] == 300
    assert worst["fills"] == [3]
    assert worst["near_position"] == 3
    # 解必须是盒子顶点：每单成交手数只能是 0 或剩余手数
    for qty, order in zip(worst["fills"], orders):
        assert qty in (0, order["remaining"])


def test_worst_case_spread_order():
    # 空仓 + 跨期买 4 手：全成交 => 近月 +4 远月 -4，800 - 320 = 480
    orders = [make_order(1, -1, 4)]
    worst = margin.worst_case(0, 0, orders)
    assert worst["max_margin"] == 480
    assert worst["fills"] == [4]
    assert worst["pairs"] == 4


def test_worst_case_mixed_scenario_manual():
    # 期初近月 +2、远月 -1（保证金 220）
    # 单 A：近月卖 2 手（delta -1, 0），全成交后 0/-1 => 100
    # 单 B：远月买 3 手（0, +1），全成交后 2/2  => 400（同向无配对）
    # A+B 全成交：0/2 => 200；只成交 B：2/2 => 400 为最高
    orders = [make_order(-1, 0, 2), make_order(0, 1, 3)]
    worst = margin.worst_case(2, -1, orders)
    assert worst["max_margin"] == 400
    assert worst["fills"] == [0, 3]
    assert (worst["near_position"], worst["far_position"]) == (2, 2)


def test_worst_case_solution_is_attainable_and_valid():
    """返回的成交手数必须合法（0 或剩余），且代入真实公式确实达到该保证金。"""
    rng = random.Random(20261127)
    deltas = [(1, 0), (-1, 0), (0, 1), (0, -1), (1, -1), (-1, 1)]
    for _ in range(50):
        n = rng.randint(1, 12)
        orders = [
            make_order(*rng.choice(deltas), rng.randint(1, 10)) for _ in range(n)
        ]
        near0 = rng.randint(-8, 8)
        far0 = rng.randint(-8, 8)
        worst = margin.worst_case(near0, far0, orders)
        assert len(worst["fills"]) == n
        for qty, order in zip(worst["fills"], orders):
            assert qty in (0, order["remaining"])
        near, far = margin.apply_fills(near0, far0, orders, worst["fills"])
        assert margin.margin_requirement(near, far) == worst["max_margin"]
        assert (near, far) == (worst["near_position"], worst["far_position"])


def test_worst_case_linear_matches_bruteforce_random():
    """大量随机小场景：O(N) 线性求解必须等于逐手全枚举的最大值。"""
    rng = random.Random(20261127)
    deltas = [(1, 0), (-1, 0), (0, 1), (0, -1), (1, -1), (-1, 1)]
    for scenario in range(300):
        n = rng.randint(0, 5)
        orders = []
        for _ in range(n):
            d = rng.choice(deltas)
            orders.append(make_order(d[0], d[1], rng.randint(1, 4)))
        near0 = rng.randint(-4, 4)
        far0 = rng.randint(-4, 4)

        linear = margin.worst_case(near0, far0, orders)
        brute = margin.worst_case_bruteforce(near0, far0, orders)
        assert linear["max_margin"] == brute["max_margin"], (
            f"场景 {scenario} 不一致: orders={orders}, near0={near0}, far0={far0}"
        )
        # 线性解给出的成交手数必须合法且确实达到该保证金
        assert len(linear["fills"]) == n
        for qty, order in zip(linear["fills"], orders):
            assert qty in (0, order["remaining"])
        near, far = margin.apply_fills(near0, far0, orders, linear["fills"])
        assert margin.margin_requirement(near, far) == linear["max_margin"]


def test_worst_case_linear_matches_bruteforce_larger():
    """更大网格（5 单、每单 0..5 共 6^5=7776 个格点）仍与逐手全枚举一致。"""
    rng = random.Random(4242)
    deltas = [(1, 0), (-1, 0), (0, 1), (0, -1), (1, -1), (-1, 1)]
    orders = [make_order(*rng.choice(deltas), 5) for _ in range(5)]
    near0, far0 = rng.randint(-6, 6), rng.randint(-6, 6)
    linear = margin.worst_case(near0, far0, orders)
    brute = margin.worst_case_bruteforce(near0, far0, orders)
    assert brute["combinations"] == 6 ** 5
    assert linear["max_margin"] == brute["max_margin"]


def test_bruteforce_enumerates_every_combination():
    orders = [make_order(1, 0, 2), make_order(0, 1, 3)]
    brute = margin.worst_case_bruteforce(0, 0, orders)
    # (2+1) * (3+1) = 12 种
    assert brute["combinations"] == 12


def test_full_grid_max_is_at_vertex_exhaustive():
    """对一个固定小场景，直接枚举整格点并验证最大值被顶点取到。"""
    orders = [make_order(1, -1, 3), make_order(-1, 0, 2)]
    near0, far0 = 1, -1
    values = {}
    for q1, q2 in itertools.product(range(4), range(3)):
        near, far = margin.apply_fills(near0, far0, orders, [q1, q2])
        values[(q1, q2)] = margin.margin_requirement(near, far)
    grid_max = max(values.values())
    linear = margin.worst_case(near0, far0, orders)
    assert linear["max_margin"] == grid_max
    # 顶点（每维取 0 或上限）中的最大值即整格最大值
    vertex_values = [values[(q1, q2)] for q1 in (0, 3) for q2 in (0, 2)]
    assert max(vertex_values) == grid_max


def test_200_orders_linear_time_and_constant_evaluations():
    """200 笔挂单（新上限）：只评估固定 6 个线性片，毫秒级完成且结果精确。"""
    orders = [make_order(1, -1, 10) for _ in range(200)]
    start = time.perf_counter()
    worst = margin.worst_case(0, 0, orders)
    elapsed = time.perf_counter() - start
    assert worst["active_orders"] == 200
    assert worst["evaluations"] == 6  # 与单数无关，不再是 2^N
    assert elapsed < 0.05
    # 200 张跨期买 10 手全成交 => +2000 / -2000 => 400000 - 160000 = 240000
    assert worst["max_margin"] == 240_000
    assert worst["fills"] == [10] * 200
    # 代入真实公式核对
    near, far = margin.apply_fills(0, 0, orders, worst["fills"])
    assert margin.margin_requirement(near, far) == 240_000


def test_200_mixed_orders_matches_bruteforce_on_reduced_quantities():
    """200 笔混合挂单：每单剩余压到 1 手后可全枚举（2^200 仍不可行，
    故改用“逐单加入 + 小网格暴力”的等价交叉验证：随机抽 12 单子场景暴力核对）。"""
    rng = random.Random(777)
    deltas = [(1, 0), (-1, 0), (0, 1), (0, -1), (1, -1), (-1, 1)]
    orders = [
        make_order(*rng.choice(deltas), rng.randint(1, 10)) for _ in range(200)
    ]
    near0, far0 = rng.randint(-20, 20), rng.randint(-20, 20)
    full = margin.worst_case(near0, far0, orders)
    # 整体结果必须可由返回手数达成
    near, far = margin.apply_fills(near0, far0, orders, full["fills"])
    assert margin.margin_requirement(near, far) == full["max_margin"]

    # 抽多个 4 单以内的子场景做逐手暴力交叉验证（最多 11^4 个格点）
    for _ in range(20):
        subset = rng.sample(orders, k=rng.randint(1, 4))
        sub_near0 = rng.randint(-10, 10)
        sub_far0 = rng.randint(-10, 10)
        sub_linear = margin.worst_case(sub_near0, sub_far0, subset)
        sub_brute = margin.worst_case_bruteforce(sub_near0, sub_far0, subset)
        assert sub_linear["max_margin"] == sub_brute["max_margin"]
