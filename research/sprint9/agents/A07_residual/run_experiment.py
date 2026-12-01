"""H9-06 主实验：残差动量 / 残差反转 × 三种因子模型 × 三种中性口径。

    python -m research.sprint9.agents.A07_residual.run_experiment

产物：`research/sprint9/_out/residual_momentum.json`

## 两层结果，两种统计单位，必须分开看

**第一层：单币残差动量（走 `strategy_lab/core.py` 的 run_attempt）**
- 每笔成本后净收益 + CI（预注册口径）
- 扣掉「同期限持有」后的超额 + CI + p 值（这是能不能判 PASS 的唯一口径）
- 另外补三个诊断量：实际市场 beta、因子调整后的残差年化、残差净年化

第二层是判断「信号是否独立」的直接证据，第一层是判断「能不能赚钱」的口径。
两者都要报 —— 只报第一层会重演 Sprint 8（净收益好看、扣 beta 归零），
只报第二层会漏掉成本。

**第二层：横截面中性组合（numpy 直算，不走引擎）**
单币策略没法回答「三种中性口径差多少」，因为一个币不存在横截面。
所以另建一层：每天按信号构造横截面权重，三种中性各一套，
然后用**事后回归**量出实际残余 beta。

## 前视的三道防线

1. `factors.check_pit()` —— 截断未来数据重算，重叠区间必须逐位相同
2. `strategy_lab/core.py` 的严格成交口径 —— 信号收盘确认 → 次开成交
3. 组合层用开盘到开盘收益 + 换手成本，事后回归只出现在报告路径
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent      # research/sprint9/agents/A07_residual
SPRINT9 = HERE.parents[1]                   # research/sprint9
ROOT = HERE.parents[3]                      # 仓库根 PaperTrade-Agent-V2

for _p in (str(ROOT), str(ROOT / "research"), str(ROOT / "research" / "external"),
           str(ROOT / "research" / "tsmom"),
           str(ROOT / "research" / "strategy_lab"),
           str(HERE.parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import evidence as EV                      # noqa: E402
import run as tsmom_run                    # noqa: E402
import strategy_lab.core as core           # noqa: E402
from strategy_lab.core import FamilySpec, run_attempt   # noqa: E402

from A07_residual import factors as fx     # noqa: E402
from A07_residual import neutral as nt     # noqa: E402
from A07_residual.panel import load_primary, load_robust   # noqa: E402

OUT_DIR = SPRINT9 / "_out"
WORK = SPRINT9 / "_tmp" / "a07"

LOOKBACKS = (10, 20, 60)
MODELS = ("M1", "M2", "M3")
DIRECTIONS = ("mom", "rev")
MIN_FILLS = 10                 # 预注册门槛（spec.falsify_if / 登记簿沿用）
UNIVERSE_TAG = "15coin_2020-08_2025-05"
ROBUST_TAG = "14coin_exEOS_2020-08_2026-11"


def _redirect_lab_outputs() -> None:
    """把回测中间产物全部落到 sprint9 下。

    任务书要求只写 `research/sprint9/`。`strategy_lab.core.run_attempt`
    默认往 `research/strategy_lab/signals/` 和 `research/tsmom/specs/` 写，
    直接调会污染别人的目录。`run_engine` 读的是 `run` 模块的全局 SPECS，
    所以两处都要改。
    """
    tsmom_run.SPECS = WORK / "specs"
    tsmom_run.OUT = WORK / "engine_out"
    core.SPECS = tsmom_run.SPECS
    core.SIG_DIR = WORK / "signals"
    core.SPECS.mkdir(parents=True, exist_ok=True)
    core.SIG_DIR.mkdir(parents=True, exist_ok=True)
    tsmom_run.OUT.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# 统计工具
# ---------------------------------------------------------------------------

def _bb_means(x: np.ndarray, block: int = 20, iters: int = 3000,
              seed: int = 20261201) -> np.ndarray:
    """移动块 bootstrap 的重采样均值分布（向量化）。

    为什么用块：残差动量的持仓有惯性，日收益自相关明显。
    逐点 bootstrap 假设 iid，会把标准误压低、p 值虚低。
    块长 20 天 ≈ 一个月，覆盖 10/20 日回看期的持仓周期。

    **实现说明**：直接对「块均值」再取均值，而不是拼接成长度为 n 的序列
    再截断。两者对均值的估计只差最后不足一个块的权重，而这个差异
    远小于 bootstrap 本身的分辨力；换来的是 3000 次重采样从
    Python 循环变成一次 cumsum 索引，实测从 ~0.4s 降到 ~2ms，
    否则 2000+ 次调用会让整轮实验跑上一小时。
    """
    x = np.asarray(x, dtype=float)
    x = x[np.isfinite(x)]
    n = len(x)
    if n < 3 * block:
        return np.array([])
    nblk = n // block
    rng = np.random.default_rng(seed)
    starts = rng.integers(0, n - block + 1, size=(iters, nblk))
    cs = np.concatenate([[0.0], np.cumsum(x)])
    blk_sum = cs[starts + block] - cs[starts]
    return (blk_sum / block).mean(axis=1)


def block_p_value(x: np.ndarray, block: int = 20, iters: int = 3000,
                  seed: int = 20261201) -> float:
    """移动块 bootstrap 的单侧 p 值：P(重采样均值 <= 0)。"""
    m = _bb_means(x, block, iters, seed)
    if m.size == 0:
        return 1.0
    return float((m <= 0).mean())


def block_ci(x: np.ndarray, block: int = 20, iters: int = 3000,
             ci: float = 0.95, seed: int = 20261202) -> tuple[float, float]:
    """移动块 bootstrap 的双侧百分位区间。"""
    m = _bb_means(x, block, iters, seed)
    if m.size == 0:
        return (float("nan"), float("nan"))
    a = (1 - ci) / 2
    return (float(np.quantile(m, a)), float(np.quantile(m, 1 - a)))


def ols_beta(y: np.ndarray, X: np.ndarray, names: list[str]) -> dict:
    m = np.isfinite(y) & np.isfinite(X).all(axis=1)
    if m.sum() < 40:
        return {n: {"beta": None, "t": None} for n in names} | {"r2": None}
    yy = y[m]
    XX = np.column_stack([np.ones(m.sum()), X[m]])
    coef, *_ = np.linalg.lstsq(XX, yy, rcond=None)
    resid = yy - XX @ coef
    dof = max(1, len(yy) - XX.shape[1])
    s2 = float(resid @ resid) / dof
    try:
        se = np.sqrt(np.diag(s2 * np.linalg.inv(XX.T @ XX)))
    except np.linalg.LinAlgError:
        se = np.full(XX.shape[1], np.nan)
    out = {}
    for j, nm in enumerate(names, start=1):
        out[nm] = {"beta": round(float(coef[j]), 4),
                   "t": round(float(coef[j] / se[j]), 2) if se[j] > 0 else None}
    ss_tot = float(((yy - yy.mean()) ** 2).sum())
    out["r2"] = round(1.0 - float(resid @ resid) / ss_tot, 4) if ss_tot > 0 else None
    return out


# ---------------------------------------------------------------------------
# 第一层：单币残差动量（走统一实验台）
# ---------------------------------------------------------------------------

def _pos_fn(pos: np.ndarray):
    """把预算好的持仓数组包成 core.py 认的 `fn(closes, **params)`。

    这个闭包表面上看「没有读 closes」，但它满足契约的**实质要求**：
    `pos[i]` 只依赖 `closes[:i+1]`。因为 pos 是用 PIT 残差序列算出来的，
    而残差序列第 i 个值只用到 i 日及之前的收益与 i 日之前的窗口参数。
    `check_pit()` 是这条性质的实测证据，不靠声明。
    """
    def fn(closes, **_kw):
        n = len(closes)
        if len(pos) >= n:
            return [int(v) for v in pos[:n]]
        return [0] * (n - len(pos)) + [int(v) for v in pos]
    return fn


def _ck_path(tag: str, kind: str, sub: str) -> Path:
    d = WORK / "ck"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{tag}__{kind}__{sub}.json"


def _ck_load(p: Path):
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else None


def _ck_save(p: Path, obj) -> None:
    p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def run_single(panel, models: dict, tag: str, verbose: bool = True) -> list[dict]:
    """3 模型 × 3 回看期 × 2 方向 × N 币 = 单币残差动量实验。

    **按模型断点续跑**：每个模型跑完立刻落盘。原因是这台机器上
    同时有 5 个 Agent 在跑，长进程会被环境杀掉；重跑时命中缓存直接跳过，
    否则每次都要从 M1 重来。
    """
    rets = panel.rets
    cc = rets                                   # 收盘到收盘，与残差定义一致
    i_btc = panel.symbols.index("BTCUSDT")
    i_eth = panel.symbols.index("ETHUSDT")
    btc = cc[:, i_btc]
    eth = cc[:, i_eth]

    # 三个模型共用同一份「市场 beta」（对 BTC）来做 delta 中性与暴露报告，
    # 这样「市场」的定义不随模型漂移。
    m1 = models["M1"]
    beta_btc = m1.loadings[:, :, 0]             # T×N

    # 预先算好每个回看期的信号（按需，只算当前模型）
    rows: list[dict] = []
    t0 = time.time()
    for mn in MODELS:
        ck = _ck_path(tag, "single", mn)
        cached = _ck_load(ck)
        if cached is not None:
            rows.extend(cached)
            if verbose:
                print(f"  [{mn}] 命中缓存 {len(cached)} 行", flush=True)
            continue
        fm = models[mn]
        sigs = {n: nt.resid_momentum(fm.resid, n) for n in LOOKBACKS}
        start_idx = len(rows)
        for n in LOOKBACKS:
            S = sigs[n]
            for direction in DIRECTIONS:
                for i, sym in enumerate(panel.symbols):
                    if not fm.tradable[i]:
                        continue
                    pos = S[:, i].astype(int)
                    if direction == "rev":
                        pos = -pos
                    if not np.any(pos):
                        continue

                    spec = FamilySpec(
                        family=f"resid_{mn}",
                        name=f"resid_{mn}_n{n}_{direction}",
                        fn=_pos_fn(pos),
                        params={"model": mn, "n": n, "direction": direction},
                    )
                    att = run_attempt(spec, sym, panel.candles[sym])

                    # ---- 诊断层：全部用「pos 滞后一根」的严格对齐 ----
                    # pos[t-1] 在 t-1 收盘定，t 日持有
                    lag = np.concatenate([[0], pos[:-1]]).astype(float)
                    y_mkt = lag * cc[:, i]
                    y_res = lag * fm.resid[:, i]
                    # 成本：每次仓位变化 |Δpos| 收一份 fee（开 1 份、平 1 份、翻转 2 份）
                    # 仓位 t 日收盘才变 → 成交发生在 t+1，所以成本也滞后一根
                    dcost = nt.FEE_RATE * np.abs(
                        np.diff(np.concatenate([[0.0], pos.astype(float)])))
                    cost = np.concatenate([[0.0], dcost[:-1]])
                    y_net = y_mkt - cost
                    y_rnet = y_res - cost

                    mkt_reg = ols_beta(y_mkt, np.column_stack([btc, eth]),
                                       ["btc", "eth"])
                    res_ann = float(np.nanmean(y_res)) * 365 * 100
                    res_net_ann = float(np.nanmean(y_rnet)) * 365 * 100
                    res_ci = block_ci(y_res * 365 * 100)
                    res_net_ci = block_ci(y_rnet * 365 * 100)
                    p_res = block_p_value(y_res)

                    live = lag != 0
                    rows.append({
                        "universe": tag,
                        "model": mn,
                        "lookback": n,
                        "direction": direction,
                        "symbol": sym,
                        # --- 预注册口径（每笔） ---
                        "fills": att.fills,
                        "net_mean_pct": att.net_mean_pct,
                        "net_ci": list(att.net_ci) if att.net_ci else None,
                        "excess_mean_pct": att.excess_mean_pct,
                        "excess_ci": list(att.excess_ci) if att.excess_ci else None,
                        "p_value": att.p_value,
                        "exposure_pct": att.exposure_pct,
                        "error": att.error,
                        # --- 实际市场暴露（诊断） ---
                        "beta_btc_reg": mkt_reg["btc"]["beta"],
                        "beta_btc_t": mkt_reg["btc"]["t"],
                        "beta_eth_reg": mkt_reg["eth"]["beta"],
                        "beta_expo_timeavg": round(float(
                            np.nanmean(lag * beta_btc[:, i])), 4),
                        "time_in_market": round(float(live.mean()), 3),
                        # --- 因子调整后残差收益（年化，%） ---
                        "resid_ann_pct": round(res_ann, 2),
                        "resid_ann_ci": [round(res_ci[0], 2), round(res_ci[1], 2)],
                        "resid_net_ann_pct": round(res_net_ann, 2),
                        "resid_net_ann_ci": [round(res_net_ci[0], 2),
                                              round(res_net_ci[1], 2)],
                        "resid_p_value": round(p_res, 5),
                    })
        _ck_save(ck, rows[start_idx:])
        if verbose:
            print(f"  [{mn}] 完成 {len(rows) - start_idx} 行 "
                  f"{time.time() - t0:.0f}s", flush=True)
    return rows


# ---------------------------------------------------------------------------
# 第二层：横截面三种中性组合
# ---------------------------------------------------------------------------

def run_portfolios(panel, models: dict, pca_factors: np.ndarray,
                   tag: str) -> list[dict]:
    """3 模型 × 3 回看期 × 2 方向 × 3 中性口径 = 54 个组合。"""
    rets = panel.rets
    cc = rets
    T, N = cc.shape
    i_btc = panel.symbols.index("BTCUSDT")
    i_eth = panel.symbols.index("ETHUSDT")
    btc, eth = cc[:, i_btc], cc[:, i_eth]

    beta_btc = models["M1"].loadings[:, :, 0]
    start = fx.WINDOW + max(LOOKBACKS)          # 三者都有效的最早一天

    rows = []
    for mn in MODELS:
        ck = _ck_path(tag, "port", mn)
        cached = _ck_load(ck)
        if cached is not None:
            rows.extend(cached)
            continue
        fm = models[mn]
        active = fm.tradable.copy()
        start_idx = len(rows)
        for n in LOOKBACKS:
            S = nt.resid_momentum(fm.resid, n)
            for direction in DIRECTIONS:
                sgn = 1.0 if direction == "mom" else -1.0
                for kind in nt.NEUTRALITY:
                    W = np.zeros((T, N))
                    for t in range(start, T):
                        if not np.isfinite(fm.loadings[t]).all():
                            continue
                        if not np.isfinite(beta_btc[t]).all():
                            continue
                        sig = sgn * S[t]
                        W[t] = nt.build_weight_vector(
                            sig, active, beta_btc[t], fm.loadings[t], kind)

                    port, turn = nt.backtest_weights(W, panel)
                    live = W[start:].copy()
                    live_from = start
                    stats = nt.perf_stats(port, live_from)
                    if stats.get("n_days", 0) < 100:
                        continue

                    x = port[live_from:]
                    x = x[np.isfinite(x)]
                    pv = block_p_value(x)
                    ci = block_ci(x * 365 * 100)

                    bm = ols_beta(port[live_from:],
                                  np.column_stack([btc, eth])[live_from:],
                                  ["btc", "eth"])
                    bp = ols_beta(port[live_from:], pca_factors[live_from:],
                                  ["pc1", "pc2", "pc3"])

                    # 声称 vs 实测：名义中性下理论 beta 应≈0（因为 Σw=0 只保证金额）
                    claim = {"notional": "Σw=0", "delta": "Σw·β=0",
                             "beta": "Σw·B=0"}[kind]
                    b1 = bm["btc"]["beta"] or 0.0
                    b2 = bm["eth"]["beta"] or 0.0

                    rows.append({
                        "universe": tag,
                        "model": mn,
                        "lookback": n,
                        "direction": direction,
                        "neutrality": kind,
                        "claim": claim,
                        "n_days": stats["n_days"],
                        "ann_ret_pct": stats.get("ann_ret_pct"),
                        "ann_vol_pct": stats.get("ann_vol_pct"),
                        "sharpe": stats.get("sharpe"),
                        "hit_rate": stats.get("hit_rate"),
                        "ann_ci_pct": [round(ci[0], 2), round(ci[1], 2)],
                        "p_value": round(pv, 5),
                        # --- 实际残余 beta（唯一验证手段） ---
                        "ex_post_beta_btc": b1,
                        "ex_post_beta_btc_t": bm["btc"]["t"],
                        "ex_post_beta_eth": b2,
                        "ex_post_beta_mkt_norm": round(float(np.hypot(b1, b2)), 4),
                        "ex_post_beta_pc1": bp["pc1"]["beta"],
                        "ex_post_beta_pc2": bp["pc2"]["beta"],
                        "ex_post_beta_pc3": bp["pc3"]["beta"],
                        "r2_mkt": bm["r2"],
                        "r2_pca": bp["r2"],
                        "avg_gross": round(float(np.abs(live).sum(axis=1).mean()), 3),
                        "avg_net_notional": round(float(live.sum(axis=1).mean()), 4),
                        "avg_turnover": round(float(turn[start:].mean()), 4),
                    })
        _ck_save(ck, rows[start_idx:])
    return rows


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def _fit_all(panel) -> dict:
    models = {}
    for mn in MODELS:
        models[mn] = fx.build_model(mn, panel)
    return models


def analyze(panel, tag: str, do_engine: bool = True) -> dict:
    models = _fit_all(panel)
    # 诊断用 PCA 因子（PIT 估计），供所有组合在同一把尺子上量暴露
    pf = fx.rolling_pca(panel.rets, fx.WINDOW, fx.PCA_K)
    pca_f = pf.scores
    pca_f = np.where(np.isfinite(pca_f), pca_f, np.nan)

    print(f"面板 {tag}: {panel.n_days} 天 × {panel.n_syms} 币 "
          f"({panel.date_str(0)} → {panel.date_str(-1)})", flush=True)

    single = run_single(panel, models, tag) if do_engine else []
    ports = run_portfolios(panel, models, pca_f, tag)
    return {"panel": panel.summary(), "models": models,
            "single": single, "portfolios": ports}


def main() -> dict:
    _redirect_lab_outputs()
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    t0 = time.time()
    primary = load_primary()
    print("PIT 自检：", flush=True)
    pit = [fx.check_pit(m, primary) for m in MODELS]
    for r in pit:
        print(f"  {r['model']}: resid_max_diff={r['max_abs_diff_resid']:.2e} "
              f"loading_max_diff={r['max_abs_diff_loading']:.2e} "
              f"pass={r['pit_pass']}", flush=True)
    if not all(r["pit_pass"] for r in pit):
        raise RuntimeError("滚动估计存在前视，实验中止")

    a = analyze(primary, UNIVERSE_TAG, do_engine=True)
    print(f"主面板完成 {time.time() - t0:.0f}s", flush=True)

    # 稳健性：剔除 EOS，覆盖到 2026-11
    try:
        robust = load_robust()
        b = analyze(robust, ROBUST_TAG, do_engine=True)
    except Exception as exc:                              # noqa: BLE001
        print(f"稳健性面板失败: {exc}", flush=True)
        b = None

    # ---- BH：本假设内单一池 ----
    pool = [r for r in a["single"]
            if r["p_value"] is not None and r["fills"] >= MIN_FILLS]
    pv = [r["p_value"] for r in pool]
    rejected, cut = EV.benjamini_hochberg(pv, fdr=0.05) if pv else ([], 0.0)
    surv = [r for r, ok in zip(pool, rejected) if ok]

    ppool = [r for r in a["portfolios"] if r["p_value"] is not None]
    ppv = [r["p_value"] for r in ppool]
    prej, pcut = EV.benjamini_hochberg(ppv, fdr=0.05) if ppv else ([], 0.0)
    psurv = [r for r, ok in zip(ppool, prej) if ok]

    out = {
        "hypothesis": "H9-06",
        "claim": "剥离 BTC/ETH 因子后，残差动量仍有独立收益",
        "owner": "A07",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "protocol": {
            "factor_window_days": fx.WINDOW,
            "pca_k": fx.PCA_K,
            "lookbacks": list(LOOKBACKS),
            "directions": list(DIRECTIONS),
            "neutrality": list(nt.NEUTRALITY),
            "fee_rate": nt.FEE_RATE,
            "min_fills": MIN_FILLS,
            "execution": "信号收盘确认 → 次日开盘成交；组合收益开盘到开盘",
            "beta_estimation": "滚动 OLS，窗口 [t-250, t-1]，绝不含 t",
            "n_trials_single": len(a["single"]),
            "n_trials_portfolio": len(a["portfolios"]),
        },
        "pit_checks": pit,
        "factor_models": {mn: a["models"][mn].summary() for mn in MODELS},
        "primary": {
            "panel": a["panel"],
            "single": a["single"],
            "portfolios": a["portfolios"],
        },
        "robust": ({"panel": b["panel"], "single": b["single"],
                    "portfolios": b["portfolios"]} if b else None),
        "bh": {
            "single_pool_n": len(pv), "single_cutoff_p": cut,
            "single_survivors": len(surv),
            "portfolio_pool_n": len(ppv), "portfolio_cutoff_p": pcut,
            "portfolio_survivors": len(psurv),
            "survivor_detail": [
                {k: r[k] for k in ("model", "lookback", "direction", "symbol",
                                   "fills", "excess_mean_pct", "excess_ci",
                                   "p_value")} for r in surv],
        },
        "runtime_sec": round(time.time() - t0, 1),
    }

    p = OUT_DIR / "residual_momentum.json"
    p.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n写入 {p}")
    return out


if __name__ == "__main__":
    main()
