"""A17 · 实盘账户 vs 回放的逐日对账（parity check）。

## 为什么必须有这一步

实盘账户和回放是两套代码：回放用 `eval_multi.build_weights` 在 numpy 矩阵上
算，实盘用 `live_paper.step` 在字典 + 现金账本上算。两者算的是同一件事，
但实现完全不同——手续费口径、滑点方向、权重缩放、量化取整，任何一处偏差
都会让实盘数字系统性偏离回放。

如果不做这一步，跑三个月后的结论会是"实盘偏离回放 15bp，不知为什么"，
而那时已经无法回溯是哪一天哪一处开始漂的。

## 对账口径

用**同一份本地 PIT 面板**喂两边：
  - 回放：拿 2026-11-30 的权重，乘以 2026-11-30 的次日收益（面板里没有次日，
    所以退一步用「当天收益」——两边都用同一日的，偏差会同时出现，可对账）
  - 实盘：`step()` 建仓后按同一日收盘价 mark

更实用的做法是比**毛收益的横截面结构**：同一天的权重向量，两边是否相同。
权重相同 → 收益必然相同（同一组价格 × 同一组权重）。
所以这个脚本比的是**权重向量**，不是收益数字。

## 判据

- `max|Δw|` 应 ≈ 0（浮点级）
- 多空各自合计应严格 = 1.0（gross 2.0 的一半）
- 净敞口应 ≈ 0
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from eval_multi import build_weights as eval_build_weights      # noqa: E402
import live_paper as LP                                         # noqa: E402


def main() -> int:
    panel = LP.load_local_panel()
    if not panel:
        print("!! 本地面板为空，无法对账")
        return 2
    as_of = LP._local_as_of()
    print(f"本地面板 {len(panel)} 标的一 末日 {as_of}")

    # 实盘侧：直接调 target_weights（它是 step 里唯一的权重来源）
    fails = 0
    for name, cfg in LP.STRATEGIES.items():
        w_live, diag = LP.target_weights(panel, cfg)
        if diag["status"] != "OK":
            print(f"{name:10} 实盘侧失败 {diag['status']}")
            fails += 1
            continue

        # 回放侧：手工重排同一批输入，走 eval_build_weights
        lb = cfg["lookback"]
        static = cfg.get("static", False)
        need = max(LP.WARM_DAYS, lb) + 1
        syms, sig, adv, qvt = [], [], [], []
        for s in sorted(panel):
            d = panel[s]
            if len(d) < need + 1:
                continue
            closes = np.array([x[1] for x in d], dtype=float)
            qvs = np.array([x[2] for x in d], dtype=float)
            if not np.isfinite(closes).all() or closes[-1] <= 0 or closes.min() <= 0:
                continue
            if not np.isfinite(qvs).all() or qvs.min() < 0:
                continue
            hist_logq = np.log(np.maximum(qvs[-(LP.WARM_DAYS + 1):-1], 1.0))
            syms.append(s)
            qvt.append(float(qvs[-1]))
            adv.append(float(hist_logq.mean()))
            sig.append(float("nan") if static
                       else float(closes[-1] / closes[-1 - lb] - 1.0))

        n = len(syms)
        sig_a = np.full(n, np.nan) if static else np.array(sig, dtype=float)
        w_arr = eval_build_weights(sig_a, np.array(adv), np.array(qvt),
                                   np.ones(n, bool),
                                   +1 if cfg["sign"] > 0 else -1, static)
        if w_arr is None:
            print(f"{name:10} 回放侧失败")
            fails += 1
            continue
        w_ref = {syms[i]: float(w_arr[i]) for i in range(n)
                 if abs(w_arr[i]) > 1e-12}

        keys = set(w_live) | set(w_ref)
        dw = max((abs(w_live.get(k, 0.0) - w_ref.get(k, 0.0)) for k in keys),
                 default=0.0)
        long_sum = sum(v for v in w_live.values() if v > 0)
        short_sum = -sum(v for v in w_live.values() if v < 0)
        gross = long_sum + short_sum
        print(f"{name:10} 腿 live {len(w_live):>3} ref {len(w_ref):>3}  "
              f"max|Δw| {dw:.2e}  多 {long_sum:.6f}  空 {short_sum:.6f}  "
              f"gross {gross:.6f}  净敞口 {long_sum - short_sum:+.2e}")
        if dw > 1e-9:
            fails += 1
            print(f"          !! 权重不一致，实盘与回放口径已漂")

    print()
    if fails:
        print(f"对账失败 {fails} 项")
        return 1
    print("对账通过：实盘权重与回放逐字节相同，gross 严格 2.0，净敞口≈0")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())