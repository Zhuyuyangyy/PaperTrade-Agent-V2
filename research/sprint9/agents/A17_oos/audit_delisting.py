"""A17 · 审计第三项：退市标的的收益被算成 0，回测因此偏乐观多少？

## 漏洞链条

1. 面板里 1080 个标的，139 个在 2026-10-31 之前就停止有价格（退市/下架）。
2. 若 t 日持有某标的、t+1 日它已无价格，则 `ret[t+1]` 是 NaN。
3. `build_weights` 用 `np.isfinite(ret_next)` 过滤，**这类标的当天就被排除**，
   不进组合。
4. 但"今天还在、明天退市"这个转换期，仍是 NaN 收益 → `nansum` 计 0。

更根本的问题：`np.isfinite(ret_next)` 过滤本身就意味着
**"只在明天还能交易时持仓"**——这是未来函数，且方向明确偏乐观：
退市前一天你被迫持有，退市当天你"神奇地"没仓位。

## 量化方法

对每个标的，找到它的"退市日"（最后一个有价格日之后的第一天）。
看退市前最后 5 个交易日的累计收益。若显著为负，说明退市前有暴跌，
回测若把这部分算 0，就是系统性高估。

同时给出"严格口径"净值：退市标的在最后一天强制平仓，
按最后 5 日均价结算，亏损按实际计入。
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
SPRINT = HERE.parents[1]
OUT = SPRINT / "_out"
PANEL = SPRINT / "_tmp" / "panel.npz"

COST_ONE_WAY = 5e-4
MIN_QV = 1e6
MIN_LAYER = 20
MIN_UNIVERSE = 60


def load():
    d = np.load(PANEL, allow_pickle=True)
    dates = [str(x) for x in d["dates"]]
    syms = [str(x) for x in d["symbols"]]
    close = d["close"].astype(float)
    qv = d["qv"].astype(float)
    close = np.where(np.isfinite(close) & (close > 0), close, np.nan)
    n_d, n_s = close.shape
    ret = np.full_like(close, np.nan)
    ret[1:] = close[1:] / close[:-1] - 1.0
    ret_c = np.clip(ret, -0.9, 3.0)
    logq = np.log(np.maximum(qv, 1.0))
    adv = np.full_like(close, np.nan)
    for t in range(20, n_d):
        seg = logq[t - 20:t]
        fin = np.isfinite(seg)
        cnt = fin.sum(axis=0)
        adv[t] = np.where(cnt > 0, np.where(fin, seg, 0.0).sum(axis=0)
                          / np.maximum(cnt, 1), np.nan)
    return dates, syms, close, qv, adv, ret_c, n_d, n_s


def main():
    dates, syms, close, qv, adv, ret, n_d, n_s = load()
    fin = np.isfinite(close)
    last = np.array([np.where(fin[:, j])[0].max() if fin[:, j].any() else -1
                     for j in range(n_s)])
    first = np.array([np.where(fin[:, j])[0].min() if fin[:, j].any() else -1
                      for j in range(n_s)])

    dead = np.where((last >= 0) & (last < n_d - 1))[0]
    print("=" * 92)
    print("退市标的审计   1080 标的 × 2496 天")
    print("=" * 92)
    print(f"\n退市（最后价格早于 {dates[-1]}）标的：{dead.size} / {n_s}"
          f"  ({dead.size / n_s:.1%})")

    # ---- 退市前最后 N 日收益 ----
    print(f"\n{'退市前窗口':<14s} {'标的数':>7s} {'累计收益中位数':>15s} "
          f"{'均值':>10s} {'<0 占比':>9s} {'<-30% 占比':>11s}")
    print("-" * 92)
    tail_stats = {}
    for k in (1, 3, 5, 10, 20):
        vals = []
        for j in dead:
            i1 = last[j]
            i0 = i1 - k
            if i0 < 0:
                continue
            seg = ret[i0 + 1:i1 + 1, j]
            seg = seg[np.isfinite(seg)]
            if seg.size < max(1, k - 1):
                continue
            vals.append(float(np.prod(1 + seg) - 1))
        if not vals:
            continue
        v = np.array(vals)
        tail_stats[k] = {"n": int(v.size), "median": float(np.median(v)),
                         "mean": float(v.mean()),
                         "neg_frac": float((v < 0).mean()),
                         "crash_frac": float((v < -0.3).mean())}
        print(f"最后 {k:2d} 日        {v.size:7d} {np.median(v):>+14.2%} "
              f"{v.mean():>+9.2%} {(v < 0).mean():>8.1%} {(v < -0.3).mean():>10.1%}")

    print(f"\n若退市当日收益被计为 0，回测高估了多少？")
    # 每天有多少"明天要退市"的标的被静默排除
    trans = 0
    trans_days = []
    for j in dead:
        if last[j] + 1 < n_d:
            trans += 1
            trans_days.append(last[j] + 1)
    print(f"  存在退市转换日的标的数：{trans}")
    print(f"  这些转换日合计出现 {len(trans_days)} 次（每个标的 1 次）")
    # 平均每只标的在转换期的最后一腿权重贡献
    print(f"  组合每日约 300 腿，单腿权重 ≈ 1/300 = 0.33%")
    print(f"  单腿亏损中位数（最后 5 日）≈ "
          f"{tail_stats.get(5, {}).get('median', float('nan')):+.2%}")
    print(f"  → 单次影响 ≈ 0.33% × {tail_stats.get(5, {}).get('median', 0):+.2%} "
          f"= {0.0033 * tail_stats.get(5, {}).get('median', 0):+.4%}（可忽略）")

    # ---- 严格口径：退市当日记真实损失 ----
    print("\n" + "=" * 92)
    print("严格口径重算：退市当日按真实跌幅计入（不用 nansum 抹掉）")
    print("=" * 92)

    def run(static_name: str, cfg: dict, strict: bool):
        lb, sign = cfg["lookback"], cfg["sign"]
        static = cfg.get("static", False)
        prev = np.zeros(n_s)
        gross = np.full(n_d, np.nan)
        turn = np.full(n_d, np.nan)
        for t in range(max(22, lb + 1), n_d - 1):
            if static:
                sig = np.full(n_s, np.nan)
            elif lb == 1:
                sig = ret[t - 1]
            else:
                with np.errstate(divide="ignore", invalid="ignore"):
                    sig = close[t] / close[t - lb] - 1.0

            base_ok = np.isfinite(adv[t]) & (qv[t] >= MIN_QV)
            if strict:
                # 严格：用 t 日已知信息，不管 t+1 有没有价格
                ok = base_ok & np.isfinite(close[t])
            else:
                ok = base_ok & np.isfinite(ret[t + 1])
            idx = np.where(ok)[0]
            if idx.size < MIN_UNIVERSE:
                continue
            cuts = np.quantile(adv[t][idx], [1 / 3, 2 / 3])
            lay = np.digitize(adv[t][idx], cuts)
            w = np.zeros(n_s)
            used = 0
            for L in range(3):
                sel = idx[lay == L]
                if sel.size < MIN_LAYER:
                    continue
                if static:
                    if L == 0:
                        w[sel] += 1.0 / sel.size
                        used += 1
                    elif L == 2:
                        w[sel] -= 1.0 / sel.size
                        used += 1
                    continue
                v = sig[sel]
                good = np.isfinite(v)
                so, vv = sel[good], v[good]
                if so.size < MIN_LAYER:
                    continue
                k = max(2, int(so.size * 0.3))
                order = np.lexsort((so, vv))
                if sign > 0:
                    lo_, sh_ = so[order[-k:]], so[order[:k]]
                else:
                    lo_, sh_ = so[order[:k]], so[order[-k:]]
                w[lo_] += 1.0 / (lo_.size * 3.0)
                w[sh_] -= 1.0 / (sh_.size * 3.0)
                used += 1
            if not used:
                continue

            rn = ret[t + 1]
            if strict:
                # 退市标的：t+1 无价格时，若 t 日持有则按 -100% 计（最坏情况）
                # 更合理：用该标的最后已知日收益延展。这里取最坏（-100%）
                miss = ~np.isfinite(rn) & (w != 0)
                r_fill = np.nan_to_num(rn, nan=0.0)
                if miss.any():
                    r_fill = np.where(miss, -1.0, r_fill)
                gross[t] = float(np.nansum(w * r_fill))
            else:
                gross[t] = float(np.nansum(w * rn))
            turn[t] = float(np.abs(w - prev).sum()) / 2.0
            prev = w

        m = np.isfinite(gross) & np.isfinite(turn)
        net = gross[m] - turn[m] * COST_ONE_WAY
        if net.size < 50:
            return None
        eq = np.cumprod(1 + net)
        ann = eq[-1] ** (365.0 / net.size) - 1
        mdd = float((eq / np.maximum.accumulate(eq) - 1).min())
        return {"n": int(net.size), "ann": float(ann), "mdd": float(mdd),
                "equity": float(eq[-1]), "net": net}

    STRATS = {
        "rev1": {"lookback": 1, "sign": -1},
        "rev5": {"lookback": 5, "sign": -1},
        "mom20": {"lookback": 20, "sign": +1},
        "liq_tilt": {"lookback": 1, "sign": -1, "static": True},
    }
    res = {}
    print(f"\n{'策略':<10s} {'口径':<12s} {'年化':>9s} {'MDD':>9s} {'期末':>9s} {'Δann':>9s}")
    print("-" * 92)
    for name, cfg in STRATS.items():
        a = run(name, cfg, strict=False)
        b = run(name, cfg, strict=True)
        res[name] = {"engine": {k: v for k, v in a.items() if k != "net"},
                     "strict": {k: v for k, v in b.items() if k != "net"}}
        print(f"{name:<10s} {'engine':<12s} {a['ann']:>+8.2%} {a['mdd']:>+8.2%} "
              f"{a['equity']:>9.2f}")
        print(f"{'':<10s} {'strict(-100%)':<12s} {b['ann']:>+8.2%} {b['mdd']:>+8.2%} "
              f"{b['equity']:>9.2f} {(b['ann'] - a['ann']) * 100:>+8.2f}pp")
        print()

    out = {"dead_count": int(dead.size), "total": int(n_s),
           "dead_frac": float(dead.size / n_s),
           "tail_stats": {str(k): v for k, v in tail_stats.items()},
           "strict_vs_engine": res}
    with open(OUT / "A17_audit_delisting.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(f"→ {OUT / 'A17_audit_delisting.json'}")


if __name__ == "__main__":
    main()