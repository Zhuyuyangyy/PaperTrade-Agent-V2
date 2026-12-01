"""A17 · 一键跑完整条链路，可重复执行。

顺序不能乱——每一步都在为下一步提供前提：

    1. pull     拉行情（含预热期，丢弃未收盘日）
    2. replicate 在 A16 全样本上校验代码能复现原数字
    3. eval     样本外多策略回放
    4. robust   三个与选择偏差无关的口径
    5. report   生成对比表

## 为什么第 2 步必须在第 3 步之前

如果 `eval_multi.py` 在 A16 面板上给不出 A16 的数字，那么它在样本外
给出的数字只是"另一个程序的输出"。这一步花 20 秒，能省掉一整轮
基于错误代码的"策略改进了"的幻觉。

## 用法

    python -B agents/A17_oos/pipeline.py --all          # 全跑（含拉数据）
    python -B agents/A17_oos/pipeline.py --check        # 只做复现校验
    python -B agents/A17_oos/pipeline.py --eval         # 只跑评估（用已有缓存）
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SPRINT = HERE.parents[1]
OUT = SPRINT / "_out"


def run(name: str, script: str, args: list[str] | None = None) -> bool:
    print(f"\n{'='*70}\n[{name}] {script}\n{'='*70}", flush=True)
    t0 = time.time()
    cmd = [sys.executable, "-B", str(HERE / script)] + (args or [])
    p = subprocess.run(cmd, cwd=str(SPRINT), capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    dt = time.time() - t0
    tail = (p.stdout or "").strip().splitlines()
    show = [x for x in tail if "Warning" not in x and "adv[t]" not in x]
    print("\n".join(show[-40:]))
    if p.returncode != 0:
        print(f"!! {name} 失败 (rc={p.returncode})")
        print((p.stderr or "")[-1500:])
        return False
    print(f"[{name}] 完成 {dt:.1f}s")
    return True


def summary() -> None:
    """把所有 JSON 汇总成一张对比表。缺文件就显式说缺，不留空白。"""
    print(f"\n{'='*78}\n汇总\n{'='*78}")

    rep = OUT / "A17_replication_check.json"
    if rep.is_file():
        d = json.loads(rep.read_text(encoding="utf-8"))
        mark = "PASS" if d.get("replicated_all") else "FAIL"
        print(f"复现校验: {mark}   镜像 {d.get('mirror_max_abs_bp')}bp")
        for r in d.get("rows", []):
            print(f"  {r['name']:<9} 净 {r.get('net_bp'):>8}  "
                  f"Δ {r.get('d_net')}")
    else:
        print("复现校验: 缺文件（未运行 replicate_check.py）")

    mul = OUT / "A17_multi_oos.json"
    if mul.is_file():
        d = json.loads(mul.read_text(encoding="utf-8"))
        print(f"\n样本外（{d['oos_window']['start']} → "
              f"{d['oos_window']['end']}, {d['oos_window']['days']} 天）:")
        print(f"  {'策略':<10}{'净bp/日':>10}{'t(NW)':>8}{'累计%':>9}"
              f"{'A16参照':>10}")
        for r in d["strategies"]:
            if r.get("status") != "OK":
                print(f"  {r['name']:<10}{'—':>10}{'—':>8}{'—':>9}   {r['status']}")
                continue
            print(f"  {r['name']:<10}{r['net_bp']:>10.2f}{r['net_t_nw']:>8.2f}"
                  f"{r['window_return_pct']:>9.2f}{r['backtest_ref_bp']:>10.2f}")
    else:
        print("\n样本外: 缺文件（未运行 eval_multi.py）")

    rob = OUT / "A17_robust_check.json"
    if rob.is_file():
        d = json.loads(rob.read_text(encoding="utf-8"))
        print("\n稳健性（剔除前3标的后均值）:")
        for k in ("rev1", "rev5", "mom20"):
            if k not in d:
                continue
            a = d[k]["layered"]
            print(f"  {k:<8} 毛 {a['gross_bp']:>+8.2f} → 剔后 "
                  f"{a['mean_excl_top3_bp']:>+8.2f}bp  "
                  f"前3占比 {a['top3_share_pct']}%  逐层 {d[k]['by_layer_gross_bp']}")
    print("=" * 78)


def monthly_summary() -> None:
    """月度滚动分布：把样本外结果放进 73 个月的历史分布里定位。"""
    p = OUT / "A17_monthly_walkforward.json"
    if not p.is_file():
        print("\n月度滚动: 缺文件（未运行 monthly_walkforward.py）")
        return
    d = json.loads(p.read_text(encoding="utf-8"))
    print(f"\n月度滚动（{d['panel']['first']} → {d['panel']['last']}）")
    print(f"  {'策略':<10}{'月均值':>9}{'标准差':>8}{'月夏普':>8}"
          f"{'胜率':>7}{'年度翻转':>9}{'OOS百分位':>11}")
    for k in ("rev1", "rev5", "mom20", "liq_tilt"):
        if k not in d or "monthly_mean_bp" not in d[k]:
            continue
        r = d[k]
        st = r.get("yearly_sign_stability", {})
        print(f"  {k:<10}{r['all_mean_bp']:>9.2f}{r['std_bp']:>8.2f}"
              f"{r['all_mean_bp']/r['std_bp']:>8.3f}"
              f"{r['pct_pos']:>6.0f}%{st.get('sign_flips', '—'):>9}"
              f"{r['oos_percentile']:>10.1f}%")
    if "key_finding" in d:
        print(f"\n  {d['key_finding']}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--pull", action="store_true", help="拉全池 PIT 数据（约 15 分钟）")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--eval", action="store_true")
    ap.add_argument("--robust", action="store_true")
    ap.add_argument("--monthly", action="store_true",
                    help="6.8 年月度滚动，给样本外结果定位")
    a = ap.parse_args()
    if not any(vars(a).values()):
        a.check = a.eval = a.robust = a.monthly = True

    ok = True
    if a.all or a.pull:
        ok &= run("拉数据", "pull_pit.py")
    if a.all or a.check:
        ok &= run("复现校验", "replicate_check.py")
    if a.all or a.eval:
        ok &= run("样本外回放", "eval_multi.py")
        ok &= run("缺陷归因", "defect_attribution.py")
    if a.all or a.robust:
        ok &= run("稳健性复核", "robust_check.py")
    if a.all or a.monthly:
        ok &= run("月度滚动", "monthly_walkforward.py")
    summary()
    monthly_summary()
    if not ok:
        print("\n!! 有步骤失败，上表结论不完整")
        sys.exit(1)


if __name__ == "__main__":
    main()