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

def _load_dotenv():
    """Botkeep 等平台把 Environment 变量经 .env 文件交付而非注入进程环境，
    启动时解析 app.py 同目录及上级目录的 .env 填入 os.environ。
    已存在的真实环境变量优先，不覆盖；解析失败静默跳过。"""
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.path.join(here, ".env"),
                 os.path.join(os.path.dirname(here), ".env")):
        try:
            with open(path, encoding="utf-8") as f:
                lines = f.readlines()
        except OSError:
            continue
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[7:].lstrip()
            key, _, val = line.partition("=")
            key, val = key.strip(), val.strip()
            if not key:
                continue
            if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                val = val[1:-1]
            os.environ.setdefault(key, val)

_load_dotenv()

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
# 一段形态候选立即推TG（2026-12-29用户：形态直接推，OI来了再继续推）：
# 全市场永续（2026-12-30扩：RED低量突破漏报），5m/15m 八线粘合后大实体
# 突破全部8线，RVOL>=1.5，时效<=6h，24h量<200万标【低量形态·未确认】，
# 标注未确认/OI待跟进，形态标准不降。
# 二段确认再推TG：站稳8线簇外+发散+OI突破以来跟进>=3%
# （顺BTC下行空单OI有序下降>=-10%也可）+顺BTC大势（逆势需OI>=8%）+费率不拥挤。
# 另加OI启动规则（2026-12-29用户要求，AGT式结构完好等OI启动）：
# 1h已收盘>全部8线 + OI 1h涨>=5% + 价格1h同步上涨 + 24h成交额>=$2M
# + 费率不拥挤，同币6h去重，标注OI启动/价格/OI%/结构位，不带止盈。
# TG_TOKEN/TG_CHAT_ID 环境变量读，没设则整轮跳过扫描（省CPU）不报错；
# TG_DRY_RUN=1 时只打印不推。去重：同币+周期+方向+阶段 6h 一次（候选/确认分开）。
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
           "squeeze_slope": 0.008, "body_mult": 1.5, "spread_body_mult": 1.5,
           "vol_mult": 0, "confirm_bars": 8, "confirm_sep": 0.003,
           "second_leg_window": 40, "cooldown_bars": 48}
SIG_OI_START_MIN = 5.0         # OI启动：OI 1h涨幅下限%
SIG_OI_MIN_VOL = 2_000_000     # OI启动：24h成交额下限$（与build母集一致）
SIG_OI_MAX_DIST = 6.0          # OI启动：距八线簇上沿上限%（已拉远=追高不推，起爆归两段式）
SIG_UNIVERSE = []      # build() 每轮写入的成交额前50 [(raw, vol)]，扫描复用免重复请求
SIG_FUNDING = {}       # build() 写入的 {raw: 费率%}，候选查费率复用
SIG_OI_POOL = []       # build() 候选池 [{raw,vol,oi1h,oi,funding_pct}]，OI启动预筛复用
SIG_SENT = {}          # 去重状态 {key: ts}，另落盘 best-effort
# ---- 2026-12-30 MAGMA复盘三改进（用户批准）----
# 1) 量突变入池：成交额前50外，24h量>=自身前6日均值4倍的币额外入形态母集
SIG_SURGE_VR_MIN = 4.0        # 量突变倍数下限（近24h/前6日均值）
SIG_SURGE_VOL_MIN = 3_000_000 # 近24h成交额绝对下限$（2027-01-01由800万降至300万，STAR/TAKE式漏报）
SIG_SURGE_BASE_MIN = 400_000  # 前6日均成交额下限$（基数太小不算突变）
SIG_SURGE_PRESELECT = 40      # 前50外按成交额预选上限（控制请求量）
SIG_SURGE_MAX = 20            # 额外入池上限
# 2) 逼空结构：费率极端+空头拥挤+OI涨+价涨，单独标记（区别于多头拥挤扣分）
SIG_SQUEEZE_FUNDING_MIN = 0.10  # 费率下限 %/8h（MAGMA峰值0.33%）
SIG_SQUEEZE_LONG_MAX = 40.0     # 全网多头占比上限%（空头拥挤）
SIG_SQUEEZE_OI6H_MIN = 10.0     # OI 6h涨幅下限%（或24h>=25%）
SIG_SQUEEZE_OI24H_MIN = 25.0
SIG_SQUEEZE_CHG_MIN = 15.0      # 价格24h涨幅下限%
SIG_SQUEEZE_VOL_MIN = 5_000_000 # 24h成交额下限$
SIG_SQUEEZE_PRESELECT = 15
SIG_SQUEEZE_NEG_FUNDING_MAX = -0.10  # 负费率镜像（RED -1.57%）：空头付费逼空
SIG_LOW_VOL = 2_000_000              # 形态候选低量标注线（24h成交额$）
SIG_CAND_FRESH_MIN = 30              # 候选只推30min内新形态（2026-12-31收紧，防爆炸式推送；确认仍6h）
SIG_CAND_MAX_PER_ROUND = 3           # 每轮候选最多3条（按综合分排序，量比只作门槛）
SIG_ROUND_MAX = 4                    # 每轮总上限（2027-01-01爆炸9条后加中央仲裁）
SIG_WATCH_PUSH_MAX = 1               # 粘合观察每轮最多1条且只在总量未满时推
SIG_EXEMPT_KINDS = {"上币催化", "逼空进行中", "黄金盯盘"}  # 时效强，豁免总量单独计
# ---- 2026-12-31 学习总结六改进（用户批准一起改）----
# 2) 粘合观察：15m八线粘合先报观察（按紧度/量比/成交额质量排序，时长不优先），站上八线+量比>=1.2推候选
#    （MYX式安静站上：实体小量小，现大实体标准会晚报至第二段）
SIG_WATCH_SPREAD = 0.010             # 粘合极差上限（15m，线簇宽/价）
SIG_WATCH_MIN_BARS = 24              # 粘合时长下限根数（15m=6h；训练：>8h不再加分，长粘合胜率更低）
SIG_WATCH_VOL_MIN = 2_000_000        # 观察名单24h成交额下限$（防低量刷屏）
SIG_WATCH_MAX = 3                    # 每轮观察最多3条
SIG_STAND_RVOL_MIN = 1.2             # 站上八线候选量比下限
SIG_STAND_MAX_DIST = 3.0             # 站上后距线簇上限%（拉远不追）
# 3) 背离共振：RSI/MACD/OBV顶底背离(4h+日线)+八线形态+OI/量比/费率打分>=5+形态同向
# 5) OBV背离+OI背离补进背离层；6) 多周期同向加分；顶背离只风险提示；失效推通知
SIG_DIV_TOPN = 100                   # 背离母集：成交额前100
SIG_DIV_SCORE_MIN = 5
SIG_DIV_MAX = 3                      # 每轮背离最多3条
# 4) 61.8%回踩确认（ZEC/AGT：深回踩守住61.8+站回八线=第二波）
SIG_FIB_MAX = 2
# MA200穿越看量（SAFE/MET：反复试探量小，再次穿越量显著放大=真站稳）
SIG_MA200_MAX = 2
SIG_MA200_RECROSS_MAX = 2            # 15m MA200再穿越每轮最多2条（训练Top档最强）
SIG_MA200_RECROSS_VOL_MIN = 2_000_000  # 再穿越24h成交额下限$（防低量刷屏）
# 3) 上币公告：Upbit/Bithumb/Binance公开接口，命中已有永续推【上币催化】
SIG_LISTING_MAX_AGE_H = 24      # 只推24h内公告（有时间的源）
SIG_TICKS = []        # build() 写入全市场 ticks [{raw,vol,chg,price}] 按量降序
# ---- 2027-01-01 改进（用户批准“改吧”）----
# 爆量异动：5m单根量>=20万美元且量比(对前20根均量)>=50倍（TAKE/STAR式
# 消息型一根拉穿，形态链抓不住；绝对量兜底防低量基数虚高）。
# 复用 sig_scan 已拉的5m K线，零新增请求。6h去重，每轮最多3条。
SIG_BURST_VOL_MIN = 200_000     # 5m单根成交额下限$
SIG_BURST_RVOL_MIN = 50.0       # 量比下限（本根量/前20根均量，成交额口径）
SIG_BURST_MAX = 3               # 每轮最多3条
SIG_BURST_LOOKBACK = 3          # 查最近3根已收盘5m（主扫描15min一轮不漏根）
# 上币公告高频轮询：独立轻量线程90秒一轮（POPCAT公告12:27推送12:59太晚）
SIG_LISTING_POLL_SEC = 90
# 长影线反转：4h/日线影线>=实体2倍且在近20根阶段高/低点附近
# （黄金4h低3509收3570样本）。复用背离扫描前100币的4h/日线K线。
SIG_PIN_SHADOW_MULT = 2.0       # 影线/实体下限
SIG_PIN_MIN_RANGE_PCT = 0.3     # 全幅/价下限%（滤小波动噪音）
SIG_PIN_NEAR_EXTREME = 0.01     # 距近20根极值1%内算阶段高/低点附近
SIG_PIN_MAX = 3
# 下蹲再穿确认：15m先探破线簇下方又收回站上全部八线+量比放大
# （我踏马来了16:15样本：洗盘下蹲+穿越站稳=二次确认）。复用15m K线。
SIG_SQUAT_RVOL_MIN = 1.2
SIG_SQUAT_MAX = 3
SIG_SQUAT_LOOKBACK = 4          # 查最近4根已收盘15m
# 黄金日线背离盯盘（阈值常量，形态变了改这里）：站上EMA9/EMA20或跌破前低
SIG_GOLD_EMA9 = 3594.0
SIG_GOLD_EMA20 = 3639.0
SIG_GOLD_LOW = 3426.0
SIG_GOLD_DEDUPE_H = 6
SIG_STATE_LOCK = threading.RLock()  # SIG_SENT/状态落盘跨线程（主扫描+公告线程）互斥
GOLD_LAST = [None]                 # 上次金价（穿越判定，重启后首检已越线推一次）
# ---- 2027-01-01 训练结论落推送（722粘合突破/863 MA200再穿越，58天）----
# 费率分位<=10%最好(25.8%)；粘合2-4h最好、>8h明显变差；量比单独高不分层；
# BTC前24h跌>2%后突破更值钱；MA200再穿越洗久+量缩+放量再穿最强；
# 爆量4h收盘中位-1.3%回落常态；到+5%后继续到+10%仅24.3%->分批移成本。
SIG_BTC_CHG24 = [None]             # sig_btc_trend() 顺带写入 BTC 前24h涨跌%
SIG_FUNDING_PCT_CACHE = {}         # {symbol:(ts,pct90)} 1h缓存，省请求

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
           "l": float(r[3]), "c": float(r[4]), "vol": float(r[5]),
           "volq": float(r[7])}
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

def sig_funding_pct90_cached(symbol):
    """费率90天分位（1h缓存）。失败返回None，不编造。"""
    hit = SIG_FUNDING_PCT_CACHE.get(symbol)
    if hit and time.time() - hit[0] < 3600:
        return hit[1]
    try:
        pct = sig_call(sig_funding_pct90, symbol)
    except Exception:
        pct = None
    SIG_FUNDING_PCT_CACHE[symbol] = (time.time(), pct)
    return pct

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
        # 近8根线簇收紧即算粘合（原24根全过太严，RED式渐进收敛漏报）
        for j in range(i - min(W, 8) + 1, i + 1):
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
    if i >= 96 and closes[i - 96]:
        SIG_BTC_CHG24[0] = (closes[i] / closes[i - 96] - 1) * 100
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
    pct = sig_funding_pct90_cached(symbol)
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


def _sig_push_log(key, msg, meta=None, dry_run=False):
    """推送日志落盘 push_log.jsonl（币种/类型/时间/推送价），供复盘拉升。
    best-effort：写失败绝不影响推送。文件过大时只留最近500条。"""
    try:
        meta = meta or {}
        kind = meta.get("kind")
        if not kind:
            m = msg.split("】", 1)[0] if "】" in msg else ""
            kind = m.lstrip("【") or key.split("|")[0]
        rec = {"ts": int(time.time()),
               "time": datetime.now(SIG_CST).strftime("%Y-%m-%d %H:%M:%S"),
               "key": key, "kind": kind,
               "symbol": meta.get("symbol"),
               "price": meta.get("price"),
               "dry_run": bool(dry_run), "msg": msg}
        path = os.environ.get("PUSH_LOG_FILE", "push_log.jsonl")
        with SIG_STATE_LOCK:
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            if os.path.getsize(path) > 512_000:
                with open(path, encoding="utf-8") as f:
                    lines = f.readlines()[-500:]
                with open(path, "w", encoding="utf-8") as f:
                    f.writelines(lines)
    except Exception:
        pass

def sig_conf_tier(score):
    return "强" if score >= 4 else ("中" if score >= 2 else "弱")

def sig_prio(meta):
    """推送优先级（小=先）：确认强 > MA200再穿越强 > 确认中 >
    候选强 > 候选中 > 再穿越中 > 其他强档 > 上冲/下蹲确认 >
    其他中档 > 粘合观察。"""
    kind, tier = meta.get("kind"), meta.get("tier")
    if kind == "确认":
        return 0 if tier == "强" else 2
    if kind == "MA200再穿越":
        return 1 if tier == "强" else 5
    if kind == "形态候选":
        return 3 if tier == "强" else 4
    if kind == "粘合观察":
        return 9
    if kind == "下蹲再穿确认":
        return 7
    return 6 if tier == "强" else 8

def sig_arbitrate(queue, sent=None):
    """中央仲裁（2027-01-01 14:37一轮9条爆炸后加）：弱档不推、
    同币同轮合并一条、总量上限SIG_ROUND_MAX、粘合观察最多1条；
    上币/逼空/黄金时效强豁免总量单独计。截断/拦截/合并全记日志。
    queue=[(key,msg,meta)]，meta需含kind/symbol/tier/score。"""
    sent = SIG_SENT if sent is None else sent
    exempt, items = [], []
    stats = {"dedup": 0, "weak": 0, "merged": 0, "truncated": 0,
             "watch_dropped": 0}
    for key, msg, meta in queue:
        meta = dict(meta or {})
        legacy = key.rsplit("|", 1)[0]
        if key in sent or (key.endswith("|confirm") and legacy in sent):
            stats["dedup"] += 1; continue
        if meta.get("kind") in SIG_EXEMPT_KINDS:
            exempt.append((key, msg, meta)); continue
        if meta.get("tier") == "弱":
            stats["weak"] += 1; continue
        items.append([key, msg, meta])
    items.sort(key=lambda x: (sig_prio(x[2]), -(x[2].get("score") or 0)))
    by_sym, merged_notes = {}, {}
    for it in items:                    # 同币只留优先级最高一条
        sym = it[2].get("symbol")
        if sym and sym in by_sym:
            stats["merged"] += 1
            merged_notes.setdefault(sym, []).append(it[2].get("kind"))
            continue
        if sym:
            by_sym[sym] = it
    items = [it for it in items
             if not it[2].get("symbol")
             or by_sym[it[2]["symbol"]] is it]
    for sym, kinds in merged_notes.items():
        it = by_sym[sym]
        it[1] += f"\n同轮另有信号：{'、'.join(kinds)}（同币已合并）"
    kept, watch_kept = [], 0
    for it in items:
        if it[2].get("kind") == "粘合观察" and watch_kept >= SIG_WATCH_PUSH_MAX:
            stats["watch_dropped"] += 1; continue
        if len(kept) >= SIG_ROUND_MAX:
            stats["truncated"] += 1; continue
        if it[2].get("kind") == "粘合观察":
            watch_kept += 1
        kept.append(tuple(it))
    sig_log(f"推送仲裁 入队{len(queue)} 推{len(kept)}（豁免{len(exempt)}）"
            f" 截断{stats['truncated']} 弱档拦{stats['weak']}"
            f" 同币合并{stats['merged']} 粘合压下{stats['watch_dropped']}"
            f" 去重{stats['dedup']}")
    return exempt + kept

def sig_quality_score(p):
    """综合分（训练结论）：费率分位/粘合时长档/BTC大势/OI跟进。
    量比只作入选门槛、单独高不加分。返回 (score, tier, reasons)。
    只排序过滤，不承诺涨幅（历史到+5%基线约两成）。"""
    score, reasons = 0, []
    direction = p.get("dir", "多")
    pct = p.get("funding_pct90")
    if pct is not None:
        if direction == "多":
            if pct <= 10: score += 2; reasons.append(f"费率分位{pct:.0f}%低位")
            elif pct <= 30: score -= 1; reasons.append(f"费率分位{pct:.0f}%偏弱档")
            elif pct >= 90: score -= 2; reasons.append(f"费率分位{pct:.0f}%拥挤")
            elif pct >= 75: score -= 1; reasons.append(f"费率分位{pct:.0f}%偏高")
        else:  # 空头镜像：费率分位高=多头付费拥挤，空头燃料
            if pct >= 90: score += 2; reasons.append(f"费率分位{pct:.0f}%高位")
            elif pct >= 70: score -= 1; reasons.append(f"费率分位{pct:.0f}%偏弱档")
            elif pct <= 10: score -= 2; reasons.append(f"费率分位{pct:.0f}%空头拥挤")
            elif pct <= 25: score -= 1; reasons.append(f"费率分位{pct:.0f}%偏低")
    elif p.get("funding") is not None:
        if direction == "多" and p["funding"] < 0:
            score += 1; reasons.append("负费率上涨")
        elif direction == "空" and p["funding"] > 0.0005:
            score += 1; reasons.append("正费率拥挤")
    hours = p.get("squeeze_hours")
    if hours is not None:
        if 2 <= hours <= 4: score += 2; reasons.append(f"粘合{hours:.0f}h黄金档")
        elif 4 < hours <= 8: score += 1; reasons.append(f"粘合{hours:.0f}h")
        elif hours > 8: reasons.append(f"粘合{hours:.0f}h长粘合不加分")
    trend, btc24 = p.get("trend"), p.get("btc_chg24", SIG_BTC_CHG24[0])
    if btc24 is not None:
        if direction == "多" and btc24 < -2:
            score += 2; reasons.append(f"BTC24h{btc24:+.1f}%大跌后反弹段")
        elif direction == "空" and btc24 > 2:
            score += 2; reasons.append(f"BTC24h{btc24:+.1f}%大涨后回落段")
    if trend == direction:
        score += 1; reasons.append("顺BTC大势")
    elif trend not in (None, "震荡"):
        score -= 1; reasons.append("逆BTC大势")
    oi = p.get("oi_since")
    if oi is not None:
        if oi >= 8: score += 2; reasons.append(f"OI跟进{oi:+.1f}%")
        elif oi >= 3: score += 1; reasons.append(f"OI跟进{oi:+.1f}%")
        elif oi < 0: score -= 1; reasons.append(f"OI未跟{oi:+.1f}%")
    if p.get("low_vol"):
        score -= 1; reasons.append("低量")
    return score, sig_conf_tier(score), reasons

def sig_conf_line(p):
    score, tier, reasons = sig_quality_score(p)
    p["score"], p["tier"] = score, tier
    return (f"置信 {tier}档（综合分{score}"
            + (f"：{'、'.join(reasons)}" if reasons else "：无加分项")
            + "；量比只作门槛不加分）")

def sig_format_candidate(p):
    oi = "n/a" if p.get("oi_since") is None else f"{p['oi_since']:+.2f}%"
    fund = "n/a" if p.get("funding") is None else f"{p['funding']:+.3%}"
    return (
        f"{'【低量形态·未确认】' if p.get('low_vol') else '【形态候选·未确认】'}"
        f"{disp(p['symbol'])} {p['bar']} {p['dir']}头{p['kind']}"
        + (f" | 24h量${p['vol24']/1e6:.2f}M" if p.get('low_vol') else "")
        + "\n"
        f"信号 {sig_fmt_ts(p['ts'])} 突破价 {p['break_price']:.6g} "
        f"现价 {p['price']:.6g}\n"
        f"量比 {p['rvol']:.2f}x | OI突破以来 {oi}（待跟进，确认需站稳发散+OI>=3%）"
        f" | 费率 {fund}"
        + (f"（90天分位{p['funding_pct90']:.0f}%）"
           if p.get("funding_pct90") is not None else "") + "\n"
        + sig_conf_line(p) + "\n"
        f"BTC大势 {p['trend']}"
        + (f" | 量突变入池 {p['vol_surge']:.1f}x" if p.get("vol_surge") else "")
        + (f" | {' '.join(p['tags'])}" if p.get("tags") else "")
        + f"\n失效位 {p['inval']:.6g}（{p['bar']}收盘越过失效）"
    )

def sig_format_signal(p):
    oi_1h = "n/a" if p["oi_1h"] is None else f"{p['oi_1h']:+.2f}%"
    return (
        f"{'【确认·低量】' if p.get('low_vol') else '【确认】'}八线共振 "
        f"{disp(p['symbol'])} {p['bar']} {p['dir']}头{p['kind']}"
        + (f" | 24h量${p['vol24']/1e6:.2f}M" if p.get('low_vol') else "")
        + "\n"
        f"信号 {sig_fmt_ts(p['ts'])} 突破价 {p['break_price']:.6g} "
        f"现价 {p['price']:.6g}\n"
        f"量比 {p['rvol']:.2f}x | OI突破以来 {p['oi_since']:+.2f}% "
        f"(1h {oi_1h}) | 费率 {p['funding']:+.3%}"
        + (f"（90天分位{p['funding_pct90']:.0f}%）"
           if p.get("funding_pct90") is not None else "") + "\n"
        + sig_conf_line(p) + "\n"
        f"BTC大势 {p['trend']}{'（逆势，OI爆发级）' if p['counter'] else ''}"
        + (f" | 量突变入池 {p['vol_surge']:.1f}x" if p.get("vol_surge") else "")
        + (f" | {' '.join(p['tags'])}" if p.get("tags") else "")
        + "\n"
        f"失效位 {p['inval']:.6g}（{p['bar']}收盘越过失效）\n"
        f"分批提示：到+5%先出一半、余仓移成本（历史到5%后继续到10%仅约24%）"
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

def sig_perps():
    if PERPS["set"] is None:
        info = sig_call(bn_get, "/fapi/v1/exchangeInfo")
        PERPS["set"] = {x["symbol"] for x in info["symbols"]
                        if x.get("contractType") == "PERPETUAL"
                        and x.get("status") == "TRADING"
                        and x.get("marginAsset") == "USDT"}
        PERPS["ts"] = time.time()
    return PERPS["set"]

def sig_ticks():
    """全市场 ticks（量>=2M，量降序）。优先复用 build() 本轮，独立干跑才拉。"""
    if SIG_TICKS:
        return SIG_TICKS
    perps = sig_perps(); out = []
    for t in sig_call(bn_get, "/fapi/v1/ticker/24hr"):
        sym = t.get("symbol", "")
        if sym not in perps or sym[:-4] in EXCLUDE: continue
        try:
            vol = float(t["quoteVolume"])
            if vol < 2_000_000: continue
            out.append({"raw": sym, "vol": vol,
                        "chg": float(t["priceChangePercent"]),
                        "price": float(t["lastPrice"])})
        except (KeyError, ValueError, TypeError): continue
    out.sort(key=lambda x: x["vol"], reverse=True)
    return out

def sig_vol_surge_judge(last24, prev_daily_avg):
    """纯判定：量突变倍数，过门槛返回倍数否则 None。"""
    if not prev_daily_avg or prev_daily_avg < SIG_SURGE_BASE_MIN:
        return None
    if last24 < SIG_SURGE_VOL_MIN:
        return None
    vr = last24 / prev_daily_avg
    return vr if vr >= SIG_SURGE_VR_MIN else None

def sig_volume_surge(base_universe):
    """量突变入池：前50外按量预选40个，拉1h量算近24h/前6日均值，
    >=4倍且绝对量兜底的额外入池（上限20）。返回 {symbol: 倍数}。"""
    base = set(base_universe)
    pre = [t for t in sig_ticks() if t["raw"] not in base][:SIG_SURGE_PRESELECT]
    out = {}
    for t in pre:                       # 串行，bn_get 全局限速
        sym = t["raw"]
        try:
            ks = sig_call(sig_fetch_klines, sym, "1h", 192, warmup=0)
        except Exception as e:
            sig_log(f"量突变跳过 {disp(sym)}: {e}"); continue
        qv = [k.get("volq") or 0 for k in ks]
        if len(qv) < 168: continue
        last24 = sum(qv[-24:])
        prev = [sum(qv[-24*(i+1):-24*i]) for i in range(1, 7)]
        vr = sig_vol_surge_judge(last24, sum(prev)/6)
        if vr: out[sym] = vr
    out = dict(sorted(out.items(), key=lambda x: -x[1])[:SIG_SURGE_MAX])
    sig_log(f"量突变入池 预选{len(pre)} 合格{len(out)}"
            + (": " + ", ".join(f"{disp(k)} {v:.1f}x" for k, v in out.items())
               if out else ""))
    return out

def sig_squeeze_judge(funding_pct, long_pct, oi6h, oi24h, chg24):
    """纯判定逼空，返回 'pos'/'neg'/False。
    pos：费率极端正+多头占比低（空头拥挤，MAGMA式）；
    neg：费率极端负、空头付费（RED式，不要求多头占比低）。"""
    if funding_pct is None or chg24 is None or chg24 < SIG_SQUEEZE_CHG_MIN:
        return False
    if not ((oi6h is not None and oi6h >= SIG_SQUEEZE_OI6H_MIN) or
            (oi24h is not None and oi24h >= SIG_SQUEEZE_OI24H_MIN)):
        return False
    if funding_pct >= SIG_SQUEEZE_FUNDING_MIN:
        return "pos" if (long_pct is not None
                         and long_pct <= SIG_SQUEEZE_LONG_MAX) else False
    if funding_pct <= SIG_SQUEEZE_NEG_FUNDING_MAX:
        return "neg"
    return False

def sig_format_squeeze(p):
    neg = p.get("kind") == "neg"
    crowd = "（负费率，空头付费）" if neg else "（空头拥挤）"
    return (
        f"【逼空进行中】{disp(p['symbol'])} 现价 {p['price']:.6g} "
        f"24h {p['chg24']:+.1f}%\n"
        f"费率 {p['funding']:+.3f}%/{p.get('interval_h', 8)}h | "
        f"全网多头 {p['long_pct']:.1f}%{crowd} | "
        f"OI 6h {p['oi6h']:+.1f}% 24h {p['oi24h']:+.1f}%\n"
        f"24h成交额 ${p['vol']/1e6:.1f}M | 空头平仓在推价格，不摸顶做空"
    )

def sig_squeeze_scan():
    """逼空扫描：费率>=0.1%/8h+量>=5M+24h涨>=15%预选，再查多空比与OI。"""
    ticks = {t["raw"]: t for t in sig_ticks()}
    funding = dict(SIG_FUNDING)
    if not funding:                     # 独立干跑无 build 数据才拉
        try:
            for p in sig_call(bn_get, "/fapi/v1/premiumIndex"):
                funding[p["symbol"]] = float(p["lastFundingRate"])*100
        except Exception as e:
            sig_log(f"逼空费率拉取失败: {e}"); return []
    pre = [sym for sym, f in funding.items()
           if (f >= SIG_SQUEEZE_FUNDING_MIN
               or f <= SIG_SQUEEZE_NEG_FUNDING_MAX) and sym in ticks
           and ticks[sym]["vol"] >= SIG_SQUEEZE_VOL_MIN
           and ticks[sym]["chg"] >= SIG_SQUEEZE_CHG_MIN]
    pre.sort(key=lambda x: -abs(funding[x]))
    pre = pre[:SIG_SQUEEZE_PRESELECT]
    passed = []
    for sym in pre:                     # 串行
        try:
            rows = sig_call(bn_get, "/futures/data/globalLongShortAccountRatio",
                            {"symbol": sym, "period": "1h", "limit": "2"})
            long_pct = float(rows[-1]["longAccount"])*100 if rows else None
            oi = sig_call(sig_oi_history, sym, "1h", 25)
            oi6h = (oi[-1]["oi"]/oi[-7]["oi"]-1)*100 \
                if len(oi) >= 7 and oi[-7]["oi"] else None
            oi24h = (oi[-1]["oi"]/oi[0]["oi"]-1)*100 \
                if len(oi) >= 2 and oi[0]["oi"] else None
        except Exception as e:
            sig_log(f"逼空跳过 {disp(sym)}: {e}"); continue
        t = ticks[sym]
        kind = sig_squeeze_judge(funding[sym], long_pct, oi6h, oi24h,
                                 t["chg"])
        if kind:
            passed.append({"symbol": sym, "price": t["price"],
                           "chg24": t["chg"], "funding": funding[sym],
                           "kind": kind, "long_pct": long_pct,
                           "oi6h": oi6h or 0, "oi24h": oi24h or 0,
                           "vol": t["vol"]})
    if passed:                          # 结算周期（部分币4h）只查一次
        try:
            iv = {x["symbol"]: x.get("fundingIntervalHours", 8)
                  for x in sig_call(bn_get, "/fapi/v1/fundingInfo")}
            for p in passed:
                p["interval_h"] = iv.get(p["symbol"], 8)
        except Exception:
            pass
    sig_log(f"逼空预筛{len(pre)} 合格{len(passed)}")
    return passed

def _listing_tickers(title):
    """公告标题括号内币种，如 Market Support for Magma Finance(MAGMA)。"""
    import re as _re
    return [x for x in _re.findall(r"\(([A-Z0-9]{2,15})\)", title or "")
            if x not in ("BTC", "USDT", "KRW", "USD")]

def _listing_match(base):
    """币种命中币安已有永续返回 symbol，否则 None。"""
    perps = sig_perps()
    for cand in (f"{base}USDT", f"1000{base}USDT"):
        if cand in perps: return cand
    return None

def _listing_get_json(url):
    """公告源单次抓取（不重试，避免429退避拖慢信号扫描）；
    Upbit需Accept-Language: en才返回英文标题。"""
    _throttle()
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0", "Accept-Language": "en"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def sig_listing_scan():
    """上币公告监控：Upbit/Bithumb/Binance 公开接口（免key）。
    每源首次运行只建基线不推（防旧公告刷屏）；之后新公告命中已有
    永续才返回。单源失败只跳过该源，不影响主雷达与信号扫描。"""
    import re as _re
    sources = []
    try:  # Upbit 官方公告接口（category=trade）
        d = _listing_get_json("https://api-manager.upbit.com/api/v1/"
                     "announcements?os=web&page=1&per_page=20&category=trade")
        items = []
        for n in d.get("data", {}).get("notices", []):
            if not (n.get("title") or "").startswith("Market Support for"):
                continue
            ts = None
            try:
                ts = datetime.fromisoformat(
                    n["first_listed_at"]).timestamp()
            except Exception: pass
            items.append({"id": str(n["id"]), "title": n["title"], "ts": ts})
        sources.append(("Upbit", items))
    except Exception as e:
        sig_log(f"上币公告 Upbit 抓取失败（跳过）: {e}")
    try:  # Bithumb 官方 notices API，category=마켓 추가（市场新增）
        d = _listing_get_json("https://api.bithumb.com/v1/notices?count=30")
        items = []
        for n in d if isinstance(d, list) else []:
            if "마켓 추가" not in (n.get("categories") or []): continue
            ts = None
            try:  # published_at 为 KST
                ts = datetime.strptime(n["published_at"], "%Y-%m-%d %H:%M:%S")\
                    .replace(tzinfo=timezone(timedelta(hours=9))).timestamp()
            except Exception: pass
            items.append({"id": n.get("pc_url") or n["title"],
                          "title": n["title"], "ts": ts})
        sources.append(("Bithumb", items))
    except Exception as e:
        sig_log(f"上币公告 Bithumb 抓取失败（跳过）: {e}")
    try:  # Binance 公告 catalogId=48（新币上线），无发布时间靠基线+id去重
        d = _listing_get_json("https://www.binance.com/bapi/composite/v1/"
                     "public/cms/article/catalog/list/query"
                     "?catalogId=48&pageNo=1&pageSize=20")
        items = []
        for a in d.get("data", {}).get("articles", []):
            title = a.get("title") or ""
            if not _re.search(r"Will List|Adds .*Trading Pairs|"
                              r"Futures Will Launch", title):
                continue
            items.append({"id": str(a["id"]), "title": title, "ts": None})
        sources.append(("Binance", items))
    except Exception as e:
        sig_log(f"上币公告 Binance 抓取失败（跳过）: {e}")
    now = time.time(); out = []
    for exchange, items in sources:
        marker = f"listing-seen|{exchange}"
        if marker not in SIG_SENT:      # 首次：建基线，旧公告不推
            SIG_SENT[marker] = now
            for it in items:
                SIG_SENT[f"listing|{exchange}|{it['id']}"] = now
            sig_log(f"上币公告 {exchange} 首次建基线 {len(items)} 条，不推旧公告")
            continue
        for it in items:
            key = f"listing|{exchange}|{it['id']}"
            if key in SIG_SENT: continue
            SIG_SENT[key] = now         # 先记已见，防重复推
            if it["ts"] and now - it["ts"] > SIG_LISTING_MAX_AGE_H*3600:
                continue
            for base in _listing_tickers(it["title"]):
                sym = _listing_match(base)
                if sym:
                    out.append({"exchange": exchange, "symbol": sym,
                                "base": base, "title": it["title"],
                                "ts": it["ts"] or now, "id": it["id"]})
    sig_log(f"上币公告新命中 {len(out)} 个")
    return out

def sig_format_listing(p):
    when = datetime.fromtimestamp(p["ts"], SIG_CST).strftime("%m-%d %H:%M")
    return (f"【上币催化】{p['exchange']} 上币公告 {disp(p['symbol'])}"
            f"（币安永续已有）\n公告时间 {when} CST\n{p['title'][:120]}")


def sig_all_ticks():
    """全市场永续 ticks（无成交额门槛，排除稳定/黄金代币），量降序。"""
    perps = sig_perps(); out = []
    for t in sig_call(bn_get, "/fapi/v1/ticker/24hr"):
        sym = t.get("symbol", "")
        if sym not in perps or sym[:-4] in EXCLUDE: continue
        try:
            out.append({"raw": sym, "vol": float(t["quoteVolume"]),
                        "chg": float(t["priceChangePercent"]),
                        "price": float(t["lastPrice"])})
        except (KeyError, ValueError, TypeError): continue
    out.sort(key=lambda x: x["vol"], reverse=True)
    return out

def sig_squeeze_duration(lines, closes, idx, spread_max):
    """idx往前连续粘合根数（线簇极差<spread_max）。训练：2-4h最好，>8h不加分。"""
    dur = 0
    for j in range(idx, max(199, idx - 200), -1):
        sp = sig_spread_at(lines, j, closes[j])
        if sp is None or sp >= spread_max:
            break
        dur += 1
    return dur

def sig_watch_stand(klines, lines):
    """15m粘合观察+安静站上/跌破检测（MYX式）。返回 dict 或 None。
    stand: 最近2根已收盘内收盘穿越全部八线、此前粘合>=8根、量比>=1.2；
    watch: 当前仍粘合>=24根且价在线簇内。"""
    closes = [k["c"] for k in klines]
    latest = len(klines) - 2
    if latest < 210:
        return None
    for j in (latest, latest - 1):
        cl, pcl = sig_cluster(lines, j), sig_cluster(lines, j - 1)
        if not cl or not pcl:
            continue
        lo, hi = cl
        direction = None
        if closes[j - 1] <= pcl[1] and closes[j] > hi:
            direction, dist = "多", (closes[j] / hi - 1) * 100
        elif closes[j - 1] >= pcl[0] and closes[j] < lo:
            direction, dist = "空", (lo / closes[j] - 1) * 100
        if not direction or dist > SIG_STAND_MAX_DIST:
            continue
        dur = sig_squeeze_duration(lines, closes, j - 1, SIG_CFG["squeeze_spread"])
        rv = sig_rvol_at(klines, j)
        if dur >= 8 and rv is not None and rv >= SIG_STAND_RVOL_MIN:
            return {"kind": "stand", "dir": direction, "idx": j,
                    "ts": klines[j]["ts"], "price": closes[j], "rvol": rv,
                    "dur": dur, "inval": lo if direction == "多" else hi}
    cl = sig_cluster(lines, latest)
    if cl and cl[0] <= closes[latest] <= cl[1]:
        dur = sig_squeeze_duration(lines, closes, latest, SIG_WATCH_SPREAD)
        if dur >= SIG_WATCH_MIN_BARS:
            sp = sig_spread_at(lines, latest, closes[latest])
            return {"kind": "watch", "dir": "多", "idx": latest,
                    "ts": klines[latest]["ts"], "price": closes[latest],
                    "rvol": sig_rvol_at(klines, latest) or 0, "dur": dur,
                    "spread": (sp or 0) * 100, "inval": cl[0],
                    "cluster": cl}
    return None

def sig_ma200_vol_tag(klines, lines, idx, direction):
    """MA200穿越看量：本次穿越量>=此前穿越均量3倍（或量比>=3）标真站稳。"""
    ma = lines["ma200"]
    closes = [k["c"] for k in klines]
    if ma[idx] is None or ma[idx - 1] is None:
        return None
    crossed = (closes[idx - 1] <= ma[idx - 1] and closes[idx] > ma[idx]) \
        if direction == "多" else \
        (closes[idx - 1] >= ma[idx - 1] and closes[idx] < ma[idx])
    if not crossed:
        return None
    prev_vols = []
    for j in range(max(201, idx - 200), idx):
        if ma[j] is None or ma[j - 1] is None:
            continue
        if (closes[j - 1] <= ma[j - 1]) != (closes[j] <= ma[j]):
            prev_vols.append(klines[j]["volq"])
    vol = klines[idx]["volq"]
    if prev_vols and vol >= 2.5 * (sum(prev_vols) / len(prev_vols)):
        return f"【MA200放量站稳·穿越量{vol/(sum(prev_vols)/len(prev_vols)):.1f}x前均】"
    rv = sig_rvol_at(klines, idx)
    if not prev_vols and rv is not None and rv >= 5:
        return "【MA200放量站稳】"
    return None

def sig_watch_score(p):
    """粘合观察质量分：紧度/量比/成交额优先，时长>8h不加分（训练结论）。"""
    score = 0
    if p.get("spread") is not None:
        if p["spread"] <= 0.5: score += 2
        elif p["spread"] <= 0.8: score += 1
    if (p.get("rvol") or 0) >= SIG_STAND_RVOL_MIN: score += 1
    if (p.get("vol24") or 0) >= 10_000_000: score += 1
    hours = p["dur"] * 15 / 60
    if hours <= 8: score += 1          # 6-8h档；>8h长粘合取消时长加分
    return score

def sig_format_watch(p):
    lo, hi = p["cluster"]
    score = sig_watch_score(p); p["score"] = score
    return (f"【粘合观察】{disp(p['symbol'])} 15m 八线粘合{p['dur']}根"
            f"（约{p['dur']*15/60:.0f}h，极差{p['spread']:.2f}%）"
            f" 置信 {sig_conf_tier(score)}档（质量分{score}）\n"
            f"现价 {p['price']:.6g} 线簇 {lo:.6g}~{hi:.6g} | "
            f"24h量${p['vol24']/1e6:.1f}M | 量比{p.get('rvol') or 0:.2f}x\n"
            f"历史粘合2-8h档较好、>8h长粘合胜率更低不加分；"
            f"站上八线+量比>={SIG_STAND_RVOL_MIN}再推候选，方向未定不预判")


def sig_ma200_recross_judge(klines, lines):
    """MA200试探->震荡->再穿越（纯函数，15m，训练863事件口径）：
    收盘上穿MA200(试探)，16根内跌回下方，96根内首次再上穿；
    再穿越根须在最近2根已收盘内（推送时效）。返回 dict 或 None。
    强档：震荡>=12h 且 再穿越量>=试探量2倍。"""
    closes = [k["c"] for k in klines]
    ma = lines["ma200"]
    latest = len(klines) - 2
    for j in (latest, latest - 1):
        if j < 210 or ma[j] is None or ma[j - 1] is None:
            continue
        if not (closes[j - 1] <= ma[j - 1] and closes[j] > ma[j]):
            continue
        # 往前找最近一次试探：上穿后16根内跌回，且其后到j未再站上
        for i in range(j - 2, max(200, j - 96) - 1, -1):
            if ma[i] is None or ma[i - 1] is None:
                continue
            if not (closes[i - 1] <= ma[i - 1] and closes[i] > ma[i]):
                continue
            fall = next((k for k in range(i + 1, min(j, i + 17))
                         if ma[k] is not None and closes[k] <= ma[k]), None)
            if fall is None:
                continue
            if any(ma[k] is not None and closes[k] > ma[k]
                   for k in range(fall + 1, j)):
                continue                # 中间已再站上，本次不是首次再穿越
            probe_vol = klines[i]["volq"] or 0
            shake = klines[fall:j]
            shake_avg = (sum(k["volq"] for k in shake) / len(shake)
                         if shake else 0)
            cross_vol = klines[j]["volq"] or 0
            shake_h = (j - i) * 15 / 60
            vol_mult = cross_vol / probe_vol if probe_vol else None
            shrink = shake_avg / probe_vol if probe_vol else None
            strong = shake_h >= 12 and (vol_mult or 0) >= 2
            score = (2 if shake_h >= 12 else 1 if shake_h >= 6 else 0) \
                + (2 if (shrink is not None and shrink <= 0.2)
                   else 1 if (shrink is not None and shrink < 0.4) else 0) \
                + (2 if (vol_mult or 0) >= 2 else 1 if (vol_mult or 0) >= 1 else 0)
            return {"dir": "多", "idx": j, "ts": klines[j]["ts"],
                    "price": closes[latest], "ma200": ma[j],
                    "probe_ts": klines[i]["ts"], "shake_hours": shake_h,
                    "shrink": shrink, "vol_mult": vol_mult,
                    "strong": strong, "score": score,
                    "tier": "强" if strong else sig_conf_tier(score),
                    "inval": ma[j]}
    return None

def sig_format_ma200_recross(p):
    shrink = "n/a" if p.get("shrink") is None else f"{p['shrink']:.2f}"
    mult = "n/a" if p.get("vol_mult") is None else f"{p['vol_mult']:.1f}x"
    pct = (f" | 费率90天分位{p['funding_pct90']:.0f}%"
           if p.get("funding_pct90") is not None else "")
    head = "【MA200再穿越·强档】" if p.get("strong") else "【MA200再穿越】"
    return (f"{head}{disp(p['symbol'])} 15m 多头 置信 {p['tier']}档"
            f"（综合分{p['score']}）\n"
            f"试探 {sig_fmt_ts(p['probe_ts'])} 上穿MA200被打回，"
            f"震荡{p['shake_hours']:.1f}h（量缩比{shrink}），"
            f"{sig_fmt_ts(p['ts'])} 放量再穿越（穿越量{mult}试探量）\n"
            f"现价 {p['price']:.6g} MA200 {p['ma200']:.6g} | "
            f"24h量${p['vol24']/1e6:.1f}M{pct}\n"
            f"历史该形态基线优于粘合突破，洗久+量缩+放量再穿为强档；"
            f"到+5%先出一半移成本\n"
            f"失效位 {p['inval']:.6g}（15m收盘跌回MA200下方）")

def sig_burst_judge(klines):
    """爆量异动判定（纯函数）：最近SIG_BURST_LOOKBACK根已收盘5m中，
    单根成交额>=20万美元且量比(对前20根均量)>=50倍，取量比最大一根。
    返回 dict 或 None。TAKE 23:15单根23.2万/此前每根1-3千即此类。"""
    latest = len(klines) - 2            # 最近已收盘
    best = None
    for j in range(max(20, latest - SIG_BURST_LOOKBACK + 1), latest + 1):
        volq = klines[j].get("volq") or 0
        if volq < SIG_BURST_VOL_MIN:
            continue
        avg = sum(k.get("volq") or 0 for k in klines[j - 20:j]) / 20
        if not avg:
            continue
        rv = volq / avg
        if rv < SIG_BURST_RVOL_MIN:
            continue
        if best is None or rv > best["rvol"]:
            prev_c = klines[j - 1]["c"]
            best = {"idx": j, "ts": klines[j]["ts"], "volq": volq,
                    "rvol": rv, "price": klines[latest]["c"],
                    "candle_close": klines[j]["c"],
                    "candle_chg": (klines[j]["c"] / prev_c - 1) * 100
                    if prev_c else 0}
    return best

def sig_squat_judge(klines, lines):
    """下蹲再穿判定（纯函数，15m）：最近几根已收盘中有一根先探破
    八线簇下方（low<簇下沿）又收回站上全部八线（close>簇上沿），
    此前一根收盘不在线簇下方（是回踩洗盘不是破位），量比>=1.2。
    空头镜像：先冲破簇上沿又收回跌破全部八线。返回 dict 或 None。"""
    latest = len(klines) - 2
    closes = [k["c"] for k in klines]
    for j in range(latest, max(210, latest - SIG_SQUAT_LOOKBACK), -1):
        cl, pcl = sig_cluster(lines, j), sig_cluster(lines, j - 1)
        if not cl or not pcl:
            continue
        lo, hi = cl
        rv = sig_rvol_at(klines, j)
        if rv is None or rv < SIG_SQUAT_RVOL_MIN:
            continue
        if klines[j]["l"] < lo and closes[j] > hi and closes[j - 1] >= pcl[0]:
            return {"dir": "多", "idx": j, "ts": klines[j]["ts"],
                    "price": closes[latest], "squat_low": klines[j]["l"],
                    "cluster": cl, "rvol": rv, "inval": klines[j]["l"]}
        if klines[j]["h"] > hi and closes[j] < lo and closes[j - 1] <= pcl[1]:
            return {"dir": "空", "idx": j, "ts": klines[j]["ts"],
                    "price": closes[latest], "squat_high": klines[j]["h"],
                    "cluster": cl, "rvol": rv, "inval": klines[j]["h"]}
    return None

def sig_pin_judge(ks, tf):
    """长影线反转判定（纯函数，ks为已收盘序列）：最后一根影线>=实体2倍、
    全幅>=0.3%、收盘在反向半区、影线端在近20根阶段极值1%附近。
    下影=探底反转（多），上影=见顶（空）。返回 dict 或 None。"""
    if len(ks) < 25:
        return None
    k = ks[-1]
    body = abs(k["c"] - k["o"])
    rng = k["h"] - k["l"]
    if rng <= 0 or not k["c"] or rng / k["c"] * 100 < SIG_PIN_MIN_RANGE_PCT:
        return None
    lower = min(k["o"], k["c"]) - k["l"]
    upper = k["h"] - max(k["o"], k["c"])
    seg = ks[-20:]
    if lower >= SIG_PIN_SHADOW_MULT * max(body, rng * 0.05) \
            and lower >= 0.5 * rng and k["c"] >= k["l"] + 0.6 * rng \
            and k["l"] <= min(x["l"] for x in seg) * (1 + SIG_PIN_NEAR_EXTREME):
        return {"dir": "多", "tf": tf, "ts": k["ts"], "price": k["c"],
                "extreme": k["l"], "shadow_mult": lower / max(body, 1e-12),
                "range_pct": rng / k["c"] * 100}
    if upper >= SIG_PIN_SHADOW_MULT * max(body, rng * 0.05) \
            and upper >= 0.5 * rng and k["c"] <= k["h"] - 0.6 * rng \
            and k["h"] >= max(x["h"] for x in seg) * (1 - SIG_PIN_NEAR_EXTREME):
        return {"dir": "空", "tf": tf, "ts": k["ts"], "price": k["c"],
                "extreme": k["h"], "shadow_mult": upper / max(body, 1e-12),
                "range_pct": rng / k["c"] * 100}
    return None

def sig_burst_tier(p):
    """爆量置信：该根涨幅<1%降级（训练5条仅1条跟随），OI跟随加分。"""
    score = 0
    if p.get("candle_chg", 0) >= 6: score += 2
    elif p.get("candle_chg", 0) >= 1: score += 1
    if (p.get("oi1h") or 0) >= 3: score += 1
    elif p.get("oi1h") is not None and p["oi1h"] < 0: score -= 1
    p["score"] = score
    return sig_conf_tier(score + 1)     # 爆量基线跟随率较高，整体上移一档计

def sig_format_burst(p):
    oi = "n/a" if p.get("oi1h") is None else f"{p['oi1h']:+.1f}%"
    oi24 = "n/a" if p.get("oi24h") is None else f"{p['oi24h']:+.1f}%"
    fund = "n/a" if p.get("funding") is None else f"{p['funding']:+.3%}"
    return (f"【爆量异动】{disp(p['symbol'])} 5m单根量${p['volq']/1e4:.0f}万 "
            f"量比{p['rvol']:.0f}x 置信 {sig_burst_tier(p)}档\n"
            f"爆量根 {sig_fmt_ts(p['ts'])} 收 {p['candle_close']:.6g}"
            f"（{p['candle_chg']:+.1f}%）现价 {p['price']:.6g} "
            f"24h {p['chg24']:+.1f}%\n"
            f"OI 1h {oi} 24h {oi24} | 费率 {fund} | "
            f"24h成交额 ${p['vol24']/1e6:.1f}M\n"
            f"消息型爆拉形态链抓不住，先看OI跟不跟：OI不涨=现货推易回落\n"
            f"回落提醒：历史爆量后4h收盘中位-1.3%，冲高回落是常态，"
            f"追高快进快出、先分批落袋")

def sig_format_squat(p):
    lo, hi = p["cluster"]
    if p["dir"] == "多":
        tier = "强" if p["rvol"] >= 3 else "中"
        return (f"【下蹲再穿确认】{disp(p['symbol'])} 15m 多头 置信 {tier}档\n"
                f"{sig_fmt_ts(p['ts'])} 下蹲探 {p['squat_low']:.6g}"
                f"（破线簇下沿{lo:.6g}）又收回站上全部八线"
                f"（簇上沿{hi:.6g}）现价 {p['price']:.6g}\n"
                f"量比 {p['rvol']:.2f}x | 洗盘下蹲+穿越站稳=二次确认\n"
                f"失效位 {p['inval']:.6g}（15m收盘跌破下蹲低点）")
    tier = "强" if p["rvol"] >= 3 else "中"
    return (f"【上冲再穿确认】{disp(p['symbol'])} 15m 空头 置信 {tier}档\n"
            f"{sig_fmt_ts(p['ts'])} 上冲 {p['squat_high']:.6g}"
            f"（破线簇上沿{hi:.6g}）又收回跌破全部八线"
            f"（簇下沿{lo:.6g}）现价 {p['price']:.6g}\n"
            f"量比 {p['rvol']:.2f}x | 诱多上冲+跌回站稳=二次确认\n"
            f"失效位 {p['inval']:.6g}（15m收盘站上上冲高点）")

def sig_format_pin(p):
    kind = "长下影探底" if p["dir"] == "多" else "长上影见顶"
    tier = "强" if p["shadow_mult"] >= 4 else "中"
    return (f"【长影线反转】{disp(p['symbol'])} {p['tf']} {kind}（{p['dir']}头）"
            f" 置信 {tier}档\n"
            f"{sig_fmt_ts(p['ts'])} 影线端 {p['extreme']:.6g} 收 {p['price']:.6g} "
            f"影线{p['shadow_mult']:.1f}倍实体 全幅{p['range_pct']:.2f}%\n"
            f"阶段{'低' if p['dir'] == '多' else '高'}点附近长影=反转证据，"
            f"等下一根确认方向\n"
            f"失效位 {p['extreme']:.6g}（{p['tf']}收盘越过影线端作废）")

def sig_scan(topn=50, hours=SIG_SIGNAL_HOURS):
    """全市场形态扫描（2026-12-30扩：低量币突破不再漏）。
    母集=全部USDT永续（排除稳定/黄金），无量门槛；量突变标注保留。
    并发6拉5m/15m K线（bn_get全局限速0.25s摊平，防418），
    只回传命中事件的币，OI/费率确认串行查少数候选。"""
    t_start = time.time()
    trend = sig_btc_trend()
    ticks = sig_all_ticks()
    vol24 = {t["raw"]: t["vol"] for t in ticks}
    universe = [t["raw"] for t in ticks]
    try:
        surge = sig_volume_surge(sig_universe(topn))
    except Exception as e:
        surge = {}; sig_log(f"量突变入池失败（跳过）: {e}")
    sig_log(f"母集全市场{len(universe)}（量突变标注{len(surge)}） "
            f"| 5m/15m | 时效<={hours}h | BTC大势:{trend}")
    funnel = {"events": 0, "rvol": 0, "standing": 0, "oi": 0, "passed": 0,
              "candidate": 0}
    def work(job):
        symbol, bar = job
        try:
            klines = sig_call(sig_fetch_klines, symbol, bar,
                              SIG_CFG["limit"], warmup=200)
        except Exception as e:
            return (symbol, bar, None, None, str(e), None, None, None)
        if len(klines) < 260:
            return (symbol, bar, None, None, None, None, None, None)
        cutoff = klines[-1]["ts"] - hours*3600_000
        evs = []
        for e in sig_detect(klines, bar):
            if e["ts"] < cutoff: continue
            rv = sig_rvol_at(klines, e["idx"])
            evs.append((e, rv))
        lines = sig_compute_lines([k["c"] for k in klines])
        ws = burst = squat = recross = None
        if bar == "15m":
            try: ws = sig_watch_stand(klines, lines)
            except Exception: ws = None
            try: squat = sig_squat_judge(klines, lines)
            except Exception: squat = None
            try: recross = sig_ma200_recross_judge(klines, lines)
            except Exception: recross = None
        if bar == "5m":                 # 爆量异动复用已拉5m，零新增请求
            try: burst = sig_burst_judge(klines)
            except Exception: burst = None
        if not evs and not ws:
            return (symbol, bar, None, None, None, burst, squat, recross)
        return (symbol, bar, klines, lines, (evs, ws), burst, squat, recross)
    jobs = [(sym, bar) for bar in ("5m", "15m") for sym in universe]
    hits, bursts, squats, recrosses = [], [], [], []
    chg24 = {t["raw"]: t["chg"] for t in ticks}
    with ThreadPoolExecutor(6) as ex:
        for symbol, bar, klines, lines, evs, burst, squat, recross in ex.map(work, jobs):
            if isinstance(evs, str):
                sig_log(f"跳过 {disp(symbol)} {bar}: {evs}"); continue
            if burst:
                bursts.append({"symbol": symbol, "chg24": chg24.get(symbol, 0),
                               "vol24": vol24.get(symbol, 0), **burst})
            if squat:
                squats.append({"symbol": symbol, **squat})
            if recross and vol24.get(symbol, 0) >= SIG_MA200_RECROSS_VOL_MIN:
                recrosses.append({"symbol": symbol,
                                  "vol24": vol24.get(symbol, 0), **recross})
            if evs:
                hits.append((symbol, bar, klines, lines, evs))
    passed, oi_cache, funding_cache = [], {}, {}
    def push_cand(cand, klines):
        if klines[-1]["ts"] - cand["ts"] <= SIG_CAND_FRESH_MIN*60_000:
            if cand.get("funding_pct90") is None:
                cand["funding_pct90"] = sig_funding_pct90_cached(cand["symbol"])
            funnel["candidate"] += 1; passed.append(cand)
    watch_list, stand_list = [], []
    for symbol, bar, klines, lines, (evs, ws) in hits:
        if ws and ws["kind"] == "watch" and \
                vol24.get(symbol, 0) >= SIG_WATCH_VOL_MIN:
            watch_list.append({"stage": "watch", "symbol": symbol,
                               "bar": bar, "dir": "多", "ts": ws["ts"],
                               "price": ws["price"], "dur": ws["dur"],
                               "spread": ws["spread"],
                               "cluster": ws["cluster"],
                               "vol24": vol24.get(symbol, 0),
                               "rvol": ws["rvol"]})
        elif ws and ws["kind"] == "stand" and not evs \
                and symbol not in {s["symbol"] for s in squats}:
            # 安静站上（无大实体起爆事件时才补推，避免与候选重复）
            if symbol not in oi_cache:
                try: oi_cache[symbol] = sig_oi_follow(symbol, ws["ts"])
                except Exception: oi_cache[symbol] = (None, None)
            oi_since, oi_1h = oi_cache[symbol]
            pct0 = SIG_FUNDING.get(symbol)
            tags = [f"粘合{ws['dur']}根后站上"]
            mt = sig_ma200_vol_tag(klines, lines, ws["idx"], ws["dir"])
            if mt: tags.append(mt)
            stand_list.append({
                "stage": "candidate", "symbol": symbol, "bar": bar,
                "dir": ws["dir"], "kind": "站上八线", "ts": ws["ts"],
                "break_price": ws["price"],
                "price": klines[len(klines)-2]["c"], "rvol": ws["rvol"],
                "oi_since": oi_since, "oi_1h": oi_1h,
                "funding": pct0/100 if pct0 is not None else None,
                "inval": ws["inval"], "trend": trend, "counter": False,
                "vol_surge": surge.get(symbol), "tags": tags,
                "dur_bars": ws["dur"], "squeeze_hours": ws["dur"] * 15 / 60,
                "btc_chg24": SIG_BTC_CHG24[0],
                "funding_pct90": sig_funding_pct90_cached(symbol),
                "vol24": vol24.get(symbol, 0),
                "low_vol": vol24.get(symbol, 0) < SIG_LOW_VOL})
        for e, rv in evs:
            funnel["events"] += 1
            if rv is None or rv < SIG_RVOL_MIN: continue
            funnel["rvol"] += 1
            idx = e["idx"]
            latest0 = len(klines) - 2
            cl0 = sig_cluster(lines, latest0)
            inval0 = None
            if cl0:
                inval0 = cl0[0] if e["dir"] == "多" else cl0[1]
            if symbol not in oi_cache:
                try: oi_cache[symbol] = sig_oi_follow(symbol, e["ts"])
                except Exception as ex:
                    oi_cache[symbol] = (None, None)
                    sig_log(f"OI失败 {disp(symbol)}: {ex}")
            oi_since, oi_1h = oi_cache[symbol]
            pct0 = SIG_FUNDING.get(symbol)
            cand = {
                "stage": "candidate", "symbol": symbol, "bar": bar,
                "dir": e["dir"], "kind": e["kind"], "ts": e["ts"],
                "break_price": e["price"],
                "price": klines[latest0]["c"], "rvol": rv,
                "oi_since": oi_since, "oi_1h": oi_1h,
                "funding": pct0/100 if pct0 is not None else None,
                "inval": inval0 if inval0 is not None else e["price"],
                "trend": trend, "counter": False,
                "vol_surge": surge.get(symbol), "btc_chg24": SIG_BTC_CHG24[0],
                "funding_pct90": None,
                "vol24": vol24.get(symbol, 0),
                "low_vol": vol24.get(symbol, 0) < SIG_LOW_VOL}
            _tags = []
            _dur = sig_squeeze_duration(
                lines, [k["c"] for k in klines], idx - 1,
                SIG_CFG["squeeze_spread"] * sig_tf_factor(bar))
            cand["dur_bars"] = _dur
            cand["squeeze_hours"] = _dur * SIG_BAR_MIN[bar] / 60
            if _dur >= 8: _tags.append(f"粘合{_dur}根")
            _mt = sig_ma200_vol_tag(klines, lines, idx, e["dir"])
            if _mt: _tags.append(_mt)
            cand["tags"] = _tags
            ok, latest, inval = sig_standing(klines, lines, idx, e["dir"])
            if not ok or not (e["confirmed"] or
                    sig_diverged_now(lines, latest, e["dir"], bar)):
                push_cand(cand, klines); continue
            funnel["standing"] += 1
            if oi_since is None:
                push_cand(cand, klines); continue
            counter = trend not in ("震荡", e["dir"])
            oi_ok = True
            if counter:
                if oi_since < SIG_OI_EXPLOSIVE: oi_ok = False
            elif e["dir"] == "空" and trend == "空":
                if oi_since < SIG_OI_SHORT_DECLINE_MAX: oi_ok = False
            elif oi_since < SIG_OI_FOLLOW_MIN: oi_ok = False
            if not oi_ok:
                push_cand(cand, klines); continue
            funnel["oi"] += 1
            if symbol not in funding_cache:
                pct = SIG_FUNDING.get(symbol)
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
                cand["funding"] = rate
                push_cand(cand, klines); continue
            funnel["passed"] += 1
            passed.append({
                "stage": "confirm", "symbol": symbol, "bar": bar,
                "dir": e["dir"],
                "kind": e["kind"], "ts": e["ts"],
                "break_price": e["price"], "price": klines[latest]["c"],
                "rvol": rv, "oi_since": oi_since, "oi_1h": oi_1h,
                "funding": rate, "inval": inval, "trend": trend,
                "counter": counter, "vol_surge": surge.get(symbol),
                "tags": cand.get("tags"),
                "dur_bars": cand.get("dur_bars"),
                "squeeze_hours": cand.get("squeeze_hours"),
                "btc_chg24": SIG_BTC_CHG24[0],
                "funding_pct90": sig_funding_pct90_cached(symbol),
                "vol24": vol24.get(symbol, 0),
                "low_vol": vol24.get(symbol, 0) < SIG_LOW_VOL})
    for c in stand_list:                # 站上候选同样受30min时效约束
        funnel["candidate"] += 1; passed.append(c)
    watch_list.sort(key=lambda x: (-sig_watch_score(x), x["spread"],
                                   -x["vol24"]))
    sig_log(f"漏斗 起爆{funnel['events']} -> 量比{funnel['rvol']} -> "
            f"站稳发散{funnel['standing']} -> OI跟进{funnel['oi']} -> "
            f"确认{funnel['passed']} | 形态候选{funnel['candidate']}"
            f"（含站上{len(stand_list)}）| 粘合观察{len(watch_list)}"
            f" | MA200再穿越{len(recrosses)}"
            f" | 母集{len(universe)} 耗时{time.time()-t_start:.0f}s")
    passed.sort(key=lambda x: x["ts"], reverse=True)
    bursts.sort(key=lambda x: -x["rvol"])
    for p in bursts[:SIG_BURST_MAX + 3]:   # 只给靠前几个补OI/费率，串行
        p["oi1h"] = p["oi24h"] = p["funding"] = None
        try:
            hist = sig_call(sig_oi_history, p["symbol"], "1h", 25)
            if len(hist) >= 2 and hist[-2]["oi"]:
                p["oi1h"] = (hist[-1]["oi"] / hist[-2]["oi"] - 1) * 100
            if len(hist) >= 25 and hist[0]["oi"]:
                p["oi24h"] = (hist[-1]["oi"] / hist[0]["oi"] - 1) * 100
        except Exception:
            pass
        pct = SIG_FUNDING.get(p["symbol"])
        if pct is not None:
            p["funding"] = pct / 100
        else:
            try:
                d = sig_call(bn_get, "/fapi/v1/premiumIndex",
                             {"symbol": p["symbol"]})
                p["funding"] = float(d["lastFundingRate"])
            except Exception:
                pass
    squats.sort(key=lambda x: -x["rvol"])
    bursts[:SIG_BURST_MAX + 3] = sorted(
        bursts[:SIG_BURST_MAX + 3],
        key=lambda x: (-(sig_burst_tier(x) == "强"), -x.get("score", 0),
                       -x.get("candle_chg", 0)))
    recrosses.sort(key=lambda x: (-x["score"], -x["shake_hours"]))
    for p in recrosses[:6]:             # 只给靠前几个补费率分位（缓存）
        p["funding_pct90"] = sig_funding_pct90_cached(p["symbol"])
        pct = p["funding_pct90"]
        if pct is not None:
            if pct <= 10: p["score"] += 2
            elif pct >= 90: p["score"] -= 2
            elif pct >= 75: p["score"] -= 1
        if not p["strong"]:
            p["tier"] = sig_conf_tier(p["score"])
    recrosses.sort(key=lambda x: (-x["strong"], -x["score"],
                                  -x["shake_hours"]))
    if bursts or squats:
        sig_log(f"爆量异动{len(bursts)}个"
                + (": " + ", ".join(f"{disp(b['symbol'])} {b['rvol']:.0f}x"
                                    for b in bursts[:5]) if bursts else "")
                + f" | 下蹲再穿{len(squats)}个"
                + (": " + ", ".join(disp(s["symbol"]) for s in squats[:5])
                   if squats else ""))
    return passed + watch_list[:SIG_WATCH_MAX], bursts, squats, recrosses

def sig_format_oi_start(p):
    return (
        f"OI启动 {disp(p['symbol'])} 1h 多头结构\n"
        f"现价 {p['price']:.6g} | 价格1h {p['price_1h']:+.2f}% | "
        f"OI 1h {p['oi_1h']:+.2f}%"
        + (f"（OI ${p['oi']/1e6:.2f}M）" if p.get("oi") else "") + "\n"
        f"结构位 八线簇上沿 {p['cluster_hi']:.6g}"
        f"（现价在其上 {p['dist_cluster']:+.2f}%，1h收盘跌回簇内失效）| "
        f"EMA9 {p['ema9']:.6g} | MA200 {p['ma200']:.6g}\n"
        f"24h成交额 ${p['vol']/1e6:.2f}M | 费率 {p['funding']:+.3%}"
    )

def sig_oi_start_candidates(topn):
    """OI启动预筛候选 [{raw,vol,oi1h,oi,funding_pct}]。
    优先复用build候选池本轮OI1h（零额外请求）；独立干跑无池时
    退回成交额前topn逐个拉OI 1h。"""
    if SIG_OI_POOL:
        return [c for c in SIG_OI_POOL
                if (c.get("oi1h") or 0) >= SIG_OI_START_MIN
                and (c.get("vol") or 0) >= SIG_OI_MIN_VOL]
    vol_map = {}
    try:
        for t in sig_call(bn_get, "/fapi/v1/ticker/24hr"):
            try: vol_map[t["symbol"]] = float(t["quoteVolume"])
            except (KeyError, ValueError, TypeError): continue
    except Exception as e:
        sig_log(f"OI启动母集成交额拉取失败: {e}"); return []
    out = []
    for symbol in sig_universe(topn):
        vol = vol_map.get(symbol, 0)
        if vol < SIG_OI_MIN_VOL: continue
        try:
            rows = sig_call(sig_oi_history, symbol, "1h", 3)
        except Exception as e:
            sig_log(f"OI启动跳过 {disp(symbol)}: {e}"); continue
        if len(rows) < 2 or not rows[-2]["oi"]: continue
        oi1h = (rows[-1]["oi"]/rows[-2]["oi"]-1)*100
        if oi1h >= SIG_OI_START_MIN:
            pct = SIG_FUNDING.get(symbol)
            out.append({"raw": symbol, "vol": vol, "oi1h": oi1h,
                        "oi": rows[-1]["oi"], "funding_pct": pct})
    return out

def sig_oi_start_scan(topn=50):
    """OI启动：1h收盘>全部8线 + OI1h>=5% + 价格1h同步上涨
    + 成交额>=$2M + 费率不拥挤。返回合格列表。"""
    cands = sig_oi_start_candidates(topn)
    sig_log(f"OI启动预筛 {len(cands)} 个（OI1h>={SIG_OI_START_MIN:.0f}% "
            f"且成交额>=${SIG_OI_MIN_VOL/1e6:.0f}M）")
    passed, seen = [], set()
    for c in cands:
        symbol = c["raw"]
        if symbol in seen: continue
        seen.add(symbol)
        try:
            klines = sig_call(sig_fetch_klines, symbol, "1h", 60, warmup=200)
        except Exception as e:
            sig_log(f"OI启动跳过 {disp(symbol)} 1h: {e}"); continue
        if len(klines) < 210: continue
        closes = [k["c"] for k in klines]
        lines = sig_compute_lines(closes)
        idx = len(klines) - 2              # 最近已收盘1h
        vals = [lines[k][idx] for k in SIG_ALL]
        if any(v is None for v in vals): continue
        close, cluster_hi = closes[idx], max(vals)
        if close <= cluster_hi: continue   # 结构不在八线之上
        if (close/cluster_hi-1)*100 > SIG_OI_MAX_DIST: continue  # 已拉远追高
        price_1h = (close/closes[idx-1]-1)*100 if closes[idx-1] else None
        if price_1h is None or price_1h <= 0: continue   # 价格未同步上涨
        pct = c.get("funding_pct")
        if pct is None:
            pct = SIG_FUNDING.get(symbol)
        if pct is not None:
            rate = pct/100
        else:
            try:
                d = sig_call(bn_get, "/fapi/v1/premiumIndex",
                             {"symbol": symbol})
                rate = float(d["lastFundingRate"])
            except Exception:
                rate = None
        if rate is None or sig_funding_crowded(symbol, "多", rate):
            continue
        passed.append({
            "symbol": symbol, "price": klines[-1]["c"],
            "price_1h": price_1h, "oi_1h": c["oi1h"], "oi": c.get("oi"),
            "vol": c["vol"], "funding": rate,
            "cluster_hi": cluster_hi,
            "dist_cluster": (close/cluster_hi-1)*100,
            "ema9": lines["ema9"][idx], "ma200": lines["ma200"][idx]})
    sig_log(f"OI启动合格 {len(passed)} 个")
    passed.sort(key=lambda x: x["oi_1h"], reverse=True)
    return passed

# ---- 背离共振（2026-12-31 学习改进3/4/5/6 + MA200穿越看量）----
def sig_rsi_series(closes, n=14):
    out = [None] * len(closes)
    if len(closes) <= n: return out
    gains = losses = 0.0
    for i in range(1, n + 1):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0); losses += max(-d, 0)
    gains /= n; losses /= n
    out[n] = 100.0 if losses == 0 else 100 - 100 / (1 + gains / losses)
    for i in range(n + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains = (gains * (n - 1) + max(d, 0)) / n
        losses = (losses * (n - 1) + max(-d, 0)) / n
        out[i] = 100.0 if losses == 0 else 100 - 100 / (1 + gains / losses)
    return out

def sig_macd_hist(closes):
    e12, e26 = sig_ema(closes, 12), sig_ema(closes, 26)
    dif = [None if a is None or b is None else a - b
           for a, b in zip(e12, e26)]
    valid = [(i, d) for i, d in enumerate(dif) if d is not None]
    hist = [None] * len(closes)
    if len(valid) < 9: return hist
    dea = sig_ema([d for _, d in valid], 9)
    for (i, d), dv in zip(valid, dea):
        if dv is not None: hist[i] = 2 * (d - dv)
    return hist

def sig_obv_series(klines):
    out, obv = [], 0.0
    for i, k in enumerate(klines):
        if i > 0:
            if k["c"] > klines[i - 1]["c"]: obv += k["vol"]
            elif k["c"] < klines[i - 1]["c"]: obv -= k["vol"]
        out.append(obv)
    return out

def sig_find_divergence(ks, direction):
    """RSI/MACD/OBV背离。最近极值10根内，前极值前5~60根，前极值RSI须极端区。"""
    closes = [k["c"] for k in ks]
    rsi, hist, obv = sig_rsi_series(closes), sig_macd_hist(closes), \
        sig_obv_series(ks)
    n = len(ks)
    if n < 80: return None
    key = "l" if direction == "bottom" else "h"
    recent = list(range(n - 10, n))
    ri = (min if direction == "bottom" else max)(recent, key=lambda i: ks[i][key])
    lo, hi = max(0, ri - 60), ri - 5
    if hi - lo < 5: return None
    window = list(range(lo, hi + 1))
    pi = (min if direction == "bottom" else max)(window, key=lambda i: ks[i][key])
    if direction == "bottom":
        if ks[ri][key] > ks[pi][key] * 1.02: return None
    elif ks[ri][key] < ks[pi][key] * 0.98: return None
    if None in (rsi[ri], rsi[pi], hist[ri], hist[pi]): return None
    price = closes[-1]
    if direction == "bottom":
        if rsi[pi] > 40: return None
        rsi_div = rsi[ri] - rsi[pi] >= 5
        macd_div = hist[ri] - hist[pi] >= 0.001 * price
        obv_div = ks[ri][key] <= ks[pi][key] and obv[ri] > obv[pi]
    else:
        if rsi[pi] < 60: return None
        rsi_div = rsi[pi] - rsi[ri] >= 5
        macd_div = hist[pi] - hist[ri] >= 0.001 * price
        obv_div = ks[ri][key] >= ks[pi][key] and obv[ri] < obv[pi]
    kinds = [k for k, v in (("RSI", rsi_div), ("MACD", macd_div),
                            ("OBV", obv_div)) if v]
    if not kinds: return None
    return {"kinds": kinds, "rsi_now": rsi[ri], "rsi_prev": rsi[pi],
            "extreme": ks[ri][key], "prev_extreme": ks[pi][key],
            "extreme_ts": ks[ri]["ts"], "prev_ts": ks[pi]["ts"],
            "bars_ago": n - 1 - ri}

def sig_morph_4h(ks4):
    closes = [k["c"] for k in ks4]
    lines = sig_compute_lines(closes)
    i = len(ks4) - 1
    vals = [lines[k][i] for k in SIG_ALL]
    if any(v is None for v in vals):
        return {"state": "n/a", "ignition": None, "lines": lines}
    price = closes[i]
    state = "八线上" if price > max(vals) else \
        ("八线下" if price < min(vals) else "线内")
    ignition = None
    for j in range(max(1, i - 5), i + 1):
        vj = [lines[k][j] for k in SIG_ALL]
        vp = [lines[k][j - 1] for k in SIG_ALL]
        if any(v is None for v in vj + vp): continue
        k = ks4[j]; body = abs(k["c"] - k["o"]); rng = k["h"] - k["l"]
        if not (rng > 0 and body / rng >= 0.55 and body / k["o"] >= 0.005):
            continue
        if k["c"] > max(vj) and ks4[j - 1]["c"] <= max(vp) and k["c"] > k["o"]:
            ignition = "向上起爆"
        elif k["c"] < min(vj) and ks4[j - 1]["c"] >= min(vp) and k["c"] < k["o"]:
            ignition = "向下起爆"
    return {"state": state, "ignition": ignition, "lines": lines}

def sig_fib618_check(ks4, morph):
    """61.8%回踩确认：近120根4h高->低深回踩守住61.8，现价站回八线。"""
    if morph["state"] != "八线上" or len(ks4) < 130: return None
    seg = ks4[-120:]
    hi_i = max(range(len(seg)), key=lambda i: seg[i]["h"])
    if hi_i >= len(seg) - 5: return None
    swing_hi = seg[hi_i]["h"]
    after = seg[hi_i:]
    swing_lo = min(k["l"] for k in after)
    # 起涨低点：高点前60根最低
    pre = ks4[max(0, len(ks4) - 120 + hi_i - 60):len(ks4) - 120 + hi_i + 1]
    if not pre: return None
    base_lo = min(k["l"] for k in pre)
    if swing_hi <= base_lo: return None
    fib = swing_hi - 0.618 * (swing_hi - base_lo)
    price = ks4[-1]["c"]
    if swing_lo >= fib * 0.99 and swing_lo <= fib * 1.04 \
            and price >= fib * 1.03:
        return {"fib": fib, "swing_hi": swing_hi, "swing_lo": swing_lo,
                "price": price}
    return None

def sig_ma200_stand_check(ks4, lines):
    """4h MA200再次穿越量显著放大=真站稳（近6根内穿越）。"""
    closes = [k["c"] for k in ks4]
    ma = lines["ma200"]
    for idx in range(len(ks4) - 1, max(201, len(ks4) - 7), -1):
        tag = sig_ma200_vol_tag(ks4, lines, idx, "多")
        if tag and closes[-1] > ma[-1]:
            return {"tag": tag, "price": closes[-1], "ma200": ma[-1],
                    "ts": ks4[idx]["ts"]}
    return None

def sig_divergence_scan():
    """背离共振+61.8+MA200真站稳。母集成交额前100，4h+日线。
    返回 (div_list, fib_list, ma200_list, inval_notices)。"""
    ticks = sig_ticks()[:SIG_DIV_TOPN]
    tick_map = {t["raw"]: t for t in ticks}
    def scan_one(t):
        sym = t["raw"]
        try:
            ks4 = sig_call(sig_fetch_klines, sym, "4h", 300, warmup=200)[:-1]
            ks1d = sig_call(sig_fetch_klines, sym, "1d", 160, warmup=60)[:-1]
        except Exception:
            return sym, [], None, None, None, []
        if len(ks4) < 250: return sym, [], None, None, None, []
        morph = sig_morph_4h(ks4)
        rv = sig_rvol_at(ks4, len(ks4) - 1)
        divs = []
        for tf, ks in (("4h", ks4), ("日线", ks1d)):
            for direction in ("bottom", "top"):
                d = sig_find_divergence(ks, direction)
                if d:
                    divs.append({"symbol": sym, "tf": tf, "dir": direction,
                                 **d, "morph": morph, "rvol": rv,
                                 "price": t["price"], "chg": t["chg"],
                                 "vol": t["vol"]})
        fib = sig_fib618_check(ks4, morph)
        if fib: fib.update({"symbol": sym, "vol": t["vol"]})
        ma = sig_ma200_stand_check(ks4, morph["lines"])
        if ma: ma.update({"symbol": sym, "vol": t["vol"]})
        pins = []                       # 长影线复用已拉4h/日线，零新增请求
        for tf, ks in (("4h", ks4), ("日线", ks1d)):
            try:
                pin = sig_pin_judge(ks, tf)
            except Exception:
                pin = None
            if pin:
                pins.append({"symbol": sym, "vol": t["vol"], **pin})
        return sym, divs, fib, ma, ks4[-1]["c"], pins
    all_divs, fibs, mas, close4h, all_pins = [], [], [], {}, []
    with ThreadPoolExecutor(6) as ex:
        for sym, divs, fib, ma, c4, pins in ex.map(scan_one, ticks):
            all_divs += divs
            all_pins += pins
            if fib: fibs.append(fib)
            if ma: mas.append(ma)
            if c4: close4h[sym] = c4
    # 多周期合并：同币同向4h+日线 -> 一条，+1分
    merged = {}
    for d in all_divs:
        k = (d["symbol"], d["dir"])
        if k in merged:
            merged[k]["tfs"].append(d["tf"])
            merged[k]["kinds"] = sorted(set(merged[k]["kinds"] + d["kinds"]))
            if d["tf"] == "4h":
                for f in ("extreme", "prev_extreme", "rsi_now", "rsi_prev",
                          "extreme_ts", "prev_ts"):
                    if f in d: merged[k][f] = d[f]
        else:
            d["tfs"] = [d["tf"]]; merged[k] = d
    # 数据层只查合并后候选（OI背离/费率）
    cands = list(merged.values())
    def data_layer(d):
        sym = d["symbol"]; oi24 = None
        try:
            hist = sig_call(sig_oi_history, sym, "1h", 25)
            if len(hist) >= 25 and hist[0]["oi"]:
                oi24 = (hist[-1]["oi"] / hist[0]["oi"] - 1) * 100
        except Exception: pass
        pct = SIG_FUNDING.get(sym)
        return oi24, (pct / 100 if pct is not None else None)
    with ThreadPoolExecutor(6) as ex:
        for d, (oi24, funding) in zip(cands, ex.map(data_layer, cands)):
            d["oi24"], d["funding"] = oi24, funding
    passed = []
    for d in cands:
        bottom = d["dir"] == "bottom"
        s = min(len(d["kinds"]), 2)          # 双/三背离2分，单1分
        if len(d["tfs"]) > 1: s += 1         # 多周期共振
        m = d["morph"]
        morph_ok = (m["ignition"] == "向上起爆" or m["state"] == "八线上") \
            if bottom else \
            (m["ignition"] == "向下起爆" or m["state"] == "八线下")
        if morph_ok: s += 2
        if d["oi24"] is not None:
            if bottom and d["oi24"] >= 3: s += 1
            elif not bottom and d["oi24"] <= -3: s += 1
            elif bottom and d["oi24"] >= 0 and d["chg"] <= 0:
                s += 1; d["oi_div"] = True   # 价弱OI不降=低位接货
            elif not bottom and d["oi24"] <= 0 and d["chg"] >= 0:
                s += 1; d["oi_div"] = True
        if d["funding"] is not None:
            if bottom and d["funding"] < 0 and d["chg"] > 0: s += 1
            elif not bottom and d["funding"] > 0 and d["chg"] < 0: s += 1
        if d["rvol"] is not None and d["rvol"] >= 1.5: s += 1
        d["score"], d["morph_ok"] = s, morph_ok
        if s >= SIG_DIV_SCORE_MIN and morph_ok:
            passed.append(d)
    passed.sort(key=lambda x: -x["score"])
    # 背离失效通知：已推背离的极值被4h收盘实体越过
    notices = []
    for key in list(SIG_SENT):
        if not key.startswith("divinv|"): continue
        _, sym, direction = key.split("|", 2)
        inval = SIG_SENT[key]
        c4 = close4h.get(sym)
        if c4 is None: continue
        broken = c4 < inval if direction == "bottom" else c4 > inval
        if broken:
            notices.append({"symbol": sym, "dir": direction,
                            "inval": inval, "price": c4})
            del SIG_SENT[key]
    all_pins.sort(key=lambda x: -x["shadow_mult"])
    sig_log(f"背离母集{len(ticks)} 原始{len(all_divs)} 合并{len(cands)} "
            f"合格{len(passed)} | 61.8回踩{len(fibs)} MA200真站稳{len(mas)} "
            f"长影线{len(all_pins)} 失效通知{len(notices)}")
    return (passed[:SIG_DIV_MAX], fibs[:SIG_FIB_MAX], mas[:SIG_MA200_MAX],
            notices, all_pins)

def sig_format_divergence(p):
    bottom = p["dir"] == "bottom"
    head = "【底背离共振】" if bottom else "【顶背离风险提示】"
    m = p["morph"]
    state = m["state"] + (f"·{m['ignition']}" if m["ignition"] else "")
    oi = "n/a" if p["oi24"] is None else f"{p['oi24']:+.1f}%"
    fund = "n/a" if p["funding"] is None else f"{p['funding']:+.3%}"
    rv = "n/a" if p["rvol"] is None else f"{p['rvol']:.2f}x"
    ext_name = "背离低点" if bottom else "背离高点"
    prev_name = "前低" if bottom else "前高"
    return (f"{head}{disp(p['symbol'])} {'+'.join(p['tfs'])} "
            f"{'/'.join(p['kinds'])}背离 {p['score']}分\n"
            f"现价 {p['price']:.6g} 24h {p['chg']:+.1f}% | 形态4h {state}\n"
            f"{ext_name} {p['extreme']:.6g}（{sig_fmt_ts(p['extreme_ts'])}，"
            f"RSI {p['rsi_now']:.1f}）vs {prev_name} "
            f"{p.get('prev_extreme', p['extreme']):.6g}"
            f"（{sig_fmt_ts(p.get('prev_ts', p['extreme_ts']))}，"
            f"RSI {p['rsi_prev']:.1f}）：价{'再探低' if bottom else '再冲高'}"
            f"RSI{'抬高' if bottom else '降低'}\n"
            f"OI24h {oi}{'（OI背离）' if p.get('oi_div') else ''} | "
            f"量比4h {rv} | 费率 {fund}\n"
            f"失效位 {p['extreme']:.6g}（4h收盘越过背离极值作废，会推失效通知）"
            + ("" if bottom else "\n顶背离只作风险提示，不摸顶做空依据"))

def sig_format_fib(p):
    return (f"【61.8回踩确认】{disp(p['symbol'])} 4h 现价 {p['price']:.6g}\n"
            f"前高 {p['swing_hi']:.6g} 回踩低 {p['swing_lo']:.6g} "
            f"守住61.8%位 {p['fib']:.6g} 并站回八线，第二波结构\n"
            f"失效位 {p['fib']:.6g}（4h收盘跌破61.8报废，AGT式）")

def sig_format_ma200(p):
    return (f"{p['tag']}{disp(p['symbol'])} 4h 现价 {p['price']:.6g}\n"
            f"穿越 {sig_fmt_ts(p['ts'])} MA200 {p['ma200']:.6g}，"
            f"此前试探量小、这次放量=真站稳（SAFE/MET规律）\n"
            f"失效位 {p['ma200']:.6g}（4h收盘跌回MA200下方）")

def sig_format_div_inval(p):
    bottom = p["dir"] == "bottom"
    return (f"【背离失效】{disp(p['symbol'])} "
            f"{'底' if bottom else '顶'}背离作废\n"
            f"4h收盘 {p['price']:.6g} 已越过背离极值 {p['inval']:.6g}，"
            f"原背离判断取消")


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

def sig_gold_watch(dry_run=False):
    """黄金日线背离盯盘：金价穿越3594(EMA9)/3639(EMA20)上方或跌破
    3426前低推提醒，6h去重。数据源 gold()（api.gold-api.com），
    失败返回[]不编造。返回 [(key,msg,meta)]，发送方负责推送/落盘。"""
    g = gold()
    price = (g or {}).get("price")
    if not price:
        sig_log("黄金价拉取失败（跳过盯盘）")
        return []
    prev, GOLD_LAST[0] = GOLD_LAST[0], price
    now = time.time(); out = []
    checks = [(f"gold|above{SIG_GOLD_EMA9:.0f}", SIG_GOLD_EMA9, "above",
               f"站上日线EMA9 {SIG_GOLD_EMA9:.0f}，底背离第一确认"),
              (f"gold|above{SIG_GOLD_EMA20:.0f}", SIG_GOLD_EMA20, "above",
               f"站上日线EMA20 {SIG_GOLD_EMA20:.0f}，底背离第二确认"),
              (f"gold|below{SIG_GOLD_LOW:.0f}", SIG_GOLD_LOW, "below",
               f"跌破前低 {SIG_GOLD_LOW:.0f}，日线底背离失效")]
    for key, thr, side, desc in checks:
        crossed = (price >= thr and (prev is None or prev < thr)) \
            if side == "above" else \
            (price <= thr and (prev is None or prev > thr))
        if not crossed:
            continue
        if now - SIG_SENT.get(key, 0) < SIG_GOLD_DEDUPE_H * 3600:
            continue
        if not dry_run:
            SIG_SENT[key] = now
        out.append((key,
                    f"【黄金盯盘】伦敦金 XAU {price:.2f} {desc}\n"
                    f"日线RSI底背离背景（双底{SIG_GOLD_LOW:.0f}/3509），"
                    f"阈值常量SIG_GOLD_*可改",
                    {"symbol": "XAU", "price": price, "kind": "黄金盯盘"}))
    return out

def listing_poller():
    """上币公告高频轮询线程：90秒一轮，与15分钟主扫描分离
    （POPCAT公告12:27推送12:59太晚）。首轮建基线不推旧公告，
    单源429/失败在 sig_listing_scan 内跳过不崩。黄金盯盘骑同一线程。"""
    while True:
        try:
            token = os.environ.get("TG_TOKEN", "")
            chat_id = os.environ.get("TG_CHAT_ID", "")
            dry_run = os.environ.get("TG_DRY_RUN") == "1"
            if not dry_run and (not token or not chat_id):
                time.sleep(300); continue
            with SIG_STATE_LOCK:
                _sig_load_state()
                try:
                    listings = sig_listing_scan()
                except Exception as e:
                    listings = []; sig_log(f"上币公告扫描失败（跳过）: {e}")
                try:
                    golds = sig_gold_watch(dry_run=dry_run)
                except Exception as e:
                    golds = []; sig_log(f"黄金盯盘失败（跳过）: {e}")
                queue = [(f"listing-push|{p['exchange']}|{p['id']}|{p['symbol']}",
                          sig_format_listing(p),
                          {"symbol": p["symbol"], "price": None,
                           "kind": "上币催化"}) for p in listings] + golds
                for key, msg, meta in queue:
                    if key in SIG_SENT and not key.startswith("gold|"):
                        continue
                    if dry_run:
                        sig_log(f"[dry-run] 会推:\n{msg}")
                        _sig_push_log(key, msg, meta, dry_run=True)
                        continue
                    try:
                        if sig_send_tg(token, chat_id, msg):
                            SIG_SENT[key] = time.time()
                            _sig_push_log(key, msg, meta)
                            sig_log(f"已推 {key}")
                    except Exception as e:
                        sig_log(f"TG 推送失败 {key}: {e}")
                if not dry_run:
                    _sig_save_state()   # 保存公告基线/去重
        except Exception as e:
            sig_log(f"公告轮询线程异常（继续）: {e}")
        time.sleep(SIG_LISTING_POLL_SEC)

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
    _sig_load_state()                   # 公告基线/去重需先载入
    now = time.time()
    for k in [k for k, v in list(SIG_SENT.items())
              if not k.startswith("divinv|")
              and now-v >= (30*86400 if k.startswith("listing")
                            else 36*3600 if k.startswith("pin|")
                            else 12*3600 if k.split("|")[0] in
                            ("div", "watch", "fib", "ma200", "squat",
                             "ma200recross")
                            else SIG_DEDUPE_HOURS*3600)]:
        del SIG_SENT[k]
    for k in [k for k in SIG_SENT if k.startswith("divinv|")
              and f"div|{k.split('|',1)[1]}" not in SIG_SENT]:
        del SIG_SENT[k]                 # 背离去重过期后失效位一并清
    passed, bursts, squats, recrosses = sig_scan(topn=topn)
    oi_passed = sig_oi_start_scan(topn=topn)
    try:
        squeeze = sig_squeeze_scan()    # 逼空单独标记，失败不影响其余
    except Exception as e:
        squeeze = []; sig_log(f"逼空扫描失败（跳过）: {e}")
    listings, golds = [], []
    if dry_run:                         # 真推走90秒公告线程，干跑验一次
        try:
            listings = sig_listing_scan()
        except Exception as e:
            sig_log(f"上币公告扫描失败（跳过）: {e}")
        try:
            golds = sig_gold_watch(dry_run=True)
        except Exception as e:
            sig_log(f"黄金盯盘失败（跳过）: {e}")
    try:
        divs, fibs, ma200s, div_notices, pins = sig_divergence_scan()
    except Exception as e:
        divs, fibs, ma200s, div_notices, pins = [], [], [], [], []
        sig_log(f"背离扫描失败（跳过）: {e}")
    if not (passed or oi_passed or squeeze or listings or golds
            or bursts or squats or recrosses or pins
            or divs or fibs or ma200s or div_notices):
        sig_log("无合格信号，不推。")
        if not dry_run: _sig_save_state()   # 保存公告基线
        return 0
    queue = []
    for p in passed:
        if p.get("stage") in ("candidate", "confirm"):
            p["score"], p["tier"], _ = sig_quality_score(p)
    cands = sorted([p for p in passed if p.get("stage") == "candidate"],
                   key=lambda x: (-x.get("score", 0),
                                  -(x.get("oi_since")
                                    if x.get("oi_since") is not None else -999),
                                  -x["ts"]))
    kept, dropped = 0, 0
    for p in cands:                     # 候选每轮最多3条按综合分（量比只作门槛）
        key = f"{p['symbol']}|{p['bar']}|{p['dir']}|candidate"
        if key in SIG_SENT: continue
        if kept >= SIG_CAND_MAX_PER_ROUND:
            dropped += 1; continue
        kept += 1
        queue.append((key, sig_format_candidate(p),
                      {"symbol": p["symbol"], "price": p["price"],
                       "kind": "形态候选", "tier": p.get("tier"),
                       "score": p.get("score")}))
    if dropped:
        sig_log(f"候选收紧：本轮{len(cands)}条只推综合分前{kept}，"
                f"压下{dropped}条（下轮仍新形态再议）")
    for p in passed:
        stage = p.get("stage", "confirm")
        if stage == "candidate": continue
        if stage == "watch":
            _ws = sig_watch_score(p)
            queue.append((f"watch|{p['symbol']}", sig_format_watch(p),
                          {"symbol": p["symbol"], "price": p["price"],
                           "kind": "粘合观察",
                           "tier": sig_conf_tier(_ws), "score": _ws}))
        else:
            queue.append((f"{p['symbol']}|{p['bar']}|{p['dir']}|{stage}",
                          sig_format_signal(p),
                          {"symbol": p["symbol"], "price": p["price"],
                           "kind": "确认", "tier": p.get("tier"),
                           "score": p.get("score")}))
    for p in divs:
        queue.append((f"div|{p['symbol']}|{p['dir']}",
                      sig_format_divergence(p),
                      {"symbol": p["symbol"], "price": p["price"],
                       "kind": "背离共振", "dir": p["dir"],
                       "extreme": p["extreme"],
                       "tier": "强" if p["score"] >= 7 else "中",
                       "score": p["score"]}))
    for p in fibs:
        queue.append((f"fib|{p['symbol']}", sig_format_fib(p),
                      {"symbol": p["symbol"], "price": p["price"],
                       "kind": "61.8回踩确认", "tier": "中", "score": 2}))
    recross_syms = {p["symbol"] for p in recrosses[:SIG_MA200_RECROSS_MAX]}
    for p in ma200s:
        if p["symbol"] in recross_syms:
            continue                    # 同币已有15m再穿越独立推送，不重复
        queue.append((f"ma200|{p['symbol']}", sig_format_ma200(p),
                      {"symbol": p["symbol"], "price": p["price"],
                       "kind": "MA200放量站稳", "tier": "中", "score": 2}))
    kept = 0
    for p in recrosses:                 # MA200再穿越每轮限量、去重不占名额
        key = f"ma200recross|{p['symbol']}|{p['ts']}"
        if key in SIG_SENT: continue
        if kept >= SIG_MA200_RECROSS_MAX: break
        kept += 1
        queue.append((key, sig_format_ma200_recross(p),
                      {"symbol": p["symbol"], "price": p["price"],
                       "kind": "MA200再穿越", "tier": p.get("tier"),
                       "score": p.get("score")}))
    for p in div_notices:
        queue.append((f"divinval|{p['symbol']}|{p['dir']}|{int(now)}",
                      sig_format_div_inval(p),
                      {"symbol": p["symbol"], "price": p["price"],
                       "kind": "背离失效", "tier": "中", "score": 2}))
    queue += [(f"{p['symbol']}|OI启动|多", sig_format_oi_start(p),
               {"symbol": p["symbol"], "price": p["price"], "kind": "OI启动",
                "tier": "中", "score": 2})
              for p in oi_passed]
    queue += [(f"{p['symbol']}|逼空", sig_format_squeeze(p),
               {"symbol": p["symbol"], "price": p["price"],
                "kind": "逼空进行中"}) for p in squeeze]
    queue += [(f"listing-push|{p['exchange']}|{p['id']}|{p['symbol']}",
               sig_format_listing(p),
               {"symbol": p["symbol"], "price": None, "kind": "上币催化"})
              for p in listings]
    queue += golds                      # 仅干跑时有（真推走公告线程）
    for items, cap, keyfn, fmt, kind, tierfn in (
            (bursts, SIG_BURST_MAX,
             lambda p: f"burst|{p['symbol']}", sig_format_burst, "爆量异动",
             lambda p: sig_burst_tier(p)),
            (squats, SIG_SQUAT_MAX,
             lambda p: f"squat|{p['symbol']}|{p['dir']}|{p['ts']}",
             sig_format_squat, "下蹲再穿确认",
             lambda p: "强" if p["rvol"] >= 3 else "中"),
            (pins, SIG_PIN_MAX,
             lambda p: f"pin|{p['symbol']}|{p['tf']}|{p['dir']}|{p['ts']}",
             sig_format_pin, "长影线反转",
             lambda p: "强" if p["shadow_mult"] >= 4 else "中")):
        kept = 0                        # 每轮限量（去重的不占名额）
        for p in items:
            key = keyfn(p)
            if key in SIG_SENT: continue
            if kept >= cap: break
            kept += 1
            queue.append((key, fmt(p), {"symbol": p["symbol"],
                                        "price": p["price"], "kind": kind,
                                        "tier": tierfn(p),
                                        "score": p.get("score", 2)}))
    queue = sig_arbitrate(queue)
    sent = 0
    for item in queue:
        key, msg = item[0], item[1]
        payload = item[2] if len(item) > 2 else None
        legacy = key.rsplit("|", 1)[0]
        if key in SIG_SENT or (key.endswith("|confirm")
                               and legacy in SIG_SENT):
            sig_log(f"去重跳过 {key}"); continue
        if dry_run:
            sig_log(f"[dry-run] 会推:\n{msg}")
            _sig_push_log(key, msg, payload, dry_run=True); continue
        try:
            if sig_send_tg(token, chat_id, msg):
                SIG_SENT[key] = now; sent += 1; sig_log(f"已推 {key}")
                _sig_push_log(key, msg, payload)
                if payload and "extreme" in payload:  # 背离记失效位
                    SIG_SENT[f"divinv|{payload['symbol']}|"
                             f"{payload['dir']}"] = payload["extreme"]
            else:
                sig_log(f"TG 返回非 ok {key}")
        except Exception as e:
            sig_log(f"TG 推送失败 {key}: {e}")
    if not dry_run:
        _sig_save_state()
    return sent

def hourly(sym):
    """1h K线(320根≈13天)一次算多板块指标：量比/涨跌多周期/MA200/Fib/成本/稳步/深跌。"""
    try:
        rows = bn_get("/fapi/v1/klines", {"symbol": sym, "interval": "1h", "limit": "320"})
        if len(rows) < 260: return None
        o=[float(r[1]) for r in rows]; h=[float(r[2]) for r in rows]
        l=[float(r[3]) for r in rows]; c=[float(r[4]) for r in rows]
        qv=[float(r[7]) for r in rows]; v=[float(r[5]) for r in rows]
        price=c[-1]
        def chg(n): return round((price/c[-1-n]-1)*100,2) if len(c)>n and c[-1-n] else None
        # 量比：近24h成交额 / 前6个完整日均值（参考口径）
        last24=sum(qv[-24:]); prev=[sum(qv[-24*(i+1):-24*i]) for i in range(1,7)]
        vr=round(last24/(sum(prev)/6),2) if prev and sum(prev)>0 else None
        ma200_1h=sum(c[-200:])/200
        c4=c[3::4]  # 合成4h收盘
        ma200_4h=sum(c4[-200:])/200 if len(c4)>=200 else (sum(c4)/len(c4) if c4 else None)
        # ATR14(1h) 与 RSI14
        trs=[max(h[i]-l[i],abs(h[i]-c[i-1]),abs(l[i]-c[i-1])) for i in range(1,len(c))]
        atr=sum(trs[-14:])/14
        gains=[max(c[i]-c[i-1],0) for i in range(len(c)-14,len(c))]
        losses=[max(c[i-1]-c[i],0) for i in range(len(c)-14,len(c))]
        rsi=100-100/(1+(sum(gains)/14)/((sum(losses)/14) or 1e-12))
        # Fib：近240h波段高点及其前低点，61.8%回踩位
        seg_h=h[-240:]; hi_i=seg_h.index(max(seg_h)); hi=max(seg_h)
        lo=min(l[-240:-240+hi_i+1]) if hi_i>0 else min(l[-240:])
        rng=hi-lo; fib618=hi-rng*0.618 if rng>0 else None
        touches=sum(1 for x in l[-120:] if fib618 and abs(x/fib618-1)<0.01)
        # 成本：VWAP 24h / 7天(筹码成本代理)
        def vwap(n):
            pv=sum((h[i]+l[i]+c[i])/3*v[i] for i in range(len(c)-n,len(c)))
            vv=sum(v[-n:]); return pv/vv if vv else None
        vw24, vw7 = vwap(24), vwap(168)
        # 稳步上涨48h：涨幅/最大回撤/阳线占比
        seg=c[-48:]; peak=seg[0]; maxdd=0
        for x in seg:
            peak=max(peak,x); maxdd=min(maxdd,(x/peak-1)*100)
        yang=round(sum(1 for i in range(len(c)-48,len(c)) if c[i]>o[i])/48*100)
        hi_all=max(h); lo_all=min(l)
        return {"sym":disp(sym),"raw":sym,"price":price,"vr":vr,
            "chg1h":chg(1),"chg4h":chg(4),"chg48":chg(48),
            "d_ma200_1h":round((price/ma200_1h-1)*100,2),
            "d_ma200_4h":round((price/ma200_4h-1)*100,2) if ma200_4h else None,
            "ma200_1h":ma200_1h,"atr_pct":round(atr/price*100,2),"rsi":round(rsi,1),
            "fib618":fib618,"dist_fib":round((price/fib618-1)*100,2) if fib618 else None,
            "touches":touches,"swing_hi":hi,
            "vwap24":vw24,"dist_vwap":round((price/vw24-1)*100,2) if vw24 else None,
            "chip":vw7,"dist_chip":round((price/vw7-1)*100,2) if vw7 else None,
            "maxdd48":round(maxdd,2),"yang48":yang,
            "dist_hi":round((price/hi_all-1)*100,1),
            "dist_lo":round((price/lo_all-1)*100,1),
            "recent_lo":min(l[-6:]),"recent_hi":max(h[-6:]),
            "range_hi":max(h[-24:]),"range_lo":min(l[-24:])}
    except Exception:
        return None

def ignite_scan(sym):
    """15m 最近4根：巨量大实体穿越八线（复用sig_compute_lines）。"""
    try:
        ks=sig_fetch_klines(sym,"15m",limit=80,warmup=200)
        if len(ks)<220: return None
        closes=[k["c"] for k in ks]; lines=sig_compute_lines(closes)
        out=[]
        for i in range(len(ks)-5,len(ks)-1):
            vals=[lines[k][i] for k in SIG_ALL]
            if any(x is None for x in vals): continue
            body=(closes[i]/ks[i]["o"]-1)*100
            avgv=sum(k["vol"] for k in ks[i-20:i])/20
            volx=ks[i]["vol"]/avgv if avgv else 0
            if volx<3 or abs(body)<1.0: continue
            if body>0 and closes[i]>max(vals) and ks[i]["o"]<=max(vals):
                out.append({"sym":disp(sym),"raw":sym,"price":closes[-1],
                    "dir":"多","body":round(body,2),"volx":round(volx,1),
                    "bars_ago":len(ks)-2-i})
            elif body<0 and closes[i]<min(vals) and ks[i]["o"]>=min(vals):
                out.append({"sym":disp(sym),"raw":sym,"price":closes[-1],
                    "dir":"空","body":round(body,2),"volx":round(volx,1),
                    "bars_ago":len(ks)-2-i})
        return out or None
    except Exception:
        return None

def ma5m(sym):
    """精选终选：5m MA200距离/ATR/近3根极值，定结构止损。"""
    try:
        rows=bn_get("/fapi/v1/klines",{"symbol":sym,"interval":"5m","limit":"260"})
        c=[float(r[4]) for r in rows]; h=[float(r[2]) for r in rows]; l=[float(r[3]) for r in rows]
        if len(c)<210: return None
        ma=sum(c[-200:])/200
        trs=[max(h[i]-l[i],abs(h[i]-c[i-1]),abs(l[i]-c[i-1])) for i in range(1,len(c))]
        return {"ma200_5m":ma,"d5":round((c[-1]/ma-1)*100,2),
                "atr5":sum(trs[-14:])/14,"lo3":min(l[-4:-1]),"hi3":max(h[-4:-1])}
    except Exception:
        return None

def build():
    t0=time.time(); req0=[0]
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
    SIG_TICKS[:] = [{"raw": t["raw"], "vol": t["vol"], "chg": t["chg"],
                     "price": t["price"]}
                    for t in sorted(ticks, key=lambda x: x["vol"],
                                    reverse=True)]
    by_raw = {t["raw"]: t for t in ticks}
    btc_chg = by_raw.get("BTCUSDT",{}).get("chg",0) or 0
    # 候选池：成交额前60 + 涨幅前15 + 跌幅前10，去重≤80，只对池内拉K线/OI
    pool=[]
    for src in (sorted(ticks,key=lambda x:x["vol"],reverse=True)[:60],
                sorted(ticks,key=lambda x:x["chg"],reverse=True)[:25],
                sorted([t for t in ticks if 1<=t["chg"]<=30],key=lambda x:x["vol"],reverse=True)[60:95],
                sorted(ticks,key=lambda x:x["chg"])[:10]):
        for t in src:
            if t["raw"] not in pool: pool.append(t["raw"])
    pool=pool[:105]
    with ThreadPoolExecutor(3) as ex:
        ana=[r for r in ex.map(hourly,pool) if r]
        ois=[r for r in ex.map(oi_change,pool) if r]
    oi_map={o["raw"]:o for o in ois}
    for a in ana:
        t=by_raw.get(a["raw"],{})
        a["chg"]=t.get("chg"); a["vol"]=t.get("vol"); a["funding"]=t.get("funding")
        a["rs"]=round((a["chg"] or 0)-btc_chg,2)
        o=oi_map.get(a["raw"],{})
        a["oi"]=o.get("oi"); a["oi1h"]=o.get("oi1h"); a["oi6h"]=o.get("oi6h"); a["oi24h"]=o.get("oi24h")
        a["turnover"]=round(a["vol"]/a["oi"],2) if a.get("oi") else None
    A={a["raw"]:a for a in ana}
    SIG_OI_POOL[:] = [{"raw":a["raw"],"vol":a.get("vol"),"oi1h":a.get("oi1h"),
                       "oi":a.get("oi"),"funding_pct":a.get("funding")}
                      for a in ana]
    # ---- 今日精选：门槛+打分，最多2多1空，无合格空着 ----
    def long_score(a):
        if a["oi24h"] is None: return None
        if not (1<=(a["chg"] or 0)<=30): return None
        if (a["vr"] or 0)<2 or a["oi24h"]<10: return None
        if not (-2<=a["d_ma200_1h"]<=10): return None
        if (a["funding"] or 0)>=0.05: return None
        sc=(min(a["vr"],8)*10+min(a["oi24h"],80)*0.6+max(a["rs"],0)*2
            +(6-abs(a["d_ma200_1h"]-1.5))*3-(a["funding"] or 0)*100)
        return round(sc,1)
    cands=[]
    for a in ana:
        sc=long_score(a)
        if sc: a["score"]=sc; cands.append(a)
    cands.sort(key=lambda x:x["score"],reverse=True)
    picks=[]
    with ThreadPoolExecutor(3) as ex:
        m5=list(ex.map(ma5m,[a["raw"] for a in cands[:8]]))
    for a,m in zip(cands[:8],m5):
        if len([p for p in picks if p["side"]=="多"])>=2: break
        if not m or not (-0.3<=m["d5"]<=3.5): continue
        entry=a["price"]
        stop=min(m["ma200_5m"]*0.995, m["lo3"], entry-1.5*m["atr5"])
        risk=(entry/stop-1)*100
        if risk<=0 or risk>6: continue
        picks.append({"sym":a["sym"],"side":"多","price":entry,"entry":entry,
            "stop":stop,"target":entry+(entry-stop)*2,"risk":round(risk,2),"rr":2,
            "score":a["score"],
            "reason":f"量比{a['vr']}× · OI24h{a['oi24h']:+.0f}% · RS{a['rs']:+.1f}% · 距5mMA200{m['d5']:+.1f}% · 24h{a['chg']:+.1f}%",
            "risk_note":"费率转拥挤或跌回MA200下方失效" if (a["funding"] or 0)>0.02 else "量能/OI跟进中断则失效"})
    # 空头精选：48h领涨后转弱、跌破1h MA200、费率不极端负
    shorts=[a for a in ana if (a["chg48"] or 0)>=15 and (a["chg"] or 0)<0
            and a["d_ma200_1h"]<0 and (a["funding"] or 0)>-0.05]
    shorts.sort(key=lambda x:x["chg48"],reverse=True)
    if shorts:
        a=shorts[0]; entry=a["price"]
        stop=max(a["recent_hi"], entry*(1+1.5*a["atr_pct"]/100))
        risk=(stop/entry-1)*100
        if 0<risk<=6:
            picks.append({"sym":a["sym"],"side":"空","price":entry,"entry":entry,
                "stop":stop,"target":entry-(stop-entry)*2,"risk":round(risk,2),"rr":2,
                "score":round(a["chg48"],1),
                "reason":f"48h涨{a['chg48']:.0f}%后转跌 · 跌破1hMA200 {a['d_ma200_1h']:.1f}% · 24h{a['chg']:+.1f}%",
                "risk_note":"重新站上MA200或放量反抽失效"})
    # ---- 各板块 ----
    fib=sorted([a for a in ana if a["dist_fib"] is not None and abs(a["dist_fib"])<=3
                and a["d_ma200_4h"] is not None and a["d_ma200_4h"]>-5],
               key=lambda x:abs(x["dist_fib"]))[:20]
    costs=sorted([a for a in ana if a["dist_chip"] is not None],
                 key=lambda x:abs(x["dist_chip"]))[:20]
    for a in costs:
        a["tag"]="多头套牢" if a["dist_chip"]<-15 else ("获利盘厚" if a["dist_chip"]>15 else "成本附近")
    strong=sorted([a for a in ana if (a["vr"] or 0)>=4 and abs(a["chg1h"] or 0)>=1],
                  key=lambda x:x["vr"],reverse=True)[:15]
    fund_push=[]
    for a in ana:
        if a["oi24h"] is None or a["oi24h"]<15: continue
        sc=min(a["oi24h"],150)*0.4+max(a["rs"],0)*2+min(a["vr"] or 0,8)*5
        a2=dict(a); a2["fscore"]=round(sc,1)
        a2["tier"]="强" if sc>=60 else ("中" if sc>=35 else "弱")
        a2["stage"]="已回落" if (a["chg1h"] or 0)<-1 else "推进中"
        fund_push.append(a2)
    fund_push=sorted(fund_push,key=lambda x:x["fscore"],reverse=True)[:20]
    oi_lead=sorted([a for a in ana if (a["oi6h"] or 0)>=8 and (a["oi6h"] or 0)>(a["chg4h"] or 0)*2],
                   key=lambda x:x["oi6h"],reverse=True)[:20]
    with ThreadPoolExecutor(3) as ex:
        ign=[r for r in ex.map(ignite_scan,[t["raw"] for t in
             sorted(ticks,key=lambda x:x["vol"],reverse=True)[:40]]) if r]
    ign=[x for sub in ign for x in sub]
    for x in ign:
        a=A.get(x["raw"],{}); x["chg"]=a.get("chg"); x["vol"]=a.get("vol")
    ign_up=sorted([x for x in ign if x["dir"]=="多"],key=lambda x:x["volx"],reverse=True)[:15]
    ign_dn=sorted([x for x in ign if x["dir"]=="空"],key=lambda x:x["volx"],reverse=True)[:15]
    turnover=sorted([a for a in ana if (a["turnover"] or 0)>=1.5],
                    key=lambda x:x["turnover"],reverse=True)[:20]
    yidong=sorted([a for a in ana if (a["vr"] or 0)>=2.5 and (a["oi24h"] or 0)>=3],
                  key=lambda x:x["vr"],reverse=True)[:20]
    for a in yidong: a["stage"]="抬升中" if (a["chg1h"] or 0)>=0 else "已回落"
    deep=sorted([a for a in ana if a["dist_hi"]<=-60],
                key=lambda x:(x["oi24h"] or -99),reverse=True)[:15]
    watch=[]
    for s in ("BTCUSDT","ETHUSDT"):
        a=A.get(s)
        if a:
            a=dict(a); a["state"]="震荡" if abs(a["chg"] or 0)<2 else ("偏强" if a["chg"]>0 else "偏弱")
            a["range_pos"]=round((a["price"]-a["range_lo"])/max(a["range_hi"]-a["range_lo"],1e-12)*100,1)
            watch.append(a)
    ma_board=sorted(ana,key=lambda x:x["vol"] or 0,reverse=True)[:25]
    steady=sorted([a for a in ana if (a["chg48"] or 0)>=10 and a["maxdd48"]>=-8
                   and a["d_ma200_1h"]>0],key=lambda x:x["chg48"],reverse=True)[:15]
    burst=[]
    for a in ana:
        if a["d_ma200_4h"] is None: continue
        side=None
        if a["d_ma200_4h"]>0 and a["rsi"]>=55 and (a["oi6h"] or 0)>=3: side="多"
        elif a["d_ma200_4h"]<0 and a["rsi"]<=45 and (a["oi6h"] or 0)>=3: side="空"
        if side:
            a2=dict(a); a2["side"]=side
            a2["reason"]=f"{'多头偏多' if side=='多' else '空头偏空'} / RSI{a['rsi']:.0f} / OI6h{a['oi6h']:+.1f}%"
            burst.append(a2)
    burst=sorted(burst,key=lambda x:abs(x["oi6h"] or 0),reverse=True)[:15]
    stampede=sorted([a for a in ana if ((a["funding"] or 0)>=0.05 and (a["oi1h"] or 0)<=-2)
                     or ((a["funding"] or 0)<=-0.05 and (a["oi1h"] or 0)<=-2)],
                    key=lambda x:abs(x["funding"] or 0),reverse=True)[:15]
    for a in stampede:
        a["tag"]="多头拥挤减仓" if a["funding"]>0 else "空头拥挤减仓"
    # 三榜共振：精选/资金推动/异动/起爆 至少两榜
    boards_of={}
    for name,rows in (("今日精选",picks),("资金推动",fund_push),("异动榜",yidong),
                      ("刚起爆",ign_up),("刚向下起爆",ign_dn)):
        for r in rows: boards_of.setdefault(r["sym"],[]).append(name)
    resonance=[]
    for sym,bs in boards_of.items():
        if len(bs)>=2:
            a=next((x for x in ana if x["sym"]==sym),{})
            resonance.append({"sym":sym,"boards":"/".join(bs),"count":len(bs),
                              "price":a.get("price"),"chg":a.get("chg"),"vr":a.get("vr")})
    resonance.sort(key=lambda x:x["count"],reverse=True)
    up=sum(1 for t in ticks if t["chg"]>0)
    hottest=max(ticks,key=lambda x:x["chg"]) if ticks else None
    def clean(rows):
        out=[]
        for r in rows:
            r=dict(r); r.pop("raw",None); out.append(r)
        return out
    return {"ts":int(time.time()),"count":len(ticks),"gold":gold(),
        "build_secs":round(time.time()-t0,1),
        "up_pct":round(up/len(ticks)*100,1) if ticks else 0,
        "movers":sum(1 for t in ticks if abs(t["chg"])>=3),
        "hottest":clean([hottest])[0] if hottest else None,
        "picks":clean(picks),"fib":clean(fib),"costs":clean(costs),
        "strong":clean(strong),"fund_push":clean(fund_push),
        "oi_lead":clean(oi_lead),"ign_up":clean(ign_up),"ign_dn":clean(ign_dn),
        "turnover":clean(turnover),"yidong":clean(yidong),"deep":clean(deep),
        "watch":clean(watch),"ma_board":clean(ma_board),
        "steady":clean(steady),"burst":clean(burst),
        "stampede":clean(stampede),"resonance":clean(resonance)}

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
 <div class=foot>口径：币安 USDT 永续公开行情，成交额 ≥ $2M 入池；八线 = MA(20,60,200)+EMA(9,20,60,122,200)，4h 计算。数据每 15 分钟后台刷新，页面只读缓存。点表头排序，搜索框过滤当前页所有表格。量比=近24h成交额/前6日均值。精选含入场/止损/2R目标为计划参考,不构成交易建议。跨所对照与纳指期货数据源未接,暂缺。</div>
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
 if(d.err&&!d.picks){document.getElementById('meta').textContent='首次抓取中…';
  document.getElementById('summary').textContent='首次抓取公开行情约需 1 分钟，页面会自动重试。';
  setTimeout(load,15000);return}
 const all=d.watch||[],up=Math.round((d.up_pct||0)/100*(d.count||0));
 const btc=all.find(t=>t.sym=='BTC');
 const top=(d.picks||[])[0];
 document.getElementById('meta').innerHTML=
  `更新 <b>${new Date(d.ts*1000).toLocaleString()}</b><br>覆盖 <b>${d.count}</b> 个永续 · 15 分钟刷新`;
 const kpi=(k,v,s,c)=>`<div class=kpi><div class=k>${k}</div><div class="v ${c||''}">${v}</div><div class=s>${s}</div></div>`;
 document.getElementById('kpis').innerHTML=
  kpi('覆盖永续',d.count,'成交额 ≥ $2M 入池')+
  kpi('上涨占比',(d.up_pct??'—')+'%','异动(|24h|≥3%) '+(d.movers??'—')+' 个',(d.up_pct||0)>=50?'up':'dn')+
  kpi('今日精选',(d.picks||[]).length+' 个',top?(top.sym+' '+top.side+' · '+top.score+' 分'):'无合格不硬凑','yl')+
  kpi('资金推动',(d.fund_push||[]).length+' 个','OI24h≥15% 且相对强度靠前')+
  kpi('伦敦金 XAU',d.gold?'$'+fmt(d.gold.price,1):'—',btc?('BTC $'+fmt(btc.price,0)+' · '+pct(btc.chg)):'BTC —');
 document.getElementById('summary').innerHTML=
  `<b>市场摘要</b>　上涨占比 <b>${d.up_pct??'—'}%</b>`+
  (btc?`，BTC 24h <b class="${cls(btc.chg)}">${pct(btc.chg)}</b>`:'')+
  (d.hottest?`；今日最猛 <b>${d.hottest.sym}</b> <b class=up>${pct(d.hottest.chg)}</b>`:'')+
  `；精选 <b>${(d.picks||[]).length}</b> 个，资金推动 <b>${(d.fund_push||[]).length}</b> 个，刚起爆 <b>${(d.ign_up||[]).length}</b> / 向下 <b>${(d.ign_dn||[]).length}</b>，踩踏预警 <b>${(d.stampede||[]).length}</b> 个。先看精选与三榜共振，其余板块作验证与观察。`;
 const B=[
  ['picks','今日精选','门槛:量比>2、OI24h>10%、距5mMA200 -0.3~3.5%、24h涨1~30%、费率不拥挤;打分取最多2多+1空,无合格空着。止损取MA200破0.5%/近3根5m极值/1.5ATR最保守者,目标2R,止损>6%剔除',d.picks,[S,['方向','side',0,v=>v],P,['入场','entry',0,null,6],['止损','stop',0,null,6],['目标2R','target',0,null,6],['风险%','risk'],['分','score'],['理由','reason',0,v=>v||'—'],['主要风险','risk_note',0,v=>v||'—']]],
  ['res','三榜共振','同时出现在精选/资金推动/异动/刚起爆中至少两榜',d.resonance,[S,['上榜数','count'],['板块','boards',0,v=>v],P,CH,['量比','vr']]],
  ['fib','61.8%回踩支撑','近240h波段高低点Fib61.8%位±3%内,且4h MA200上方不深(>-5%),趋势未坏才入榜',d.fib,[S,P,['61.8%位','fib618',0,null,6],['距Fib%','dist_fib',1,v=>pct(v)],['触碰次数','touches'],['距4hMA200%','d_ma200_4h',1,v=>pct(v)],CH]],
  ['cost','主力成本','筹码成本=7天VWAP,附24h VWAP;现价远低于成本=套牢盘重,远高于=获利盘厚',d.costs,[S,P,['筹码成本','chip',0,null,6],['距成本%','dist_chip',1,v=>pct(v)],['24hVWAP','vwap24',0,null,6],['量比','vr'],['OI24h%','oi24h',1,v=>pct(v)],['标签','tag',0,v=>v]]],
  ['strong','强信号','量比≥4且1h涨跌≥1%:量能突然爆发',d.strong,[S,P,CH,['1h%','chg1h',1,v=>pct(v)],['量比','vr'],V]],
  ['fp2','资金推动','OI24h≥15%,按OI增幅/相对BTC强度/量比打分分强中弱',d.fund_push,[S,P,CH,['OI24h%','oi24h',1,v=>pct(v)],['RS%','rs',1,v=>pct(v)],F,['量比','vr'],['分','fscore'],['档','tier',0,v=>v],['阶段','stage',0,v=>v]]],
  ['oil','OI领先启动','OI 6h增幅≥8%且领先价格4h涨幅2倍以上:资金先进场',d.oi_lead,[S,P,CH,['4h%','chg4h',1,v=>pct(v)],['OI1h%','oi1h',1,v=>pct(v)],['OI6h%','oi6h',1,v=>pct(v)],['量比','vr'],V]],
  ['ignu','刚起爆','15m最近4根内巨量(≥3x)大阳线穿越全部八线',d.ign_up,[S,P,CH,['实体%','body',1,v=>pct(v)],['量倍','volx'],['几根前','bars_ago'],V]],
  ['ignd','刚向下起爆','15m最近4根内巨量大阴线跌破全部八线',d.ign_dn,[S,P,CH,['实体%','body',1,v=>pct(v)],['量倍','volx'],['几根前','bars_ago'],V]],
  ['turn','天量换手','24h成交额/OI≥1.5:筹码一天换手一遍半以上,波动与反转风险都大',d.turnover,[S,['换手倍','turnover'],V,CH,['量比','vr']]],
  ['yd','异动榜','量比≥2.5且OI24h≥3%:量与持仓同动',d.yidong,[S,P,['量比','vr'],['OI24h%','oi24h',1,v=>pct(v)],['RS%','rs',1,v=>pct(v)],CH,V,['阶段','stage',0,v=>v]]],
  ['deep','深跌临界','距近13天高点回撤≥60%,按OI回流排序;观察名单不是抄底信号',d.deep,[S,P,['距高点%','dist_hi',1,v=>pct(v)],['距低点%','dist_lo',1,v=>pct(v)],CH,['量比','vr'],['OI6h%','oi6h',1,v=>pct(v)],['OI24h%','oi24h',1,v=>pct(v)]]],
  ['watch','大盘盯盘','BTC/ETH 多周期涨跌、OI、费率与24h区间位置',d.watch,[S,P,CH,['4h%','chg4h',1,v=>pct(v)],['1h%','chg1h',1,v=>pct(v)],['OI6h%','oi6h',1,v=>pct(v)],['OI24h%','oi24h',1,v=>pct(v)],F,['区间位置%','range_pos'],['状态','state',0,v=>v]]],
  ['ma','多周期MA200','成交额前25距1h/4h MA200位置,正=上方负=下方',d.ma_board,[S,P,['1h MA200%','d_ma200_1h',1,v=>pct(v)],['4h MA200%','d_ma200_4h',1,v=>pct(v)],CH,['RSI','rsi']]],
  ['steady','稳步上涨','48h涨≥10%、最大回撤≤8%、站上1hMA200:慢牛不深调',d.steady,[S,P,CH,['48h%','chg48',1,v=>pct(v)],['48h最大回撤%','maxdd48',1,v=>pct(v)],['阳线占比%','yang48'],V]],
  ['burst','爆发候选','4h MA200定方向+RSI顺势+OI6h≥3%,候选清单不是入场信号',d.burst,[S,['方向','side',0,v=>v],P,['距4hMA200%','d_ma200_4h',1,v=>pct(v)],['RSI','rsi'],['OI6h%','oi6h',1,v=>pct(v)],CH,['量比','vr'],['理由','reason',0,v=>v]]],
  ['stamp','踩踏预警','费率极端(|费率|≥0.05%)且OI 1h开始减仓:拥挤一侧挤仓风险',d.stampede,[S,P,F,['OI1h%','oi1h',1,v=>pct(v)],CH,['标签','tag',0,v=>v]]]];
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
    threading.Thread(target=listing_poller, daemon=True).start()
    port = int(os.environ.get("PORT", "8080"))
    print(f"market-radar on :{port}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), H).serve_forever()
