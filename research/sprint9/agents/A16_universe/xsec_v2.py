"""修正 A16 的设计缺陷：让信号真正进入权重，并计入永续资金费。

## 上一版错在哪

`tercile_ls` 只在流动性三分层内部取值，权重恒为 ±1/n_low、∓1/n_high，
**信号的正负从未进入 w**。所以反转和动量给出完全相同的结果——
那不是"发现"，那是分层多空的静态溢价，与预注册的
「低流动性反转、高流动性动量」这个条件假设无关。

## 这一版的组合构造

对每个交易日 t（只用 t 收盘已知信息）：

1. 候选池：当日有 bar、20 日均额 ≥ min_qv、有 t+1 收益
2. 信号 s：反转 = -r_{t-1}；动量 = +momentum_{t,20}
3. **横截面去均值** z = (s - mean(s)) / std(s)
4. 分层：按流动性三分层后，**在层内按 z 排序取多空两侧**
   - 每层分别构建，暴露等权，避免流动性溢价混入方向信号
5. 组合权重 w = 0.5*w_LOW_layer + 0.5*w_MID + 0.5*w_HIGH 归一
   → 实际是三层各 1/3 名义，层内多空各半
6. 成本：按 |w_t - w_{t-1}| 换手，单边 5bp
7. **资金费**：多头腿付 funding、空头腿收 funding（8h 一次，按日累加）

## 判定

- t_nw < 2 或 block CI 下界 ≤ 0 → 不采信
- 净收益（含资金费）必须仍为正，否则只是毛边
"""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
SPRINT = HERE.parents[1]
TMP = SPRINT / "_tmp"
CACHE = SPRINT / "_cache"
OUT = SPRINT / "_out"

COST_ONE_WAY = 5e-4


def nw_t(x, lag=5):
    x = np.asarray(x)[np.isfinite(x)]
    n = x.size
    if n < 10:
        return float("nan")
    m, d = x.mean(), x - x.mean()
    s = (d @ d) / n
    for k in range(1, min(lag, n - 1) + 1):
        s += 2 * (1 - k / (lag + 1)) * (d[k:] @ d[:-k]) / n
    return float(m / np.sqrt(max(s, 1e-18) / n))


def boot_ci(x, block=21, nb=1500, seed=13):
    x = np.asarray(x)[np.isfinite(x)]
    n = x.size
    if n < block * 2:
        return float("nan"), float("nan")
    rng = np.random.default_rng(seed)
    k = int(np.ceil(n / block))
    st = rng.integers(0, n - block, size=(nb, k))
    m = np.empty(nb)
    for i in range(nb):
        m[i] = x[(st[i][:, None] + np.arange(block)).ravel()[:n]].mean()
    return float(np.quantile(m, 0.025)), float(np.quantile(m, 0.975))


def load():
    z = np.load(TMP / "panel.npz", allow_pickle=True)
    return z["dates"], z["symbols"], z["close"], z["qv"]


def funded_returns(dates, syms, close, qv) -> np.ndarray:
    """逐日资金费收益（持多 1 单位永续、当日应付/应收的比例）。

    返回 (n_days, n_symbols)，单位是「当天资金费 / 名义」。缺数据填 0，
    并在覆盖率里单独报告，不假装有数据。
    """
    n_d, n_s = close.shape
    f = np.zeros((n_d, n_s), dtype=np.float32)
    have = np.zeros(n_s, dtype=bool)
    fdir = CACHE / "funding"
    fdir.mkdir(exist_ok=True)
    # 日期→**天数序号**只算一次；放在 1080 次循环里是纯浪费。
    # 注意必须与 ts//86_400_000 同量纲：一个是毫秒时间戳 1577836800000，
    # 另一个是天数 18262，直接比较永远匹配不上（valid 恒为 0，
    # 实测资金费 283 个标的全部贡献 +0.00bp）。
    day_idx = np.array(
        [int(np.datetime64(x).astype("datetime64[D]").astype(np.int64))
         for x in dates])
    for j, s in enumerate(syms):
        p = fdir / f"{s}.npz"
        if not p.is_file():
            continue
        try:
            d = np.load(p)
            ts, rate = d["ts"], d["rate"]
        except Exception:
            continue
        if ts.size == 0:
            continue
        # 8h 一次 → 按天累计；ts 是毫秒，除 86400000 得天数序号，
# 与 day_idx 同量纲
        days = (ts // 86_400_000).astype(np.int64)
        pos = np.searchsorted(day_idx, days)
        pos = np.clip(pos, 0, n_d - 1)
        valid = day_idx[pos] == days
        # **不能对 f[:, j] 直接 np.add.at**：列切片是视图，但 fancy-index
        # 写入落在临时副本上，原矩阵恒为 0（实测 283 个标的全零，
        # 导致资金费贡献显示 +0.00bp 却"覆盖率 283"）。
        # 先在一维数组上累加，再整体赋值回列。
        col = np.zeros(n_d, dtype=np.float64)
        np.add.at(col, pos[valid], rate[valid].astype(np.float64))
        f[:, j] = col
        have[j] = True
    return f, have


def build_signal(close, lookback: int, sign: int) -> np.ndarray:
    n_d = close.shape[0]
    sig = np.full_like(close, np.nan, dtype=np.float64)
    if lookback == 1:
        r = np.full_like(close, np.nan, dtype=np.float64)
        r[1:] = close[1:] / close[:-1] - 1
        sig[1:] = sign * np.clip(r[:-1], -0.9, 3.0)
    else:
        for t in range(lookback, n_d):
            sig[t] = sign * (close[t] / close[t - lookback] - 1)
    return sig


def run(close, qv, funding, sig, min_qv: float, n_layers: int = 3,
        within_frac: float = 0.3) -> tuple[np.ndarray, dict]:
    """层内按信号排序取多空，三层等名义合成。"""
    n_d, n_s = close.shape
    ret = np.full_like(close, np.nan, dtype=np.float64)
    ret[1:] = close[1:] / close[:-1] - 1
    ret = np.clip(ret, -0.9, 3.0)

    log_qv = np.log(np.maximum(qv, 1.0))
    adv = np.full_like(close, np.nan, dtype=np.float64)
    for t in range(20, n_d):
        adv[t] = np.nanmean(log_qv[t - 20:t], axis=0)

    gross_net = np.full(n_d, np.nan)     # 价格收益 - 成本
    funding_leg = np.full(n_d, np.nan)   # 资金费（多付空收 → 取负）
    turnover = np.full(n_d, np.nan)
    prev_w = np.zeros(n_s)
    expo = []

    for t in range(22, n_d - 1):
        a, s = adv[t], sig[t]
        ok = (np.isfinite(s) & np.isfinite(a) & (qv[t] >= min_qv)
              & np.isfinite(ret[t + 1]))
        if ok.sum() < 60:
            continue
        idx = np.where(ok)[0]
        q = a[idx]
        cuts = np.quantile(q, np.linspace(0, 1, n_layers + 1)[1:-1])
        layers = np.digitize(q, cuts)

        w = np.zeros(n_s)
        used = 0
        for L in range(n_layers):
            sel = idx[layers == L]
            if sel.size < 20:
                continue
            z = s[sel]
            k = max(2, int(sel.size * within_frac))
            order = np.argsort(z)
            shorts, longs = sel[order[:k]], sel[order[-k:]]
            w[longs] += 1.0 / (k * n_layers)
            w[shorts] -= 1.0 / (k * n_layers)
            used += 1
        if used == 0:
            continue
        g = float(np.nansum(w * ret[t + 1]))
        to = float(np.abs(w - prev_w).sum()) / 2.0
        gross_net[t] = g - to * COST_ONE_WAY
        # 资金费：多头付、空头收，符号与持仓相反
        funding_leg[t] = -float(np.nansum(w * funding[t]))
        turnover[t] = to
        expo.append(float(np.abs(w[w != 0]).sum()))
        prev_w = w

    stats = {
        "n_days": int(np.isfinite(gross_net).sum()),
        "gross_mean_bp": round(float(np.nanmean(gross_net)) * 1e4, 3),
        "funding_mean_bp": round(float(np.nanmean(funding_leg)) * 1e4, 3),
        "avg_turnover": round(float(np.nanmean(turnover)), 4),
        "avg_gross_exposure": round(float(np.mean(expo)), 3) if expo else 0.0,
    }
    total = gross_net + funding_leg
    return total, stats


def main() -> None:
    dates, syms, close, qv = load()
    print(f"panel {close.shape[0]}d x {close.shape[1]}s", flush=True)

    # 资金费只对「实际可能进组合」的标的下载：近 2 年 20 日均额 top 300。
    # 1080 × 82 月 = 8.8 万请求不现实，而且长尾币根本进不了 min_qv 闸门。
    focus = _focus_symbols(syms, qv, dates, top_n=300)
    fcov = _build_funding_cache(focus, dates)
    funding, have = funded_returns(dates, syms, close, qv)
    print(f"funding coverage {have.sum()}/{len(syms)} symbols "
          f"(focus {len(focus)})", flush=True)

    res = {"funding_coverage": {"symbols_with_funding": int(have.sum()),
                                "symbols_total": len(syms),
                                "download": fcov},
           "variants": []}

    for label, lb, sg in [("rev1", 1, -1), ("mom20", 20, +1),
                          ("rev5", 5, -1)]:
        sig = build_signal(close, lb, sg)
        for cap in (1e6, 1e7):
            tot, st = run(close, qv, funding, sig, cap)
            v = tot[np.isfinite(tot)]
            if v.size < 60:
                res["variants"].append({**st, "variant": label,
                                        "min_qv": cap, "status": "INSUFFICIENT"})
                continue
            lo, hi = boot_ci(v)
            res["variants"].append({
                **st, "variant": label, "min_qv": cap, "status": "OK",
                "net_mean_bp": round(float(v.mean()) * 1e4, 3),
                "net_t_nw": round(nw_t(v), 2),
                "net_ci95_bp": [round(lo * 1e4, 3), round(hi * 1e4, 3)],
                "net_ann_pct": round(float(v.mean()) * 365 * 100, 2),
                "hit_rate": round(float((v > 0).mean()), 4),
            })
            print(f"  {label} min_qv={cap:.0e} -> "
                  f"net {v.mean()*1e4:+.2f}bp/d t={nw_t(v):+.2f} "
                  f"funding {st['funding_mean_bp']:+.2f}bp", flush=True)

    p = OUT / "A16_xsec_v2.json"
    p.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
    print("written", p)


def _focus_symbols(syms, qv, dates, top_n: int = 300) -> list[str]:
    """近 2 年中位成交额最高的 top_n 个 symbol —— 只有这些可能进组合。"""
    recent = np.array([d >= "2024-12-01" for d in dates])
    sub = qv[recent]
    med = np.nanmedian(sub, axis=0)
    med = np.where(np.isfinite(med), med, 0.0)
    order = np.argsort(med)[::-1][:top_n]
    return [syms[i] for i in order if med[i] > 0]


def _build_funding_cache(syms, dates) -> dict:
    """下载/解析 monthly fundingRate → _cache/funding/{sym}.npz。

    只跑一次。失败静默跳过并计数——不允许用 0 假装有数据。
    """
    import urllib.request
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    S3 = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"
    fdir = CACHE / "funding"
    fdir.mkdir(exist_ok=True)
    months = _months(dates[0], dates[-1])
    ok, fail, skip = 0, 0, 0
    from concurrent.futures import ThreadPoolExecutor

    def one(s):
        nonlocal ok, fail, skip
        p = fdir / f"{s}.npz"
        if p.is_file():
            skip += 1
            return
        ts, rate_buf = [], []
        for ym in months:
            url = (f"{S3}/data/futures/um/monthly/fundingRate/{s}/"
                   f"{s}-fundingRate-{ym}.zip")
            dest = fdir / "raw" / s / f"{s}-fundingRate-{ym}.zip"
            if not dest.is_file():
                dest.parent.mkdir(parents=True, exist_ok=True)
                try:
                    raw = op.open(url, timeout=60).read()
                    if len(raw) < 100:
                        continue
                    dest.write_bytes(raw)
                except Exception:
                    continue
            try:
                with zipfile.ZipFile(dest) as z:
                    for n in z.namelist():
                        if not n.endswith(".csv"):
                            continue
                        for line in z.read(n).decode("utf-8", "replace").splitlines():
                            q = line.split(",")
                            # 表头是 calc_time,funding_interval_hours,last_funding_rate
                            # 第 2 列是间隔小时数（8），不是费率！取第 3 列。
                            if len(q) < 3 or q[1][:1].isalpha():
                                continue
                            try:
                                t = int(q[0])
                                if t > 10 ** 14:
                                    t //= 1000
                                rate = float(q[2])
                            except ValueError:
                                continue
                            # 合理性闸门：单次资金费 |rate| > 5% 视为解析错误，
                            # 真实极端值也到不了这个量级（正常 1–3bp）
                            if abs(rate) > 0.05:
                                continue
                            ts.append(t)
                            rate_buf.append(rate)
            except Exception:
                continue
        if ts:
            np.savez_compressed(p, ts=np.array(ts, dtype=np.int64),
                                rate=np.array(rate_buf, dtype=np.float32))
            ok += 1
        else:
            fail += 1

    with ThreadPoolExecutor(max_workers=12) as ex:
        list(ex.map(one, syms))
    return {"ok": ok, "fail": fail, "cached": skip, "months": len(months)}


def _months(a: str, b: str) -> list[str]:
    """接受 'YYYY-MM' 或 'YYYY-MM-DD'，统一按年月展开。"""
    y0, m0 = map(int, a.split("-")[:2])
    y1, m1 = map(int, b.split("-")[:2])
    out, y, m = [], y0, m0
    while (y, m) <= (y1, m1):
        out.append(f"{y:04d}-{m:02d}")
        m += 1
        if m > 12:
            y, m = y + 1, 1
    return out


if __name__ == "__main__":
    main()