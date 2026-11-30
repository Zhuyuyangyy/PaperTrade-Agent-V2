"""横截面动量族（cross-sectional momentum / reversal）。

## 一、这个族要回答什么

时序动量问「这个币自己过去涨没涨」；横截面动量问的是**相对强弱**：
每期把整个币池按过去 `lookback` 日收益排序，做多前 K 名、做空后 K 名。
两者不是同一个赌注——

* 时序动量在 2021 年那种全体上涨里靠 beta 赚钱；
* 横截面动量赚的是**币间分化**，全市场同涨同跌时它反而是空仓/白干。

所以这个族的价值不在于「能不能赚」，而在于它是**去掉 beta 之后还剩什么**
的直接检验。这也是为什么它必须在扣掉「同期限持有该币」之后再看（core.py
的第 2 条硬要求），而不是看净期望。

## 二、架构冲突：实验台是逐币跑的，横截面必须同时看全体

`core.run_attempt` 的契约是 `f(closes, **params)`，一次只喂**一个币**的收盘
序列。可横截面排序天然需要八条序列对齐在同一时间轴上。这是硬冲突，不能
靠改函数签名绕过（core.py 不许改）。

本模块的处理（**路线 A**：预计算面板 + mask 反查）：

1. 模块导入时把 `SYMBOLS` 全部读进内存，按**时间戳**（不是下标）对齐成
   一个 union 时间轴。之所以按时间戳：`core.load_candles` 对每个币分别做
   `start/end` 过滤，上市时间不同的币窗口长度不一样，按下标对齐会错位。
2. 对每个 union 时点，只用 `≤ j` 的价格算各币的 `lookback` 日收益，排序，
   得到「该时点谁是 +1 / 谁是 -1」。全程没有下标 > j 的项。
3. 把结果按**每个币自己的下标**落成 mask，并用 `tuple(closes)` 的内容指纹
   建立 `币 -> mask` 的映射。
4. 策略函数被调时，用 `hash(tuple(closes))` 反查自己是谁，返回对应 mask。

**这个方案成立的前提，必须写在明面上**：
   调用方喂进来的 closes 必须逐字节等于本模块导入时读到的那段窗口
   （同一份 CSV、同一组 START/END）。一旦不等，说明调用环境变了，
   本模块**默认直接抛错**而不是偷偷换成一个单币代理——见第四节。

另外两个必须知道的后果：

* **排名永远在完整 8 币池里做**，与 `run_lab.py --symbols` 无关。传子集只
  会少评估几条腿，不会改变「谁排第一」。这是横截面的正确语义，但也意味着
  **结果对币池构成敏感**（见第六节，资产池偏置）。
* **本模块跑出来的仍是「腿」，不是组合**。run_attempt 逐币给出每腿的
  net/excess；真正的横截面组合收益 = 同期各腿等权相加，那一步在
  run_lab/summarize 之外，本文件不做。所以单看某一腿的绝对收益没有意义，
  要看的是「同一 spec 下 8 条腿合起来的符号一致性」。

## 三、时点语义（与 signals.py 逐条对齐）

  * `positions[i]` 只能用 `closes[:i+1]`；本模块排序时用 `closes[i]/closes[i-lb]`；
  * 引擎把 `positions[i]` 当作 bar i 收盘可知，成交在 i+1 开盘；
  * `rebal > 1` 时，只在 `j % rebal == 0` 的时点重新排序并**持有到下次重排**，
    重排决策同样只用到 j 为止的数据。注意重排日程的原点是 union[0]，也就是
    START 那个交易日，换 START 会整体平移重排日（这是确定性的，不是前视）。

## 四、路线选择：为什么是 A，以及 A 的脆弱点在哪

选 A 而不是「单币近似」（路线 B）的理由：路线 B 本质上测的还是时序动量，
只是换了个名字。本仓库 #2 已经证伪过一次截面动量，如果这次再拿一个单币代理
去跑，结论无法与历史结果对话——那样的「证伪」是假的。

A 的真实脆弱点，不粉饰：

1. **对输入窗口极度敏感**。任何一处 START/END/CSV 变动都会让指纹失配。
   处理方式：默认**硬失败**（抛 RuntimeError 并在 attempt 里留下
   `positions: RuntimeError` 记录），而不是降级。理由——静默换成另一个策略
   会污染 trial ledger，比一次显式的失败更糟。需要调试单币时可开
   `XSECT_PROXY=1` 走代理，该代理的行号会明显不同、且注释里写明「非真横截面」。
2. **模块级状态**。面板在导入时构建一次，运行期不变。若有人中途改 CSV，
   mask 不会重算——这是刻意的（回测必须可复现），但也意味着「改了数据忘了
   重启进程」会得到旧答案。
3. **同进程多 START 实验**。若同一进程用两个不同 START 跑本族，只有与模块
   常量一致的那组能匹配上，另一组会硬失败。这是保护，不是 bug。

## 五、经济机制与失效条件

* `positions_xsec_mom`：横截面动量。机制是**信息扩散速度不同**——同一波
  叙事里资金先买龙头、后买补涨，排序把这段扩散的先后抓出来；另一个机制是
  **拥挤度/资金流持续性**。失效条件：①全市场相关性趋近 1（2021-05、2022-11
  这类同涨同跌），横截面分化消失，多空两边互相抵消还倒贴手续费；②反转
  主导的震荡市（2023 年那种宽幅横盘），过去 30 天的赢家下一段回吐。
* `positions_xsec_reversal`：短期反转。机制是**流动性冲击的过度反应**——
  单币日内被砸出坑，几天内均值回复。失效条件：①趋势市里做空赢家等于逆势
  接刀；②手续费。7 日反转每日重排，8 币里 K=1 的换手极高，4bp/边的成本会
  吃掉大部分毛收益，这是本族最容易被成本证伪的一支。
* 离散度过滤（`disp_min`）：只有当横截面收益的离散度（各币 `lookback` 日
  收益的总体标准差）超过阈值才开仓。这是把「同涨同跌就别玩」写成规则。
  它自己是**一个拟合出来的参数**——阈值是在同一段历史上挑的，会高估效果。

## 六、本族的已知结构性风险（写死在这里，防止后面被忽略）

1. **资产池偏置（survivorship）**：这 8 个币是「今天还活着且流动性好」的
   样本。2020 年时没人知道 SOL/DOGE 会走出那种行情。任何横截面策略在这种
   池子上都会系统性高估——被摘牌的币不会出现在做空腿里。
2. **相关性上行**：币圈相关性是时变的，危机时趋近 1。横截面多空的**有效
   自由度**远低于 8，K=2 时常常只是「做多 BTC 相关度最低的、做空最高的」，
   本质是一次 beta 中性但高波动的押注。
3. **腿级评估 vs 组合评估**：见第二节。逐腿的 excess 用「持有该币」做基准，
   对**空头腿系统性不利**（牛市里做空的 excess 一定会被扣成负的）。所以
   本族的空头腿数字偏保守，多头腿数字才是干净的可比值。要读组合结论，
   必须自己把 8 条腿按同一天对齐后相加，这部分本文件不做。
4. **排名用原始收益**，没有做波动率归一。这会让 DOGE 这类高波动币长期占据
   两端（要么常在前 K、要么常在后 K），等于偷偷加了一个高 beta 敞口。
   波动率归一版是另一个实验，本文件不测，以免一次引入两个变量。
5. **K 与池子大小耦合**：8 币池、K=2 时多空各占 25%，`K=1` 时各占 12.5%。
   池子换成 20 币，同样的 K 语义完全不同。跨池比较没有意义。
"""

from __future__ import annotations

import os
import statistics
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parents[1]
for _p in (str(_ROOT), str(_ROOT / "research" / "external"),
           str(_ROOT / "research" / "tsmom")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from research.strategy_lab.core import FamilySpec, load_candles  # noqa: E402

FAMILY = "xsection"
SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT",
           "XRPUSDT", "DOGEUSDT", "ADAUSDT", "LINKUSDT"]
START = "2020-09-01"
END = "2026-11-26"

_MIN_BARS = 60          # 与 core.run_attempt 的下限一致
_VALID_DIRS = (-1, 0, 1)

# 指纹失配时是否允许退化成单币代理（非真横截面）。默认关闭：
# 静默换策略比显式失败更危险，见模块 docstring 第四节。
_ALLOW_PROXY = os.environ.get("XSECT_PROXY", "") == "1"


# --------------------------------------------------------------------------
# 面板：按时间戳对齐八个币
# --------------------------------------------------------------------------

def _build_panel(symbols: list[str], start: str, end: str) -> dict | None:
    """读全部币，构建 union 时间轴 + 对齐矩阵。

    矩阵里用 None 表示「该币在该时点还没有数据」（上市晚），
    这类币在该时点的横截面排序中被**剔除**，而不是当作 0 收益——
    当成 0 会把它硬塞进中间名次，等于凭空造出一个中性仓位。
    """
    rows: dict[str, tuple[list[int], list[float]]] = {}
    for s in symbols:
        cs = load_candles(s, start=start, end=end)
        if len(cs) < _MIN_BARS:
            continue
        rows[s] = ([c["t"] for c in cs], [c["c"] for c in cs])
    if not rows:
        return None

    union = sorted({t for ts, _ in rows.values() for t in ts})
    at = {t: i for i, t in enumerate(union)}
    n = len(union)

    mat: dict[str, list[float | None]] = {}
    own: dict[str, tuple[list[int], list[float], list[int]]] = {}
    for s, (ts, cl) in rows.items():
        col: list[float | None] = [None] * n
        for t, c in zip(ts, cl):
            col[at[t]] = c
        mat[s] = col
        own[s] = (ts, cl, [at[t] for t in ts])

    return {"union": union, "mat": mat, "own": own}


_PANEL = _build_panel(SYMBOLS, START, END)

# hash(tuple(closes)) -> [(symbol, closes_tuple), ...]，用完整 tuple 复核防碰撞
_FINGERPRINT: dict[int, list[tuple[str, tuple]]] = {}
if _PANEL is not None:
    for _s, (_ts, _cl, _u) in _PANEL["own"].items():
        _FINGERPRINT.setdefault(hash(tuple(_cl)), []).append((_s, tuple(_cl)))

_MASK_CACHE: dict[tuple, dict[str, list[int]]] = {}


def _match_symbol(closes: list[float]) -> str | None:
    """按 closes 内容反查币名。不同币的窗口截取长度不同，所以只能按内容匹配。"""
    h = hash(tuple(closes))
    for sym, ref in _FINGERPRINT.get(h, ()):
        if len(ref) == len(closes) and all(a == b for a, b in zip(ref, closes)):
            return sym
    return None


# --------------------------------------------------------------------------
# mask 计算：每个时点做一次横截面排序
# --------------------------------------------------------------------------

def _mask_table(kind: str, k: int, lookback: int, rebal: int,
                disp_min: float, legs: str,
                panel: dict | None = None) -> dict[str, list[int]]:
    """算一组参数下「每个币、每根 bar 的目标仓位」。

    排序全部在 union 时间轴上做，最后再映射回各币自己的下标。
    每个时点 j 只用 `mat[s][j]` 和 `mat[s][j-lookback]`，结构上不可能前视。

    `panel` 只在冒烟自检里传（用更早的 END 重建一份面板，比对重叠区间是否
    一致——这是唯一能在数据层面验证「不看未来」的办法；按下标截断 closes
    会破坏内容指纹，反而测不到东西）。
    """
    pan = panel if panel is not None else _PANEL
    if pan is None:
        raise RuntimeError(
            "横截面面板为空：SYMBOLS 里没有任何币的数据。"
            f"检查 research/tsmom/data 与 START={START} END={END}")
    # 面板身份用「首尾时间戳 + 长度」而不是 id()：id 会在对象回收后复用
    key = (pan["union"][0], pan["union"][-1], len(pan["union"]),
           kind, k, lookback, rebal, disp_min, legs)
    hit = _MASK_CACHE.get(key)
    if hit is not None:
        return hit

    union = pan["union"]
    mat = pan["mat"]
    own = pan["own"]
    n = len(union)
    rebal = max(1, int(rebal))

    # 每个时点的决策，先落在 union 轴上（持有到下次重排）
    dir_union = {s: [0] * n for s in mat}
    cur = {s: 0 for s in mat}

    for j in range(n):
        if j % rebal == 0:
            rets: dict[str, float] = {}
            if j >= lookback:
                for s, col in mat.items():
                    c1, c0 = col[j], col[j - lookback]
                    if c1 is None or c0 is None or c0 <= 0:
                        continue
                    rets[s] = c1 / c0 - 1.0

            # 离散度过滤：全市场同涨同跌时不开仓。ret
            if disp_min > 0 and len(rets) >= 2:
                if statistics.pstdev(rets.values()) < disp_min:
                    rets = {}

            new = {s: 0 for s in mat}
            if len(rets) >= 2:
                # 并列时按币名做确定性的 tie-break，避免排序依赖 dict 顺序
                order = sorted(rets, key=lambda s: (-rets[s], s))
                if legs == "long":
                    top = order[:min(k, len(order))]
                    bot: list[str] = []
                else:
                    kk = min(k, len(order) // 2)   # 多空不能重叠
                    top, bot = (order[:kk], order[-kk:]) if kk else ([], [])
                for s in top:
                    new[s] = 1
                for s in bot:
                    new[s] = -1
                if kind == "rev":
                    # 反转 = 动量排序取反：做空赢家、做多输家
                    new = {s: -d for s, d in new.items()}
            cur = new
        for s in dir_union:
            dir_union[s][j] = cur[s]

    out = {s: [dir_union[s][j] for j in uidx] for s, (_ts, _cl, uidx) in own.items()}
    _MASK_CACHE[key] = out
    return out


# --------------------------------------------------------------------------
# 路线 B：单币代理（**不是真横截面**，只在 XSECT_PROXY=1 时用于调试）
# --------------------------------------------------------------------------

def _proxy(closes: list[float], lookback: int, rebal: int,
           kind: str, legs: str, thr: float = 0.75) -> list[int]:
    """用「该币收益相对自身波动的 z 值」近似横截面排名强弱。

    明确说明：这只是把绝对动量的强弱标准化，**丢失了「同一天别的币涨得更多」
    这个信息**，所以它测的是时序动量 + 波动过滤，与本族主假设不是同一件事。
    它的唯一用途是在指纹失配时给出一个可运行但不该被引用的对照。
    """
    n = len(closes)
    pos = [0] * n
    rebal = max(1, int(rebal))
    cur = 0
    rets = [0.0] * n
    for i in range(1, n):
        rets[i] = closes[i] / closes[i - 1] - 1.0
    for i in range(n):
        if i % rebal == 0:
            if i >= max(lookback, 2):
                w = rets[i - lookback + 1: i + 1]
                sd = statistics.pstdev(w)
                r = closes[i] / closes[i - lookback] - 1.0
                cur = 0
                if sd > 0:
                    z = r / (sd * (lookback ** 0.5))
                    if z >= thr:
                        cur = 1
                    elif z <= -thr:
                        cur = -1
                if kind == "rev":
                    cur = -cur
                if legs == "long":
                    cur = max(0, cur)
            else:
                cur = 0
        pos[i] = cur
    return pos


# --------------------------------------------------------------------------
# 公开策略函数（core 的契约：closes -> 等长 -1/0/1 序列）
# --------------------------------------------------------------------------

def _positions(closes: list[float], *, kind: str, rank_top_k: int, lookback: int,
               rebal: int, disp_min: float, legs: str) -> list[int]:
    sym = _match_symbol(closes)
    if sym is None:
        if not _ALLOW_PROXY:
            raise RuntimeError(
                "横截面 mask 匹配失败：传入的 closes 与模块导入时读到的时间窗"
                "不一致。可能原因：START/END 被改、CSV 被更新、或传入了"
                f"{FAMILY} 币池以外的标的（len={len(closes)}）。"
                "需要单币近似调试时设 XSECT_PROXY=1（那不是真横截面）。")
        return _proxy(closes, lookback, rebal, kind, legs)
    tbl = _mask_table(kind, int(rank_top_k), int(lookback),
                      int(rebal), float(disp_min), legs)
    mask = tbl.get(sym)
    if mask is None or len(mask) != len(closes):
        raise RuntimeError(
            f"{sym} 的 mask 长度 {0 if mask is None else len(mask)} "
            f"与传入 closes 长度 {len(closes)} 不一致")
    return list(mask)


def positions_xsec_mom(closes: list[float], rank_top_k: int = 1,
                       lookback: int = 30, rebal: int = 1,
                       disp_min: float = 0.0,
                       legs: str = "ls") -> list[int]:
    """横截面动量：做多过去 lookback 日收益前 K 名，做空后 K 名。

    legs="long" 时只留多头腿（空头一律空仓），用于给引擎一个方向单一的
    对照组镜像——多空混合的腿拿不到公平的选择性检验。
    """
    return _positions(closes, kind="mom", rank_top_k=rank_top_k,
                      lookback=lookback, rebal=rebal, disp_min=disp_min,
                      legs=legs)


def positions_xsec_reversal(closes: list[float], rank_top_k: int = 1,
                            lookback: int = 7, rebal: int = 1,
                            disp_min: float = 0.0,
                            legs: str = "ls") -> list[int]:
    """横截面反转：做空赢家、做多输家（短期过度反应的均值回复）。

    与动量共用同一套排序，只是方向取反——这样两者的唯一差别就是方向，
    比较才有意义。
    """
    return _positions(closes, kind="rev", rank_top_k=rank_top_k,
                      lookback=lookback, rebal=rebal, disp_min=disp_min,
                      legs=legs)


# --------------------------------------------------------------------------
# 预注册配置：跑之前定好，跑完不改（16 组，含空头腿与换手控制）
# --------------------------------------------------------------------------

def specs() -> list[FamilySpec]:
    """预注册的 16 组。

    分组意图：
      * 1-5   主假设：动量在 7/30/90 日、K=1/2 上是否稳定（参数敏感性）
      * 6-8   只做多：把 beta 拿掉一次，看纯选择题还剩多少
      * 9-10  降低换手：rebal=7，检验成本是否吃掉全部毛收益
      * 11-14 反转：与动量方向相反，作为「机制是否真是动量」的反证
      * 15-16 离散度过滤：只在币间分化足够大时开仓
    """
    out: list[FamilySpec] = []

    def add(name: str, fn, **params) -> None:
        out.append(FamilySpec(family=FAMILY, name=name, fn=fn,
                              params=params, venue="spot", funding=False))

    # 1-5 动量主假设
    for lb in (7, 30, 90):
        add(f"xsec_mom_lb{lb}_k1_ls", positions_xsec_mom,
            rank_top_k=1, lookback=lb, rebal=1, disp_min=0.0, legs="ls")
    add("xsec_mom_lb30_k2_ls", positions_xsec_mom,
        rank_top_k=2, lookback=30, rebal=1, disp_min=0.0, legs="ls")
    add("xsec_mom_lb90_k2_ls", positions_xsec_mom,
        rank_top_k=2, lookback=90, rebal=1, disp_min=0.0, legs="ls")

    # 6-8 只做多（干净的超额口径）
    add("xsec_mom_lb30_k1_long", positions_xsec_mom,
        rank_top_k=1, lookback=30, rebal=1, disp_min=0.0, legs="long")
    add("xsec_mom_lb90_k1_long", positions_xsec_mom,
        rank_top_k=1, lookback=90, rebal=1, disp_min=0.0, legs="long")
    add("xsec_mom_lb30_k2_long", positions_xsec_mom,
        rank_top_k=2, lookback=30, rebal=1, disp_min=0.0, legs="long")

    # 9-10 换手控制（周度重排）
    add("xsec_mom_lb30_k1_ls_r7", positions_xsec_mom,
        rank_top_k=1, lookback=30, rebal=7, disp_min=0.0, legs="ls")
    add("xsec_mom_lb90_k2_ls_r7", positions_xsec_mom,
        rank_top_k=2, lookback=90, rebal=7, disp_min=0.0, legs="ls")

    # 11-14 反转
    for lb in (7, 14, 30):
        add(f"xsec_rev_lb{lb}_k1_ls", positions_xsec_reversal,
            rank_top_k=1, lookback=lb, rebal=1, disp_min=0.0, legs="ls")
    add("xsec_rev_lb7_k1_long", positions_xsec_reversal,
        rank_top_k=1, lookback=7, rebal=1, disp_min=0.0, legs="long")

    # 15-16 离散度过滤
    add("xsec_mom_lb30_k1_ls_d3", positions_xsec_mom,
        rank_top_k=1, lookback=30, rebal=1, disp_min=0.03, legs="ls")
    add("xsec_mom_lb30_k2_ls_d5", positions_xsec_mom,
        rank_top_k=2, lookback=30, rebal=1, disp_min=0.05, legs="ls")

    assert len(out) <= 16, f"预注册组数 {len(out)} > 16"
    return out


# --------------------------------------------------------------------------
# 冒烟自检：python -m research.strategy_lab.fam_xsection
# --------------------------------------------------------------------------

def _smoke() -> int:
    import csv as _csv

    print("=" * 90)
    print(f"{FAMILY} 冒烟自检")
    print("=" * 90)
    if _PANEL is None:
        print("面板为空 —— 失败")
        return 1
    union = _PANEL["union"]
    own = _PANEL["own"]
    print(f"币 {len(own)} 个 | union 根数 {len(union)} | "
          f"各币窗口 {[len(own[s][1]) for s in own]}")
    print(f"指纹条目 {sum(len(v) for v in _FINGERPRINT.values())}")

    closes_of = {s: own[s][1] for s in own}
    bad = 0

    # 1) 契约：等长、取值合法、真的开过仓
    for sp in specs():
        stats = []
        for s in own:
            pos = sp.fn(closes_of[s], **sp.params)
            if len(pos) != len(closes_of[s]):
                print(f"[长度错] {sp.name}/{s}: {len(pos)} vs {len(closes_of[s])}")
                bad += 1
                continue
            if set(pos) - set(_VALID_DIRS):
                print(f"[取值错] {sp.name}/{s}: {set(pos)}")
                bad += 1
            in_mkt = sum(1 for p in pos if p)
            flips = sum(1 for i in range(1, len(pos)) if pos[i] != pos[i - 1])
            stats.append((in_mkt / len(pos) * 100, flips))
        if stats:
            print(f"  {sp.name:<26} 在场{sorted(x[0] for x in stats)[len(stats)//2]:>5.1f}%"
                  f"  中位翻仓{int(sorted(x[1] for x in stats)[len(stats)//2]):>4}")

    # 2) 无前视：用更早的 END 重建面板，重叠区间的仓位必须逐个相同。
    #    这是唯一有效的前视检验——按下标截断 closes 会破坏内容指纹，
    #    测到的是「指纹失配」而不是「有没有偷看未来」。
    for cut_end in ("2023-01-01", "2024-06-01"):
        trunc = _build_panel(SYMBOLS, START, cut_end)
        if trunc is None:
            print(f"[面板] END={cut_end} 重建失败")
            bad += 1
            continue
        n_cmp = 0
        for sp in specs():
            kind = "rev" if sp.fn is positions_xsec_reversal else "mom"
            args = (kind, sp.params["rank_top_k"], sp.params["lookback"],
                    sp.params["rebal"], sp.params["disp_min"], sp.params["legs"])
            fullt = _mask_table(*args)
            trun = _mask_table(*args, panel=trunc)
            for s, (tts, _cl, _ui) in trunc["own"].items():
                fmap = {t: fullt[s][i] for i, t in enumerate(own[s][0])}
                for i, t in enumerate(tts):
                    if fmap[t] != trun[s][i]:
                        print(f"[前视] END={cut_end} {sp.name}/{s} {t}: "
                              f"截断={trun[s][i]} 全量={fmap[t]}")
                        bad += 1
                    n_cmp += 1
        print(f"  前视检验 END={cut_end}：比对 {n_cmp} 个 (币, 时点)")

    # 3) 独立复核：直接从 CSV 重算排名，与 mask 对照（mom lb30 k1 ls）
    truth: dict[str, dict[int, float]] = {}
    for s in own:
        p = _HERE.parent / "tsmom" / "data" / f"{s}.csv"
        d: dict[int, float] = {}
        with p.open(newline="", encoding="utf-8-sig") as fh:
            for r in _csv.DictReader(fh):
                d[int(r["t"])] = float(r["c"])
        truth[s] = d
    sp = [x for x in specs() if x.name == "xsec_mom_lb30_k1_ls"][0]
    tbl = _mask_table("mom", 1, 30, 1, 0.0, "ls")
    checked = 0
    for j in (400, 800, 1200, 1700, len(union) - 1):
        t, t0 = union[j], union[j - 30]
        rets = {s: truth[s][t] / truth[s][t0] - 1.0
                for s in own if t in truth[s] and t0 in truth[s]}
        order = sorted(rets, key=lambda s: (-rets[s], s))
        want = {s: 0 for s in own}
        want[order[0]] = 1
        want[order[-1]] = -1
        for s in own:
            i = own[s][2].index(j)
            if tbl[s][i] != want[s]:
                print(f"[排名不一致] t={t} {s}: mask={tbl[s][i]} 独立={want[s]}")
                bad += 1
            checked += 1
    print(f"  独立复核 {checked} 个 (时点, 币) 单元格")

    # 4) 粗略毛收益（不含费）——只看符号与量级是否荒谬
    print("-" * 90)
    for name in ("xsec_mom_lb30_k1_ls", "xsec_mom_lb30_k1_long",
                 "xsec_rev_lb7_k1_ls"):
        sp = [x for x in specs() if x.name == name][0]
        agg = []
        for s in own:
            cl = closes_of[s]
            pos = sp.fn(cl, **sp.params)
            pnl = [pos[i] * (cl[i] / cl[i - 1] - 1.0) for i in range(1, len(cl))]
            daily = sum(pnl) / len(pnl)
            leg_trades = sum(1 for i in range(1, len(pos)) if pos[i] != pos[i - 1])
            agg.append((daily * 1e4, leg_trades))
        m = statistics.fmean(x[0] for x in agg)
        print(f"  {name:<26} 组合毛日均 {m:>+7.2f}bp  "
              f"平均每腿翻仓 {statistics.fmean(x[1] for x in agg):>6.0f}")

    print("-" * 90)
    print("通过" if bad == 0 else f"失败 {bad} 项")
    return 0 if bad == 0 else 2


if __name__ == "__main__":
    raise SystemExit(_smoke())
