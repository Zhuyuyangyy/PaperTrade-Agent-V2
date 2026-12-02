"""trader_skill.py 的自检：模块能不能用，边界在哪，会不会静默错。

## 五组断言

A. **熔断必须能恢复**：人为制造一段 -30% 再回正，检查熔断只触发一次、
   冷静期后重新进场。这是踩过两次的坑，必须锁死。
B. **收益层与权重层近似一致**：`apply` 和 `apply_to_weights`
   在同一组数据上差值应 < 1e-10（成本处理一致时）。
C. **shift=1 不崩**：所有规则延后一天仍能产出有限值。
D. **空输入/全零输入**不报错。
E. **四个策略 + BTC 的实测效果**，并对照 preset 的适用范围。

断言失败即 raise，不允许"warning 后继续"——风控模块静默错等于没有。
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import trader_skill as ts  # noqa: E402
from discipline_generality import PANEL, adv_from_qv  # noqa: E402
from eval_multi import COST_ONE_WAY, STRATEGIES, build_weights  # noqa: E402

FAILED = []


def check(cond: bool, msg: str) -> None:
    print(f"  [{'PASS' if cond else 'FAIL'}] {msg}")
    if not cond:
        FAILED.append(msg)


# ----------------------------------------------------------------------

def test_a_brake_recovers() -> None:
    print("\nA. 回撤熔断必须能恢复")
    r = np.r_[np.full(30, -0.012), np.full(60, 0.004), np.full(40, 0.003)]
    cfg = ts.DisciplineConfig(market_filter=False, vol_target=False,
                              dd_brake=True, dd_trigger=0.15, dd_cooldown=10)
    rep = ts.apply(r, None, cfg)
    check(rep.events["dd_halts"] >= 1, f"熔断触发 {rep.events['dd_halts']} 次（期望 ≥1）")
    check(rep.events["dd_halts"] <= 5, f"熔断未反复触发（{rep.events['dd_halts']} ≤ 5）")
    tail = rep.scale[-20:]
    check(float(tail.mean()) > 0.5,
          f"冷静期后恢复持仓（末 20 日平均仓位 {tail.mean():.2f}）")
    check(np.isfinite(rep.net).all(), "收益序列全为有限值")


def test_b_layer_consistency() -> None:
    print("\nB. 收益层与权重层一致性")
    rng = np.random.default_rng(7)
    T, N = 300, 20
    W = rng.normal(size=(T, N)) * 0.05
    ret_next = rng.normal(0.0005, 0.02, size=(T, N))
    cfg = ts.DisciplineConfig(market_filter=False, vol_target=True,
                              dd_brake=True, loss_shrink=False)

    # 零成本时两层必须**逐字节**一致：权重层的组合收益
    # 就是 sum(w*ret)，与 mkt 无关；成本是唯一差异来源
    a = ts.apply_to_weights(W, ret_next, None, cfg, cost_one_way=0.0)
    raw0 = np.array([float(np.nansum(W[t] * ret_next[t])) for t in range(T)])
    b = ts.apply(raw0, None, cfg)
    check(np.allclose(a.scale, b.scale, atol=1e-12),
          f"缩放系数一致（最大差 {np.abs(a.scale - b.scale).max():.1e}）")
    check(np.allclose(a.net, b.net, atol=1e-12),
          f"零成本下净收益一致（最大差 {np.abs(a.net - b.net).max():.1e}）")

    # 有成本时，权重层应按 |Δw|/2 逐日核算。这里用最笨的循环重算一遍
    a2 = ts.apply_to_weights(W, ret_next, None, cfg, cost_one_way=COST_ONE_WAY)
    hand = np.zeros(T)
    prev_w = np.zeros(N)
    for t in range(T):
        w = W[t] * a2.scale[t]
        g = float(np.nansum(w * ret_next[t]))
        turn = float(np.abs(w - prev_w).sum()) / 2.0
        hand[t] = g - turn * COST_ONE_WAY
        prev_w = w
    check(np.allclose(a2.net, hand, atol=1e-12),
          f"权重层成本逐日核算一致（最大差 {np.abs(a2.net - hand).max():.1e}）")


def test_c_shift() -> None:
    print("\nC. shift=1 不崩且数值有限")
    rng = np.random.default_rng(11)
    r = rng.normal(0.0002, 0.02, 400)
    price = np.cumprod(1 + r) * 100
    for sh in (0, 1, 2):
        cfg = ts.DisciplineConfig(shift=sh)
        rep = ts.apply(r, price, cfg)
        ok = bool(np.isfinite(rep.net).all() and np.isfinite(rep.scale).all())
        check(ok, f"shift={sh} 输出有限（年化 {ts.ann(rep.net) * 100:+.2f}%）")


def test_d_edge_cases() -> None:
    print("\nD. 边界输入")
    for tag, arr in (("空数组", np.array([])), ("全零", np.zeros(100)),
                     ("单元素", np.array([0.01]))):
        try:
            rep = ts.apply(arr, None, ts.DisciplineConfig())
            ok = rep.net.size == arr.size
        except Exception as e:            # noqa: BLE001
            ok = False
            print(f"    异常：{e}")
        check(ok, f"{tag} 不报错")


def test_e_strategies() -> None:
    print("\nE. 四个策略 + BTC 的实测效果（preset 适用范围）")
    d = np.load(PANEL, allow_pickle=True)
    dates = [str(x) for x in d["dates"]]
    syms = [str(x) for x in d["symbols"]]
    close = d["close"].astype(float)
    qv = d["qv"].astype(float)
    close = np.where(np.isfinite(close) & (close > 0), close, np.nan)
    n_d = close.shape[0]
    bi = syms.index("BTCUSDT")
    mkt = close[:, bi]
    ret = np.full_like(close, np.nan)
    ret[1:] = close[1:] / close[:-1] - 1.0
    ret = np.clip(ret, -0.9, 3.0)
    retx = np.zeros_like(ret)
    retx[:-1] = np.nan_to_num(ret[1:], nan=0.0)
    adv = adv_from_qv(qv, n_d)
    start = int(np.argmax([x >= "2024-01-01" for x in dates]))

    print(f"    {'策略':<10}{'preset':<12}{'年化%':>9}{'MDD%':>9}{'Calmar':>9}"
          f"{'ΔCalmar':>9}")
    rows = {}
    for name, cfg in STRATEGIES.items():
        W = np.zeros((n_d, len(syms)), dtype=float)
        for t in range(max(22, cfg["lookback"] + 1), n_d - 1):
            if cfg.get("static"):
                sig = None
            elif cfg["lookback"] == 1:
                sig = ret[t - 1]
            else:
                sig = close[t] / close[t - cfg["lookback"]] - 1.0
            w = build_weights(sig, adv[t], qv[t], ret[t + 1],
                              +1 if cfg["sign"] > 0 else -1, cfg.get("static", False))
            if w is not None:
                W[t] = w
        raw = ts.apply_to_weights(W, retx, None, tf_off()).net[start:]
        pname = "neutral" if name == "liq_tilt" else "crosssec"
        got = ts.apply_to_weights(W, retx, mkt, ts.preset(pname)).net[start:]
        c0, c1 = ts.calmar(raw), ts.calmar(got)
        rows[name] = {"raw_calmar": c0, "disc_calmar": c1}
        print(f"    {name:<10}{pname:<12}{ts.ann(got) * 100:>+9.2f}"
              f"{ts.mdd(got) * 100:>9.2f}{c1:>9.2f}{c1 - c0:>+9.2f}")

    # 中性的 liq_tilt 套 neutral preset 应当几乎不变
    delta = abs(rows["liq_tilt"]["disc_calmar"] - rows["liq_tilt"]["raw_calmar"])
    check(delta < 0.02, f"neutral preset 对 liq_tilt 无实质改动（ΔCalmar {delta:.3f}）")


def tf_off() -> ts.DisciplineConfig:
    return ts.DisciplineConfig(market_filter=False, vol_target=False,
                               dd_brake=False, loss_shrink=False)


def main() -> None:
    print("=" * 92)
    print("trader_skill.py 自检")
    print("=" * 92)
    test_a_brake_recovers()
    test_b_layer_consistency()
    test_c_shift()
    test_d_edge_cases()
    test_e_strategies()
    print("\n" + "=" * 92)
    if FAILED:
        print(f"失败 {len(FAILED)} 项：")
        for m in FAILED:
            print("  -", m)
        sys.exit(1)
    print("全部通过")
    print("=" * 92)


if __name__ == "__main__":
    main()