"""A17 · 真样本外前瞻验证：用 2026-11 的真实行情检验 A16 的 rev1 横截面。

## 为什么这真的是样本外

Sprint 9 全部研究数据的最后一天是 **2026-10-31**（`_tmp/panel.npz` 的 end）。
本脚本用币安公开 API 拉 **2026-11-01 之后** 的 1h K 线聚合出日线。
这段时间从未参与任何参数选择、阈值设定或模型拟合。

## 押的是什么

不是"找个能赚钱的策略"，而是押**回测已知失败的那一族**：
rev1（1 日反转，层内按信号排序取多空两侧）。

A16 在 180 天块自助下的预期是 **−4.35bp/日**（$1M 档）、**−8.26bp/日**（$10M 档）。
如果换手成本估算正确，样本外应该复现"毛收益小正、净收益明显负"。
**如果样本外突然大幅盈利，先怀疑执行模型错了，而不是发现了 alpha。**

## 池子清洗（关键）

`exchangeInfo` 里 `contractType` 有 TRADIFI_PERPETUAL，
`underlyingType` 包含 EQUITY / COMMODITY / FX / INDEX 等。
这些是股票/商品/外汇代币，**不是 crypto**：交易时段仅限美股开盘、
资金费机制不同、与 crypto 的相关结构也不同。
研究数据里没有它们，必须剔除，否则等于换了一个实验。
"""
from __future__ import annotations

import json
import time
import urllib.request
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
SPRINT = HERE.parents[1]
CACHE = SPRINT / "_cache" / "oos"
OUT = SPRINT / "_out"

OP = urllib.request.build_opener(urllib.request.ProxyHandler({}))
FAPI = "https://fapi.binance.com"

# 研究数据的最后一天。之后的一切都是样本外。
RESEARCH_END = "2026-10-31"
START_MS = 1793491200000      # 2026-11-01 00:00 UTC


def get(url: str, retries: int = 4) -> object:
    last = None
    for k in range(retries):
        try:
            return json.loads(OP.open(url, timeout=60).read())
        except Exception as exc:                    # noqa: BLE001
            last = exc
            time.sleep(0.8 * (2 ** k))
    raise last if last else RuntimeError("fetch failed")


def crypto_perps() -> list[str]:
    """只要真正的 crypto 永续。剔除 TRADIFI（股票/商品/外汇/指数）。"""
    info = get(f"{FAPI}/fapi/v1/exchangeInfo")
    out = []
    for s in info["symbols"]:
        if s.get("contractType") != "PERPETUAL":
            continue
        if s.get("quoteAsset") != "USDT":
            continue
        if s.get("underlyingType") != "COIN":
            continue
        if s.get("status") != "TRADING":
            continue
        out.append(s["symbol"])
    return sorted(out)


def klines_1h(symbol: str, start_ms: int, end_ms: int) -> list[list]:
    """分页拉 1h K 线。Binance 单次上限 1500 根。"""
    out: list[list] = []
    cur = start_ms
    while cur < end_ms:
        url = (f"{FAPI}/fapi/v1/klines?symbol={symbol}&interval=1h"
               f"&startTime={cur}&limit=1500")
        batch = get(url)
        if not batch:
            break
        out += batch
        nxt = batch[-1][0] + 3_600_000
        if nxt <= cur:
            break
        cur = nxt
        if len(batch) < 1500:
            break
        time.sleep(0.12)          # 权重友好
    return [r for r in out if r[0] < end_ms]


def daily_from_1h(rows: list[list], now_ms: int | None = None) -> list[list[float]]:
    """1h → 日线：[day_ms, o, h, l, c, qv]。UTC 00:00 切日。

    ## 必须丢弃未走完的那一天

    如果不丢，当日不足 24 小时的 bar 会被当成完整交易日：
    拉取时刻是 UTC 06:32 就只算了 6.5 小时，那根"收盘价"是半天价。
    它随后会作为 `ret[t]` 进入信号、再被下一日用 `ret[t+1]` 兑现，
    让收益率凭空多出一个半日跳空。实测这一项让 mom20 虚增 8.4bp/日。

    `now_ms` 显式传入便于测试；缺省用挂钟时间。
    """
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    buckets: dict[int, list] = {}
    for r in rows:
        if int(r[6]) >= now:          # 这根 1h bar 还没收盘
            continue
        d = (int(r[0]) // 86_400_000) * 86_400_000
        buckets.setdefault(d, []).append(r)
    out = []
    for d in sorted(buckets):
        b = buckets[d]
        # 当天必须覆盖到最后：若最后一根 bar 的收盘时间早于 now 但不足一天，
        # 说明这一天还没走完（例如 23 根），同样丢弃。
        if len(b) < 24:
            continue
        o = float(b[0][1])
        h = max(float(x[2]) for x in b)
        l = min(float(x[3]) for x in b)
        c = float(b[-1][4])
        qv = sum(float(x[7]) for x in b)
        out.append([d, o, h, l, c, qv])
    return out