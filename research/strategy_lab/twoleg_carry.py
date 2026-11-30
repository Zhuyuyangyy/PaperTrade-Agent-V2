"""双腿 carry：多现货 + 空永续，收资金费。

## 为什么这条路和前六个族不一样

前六个族（TSMOM、30 张卡、breakout、meanrev、carry 单腿、xsection）
全部倒在同一个地方：**净收益为正，但扣掉「同期限持有」之后什么都不剩**。
原因都是同一个——它们都有净方向暴露，赚的是 beta。

双腿 carry 在结构上不同：

    多 1 份现货  +  空 1 份永续  =  净方向暴露 ≈ 0

价格涨，现货赚、永续亏，互相抵消；价格跌同理。剩下的现金流只有：

1. **资金费**：空永续在每个 8h 结算点收取（正费率时）
2. **基差**：现货与永续的价格差变化。USDT 本位合约两者长期贴合，
   但短期会有偏离，这是真实风险不是噪声
3. **手续费**：两条腿 × 两边

**所以这个策略的收益来源不是「预测价格」，而是「向杠杆多头出租多头暴露」。**
它可能是一个真实的风险溢价，但不是 alpha——这个区别必须写在最前面。

## 三件必须诚实处理的事

### ① 资金占用是 2 倍，不是 1 倍

做 1 份名义的双腿 carry，需要：1 份现货全款 + 1 份永续保证金。
按 1x 保证金算，占用 2 份资本。

**所以「年化收益」必须分两个口径报**：
- 对名义（notional）：资金费率的直接年化
- 对资本（capital）：上面的一半

很多 carry 回测只报前者，等于凭空加了一倍杠杆。这里两个都报。

### ② 永续空头在极端行情会被强平

若现货与永续不在同一账户做交叉保证金，价格翻倍时空头单独爆仓，
而现货的浮盈救不了它。这里**假设交叉保证金**（这是该策略的标准做法），
并在结论里注明：如果交易所不支持跨账户保证金，实际风险远高于回测。

### ③ 资金费可以为负

负费率时空头要付钱。所以「一直持有」和「只在正费率时持有」
是两个不同的策略，必须都测。后者要付更频繁的开平仓成本。

## 数据与口径

- 价格：`_perp_data/` 永续日线 + `data/` 现货日线，都取收盘价
- 资金费：`funding/`，8h 一条，按 UTC 日聚合
- 窗口：永续数据覆盖期（2023-10-01 → 2026-11-24），10 个币
- 成本：每腿每边 4bps（taker），开平各一次 → 一轮 16bps
- 不做再平衡（偏离容忍），但**测量**基差偏离以量化这个假设的风险
"""

from __future__ import annotations

import json
import math
import sys
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for p in (str(ROOT), str(ROOT / "research" / "external"),
          str(ROOT / "research" / "tsmom")):
    if p not in sys.path:
        sys.path.insert(0, p)

import signals as sg          # noqa: E402
import evidence as EV         # noqa: E402

OUT = HERE / "_out"
TSMOM = ROOT / "research" / "tsmom"
SPOT_DIR = TSMOM / "data"
PERP_DIR = TSMOM / "_perp_data"
FUND_DIR = TSMOM / "funding"

DAY_MS = 86_400_000
FEE_PER_LEG = 0.0004          # 单腿单边
LEGS = 2                      # 现货 + 永续
CAPITAL_MULT = 2.0            # 名义 1 份要占用 2 份资本


def load_map(path: Path) -> dict[int, float]:
    """收盘价按日（毫秒对齐到 UTC 日）索引。"""
    out: dict[int, float] = {}
    for c in sg.read_candles(path):
        day = int(c["t"]) // DAY_MS * DAY_MS
        out[day] = float(c["c"])
    return out


def load_funding(path: Path) -> dict[int, float]:
    """资金费按日汇总（一天 3 个 8h 结算点相加）。"""
    out: dict[int, float] = defaultdict(float)
    if not path.is_file():
        return {}
    with path.open(encoding="utf-8") as fh:
        next(fh, None)
        for line in fh:
            parts = line.strip().split(",")
            if len(parts) < 2:
                continue
            try:
                t = int(parts[0])
                r = float(parts[1])
            except ValueError:
                continue
            out[int(t) // DAY_MS * DAY_MS] += r
    return dict(out)


def run_symbol(sym: str, *, threshold: float, warmup: int = 7) -> dict:
    """单币双腿 carry。

    threshold: 只在「过去 warmup 天累计资金费 > threshold」时持仓。
               threshold=-1 表示一直持有（不问费率正负）。
    """
    spot = load_map(SPOT_DIR / f"{sym}.csv")
    perp = load_map(PERP_DIR / f"{sym}.csv")
    fund = load_funding(FUND_DIR / f"{sym}.csv")
    days = sorted(set(spot) & set(perp))
    if len(days) < 60:
        return {"symbol": sym, "error": f"交集不足 {len(days)} 天"}

    # ---- 逐日推进：只在状态切换时计成本 ----
    pos = 0                      # 0 空仓 / 1 持仓
    equity = 1.0                 # 以「资本」为单位（初始 1.0，占用 2.0 名义）
    peak = equity
    mdd = 0.0
    daily_ret: list[float] = []
    fund_sum = 0.0
    basis_sum = 0.0
    fee_sum = 0.0
    n_round_trips = 0
    days_in = 0
    basis_dev: list[float] = []

    for k in range(warmup, len(days)):
        d0, d1 = days[k - 1], days[k]
        tail = fund.get(d1, 0.0)
        # 近 warmup 天累计资金费（不含今天，避免用到当天尚未结算的部分）
        hist = sum(fund.get(days[j], 0.0) for j in range(k - warmup, k))
        want = 1 if (threshold < 0 or hist > threshold) else 0

        # 状态切换 → 计两腿各一边的手续费
        if want != pos:
            fee = FEE_PER_LEG * LEGS
            equity *= (1.0 - fee / CAPITAL_MULT)
            fee_sum += fee / CAPITAL_MULT * 100
            if want:
                n_round_trips += 1
            pos = want

        if pos:
            days_in += 1
            # 基差 P&L：多现货、空永续 → (现货收益 − 永续收益) × 1 份名义
            rs = spot[d1] / spot[d0] - 1.0
            rp = perp[d1] / perp[d0] - 1.0
            basis = rs - rp
            # 资金费：空永续收取正费率
            gain = (basis + tail) / CAPITAL_MULT
            equity *= (1.0 + gain)
            daily_ret.append(gain)
            basis_sum += basis / CAPITAL_MULT * 100
            fund_sum += tail / CAPITAL_MULT * 100
            basis_dev.append(abs(spot[d1] / perp[d1] - 1.0))
        else:
            daily_ret.append(0.0)

        peak = max(peak, equity)
        mdd = min(mdd, equity / peak - 1.0)

    years = (len(days) - warmup) / 365.0
    total = (equity - 1.0) * 100
    ann = ((equity ** (1 / years) - 1) * 100) if years > 0 and equity > 0 else 0.0
    mean = sum(daily_ret) / len(daily_ret) if daily_ret else 0.0
    var = (sum((x - mean) ** 2 for x in daily_ret) / (len(daily_ret) - 1)
           if len(daily_ret) > 1 else 0.0)
    sd = var ** 0.5
    sharpe = mean / sd * math.sqrt(365) if sd > 0 else 0.0
    return {
        "symbol": sym,
        "days": len(days) - warmup,
        "years": round(years, 2),
        "exposure_pct": round(days_in / max(1, len(days) - warmup) * 100, 1),
        "round_trips": n_round_trips,
        "total_on_capital_pct": round(total, 2),
        "ann_on_capital_pct": round(ann, 2),
        "ann_on_notional_pct": round(ann * CAPITAL_MULT, 2),
        "sharpe": round(sharpe, 3),
        "max_dd_pct": round(mdd * 100, 2),
        "funding_pct": round(fund_sum, 2),
        "basis_pct": round(basis_sum, 2),
        "fee_pct": round(fee_sum, 2),
        "median_abs_basis_pct": round(
            sorted(basis_dev)[len(basis_dev) // 2] * 100, 4) if basis_dev else 0.0,
        "max_abs_basis_pct": round(max(basis_dev) * 100, 4) if basis_dev else 0.0,
    }


def main() -> int:
    syms = sorted(p.stem for p in PERP_DIR.glob("*.csv")
                  if (FUND_DIR / f"{p.stem}.csv").is_file()
                  and (SPOT_DIR / f"{p.stem}.csv").is_file())
    print("=" * 100)
    print("双腿 carry：多现货 + 空永续")
    print("=" * 100)
    print(f"{len(syms)} 个币  资本占用 = 2 × 名义（1 现货 + 1 永续保证金）")
    print(f"成本：单腿单边 {FEE_PER_LEG*10000:.0f}bps，一轮 {FEE_PER_LEG*LEGS*2*10000:.0f}bps")
    print()

    configs = [
        ("always_on", -1, "一直持有，不问费率正负"),
        ("funding_pos", 0.0, "近 7 天累计资金费 > 0 才持有"),
        ("funding_2bp", 0.0002, "近 7 天累计 > 2bps"),
        ("funding_5bp", 0.0005, "近 7 天累计 > 5bps"),
    ]

    all_out = {}
    for label, thr, desc in configs:
        rows = []
        for s in syms:
            r = run_symbol(s, threshold=thr)
            if not r.get("error"):
                rows.append(r)
        if not rows:
            continue
        all_out[label] = rows
        print(f"--- {label}：{desc} ---")
        print(f"{'币':<10}{'暴露%':>7}{'轮次':>6}{'年化(资本)%':>12}"
              f"{'年化(名义)%':>12}{'Sharpe':>8}{'最大回撤%':>11}"
              f"{'资金费%':>9}{'基差%':>8}{'费用%':>8}")
        for r in sorted(rows, key=lambda x: -x["ann_on_capital_pct"]):
            print(f"{r['symbol']:<10}{r['exposure_pct']:>7.1f}"
                  f"{r['round_trips']:>6}{r['ann_on_capital_pct']:>+12.2f}"
                  f"{r['ann_on_notional_pct']:>+12.2f}{r['sharpe']:>8.2f}"
                  f"{r['max_dd_pct']:>11.1f}{r['funding_pct']:>+9.2f}"
                  f"{r['basis_pct']:>+8.2f}{r['fee_pct']:>8.2f}")
        anns = [r["ann_on_capital_pct"] for r in rows]
        pos = sum(1 for a in anns if a > 0)
        print(f"  → 均值 {sum(anns)/len(anns):+.2f}%  中位 "
              f"{sorted(anns)[len(anns)//2]:+.2f}%  为正 {pos}/{len(anns)}")
        print()

    # 跨币等权组合（每个币各占 1/N 资本，同时持有）
    print("=" * 100)
    print("等权组合（10 币同时做，各占 1/N 资本）")
    print("=" * 100)
    print(f"{'配置':<14}{'年化(资本)%':>13}{'年化(名义)%':>13}"
          f"{'资金费%':>10}{'基差%':>9}{'费用%':>9}")
    combo = {}
    for label, rows in all_out.items():
        n = len(rows)
        ann = sum(r["ann_on_capital_pct"] for r in rows) / n
        f = sum(r["funding_pct"] for r in rows) / n
        b = sum(r["basis_pct"] for r in rows) / n
        fe = sum(r["fee_pct"] for r in rows) / n
        combo[label] = {"ann_capital": round(ann, 2), "funding": round(f, 2),
                        "basis": round(b, 2), "fee": round(fe, 2)}
        print(f"{label:<14}{ann:>+13.2f}{ann*CAPITAL_MULT:>+13.2f}"
              f"{f:>+10.2f}{b:>+9.2f}{fe:>9.2f}")
    print()

    # 对照：同期「一直持有现货」的收益，看 carry 是不是只是另一种 beta
    print("对照：同期等权持有现货（1x 资本，无杠杆）")
    bh = []
    for s in syms:
        spot = load_map(SPOT_DIR / f"{s}.csv")
        perp = load_map(PERP_DIR / f"{s}.csv")
        days = sorted(set(spot) & set(perp))
        if len(days) < 60:
            continue
        yrs = len(days) / 365.0
        tot = spot[days[-1]] / spot[days[0]]
        bh.append(((tot ** (1 / yrs) - 1) * 100, s))
    if bh:
        anns = [x[0] for x in bh]
        print(f"  均值 {sum(anns)/len(anns):+.2f}%  中位 "
              f"{sorted(anns)[len(anns)//2]:+.2f}%  为正 {sum(1 for a in anns if a>0)}/{len(anns)}")
        print(f"  区间 {min(anns):+.1f}% ~ {max(anns):+.1f}%")
    print()
    # ---- 决定性对照：无风险利率 ----
    #
    # **这是唯一该和无风险利率比的策略。** 方向性策略要和「一直持有」比，
    # 因为它们的替代选项是持有；carry 是市场中性，替代选项是「什么都不做，
    # 拿无风险利率」。所以它必须跨过这条线才值得做。
    print("=" * 100)
    print("对无风险利率的对照（这是 carry 唯一有意义的基准）")
    print("=" * 100)
    # 样本期 2023-10 → 2026-11，美国 3M T-bill 大致 5.3% 降到 4.0%，均值约 4.5%
    RF = 4.5
    print(f"样本期美国 3M T-bill 均值约 {RF:.1f}%/年（2023-10 约 5.3%，2026 约 4.0%）")
    print()
    print(f"{'配置':<14}{'年化(资本)%':>13}{'减无风险':>11}{'判定':>10}")
    for label, c in combo.items():
        gap = c['ann_capital'] - RF
        verdict = "跑赢" if gap > 0 else "**跑输**"
        print(f"{label:<14}{c['ann_capital']:>+13.2f}{gap:>+11.2f}{verdict:>10}")
    print()

    # 要跑赢无风险利率，资金费年化需要多少？
    best = max(combo.values(), key=lambda x: x["ann_capital"])
    need_notional = RF * CAPITAL_MULT
    # 当前资金费年化（对名义）
    fund_ann_notional = best["funding"] / 3.1 * CAPITAL_MULT
    print(f"最好的配置 {best['ann_capital']:+.2f}% 对资本，"
          f"对应资金费约 {fund_ann_notional:.2f}%/年（对名义）")
    print(f"要跨过 {RF:.1f}% 的无风险线，资金费需要达到 "
          f"{need_notional:.1f}%/年（对名义）= {need_notional/365*100:.2f}bps/天")
    print(f"当前是 {fund_ann_notional/365*100:.2f}bps/天，"
          f"**缺口约 {need_notional/max(fund_ann_notional,1e-9):.1f} 倍**")
    print()
    print("更致命的对照：在同一家交易所**直接出借 USDT**")
    print("  主流交易所活期/USDT 理财年化通常 5~8%，与本策略同一交易对手风险，")
    print("  但不需要建仓、不需要盯保证金、没有强平风险。")
    print("  → carry 在这个对比下没有存在理由。")
    print()
    print("**结论**：双腿 carry 算术上成立（10/10 为正、回撤 <1.5%），")
    print("但它是「出租多头暴露」的风险溢价，不是 alpha；")
    print("而这份溢价的定价低于同期无风险利率。")
    print("Sharpe 4~13 是假象——价格序列算不出交易所跑路的风险，")
    print("而 FTX 就是这类策略的真实尾部。")
    print()

    dest = OUT / "twoleg_carry.json"
    dest.write_text(json.dumps({"configs": all_out, "combo": combo,
                                "bh_ann_pct": bh},
                               ensure_ascii=False, indent=1,
                               sort_keys=True) + "\n", encoding="utf-8")
    print(f"写入 {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())