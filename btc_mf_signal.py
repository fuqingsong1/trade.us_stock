#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
btc_mf_signal.py —— BTC 四因子择时信号（独立计算，供 dashboard 展示）

与 alpha_lab/btc_strategy.py 完全同一套参数：
    综合分 = [ z(价格/MA200-1) + z(-(DXY/DXY_MA200-1)) + z(-(TLT/TLT[-60]-1)) + z(F&G) ] / 4
    z = 252 日滚动、min_periods=60、clip(-3, 3)
    连续 3 天 > +0.30 → 满仓，否则空仓；最短持有 10 天

数据源（全部免费公开）：
    BTC 日线   fapi.binance.com / data-api.binance.vision
    DXY  TLT   Yahoo chart API
    恐惧贪婪   api.alternative.me

输出：binance/btc_mf_signal.json（dashboard.py 读取渲染）

用法：
    python btc_mf_signal.py          # 计算并落盘
    python btc_mf_signal.py --print  # 只打印，不落盘
    python btc_mf_signal.py --quiet   # 静默（计划任务用）
"""
import os
import sys
import json
import time
import argparse
from datetime import datetime, timezone, date, timedelta
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PARENT = SCRIPT_DIR.parent
sys.path.insert(0, str(PARENT))
try:
    from utils import _auto_proxy
except Exception:
    def _auto_proxy(url):
        return {}

OUT_F = SCRIPT_DIR / "btc_mf_signal.json"

# ===== 策略参数（改这里即可，与 alpha_lab 保持一致）=====
TH = 0.30
SMOOTH = 3
MIN_HOLD = 10
Z_WIN = 252
Z_MINP = 60
MA_WIN = 200
MA_MINP = 100
RATE_LAG = 60
TD = 365


# =====================================================================
# HTTP
# =====================================================================
def _get_json(url, timeout=20, retries=3):
    import requests
    kw = {}
    p = _auto_proxy(url)
    if p:
        kw["proxies"] = p
    err = None
    for i in range(retries):
        try:
            r = requests.get(url, timeout=timeout,
                             headers={"User-Agent": "Mozilla/5.0"}, **kw)
            r.raise_for_status()
            return r.json()
        except Exception as e:
            err = e
            if i < retries - 1:
                time.sleep(1.2 * (i + 1))
    raise err


def _ts2date(ts):
    """支持秒 / 毫秒时间戳 → UTC 日期"""
    ts = float(ts)
    if ts > 1e11:
        ts /= 1000.0
    return datetime.fromtimestamp(ts, tz=timezone.utc).date()


# =====================================================================
# 数据源
# =====================================================================
def fetch_btc(limit=1500):
    """BTC 日线收盘价，返回 [(date, close)] 升序"""
    candidates = [
        ("https://fapi.binance.com", "/fapi/v1/klines"),
        ("https://data-api.binance.vision", "/api/v3/klines"),
    ]
    errs = []
    for base, path in candidates:
        try:
            u = f"{base}{path}?symbol=BTCUSDT&interval=1d&limit={limit}"
            j = _get_json(u)
            if isinstance(j, list) and len(j) > 50:
                # 只保留已收盘的日线: 币安 1d K线 openTime=UTC00:00, closeTime=+24h-1ms
                # 北京时间 08:00 之后当根尚未收盘, 其 close 是盘中价, 会引入前视偏差
                now_ms = time.time() * 1000
                rows = [(_ts2date(k[0]), float(k[4])) for k in j
                        if float(k[6]) < now_ms]
                rows.sort(key=lambda x: x[0])
                return rows, f"{base}{path}"
        except Exception as e:
            errs.append(f"{base}: {e}")
    raise RuntimeError("BTC K线全部失败: " + " | ".join(errs))


def fetch_yahoo(sym, rng="2y"):
    """Yahoo chart 日线收盘，返回 [(date, close)] 升序"""
    u = (f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
         f"?interval=1d&range={rng}&includePrePost=false")
    j = _get_json(u)
    res = j["chart"]["result"][0]
    ts = res.get("timestamp") or []
    q = res["indicators"]["quote"][0]
    closes = q.get("close") or []
    out = []
    for t, c in zip(ts, closes):
        if c is None:
            continue
        out.append((_ts2date(t), float(c)))
    out.sort(key=lambda x: x[0])
    return out


def fetch_fng():
    u = "https://api.alternative.me/fng/?limit=0&format=json"
    j = _get_json(u)
    out = []
    for it in j.get("data", []):
        try:
            out.append((_ts2date(it["timestamp"]), float(it["value"])))
        except Exception:
            continue
    out.sort(key=lambda x: x[0])
    return out


# =====================================================================
# 数组工具（纯 Python，不依赖 pandas）
# =====================================================================
def rmean(xs, n, minp):
    out = [None] * len(xs)
    s = 0.0
    cnt = 0
    for i, v in enumerate(xs):
        if v is not None:
            s += v
            cnt += 1
        j = i - n
        if j >= 0 and xs[j] is not None:
            s -= xs[j]
            cnt -= 1
        if cnt >= minp:
            out[i] = s / cnt
    return out


def rstd(xs, n, minp):
    """样本标准差（ddof=1，与 pandas 默认一致）"""
    out = [None] * len(xs)
    for i in range(len(xs)):
        w = [v for v in xs[max(0, i - n + 1):i + 1] if v is not None]
        if len(w) >= minp and len(w) > 1:
            m = sum(w) / len(w)
            var = sum((x - m) ** 2 for x in w) / (len(w) - 1)
            out[i] = var ** 0.5
    return out


def zscore(xs, n=Z_WIN, minp=Z_MINP):
    m = rmean(xs, n, minp)
    s = rstd(xs, n, minp)
    out = []
    for i, v in enumerate(xs):
        if v is None or m[i] is None or not s[i]:
            out.append(None)
        else:
            z = (v - m[i]) / s[i]
            out.append(max(-3.0, min(3.0, z)))
    return out


def align_to(btc_dates, pairs, default=None):
    """把 (date, value) 对齐到 BTC 日历，缺失前向填充"""
    mp = dict(pairs)
    out = []
    last = default
    for d in btc_dates:
        if d in mp and mp[d] is not None:
            last = mp[d]
        out.append(last)
    return out


def make_signal(score, th=TH, smooth=SMOOTH, min_hold=MIN_HOLD):
    raw = [1.0 if (s is not None and s > th) else 0.0 for s in score]
    sm = []
    for i in range(len(raw)):
        w = raw[max(0, i - smooth + 1):i + 1]
        sm.append(sum(w) / len(w) if w else 0.0)
    sig = [1.0 if v > 0.5 else 0.0 for v in sm]
    if min_hold > 0:
        out = list(sig)
        held = 0
        for i in range(len(out)):
            if out[i] > 0.5:
                held += 1
            elif 0 < held < min_hold:
                out[i] = 1.0
                held += 1
            else:
                held = 0
        sig = out
    return sig


def perf(nav, dates):
    if len(nav) < 60:
        return {}
    n = len(nav)
    yrs = max((dates[-1] - dates[0]).days / 365.25, 1e-6)
    total = nav[-1] / nav[0] - 1
    cagr = (1 + total) ** (1 / yrs) - 1 if total > -1 else -1.0
    rets = [nav[i] / nav[i - 1] - 1 for i in range(1, n)]
    m = sum(rets) / len(rets)
    var = sum((r - m) ** 2 for r in rets) / (len(rets) - 1) if len(rets) > 1 else 0
    vol = var ** 0.5 * (TD ** 0.5)
    peak, mdd = nav[0], 0.0
    for v in nav:
        peak = max(peak, v)
        mdd = min(mdd, v / peak - 1)
    return dict(
        cagr=round(cagr * 100, 1),
        vol=round(vol * 100, 1),
        sharpe=round((cagr - 0.02) / vol, 2) if vol > 0 else None,
        mdd=round(mdd * 100, 1),
    )


# =====================================================================
# 主流程
# =====================================================================
def compute():
    btc, btc_src = fetch_btc()
    dxy = fetch_yahoo("DX-Y.NYB", "5y")
    tlt = fetch_yahoo("TLT", "5y")
    fng = fetch_fng()

    dates = [d for d, _ in btc]
    close = [c for _, c in btc]

    # 对齐到 BTC 日历 → 再整体滞后 1 天（美股收盘晚于 BTC 当日 K 线，防时间穿越）
    dxy_a = align_to(dates, dxy)
    tlt_a = align_to(dates, tlt)
    fng_a = align_to(dates, fng)

    dxy_s = [None] + dxy_a[:-1]
    tlt_s = [None] + tlt_a[:-1]
    fng_s = [None] + fng_a[:-1]

    # ---- 四因子原始值 ----
    ma200 = rmean(close, MA_WIN, MA_MINP)
    f_trend = [(close[i] / ma200[i] - 1) if ma200[i] else None for i in range(len(close))]

    dxy_ma = rmean(dxy_s, MA_WIN, MA_MINP)
    f_dxy = [(-(dxy_s[i] / dxy_ma[i] - 1)) if (dxy_ma[i] and dxy_s[i]) else None
             for i in range(len(dxy_s))]

    f_rate = []
    for i in range(len(tlt_s)):
        if i >= RATE_LAG and tlt_s[i] and tlt_s[i - RATE_LAG]:
            f_rate.append(-(tlt_s[i] / tlt_s[i - RATE_LAG] - 1))
        else:
            f_rate.append(None)

    f_fng = fng_s

    # ---- z 化 + 综合分 ----
    z_trend = zscore(f_trend)
    z_dxy = zscore(f_dxy)
    z_rate = zscore(f_rate)
    z_fng = zscore(f_fng)

    score = []
    for i in range(len(close)):
        vals = [z_trend[i], z_dxy[i], z_rate[i], z_fng[i]]
        vals = [v for v in vals if v is not None]
        score.append(sum(vals) / 4.0 if len(vals) == 4 else None)

    sig = make_signal(score)

    # ---- 净值（信号次日生效，双边成本 0.06%）----
    COST = 0.0006
    rets = [0.0] + [close[i] / close[i - 1] - 1 for i in range(1, len(close))]
    pos = [0.0] + sig[:-1]
    nav, bh = [1.0], [1.0]
    for i in range(1, len(close)):
        turn = abs(pos[i] - pos[i - 1])
        nav.append(nav[-1] * (1 + pos[i] * rets[i] - turn * COST))
        bh.append(bh[-1] * (1 + rets[i]))

    # ---- 最近切换 ----
    last_switch_idx = 0
    for i in range(len(sig) - 1, 0, -1):
        if sig[i] != sig[i - 1]:
            last_switch_idx = i
            break

    stats = perf(nav, dates)
    stats_bh = perf(bh, dates)

    # ---- 最近一年净值曲线（sparkline 用）----
    cut = dates[-1] - timedelta(days=365)
    idx = [i for i, d in enumerate(dates) if d >= cut]
    base_s = nav[idx[0]] if idx else 1.0
    base_b = bh[idx[0]] if idx else 1.0
    spark = [{"d": dates[i].isoformat(),
              "s": round(nav[i] / base_s * 100, 2),
              "b": round(bh[i] / base_b * 100, 2)} for i in idx]

    last = len(close) - 1
    return {
        "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "date": dates[last].isoformat(),
        "close": round(close[last], 2),
        "score": round(score[last], 2) if score[last] is not None else None,
        "target": int(sig[last]),
        "signal_text": "满仓" if sig[last] > 0.5 else "空仓",
        "last_switch_date": dates[last_switch_idx].isoformat() if last_switch_idx else None,
        "last_switch_to": int(sig[last_switch_idx]) if last_switch_idx else None,
        "days_in_state": (dates[last] - dates[last_switch_idx]).days if last_switch_idx else None,
        "factors": [
            {"key": "ma_ratio_200", "name": "趋势 · 价格/MA200",
             "raw": round(f_trend[last], 4) if f_trend[last] is not None else None,
             "z": round(z_trend[last], 2) if z_trend[last] is not None else None},
            {"key": "dxy_trend", "name": "美元 · DXY 反向",
             "raw": round(f_dxy[last], 4) if f_dxy[last] is not None else None,
             "z": round(z_dxy[last], 2) if z_dxy[last] is not None else None},
            {"key": "rate_impulse_60", "name": "利率 · TLT 60日反向",
             "raw": round(f_rate[last], 4) if f_rate[last] is not None else None,
             "z": round(z_rate[last], 2) if z_rate[last] is not None else None},
            {"key": "fng", "name": "情绪 · 恐惧贪婪",
             "raw": round(f_fng[last], 1) if f_fng[last] is not None else None,
             "z": round(z_fng[last], 2) if z_fng[last] is not None else None},
        ],
        "stats": stats,
        "stats_bh": stats_bh,
        "expo": round(sum(sig) / len(sig) * 100, 1),
        "spark": spark,
        "meta": {"th": TH, "smooth": SMOOTH, "min_hold": MIN_HOLD,
                 "z_win": Z_WIN, "btc_src": btc_src,
                 "bars": len(close), "start": dates[0].isoformat()},
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--print", dest="only_print", action="store_true")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    try:
        d = compute()
    except Exception as e:
        if not args.quiet:
            print(f"[btc_mf] 计算失败: {e}")
        return 1

    if not args.only_print:
        OUT_F.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")

    if not args.quiet:
        print("=" * 78)
        print(f"BTC 四因子择时 | {d['date']} | 收盘 {d['close']:,.0f}")
        print("=" * 78)
        for f in d["factors"]:
            print(f"  {f['name']:22s} 原始 {str(f['raw']):>10s}   z {str(f['z']):>6s}")
        print(f"  {'综合分':22s} {'':>10s}   {d['score']:+.2f}  → {d['signal_text']}")
        print(f"\n  最近切换 {d['last_switch_date']} → "
              f"{'满仓' if d['last_switch_to'] else '空仓'}（已 {d['days_in_state']} 天）")
        s, b = d["stats"], d["stats_bh"]
        print(f"\n  策略   {s.get('cagr')}% / 夏普 {s.get('sharpe')} / 回撤 {s.get('mdd')}% / 在场 {d['expo']}%")
        print(f"  买入持有 {b.get('cagr')}% / 夏普 {b.get('sharpe')} / 回撤 {b.get('mdd')}%")
        if not args.only_print:
            print(f"\n已写入 {OUT_F}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
