#!/usr/bin/env python3
"""币安雷达（外站版）：stdlib only，免 key，走 www.binance.com 代理 fapi。
板块：涨/跌幅、共振强档、八线起爆、挤压候选、RVOL爆量、Fib回踩、
成本位、OI异动、偷偷加仓、多空比极端、费率极端/分位、黄金XAU、成交额。
缓存 15 分钟，后台刷新。扫描输出不含止盈参考位。
另合并信号推送：每轮刷新后顺带两段式质量扫描（八线突破+站稳+OI跟进+
顺BTC大势+费率不拥挤），合格新币推 TG（TG_TOKEN/TG_CHAT_ID 环境变量）。
"""
import bisect, json, math, os, sys, threading, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timezone, timedelta
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BN = "https://www.binance.com"
UA = {"User-Agent": "market-radar/2.1"}
EXCLUDE = {"USDC","DAI","FDUSD","USDE","USD1","TUSD","FRAX","USDP","GUSD","BUSD",
           "DOLA","UST","USTC","LUSD","PYUSD","EURC","USDD","PAXG","XAUT"}
CACHE = {"ts": 0, "data": None, "body": None, "err": None}
LOCK = threading.Lock()
BUILD_LOCK = threading.Lock()          # single-flight: 同一时刻只许一个 build
PERPS = {"ts": 0, "set": None}         # exchangeInfo 缓存 24h
RATE_LOCK = threading.Lock()
RATE_NEXT = [0.0]
REQ_GAP = 0.25                         # 全局请求间隔下限 ~4 req/s，摊平 CPU 峰值

def _throttle():
    with RATE_LOCK:
        now = time.monotonic()
        wait = max(0.0, RATE_NEXT[0] - now)
        RATE_NEXT[0] = max(now, RATE_NEXT[0]) + REQ_GAP
    if wait: time.sleep(wait)

def get_json(url, timeout=20):
    _throttle()
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)

def bn_get(path, params=None):
    url = BN + path
    if params: url += "?" + urllib.parse.urlencode(params)
    d = get_json(url)
    if isinstance(d, dict) and "code" in d:
        raise RuntimeError(f"{path} {d['code']}: {d.get('msg')}")
    return d

def disp(s):
    b = s[:-4] if s.endswith("USDT") else s
    return b[4:] if b.startswith("1000") else b

def ema_pair(vals, n):
    """一次遍历同时得 EMA(全序列) 与 EMA(去掉最后一根)。"""
    k = 2/(n+1); out = prev = vals[0]
    for v in vals[1:]:
        prev = out; out = v*k + out*(1-k)
    return out, prev

def analyze(sym):
    """一根 4h K 线序列算：八线/挤压/BB/RVOL/Fib/成本位。"""
    try:
        rows = bn_get("/fapi/v1/klines", {"symbol": sym, "interval": "4h", "limit": "220"})
        closes = [float(r[4]) for r in rows]
        highs = [float(r[2]) for r in rows]; lows = [float(r[3]) for r in rows]
        vols = [float(r[5]) for r in rows]
        if len(closes) < 210: return None
        cur, prev = [], []
        for n in (20, 60, 200):
            cur.append(sum(closes[-n:])/n); prev.append(sum(closes[-n-1:-1])/n)
        for n in (9, 20, 60, 122, 200):
            c, p = ema_pair(closes, n); cur.append(c); prev.append(p)
        price, pprice = closes[-1], closes[-2]
        spread = (max(cur)-min(cur))/price*100
        state = None
        if price > max(cur) and pprice <= max(prev): state = "向上穿越"
        elif price < min(cur) and pprice >= min(prev): state = "向下穿越"
        elif spread < 2.0: state = "粘合中"
        # BB 带宽分位（已收盘）：滚动和/平方和 O(n)，只算最近 120 个带宽
        cs = closes[:-1]
        start = max(19, len(cs)-120)
        s = sum(cs[start-19:start+1]); sq = sum(v*v for v in cs[start-19:start+1])
        widths = []
        for i in range(start, len(cs)):
            if i > start:
                old = cs[i-20]; s += cs[i]-old; sq += cs[i]*cs[i]-old*old
            m = s/20; var = max(0.0, sq/20-m*m)
            widths.append(4*math.sqrt(var)/m*100 if m else 0)
        bb_pct = bisect.bisect_left(sorted(widths), widths[-1])/len(widths)*100
        bb_exp = widths[-1] > widths[-2]
        # RVOL 4h 已收盘
        avgv = sum(vols[-22:-2])/20
        rvol = vols[-2]/avgv if avgv else None
        # Fib：近 43 天波段高低（排除最近 6 根找前高前低）
        hi = max(highs[:-6]); lo = min(lows[:-6]); rng = hi-lo
        fib = None
        if rng > 0 and hi > lo:
            pos = (price-lo)/rng*100  # 0=低点 100=高点
            # 回踩 61.8% 位 = pos≈38.2；50% 位 pos=50
            dist618 = abs(pos-38.2)
            fib = {"pos": round(pos,1), "d618": round(dist618,1),
                   "lvl618": lo+rng*0.382}
        # 成本位：30天 VWAP（180根4h）+ MA200 距离
        pv = vv = 0.0
        for h, l, c, v in zip(highs[-180:], lows[-180:], closes[-180:], vols[-180:]):
            pv += (h+l+c)/3*v; vv += v
        vwap = pv/vv if vv else None
        ma200 = cur[2]
        return {"sym": disp(sym), "raw": sym, "price": price,
                "spread": round(spread,2), "state": state,
                "bb_pct": round(bb_pct,1), "bb_exp": bb_exp,
                "rvol": round(rvol,2) if rvol else None,
                "fib_pos": fib["pos"] if fib else None,
                "fib_d618": fib["d618"] if fib else None,
                "fib618": fib["lvl618"] if fib else None,
                "vwap": vwap, "vwap_dist": round((price/vwap-1)*100,2) if vwap else None,
                "ma200_dist": round((price/ma200-1)*100,2)}
    except Exception:
        return None

def oi_change(sym):
    try:
        rows = bn_get("/futures/data/openInterestHist",
                      {"symbol": sym, "period": "1h", "limit": "25"})
        if len(rows) < 2: return None
        cur = float(rows[-1]["sumOpenInterestValue"])
        h1 = float(rows[-2]["sumOpenInterestValue"])
        h6 = float(rows[-7]["sumOpenInterestValue"]) if len(rows) >= 7 else h1
        h24 = float(rows[0]["sumOpenInterestValue"])
        return {"sym": disp(sym), "raw": sym, "oi": cur,
                "oi1h": round((cur/h1-1)*100,2) if h1 else None,
                "oi6h": round((cur/h6-1)*100,2) if h6 else None,
                "oi24h": round((cur/h24-1)*100,2) if h24 else None}
    except Exception:
        return None

def ls_ratio(sym):
    try:
        rows = bn_get("/futures/data/globalLongShortAccountRatio",
                      {"symbol": sym, "period": "1h", "limit": "2"})
        if not rows: return None
        return {"sym": disp(sym), "raw": sym,
                "long_pct": round(float(rows[-1]["longAccount"])*100,1)}
    except Exception:
        return None

def funding_stats(sym):
    try:
        rows = bn_get("/fapi/v1/fundingRate", {"symbol": sym, "limit": "270"})
        hist = [float(r["fundingRate"]) for r in rows]
        if len(hist) < 30: return None
        cur = hist[-1]
        pct = bisect.bisect_left(sorted(hist), cur)/len(hist)*100
        slope = (cur-hist[-4])*100 if len(hist) >= 4 else None
        return {"sym": disp(sym), "raw": sym, "funding": round(cur*100,4),
                "pct90": round(pct,1),
                "slope24": round(slope,4) if slope is not None else None}
    except Exception:
        return None

def gold():
    try:
        d = get_json("https://api.gold-api.com/price/XAU", timeout=10)
        return {"price": d.get("price"), "updated": d.get("updatedAt")}
    except Exception:
        return None

# ---- 信号推送（合并自 signal-pusher：两段式质量扫描，宁缺毋滥）----
# 一段候选：成交额前50，5m/15m 八线粘合后大实体突破全部8线，RVOL>=1.5，时效<=6h。
# 二段确认全满足才推TG：站稳8线簇外+发散+OI突破以来跟进>=3%
# （顺BTC下行空单OI有序下降>=-10%也可）+顺BTC大势（逆势需OI>=8%）+费率不拥挤。
# TG_TOKEN/TG_CHAT_ID 环境变量读，没设则整轮跳过扫描（省CPU）不报错；
# TG_DRY_RUN=1 时只打印不推。去重：同币+周期+方向 6h 一次。
SIG_CST = timezone(timedelta(hours=8))
SIG_RVOL_MIN = 1.5
SIG_OI_FOLLOW_MIN = 3.0
SIG_OI_EXPLOSIVE = 8.0
SIG_OI_SHORT_DECLINE_MAX = -10.0
SIG_FUNDING_CROWD = 0.0005
SIG_FUNDING_TRUE_NEG = -0.0001
SIG_SIGNAL_HOURS = 6
SIG_DEDUPE_HOURS = 6
SIG_FAST = ["ema9", "ema20", "ma20"]
SIG_SLOW = ["ema60", "ma60", "ema122", "ma200", "ema200"]
SIG_ALL = SIG_FAST + SIG_SLOW
SIG_BAR_MIN = {"5m": 5, "15m": 15}
SIG_CFG = {"limit": 300, "squeeze_window": 24, "squeeze_spread": 0.012,
           "squeeze_slope": 0.008, "body_mult": 1.5, "spread_body_mult": 2.0,
           "vol_mult": 0, "confirm_bars": 8, "confirm_sep": 0.003,
           "second_leg_window": 40, "cooldown_bars": 48}
SIG_UNIVERSE = []      # build() 每轮写入的成交额前50 [(raw, vol)]，扫描复用免重复请求
SIG_FUNDING = {}       # build() 写入的 {raw: 费率%}，候选查费率复用
SIG_SENT = {}          # 去重状态 {key: ts}，另落盘 best-effort

def sig_log(*a):
    print(f"[signal {datetime.now(SIG_CST):%H:%M:%S}]", *a, flush=True)

def sig_fmt_ts(ts_ms):
    return datetime.fromtimestamp(ts_ms/1000, SIG_CST).strftime("%m-%d %H:%M")

def sig_call(fn, *args, **kwargs):
    """串行调用 + 418/429 限流退避（bn_get 内已有全局限速）。"""
    delays = [5, 15, 30]
    for attempt in range(len(delays)+1):
        try:
            return fn(*args, **kwargs)
        except urllib.error.HTTPError as e:
            if e.code in (418, 429) and attempt < len(delays):
                sig_log(f"限流 HTTP {e.code}，等 {delays[attempt]}s 重试")
                time.sleep(delays[attempt]); continue
            raise
        except (urllib.error.URLError, TimeoutError):
            if attempt < len(delays):
                time.sleep(delays[attempt]); continue
            raise

def sig_fetch_klines(symbol, bar, limit=300, warmup=200):
    total = min(limit+warmup, 1500)
    rows = bn_get("/fapi/v1/klines",
                  {"symbol": symbol, "interval": bar, "limit": str(total)})
    ks = [{"ts": int(r[0]), "o": float(r[1]), "h": float(r[2]),
           "l": float(r[3]), "c": float(r[4]), "vol": float(r[5])}
          for r in rows]
    ks.sort(key=lambda x: x["ts"])
    return ks

def sig_oi_history(symbol, period="5m", limit=100):
    rows = bn_get("/futures/data/openInterestHist",
                  {"symbol": symbol, "period": period, "limit": str(limit)})
    out = [{"ts": int(r["timestamp"]), "oi": float(r["sumOpenInterestValue"])}
           for r in rows]
    out.sort(key=lambda x: x["ts"])
    return out

def sig_funding_pct90(symbol):
    rows = bn_get("/fapi/v1/fundingRate", {"symbol": symbol, "limit": "270"})
    hist = [float(r["fundingRate"]) for r in rows
            if r.get("fundingRate") is not None]
    if len(hist) < 30: return None
    w = sorted(hist)
    return bisect.bisect_left(w, hist[-1])/len(w)*100

def sig_sma(vals, n):
    out, s = [None] * len(vals), 0.0
    for i, v in enumerate(vals):
        s += v
        if i >= n:
            s -= vals[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def sig_ema(vals, n):
    out = [None] * len(vals)
    k = 2 / (n + 1)
    e = sum(vals[:n]) / n if len(vals) >= n else None
    for i, v in enumerate(vals):
        if e is None:
            e = v
        elif i > 0:
            e = v * k + e * (1 - k)
        if i >= n - 1:
            out[i] = e
    return out


def sig_compute_lines(closes):
    return {
        "ma20": sig_sma(closes, 20), "ma60": sig_sma(closes, 60),
        "ma200": sig_sma(closes, 200), "ema9": sig_ema(closes, 9),
        "ema20": sig_ema(closes, 20), "ema60": sig_ema(closes, 60),
        "ema122": sig_ema(closes, 122), "ema200": sig_ema(closes, 200),
    }


def sig_spread_at(lines, i, close):
    vals = [lines[k][i] for k in SIG_ALL]
    if any(v is None for v in vals) or not close:
        return None
    return (max(vals) - min(vals)) / close


def sig_tf_factor(bar):
    return (SIG_BAR_MIN.get(bar, 15) / 15) ** 0.5


def sig_detect(klines, bar):
    """粘合 -> 大实体突破全部 8 线 -> 发散确认；含二次起爆。"""
    cfg = SIG_CFG
    n = len(klines)
    closes = [k["c"] for k in klines]
    opens = [k["o"] for k in klines]
    lows = [k["l"] for k in klines]
    highs = [k["h"] for k in klines]
    vols = [k["vol"] for k in klines]
    bodies = [abs(closes[i] - opens[i]) for i in range(n)]
    lines = sig_compute_lines(closes)
    W = cfg["squeeze_window"]
    tff = sig_tf_factor(bar)
    sq_spread = cfg["squeeze_spread"] * tff
    csep = cfg["confirm_sep"] * tff
    events = []
    last_ign = {"多": -10 ** 9, "空": -10 ** 9}

    def squeezed(i):
        for j in range(i - W + 1, i + 1):
            sp = sig_spread_at(lines, j, closes[j])
            if sp is None or sp >= sq_spread:
                return False
        m60 = [lines["ma60"][j] for j in range(i - W + 1, i + 1)]
        if any(v is None for v in m60):
            return False
        return (max(m60) - min(m60)) / closes[i] < cfg["squeeze_slope"]

    def big_candle(i, bullish, mx, mn):
        b = bodies[i]
        seg = bodies[max(0, i - 24):i]
        avg_b = sum(seg) / max(1, len(seg))
        if b < cfg["body_mult"] * (avg_b or b):
            return False
        if b < cfg["spread_body_mult"] * (mx - mn):
            return False
        rng = highs[i] - lows[i] or 1e-12
        if bullish and (closes[i] - lows[i]) / rng < 0.66:
            return False
        if not bullish and (highs[i] - closes[i]) / rng < 0.66:
            return False
        return True

    def expanded(i, bullish):
        for j in range(i + 1, min(n, i + 1 + cfg["confirm_bars"])):
            f = [lines[k][j] for k in SIG_FAST]
            s = [lines[k][j] for k in SIG_SLOW]
            if any(v is None for v in f + s):
                continue
            px = closes[j] or 1
            if bullish and min(f) > max(s) and (min(f) - max(s)) / px >= csep:
                return True, j
            if not bullish and max(f) < min(s) and (min(s) - max(f)) / px >= csep:
                return True, j
        return False, None

    i = max(200, W) + 1
    while i < n - 1:
        mv = {k: lines[k][i] for k in SIG_ALL}
        pmv = {k: lines[k][i - 1] for k in SIG_ALL}
        if any(v is None for v in mv.values()) or \
                any(v is None for v in pmv.values()):
            i += 1
            continue
        mx, mn = max(mv.values()), min(mv.values())
        pmx, pmn = max(pmv.values()), min(pmv.values())
        direction = None
        if closes[i - 1] <= pmx and closes[i] > mx:
            direction = "多"
        elif closes[i - 1] >= pmn and closes[i] < mn:
            direction = "空"
        if direction and squeezed(i - 1) and \
                big_candle(i, direction == "多", mx, mn) and \
                i - last_ign[direction] >= cfg["cooldown_bars"]:
            bullish = direction == "多"
            ok, cj = expanded(i, bullish)
            events.append({"ts": klines[i]["ts"], "dir": direction,
                           "kind": "起爆", "price": closes[i],
                           "confirmed": ok, "idx": i})
            last_ign[direction] = i
            if ok:
                sec = sig_find_second_leg(i, cj, bullish, klines, lines)
                if sec:
                    events.append(sec)
                    i = sec["idx"] + 1
                    continue
        i += 1
    return events


def sig_find_second_leg(i0, cj, bullish, klines, lines):
    n = len(klines)
    closes = [k["c"] for k in klines]
    opens = [k["o"] for k in klines]
    lows = [k["l"] for k in klines]
    highs = [k["h"] for k in klines]
    bodies = [abs(closes[i] - opens[i]) for i in range(n)]
    end = min(n - 1, i0 + SIG_CFG["second_leg_window"])
    for j in range(max(cj, i0 + 2), end):
        f = [lines[k][j] for k in SIG_FAST]
        s = [lines[k][j] for k in SIG_SLOW]
        if any(v is None for v in f + s):
            continue
        ordered = (min(f) > max(s)) if bullish else (max(f) < min(s))
        if not ordered:
            continue
        short_ma = max(lines["ema9"][j], lines["ema20"][j]) if bullish \
            else min(lines["ema9"][j], lines["ema20"][j])
        touched = (lows[j] <= short_ma) if bullish else (highs[j] >= short_ma)
        intact = (lows[j] > lines["ma60"][j]) if bullish \
            else (highs[j] < lines["ma60"][j])
        if not (touched and intact):
            continue
        for k in range(j, min(n - 1, j + 6)):
            if (closes[k] > opens[k]) != bullish:
                continue
            seg = bodies[max(0, k - 24):k]
            avg_b = sum(seg) / max(1, len(seg))
            if bodies[k] < SIG_CFG["body_mult"] * (avg_b or bodies[k]):
                continue
            back = closes[k] > lines["ema9"][k] if bullish \
                else closes[k] < lines["ema9"][k]
            new_ext = (highs[k] > max(highs[i0:k])) if bullish \
                else (lows[k] < min(lows[i0:k]))
            if back and new_ext:
                return {"ts": klines[k]["ts"], "dir": "多" if bullish else "空",
                        "kind": "二次起爆", "price": closes[k],
                        "confirmed": True, "idx": k}
    return None

def sig_rvol_at(klines, idx, n=20):
    if idx < n:
        return None
    avg = sum(k["vol"] for k in klines[idx - n:idx]) / n
    return klines[idx]["vol"] / avg if avg else None


def sig_cluster(lines, idx):
    vals = [lines[k][idx] for k in SIG_ALL]
    if any(v is None for v in vals):
        return None
    return min(vals), max(vals)


def sig_standing(klines, lines, ev_idx, direction):
    latest = len(klines) - 2
    if latest <= ev_idx:
        return False, latest, None
    bullish = direction == "多"
    for j in range(ev_idx + 1, latest + 1):
        cl = sig_cluster(lines, j)
        if cl is None:
            continue
        lo, hi = cl
        if bullish and klines[j]["c"] < lo:
            return False, latest, lo
        if not bullish and klines[j]["c"] > hi:
            return False, latest, hi
    cl = sig_cluster(lines, latest)
    if cl is None:
        return False, latest, None
    lo, hi = cl
    close = klines[latest]["c"]
    if bullish:
        return close > hi, latest, lo
    return close < lo, latest, hi


def sig_diverged_now(lines, idx, direction, bar):
    f = [lines[k][idx] for k in SIG_FAST]
    s = [lines[k][idx] for k in SIG_SLOW]
    if any(v is None for v in f + s):
        return False
    csep = SIG_CFG["confirm_sep"] * sig_tf_factor(bar)
    if direction == "多":
        return min(f) > max(s) and (min(f) - max(s)) / max(s) >= csep
    return max(f) < min(s) and (min(s) - max(f)) / min(s) >= csep


def sig_btc_trend():
    """BTC 15m 大势：收盘 vs MA60 + MA60 斜率。返回 '多'/'空'/'震荡'。"""
    ks = sig_call(sig_fetch_klines, "BTCUSDT", "15m", 120, warmup=200)
    closes = [k["c"] for k in ks]
    lines = sig_compute_lines(closes)
    i = len(ks) - 2
    ma60, ma60_prev = lines["ma60"][i], lines["ma60"][i - 4]
    if ma60 is None or ma60_prev is None:
        return "震荡"
    if closes[i] > ma60 and ma60 > ma60_prev:
        return "多"
    if closes[i] < ma60 and ma60 < ma60_prev:
        return "空"
    return "震荡"


def sig_oi_follow(symbol, ev_ts):
    """(突破以来 OI%, 当前 OI 1h%)，失败返回 (None, None)。"""
    rows = sig_call(sig_oi_history, symbol, "5m", 100)
    if len(rows) < 13:
        return None, None
    oi_1h = (rows[-1]["oi"] / rows[-13]["oi"] - 1) * 100 \
        if rows[-13]["oi"] else None
    near = [r for r in rows if r["ts"] >= ev_ts]
    oi_since = None
    if near and near[0]["oi"]:
        oi_since = (rows[-1]["oi"] / near[0]["oi"] - 1) * 100
    return oi_since, oi_1h


def sig_funding_crowded(symbol, direction, rate):
    if direction == "多" and rate >= SIG_FUNDING_CROWD:
        return True
    if direction == "空" and rate <= -SIG_FUNDING_CROWD:
        return True
    try:
        pct = sig_call(sig_funding_pct90, symbol)
    except Exception:
        pct = None
    if pct is None:
        return False
    if direction == "多" and pct >= 90 and rate > 0:
        return True
    if direction == "空" and pct <= 10 and rate < SIG_FUNDING_TRUE_NEG:
        return True
    return False

def sig_send_tg(token, chat_id, text):
    data = json.dumps({"chat_id": chat_id, "text": text}).encode()
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r).get("ok", False)


def sig_format_signal(p):
    oi_1h = "n/a" if p["oi_1h"] is None else f"{p['oi_1h']:+.2f}%"
    return (
        f"八线共振 {disp(p['symbol'])} {p['bar']} {p['dir']}头{p['kind']}\n"
        f"信号 {sig_fmt_ts(p['ts'])} 突破价 {p['break_price']:.6g} "
        f"现价 {p['price']:.6g}\n"
        f"量比 {p['rvol']:.2f}x | OI突破以来 {p['oi_since']:+.2f}% "
        f"(1h {oi_1h}) | 费率 {p['funding']:+.3%}\n"
        f"BTC大势 {p['trend']}{'（逆势，OI爆发级）' if p['counter'] else ''}\n"
        f"失效位 {p['inval']:.6g}（{p['bar']}收盘越过失效）"
    )

def sig_universe(topn):
    """优先复用 build() 本轮的成交额前50；没有（独立干跑）才自己拉。"""
    if SIG_UNIVERSE:
        return [s for s, _ in SIG_UNIVERSE[:topn]]
    if PERPS["set"] is None:
        info = sig_call(bn_get, "/fapi/v1/exchangeInfo")
        PERPS["set"] = {s["symbol"] for s in info["symbols"]
                        if s.get("contractType") == "PERPETUAL"
                        and s.get("status") == "TRADING"
                        and s.get("marginAsset") == "USDT"}
        PERPS["ts"] = time.time()
    out = []
    for t in sig_call(bn_get, "/fapi/v1/ticker/24hr"):
        s = t.get("symbol", "")
        if s not in PERPS["set"] or s[:-4] in EXCLUDE: continue
        try: vol = float(t["quoteVolume"])
        except (KeyError, ValueError, TypeError): continue
        if vol >= 10_000_000: out.append((s, vol))
    out.sort(key=lambda x: x[1], reverse=True)
    return [s for s, _ in out[:topn]]

def sig_scan(topn=50, hours=SIG_SIGNAL_HOURS):
    trend = sig_btc_trend()
    universe = sig_universe(topn)
    sig_log(f"母集前{len(universe)} | 5m/15m | 时效<={hours}h | BTC大势:{trend}")
    funnel = {"events": 0, "rvol": 0, "standing": 0, "oi": 0, "passed": 0}
    passed, oi_cache, funding_cache = [], {}, {}
    for bar in ("5m", "15m"):
        for symbol in universe:            # 串行，不加并发
            try:
                klines = sig_call(sig_fetch_klines, symbol, bar,
                                  SIG_CFG["limit"], warmup=200)
            except Exception as e:
                sig_log(f"跳过 {disp(symbol)} {bar}: {e}"); continue
            if len(klines) < 260: continue
            closes = [k["c"] for k in klines]
            lines = sig_compute_lines(closes)
            cutoff = klines[-1]["ts"] - hours*3600_000
            for e in sig_detect(klines, bar):
                if e["ts"] < cutoff: continue
                funnel["events"] += 1
                idx = e["idx"]
                rv = sig_rvol_at(klines, idx)
                if rv is None or rv < SIG_RVOL_MIN: continue
                funnel["rvol"] += 1
                ok, latest, inval = sig_standing(klines, lines, idx, e["dir"])
                if not ok: continue
                if not (e["confirmed"] or
                        sig_diverged_now(lines, latest, e["dir"], bar)):
                    continue
                funnel["standing"] += 1
                if symbol not in oi_cache:
                    try: oi_cache[symbol] = sig_oi_follow(symbol, e["ts"])
                    except Exception as ex:
                        oi_cache[symbol] = (None, None)
                        sig_log(f"OI失败 {disp(symbol)}: {ex}")
                oi_since, oi_1h = oi_cache[symbol]
                if oi_since is None: continue
                counter = trend not in ("震荡", e["dir"])
                if counter:
                    if oi_since < SIG_OI_EXPLOSIVE: continue
                elif e["dir"] == "空" and trend == "空":
                    if oi_since < SIG_OI_SHORT_DECLINE_MAX: continue
                elif oi_since < SIG_OI_FOLLOW_MIN: continue
                funnel["oi"] += 1
                if symbol not in funding_cache:
                    pct = SIG_FUNDING.get(symbol)   # 复用 build 本轮费率(%)
                    if pct is not None:
                        funding_cache[symbol] = pct/100
                    else:
                        try:
                            d = sig_call(bn_get, "/fapi/v1/premiumIndex",
                                         {"symbol": symbol})
                            funding_cache[symbol] = float(d["lastFundingRate"])
                        except Exception:
                            funding_cache[symbol] = None
                rate = funding_cache[symbol]
                if rate is None or sig_funding_crowded(symbol, e["dir"], rate):
                    continue
                funnel["passed"] += 1
                passed.append({
                    "symbol": symbol, "bar": bar, "dir": e["dir"],
                    "kind": e["kind"], "ts": e["ts"],
                    "break_price": e["price"], "price": klines[latest]["c"],
                    "rvol": rv, "oi_since": oi_since, "oi_1h": oi_1h,
                    "funding": rate, "inval": inval, "trend": trend,
                    "counter": counter})
    sig_log(f"漏斗 起爆{funnel['events']} -> 量比{funnel['rvol']} -> "
            f"站稳发散{funnel['standing']} -> OI跟进{funnel['oi']} -> "
            f"费率合格{funnel['passed']}")
    passed.sort(key=lambda x: x["ts"], reverse=True)
    return passed

def _sig_state_path():
    return os.environ.get("SIGNAL_STATE_FILE", "signal_state.json")

def _sig_load_state():
    try:
        with open(_sig_state_path(), encoding="utf-8") as f:
            for k, v in json.load(f).items():
                SIG_SENT.setdefault(k, v)
    except Exception:
        pass                                # 落盘不可用就只用内存去重

def _sig_save_state():
    try:
        tmp = _sig_state_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(SIG_SENT, f)
        os.replace(tmp, _sig_state_path())
    except Exception:
        pass

def signal_scan_and_push(topn=None, dry_run=False):
    """雷达每轮刷新后顺带扫一次；没设 TG 环境变量直接跳过不报错。"""
    token = os.environ.get("TG_TOKEN", "")
    chat_id = os.environ.get("TG_CHAT_ID", "")
    dry_run = dry_run or os.environ.get("TG_DRY_RUN") == "1"
    if not dry_run and (not token or not chat_id):
        sig_log("未设 TG_TOKEN/TG_CHAT_ID，跳过信号扫描")
        return 0
    if topn is None:
        topn = int(os.environ.get("SIGNAL_TOP_N", "50"))
    passed = sig_scan(topn=topn)
    if not passed:
        sig_log("无合格信号，不推。"); return 0
    _sig_load_state()
    now = time.time()
    for k in [k for k, v in SIG_SENT.items()
              if now-v >= SIG_DEDUPE_HOURS*3600]:
        del SIG_SENT[k]
    sent = 0
    for p in passed:
        key = f"{p['symbol']}|{p['bar']}|{p['dir']}"
        msg = sig_format_signal(p)
        if key in SIG_SENT:
            sig_log(f"去重跳过 {key}"); continue
        if dry_run:
            sig_log(f"[dry-run] 会推:\n{msg}"); continue
        try:
            if sig_send_tg(token, chat_id, msg):
                SIG_SENT[key] = now; sent += 1; sig_log(f"已推 {key}")
            else:
                sig_log(f"TG 返回非 ok {key}")
        except Exception as e:
            sig_log(f"TG 推送失败 {key}: {e}")
    if not dry_run and sent:
        _sig_save_state()
    return sent

def build():
    if PERPS["set"] is None or time.time()-PERPS["ts"] > 86400:
        info = bn_get("/fapi/v1/exchangeInfo")
        PERPS["set"] = {s["symbol"] for s in info["symbols"]
                 if s.get("contractType")=="PERPETUAL" and s.get("status")=="TRADING"
                 and s.get("marginAsset")=="USDT"}
        PERPS["ts"] = time.time()
    perps = PERPS["set"]
    ticks = []
    for t in bn_get("/fapi/v1/ticker/24hr"):
        s = t.get("symbol","")
        if s not in perps or s[:-4] in EXCLUDE: continue
        try:
            vol = float(t["quoteVolume"])
            if vol < 2_000_000: continue
            ticks.append({"sym": disp(s), "raw": s, "price": float(t["lastPrice"]),
                          "chg": float(t["priceChangePercent"]), "vol": vol})
        except (KeyError, ValueError): continue
    funding = {}
    try:
        for p in bn_get("/fapi/v1/premiumIndex"):
            funding[p["symbol"]] = float(p["lastFundingRate"])*100
    except Exception: pass
    for t in ticks: t["funding"] = round(funding.get(t["raw"], 0), 4)
    SIG_UNIVERSE[:] = [(t["raw"], t["vol"]) for t in
                       sorted(ticks, key=lambda x: x["vol"], reverse=True)
                       if t["vol"] >= 10_000_000][:50]
    SIG_FUNDING.clear(); SIG_FUNDING.update(funding)
    by_raw = {t["raw"]: t for t in ticks}
    gainers = sorted(ticks, key=lambda x: x["chg"], reverse=True)[:30]
    losers = sorted(ticks, key=lambda x: x["chg"])[:15]
    fund_hi = sorted(ticks, key=lambda x: x["funding"], reverse=True)[:15]
    fund_lo = sorted(ticks, key=lambda x: x["funding"])[:15]
    pool_raw = []
    for src in (sorted(ticks, key=lambda x: x["vol"], reverse=True)[:50],
                gainers[:20], losers[:10]):
        for t in src:
            if t["raw"] not in pool_raw: pool_raw.append(t["raw"])
    pool_raw = pool_raw[:70]
    # 低并发 + 全局限速：总请求 ~70+50+40+24 ≈ 184/轮，摊到 ~45s+
    with ThreadPoolExecutor(3) as ex:
        ana = [r for r in ex.map(analyze, pool_raw) if r]
        ois = [r for r in ex.map(oi_change, pool_raw[:50]) if r]
        lss = [r for r in ex.map(ls_ratio, pool_raw[:40]) if r]
        fpool = list(dict.fromkeys([t["raw"] for t in fund_hi+fund_lo+gainers[:10]]))[:24]
        fss = [r for r in ex.map(funding_stats, fpool) if r]
    oi_map = {o["raw"]: o for o in ois}
    ls_map = {o["raw"]: o for o in lss}
    for a in ana:
        t = by_raw.get(a["raw"], {})
        a["chg"] = t.get("chg"); a["vol"] = t.get("vol")
        a["funding"] = t.get("funding")
        o = oi_map.get(a["raw"], {})
        a["oi24h"] = o.get("oi24h"); a["oi"] = o.get("oi")
        a["long_pct"] = ls_map.get(a["raw"], {}).get("long_pct")
        # 共振打分
        sc = 0; tags = []
        if (a["chg"] or 0) > 3: sc += 1; tags.append("涨幅")
        if (a["oi24h"] or 0) > 5: sc += 1; tags.append("OI增")
        if (a["rvol"] or 0) >= 2: sc += 1; tags.append("爆量")
        if a["state"] == "向上穿越": sc += 1; tags.append("穿越")
        if a["bb_pct"] <= 25 and a["bb_exp"]: sc += 1; tags.append("压缩扩张")
        if a["long_pct"] is not None and a["long_pct"] <= 45: sc += 1; tags.append("空头拥挤")
        if (a["funding"] or 0) < 0: sc += 1; tags.append("负费率")
        a["score"] = sc; a["tags"] = "/".join(tags)
    for o in ois:
        t = by_raw.get(o["raw"], {}); o["chg"] = t.get("chg")
    for o in lss:
        t = by_raw.get(o["raw"], {}); o["chg"] = t.get("chg")
    for o in fss:
        t = by_raw.get(o["raw"], {}); o["chg"] = t.get("chg")
    resonance = sorted([a for a in ana if a["score"] >= 3],
                       key=lambda x: (x["score"], x["chg"] or 0), reverse=True)[:25]
    ignition = sorted([a for a in ana if a["state"]],
                      key=lambda x: x["spread"])[:30]
    squeeze = sorted([a for a in ana if a["bb_pct"] <= 25 or a["spread"] < 2],
                     key=lambda x: x["bb_pct"])[:25]
    rvol_board = sorted([a for a in ana if (a["rvol"] or 0) >= 1.5],
                        key=lambda x: x["rvol"], reverse=True)[:25]
    fib_board = sorted([a for a in ana if a["fib_d618"] is not None
                        and a["fib_d618"] <= 8 and (a["chg"] or 0) > -15],
                       key=lambda x: x["fib_d618"])[:25]
    cost_board = sorted([a for a in ana if a["vwap_dist"] is not None
                         and abs(a["vwap_dist"]) <= 3],
                        key=lambda x: abs(x["vwap_dist"]))[:25]
    stealth = sorted([o for o in ois if (o["oi24h"] or 0) >= 10
                      and abs(o["chg"] or 0) <= 3 and (o["oi"] or 0) >= 3e6],
                     key=lambda x: x["oi24h"], reverse=True)[:20]
    ls_extreme = sorted([o for o in lss if o["long_pct"] >= 68 or o["long_pct"] <= 32],
                        key=lambda x: abs(x["long_pct"]-50), reverse=True)[:25]
    fund_pct = sorted(fss, key=lambda x: x["pct90"], reverse=True)[:25]
    ois_sorted = sorted(ois, key=lambda x: abs(x["oi24h"] or 0), reverse=True)[:30]
    def clean(rows):
        for r in rows: r.pop("raw", None)
        return rows
    return {"ts": int(time.time()), "count": len(ticks), "gold": gold(),
            "gainers": clean(gainers), "losers": clean(losers),
            "fund_hi": clean(fund_hi), "fund_lo": clean(fund_lo),
            "resonance": clean(resonance), "ignition": clean(ignition),
            "squeeze": clean(squeeze), "rvol": clean(rvol_board),
            "fib": clean(fib_board), "cost": clean(cost_board),
            "oi": clean(ois_sorted), "stealth": clean(stealth),
            "ls": clean(ls_extreme), "fund_pct": clean(fund_pct),
            "all": clean(sorted(ticks, key=lambda x: x["vol"], reverse=True)[:100])}

def refresh():
    if not BUILD_LOCK.acquire(blocking=False):
        return                      # 已有 build 在跑，直接跳过，绝不并发重算
    try:
        d = build()
        body = json.dumps(d).encode()   # 预序列化，请求时零计算
        with LOCK: CACHE.update(ts=time.time(), data=d, body=body, err=None)
        try: signal_scan_and_push()     # 顺带扫推，串行低CPU，失败不影响页面
        except Exception as e: sig_log(f"信号扫描失败: {e}")
    except Exception as e:
        with LOCK: CACHE["err"] = str(e)
    finally:
        BUILD_LOCK.release()

def refresher():
    while True:
        refresh()
        time.sleep(900)             # build 完再等 15 分钟，刷新间隔恒 ≥15min

PAGE = """<!doctype html><html lang=zh><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>币安雷达</title><style>
*{box-sizing:border-box}html{scroll-behavior:smooth}
body{background:#0b0e11;color:#eaecef;font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;margin:0;font-size:13px}
a{color:inherit;text-decoration:none}
.top{position:sticky;top:0;z-index:20;background:rgba(11,14,17,.96);border-bottom:1px solid #2b3139;backdrop-filter:blur(6px)}
.top-in{max-width:1440px;margin:0 auto;padding:10px 16px;display:flex;align-items:center;gap:14px;flex-wrap:wrap}
.brand{font-size:20px;font-weight:800;letter-spacing:.5px}.brand b{color:#f0b90b}.brand span{color:#fff}
.brand small{display:block;font-size:11px;font-weight:400;color:#848e9c;letter-spacing:0}
.meta{margin-left:auto;color:#848e9c;font-size:12px;text-align:right;line-height:1.6}
.meta b{color:#eaecef;font-weight:600}
button{background:#f0b90b;color:#1e2329;border:0;padding:7px 16px;border-radius:6px;font-weight:700;cursor:pointer;font-size:13px}
button:hover{background:#f8d33a}
main{max-width:1440px;margin:0 auto;padding:14px 16px 40px}
.kpis{display:grid;grid-template-columns:repeat(5,1fr);gap:10px;margin:4px 0 12px}
.kpi{background:#161a1e;border:1px solid #2b3139;border-radius:8px;padding:10px 12px;min-width:0}
.kpi .k{color:#848e9c;font-size:11px;margin-bottom:4px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.kpi .v{font-size:19px;font-weight:700;font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.kpi .s{color:#848e9c;font-size:11px;margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.summary{background:#161a1e;border:1px solid #2b3139;border-left:3px solid #3b82f6;border-radius:6px;padding:10px 14px;line-height:1.7;color:#c7ccd4;margin-bottom:12px}
.summary b{color:#fff}
.tools{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:6px}
#q{background:#161a1e;border:1px solid #2b3139;color:#eaecef;border-radius:6px;padding:7px 12px;font-size:13px;width:220px;max-width:100%;outline:none}
#q:focus{border-color:#f0b90b}
nav{display:flex;gap:6px;flex-wrap:wrap}
nav a{background:#1e2329;border:1px solid #2b3139;color:#c7ccd4;border-radius:999px;padding:4px 11px;font-size:12px;line-height:1.5}
nav a:hover{border-color:#f0b90b;color:#f0b90b}
nav a i{font-style:normal;color:#f0b90b;margin-left:4px;font-variant-numeric:tabular-nums}
section{background:#12161c;border:1px solid #232a31;border-radius:8px;margin:12px 0;overflow:hidden;scroll-margin-top:76px}
.sec-h{padding:10px 14px 8px;border-bottom:1px solid #232a31}
.sec-h h2{font-size:15px;margin:0;color:#fff}.sec-h h2 i{font-style:normal;color:#f0b90b;font-size:12px;margin-left:6px}
.sec-h p{margin:3px 0 0;color:#848e9c;font-size:12px;line-height:1.5}
.wrap{overflow-x:auto;-webkit-overflow-scrolling:touch}
table{width:100%;border-collapse:collapse;font-size:12.5px;font-variant-numeric:tabular-nums}
th,td{padding:5px 10px;text-align:right;border-bottom:1px solid #1c222a;white-space:nowrap}
tbody tr:hover{background:#171d24}
th{cursor:pointer;color:#848e9c;font-weight:500;background:#141a20;user-select:none}
th:hover{color:#f0b90b}
td:first-child,th:first-child{text-align:left;position:sticky;left:0;background:#12161c;font-weight:600;color:#fff;z-index:1}
th:first-child{background:#141a20;z-index:2}
tbody tr:hover td:first-child{background:#171d24}
.up{color:#0ecb81}.dn{color:#f6465d}.yl{color:#f0b90b}
.empty{padding:18px 14px;color:#5e6673;font-size:12.5px;text-align:center}
.foot{color:#5e6673;font-size:11.5px;line-height:1.7;margin-top:16px}
@media(max-width:900px){.kpis{grid-template-columns:repeat(2,1fr)}.kpi:last-child{grid-column:span 2}
 .meta{margin-left:0;text-align:left}.brand{font-size:18px}main{padding:10px 8px 32px}.top-in{padding:8px 10px}}
</style></head><body>
<header class=top><div class=top-in>
 <div class=brand><b>币安</b><span>雷达</span><small>USDT 永续 · 八线 / OI / 费率</small></div>
 <div class=meta id=meta>加载中…</div>
 <button onclick="load()">刷新</button>
</div></header>
<main>
 <div class=kpis id=kpis></div>
 <div class=summary id=summary>正在读取缓存数据…</div>
 <div class=tools><input id=q type=search placeholder="搜索币种，如 BTC / PEPE" oninput="filterRows()">
 <nav id=nav></nav></div>
 <div id=app></div>
 <div class=foot>口径：币安 USDT 永续公开行情，成交额 ≥ $2M 入池；八线 = MA(20,60,200)+EMA(9,20,60,122,200)，4h 计算。数据每 15 分钟后台刷新，页面只读缓存。点表头排序，搜索框过滤当前页所有表格。本页只做筛选提示，不含止盈参考位，不构成交易建议。</div>
</main>
<script>
const fmt=(v,d=2)=>v==null||isNaN(v)?'—':Number(v).toLocaleString(undefined,{maximumFractionDigits:d});
const cls=v=>v>0?'up':v<0?'dn':'';
const pct=v=>v==null?'—':(v>0?'+':'')+fmt(v,2)+'%';
function table(rows,cols){
 if(!rows||!rows.length)return '<div class=empty>本轮暂无符合条件的币种</div>';
 let h='<div class=wrap><table><thead><tr>'+
  cols.map((c,i)=>`<th onclick="sortT(this,${i})">${c[0]} ⇅</th>`).join('')+'</tr></thead><tbody>';
 for(const r of rows)h+='<tr data-sym="'+(r.sym||'')+'">'+cols.map(c=>{let v=r[c[1]];
   return `<td class="${c[2]?cls(v):''}">${c[3]?c[3](v,r):fmt(v,c[4]??2)}</td>`}).join('')+'</tr>';
 return h+'</tbody></table></div>'}
function sortT(th,i){const tb=th.closest('table').tBodies[0];
 const rows=[...tb.rows];const dir=th.dataset.d=th.dataset.d=='1'?-1:1;
 rows.sort((a,b)=>{let x=parseFloat(a.cells[i].innerText.replace(/[^0-9.\\-]/g,'')),
  y=parseFloat(b.cells[i].innerText.replace(/[^0-9.\\-]/g,''));
  if(isNaN(x)&&isNaN(y))return a.cells[i].innerText.localeCompare(b.cells[i].innerText)*dir;
  if(isNaN(x))return 1;if(isNaN(y))return -1;return (x-y)*dir});
 rows.forEach(r=>tb.appendChild(r))}
function filterRows(){const q=document.getElementById('q').value.trim().toUpperCase();
 document.querySelectorAll('#app tbody tr').forEach(tr=>{
  tr.style.display=!q||(tr.dataset.sym||'').toUpperCase().includes(q)?'':'none'})}
const S=['币','sym',0,v=>v],P=['价格','price',0,null,6],CH=['24h%','chg',1,v=>pct(v)],
 V=['成交额$M','vol',0,v=>fmt(v/1e6,1)],F=['费率%','funding',1,null,4];
const C=[S,P,CH,V,F];
async function load(){
 let d;try{d=await(await fetch('/api/data')).json()}catch(e){
  document.getElementById('summary').textContent='数据读取失败，稍后点刷新重试。';return}
 if(d.err&&!d.gainers){document.getElementById('meta').textContent='首次抓取中…';
  document.getElementById('summary').textContent='首次抓取公开行情约需 1 分钟，页面会自动重试。';
  setTimeout(load,15000);return}
 const all=d.all||[],up=all.filter(t=>t.chg>0).length;
 const btc=all.find(t=>t.sym=='BTC')||(d.gainers||[]).find(t=>t.sym=='BTC');
 const top=(d.resonance||[])[0];
 document.getElementById('meta').innerHTML=
  `更新 <b>${new Date(d.ts*1000).toLocaleString()}</b><br>覆盖 <b>${d.count}</b> 个永续 · 15 分钟刷新`;
 const kpi=(k,v,s,c)=>`<div class=kpi><div class=k>${k}</div><div class="v ${c||''}">${v}</div><div class=s>${s}</div></div>`;
 document.getElementById('kpis').innerHTML=
  kpi('覆盖永续',d.count,'成交额 ≥ $2M 入池')+
  kpi('成交额Top100 上涨',up+' / '+all.length,'24h 涨跌家数比',up>=all.length/2?'up':'dn')+
  kpi('共振强档',(d.resonance||[]).length+' 个',top?('居首 '+top.sym+' · '+top.score+' 分'):'暂无多信号叠加','yl')+
  kpi('挤压候选',(d.squeeze||[]).length+' 个','BB 压缩 / 八线粘合')+
  kpi('伦敦金 XAU',d.gold?'$'+fmt(d.gold.price,1):'—',btc?('BTC $'+fmt(btc.price,0)+' · '+pct(btc.chg)):'BTC —');
 document.getElementById('summary').innerHTML=
  `<b>市场摘要</b>　Top100 中 <b>${up}</b> 个上涨`+
  (btc?`，BTC 24h <b class="${cls(btc.chg)}">${pct(btc.chg)}</b>`:'')+
  `；共振强档 <b>${(d.resonance||[]).length}</b> 个`+
  (top?`（居首 ${top.sym}，${top.tags||''}）`:'')+
  `，偷偷加仓 <b>${(d.stealth||[]).length}</b> 个，八线起爆候选 <b>${(d.ignition||[]).length}</b> 个。`+
  `先看共振与偷偷加仓，再用挤压/RVOL 等方向确认，费率与多空比极端只作拥挤度参考。`;
 const B=[
  ['res','共振强档','多信号叠加打分 ≥3：涨幅 / OI增 / 爆量 / 八线穿越 / 压缩扩张 / 空头拥挤 / 负费率',d.resonance,[S,['分','score'],CH,['OI24h%','oi24h',1,v=>pct(v)],['RVOL','rvol'],F,['信号','tags',0,v=>v||'—']]],
  ['gain','涨幅榜','24h 涨幅前 30，追高前先看费率与 OI 是否跟进',d.gainers,C],
  ['lose','跌幅榜','24h 跌幅前 15',d.losers,C],
  ['ign','八线起爆候选（4h）','价格穿越全部 8 线或八线极差 <2% 粘合中，按极差升序',d.ignition,[S,P,['八线极差%','spread'],['状态','state',0,v=>v||'—'],CH]],
  ['sq','挤压候选','4h 布林带宽分位 ≤25% 或八线粘合，只提示波动将放大、不定方向',d.squeeze,[S,P,['BB分位%','bb_pct'],['扩张','bb_exp',0,v=>v?'是':'否'],['八线极差%','spread'],CH]],
  ['rv','RVOL 爆量（4h）','已收盘 4h 量 / 前 20 根均量 ≥1.5，低量基数币会虚高、打折看',d.rvol,[S,P,['RVOL','rvol'],CH,V]],
  ['fib','Fib 回踩','近波段回踩 61.8% 位附近（位置差 ≤8），且 24h 未大跌',d.fib,[S,P,['61.8%位','fib618',0,null,6],['波段位置%','fib_pos'],CH]],
  ['cost','成本位附近','现价距 30 天 VWAP ±3% 内，附距 MA200 距离',d.cost,[S,P,['VWAP','vwap',0,null,6],['距VWAP%','vwap_dist',1,v=>pct(v)],['距MA200%','ma200_dist',1,v=>pct(v)],CH]],
  ['oi','OI 异动','成交额池内 OI 24h 变化绝对值前 30',d.oi,[S,['OI$M','oi',0,v=>fmt(v/1e6,1)],['OI 1h%','oi1h',1,v=>pct(v)],['OI 6h%','oi6h',1,v=>pct(v)],['OI 24h%','oi24h',1,v=>pct(v)],CH]],
  ['st','偷偷加仓','OI 24h ≥+10% 而价格 ±3% 内、OI ≥$3M：资金先进、价格未动',d.stealth,[S,['OI$M','oi',0,v=>fmt(v/1e6,1)],['OI 24h%','oi24h',1,v=>pct(v)],CH]],
  ['ls','多空比极端','全网多头占比 ≥68% 或 ≤32%，拥挤一侧易被反向清算',d.ls,[S,['多头%','long_pct'],CH]],
  ['fp','费率 90 天分位','当前费率在近 90 天的位置，高分位 = 多头拥挤；费率钉在下限时分位会失真，结合费率绝对值看',d.fund_pct,[S,F,['分位%','pct90'],['24h斜率','slope24',1,null,4],CH]],
  ['fh','资金费率最高','当前费率前 15，多头付费最重',d.fund_hi,C],
  ['fl','资金费率最低','当前费率后 15，负费率为空头付费、潜在轧空燃料',d.fund_lo,C],
  ['all','成交额 Top100','按 24h 成交额排序的全池概览',d.all,C]];
 document.getElementById('nav').innerHTML=B.map(b=>
  `<a href="#${b[0]}">${b[1].split('（')[0]}<i>${(b[3]||[]).length}</i></a>`).join('');
 document.getElementById('app').innerHTML=B.map(b=>
  `<section id="${b[0]}"><div class=sec-h><h2>${b[1]}<i>${(b[3]||[]).length} 个</i></h2><p>${b[2]}</p></div>${table(b[3],b[4])}</section>`).join('');
 filterRows()}
load();setInterval(load,900000);
</script></body></html>"""

class H(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/api/data"):
            # 只读缓存，永不在请求路径上 build；过期数据也照常发，后台线程负责刷新
            body = CACHE["body"] or json.dumps(
                {"err": CACHE["err"] or "loading"}).encode()
            ct = "application/json"
        elif self.path == "/healthz":
            body, ct = b"ok", "text/plain"
        else:
            body, ct = PAGE.encode(), "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ct)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)
    def log_message(self, *a): pass

if __name__ == "__main__":
    if "--signal-once" in sys.argv:     # 干跑一轮信号扫描后退出，不起服务
        signal_scan_and_push(dry_run="--dry-run" in sys.argv)
        sys.exit(0)
    threading.Thread(target=refresher, daemon=True).start()
    port = int(os.environ.get("PORT", "8080"))
    print(f"market-radar on :{port}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), H).serve_forever()
