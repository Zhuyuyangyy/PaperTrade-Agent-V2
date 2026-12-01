"""A03 追问：价格 1 根正自相关（动量）到底是什么？

## 为什么要做这个

A03 的 H9-04 发现「反转头寸 h=1 亏 0.11–0.13bp，NW t = −4.16 ~ −6.56」，
即**价格 1 根收益正自相关**。报告里我猜了一句「这可能是 OFI 当根推价的残影」。

A02 用安慰剂检验反驳了这个猜测：`ofi_1` 在 h=1 的 IC ≈ +0.0045（噪声量级），
而**延迟 1 根后变成 −0.0147，强度是当期的 3.2 倍**。也就是说单根 OFI 自己
并没有稳定的正向信息。那么「残影」这个说法就没有证据。

那价格 1 根正自相关到底是什么？本脚本检验三个候选解释：

1. **OFI 残影**：r[t+1] 的可预测性由 ofi[t] 中介。检验：控制 ofi[t] 后，
   r[t] 的系数是否消失。
2. **订单拆分（metaorder slicing）**：大单被切成多笔逐步成交，造成价格连续同向。
   检验：动量是否随**成交量**单调增强。
3. **纯粹噪声/微观结构**：都不成立，那么动量应当与成交量、OFI 都无关。

符号约定：`ofi = 2·taker_buy_volume/volume − 1 ∈ [−1, 1]`，>0 表示主动买占优。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
S9 = HERE.parent
sys.path.insert(0, str(S9))
sys.path.insert(0, str(HERE))

import A03_engine as E          # noqa: E402
import A03_run as R             # noqa: E402

OUT = S9 / "_out" / "momentum_source.json"
BP = 1e4


def build(arr: dict) -> dict:
    """构造 r1、ofi、量比，全部对齐到「t 根收盘可观测」。"""
    c, v, tbv = arr["c"], arr["v"], arr["tbv"]
    r1 = E.ret_1_bp(arr)
    # ofi：主动买占比映射到 [-1,1]；成交量 0 的根置 nan
    with np.errstate(divide="ignore", invalid="ignore"):
        ofi = np.where(v > 0, 2.0 * tbv / v - 1.0, np.nan)
    # 量比：相对过去 60 根均量
    N = len(v)
    vr = np.full(N, np.nan)
    for i in range(60, N):
        m = np.mean(v[i - 60:i])
        if m > 0:
            vr[i] = v[i] / m
    return dict(r1=r1, ofi=ofi, vr=vr)


def corr(x: np.ndarray, y: np.ndarray) -> float:
    m = np.isfinite(x) & np.isfinite(y)
    if m.sum() < 1000:
        return float("nan")
    return float(np.corrcoef(x[m], y[m])[0, 1])


def ols(y: np.ndarray, X: list[np.ndarray]) -> tuple[np.ndarray, np.ndarray, int]:
    """带截距的 OLS。返回 (系数, 朴素 t 值, 有效样本数)。

    注意：这里只用朴素 t 值做**相对比较**（系数衰减多少），
    本脚本不据此下显著性结论——真正的显著性在 A03_run 里用 NW 算。
    """
    m = np.isfinite(y)
    for x in X:
        m &= np.isfinite(x)
    yv = y[m]
    A = np.column_stack([np.ones(int(m.sum()))] + [x[m] for x in X])
    beta, *_ = np.linalg.lstsq(A, yv, rcond=None)
    resid = yv - A @ beta
    n, k = A.shape
    if n <= k:
        return beta, np.full(k, np.nan), n
    s2 = float(resid @ resid) / (n - k)
    cov = s2 * np.linalg.pinv(A.T @ A)
    with np.errstate(invalid="ignore", divide="ignore"):
        tval = beta / np.sqrt(np.diag(cov))
    return beta, tval, n


def run_symbol(sym: str) -> dict:
    arr, health = R.load_minute(sym)
    d = build(arr)
    r1, ofi, vr = d["r1"], d["ofi"], d["vr"]

    # 目标：r[t+1]
    r_next = np.r_[r1[1:], np.nan]

    out = dict(symbol=sym, drift_pct=health["drift_pct"], bars=health["bars"])

    # ---- 解释 0：原始自相关
    out["autocorr_r1"] = corr(r1, r_next)
    out["corr_ofi_next_r1"] = corr(ofi, r_next)      # OFI 对下一根的直接预测力
    out["corr_ofi_same_r1"] = corr(ofi, r1)          # OFI 与当根收益（同期，必然很高）

    # ---- 解释 1：OFI 残影 —— 控制 ofi[t] 后 r[t] 系数是否衰减
    b0, t0, n0 = ols(r_next, [r1])                   # r_next ~ 1 + r1
    b1, t1, n1 = ols(r_next, [r1, ofi])              # r_next ~ 1 + r1 + ofi
    out["beta_r1_univariate"] = float(b0[1])
    out["t_r1_univariate"] = float(t0[1])
    out["beta_r1_control_ofi"] = float(b1[1])
    out["t_r1_control_ofi"] = float(t1[1])
    out["beta_ofi_control_r1"] = float(b1[2])
    out["t_ofi_control_r1"] = float(t1[2])
    out["r1_coef_shrinkage_pct"] = (float((1 - b1[1] / b0[1]) * 100)
                                    if abs(b0[1]) > 1e-12 else None)
    out["n_obs"] = n0

    # ---- 解释 2：订单拆分 —— 动量是否随成交量单调增强
    bins = []
    ok = np.isfinite(r1) & np.isfinite(r_next) & np.isfinite(vr)
    qs = np.nanpercentile(vr[ok], [20, 40, 60, 80])
    labels = ["q1_最低量", "q2", "q3", "q4", "q5_最高量"]
    edges = [-np.inf, *qs, np.inf]
    for k in range(5):
        m = ok & (vr > edges[k]) & (vr <= edges[k + 1])
        if m.sum() < 500:
            continue
        bins.append(dict(bucket=labels[k], n=int(m.sum()),
                         beta=float(np.polyfit(r1[m], r_next[m], 1)[0]),
                         corr=corr(r1[m], r_next[m])))
    out["by_volume_regime"] = bins

    # ---- 解释 1b：动量是否随 ofi[t] 的强度改变（若 OFI 是主因，应单调）
    ob = []
    oedges = [-1.01, -0.6, -0.2, 0.2, 0.6, 1.01]
    olab = ["ofi<-0.6", "-0.6~-0.2", "-0.2~0.2", "0.2~0.6", "ofi>0.6"]
    for k in range(5):
        m = ok & (ofi > oedges[k]) & (ofi <= oedges[k + 1])
        if m.sum() < 500:
            continue
        ob.append(dict(bucket=olab[k], n=int(m.sum()),
                       beta=float(np.polyfit(r1[m], r_next[m], 1)[0]),
                       corr=corr(r1[m], r_next[m])))
    out["by_ofi_regime"] = ob

    # ---- 解释 2b：动量是否「累积」——过去 1 根 vs 过去 5 根同向时更强？
    # 订单拆分假说预测：连续同向的时间越长，后续延续概率越高（元订单未完成）
    r5 = np.full(len(r1), np.nan)
    for i in range(5, len(r1)):
        w = r1[i - 4:i + 1]
        if np.all(np.isfinite(w)):
            r5[i] = np.sum(w)
    same = np.sign(r1) == np.sign(r5)
    for lab, m in (("过去1根与5根同向", same),
                   ("过去1根与5根反向", ~same)):
        mm = ok & m
        if mm.sum() > 500:
            out.setdefault("by_sign_agreement", []).append(
                dict(bucket=lab, n=int(mm.sum()),
                     beta=float(np.polyfit(r1[mm], r_next[mm], 1)[0]),
                     corr=corr(r1[mm], r_next[mm])))
    return out


def main() -> None:
    res = {"question": "价格 1 根正自相关的来源",
           "tests": ["OFI 中介", "成交量（订单拆分）", "同向持续性"],
           "symbols": {}}
    for sym in R.SYMBOLS:
        res["symbols"][sym] = run_symbol(sym)
        s = res["symbols"][sym]
        print(f"[{sym}] autocorr(r1,r_next)={s['autocorr_r1']:+.4f}  "
              f"r1 系数 {s['beta_r1_univariate']:+.5f} → 控制 OFI 后 "
              f"{s['beta_r1_control_ofi']:+.5f} "
              f"(衰减 {s['r1_coef_shrinkage_pct']:+.1f}%)")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"写出 {OUT}")


if __name__ == "__main__":
    main()
