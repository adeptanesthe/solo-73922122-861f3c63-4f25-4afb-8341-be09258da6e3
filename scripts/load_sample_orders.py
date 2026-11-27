#!/usr/bin/env python3
"""合成挂单样例载入脚本 —— 只使用演练台现有 HTTP 接口，无需额外依赖。

用法：

    # 1. 先用 docker compose up 启动演练台（默认 http://localhost:8000）
    python scripts/load_sample_orders.py                 # 载入 8 笔精选合成挂单
    python scripts/load_sample_orders.py --base-url http://localhost:8000
    python scripts/load_sample_orders.py --fill-to 200   # 精选单 + 自动补满到 200 笔

脚本流程（全部通过 /api/setup 与 /api/orders 完成）：
    1. POST /api/setup 重置演练，写入充足资金与期初净持仓；
    2. 逐笔 POST /api/orders 挂出合成委托（单腿 / 跨期、买 / 卖混合）；
    3. GET /api/state 打印活动挂单数、最高保证金及一组达成上限的单号与成交手数。

若某笔委托因资金不足被拒（HTTP 422），脚本会打印拒单回执中的试算结果，
且服务端账面保持不变（可重新 setup 后再试）。
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request

#: 精选合成挂单：覆盖近月/远月、买/卖、单腿/跨期六种形态
SAMPLE_ORDERS = [
    {"kind": "single", "leg": "near", "direction": "buy", "lots": 3},
    {"kind": "single", "leg": "near", "direction": "sell", "lots": 2},
    {"kind": "single", "leg": "far", "direction": "buy", "lots": 4},
    {"kind": "single", "leg": "far", "direction": "sell", "lots": 1},
    {"kind": "spread", "direction": "buy", "lots": 5},
    {"kind": "spread", "direction": "sell", "lots": 2},
    {"kind": "single", "leg": "near", "direction": "buy", "lots": 10},
    {"kind": "spread", "direction": "buy", "lots": 10},
]

#: 补满 200 笔时循环使用的委托模板（单笔仍限 1..10 手）
FILL_TEMPLATES = [
    {"kind": "single", "leg": "near", "direction": "buy", "lots": 1},
    {"kind": "single", "leg": "far", "direction": "sell", "lots": 2},
    {"kind": "spread", "direction": "buy", "lots": 1},
    {"kind": "single", "leg": "near", "direction": "sell", "lots": 3},
    {"kind": "spread", "direction": "sell", "lots": 2},
    {"kind": "single", "leg": "far", "direction": "buy", "lots": 1},
]


def post_json(base_url: str, path: str, payload: dict) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        base_url.rstrip("/") + path,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def get_json(base_url: str, path: str) -> dict:
    with urllib.request.urlopen(base_url.rstrip("/") + path, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main() -> int:
    parser = argparse.ArgumentParser(description="载入合成挂单样例")
    parser.add_argument("--base-url", default="http://localhost:8000",
                        help="演练台地址（默认 http://localhost:8000）")
    parser.add_argument("--cash", type=int, default=10_000_000,
                        help="期初账户资金（默认 1000 万元，确保样例不会被拒）")
    parser.add_argument("--near", type=int, default=2, help="期初近月净持仓")
    parser.add_argument("--far", type=int, default=-1, help="期初远月净持仓")
    parser.add_argument("--fill-to", type=int, default=0,
                        help="若 >0，则在精选样例之后继续补挂到该活动单数（上限 200）")
    args = parser.parse_args()

    # 1. 重置演练
    status, snap = post_json(args.base_url, "/api/setup", {
        "cash": args.cash,
        "near_position": args.near,
        "far_position": args.far,
    })
    if status != 200:
        print(f"初始化失败（HTTP {status}）：{snap}", file=sys.stderr)
        return 1
    print(f"已重置演练：资金 {args.cash} 元，近月 {args.near:+d}，远月 {args.far:+d}")

    # 2. 挂精选样例
    accepted = 0
    for i, order in enumerate(SAMPLE_ORDERS, start=1):
        status, body = post_json(args.base_url, "/api/orders", order)
        if status == 200:
            accepted += 1
            oid = body["snapshot"]["orders"][-1]["id"]
            print(f"  挂单 #{i:>3} 成功 {oid}  {order}")
        else:
            print(f"  挂单 #{i:>3} 被拒（HTTP {status}）：{body.get('error')}")
            if "trial" in body:
                t = body["trial"]
                print(f"         试算上限 {t['projected_max_margin']} 元，"
                      f"缺口 {t['shortfall']} 元（账面版本 #{t['book_version']}）")

    # 3. 可选：补满到指定活动单数
    target = max(0, min(args.fill_to, 200))
    if target:
        current = len([o for o in get_json(args.base_url, "/api/state")["orders"]
                       if o["status"] == "active"])
        idx = 0
        while current < target:
            template = dict(FILL_TEMPLATES[idx % len(FILL_TEMPLATES)])
            status, body = post_json(args.base_url, "/api/orders", template)
            if status != 200:
                print(f"  补挂第 {current + 1} 笔失败（HTTP {status}）："
                      f"{body.get('error')}")
                break
            current += 1
            idx += 1
        print(f"已补挂到 {current} 笔活动委托")

    # 4. 拉取账面并打印上限组合（单号 + 成交手数）
    state = get_json(args.base_url, "/api/state")
    active = [o for o in state["orders"] if o["status"] == "active"]
    print("\n===== 载入后账面 =====")
    print(f"活动挂单：{len(active)} / {state['limits']['max_active_orders']} 笔，"
          f"单笔上限 {state['limits']['max_lots_per_order']} 手")
    print(f"当前保证金 {state['current_margin']} 元，"
          f"最高保证金 {state['max_margin']} 元，"
          f"资金余量 {state['headroom']} 元（账面版本 #{state['book_version']}）")
    print(f"线性片评估数 {state['worst_meta']['evaluations']}，"
          f"参与活动单 {state['worst_meta']['active_orders']} 笔")
    print("达到最高保证金的一组单号与成交手数：")
    for row in state["worst_fills"]:
        print(f"  单号 {row['order_id']}（#{row['seq']}，{row['legs_text']}）"
              f"成交 {row['fill_lots']} / 剩余 {row['remaining']} 手")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
