#!/usr/bin/env python3
"""币安雷达（Render 版）：stdlib only，免 key，走 www.binance.com 代理 fapi。
板块：涨幅榜 / OI异动 / 资金费率 / 八线起爆候选。数据缓存 15 分钟，后台刷新。
"""
import json, os, threading, time, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BN = "https://www.binance.com"
UA = {"User-Agent": "market-radar/1.0"}
EXCLUDE = {"USDC","DAI","FDUSD","USDE","USD1","TUSD","FRAX","USDP","GUSD","BUSD",
           "DOLA","UST","USTC","LUSD","PYUSD","EURC","USDD","PAXG","XAUT"}
CACHE = {"ts": 0, "data": None, "err": None}
LOCK = threading.Lock()

def bn_get(path, params=None):
    url = BN + path
    if params: url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=20) as r:
        d = json.load(r)
    if isinstance(d, dict) and "code" in d:
        raise RuntimeError(f"{path} {d['code']}: {d.get('msg')}")
    return d

def disp(s):
    b = s[:-4] if s.endswith("USDT") else s
    return b[4:] if b.startswith("1000") else b

def ema(vals, n):
    k = 2/(n+1); out = vals[0]
    for v in vals[1:]: out = v*k + out*(1-k)
    return out

def ignition(sym):
    """八线粘合+穿越：返回 dict 或 None。4h, 260根。"""
    try:
        rows = bn_get("/fapi/v1/klines", {"symbol": sym, "interval": "4h", "limit": "260"})
        closes = [float(r[4]) for r in rows]
        if len(closes) < 210: return None
        def lines(cs):
            return [sum(cs[-n:])/n for n in (20,60,200)] + [ema(cs[-300:], n) for n in (9,20,60,122,200)]
        cur, prev = lines(closes), lines(closes[:-1])
        price, pprice = closes[-1], closes[-2]
        spread = (max(cur)-min(cur))/price*100
        pspread = (max(prev)-min(prev))/pprice*100
        state = None
        if price > max(cur) and pprice <= max(prev): state = "向上穿越"
        elif price < min(cur) and pprice >= min(prev): state = "向下穿越"
        elif spread < 2.0: state = "粘合中"
        if not state: return None
        return {"sym": disp(sym), "price": price, "spread": round(spread,2),
                "pspread": round(pspread,2), "state": state}
    except Exception:
        return None

def oi_change(sym):
    try:
        rows = bn_get("/futures/data/openInterestHist",
                      {"symbol": sym, "period": "1h", "limit": "25"})
        if len(rows) < 2: return None
        cur = float(rows[-1]["sumOpenInterestValue"])
        h1 = float(rows[-2]["sumOpenInterestValue"])
        h24 = float(rows[0]["sumOpenInterestValue"])
        return {"sym": disp(sym), "oi": cur,
                "oi1h": round((cur/h1-1)*100,2) if h1 else None,
                "oi24h": round((cur/h24-1)*100,2) if h24 else None}
    except Exception:
        return None

def build():
    info = bn_get("/fapi/v1/exchangeInfo")
    perps = {s["symbol"] for s in info["symbols"]
             if s.get("contractType")=="PERPETUAL" and s.get("status")=="TRADING"
             and s.get("marginAsset")=="USDT"}
    ticks = []
    for t in bn_get("/fapi/v1/ticker/24hr"):
        s = t.get("symbol","")
        if s not in perps: continue
        base = s[:-4]
        if base in EXCLUDE: continue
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
    gainers = sorted(ticks, key=lambda x: x["chg"], reverse=True)[:30]
    losers = sorted(ticks, key=lambda x: x["chg"])[:15]
    fund_hi = sorted(ticks, key=lambda x: x["funding"], reverse=True)[:15]
    fund_lo = sorted(ticks, key=lambda x: x["funding"])[:15]
    pool = sorted(ticks, key=lambda x: x["vol"], reverse=True)[:60]
    with ThreadPoolExecutor(12) as ex:
        ign = [r for r in ex.map(ignition, [t["raw"] for t in pool]) if r]
        ois = [r for r in ex.map(oi_change, [t["raw"] for t in pool[:40]]) if r]
    chg_map = {t["sym"]: t["chg"] for t in ticks}
    for o in ois: o["chg"] = chg_map.get(o["sym"])
    ign.sort(key=lambda x: x["spread"])
    ois.sort(key=lambda x: abs(x["oi24h"] or 0), reverse=True)
    for t in ticks: t.pop("raw", None)
    return {"ts": int(time.time()), "count": len(ticks),
            "gainers": gainers, "losers": losers,
            "fund_hi": fund_hi, "fund_lo": fund_lo,
            "ignition": ign[:30], "oi": ois[:30],
            "all": sorted(ticks, key=lambda x: x["vol"], reverse=True)[:100]}

def refresh():
    try:
        d = build()
        with LOCK: CACHE.update(ts=time.time(), data=d, err=None)
    except Exception as e:
        with LOCK: CACHE["err"] = str(e)

def refresher():
    while True:
        refresh(); time.sleep(900)

PAGE = """<!doctype html><html lang=zh><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>币安雷达</title><style>
body{background:#0b0e14;color:#e6e6e6;font-family:system-ui,sans-serif;margin:0;padding:12px}
h1{font-size:20px}h2{font-size:16px;margin:20px 0 8px;color:#f0b90b}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{padding:6px 8px;text-align:right;border-bottom:1px solid #222;white-space:nowrap}
th{cursor:pointer;color:#9aa4b2}td:first-child,th:first-child{text-align:left;position:sticky;left:0;background:#0b0e14}
.wrap{overflow-x:auto}.up{color:#16c784}.dn{color:#ea3943}#meta{color:#9aa4b2;font-size:12px}
button{background:#f0b90b;border:0;padding:8px 14px;border-radius:8px;font-weight:600}
</style></head><body><h1>币安雷达</h1><div id=meta>加载中…</div>
<button onclick="load()">刷新</button><div id=app></div>
<script>
const fmt=(v,d=2)=>v==null?'—':Number(v).toLocaleString(undefined,{maximumFractionDigits:d});
const cls=v=>v>0?'up':v<0?'dn':'';
function table(title,rows,cols){if(!rows.length)return'';
 let h=`<h2>${title}</h2><div class=wrap><table><thead><tr>`+
 cols.map((c,i)=>`<th onclick="sortT(this,${i})">${c[0]}</th>`).join('')+'</tr></thead><tbody>';
 for(const r of rows)h+='<tr>'+cols.map(c=>{let v=r[c[1]];
   return `<td class="${c[2]?cls(v):''}">${c[3]?c[3](v):fmt(v,c[4]??2)}</td>`}).join('')+'</tr>';
 return h+'</tbody></table></div>'}
function sortT(th,i){const tb=th.closest('table').tBodies[0];
 const rows=[...tb.rows];const dir=th.dataset.d=th.dataset.d=='1'?-1:1;
 rows.sort((a,b)=>{let x=a.cells[i].innerText.replace(/[^0-9.\\-]/g,''),y=b.cells[i].innerText.replace(/[^0-9.\\-]/g,'');
  return (parseFloat(x)-parseFloat(y)||a.cells[i].innerText.localeCompare(b.cells[i].innerText))*dir});
 rows.forEach(r=>tb.appendChild(r))}
const C=[['币','sym',0,v=>v],['价格','price',0,null,6],['24h%','chg',1],['成交额$M','vol',0,v=>fmt(v/1e6,1)],['费率%','funding',1,null,4]];
async function load(){document.getElementById('meta').textContent='刷新中…';
 const d=await(await fetch('/api/data')).json();
 if(d.err&&!d.gainers){document.getElementById('meta').textContent='数据错误: '+d.err;return}
 document.getElementById('meta').textContent=`${d.count} 个永续 · 更新 ${new Date(d.ts*1000).toLocaleString()} · 点表头排序`;
 document.getElementById('app').innerHTML=
  table('涨幅榜',d.gainers,C)+table('跌幅榜',d.losers,C)+
  table('八线起爆候选（4h）',d.ignition,[['币','sym',0,v=>v],['价格','price',0,null,6],['八线极差%','spread'],['状态','state',0,v=>v]])+
  table('OI异动（24h）',d.oi,[['币','sym',0,v=>v],['OI$M','oi',0,v=>fmt(v/1e6,1)],['OI 1h%','oi1h',1],['OI 24h%','oi24h',1],['24h%','chg',1]])+
  table('资金费率最高',d.fund_hi,C)+table('资金费率最低',d.fund_lo,C)+
  table('成交额Top100',d.all,C)}
load();setInterval(load,900000);
</script></body></html>"""

class H(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/api/data"):
            if not CACHE["data"] or time.time()-CACHE["ts"] > 900:
                refresh()
            body = json.dumps(CACHE["data"] or {"err": CACHE["err"]}).encode()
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
