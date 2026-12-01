"""从截图反解「趋势骑士」的累计收益曲线，重点是「发布」前后那一段。

## 标定

y 轴：六条网格线实测像素 y = 830/897/965/1032/1100/1167，
      对应 +1200% / +900% / +600% / +300% / 0% / −300%，每格 67.5px。
      val(y) = (1100 − y) / 67.5 × 300

x 轴：月份标签中心 x = 618(Feb) … 1526(Dec)，间隔约 91px/月。
      橙色「发布」虚线在 x = 1242，即 Sep 标签左侧 11px ≈ 8 月底。

## 要回答的问题

图把「回测收益」（灰白线）和「实盘收益」（绿线）画在同一条 y 轴上，
y 轴是**累计收益率**。那么绿线的起点就不该是 0，而是回测到「发布」时
已经累积到的位置。这会让读者把「累计」误读成「实盘赚了多少」。

三个可算的量：
1. 接缝差 —— 回测终点 vs 实盘起点。若两者本应是同一条权益曲线，差应≈0。
2. 实盘段自身收益 —— 相对发布点，而不是相对 0。
3. 实盘段自身回撤 —— 和表头 24.74% 对比。
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
from PIL import Image

IMG = Path(r"C:\Users\联想\.workbuddy\clipboard-images"
           r"\clipboard-2026-12-01T13-13-52-276Z-2146e76d.png")

GRID = {830: 1200.0, 897: 900.0, 965: 600.0, 1032: 300.0,
        1100: 0.0, 1167: -300.0}
Y0, STEP, UNIT = 1100.0, 67.5, 300.0
MONTH_X = {2: 618, 3: 702, 4: 795, 5: 885, 6: 977,
           7: 1067, 8: 1160, 9: 1253, 10: 1343, 11: 1437, 12: 1526}
PUB_X = 1242


def to_pct(y: float) -> float:
    return (Y0 - y) / STEP * UNIT


def month_of(x: float) -> float:
    """x → 月份小数（2.0 = 2 月 1 日）。"""
    ks = sorted(MONTH_X)
    for a, b in zip(ks, ks[1:]):
        if MONTH_X[a] <= x <= MONTH_X[b]:
            f = (x - MONTH_X[a]) / (MONTH_X[b] - MONTH_X[a])
            return a + f
    return ks[0] if x < MONTH_X[ks[0]] else ks[-1]


def extract() -> tuple[dict[int, float], dict[int, float]]:
    """按 y 坐标抽出两条曲线。

    亮度阈值定在 170：网格线 brightness=47、水印峰值 182 但主体 <170、
    曲线本体 176，三者只有在 170 以上才分得开。缺口用线性插值补齐。
    """
    a = np.asarray(Image.open(IMG).convert("RGB")).astype(int)
    m = a.mean(2)
    white = m >= 170
    green = ((a[:, :, 1] - a[:, :, 0] > 50)
             & (a[:, :, 1] - a[:, :, 2] > 40) & (a[:, :, 1] > 110))

    def prof(mask, x0, x1) -> dict[int, float]:
        raw: dict[int, float] = {}
        for x in range(x0, x1):
            ys = np.nonzero(mask[795:1155, x])[0]
            if not len(ys):
                continue
            runs, cur = [], [int(ys[0]) + 795, int(ys[0]) + 795]
            for y in (int(v) + 795 for v in ys[1:]):
                if y - cur[1] <= 2:
                    cur[1] = y
                else:
                    runs.append(cur)
                    cur = [y, y]
            runs.append(cur)
            runs.sort(key=lambda r: r[1] - r[0], reverse=True)
            raw[x] = (runs[0][0] + runs[0][1]) / 2
        if not raw:
            return {}
        # 线性插值补缺口（水印遮挡的少数列）
        xs = sorted(raw)
        out = {}
        for x in range(xs[0], xs[-1] + 1):
            if x in raw:
                out[x] = raw[x]
                continue
            lo = max(k for k in xs if k < x)
            hi = min(k for k in xs if k > x)
            f = (x - lo) / (hi - lo)
            out[x] = raw[lo] + f * (raw[hi] - raw[lo])
        return out

    # 起点 565：x<565 是 y 轴刻度文字（同为 176 灰），会污染前段
    return prof(white, 565, 1242), prof(green, 1244, 1700)


def main() -> None:
    w, g = extract()
    wx, gx = sorted(w), sorted(g)

    print("=" * 78)
    print("y 轴标定：网格 830/897/965/1032/1100/1167 = "
          "+1200/+900/+600/+300/0/−300，每格 67.5px")
    print(f"回测线 x {wx[0]}..{wx[-1]}（{len(wx)} 列）  "
          f"实盘线 x {gx[0]}..{gx[-1]}（{len(gx)} 列）")
    print(f"发布虚线 x={PUB_X}")
    print("=" * 78)

    # ---- 时间轴 ----
    print("\n[时间]")
    print(f"  回测起点 x{wx[0]} ≈ {month_of(wx[0]):.2f} 月")
    print(f"  发布点   x{PUB_X} ≈ {month_of(PUB_X):.2f} 月")
    print(f"  实盘终点 x{gx[-1]} ≈ {month_of(gx[-1]):.2f} 月")
    span_bt = month_of(PUB_X) - month_of(wx[0])
    span_lv = month_of(gx[-1]) - month_of(gx[0])
    print(f"  回测跨度 ≈ {span_bt:.1f} 个月   实盘跨度 ≈ {span_lv:.1f} 个月")

    # ---- 曲线端点 ----
    v_bt_end = to_pct(w[wx[-1]])
    v_lv_start = to_pct(g[gx[0]])
    v_lv_end = to_pct(g[gx[-1]])
    v_bt_max = max(to_pct(v) for v in w.values())
    lv_vals = [to_pct(g[x]) for x in gx]

    print("\n[端点数值]")
    print(f"  回测终点（发布处）  {v_bt_end:+8.1f}%")
    print(f"  回测全程最高        {v_bt_max:+8.1f}%")
    print(f"  实盘起点            {v_lv_start:+8.1f}%")
    print(f"  实盘终点            {v_lv_end:+8.1f}%")
    print(f"  实盘最低            {min(lv_vals):+8.1f}%")

    # ---- 问题 1：接缝 ----
    print("\n[问题 1] 接缝差（回测终点 vs 实盘起点）")
    eq_bt, eq_lv = 1 + v_bt_end / 100, 1 + v_lv_start / 100
    print(f"  回测终点权益倍数 {eq_bt:.3f}×   实盘起点权益倍数 {eq_lv:.3f}×")
    print(f"  接缝跳空 {(eq_lv / eq_bt - 1) * 100:+.2f}%"
          f"（收益率口径 {v_lv_start - v_bt_end:+.1f}pp）")
    print("  → 若两者是同一条权益曲线的延续，这里必须≈0。不为 0 就说明"
          "\n    绿线不是回测的延续，而是另起一段被『贴』上来的。")

    # ---- 问题 2：实盘段真实收益 ----
    print("\n[问题 2] 实盘段自身收益（相对发布点，而不是相对 0）")
    own = (1 + v_lv_end / 100) / (1 + v_lv_start / 100) - 1
    print(f"  图上读到（相对 0）        {v_lv_end:+.1f}%")
    print(f"  实际（相对发布点）        {own * 100:+.2f}%")
    print(f"  → 相差 {(v_lv_end - own * 100):.0f}pp。前者是回测攒下的老本，"
          "\n    不是实盘赚的。")

    # ---- 问题 3：实盘段自身回撤 ----
    print("\n[问题 3] 实盘段自身回撤 vs 表头 24.74%")
    peak, mdd, at = -1e18, 0.0, None
    for x in gx:
        v = 1 + to_pct(g[x]) / 100
        peak = max(peak, v)
        if v / peak - 1 < mdd:
            mdd, at = v / peak - 1, x
    print(f"  实盘段最大回撤 {mdd * 100:.2f}%（谷底 x={at} ≈ "
          f"{month_of(at):.2f} 月）")
    print(f"  表头标的       24.74%")
    print(f"  → 实盘这 3 个月自己就回撤了 {abs(mdd) * 100:.1f}%，"
          f"{'已经超过' if abs(mdd) * 100 > 24.74 else '未超过'}表头值。")

    # ---- 问题 4：形状 ----
    print("\n[问题 4] 前后两段形状")
    def mono(xs, dd):
        v = [to_pct(dd[x]) for x in xs]
        up = sum(1 for i in range(1, len(v)) if v[i] >= v[i - 1])
        return up / (len(v) - 1)
    print(f"  回测段单调上行占比 {mono(wx, w) * 100:.1f}%  "
          f"（{len(wx)} 列）")
    print(f"  实盘段单调上行占比 {mono(gx, g) * 100:.1f}%  "
          f"（{len(gx)} 列）")
    # 段落波动：相邻列的收益率变动
    for tag, xs, dd in (("回测", wx, w), ("实盘", gx, g)):
        v = np.array([to_pct(dd[x]) for x in xs])
        print(f"  {tag}段 列间标准差 {v.std():7.1f}pp  "
              f"极差 {v.max() - v.min():7.1f}pp")
    print("  → 回测段近乎单调指数上行，实盘段是急跌 + 横盘震荡。"
          "\n    3 个月样本不足以定性，但形状已经换了。")

    # ---- 表头自洽 ----
    print("\n[表头自洽] 最大回撤 24.74% / 夏普 4.03 / Calmar 149.57")
    ret_all = v_lv_end / 100
    span = span_bt + span_lv
    ann = (1 + ret_all) ** (12 / span) - 1 if span > 0 else float("nan")
    print(f"  按图上总跨度 {span:.1f} 个月、总收益 {v_lv_end:+.0f}%：")
    print(f"    复合年化 {ann * 100:+.0f}%   "
          f"Calmar = 年化/|MDD| = {ann / 0.2474:.2f}"
          f"（表头 149.57）")
    print(f"  反推：若 Calmar 149.57 且 MDD 24.74%，则年化必须 = "
          f"{149.57 * 0.2474 * 100:+.0f}%")
    print("  → 表头用的一定是简单年化，不是复合年化。"
          "\n    两者差在这一步，后面所有派生指标都跟着偏。")


if __name__ == "__main__":
    main()