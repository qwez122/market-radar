#!/usr/bin/env python3
"""币安雷达（外站版）：stdlib only，免 key，走 www.binance.com 代理 fapi。
板块：涨/跌幅、共振强档、八线起爆、挤压候选、RVOL爆量、Fib回踩、
成本位、OI异动、偷偷加仓、多空比极端、费率极端/分位、黄金XAU、成交额。
缓存 15 分钟，后台刷新。扫描输出不含止盈参考位。
"""
import bisect, json, math, os, threading, time, urllib.parse, urllib.request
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
body{background:#0b0e14;color:#e6e6e6;font-family:system-ui,sans-serif;max-width:1600px;margin:0 auto;padding:12px}
h1{font-size:20px}h2{font-size:16px;margin:20px 0 8px;color:#f0b90b}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{padding:6px 8px;text-align:right;border-bottom:1px solid #222;white-space:nowrap}
th{cursor:pointer;color:#9aa4b2}td:first-child,th:first-child{text-align:left;position:sticky;left:0;background:#0b0e14}
.wrap{overflow-x:auto}.up{color:#16c784}.dn{color:#ea3943}#meta{color:#9aa4b2;font-size:12px}
button{background:#f0b90b;border:0;padding:8px 14px;border-radius:8px;font-weight:600}
nav a{color:#f0b90b;margin-right:10px;font-size:13px;line-height:2}
@media(min-width:1100px){#app{display:grid;grid-template-columns:1fr 1fr;gap:0 28px}}</style></head><body><h1>币安雷达</h1><div id=meta>加载中…</div>
<nav id=nav></nav><button onclick="load()">刷新</button><div id=app></div>
<script>
const fmt=(v,d=2)=>v==null?'—':Number(v).toLocaleString(undefined,{maximumFractionDigits:d});
const cls=v=>v>0?'up':v<0?'dn':'';
function table(id,title,rows,cols){if(!rows||!rows.length)return'';
 let h=`<h2 id="${id}">${title}</h2><div class=wrap><table><thead><tr>`+
 cols.map((c,i)=>`<th onclick="sortT(this,${i})">${c[0]}</th>`).join('')+'</tr></thead><tbody>';
 for(const r of rows)h+='<tr>'+cols.map(c=>{let v=r[c[1]];
   return `<td class="${c[2]?cls(v):''}">${c[3]?c[3](v):fmt(v,c[4]??2)}</td>`}).join('')+'</tr>';
 return h+'</tbody></table></div>'}
function sortT(th,i){const tb=th.closest('table').tBodies[0];
 const rows=[...tb.rows];const dir=th.dataset.d=th.dataset.d=='1'?-1:1;
 rows.sort((a,b)=>{let x=a.cells[i].innerText.replace(/[^0-9.\\-]/g,''),y=b.cells[i].innerText.replace(/[^0-9.\\-]/g,'');
  return (parseFloat(x)-parseFloat(y)||a.cells[i].innerText.localeCompare(b.cells[i].innerText))*dir});
 rows.forEach(r=>tb.appendChild(r))}
const S=['币','sym',0,v=>v],P=['价格','price',0,null,6],CH=['24h%','chg',1],
 V=['成交额$M','vol',0,v=>fmt(v/1e6,1)],F=['费率%','funding',1,null,4];
const C=[S,P,CH,V,F];
async function load(){document.getElementById('meta').textContent='刷新中…';
 const d=await(await fetch('/api/data')).json();
 if(d.err&&!d.gainers){document.getElementById('meta').textContent='首次抓取中，约1分钟后自动重试…';setTimeout(load,15000);return}
 const g=d.gold?` · 伦敦金 XAU $${fmt(d.gold.price,1)}`:'';
 document.getElementById('meta').textContent=`${d.count} 个永续${g} · 更新 ${new Date(d.ts*1000).toLocaleString()} · 点表头排序`;
 const B=[
  ['res','共振强档（多信号叠加）',d.resonance,[S,['分','score'],CH,['OI24h%','oi24h',1],['RVOL','rvol'],F,['信号','tags',0,v=>v]]],
  ['gain','涨幅榜',d.gainers,C],['lose','跌幅榜',d.losers,C],
  ['ign','八线起爆候选（4h）',d.ignition,[S,P,['八线极差%','spread'],['状态','state',0,v=>v],CH]],
  ['sq','挤压候选（BB压缩/粘合）',d.squeeze,[S,P,['BB分位%','bb_pct'],['扩张','bb_exp',0,v=>v?'是':'否'],['八线极差%','spread'],CH]],
  ['rv','RVOL爆量（4h）',d.rvol,[S,P,['RVOL','rvol'],CH,V]],
  ['fib','Fib回踩（近61.8%位）',d.fib,[S,P,['61.8%位','fib618',0,null,6],['波段位置%','fib_pos'],CH]],
  ['cost','成本位附近（30天VWAP±3%）',d.cost,[S,P,['VWAP','vwap',0,null,6],['距VWAP%','vwap_dist',1],['距MA200%','ma200_dist',1],CH]],
  ['oi','OI异动（24h）',d.oi,[S,['OI$M','oi',0,v=>fmt(v/1e6,1)],['OI 1h%','oi1h',1],['OI 6h%','oi6h',1],['OI 24h%','oi24h',1],CH]],
  ['st','偷偷加仓（OI涨价不动）',d.stealth,[S,['OI$M','oi',0,v=>fmt(v/1e6,1)],['OI 24h%','oi24h',1],CH]],
  ['ls','多空比极端（全网多头%）',d.ls,[S,['多头%','long_pct'],CH]],
  ['fp','费率90天分位（高=多头拥挤）',d.fund_pct,[S,F,['分位%','pct90'],['24h斜率','slope24',1,null,4],CH]],
  ['fh','资金费率最高',d.fund_hi,C],['fl','资金费率最低',d.fund_lo,C],
  ['all','成交额Top100',d.all,C]];
 document.getElementById('nav').innerHTML=B.filter(b=>b[2]&&b[2].length)
  .map(b=>`<a href="#${b[0]}">${b[1].split('（')[0]}</a>`).join('');
 document.getElementById('app').innerHTML=B.map(b=>table(b[0],b[1],b[2],b[3])).join('')}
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
    threading.Thread(target=refresher, daemon=True).start()
    port = int(os.environ.get("PORT", "8080"))
    print(f"market-radar on :{port}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), H).serve_forever()
