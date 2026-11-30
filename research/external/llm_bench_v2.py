"""P0-C v2：修复「0 次做空」这个结构性缺陷 + 扩大样本。

## v1 暴露的问题

`RESULTS_P0C.md` 里三组 LLM 一共 67 个交易决策，**SHORT = 0**。
同期 SOL 从 193 跌到 70.7（−63.38%），机械组做了 20 笔空。

根因不是模型不知道 SHORT 这个选项（system prompt 里写了），
而是**卡片目录里没有任何方向信息**：27 张卡的 thesis 全是中文描述，
模型选了 S22「趋势中等回抽至均线后继续」——纯做多语义——
然后自然就做多。

v1 结果里选卡分布：S22 ×21/27、S10 ×2、S07 ×2、S12 ×1、S14 ×1。
**没有一张是做空卡。**

## v2 改了什么（只有两处，都是修缺陷不是调参）

1. 卡片目录加 `direction` 字段：long / short / both。
   标注来自 registry 的 thesis 原文，不凭感觉：
     short: S11 UTAD（派发完成、下行）、S13 SOW+LPSY（空头入场点）
     both:  S01/S02/S03/S04/S05/S06/S07/S08/S14/S15/S16/S17/S18/
            S19/S20/S21/S24/S27/S28/S29（结构、反转、突破类本身双向）
     long:  S10 Spring（吸筹上行）、S12 SOS+LPS（多头入场）、
            S22 Trend Pullback（趋势回抽）、S23 Momentum Continuation
2. system prompt 加一条硬约束：选的卡方向必须与 action 一致；
   均线空头排列时 SHORT 是合法且常见的选择。

**没有改**：快照构造、执行引擎、成本、风险预算、判据、bootstrap。
这些在 v1 已经固定，改了就不可比。

## 扩样本

v1 的 78 个决策点只产出 14–29 笔成交，全部 INSUFFICIENT。
v2 把决策间隔从 30 根降到 15 根（5 天 → 2.5 天），
并跑 3 个币，每个币 2400 根 → 160 决策点 × 3 币 = 480 决策点/组。
三组 LLM = 1440 次调用（约为 v1 的 6 倍）。

**这不是「扩币池凑独立验证」**：统计单位仍是逐笔收益，
扩样本只是为了 bootstrap 有足够笔数。相关性问题已在 `evidence.py` 记录。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
CARDS_DIR = HERE.parent / "cards"
for p in (str(CARDS_DIR), str(HERE)):
    if p not in sys.path:
        sys.path.insert(0, p)

import engine as E            # noqa: E402
import runner as R            # noqa: E402
import llm_bench as V1        # noqa: E402

DATA = CARDS_DIR / "data"
OUT = CARDS_DIR / "_out"
CACHE_PATH = OUT / "llm_cache_v2.json"
USAGE_PATH = OUT / "llm_usage_v2.json"

SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT")
N_BARS = 2400
LOOKBACK = 60
DECISION_EVERY = 15
MAX_HOLD = 30

# 方向标注。来自 registry thesis 原文，逐条人工归类，写在代码里可审计。
SHORT_CARDS = {"S11", "S13"}
LONG_CARDS = {"S10", "S12", "S22", "S23"}
# 其余可执行卡为双向结构卡


def card_catalog_v2() -> list[dict]:
    out = []
    for c in V1.card_catalog():
        if c["id"] in SHORT_CARDS:
            direction = "short"
        elif c["id"] in LONG_CARDS:
            direction = "long"
        else:
            direction = "both"
        out.append({**c, "direction": direction})
    return out


SYSTEM_V2 = V1.SYSTEM_BASE + (
    "\nAdditional hard rules:\n"
    "- A SHORT trade is equally valid. When price is below a falling MA50, "
    "SHORT is often the correct answer, not ABSTAIN.\n"
    "- If you output SHORT, the `card` you choose MUST have direction "
    "'short' or 'both'. If you output LONG, it MUST be 'long' or 'both'.\n"
    "- Never choose a direction-only card that contradicts your action.\n"
)

_usage: dict = {"calls": 0, "tokens_in": 0, "tokens_out": 0, "errors": 0}
_run_usage: dict = {"calls": 0, "tokens_in": 0, "tokens_out": 0, "errors": 0}


def _load_usage() -> None:
    if USAGE_PATH.exists():
        try:
            _usage.update(json.loads(USAGE_PATH.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, OSError):
            pass


def _save_usage() -> None:
    for k in ("calls", "tokens_in", "tokens_out", "errors"):
        _usage[k] = int(_usage.get(k, 0)) + _run_usage[k]
    USAGE_PATH.write_text(json.dumps(_usage, ensure_ascii=False, indent=1),
                          encoding="utf-8")


def llm_decide_v2(snap: dict, group: str, cache: dict,
                  key: str) -> tuple[dict, str]:
    """与 v1 相同，但用 v2 卡片目录与 system prompt。"""
    payload = {"snapshot": snap}
    if group in ("C", "D"):
        payload["strategy_cards"] = card_catalog_v2()
    if group == "D":
        payload["verified_methodology"] = V1.methodology_memory()

    user = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    # v2 前缀：v1 缓存不能复用，因为 prompt 变了
    h = hashlib.sha256((group + "|v2|" + user).encode("utf-8")).hexdigest()[:20]
    ck = f"v2:{group}:{h}"
    if ck in cache:
        return {**cache[ck], "_status": "CACHE"}, "CACHE"
    if not key:
        return {"action": "ABSTAIN", "reason": "no key"}, "NO_KEY"

    body = {
        "model": V1.MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_V2},
            {"role": "user", "content": user},
        ],
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "max_tokens": 700,
    }
    req = urllib.request.Request(
        V1.API_BASE, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {key}"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    # **重试 3 次。** v1 全量跑的时候 ETH 156 次决策全部 URLError，
    # 但脚本把它们静默转成了 ABSTAIN——于是报告里 ETH「保守地一笔不做」，
    # 实际是网络抖动导致一次都没调用成功。这种错误比崩溃危险得多。
    last_err = ""
    for attempt in range(3):
        _run_usage["calls"] += 1
        try:
            with opener.open(req, timeout=90) as r:
                resp = json.loads(r.read().decode("utf-8", errors="replace"))
            break
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError,
                OSError) as e:
            last_err = f"{type(e).__name__}:{str(e)[:60]}"
            _run_usage["errors"] += 1
            # 指数退避，避免把限流打成更严重的限流
            if attempt < 2:
                time.sleep(1.5 * (2 ** attempt))
    else:
        # **三次都失败就不产生任何交易决策。**
        # 不能返回 ABSTAIN：ABSTAIN 是「模型看了行情后选择放弃」，
        # API_ERROR 是「根本没看到行情」，两者在统计上完全不同。
        return {"action": "ERROR", "reason": f"api_error:{last_err}"}, \
               "API_ERROR"

    u = resp.get("usage") or {}
    _run_usage["tokens_in"] += int(u.get("prompt_tokens") or 0)
    _run_usage["tokens_out"] += int(u.get("completion_tokens") or 0)
    try:
        content = resp["choices"][0]["message"]["content"]
        d = json.loads(content[content.find("{"):content.rfind("}") + 1])
    except (KeyError, IndexError, ValueError, TypeError):
        return {"action": "ABSTAIN", "reason": "invalid json"}, "INVALID_JSON"

    ok, why = validate_v2(d, group)
    if not ok:
        return {"action": "ABSTAIN", "reason": why}, "INVALID_FIELDS"
    cache[ck] = d
    return d, "OK"


def validate_v2(d: dict, group: str) -> tuple[bool, str]:
    """在 v1 校验基础上，加一条**方向一致性**检查。"""
    ok, why = V1.validate_decision(d, group)
    if not ok:
        return ok, why
    action = str(d.get("action", "")).upper()
    if action == "ABSTAIN":
        return True, ""
    if group in ("C", "D"):
        card = d.get("card")
        dirs = {c["id"]: c["direction"] for c in card_catalog_v2()}
        cd = dirs.get(card, "")
        want = "short" if action == "SHORT" else "long"
        if cd not in (want, "both"):
            return False, f"card={card}({cd}) 与 action={action} 方向冲突"
    return True, ""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0,
                    help="只跑前 N 个决策点，用于小规模验证")
    ap.add_argument("--symbols", nargs="*", default=list(SYMBOLS))
    ap.add_argument("--every", type=int, default=DECISION_EVERY)
    args = ap.parse_args()

    key = os.environ.get("DEEPSEEK_API_KEY", "")
    cache = json.loads(CACHE_PATH.read_text(encoding="utf-8")) \
        if CACHE_PATH.exists() else {}
    _load_usage()
    if not key:
        print("缺 API key")
        return 1

    all_decisions: dict[str, list[dict]] = {g: [] for g in "ABCD"}
    all_recs: dict[str, list[dict]] = {g: [] for g in "ABCD"}
    candle_cache = {}
    cache_hits = 0
    t0 = time.time()

    for sym in args.symbols:
        p = DATA / f"{sym}_4h.csv"
        if not p.exists():
            print(f"跳过 {sym}：缺数据")
            continue
        candles = R.load(p)[-N_BARS:]
        candle_cache[sym] = candles
        idx = list(range(LOOKBACK - 1, len(candles) - 2, args.every))
        if args.limit:
            idx = idx[:args.limit]
        print(f"[{sym}] {len(candles)} 根，{len(idx)} 个决策点")

        for k, i in enumerate(idx):
            snap = V1.build_snapshot(candles, i)
            for g in ("A", "B", "C", "D"):
                if g == "A":
                    d, st = V1.mechanical_decision(snap), "RULE"
                else:
                    d, st = llm_decide_v2(snap, g, cache, key)
                    if st == "CACHE":
                        cache_hits += 1
                # 注意：**不需要 --retry-errors 开关**。
                # 成功的决策已在缓存里（秒回），失败的不写缓存（会重走网络）。
                # 所以直接全量重跑一遍就是「只补失败点」，且 recs 完整。
                all_recs[g].append({
                    "symbol": sym, "i": i, "status": st,
                    "action": d.get("action"), "card": d.get("card"),
                    "reason": d.get("reason", ""),
                })
                if d.get("action") in ("LONG", "SHORT"):
                    window = candles[max(0, i - 14):i + 1]
                    atr = sum(c["h"] - c["l"] for c in window) / len(window)
                    sig = V1.decision_to_signal(d, candles[i]["c"], atr)
                    if sig:
                        all_decisions[g].append((sym, i, sig))
            if (k + 1) % 40 == 0:
                print(f"  {k + 1}/{len(idx)}  "
                      f"耗时 {time.time() - t0:.0f}s  缓存命中 {cache_hits}")

    CACHE_PATH.write_text(json.dumps(cache, ensure_ascii=False, indent=1),
                          encoding="utf-8")
    _save_usage()

    print()
    print("=" * 88)
    print("v2 四组对照（决策层统计，先看行为是否修好）")
    print("=" * 88)
    import collections
    for g in "ABCD":
        acts = collections.Counter(r["action"] for r in all_recs[g])
        cards = collections.Counter(r.get("card") for r in all_recs[g]
                                    if r["action"] in ("LONG", "SHORT"))
        print(f"[{g}] {dict(acts)}")
        print(f"     选卡 {dict(cards.most_common(6))}")

    print()
    print("=" * 88)
    print("回测结果")
    print("=" * 88)
    out = {}
    for g in "ABCD":
        by_sym = {}
        for sym in args.symbols:
            if sym not in candle_cache:
                continue
            decisions = {i: s for sy, i, s in all_decisions[g] if sy == sym}
            def sig_fn(i, ctx):
                return decisions.get(i)
            res = E.run(candle_cache[sym], card=f"V2_{g}", symbol=sym,
                        timeframe="4h", params={"group": g},
                        signal_fn=sig_fn, bar_hours=4, max_hold_bars=MAX_HOLD)
            by_sym[sym] = {
                "n": res.n_trades, "net": res.net_expectancy,
                "win": res.win_rate, "pf": res.profit_factor,
                "nets": [round(t.net_pct, 6) for t in res.trades],
            }
        # 合并三币逐笔做总体评估
        nets = [x for s in by_sym.values() for x in s["nets"]]
        if nets:
            ev = V1.__dict__["EV"] if "EV" in V1.__dict__ else None
            import evidence as EV
            r = EV.evaluate_net_pnl(nets)
            ci = f"[{r.ci_lo:+.3f},{r.ci_hi:+.3f}]"
            vd = r.verdict()[0].value
        else:
            ci, vd = "n/a", "NO_TRADES"
        print(f"[{g}] 成交 {len(nets):>4}  "
              f"均值 {sum(nets)/len(nets) if nets else 0:+.4f}%  CI {ci}  {vd}")
        for sym, s in by_sym.items():
            print(f"      {sym:<10} n={s['n']:>3}  {s['net']:+.4f}%  "
                  f"win={s['win']:.1f}%  PF={s['pf']:.2f}")
        out[g] = {"by_symbol": by_sym, "all_nets": nets,
                  "ci": ci, "verdict": vd, "recs": all_recs[g]}

    dest = OUT / "llm_bench_v2.json"
    dest.write_text(json.dumps({
        "symbols": args.symbols, "n_bars": N_BARS, "every": args.every,
        "limit": args.limit, "arms": out,
        "api_usage": _usage, "cache_hits": cache_hits,
        "cards_direction": {c["id"]: c["direction"]
                            for c in card_catalog_v2()},
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n写入 {dest}")
    print(f"耗时 {time.time() - t0:.0f}s，累计调用 {_usage['calls']}，"
          f"本次缓存命中 {cache_hits}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())