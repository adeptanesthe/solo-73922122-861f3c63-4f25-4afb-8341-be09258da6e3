"""Flask API 端到端测试：挂单、拒单试算、成交、撤单、上限重算、200 笔上限与并发语义。"""

import threading

import pytest

from app import create_app
from app.server import MAX_ACTIVE_ORDERS, MAX_LOTS_PER_ORDER


@pytest.fixture()
def client():
    app = create_app()
    app.config["TESTING"] = True
    return app.test_client()


def post(client, url, payload=None):
    return client.post(url, json=payload or {})


def setup(client, cash=2000, near=2, far=-1):
    resp = post(client, "/api/setup", {"cash": cash, "near_position": near, "far_position": far})
    assert resp.status_code == 200
    return resp.get_json()


def test_initial_state(client):
    data = client.get("/api/state").get_json()
    assert data["cash"] == 2000
    assert data["near_position"] == 2
    assert data["far_position"] == -1
    # 220 = 100*3 - 80
    assert data["current_margin"] == 220
    assert data["max_margin"] == 220
    assert data["orders"] == []
    assert data["limits"]["max_active_orders"] == 200
    assert data["limits"]["max_lots_per_order"] == 10
    assert data["book_version"] == 1
    assert data["worst_meta"]["evaluations"] == 6
    assert data["worst_meta"]["active_orders"] == 0


def test_place_single_order_and_worst_case(client):
    setup(client)
    # 近月买 3 手：全成交 => 近月 +5 远月 -1，600-80=520
    resp = post(client, "/api/orders", {
        "kind": "single", "leg": "near", "direction": "buy", "lots": 3,
    })
    assert resp.status_code == 200
    snap = resp.get_json()["snapshot"]
    order = snap["orders"][0]
    assert order["remaining"] == 3 and order["status"] == "active"
    assert snap["max_margin"] == 520
    # 账面与回执都列出单号和成交手数
    row = snap["worst_fills"][0]
    assert row["fill_lots"] == 3
    assert row["order_id"] == order["id"]
    assert snap["worst_meta"]["evaluations"] == 6
    assert snap["worst_meta"]["active_orders"] == 1
    assert snap["book_version"] == 2


def test_spread_order_legs(client):
    setup(client, cash=5000, near=0, far=0)
    resp = post(client, "/api/orders", {
        "kind": "spread", "direction": "buy", "lots": 4,
    })
    snap = resp.get_json()["snapshot"]
    # 全成交 => +4 / -4 => 800 - 320 = 480
    assert snap["max_margin"] == 480
    order = snap["orders"][0]
    assert "近月" in order["legs_text"] and "远月" in order["legs_text"]


def test_reject_order_when_over_cash_keeps_state_unchanged(client):
    setup(client, cash=300, near=0, far=0)
    before = client.get("/api/state").get_json()
    # 近月买 10 手 => 上限 1000 > 300，应拒单
    resp = post(client, "/api/orders", {
        "kind": "single", "leg": "near", "direction": "buy", "lots": 10,
    })
    assert resp.status_code == 422
    body = resp.get_json()
    trial = body["trial"]
    assert trial["accepted"] is False
    assert trial["projected_max_margin"] == 1000
    assert trial["shortfall"] == 700
    candidate_rows = [f for f in trial["fills"] if f["is_candidate"]]
    assert len(candidate_rows) == 1
    # 回执含单号（试挂单占位 id）与成交手数
    assert candidate_rows[0]["order_id"] == "trial"
    assert candidate_rows[0]["fill_lots"] == 10

    after = client.get("/api/state").get_json()
    # 原持仓和挂单照旧，账面版本不变
    assert after["orders"] == before["orders"]
    assert after["near_position"] == before["near_position"] == 0
    assert after["far_position"] == before["far_position"] == 0
    assert after["cash"] == before["cash"] == 300
    assert after["book_version"] == before["book_version"]
    # 拒单事件写入日志
    assert any("拒单" in line for line in after["logs"])


def test_trial_does_not_mutate_state(client):
    setup(client, cash=300, near=0, far=0)
    before = client.get("/api/state").get_json()
    resp = post(client, "/api/orders/trial", {
        "kind": "single", "leg": "near", "direction": "buy", "lots": 10,
    })
    assert resp.status_code == 200
    trial = resp.get_json()["trial"]
    assert trial["accepted"] is False
    # 回执带快照时点与账面版本
    assert trial["book_version"] == before["book_version"]
    assert isinstance(trial["as_of"], str) and trial["as_of"].endswith("Z")
    assert trial["active_orders"] == 1
    after = client.get("/api/state").get_json()
    assert after["orders"] == before["orders"]
    assert after["max_margin"] == before["max_margin"] == 0
    assert after["book_version"] == before["book_version"]


def test_trial_accepted_preview(client):
    setup(client, cash=5000)
    resp = post(client, "/api/orders/trial", {
        "kind": "spread", "direction": "buy", "lots": 2,
    })
    trial = resp.get_json()["trial"]
    assert trial["accepted"] is True
    assert trial["shortfall"] == 0


def test_trial_uses_point_in_time_snapshot(client):
    """试挂求解期间其他页面的成交可以先入账，试挂仍反映快照时点账面。"""
    setup(client, cash=5000, near=0, far=0)
    # 先挂一张近月买 5 手
    oid = post(client, "/api/orders", {
        "kind": "single", "leg": "near", "direction": "buy", "lots": 5,
    }).get_json()["snapshot"]["orders"][0]["id"]
    version_before = client.get("/api/state").get_json()["book_version"]

    store = client.application.extensions["order_store"]
    captured = {}
    original = store._build_trial_result

    def slow_build(cash, near, far, active_orders, candidate, book_version, as_of):
        # 模拟试挂求解耗时：期间让另一线程把成交入账
        barrier.wait()
        result = original(cash, near, far, active_orders, candidate, book_version, as_of)
        captured["snapshot_version"] = book_version
        captured["snapshot_near"] = near
        captured["snapshot_remaining"] = active_orders[0]["remaining"]
        return result

    barrier = threading.Barrier(2)
    store._build_trial_result = slow_build

    trial_resp = {}

    def run_trial():
        trial_resp["body"] = post(client, "/api/orders/trial", {
            "kind": "single", "leg": "far", "direction": "buy", "lots": 2,
        }).get_json()["trial"]

    t = threading.Thread(target=run_trial)
    t.start()
    barrier.wait()  # 试挂已抓到快照、正在求解
    # 求解期间入账一笔成交（另一页面操作）
    fill_snap = post(client, f"/api/orders/{oid}/fill", {"lots": 3}).get_json()
    t.join()

    trial = trial_resp["body"]
    # 试挂基于快照时点：版本号是成交前的，活动单剩余仍为 5
    assert trial["book_version"] == version_before
    assert captured["snapshot_version"] == version_before
    assert captured["snapshot_near"] == 0
    assert captured["snapshot_remaining"] == 5
    # 成交确实已入账：账面版本推进、近月持仓 +3
    assert fill_snap["book_version"] == version_before + 1
    assert fill_snap["near_position"] == 3
    # 试挂结果基于旧快照（近月 0、原单剩余 5）：两张单全成交 => 5/2 => 700
    assert trial["projected_max_margin"] == 700
    assert trial["projected_near"] == 5 and trial["projected_far"] == 2
    fill_by_id = {f["order_id"]: f["fill_lots"] for f in trial["fills"]}
    assert fill_by_id[oid] == 5
    assert fill_by_id["trial"] == 2
    # 正式账面已推进到新版本，与试挂快照版本不同
    assert client.get("/api/state").get_json()["book_version"] == version_before + 1


def test_formal_order_judges_book_at_posting_time(client):
    """正式挂单按入账时账面判断：试挂通过后资金被其他成交占用，挂单仍可能被拒。"""
    setup(client, cash=600, near=0, far=0)
    # 先挂一张近月买 5 手（上限 500 <= 600，通过）
    oid = post(client, "/api/orders", {
        "kind": "single", "leg": "near", "direction": "buy", "lots": 5,
    }).get_json()["snapshot"]["orders"][0]["id"]
    # 试挂另一张近月买 2 手：快照上限 700 > 600，本就超资金
    trial = post(client, "/api/orders/trial", {
        "kind": "single", "leg": "near", "direction": "buy", "lots": 2,
    }).get_json()["trial"]
    assert trial["accepted"] is False

    # 入账成交让当前保证金上升后，正式挂单按入账时账面拒单，持仓委托不变
    post(client, f"/api/orders/{oid}/fill", {"lots": 5})
    before = client.get("/api/state").get_json()
    resp = post(client, "/api/orders", {
        "kind": "single", "leg": "far", "direction": "buy", "lots": 2,
    })
    assert resp.status_code == 422
    after = client.get("/api/state").get_json()
    assert len(after["orders"]) == len(before["orders"]) == 1
    assert after["book_version"] == before["book_version"]


def test_fill_single_updates_position_and_remaining(client):
    setup(client)
    oid = post(client, "/api/orders", {
        "kind": "single", "leg": "near", "direction": "buy", "lots": 3,
    }).get_json()["snapshot"]["orders"][0]["id"]

    resp = post(client, f"/api/orders/{oid}/fill", {"lots": 2})
    snap = resp.get_json()
    assert snap["near_position"] == 4   # 2 + 2
    assert snap["far_position"] == -1
    order = snap["orders"][0]
    assert order["filled"] == 2 and order["remaining"] == 1
    assert order["status"] == "active"
    # 上限随剩余手数重算：再成交 1 手 => 5/-1 => 520
    assert snap["max_margin"] == 520

    # 余下 1 手成交后单据置为 filled
    snap = post(client, f"/api/orders/{oid}/fill", {"lots": 1}).get_json()
    assert snap["orders"][0]["status"] == "filled"
    assert snap["orders"][0]["remaining"] == 0
    assert snap["near_position"] == 5
    # 无活动挂单，上限回到当前保证金
    assert snap["max_margin"] == snap["current_margin"] == 520


def test_spread_fill_is_synchronized(client):
    setup(client, cash=5000, near=0, far=0)
    oid = post(client, "/api/orders", {
        "kind": "spread", "direction": "buy", "lots": 5,
    }).get_json()["snapshot"]["orders"][0]["id"]

    snap = post(client, f"/api/orders/{oid}/fill", {"lots": 3}).get_json()
    assert snap["near_position"] == 3
    assert snap["far_position"] == -3
    order = snap["orders"][0]
    assert order["filled"] == 3 and order["remaining"] == 2


def test_fill_validation(client):
    setup(client)
    oid = post(client, "/api/orders", {
        "kind": "single", "leg": "near", "direction": "buy", "lots": 2,
    }).get_json()["snapshot"]["orders"][0]["id"]

    # 超过剩余手数
    resp = post(client, f"/api/orders/{oid}/fill", {"lots": 3})
    assert resp.status_code == 400
    # 零或负数
    assert post(client, f"/api/orders/{oid}/fill", {"lots": 0}).status_code == 400
    # 已成交完的单据不可再成交
    post(client, f"/api/orders/{oid}/fill", {"lots": 2})
    resp = post(client, f"/api/orders/{oid}/fill", {"lots": 1})
    assert resp.status_code == 400


def test_cancel_only_removes_unfilled_part(client):
    setup(client)
    oid = post(client, "/api/orders", {
        "kind": "single", "leg": "far", "direction": "sell", "lots": 4,
    }).get_json()["snapshot"]["orders"][0]["id"]
    # 先成交 1 手
    snap = post(client, f"/api/orders/{oid}/fill", {"lots": 1}).get_json()
    assert snap["far_position"] == -2  # -1 - 1

    # 撤余单：只撤剩余 3 手，已成交保留
    snap = post(client, f"/api/orders/{oid}/cancel").get_json()
    order = snap["orders"][0]
    assert order["status"] == "cancelled"
    assert order["filled"] == 1
    assert order["remaining"] == 0
    assert snap["far_position"] == -2
    # 撤单后重算：无活动挂单，上限 = 当前保证金；当前 2 / -2 => 400-160=240
    assert snap["max_margin"] == 240
    assert snap["current_margin"] == 240

    # 已撤单据不能再撤/再成交
    assert post(client, f"/api/orders/{oid}/cancel").status_code == 400
    assert post(client, f"/api/orders/{oid}/fill", {"lots": 1}).status_code == 400


def test_order_constraints(client):
    setup(client, cash=10_000_000, near=0, far=0)

    # 单笔超过 10 手
    resp = post(client, "/api/orders", {
        "kind": "single", "leg": "near", "direction": "buy", "lots": MAX_LOTS_PER_ORDER + 1,
    })
    assert resp.status_code == 400

    # 非法类型 / 方向 / 缺腿
    assert post(client, "/api/orders", {"kind": "futures", "direction": "buy", "lots": 1}).status_code == 400
    assert post(client, "/api/orders", {"kind": "single", "direction": "buy", "lots": 1}).status_code == 400
    assert post(client, "/api/orders", {"kind": "spread", "direction": "hold", "lots": 1}).status_code == 400
    # 浮点与字符串数字的严格校验
    assert post(client, "/api/orders", {
        "kind": "single", "leg": "near", "direction": "buy", "lots": 1.5,
    }).status_code == 400

    # 挂满 200 笔后第 201 笔被拒
    for i in range(MAX_ACTIVE_ORDERS):
        ok = post(client, "/api/orders", {
            "kind": "single", "leg": "near", "direction": "buy", "lots": 1,
        })
        assert ok.status_code == 200
    snap = client.get("/api/state").get_json()
    assert len([o for o in snap["orders"] if o["status"] == "active"]) == 200
    overflow = post(client, "/api/orders", {
        "kind": "single", "leg": "near", "direction": "buy", "lots": 1,
    })
    assert overflow.status_code == 400
    assert "上限" in overflow.get_json()["error"]

    # 成交一笔释放名额后可再挂
    first_id = snap["orders"][0]["id"]
    post(client, f"/api/orders/{first_id}/fill", {"lots": 1})
    again = post(client, "/api/orders", {
        "kind": "single", "leg": "near", "direction": "buy", "lots": 1,
    })
    assert again.status_code == 200


def test_setup_validation_and_reset(client):
    # 负资金不允许
    resp = post(client, "/api/setup", {"cash": -1, "near_position": 0, "far_position": 0})
    assert resp.status_code == 400
    # 非整数
    resp = post(client, "/api/setup", {"cash": 1.5, "near_position": 0, "far_position": 0})
    assert resp.status_code == 400

    snap = setup(client, cash=100, near=-3, far=3)
    assert snap["cash"] == 100
    assert snap["near_position"] == -3 and snap["far_position"] == 3
    # -3/+3 完全配对：600 - 240 = 360，期初已超资金 -> 页面可见缺口
    assert snap["current_margin"] == 360
    assert snap["headroom"] == 100 - 360
    assert snap["book_version"] == 1


def test_index_page_renders(client):
    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "期货跨期保证金演练" in html
    assert "app.js" in html


def test_full_workflow_invariant_margin_never_exceeds_cash_after_accept(client):
    """被接受的挂单，其任何部分成交后当前保证金都不应超过当时资金（上限约束的推论）。"""
    setup(client, cash=800, near=1, far=0)

    # 挂两张单：跨期买 2 手、近月卖 3 手
    r1 = post(client, "/api/orders", {"kind": "spread", "direction": "buy", "lots": 2})
    assert r1.status_code == 200
    r2 = post(client, "/api/orders", {"kind": "single", "leg": "near", "direction": "sell", "lots": 3})
    assert r2.status_code == 200
    ids = [o["id"] for o in client.get("/api/state").get_json()["orders"]]

    # 随意顺序、部分数量成交，每步检查资金约束
    post(client, f"/api/orders/{ids[0]}/fill", {"lots": 2})
    snap = client.get("/api/state").get_json()
    assert snap["current_margin"] <= snap["cash"]

    post(client, f"/api/orders/{ids[1]}/fill", {"lots": 1})
    snap = client.get("/api/state").get_json()
    assert snap["current_margin"] <= snap["cash"]

    post(client, f"/api/orders/{ids[1]}/fill", {"lots": 2})
    snap = client.get("/api/state").get_json()
    assert snap["current_margin"] <= snap["cash"]
    assert snap["max_margin"] == snap["current_margin"]


def test_concurrent_mixed_operations_keep_state_consistent(client):
    """并发试挂 / 挂单 / 成交 / 撤单：不出现异常，账面恒等式始终成立。"""
    setup(client, cash=10_000_000, near=0, far=0)
    errors = []

    def worker(kind):
        try:
            for i in range(40):
                if kind == "trial":
                    r = post(client, "/api/orders/trial", {
                        "kind": "single", "leg": "near", "direction": "buy", "lots": 3,
                    })
                    assert r.status_code == 200
                elif kind == "place":
                    post(client, "/api/orders", {
                        "kind": "spread", "direction": "buy" if i % 2 else "sell",
                        "lots": (i % 10) + 1,
                    })
                else:
                    snap = client.get("/api/state").get_json()
                    active = [o for o in snap["orders"] if o["status"] == "active"]
                    if not active:
                        continue
                    order = active[i % len(active)]
                    if kind == "fill":
                        post(client, f"/api/orders/{order['id']}/fill",
                             {"lots": min(1, order["remaining"])})
                    else:
                        post(client, f"/api/orders/{order['id']}/cancel")
                # 每步后账面必须自洽
                snap = client.get("/api/state").get_json()
                assert snap["max_margin"] >= snap["current_margin"]
                assert len([
                    o for o in snap["orders"] if o["status"] == "active"
                ]) <= MAX_ACTIVE_ORDERS
        except Exception as exc:  # noqa: BLE001 - 测试线程需要收集所有错误
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(kind,))
        for kind in ("trial", "place", "fill", "cancel")
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors

    # 最终账面：按各单成交手数重算的持仓/保证金与页面一致
    snap = client.get("/api/state").get_json()
    near = far = 0
    for o in snap["orders"]:
        sign = 1 if o["direction"] == "buy" else -1
        if o["kind"] == "spread":
            near += sign * o["filled"]
            far -= sign * o["filled"]
        elif o["leg"] == "near":
            near += sign * o["filled"]
        else:
            far += sign * o["filled"]
    assert near == snap["near_position"]
    assert far == snap["far_position"]
    assert snap["book_version"] >= 1
