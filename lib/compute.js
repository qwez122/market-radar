import { binanceJson, fetchJson, mapPool, getBinanceHost, getBinanceBanUntil, isBinanceBanned } from "./http.js";
import { loadMarketCacheKeys, loadMarketCacheLike, saveMarketCache, saveScanState } from "./store.js";
import { computeGainersForecast } from "./gainers.js";
import { buildNegFundingRise, loadCoinGlassFundingBoard } from "./coinglass.js";
import {
  atr,
  distMa200,
  ema,
  klineParts,
  lastCross,
  maxDrawdown,
  num,
  pct,
  resample,
  rsi,
  shanghaiNow,
  sma,
} from "./indicators.js";

const MAJORS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "BNBUSDT", "DOGEUSDT", "ZECUSDT", "PAXGUSDT"];
const klineCache = globalThis.__RADAR_KLINE_CACHE__ || new Map();
const oiCache = globalThis.__RADAR_OI_CACHE__ || new Map();
const ratioCache = globalThis.__RADAR_RATIO_CACHE__ || new Map();
globalThis.__RADAR_KLINE_CACHE__ = klineCache;
globalThis.__RADAR_OI_CACHE__ = oiCache;
globalThis.__RADAR_RATIO_CACHE__ = ratioCache;

const RESUME_MS = 6 * 60 * 60 * 1000;
const DAILY_TTL = 30 * 60 * 1000;
const OI_TTL = 12 * 60 * 1000;
const BULK_REFRESH_MS = 5 * 60 * 1000;

function throwIfBanned() {
  if (!isBinanceBanned()) return;
  const err = new Error(`Binance IP banned until ${new Date(getBinanceBanUntil()).toISOString()}`);
  err.status = 418;
  throw err;
}

function rethrowIfBanned(err) {
  if (err?.status === 418 || isBinanceBanned()) throw err?.status === 418 ? err : Object.assign(new Error(`Binance IP banned until ${new Date(getBinanceBanUntil()).toISOString()}`), { status: 418 });
}

function cacheGet(map, key, ttlMs) {
  const hit = map.get(key);
  if (hit && Date.now() - hit.ts < ttlMs) return hit.data;
  return null;
}

function cacheAge(map, key) {
  const hit = map.get(key);
  return hit ? Date.now() - hit.ts : Infinity;
}

function hourlyKlines(symbol) {
  return cacheGet(klineCache, `${symbol}|1h|250`, RESUME_MS)
    || cacheGet(klineCache, `${symbol}|1h|30`, RESUME_MS)
    || null;
}

function attachGainers(snapshot, rows) {
  if (!snapshot || !Array.isArray(rows) || !rows.length) return snapshot;
  const forecast = computeGainersForecast({
    rows,
    hourlyOf: hourlyKlines,
    previous: snapshot.gainersForecast || null,
  });
  return forecast ? { ...snapshot, gainersForecast: forecast } : snapshot;
}

function rowsWithBinanceFunding(rows, premMap) {
  if (!premMap) return rows || [];
  return (rows || []).map((row) => {
    if (row.funding8h != null) return row;
    const rate = num(premMap.get(row.symbol)?.lastFundingRate);
    return { ...row, funding8h: rate != null ? rate * 100 : null };
  });
}

const negFundingMemo = globalThis.__RADAR_NEG_FUNDING__ || { at: 0, fields: null, inflight: null };
globalThis.__RADAR_NEG_FUNDING__ = negFundingMemo;

function applyNegFundingRise(snapshot) {
  if (!snapshot || !negFundingMemo.fields) return snapshot;
  const gaps = [...(snapshot.gaps || [])].filter((g) => !String(g).startsWith("负费率上涨"));
  if (negFundingMemo.fields.gap) gaps.push(negFundingMemo.fields.gap);
  return { ...snapshot, ...negFundingMemo.fields.snapshot, gaps };
}

async function refreshNegFundingRise(rows, premMap) {
  if (negFundingMemo.inflight) return negFundingMemo.inflight;
  negFundingMemo.inflight = (async () => {
    try {
      const board = await loadCoinGlassFundingBoard();
      const list = buildNegFundingRise(rowsWithBinanceFunding(rows, premMap), board);
      const note = board.marketError
        ? `CoinGlass 24h 涨跌幅暂不可用，价格上涨改用币安 24h 涨跌幅。${board.marketError}`
        : "资金费率取 CoinGlass 上币安 USDT 永续；价格上涨看 CoinGlass 24h 涨跌幅，缺了再用币安 24h。";
      const gap = board.error
        ? `负费率上涨：CoinGlass 刷新失败，仍显示上一轮。${board.error}`
        : board.marketError
          ? `负费率上涨：${board.marketError}`
          : null;
      negFundingMemo.fields = {
        gap,
        snapshot: {
          negFundingRise: list,
          negFundingRiseError: board.error || null,
          negFundingRiseUpdatedAt: shanghaiNow(new Date(board.updatedAtMs || Date.now())),
          negFundingRiseNote: note,
        },
      };
      negFundingMemo.at = Date.now();
      return negFundingMemo.fields;
    } catch (err) {
      const message = err?.message || String(err);
      if (!negFundingMemo.fields) {
        negFundingMemo.fields = {
          gap: `负费率上涨：CoinGlass 暂不可用。${message}`,
          snapshot: {
            negFundingRise: [],
            negFundingRiseError: message,
            negFundingRiseUpdatedAt: null,
            negFundingRiseNote: "资金费率取 CoinGlass 上币安 USDT 永续；价格上涨看 24h 涨跌幅。",
          },
        };
        negFundingMemo.at = Date.now();
      }
      return negFundingMemo.fields;
    } finally {
      negFundingMemo.inflight = null;
    }
  })();
  return negFundingMemo.inflight;
}

function cacheSet(map, key, data) {
  map.set(key, { ts: Date.now(), data });
}

function payloadOf(value) {
  if (typeof value === "string") {
    try {
      return JSON.parse(value);
    } catch {
      return null;
    }
  }
  return value;
}

function ingestCacheRows(rows) {
  let loaded = 0;
  for (const row of rows || []) {
    const payload = payloadOf(row.payload);
    const ts = Number(row.ts) || 0;
    if (!payload || !ts) continue;
    const key = String(row.cache_key || "");
    const map = key.startsWith("k|") ? klineCache : key.startsWith("o|") ? oiCache : key.startsWith("r|") ? ratioCache : null;
    if (!map) continue;
    const short = key.slice(2);
    const prev = map.get(short);
    if (!prev || prev.ts < ts) map.set(short, { ts, data: payload });
    loaded += 1;
  }
  return loaded;
}

async function warmCacheLike(pattern) {
  try {
    const rows = await loadMarketCacheLike(pattern, Date.now() - RESUME_MS);
    return ingestCacheRows(rows);
  } catch {
    return 0;
  }
}

async function warmCacheKeys(keys) {
  try {
    const missing = (keys || []).filter((key) => {
      const short = String(key || "").slice(2);
      if (!short) return false;
      if (String(key).startsWith("k|")) return !klineCache.has(short);
      if (String(key).startsWith("o|")) return !oiCache.has(short);
      if (String(key).startsWith("r|")) return !ratioCache.has(short);
      return true;
    });
    if (!missing.length) return 0;
    const rows = await loadMarketCacheKeys(missing);
    return ingestCacheRows(rows.filter((row) => Number(row.ts) >= Date.now() - RESUME_MS));
  } catch {
    return 0;
  }
}

let cacheWrites = 0;
const cacheWaiters = [];

async function remember(prefix, map, key, data) {
  const ts = Date.now();
  map.set(key, { ts, data });
  if (cacheWrites >= 2) await new Promise((resolve) => cacheWaiters.push(resolve));
  cacheWrites += 1;
  try {
    let lastErr = null;
    for (let i = 0; i < 3; i += 1) {
      try {
        await saveMarketCache(`${prefix}|${key}`, data, ts);
        lastErr = null;
        break;
      } catch (err) {
        lastErr = err;
        await new Promise((resolve) => setTimeout(resolve, 80 * (i + 1)));
      }
    }
    if (lastErr) {
      /* keep the in-memory value if the shared write still fails */
    }
  } finally {
    cacheWrites = Math.max(0, cacheWrites - 1);
    const next = cacheWaiters.shift();
    if (next) next();
  }
}

async function getKlines(symbol, interval, limit, ttlMs, { resumeMs = RESUME_MS, refreshStale = true } = {}) {
  const key = `${symbol}|${interval}|${limit}`;
  const fresh = cacheGet(klineCache, key, ttlMs);
  if (fresh) return fresh;
  const kept = cacheGet(klineCache, key, resumeMs);
  if (kept && !refreshStale) return kept;
  throwIfBanned();
  try {
    const data = await binanceJson(`/fapi/v1/klines?symbol=${symbol}&interval=${interval}&limit=${limit}`, { timeoutMs: 8000, retries: 1 });
    await remember("k", klineCache, key, data);
    return data;
  } catch (err) {
    if (kept) return kept;
    throw err;
  }
}

async function getOiHist(symbol, period, limit, ttlMs, { resumeMs = RESUME_MS, refreshStale = true } = {}) {
  const key = `${symbol}|${period}|${limit}`;
  const fresh = cacheGet(oiCache, key, ttlMs);
  if (fresh) return fresh;
  const kept = cacheGet(oiCache, key, resumeMs);
  if (kept && !refreshStale) return kept;
  throwIfBanned();
  try {
    const data = await binanceJson(`/futures/data/openInterestHist?symbol=${symbol}&period=${period}&limit=${limit}`, { timeoutMs: 8000, retries: 1 });
    await remember("o", oiCache, key, data);
    return data;
  } catch (err) {
    if (kept) return kept;
    throw err;
  }
}

function oiChange(hist, bars) {
  if (!hist || hist.length < bars + 1) return null;
  const cur = num(hist[hist.length - 1].sumOpenInterest);
  const old = num(hist[hist.length - 1 - bars].sumOpenInterest);
  if (!cur || !old) return null;
  return pct(cur, old);
}

function volumeRatio(tickerQv, dailyKl) {
  if (!dailyKl || dailyKl.length < 3) return null;
  const prev = dailyKl.slice(0, -1).slice(-6);
  if (!prev.length) return null;
  const avg = prev.reduce((s, k) => s + Number(k[7]), 0) / prev.length;
  if (avg <= 0) return null;
  return tickerQv / avg;
}

function paprikaSymbol(base) {
  return base.replace(/^1000000/, "").replace(/^1000/, "").replace(/^1M/, "").toUpperCase();
}

function hlCoinName(base, hlMap) {
  if (hlMap.has(base)) return base;
  const stripped = paprikaSymbol(base);
  if (hlMap.has(stripped)) return stripped;
  if (hlMap.has(`k${stripped}`)) return `k${stripped}`;
  return null;
}

function closesOf(store, sym, iv) {
  return klineParts(store[sym]?.[iv]).c;
}

function partsOf(store, sym, iv) {
  return klineParts(store[sym]?.[iv]);
}

function distOf(store, sym, iv) {
  return distMa200(closesOf(store, sym, iv)).dist;
}

function stageOf(e, store) {
  const c1 = closesOf(store, e.symbol, "1h");
  if (c1.length >= 6) {
    const chg4 = pct(c1[c1.length - 1], c1[c1.length - 5]);
    if (chg4 != null && chg4 >= 1.5) return "抬升中";
    if (e.high && e.last && pct(e.last, e.high) <= -4) return "已回落";
  }
  if (e.chg24 != null && e.chg24 >= 8 && e.high && pct(e.last, e.high) > -2) return "抬升中";
  return "无形态";
}

function fibScan(e, store, iv) {
  const p = partsOf(store, e.symbol, iv);
  if (p.c.length < 210) return null;
  const { ma, dist } = distMa200(p.c);
  if (ma == null || p.c[p.c.length - 1] < ma) return null;
  const d1 = distOf(store, e.symbol, "1d");
  if (d1 == null || d1 < 0) return null;
  let crossUp = null;
  for (let i = 200; i < p.c.length; i += 1) {
    const maPrev = sma(p.c.slice(0, i), 200);
    const maNow = sma(p.c.slice(0, i + 1), 200);
    if (maPrev != null && maNow != null && p.c[i - 1] < maPrev && p.c[i] >= maNow) crossUp = i;
  }
  if (crossUp == null) return null;
  const lookback = Math.max(0, crossUp - 40);
  let swingLow = Infinity;
  for (let i = lookback; i <= crossUp; i += 1) swingLow = Math.min(swingLow, p.l[i]);
  let swingHigh = -Infinity;
  let swingHighIdx = crossUp;
  for (let i = crossUp; i < p.h.length; i += 1) {
    if (p.h[i] >= swingHigh) {
      swingHigh = p.h[i];
      swingHighIdx = i;
    }
  }
  if (!(swingHigh > swingLow) || swingLow <= 0) return null;
  const fib618 = swingHigh - 0.618 * (swingHigh - swingLow);
  let touches = 0;
  let lastTouch = null;
  let bodyThrough = false;
  for (let i = crossUp; i < p.c.length; i += 1) {
    const near = p.l[i] <= fib618 * 1.02 && p.h[i] >= fib618 * 0.98;
    if (near) {
      touches += 1;
      lastTouch = i;
      if (p.o[i] > fib618 && p.c[i] < fib618) bodyThrough = true;
    }
  }
  if (touches < 1) return null;
  const last = p.c[p.c.length - 1];
  if (last < fib618 * 0.98) return null;
  return {
    symbol: e.base,
    iv: iv === "1d" ? "1d" : iv,
    touches,
    lastTouchBars: lastTouch == null ? null : p.c.length - 1 - lastTouch,
    last: e.last,
    distMa: dist,
    fib618,
    distFib: pct(last, fib618),
    bodyThrough,
    star: touches >= 2,
    swingHighIdx,
  };
}

function ignition(e, store, iv, side) {
  const p = partsOf(store, e.symbol, iv);
  if (p.c.length < 70) return null;
  const base = p.q.slice(0, -4);
  if (base.length < 20) return null;
  const window = base.slice(-40);
  const avg = window.reduce((s, v) => s + v, 0) / window.length;
  if (avg <= 0) return null;
  const ema60 = ema(p.c, 60);
  const ema21 = ema(p.c, 21);
  for (let i = p.c.length - 4; i < p.c.length; i += 1) {
    if (i < 1 || !p.o[i]) continue;
    const body = ((p.c[i] - p.o[i]) / p.o[i]) * 100;
    const vx = p.q[i] / avg;
    if (side === "up") {
      if (body >= 2 && vx >= 40 && ema60 && p.c[i] > ema60) {
        return {
          symbol: e.base,
          last: e.last,
          chg24: e.chg24,
          qVol: e.qVol,
          volx: vx,
          body,
          emaDist: pct(p.c[i], ema60),
          iv,
          barsAgo: p.c.length - 1 - i,
        };
      }
    } else if (body <= -3 && vx >= 40 && ema21 && p.c[i] < ema21) {
      return {
        symbol: e.base,
        last: e.last,
        chg24: e.chg24,
        qVol: e.qVol,
        volx: vx,
        body,
        iv,
        barsAgo: p.c.length - 1 - i,
        distHigh: e.high ? pct(e.last, e.high) : null,
        stage: null,
      };
    }
  }
  return null;
}

function bounceLabel(store, sym) {
  const d1 = distOf(store, sym, "1d");
  const d12 = distOf(store, sym, "12h");
  const c1h = closesOf(store, sym, "1h");
  const { ma, dist } = distMa200(c1h);
  if (d1 == null && d12 == null) return "—";
  const broken = (d1 != null && d1 < 0) || (d12 != null && d12 < 0);
  if (!broken) {
    if (dist != null && dist >= 0 && dist <= 2) return "回踩确认";
    if (dist != null && dist > 8) return "已走远";
    return "—";
  }
  if (ma == null || c1h.length < 3) return "未触及";
  const near = Math.abs(dist) <= 2;
  const last2Above = c1h[c1h.length - 1] > ma && c1h[c1h.length - 2] > ma;
  if (last2Above) return "已收复";
  if (near && c1h[c1h.length - 1] < ma) return "未过·确认";
  if (dist != null && dist < -8) return "已走远";
  return "未触及";
}

function yahooBars(payload) {
  const r = payload?.chart?.result?.[0];
  if (!r?.timestamp) return { meta: r?.meta || {}, bars: [] };
  const q = r.indicators.quote[0];
  const bars = [];
  for (let i = 0; i < r.timestamp.length; i += 1) {
    if (q.close[i] == null || q.open[i] == null) continue;
    bars.push({
      t: r.timestamp[i] * 1000,
      o: q.open[i],
      h: q.high[i],
      l: q.low[i],
      c: q.close[i],
      v: q.volume[i] || 0,
    });
  }
  return { meta: r.meta, bars };
}

function tfSnapshot(bars) {
  const closes = bars.map((b) => b.c);
  const highs = bars.map((b) => b.h);
  const lows = bars.map((b) => b.l);
  const { dist } = distMa200(closes);
  const cross = lastCross(closes);
  let fib = null;
  let distFib = null;
  let status = "数据不足";
  if (closes.length >= 210 && dist != null) {
    let crossUp = null;
    let crossDn = null;
    for (let i = 200; i < closes.length; i += 1) {
      const maPrev = sma(closes.slice(0, i), 200);
      const maNow = sma(closes.slice(0, i + 1), 200);
      if (maPrev == null || maNow == null) continue;
      if (closes[i - 1] < maPrev && closes[i] >= maNow) crossUp = i;
      if (closes[i - 1] >= maPrev && closes[i] < maNow) crossDn = i;
    }
    if (dist >= 0 && crossUp != null) {
      let swingLow = Infinity;
      for (let i = Math.max(0, crossUp - 40); i <= crossUp; i += 1) swingLow = Math.min(swingLow, lows[i]);
      let swingHigh = -Infinity;
      for (let i = crossUp; i < highs.length; i += 1) swingHigh = Math.max(swingHigh, highs[i]);
      fib = swingHigh - 0.618 * (swingHigh - swingLow);
      distFib = pct(closes[closes.length - 1], fib);
      const pulled = lows.slice(crossUp).some((lv) => lv <= fib * 1.01);
      status = pulled && Math.abs(distFib) <= 1.5 ? "回踩61.8" : pulled ? "回踩后离开" : "突破后未回踩";
    } else if (dist < 0 && crossDn != null) {
      let swingHigh = -Infinity;
      for (let i = Math.max(0, crossDn - 40); i <= crossDn; i += 1) swingHigh = Math.max(swingHigh, highs[i]);
      let swingLow = Infinity;
      for (let i = crossDn; i < lows.length; i += 1) swingLow = Math.min(swingLow, lows[i]);
      fib = swingLow + 0.618 * (swingHigh - swingLow);
      distFib = pct(closes[closes.length - 1], fib);
      const bounced = highs.slice(crossDn).some((hv) => hv >= fib * 0.99);
      status = bounced && Math.abs(distFib) <= 1.5 ? "反抽61.8" : "跌破后未反抽";
    } else {
      status = dist >= 0 ? "站上MA200" : "位于MA200下";
    }
  }
  return {
    dist,
    rsi: rsi(closes, 14),
    cross: cross?.dir || "—",
    barsAgo: cross?.barsAgo ?? null,
    fib,
    distFib,
    status,
    side: dist == null ? "—" : dist >= 0 ? "上" : "下",
  };
}

const BOARD_LISTS = [
  "picks",
  "fib",
  "costs",
  "strongSignals",
  "fundPush",
  "oiLead",
  "ignite",
  "downIgnite",
  "turnover",
  "yidong",
  "deep",
  "watch",
  "maBoard",
  "cross",
  "steady",
  "burst",
  "stampedes",
  "resonance",
  "negFundingRise",
];

function overlayRow(row, byBase) {
  if (!row || typeof row !== "object" || !row.symbol) return row;
  const live = byBase.get(row.symbol);
  if (!live) return row;
  const next = { ...row };
  if (live.last != null) next.last = live.last;
  if (live.chg24 != null && Object.prototype.hasOwnProperty.call(row, "chg24")) next.chg24 = live.chg24;
  if (live.high != null && Object.prototype.hasOwnProperty.call(row, "high")) next.high = live.high;
  if (live.low != null && Object.prototype.hasOwnProperty.call(row, "low")) next.low = live.low;
  if (live.qVol != null && Object.prototype.hasOwnProperty.call(row, "qVol")) next.qVol = live.qVol;
  return next;
}

function pickStopped(row) {
  if (!row || row.last == null || row.stop == null) return false;
  if (row.side === "多") return Number(row.last) <= Number(row.stop);
  if (row.side === "空") return Number(row.last) >= Number(row.stop);
  return false;
}

function applyPickFreshness(snapshot) {
  const source = [...(snapshot.picks || []), ...(snapshot.stoppedPicks || [])];
  const seen = new Set();
  const active = [];
  const stopped = [];
  for (const row of source) {
    const key = `${row.side || ""}:${row.symbol || ""}`;
    if (seen.has(key)) continue;
    seen.add(key);
    const next = { ...row };
    if (next.chg24 != null && typeof next.reason === "string") {
      next.reason = next.reason.replace(/24h[+\-]?\d+(?:\.\d+)?%/, `24h${next.chg24 >= 0 ? "+" : ""}${Number(next.chg24).toFixed(1)}%`);
    }
    if (pickStopped(next)) {
      next.stoppedOut = true;
      next.status = "已止损";
      stopped.push(next);
    } else {
      next.stoppedOut = false;
      next.status = next.status === "已止损" ? "有效" : next.status || "有效";
      active.push(next);
    }
  }
  snapshot.picks = active;
  snapshot.stoppedPicks = stopped;
  snapshot.picksCount = active.length;
  return snapshot;
}

function boardsAreStale(snapshot, now = Date.now()) {
  const boardsMs = Number(snapshot?.boardsUpdatedAtMs) || 0;
  if (!boardsMs) return true;
  return now - boardsMs > 20 * 60 * 1000;
}

function overlaySnapshot(previous, rows, liquid, quoteStamp = null) {
  const byBase = new Map(rows.map((r) => [r.base, r]));
  const movers = rows.filter((e) => e.chg24 != null && e.chg24 >= 3).length;
  const upPct = rows.length ? (rows.filter((e) => e.chg24 > 0).length / rows.length) * 100 : 0;
  const gaps = [...((previous && previous.gaps) || [])].filter((g) => !String(g).startsWith("增量补齐") && !String(g).startsWith("K线仍在续拉"));
  gaps.unshift("增量补齐：日线、持仓和K线按币种续拉，页面先显示最新行情和已缓存板块。");
  const base = previous && Array.isArray(previous.watch) && previous.watch.length
    ? { ...previous }
    : {
        temperature: "—",
        vr4: 0,
        fundStrong: 0,
        cross5m: 0,
        picksCount: 0,
        igniteDown: 0,
        strongCount: 0,
        hottest: null,
        dangerous: null,
        picks: [],
        fib: [],
        costs: [],
        strongSignals: [],
        fundPush: [],
        oiLead: [],
        ignite: [],
        downIgnite: [],
        turnover: [],
        yidong: [],
        deep: [],
        watch: ["BTCUSDT", "ETHUSDT"].map((sym) => {
          const e = rows.find((r) => r.symbol === sym);
          if (!e) return null;
          const range = e.high - e.low;
          return {
            symbol: e.base,
            last: e.last,
            chg24: e.chg24,
            chg4h: null,
            chg1h: null,
            vr: null,
            oi6h: null,
            oi24: null,
            funding8h: null,
            d5: null,
            trend: "—",
            state: "—",
            signals: ["行情已更新，指标补齐中"],
            high: e.high,
            low: e.low,
            rangePos: range > 0 ? ((e.last - e.low) / range) * 100 : 50,
          };
        }).filter(Boolean),
        gold: previous?.gold || { available: false, reason: "指标补齐中" },
        cftc: previous?.cftc || { available: false, reason: "指标补齐中" },
        goldSpot: previous?.goldSpot || null,
        nasdaq: previous?.nasdaq || { available: false, reason: "指标补齐中" },
        maBoard: [],
        cross: [],
        hlError: null,
        steady: [],
        burst: [],
        stampedes: [],
        resonance: [],
        negFundingRise: previous?.negFundingRise || [],
        negFundingRiseError: previous?.negFundingRiseError || null,
        negFundingRiseUpdatedAt: previous?.negFundingRiseUpdatedAt || null,
        negFundingRiseNote: previous?.negFundingRiseNote || null,
        notes: previous?.notes || {
          volumeRatio: "量比 = 近24h成交额 ÷ 前6个完整日成交额均值",
          oi: "OI 变化来自币安公开持仓历史，1小时粒度，可回看约5天",
          picks: "多头：量比>2.5、OI24h>15%、5m距MA200在−0.3%~+3.5%、24h涨幅1%~30%。空头：昨日领涨后跌破5m MA200。止损取「5m MA200 破 0.5% / 近 3 根 5m 极值 / 1.5×ATR」里最保守的那个，目标固定 2R。止损距离超过 6% 的标的剔除。",
        },
      };
  for (const key of BOARD_LISTS) {
    if (Array.isArray(base[key])) base[key] = base[key].map((row) => overlayRow(row, byBase));
  }
  if (base.hottest?.symbol) {
    const live = byBase.get(base.hottest.symbol);
    if (live) base.hottest = { ...base.hottest, chg24: live.chg24 };
  }
  const quotesUpdatedAt = quoteStamp?.quotesUpdatedAt || previous?.quotesUpdatedAt || shanghaiNow();
  const quotesUpdatedAtMs = Number(quoteStamp?.quotesUpdatedAtMs || previous?.quotesUpdatedAtMs) || Date.now();
  return applyPickFreshness({
    ...base,
    generatedAt: quotesUpdatedAt,
    quotesUpdatedAt,
    quotesUpdatedAtMs,
    boardsUpdatedAt: previous?.boardsUpdatedAt || null,
    boardsUpdatedAtMs: Number(previous?.boardsUpdatedAtMs) || 0,
    boardsStale: boardsAreStale(previous),
    timezone: "Asia/Shanghai",
    refreshSeconds: 300,
    universe: rows.length,
    liquid: liquid.length,
    movers,
    upPct,
    gaps,
  });
}

async function fetchBulkMarket() {
  const [exchangeInfo, tickers, premium] = await Promise.all([
    binanceJson("/fapi/v1/exchangeInfo", { timeoutMs: 12000 }),
    binanceJson("/fapi/v1/ticker/24hr", { timeoutMs: 12000 }),
    binanceJson("/fapi/v1/premiumIndex", { timeoutMs: 12000 }),
  ]);
  const perp = new Map();
  for (const s of exchangeInfo.symbols || []) {
    if (s.contractType === "PERPETUAL" && s.quoteAsset === "USDT" && s.status === "TRADING") {
      perp.set(s.symbol, s);
    }
  }
  const premMap = new Map((premium || []).map((p) => [p.symbol, p]));
  const rows = (tickers || [])
    .filter((t) => perp.has(t.symbol))
    .map((t) => ({
      symbol: t.symbol,
      base: t.symbol.replace(/USDT$/, ""),
      last: num(t.lastPrice),
      chg24: num(t.priceChangePercent),
      high: num(t.highPrice),
      low: num(t.lowPrice),
      open: num(t.openPrice),
      qVol: num(t.quoteVolume) || 0,
      onboard: perp.get(t.symbol)?.onboardDate || null,
    }))
    .filter((t) => t.last);
  rows.sort((a, b) => b.qVol - a.qVol);
  return { rows, liquid: rows.filter((r) => r.qVol >= 200000), premMap };
}

export async function computeRadar(
  onProgress = () => {},
  {
    deadline = Date.now() + 460000,
    isCurrent = () => true,
    previous = null,
    onSnapshot = async () => {},
    bulkRefreshMs = BULK_REFRESH_MS,
    budgetMs = 14000,
  } = {},
) {
  const gaps = [];
  const progress = (msg, cursor) => {
    if (!isCurrent()) return;
    scanState.progress = msg;
    onProgress(msg, cursor);
  };
  const timeLeft = () => deadline - Date.now();
  const chunkBudgetEnd = Date.now() + budgetMs;
  const chunkDone = () => Date.now() >= chunkBudgetEnd || timeLeft() < 4000;
  let boardBase = previous;
  let lastPublished = previous;
  let lastBulkAt = Number(previous?.quotesUpdatedAtMs) || 0;
  let market = null;
  let bulkBusy = null;
  const scanState = {
    complete: false,
    phase: "bulk",
    dailySaved: 0,
    oiSaved: 0,
    klineSaved: 0,
    progress: "",
    updatedAt: Date.now(),
  };

  const publish = async (snapshot, phase) => {
    if (!snapshot?.generatedAt || !snapshot?.universe || !Array.isArray(snapshot?.watch) || !snapshot.watch.length) return;
    snapshot = attachGainers(snapshot, market?.rows || snapshot.watch || []);
    snapshot = applyNegFundingRise(snapshot);
    const prevBoards = Number(lastPublished?.boardsUpdatedAtMs) || 0;
    const nextBoards = Number(snapshot.boardsUpdatedAtMs) || 0;
    const prevQuotes = Number(lastPublished?.quotesUpdatedAtMs) || 0;
    const nextQuotes = Number(snapshot.quotesUpdatedAtMs) || 0;
    if (lastPublished && (nextBoards < prevBoards || (nextBoards === prevBoards && nextQuotes < prevQuotes))) return;
    lastPublished = snapshot;
    scanState.phase = phase;
    scanState.updatedAt = Date.now();
    scanState.complete = phase === "complete";
    try {
      await saveScanState(scanState);
    } catch {
      /* snapshot publish still proceeds if cursor write fails */
    }
    await onSnapshot(snapshot, { ...scanState });
  };

  const radarState = globalThis.__RADAR_STATE__ || {};
  globalThis.__RADAR_STATE__ = radarState;
  const marketMemo = radarState.marketMemo || { at: 0, data: null };
  radarState.marketMemo = marketMemo;

  const publishBulk = async (phase = "bulk", { force = false } = {}) => {
    throwIfBanned();
    const quoteMs = Number(previous?.quotesUpdatedAtMs || radarState.data?.quotesUpdatedAtMs || 0);
    const quotesFresh = quoteMs > 0 && Date.now() - quoteMs < bulkRefreshMs;
    if (!force && quotesFresh && marketMemo.data && Date.now() - marketMemo.at < bulkRefreshMs) {
      market = marketMemo.data;
      lastBulkAt = marketMemo.at;
      return lastPublished || previous;
    }
    progress("拉取币安合约列表与行情");
    market = await fetchBulkMarket();
    marketMemo.at = Date.now();
    marketMemo.data = market;
    lastBulkAt = marketMemo.at;
    const snap = overlaySnapshot(lastPublished || boardBase, market.rows, market.liquid, {
      quotesUpdatedAt: shanghaiNow(),
      quotesUpdatedAtMs: Date.now(),
    });
    await publish(snap, phase);
    boardBase = snap;
    progress(`已发布最新行情 ${snap.quotesUpdatedAt}`, { phase: "bulk", cursor: snap.quotesUpdatedAtMs, total: 1, advanced: true });
    return snap;
  };

  const maybeRefreshBulk = async () => {
    if (Date.now() - lastBulkAt < bulkRefreshMs) return lastPublished;
    if (bulkBusy) return bulkBusy;
    bulkBusy = publishBulk(scanState.phase || "bulk").finally(() => {
      bulkBusy = null;
    });
    return bulkBusy;
  };

  throwIfBanned();
  const warmedDaily = await warmCacheLike("k|%|1d|10");
  const warmedOi = await warmCacheLike("o|%|1h|130");
  progress(`已载入共享缓存 日线 ${warmedDaily} / 持仓 ${warmedOi}`);
  await publishBulk("bulk");
  await refreshNegFundingRise(market?.rows || [], market?.premMap);
  if (lastPublished) await publish(applyNegFundingRise(lastPublished), scanState.phase || "bulk");

  try {
  const rows = market.rows;
  const liquid = market.liquid;
  const premMap = market.premMap;
  progress(`覆盖 ${rows.length} 个 USDT 永续，按币种续拉日线与持仓`);

  const dailyMap = {};
  const fillDaily = async (refreshStale) => {
    const pending = [];
    let ready = 0;
    for (const r of liquid) {
      const key = `${r.symbol}|1d|10`;
      const kept = cacheGet(klineCache, key, refreshStale ? DAILY_TTL : RESUME_MS);
      if (kept) {
        dailyMap[r.symbol] = kept;
        ready += 1;
      } else pending.push(r);
    }
    scanState.dailySaved = ready;
    progress(`日线 续 ${ready}/${liquid.length}`, { phase: "daily", cursor: ready, total: liquid.length, advanced: false });
    await mapPool(pending, async (r) => {
      try {
        if (!isCurrent()) throw new Error("scan superseded");
        if (chunkDone()) return;
        dailyMap[r.symbol] = await getKlines(r.symbol, "1d", 10, DAILY_TTL, { refreshStale: true });
      } catch (err) {
        rethrowIfBanned(err);
        dailyMap[r.symbol] = cacheGet(klineCache, `${r.symbol}|1d|10`, RESUME_MS) || dailyMap[r.symbol] || null;
      } finally {
        ready = liquid.filter((row) => dailyMap[row.symbol]).length;
        scanState.dailySaved = ready;
        progress(`日线 ${ready}/${liquid.length}`, { phase: "daily", cursor: ready, total: liquid.length, advanced: true });
        if (ready % 10 === 0) await saveScanState(scanState).catch(() => {});
      }
    }, 3);
  };
  await fillDaily(false);
  if (liquid.some((r) => !dailyMap[r.symbol]) && !chunkDone()) {
    await fillDaily(false);
  }
  if (liquid.some((r) => !dailyMap[r.symbol] && !cacheGet(klineCache, `${r.symbol}|1d|10`, RESUME_MS)) && chunkDone()) {
    const partial = overlaySnapshot(lastPublished || boardBase, market.rows, market.liquid);
    await publish(partial, "daily");
    return partial;
  }

  const oiMap = {};
  const fillOi = async (refreshStale) => {
    const pending = [];
    let ready = 0;
    for (const r of liquid) {
      const key = `${r.symbol}|1h|130`;
      const kept = cacheGet(oiCache, key, refreshStale ? OI_TTL : RESUME_MS);
      if (kept) {
        oiMap[r.symbol] = kept;
        ready += 1;
      } else pending.push(r);
    }
    scanState.oiSaved = ready;
    progress(`持仓 续 ${ready}/${liquid.length}`, { phase: "oi", cursor: ready, total: liquid.length, advanced: false });
    await mapPool(pending, async (r) => {
      try {
        if (!isCurrent()) throw new Error("scan superseded");
        if (chunkDone()) return;
        oiMap[r.symbol] = await getOiHist(r.symbol, "1h", 130, OI_TTL, { refreshStale: true });
      } catch (err) {
        rethrowIfBanned(err);
        oiMap[r.symbol] = cacheGet(oiCache, `${r.symbol}|1h|130`, RESUME_MS) || oiMap[r.symbol] || null;
      } finally {
        ready = liquid.filter((row) => oiMap[row.symbol]).length;
        scanState.oiSaved = ready;
        progress(`持仓历史 ${ready}/${liquid.length}`, { phase: "oi", cursor: ready, total: liquid.length, advanced: true });
        if (ready % 10 === 0) await saveScanState(scanState).catch(() => {});
      }
    }, 2);
  };
  await fillOi(false);
  if (liquid.some((r) => !oiMap[r.symbol]) && !chunkDone()) {
    await fillOi(false);
  }
  if (liquid.some((r) => !oiMap[r.symbol] && !cacheGet(oiCache, `${r.symbol}|1h|130`, RESUME_MS)) && chunkDone()) {
    const partial = overlaySnapshot(lastPublished || boardBase, market.rows, market.liquid);
    await publish(partial, "oi");
    return partial;
  }
  const boardsNeedCompute = !previous?.boardsUpdatedAtMs || boardsAreStale(previous);
  if (!boardsNeedCompute && !chunkDone() && timeLeft() > 8000) {
    const staleDaily = liquid.filter((r) => cacheAge(klineCache, `${r.symbol}|1d|10`) >= DAILY_TTL);
    if (staleDaily.length) {
      progress(`刷新过期日线 ${staleDaily.length}`);
      await mapPool(staleDaily.slice(0, 80), async (r) => {
        try {
          if (chunkDone()) return;
          dailyMap[r.symbol] = await getKlines(r.symbol, "1d", 10, DAILY_TTL, { refreshStale: true });
        } catch (err) {
          rethrowIfBanned(err);
        }
      }, 3);
    }
    const staleOi = liquid.filter((r) => cacheAge(oiCache, `${r.symbol}|1h|130`) >= OI_TTL);
    if (staleOi.length) {
      progress(`刷新过期持仓 ${staleOi.length}`);
      await mapPool(staleOi.slice(0, 80), async (r) => {
        try {
          if (chunkDone()) return;
          oiMap[r.symbol] = await getOiHist(r.symbol, "1h", 130, OI_TTL, { refreshStale: true });
        } catch (err) {
          rethrowIfBanned(err);
        }
      }, 2);
    }
  }
  if (chunkDone()) {
    const partial = overlaySnapshot(lastPublished || boardBase, market.rows, market.liquid);
    await publish(partial, "oi");
    return partial;
  }

  const dailyOk = liquid.filter((r) => dailyMap[r.symbol]).length;
  const oiOk = liquid.filter((r) => oiMap[r.symbol]).length;
  if (dailyOk < liquid.length) gaps.push(`日线未取全：${dailyOk}/${liquid.length}`);
  if (oiOk < liquid.length) gaps.push(`持仓历史未取全：${oiOk}/${liquid.length}`);

  let paprikaMap = new Map();
  try {
    progress("拉取 CoinPaprika 市值与 ATH", { phase: "paprika", cursor: 1, total: 1, advanced: true });
    const paprika = await fetchJson("https://api.coinpaprika.com/v1/tickers?quotes=USD", { timeoutMs: 15000, retries: 2 });
    for (const item of paprika || []) {
      const sym = String(item.symbol || "").toUpperCase();
      const prev = paprikaMap.get(sym);
      if (!prev || (item.rank && item.rank < prev.rank)) paprikaMap.set(sym, item);
    }
  } catch (err) {
    gaps.push(`CoinPaprika 市值暂不可用：${err.message}`);
    paprikaMap = new Map();
  }

  const btc = rows.find((r) => r.symbol === "BTCUSDT");
  const btcChg = btc?.chg24 ?? 0;
  const enriched = [];
  for (const r of rows) {
    const prem = premMap.get(r.symbol) || {};
    const hist = oiMap[r.symbol] || [];
    const lastOi = hist.length ? hist[hist.length - 1] : null;
    const supply = lastOi ? num(lastOi.CMCCirculatingSupply) : null;
    const pap = paprikaMap.get(paprikaSymbol(r.base));
    const papMcap = pap ? num(pap.quotes?.USD?.market_cap) : null;
    const cmcMcap = supply && r.last ? supply * r.last : null;
    const mcap = cmcMcap || papMcap;
    const athPct = pap ? num(pap.quotes?.USD?.percent_from_price_ath) : null;
    const funding8h = num(prem.lastFundingRate) != null ? num(prem.lastFundingRate) * 100 : null;
    const e = {
      ...r,
      mark: num(prem.markPrice) || r.last,
      funding8h,
      vr: volumeRatio(r.qVol, dailyMap[r.symbol]),
      oi1h: oiChange(hist, 1),
      oi6h: oiChange(hist, 6),
      oi24: oiChange(hist, 24),
      oi48: oiChange(hist, 48),
      oi5d: oiChange(hist, 120),
      oiValue: lastOi ? num(lastOi.sumOpenInterestValue) : null,
      oiCoins: lastOi ? num(lastOi.sumOpenInterest) : null,
      rs: r.chg24 != null ? r.chg24 - btcChg : null,
      mcap,
      mcapSource: cmcMcap ? "Binance/CMC流通量" : papMcap ? "CoinPaprika" : null,
      athPct,
      turnover: mcap && mcap > 0 ? (r.qVol / mcap) * 100 : null,
      listedDays: r.onboard ? Math.max(0, Math.round((Date.now() - r.onboard) / 86400000)) : null,
    };
    enriched.push(e);
  }
  const bySym = new Map(enriched.map((e) => [e.symbol, e]));

  const cand = new Set(MAJORS.filter((s) => bySym.has(s)));
  for (const e of enriched) {
    if (e.qVol >= 1_000_000) cand.add(e.symbol);
    if (e.vr && e.vr >= 2) cand.add(e.symbol);
    if (e.oi24 != null && Math.abs(e.oi24) >= 8) cand.add(e.symbol);
    if (e.chg24 != null && Math.abs(e.chg24) >= 3) cand.add(e.symbol);
  }
  for (const e of [...enriched].sort((a, b) => (b.chg24 || -Infinity) - (a.chg24 || -Infinity)).slice(0, 15)) {
    cand.add(e.symbol);
  }
  for (const e of rows.slice(0, 80)) cand.add(e.symbol);
  const candidates = [...cand].filter((s) => bySym.has(s));

  progress(`拉取 K 线：${candidates.length} 个候选`);
  const store = {};
  const jobs = [];
  for (const sym of candidates) {
    jobs.push([sym, "15m", 250, 6 * 60 * 1000]);
    jobs.push([sym, "1h", 250, 10 * 60 * 1000]);
    jobs.push([sym, "4h", 250, 20 * 60 * 1000]);
    jobs.push([sym, "1d", 250, 30 * 60 * 1000]);
  }
  const fiveMinNeed = new Set(MAJORS.filter((s) => bySym.has(s)));
  for (const e of enriched) {
    if (e.vr && e.vr > 2 && e.oi24 != null && e.oi24 > 8) fiveMinNeed.add(e.symbol);
    if (e.chg24 != null && e.chg24 > 4) fiveMinNeed.add(e.symbol);
    if (e.chg24 != null && e.chg24 < -3) fiveMinNeed.add(e.symbol);
  }
  for (const sym of fiveMinNeed) jobs.push([sym, "5m", 250, 6 * 60 * 1000]);
  await warmCacheKeys(jobs.map(([sym, iv, limit]) => `k|${sym}|${iv}|${limit}`));
  await warmCacheLike("r|%");

  const loadKlines = async (batch, concurrency, label, refreshStale = false) => {
    const pending = [];
    let ready = 0;
    for (const job of batch) {
      const [sym, iv, limit, ttl] = job;
      const kept = cacheGet(klineCache, `${sym}|${iv}|${limit}`, refreshStale ? ttl : RESUME_MS);
      if (kept) {
        store[sym] = store[sym] || {};
        store[sym][iv] = kept;
        ready += 1;
      } else pending.push(job);
    }
    scanState.klineSaved = ready;
    progress(`${label} 续 ${ready}/${batch.length}`, { phase: "kline", cursor: ready, total: batch.length, advanced: false });
    const failed = [];
    await mapPool(pending, async (job) => {
      const [sym, iv, limit, ttl] = job;
      try {
        if (!isCurrent()) throw new Error("scan superseded");
        if (chunkDone()) return;
        const data = await getKlines(sym, iv, limit, ttl, { refreshStale: true });
        store[sym] = store[sym] || {};
        store[sym][iv] = data;
      } catch (err) {
        rethrowIfBanned(err);
        const kept = cacheGet(klineCache, `${sym}|${iv}|${limit}`, RESUME_MS);
        if (kept) {
          store[sym] = store[sym] || {};
          store[sym][iv] = kept;
        } else failed.push(job);
      } finally {
        ready = batch.filter(([s, interval]) => store[s]?.[interval]).length;
        scanState.klineSaved = ready;
        progress(`${label} ${ready}/${batch.length}`, { phase: "kline", cursor: ready, total: batch.length, advanced: true });
        if (ready % 10 === 0) await saveScanState(scanState).catch(() => {});
      }
    }, Math.min(concurrency, 3));
    return failed;
  };
  let klineFailed = await loadKlines(jobs, 3, "K线", false);
  if (klineFailed.length && !chunkDone()) klineFailed = await loadKlines(klineFailed, 3, "补拉K线", false);
  const klineReadyNow = jobs.filter(([sym, iv]) => store[sym]?.[iv]).length;
  if (jobs.length && klineReadyNow < jobs.length && chunkDone()) {
    const partial = overlaySnapshot(lastPublished || boardBase, market.rows, market.liquid);
    partial.gaps = [...(partial.gaps || []).filter((g) => !String(g).startsWith("K线仍在续拉")), `K线仍在续拉：${klineReadyNow}/${jobs.length}`];
    await publish(partial, "klines");
    return partial;
  }
  if (!boardsNeedCompute && !chunkDone()) {
    const staleJobs = jobs.filter(([sym, iv, limit, ttl]) => cacheAge(klineCache, `${sym}|${iv}|${limit}`) >= ttl).slice(0, 40);
    if (staleJobs.length) await loadKlines(staleJobs, 3, "刷新K线", true);
  }

  const maNeed = new Set(MAJORS.filter((s) => bySym.has(s)));
  for (const e of [...enriched].sort((a, b) => Math.abs(b.chg24 || 0) - Math.abs(a.chg24 || 0)).slice(0, 18)) {
    maNeed.add(e.symbol);
  }
  for (const e of enriched.filter((x) => x.vr && x.vr >= 3).slice(0, 15)) maNeed.add(e.symbol);
  progress("补齐多周期均线 K 线");
  const maJobs = [];
  for (const sym of maNeed) {
    maJobs.push([sym, "5m", 250, 6 * 60 * 1000]);
    maJobs.push([sym, "6h", 220, 15 * 60 * 1000]);
    maJobs.push([sym, "8h", 220, 15 * 60 * 1000]);
    maJobs.push([sym, "12h", 220, 15 * 60 * 1000]);
    if (!store[sym]?.["1h"]) maJobs.push([sym, "1h", 250, 10 * 60 * 1000]);
    if (!store[sym]?.["4h"]) maJobs.push([sym, "4h", 250, 20 * 60 * 1000]);
    if (!store[sym]?.["1d"]) maJobs.push([sym, "1d", 250, 30 * 60 * 1000]);
    if (!store[sym]?.["15m"]) maJobs.push([sym, "15m", 250, 6 * 60 * 1000]);
  }
  await warmCacheKeys(maJobs.map(([sym, iv, limit]) => `k|${sym}|${iv}|${limit}`));
  let maFailed = await loadKlines(maJobs, 3, "均线K线", false);
  if (maFailed.length && !chunkDone()) maFailed = await loadKlines(maFailed, 3, "补拉均线K线", false);
  const missingKlines = klineFailed.length + maFailed.length;
  const klineReady = jobs.filter(([sym, iv]) => store[sym]?.[iv]).length;
  const maReady = maJobs.filter(([sym, iv]) => store[sym]?.[iv]).length;
  if ((jobs.length && klineReady < jobs.length * 0.8) || (maJobs.length && maReady < maJobs.length * 0.7) || chunkDone()) {
    if (klineReady < jobs.length * 0.8 || maReady < maJobs.length * 0.7) {
      const partial = overlaySnapshot(lastPublished || boardBase, market.rows, market.liquid);
      partial.gaps = [...(partial.gaps || []).filter((g) => !String(g).startsWith("K线仍在续拉")), `K线仍在续拉：${klineReady}/${jobs.length}`];
      await publish(partial, "klines");
      return partial;
    }
  }

  if (timeLeft() < 8000) {
    const partial = overlaySnapshot(lastPublished || boardBase, market.rows, market.liquid);
    await publish(partial, "boards");
    return partial;
  }

  progress("计算各雷达板块", { phase: "boards", cursor: 1, total: 1, advanced: true });

  // 今日精选
  const longPicks = [];
  for (const e of enriched) {
    if (!e.vr || e.vr <= 2.5) continue;
    if (e.oi24 == null || e.oi24 <= 15) continue;
    if (e.chg24 == null || e.chg24 < 1 || e.chg24 > 30) continue;
    const p5 = partsOf(store, e.symbol, "5m");
    const { ma, dist } = distMa200(p5.c);
    if (ma == null || dist == null || dist < -0.3 || dist > 3.5) continue;
    const a = atr(p5.h, p5.l, p5.c, 14);
    const stops = [ma * 0.995, Math.min(...p5.l.slice(-3))];
    if (a) stops.push(e.last - 1.5 * a);
    const stop = Math.min(...stops);
    const risk = ((e.last - stop) / e.last) * 100;
    if (!(risk > 0) || risk > 6) continue;
    longPicks.push({
      side: "多",
      symbol: e.base,
      last: e.last,
      entry: e.last,
      stop,
      target: e.last + 2 * (e.last - stop),
      risk,
      rr: 2,
      reason: `量比${e.vr.toFixed(1)}× · OI${e.oi24 >= 0 ? "+" : ""}${e.oi24.toFixed(0)}% · RS${e.rs >= 0 ? "+" : ""}${e.rs.toFixed(0)}% · 距MA200 ${dist >= 0 ? "+" : ""}${dist.toFixed(1)}% · 24h${e.chg24 >= 0 ? "+" : ""}${e.chg24.toFixed(1)}%`,
      score: e.vr * e.oi24,
    });
  }
  longPicks.sort((a, b) => b.score - a.score);

  const shortPicks = [];
  for (const e of enriched) {
    const p5 = partsOf(store, e.symbol, "5m");
    const { ma, dist } = distMa200(p5.c);
    if (ma == null || dist == null || dist >= -0.3) continue;
    const pumped = (e.chg24 != null && e.chg24 > 5) || (e.open && ((e.high - e.open) / e.open) * 100 > 8);
    if (!pumped) continue;
    const recentAbove = p5.c.slice(-50, -1).some((c) => c > ma);
    if (!recentAbove) continue;
    const a = atr(p5.h, p5.l, p5.c, 14);
    const stops = [ma * 1.005, Math.max(...p5.h.slice(-3))];
    if (a) stops.push(e.last + 1.5 * a);
    const stop = Math.max(...stops);
    const risk = ((stop - e.last) / e.last) * 100;
    if (!(risk > 0) || risk > 6) continue;
    shortPicks.push({
      side: "空",
      symbol: e.base,
      last: e.last,
      entry: e.last,
      stop,
      target: e.last - 2 * (stop - e.last),
      risk,
      rr: 2,
      reason: `跌破MA200 · 距MA200 ${dist.toFixed(1)}% · 24h${e.chg24 >= 0 ? "+" : ""}${e.chg24.toFixed(1)}%`,
      score: Math.abs(dist) * (e.vr || 1),
    });
  }
  shortPicks.sort((a, b) => b.score - a.score);
  const picks = [...longPicks.slice(0, 2), ...shortPicks.slice(0, 1)];

  const fib = [];
  for (const e of enriched) {
    for (const iv of ["4h", "1d"]) {
      const row = fibScan(e, store, iv);
      if (row) fib.push(row);
    }
  }
  fib.sort((a, b) => Number(b.star) - Number(a.star) || b.touches - a.touches || Math.abs(a.distFib) - Math.abs(b.distFib));

  const costUniverse = enriched.filter((e) => e.qVol >= 15_000_000).slice(0, 40);
  const oi15 = {};
  let costDone = 0;
  await warmCacheKeys(costUniverse.map((e) => `o|${e.symbol}|15m|200`));
  let costIncomplete = false;
  await mapPool(costUniverse, async (e) => {
    try {
      const kept = cacheGet(oiCache, `${e.symbol}|15m|200`, RESUME_MS);
      if (kept) {
        oi15[e.symbol] = kept;
        return;
      }
      if (chunkDone()) {
        costIncomplete = true;
        oi15[e.symbol] = null;
        return;
      }
      oi15[e.symbol] = await getOiHist(e.symbol, "15m", 200, 10 * 60 * 1000);
    } catch (err) {
      rethrowIfBanned(err);
      oi15[e.symbol] = cacheGet(oiCache, `${e.symbol}|15m|200`, RESUME_MS) || null;
    } finally {
      costDone = costUniverse.filter((row) => oi15[row.symbol]).length;
      progress(`主力成本持仓 ${costDone}/${costUniverse.length}`, { phase: "cost", cursor: costDone, total: costUniverse.length, advanced: true });
    }
  }, 3);
  if (costIncomplete || (costUniverse.some((e) => !oi15[e.symbol] && !cacheGet(oiCache, `${e.symbol}|15m|200`, RESUME_MS)) && chunkDone())) {
    const partial = overlaySnapshot(lastPublished || boardBase, market.rows, market.liquid);
    await publish(partial, "boards");
    return partial;
  }

  const costs = [];
  for (const e of costUniverse) {
    const p15 = partsOf(store, e.symbol, "15m");
    const p4 = partsOf(store, e.symbol, "4h");
    const p1d = partsOf(store, e.symbol, "1d");
    if (p15.c.length < 80) continue;
    const vwapOf = (p) => {
      let n = 0;
      let d = 0;
      for (let i = 0; i < p.c.length; i += 1) {
        const tp = (p.h[i] + p.l[i] + p.c[i]) / 3;
        n += tp * p.q[i];
        d += p.q[i];
      }
      return d ? n / d : null;
    };
    const vwap = vwapOf(p15);
    const cost4h = vwapOf(p4);
    const cost1d = vwapOf(p1d);
    let lo = Infinity;
    let hi = -Infinity;
    const tps = [];
    for (let i = 0; i < p15.c.length; i += 1) {
      const tp = (p15.h[i] + p15.l[i] + p15.c[i]) / 3;
      tps.push({ tp, q: p15.q[i] });
      lo = Math.min(lo, tp);
      hi = Math.max(hi, tp);
    }
    let chip = null;
    if (hi > lo) {
      const bins = 40;
      const width = (hi - lo) / bins;
      const acc = Array(bins).fill(0);
      for (const { tp, q } of tps) {
        const idx = Math.min(bins - 1, Math.floor((tp - lo) / width));
        acc[idx] += q;
      }
      const peak = acc.indexOf(Math.max(...acc));
      chip = lo + (peak + 0.5) * width;
    }
    const hist = oi15[e.symbol] || [];
    let oiNum = 0;
    let oiDen = 0;
    for (let j = 1; j < hist.length; j += 1) {
      const doi = num(hist[j].sumOpenInterest) - num(hist[j - 1].sumOpenInterest);
      if (!(doi > 0)) continue;
      const ts = Number(hist[j].timestamp);
      let best = -1;
      let bestDt = Infinity;
      for (let i = 0; i < p15.t.length; i += 1) {
        const dt = Math.abs(p15.t[i] - ts);
        if (dt < bestDt) {
          bestDt = dt;
          best = i;
        }
      }
      if (best >= 0 && bestDt < 20 * 60 * 1000) {
        oiNum += p15.c[best] * doi;
        oiDen += doi;
      }
    }
    const oiCost = oiDen > 0 ? oiNum / oiDen : vwap;
    const distOi = pct(e.last, oiCost);
    let tag = "";
    if (distOi != null && distOi < -3) tag = "多头套牢";
    else if (distOi != null && distOi > 15) tag = "浮盈厚";
    else if (distOi != null && distOi > 0) tag = "小幅浮盈";
    costs.push({
      symbol: e.base,
      last: e.last,
      cost1d,
      cost4h,
      oiCost,
      distOi,
      chip,
      distChip: pct(e.last, chip),
      vwap,
      vr: e.vr,
      oi24: e.oi24,
      tag,
    });
  }
  costs.sort((a, b) => (a.distOi ?? 0) - (b.distOi ?? 0));

  const fundPush = [];
  for (const e of enriched) {
    if (e.oi24 == null || e.rs == null) continue;
    let tier = null;
    if (e.oi24 > 20 && e.rs > 5) tier = "强";
    else if (e.oi24 > 12 && e.rs > 3) tier = "观察";
    if (!tier) continue;
    const score = Math.max(0, Math.min(100, Math.round((Math.min(e.oi24, 80) / 80) * 55 + (Math.min(Math.max(e.rs, 0), 25) / 25) * 45)));
    fundPush.push({
      symbol: e.base,
      last: e.last,
      chg24: e.chg24,
      oi24: e.oi24,
      rs: e.rs,
      funding8h: e.funding8h,
      vr: e.vr,
      score,
      tier,
      stage: stageOf(e, store),
    });
  }
  fundPush.sort((a, b) => b.score - a.score || b.oi24 - a.oi24);

  const oiLead = [];
  for (const e of enriched) {
    const c1 = closesOf(store, e.symbol, "1h");
    const c4 = closesOf(store, e.symbol, "4h");
    const q4 = klineParts(store[e.symbol]?.["4h"]).q;
    const chg1h = c1.length >= 2 ? pct(c1[c1.length - 1], c1[c1.length - 2]) : null;
    const chg4h = c4.length >= 2 ? pct(c4[c4.length - 1], c4[c4.length - 2]) : null;
    let vol4x = null;
    if (q4.length >= 20) {
      const avg = q4.slice(-20, -1).reduce((s, v) => s + v, 0) / 19;
      vol4x = avg > 0 ? q4[q4.length - 1] / avg : null;
    }
    const fast = e.oi1h != null && e.oi1h >= 8 && chg1h != null && chg1h >= 4 && e.vr && e.vr >= 2;
    const slow = e.oi6h != null && e.oi6h >= 15 && chg4h != null && chg4h >= 3 && vol4x && vol4x >= 3;
    const watch = !fast && !slow && ((e.oi6h != null && e.oi6h >= 10) || (e.oi1h != null && e.oi1h >= 6));
    if (!fast && !slow && !watch) continue;
    oiLead.push({
      symbol: e.base,
      last: e.last,
      chg24: e.chg24,
      chg4h,
      oi1h: e.oi1h,
      oi6h: e.oi6h,
      vol4x,
      vr: e.vr,
      qVol: e.qVol,
      status: fast ? "快档命中" : slow ? "慢档命中" : "观察",
    });
  }
  oiLead.sort((a, b) => {
    const rank = { 快档命中: 0, 慢档命中: 1, 观察: 2 };
    return rank[a.status] - rank[b.status] || (b.oi6h || 0) - (a.oi6h || 0);
  });

  const ignite = [];
  const downIgnite = [];
  for (const e of enriched) {
    const up = ignition(e, store, "15m", "up") || ignition(e, store, "5m", "up");
    if (up) ignite.push(up);
    const dn = ignition(e, store, "15m", "down") || ignition(e, store, "5m", "down");
    if (dn) {
      dn.stage = stageOf(e, store);
      downIgnite.push(dn);
    }
  }
  ignite.sort((a, b) => b.volx - a.volx);
  downIgnite.sort((a, b) => a.body - b.body);

  const turnover = enriched
    .filter((e) => e.turnover != null && e.mcap && e.mcap >= 1_000_000)
    .sort((a, b) => b.turnover - a.turnover)
    .slice(0, 20)
    .map((e) => ({
      symbol: e.base,
      turnover: e.turnover,
      qVol: e.qVol,
      mcap: e.mcap,
      mcapSource: e.mcapSource,
      chg24: e.chg24,
      vr: e.vr,
      stage: stageOf(e, store),
    }));
  if (!turnover.length) gaps.push("天量换手：本轮没有可用的流通市值，未生成换手率榜。");

  const yidong = enriched
    .filter((e) => e.vr && e.vr > 3 && e.oi24 != null && e.oi24 > 0)
    .sort((a, b) => b.vr - a.vr)
    .slice(0, 30)
    .map((e) => ({
      symbol: e.base,
      last: e.last,
      vr: e.vr,
      oi24: e.oi24,
      rs: e.rs,
      chg24: e.chg24,
      qVol: e.qVol,
      stage: stageOf(e, store),
    }));

  const deep = [];
  for (const e of enriched) {
    if (e.athPct == null || e.athPct > -80) continue;
    const dkl = dailyMap[e.symbol] || store[e.symbol]?.["1d"];
    let distLow30 = null;
    if (dkl && dkl.length >= 10) {
      const lows = dkl.slice(-30).map((k) => Number(k[3]));
      const low30 = Math.min(...lows);
      distLow30 = pct(e.last, low30);
    }
    const score =
      Math.min(5, Math.abs(e.athPct) / 20) +
      (e.listedDays != null && e.listedDays < 365 ? 0.4 : 0) +
      (e.oi24 != null && e.oi24 > 0 ? 0.3 : 0) +
      (e.vr && e.vr > 1.5 ? 0.3 : 0);
    deep.push({
      symbol: e.base,
      last: e.last,
      athPct: e.athPct,
      listedDays: e.listedDays,
      chg24: e.chg24,
      vr: e.vr,
      oi6h: e.oi6h,
      oi24: e.oi24,
      distLow30,
      score,
    });
  }
  deep.sort((a, b) => b.score - a.score);
  const deepTop = deep.slice(0, 15);
  if (!deepTop.length) gaps.push("深跌临界：本轮缺少 ATH 回撤数据，未生成该榜。");

  const strongSignals = enriched
    .filter((e) => e.vr && e.vr >= 8 && e.chg24 != null && Math.abs(e.chg24) >= 10)
    .sort((a, b) => b.vr - a.vr)
    .map((e) => {
      const c1 = closesOf(store, e.symbol, "1h");
      const q1 = klineParts(store[e.symbol]?.["1h"]).q;
      const chg1h = c1.length >= 2 ? pct(c1[c1.length - 1], c1[c1.length - 2]) : null;
      let hourVol = null;
      if (q1.length >= 20) {
        const avg = q1.slice(-20, -1).reduce((s, v) => s + v, 0) / 19;
        hourVol = avg > 0 ? q1[q1.length - 1] / avg : null;
      }
      return {
        symbol: e.base,
        last: e.last,
        chg24: e.chg24,
        vr: e.vr,
        chg1h,
        hourVol,
        trigger: "量比爆发",
        qVol: e.qVol,
      };
    });

  function watchRow(sym) {
    const e = bySym.get(sym);
    if (!e) return null;
    const c4 = closesOf(store, sym, "4h");
    const c1 = closesOf(store, sym, "1h");
    const chg4h = c4.length >= 2 ? pct(c4[c4.length - 1], c4[c4.length - 2]) : null;
    const chg1h = c1.length >= 2 ? pct(c1[c1.length - 1], c1[c1.length - 2]) : null;
    const d5 = distOf(store, sym, "5m");
    const d4 = distOf(store, sym, "4h");
    const d1d = distOf(store, sym, "1d");
    const range = e.high - e.low;
    const pos = range > 0 ? ((e.last - e.low) / range) * 100 : 50;
    const signals = [];
    if (e.funding8h != null && Math.abs(e.funding8h) >= 0.01) signals.push("费率打满");
    if (e.vr && e.vr >= 1.8) signals.push("波动放大");
    let state = "震荡";
    if (chg4h != null && chg4h >= 1.5 && e.chg24 > 1) state = "加速上涨";
    else if (chg4h != null && chg4h <= -1.5 && e.chg24 < -1) state = "加速下跌";
    else if (d4 != null && d4 > 3 && e.chg24 > 1) state = "偏多";
    else if (d4 != null && d4 < -3 && e.chg24 < -1) state = "偏空";
    let trend = "震荡";
    if (d5 != null && d1d != null) {
      if (d5 > 0 && d1d > 0) trend = "短多长多";
      else if (d5 > 0 && d1d < 0) trend = "短多长平";
      else if (d5 < 0 && d1d < 0) trend = "短空长空";
      else trend = "短空长平";
    }
    return {
      symbol: e.base,
      last: e.last,
      chg24: e.chg24,
      chg4h,
      chg1h,
      vr: e.vr,
      oi6h: e.oi6h,
      oi24: e.oi24,
      funding8h: e.funding8h,
      d5,
      trend,
      state,
      signals: signals.length ? signals : ["无特别信号"],
      high: e.high,
      low: e.low,
      rangePos: pos,
    };
  }

  const watch = ["BTCUSDT", "ETHUSDT"].map(watchRow).filter(Boolean);

  const maBoard = [];
  for (const sym of maNeed) {
    const e = bySym.get(sym);
    if (!e) continue;
    const row = { symbol: e.base, last: e.last };
    const sides = [];
    for (const iv of ["5m", "15m", "1h", "4h", "6h", "8h", "12h", "1d"]) {
      const dist = distOf(store, sym, iv);
      const cross = lastCross(closesOf(store, sym, iv));
      row[iv] = dist;
      row[`${iv}Cross`] = cross ? `${cross.barsAgo} 根前刚穿越` : dist == null ? "" : "很久之前穿越";
      if (["4h", "12h", "1d"].includes(iv) && dist != null) sides.push(dist >= 0 ? 1 : -1);
    }
    const up = sides.filter((s) => s > 0).length;
    const dn = sides.filter((s) => s < 0).length;
    if (sides.length === 3 && up === 3) row.status = "全上";
    else if (sides.length === 3 && dn === 3) row.status = "全下";
    else if (sides.length) row.status = `${dn}下${up}上`;
    else row.status = "—";
    row.bounce = bounceLabel(store, sym);
    maBoard.push(row);
  }
  maBoard.sort((a, b) => {
    const order = { 全下: 0, "2下1上": 1, "1下2上": 2, 全上: 3 };
    return (order[a.status] ?? 9) - (order[b.status] ?? 9);
  });

  const steady = [];
  for (const e of enriched) {
    const p1 = partsOf(store, e.symbol, "1h");
    if (p1.c.length < 50) continue;
    const window = p1.c.slice(-48);
    const opens = p1.o.slice(-48);
    const chg48 = pct(window[window.length - 1], window[0]);
    if (chg48 == null || chg48 < 8) continue;
    const dd = maxDrawdown(window);
    if (dd == null || dd < -8) continue;
    const d15 = distOf(store, e.symbol, "15m");
    if (d15 == null || d15 < 0 || d15 > 25) continue;
    const yang = (window.filter((c, i) => c > opens[i]).length / window.length) * 100;
    if (yang < 45) continue;
    if (e.qVol < 1_000_000) continue;
    const oiRef = e.oi48 != null ? e.oi48 : e.oi24;
    if (oiRef == null || oiRef < 5) continue;
    steady.push({
      symbol: e.base,
      grade: chg48 >= 18 && dd >= -7.5 ? "强" : "中",
      last: e.last,
      chg24: e.chg24,
      chg48,
      maxDd: dd,
      d15,
      qVol: e.qVol,
      oi48: e.oi48,
      yang,
    });
  }
  steady.sort((a, b) => b.chg48 - a.chg48);

  progress("拉取大户多空比");
  const burstPool = enriched.filter((e) => e.qVol >= 2_000_000).slice(0, 50);
  const topTrader = {};
  let topDone = 0;
  await warmCacheKeys(burstPool.map((e) => `r|top|${e.symbol}`));
  let topIncomplete = false;
  await mapPool(burstPool, async (e) => {
    try {
      throwIfBanned();
      const key = `top|${e.symbol}`;
      const cached = cacheGet(ratioCache, key, 10 * 60 * 1000) || cacheGet(ratioCache, key, RESUME_MS);
      if (cached) {
        topTrader[e.symbol] = cached;
        return;
      }
      if (chunkDone()) {
        topIncomplete = true;
        topTrader[e.symbol] = null;
        return;
      }
      topTrader[e.symbol] = await binanceJson(`/futures/data/topLongShortPositionRatio?symbol=${e.symbol}&period=1h&limit=8`, { timeoutMs: 8000, retries: 1 });
      await remember("r", ratioCache, key, topTrader[e.symbol]);
    } catch (err) {
      rethrowIfBanned(err);
      topTrader[e.symbol] = cacheGet(ratioCache, `top|${e.symbol}`, RESUME_MS) || null;
    } finally {
      topDone = burstPool.filter((row) => topTrader[row.symbol]).length;
      progress(`大户多空比 ${topDone}/${burstPool.length}`, { phase: "top", cursor: topDone, total: burstPool.length, advanced: true });
    }
  }, 3);
  if (topIncomplete || (burstPool.some((e) => !topTrader[e.symbol] && !cacheGet(ratioCache, `top|${e.symbol}`, RESUME_MS)) && chunkDone())) {
    const partial = overlaySnapshot(lastPublished || boardBase, market.rows, market.liquid);
    await publish(partial, "boards");
    return partial;
  }

  const btc4 = distOf(store, "BTCUSDT", "4h");
  const burst = [];
  for (const e of enriched) {
    const d4 = distOf(store, e.symbol, "4h");
    const d12 = distOf(store, e.symbol, "12h");
    const d1 = distOf(store, e.symbol, "1d");
    if (d4 == null || d1 == null) continue;
    const longBias = d4 > 0 && d1 > 0 && (d12 == null || d12 > 0);
    const shortBias = d4 < 0 && d1 < 0 && (d12 == null || d12 < 0);
    if (!longBias && !shortBias) continue;
    if (e.oi1h == null || e.oi1h <= 1) continue;
    if (longBias && !(e.chg24 > 0)) continue;
    if (shortBias && !(e.chg24 < 0)) continue;
    const accel = (e.oi6h || 0) > 3;
    const tag = longBias ? (accel ? "多头新开·加速" : "多头偏多") : accel ? "空头新开·加速" : "空头偏空";
    const far = Math.abs(d4) > 20;
    const tt = topTrader[e.symbol];
    let whale = null;
    let whaleChg = null;
    if (tt && tt.length) {
      whale = num(tt[tt.length - 1].longAccount) * 100;
      if (tt.length >= 7) whaleChg = whale - num(tt[tt.length - 7].longAccount) * 100;
    }
    const c12 = closesOf(store, e.symbol, "12h");
    const rsi12 = rsi(c12, 14);
    let grade = "观察";
    if (accel && Math.abs(e.chg24) >= 8) grade = "中";
    if (btc4 != null && ((longBias && btc4 < 0) || (shortBias && btc4 > 0))) grade = "观察";
    const reasons = [
      tag,
      `OI 1h ${e.oi1h >= 0 ? "+" : ""}${e.oi1h.toFixed(1)}% / 6h ${e.oi6h == null ? "—" : `${e.oi6h >= 0 ? "+" : ""}${e.oi6h.toFixed(1)}%`}`,
      far ? `已跑远（4h 距 MA200 ${d4 >= 0 ? "+" : ""}${d4.toFixed(0)}%）` : null,
      btc4 != null && ((longBias && btc4 < 0) || (shortBias && btc4 > 0)) ? "逆 BTC 大方向，降级" : null,
      whale != null ? `大户多仓 ${whale.toFixed(0)}%${whaleChg == null ? "" : ` (${whaleChg >= 0 ? "+" : ""}${whaleChg.toFixed(1)}pp/6h)`}` : null,
    ].filter(Boolean);
    burst.push({
      symbol: e.base,
      side: longBias ? "多" : "空",
      tag,
      grade,
      d12,
      d4,
      rsi12,
      whale,
      whaleChg,
      oi1h: e.oi1h,
      oi6h: e.oi6h,
      chg24: e.chg24,
      vr: e.vr,
      last: e.last,
      far,
      reason: reasons.join(" / "),
    });
  }
  burst.sort((a, b) => Math.abs(b.oi1h || 0) + Math.abs(b.chg24 || 0) - (Math.abs(a.oi1h || 0) + Math.abs(a.chg24 || 0)));

  progress("计算踩踏预警");
  const takerNeed = enriched.filter((e) => e.qVol >= 8_000_000).slice(0, 80);
  const taker = {};
  let takerDone = 0;
  await warmCacheKeys(takerNeed.map((e) => `r|taker|${e.symbol}`));
  let takerIncomplete = false;
  await mapPool(takerNeed, async (e) => {
    try {
      throwIfBanned();
      const key = `taker|${e.symbol}`;
      const cached = cacheGet(ratioCache, key, 10 * 60 * 1000) || cacheGet(ratioCache, key, RESUME_MS);
      if (cached) {
        taker[e.symbol] = cached;
        return;
      }
      if (chunkDone()) {
        takerIncomplete = true;
        taker[e.symbol] = null;
        return;
      }
      taker[e.symbol] = await binanceJson(`/futures/data/takerlongshortRatio?symbol=${e.symbol}&period=1h&limit=3`, { timeoutMs: 8000, retries: 1 });
      await remember("r", ratioCache, key, taker[e.symbol]);
    } catch (err) {
      rethrowIfBanned(err);
      taker[e.symbol] = cacheGet(ratioCache, `taker|${e.symbol}`, RESUME_MS) || null;
    } finally {
      takerDone = takerNeed.filter((row) => taker[row.symbol]).length;
      progress(`主动买卖比 ${takerDone}/${takerNeed.length}`, { phase: "taker", cursor: takerDone, total: takerNeed.length, advanced: true });
    }
  }, 3);
  if (takerIncomplete || (takerNeed.some((e) => !taker[e.symbol] && !cacheGet(ratioCache, `taker|${e.symbol}`, RESUME_MS)) && chunkDone())) {
    const partial = overlaySnapshot(lastPublished || boardBase, market.rows, market.liquid);
    await publish(partial, "boards");
    return partial;
  }

  const stampedes = [];
  for (const e of enriched) {
    const td = taker[e.symbol];
    let buyPct = null;
    if (td && td.length) {
      const last = td[td.length - 1];
      const buy = num(last.buyVol) || 0;
      const sell = num(last.sellVol) || 0;
      buyPct = buy + sell > 0 ? (buy / (buy + sell)) * 100 : null;
    }
    const fr = e.funding8h || 0;
    if (Math.abs(fr) >= 0.1 && e.oi24 != null && e.oi24 >= 50 && Math.abs(e.chg24) >= 10) {
      const tag = fr < 0 && e.chg24 > 0 ? "空头被挤" : fr > 0 && e.chg24 < 0 ? "多头拥挤" : "极端费率";
      stampedes.push({
        symbol: e.base,
        tag,
        last: e.last,
        chg24: e.chg24,
        buyPct,
        oi1h: e.oi1h,
        oi6h: e.oi6h,
        oi5d: e.oi5d,
        funding8h: e.funding8h,
        reason: `费率 ${fr.toFixed(3)}%/8h；OI 24h ${e.oi24.toFixed(0)}%；24h ${e.chg24.toFixed(1)}%`,
      });
      continue;
    }
    const oiElev = (e.oi5d != null ? e.oi5d : e.oi24) >= 15;
    if (fr > 0.01 && oiElev && buyPct != null && buyPct <= 45 && ((e.oi1h != null && e.oi1h <= -1.5) || (e.oi6h != null && e.oi6h <= -3))) {
      stampedes.push({
        symbol: e.base,
        tag: "多单拥挤",
        last: e.last,
        chg24: e.chg24,
        buyPct,
        oi1h: e.oi1h,
        oi6h: e.oi6h,
        oi5d: e.oi5d,
        funding8h: e.funding8h,
        reason: `费率偏正；持仓相对${e.oi5d != null ? "5日前" : "24h"}抬升；1h 主动买 ${buyPct.toFixed(0)}%；开始减仓`,
      });
    }
  }

  let cross = [];
  let hlError = null;
  try {
    progress("对照 Hyperliquid", { phase: "hl", cursor: 1, total: 1, advanced: true });
    const hl = await fetchJson("https://api.hyperliquid.xyz/info", {
      method: "POST",
      body: { type: "metaAndAssetCtxs" },
    });
    const universe = hl?.[0]?.universe || [];
    const ctxs = hl?.[1] || [];
    const hlMap = new Map();
    universe.forEach((u, i) => {
      const ctx = ctxs[i] || {};
      hlMap.set(u.name, {
        oi: num(ctx.openInterest) || 0,
        funding: num(ctx.funding) || 0,
        mark: num(ctx.markPx) || 0,
        dayNtlVlm: num(ctx.dayNtlVlm) || 0,
      });
    });
    for (const e of enriched.slice(0, 180)) {
      const name = hlCoinName(e.base, hlMap);
      if (!name) continue;
      const h = hlMap.get(name);
      if (!h || h.mark <= 0) continue;
      const hlOiVal = h.oi * h.mark;
      const bnOiVal = e.oiValue || 0;
      const total = bnOiVal + hlOiVal;
      const share = total > 0 ? (hlOiVal / total) * 100 : null;
      if (share == null || share < 1) continue;
      const volShare = e.qVol + h.dayNtlVlm > 0 ? (h.dayNtlVlm / (e.qVol + h.dayNtlVlm)) * 100 : null;
      const bnDaily = (e.funding8h || 0) * 3;
      const hlDaily = h.funding * 100 * 24;
      cross.push({
        symbol: e.base,
        bnOi: bnOiVal,
        hlOi: hlOiVal,
        hlShare: share,
        hlVolShare: volShare,
        bnFundingDaily: bnDaily,
        hlFundingDaily: hlDaily,
        fundingDiff: hlDaily - bnDaily,
        premium: pct(h.mark, e.mark),
      });
    }
    cross.sort((a, b) => b.hlShare - a.hlShare);
    cross = cross.slice(0, 25);
  } catch (err) {
    hlError = err.message;
    gaps.push(`跨所对照暂不可用：${err.message}`);
  }

  let gold = { available: false, reason: "未能取得黄金期货数据" };
  try {
    progress("拉取黄金与 CFTC", { phase: "gold", cursor: 1, total: 1, advanced: true });
    const [gc1d, gc1h, gc4h] = await Promise.all([
      fetchJson("https://query1.finance.yahoo.com/v8/finance/chart/GC=F?interval=1d&range=3mo"),
      fetchJson("https://query1.finance.yahoo.com/v8/finance/chart/GC=F?interval=1h&range=10d"),
      fetchJson("https://query1.finance.yahoo.com/v8/finance/chart/GC=F?interval=1h&range=1mo"),
    ]);
    const d = yahooBars(gc1d);
    const h = yahooBars(gc1h);
    const last = d.meta.regularMarketPrice || d.bars.at(-1)?.c;
    const prev = d.bars.length >= 2 ? d.bars[d.bars.length - 2].c : d.meta.chartPreviousClose;
    const chg24 = pct(last, prev);
    const hCloses = h.bars.map((b) => b.c);
    const chg1h = hCloses.length >= 2 ? pct(hCloses.at(-1), hCloses.at(-2)) : null;
    const chg4h = h.bars.length >= 5 ? pct(h.bars.at(-1).c, h.bars.at(-5).c) : null;
    const vols = d.bars.map((b) => b.v).filter((v) => v > 0);
    const todayVol = d.bars.at(-1)?.v || 0;
    const avgVol = vols.slice(-7, -1).reduce((s, v) => s + v, 0) / Math.max(1, vols.slice(-7, -1).length);
    const vr = avgVol > 0 ? todayVol / avgVol : null;
    const atrAbs = atr(d.bars.map((b) => b.h), d.bars.map((b) => b.l), d.bars.map((b) => b.c), 14);
    const atrPct = atrAbs && last ? (atrAbs / last) * 100 : null;
    const last20 = d.bars.slice(-20);
    const hi20 = Math.max(...last20.map((b) => b.h));
    const lo20 = Math.min(...last20.map((b) => b.l));
    const day = d.bars.at(-1);
    const pos = day && day.h > day.l ? ((last - day.l) / (day.h - day.l)) * 100 : null;
    const maFast = sma(d.bars.map((b) => b.c), 20);
    const maSlow = sma(d.bars.map((b) => b.c), 60);
    let trend = "震荡";
    if (maFast && maSlow) {
      if (last > maFast && maFast > maSlow) trend = "短多长多";
      else if (last > maFast && maFast < maSlow) trend = "短多长空";
      else if (last < maFast && maFast < maSlow) trend = "短空长空";
      else trend = "短空长多";
    }
    const signals = [];
    if (vr && vr >= 1.8) signals.push("量比异动");
    if (atrPct && atrPct >= 1.2) signals.push("波动剧烈");
    if (last >= hi20 * 0.998) signals.push("靠近20日高");
    if (last <= lo20 * 1.002) signals.push("靠近20日低");
    gold = {
      available: true,
      source: "Yahoo Finance COMEX GC=F",
      last,
      chg24,
      chg4h,
      chg1h,
      vr,
      atrPct,
      trend,
      hi20,
      lo20,
      distHi: pct(last, hi20),
      distLo: pct(last, lo20),
      pos,
      signals: signals.length ? signals : ["无信号"],
    };
  } catch (err) {
    gold = { available: false, reason: `黄金期货数据失败：${err.message}` };
    gaps.push(gold.reason);
  }

  let cftc = { available: false, reason: "未能取得 CFTC 黄金持仓" };
  try {
    const rowsCftc = await fetchJson(
      "https://publicreporting.cftc.gov/resource/6dca-aqww.json?$where=cftc_contract_market_code='088691'&$order=report_date_as_yyyy_mm_dd%20DESC&$limit=2",
    );
    if (rowsCftc?.length) {
      const a = rowsCftc[0];
      const b = rowsCftc[1];
      const specNet = Number(a.noncomm_positions_long_all) - Number(a.noncomm_positions_short_all);
      const specNetPrev = b ? Number(b.noncomm_positions_long_all) - Number(b.noncomm_positions_short_all) : null;
      cftc = {
        available: true,
        date: String(a.report_date_as_yyyy_mm_dd).slice(0, 10),
        specNet,
        specChange: specNetPrev == null ? null : specNet - specNetPrev,
        commNet: Number(a.comm_positions_long_all) - Number(a.comm_positions_short_all),
        oi: Number(a.open_interest_all),
      };
    }
  } catch (err) {
    cftc = { available: false, reason: `CFTC 数据失败：${err.message}` };
    gaps.push(cftc.reason);
  }

  const paxg = bySym.get("PAXGUSDT");
  const goldSpot = paxg
    ? { last: paxg.last, chg24: paxg.chg24, vr: paxg.vr, note: "币安 PAXGUSDT，代币化黄金，作为对照" }
    : null;

  let nasdaq = { available: false, reason: "未能取得纳指期货数据" };
  try {
    progress("拉取纳指期货", { phase: "nq", cursor: 1, total: 1, advanced: true });
    const [nq5, nq15, nq1h, nq1d] = await Promise.all([
      fetchJson("https://query1.finance.yahoo.com/v8/finance/chart/NQ=F?interval=5m&range=10d"),
      fetchJson("https://query1.finance.yahoo.com/v8/finance/chart/NQ=F?interval=15m&range=1mo"),
      fetchJson("https://query1.finance.yahoo.com/v8/finance/chart/NQ=F?interval=1h&range=1y"),
      fetchJson("https://query1.finance.yahoo.com/v8/finance/chart/NQ=F?interval=1d&range=2y"),
    ]);
    const b5 = yahooBars(nq5).bars;
    const b15 = yahooBars(nq15).bars;
    const b1h = yahooBars(nq1h).bars;
    const b1d = yahooBars(nq1d).bars;
    const last = yahooBars(nq1h).meta.regularMarketPrice || b1h.at(-1)?.c;
    let basis = null;
    try {
      const ndx = yahooBars(await fetchJson("https://query1.finance.yahoo.com/v8/finance/chart/%5ENDX?interval=1d&range=5d"));
      const spot = ndx.meta.regularMarketPrice || ndx.bars.at(-1)?.c;
      if (spot && last) basis = pct(last, spot);
    } catch {
      basis = null;
    }
    nasdaq = {
      available: true,
      last,
      basis,
      rows: [
        { iv: "5m", ...tfSnapshot(b5) },
        { iv: "15m", ...tfSnapshot(b15) },
        { iv: "1h", ...tfSnapshot(b1h) },
        { iv: "4h", ...tfSnapshot(resample(b1h, 4)) },
        { iv: "6h", ...tfSnapshot(resample(b1h, 6)) },
        { iv: "8h", ...tfSnapshot(resample(b1h, 8)) },
        { iv: "12h", ...tfSnapshot(resample(b1h, 12)) },
        { iv: "1d", ...tfSnapshot(b1d) },
      ],
    };
  } catch (err) {
    nasdaq = { available: false, reason: `纳指期货数据失败：${err.message}` };
    gaps.push(nasdaq.reason);
  }

  const vr4 = enriched.filter((e) => e.vr && e.vr >= 4).length;
  const upPct = enriched.length ? (enriched.filter((e) => e.chg24 > 0).length / enriched.length) * 100 : 0;
  const temperature = vr4 < 8 ? "冷" : vr4 < 25 ? "温" : "热";
  const movers = enriched.filter((e) => e.chg24 != null && e.chg24 >= 3).length;
  const cross5m = maBoard.filter((r) => r["5mCross"] && r["5mCross"].includes("根前")).length;
  const hottest = [...enriched].filter((e) => e.vr).sort((a, b) => b.vr * Math.max(b.chg24 || 0, 0) - a.vr * Math.max(a.chg24 || 0, 0))[0];
  const dangerous = costs.find((c) => c.distOi != null);

  const resonanceMap = new Map();
  const mark = (symbol, board) => {
    const cur = resonanceMap.get(symbol) || { symbol, boards: [] };
    if (!cur.boards.includes(board)) cur.boards.push(board);
    resonanceMap.set(symbol, cur);
  };
  picks.forEach((x) => mark(x.symbol, "今日精选"));
  fundPush.filter((x) => x.tier === "强").forEach((x) => mark(x.symbol, "资金强档"));
  yidong.forEach((x) => mark(x.symbol, "异动榜"));
  ignite.forEach((x) => mark(x.symbol, "刚起爆"));
  const resonance = [...resonanceMap.values()]
    .filter((x) => x.boards.length >= 2)
    .map((x) => {
      const e = enriched.find((r) => r.base === x.symbol);
      return { ...x, last: e?.last ?? null, chg24: e?.chg24 ?? null, vr: e?.vr ?? null, count: x.boards.length };
    })
    .sort((a, b) => b.count - a.count || (b.vr || 0) - (a.vr || 0));

  gaps.push("沪金 AU0 公开接口本轮不可用，黄金板块以 COMEX GC=F 与 CFTC 持仓为主。");
  if (getBinanceHost()) gaps.push(`币安数据入口：${getBinanceHost()}`);
  if (missingKlines) gaps.push(`本轮有 ${missingKlines} 组 K 线未取到，对应均线格子会显示为空。`);

  const boardsUpdatedAt = shanghaiNow();
  const boardsUpdatedAtMs = Date.now();
  let snapshot = applyPickFreshness({
    generatedAt: boardsUpdatedAt,
    quotesUpdatedAt: marketMemo.at ? shanghaiNow(new Date(marketMemo.at)) : boardsUpdatedAt,
    quotesUpdatedAtMs: marketMemo.at || boardsUpdatedAtMs,
    boardsUpdatedAt,
    boardsUpdatedAtMs,
    boardsStale: false,
    timezone: "Asia/Shanghai",
    refreshSeconds: 300,
    universe: enriched.length,
    liquid: liquid.length,
    temperature,
    vr4,
    upPct,
    movers,
    fundStrong: fundPush.filter((x) => x.tier === "强").length,
    cross5m,
    picksCount: picks.length,
    igniteDown: downIgnite.length,
    strongCount: strongSignals.length,
    hottest: hottest
      ? { symbol: hottest.base, chg24: hottest.chg24, vr: hottest.vr }
      : null,
    dangerous: dangerous
      ? { symbol: dangerous.symbol, distOi: dangerous.distOi, tag: dangerous.tag }
      : null,
    picks,
    fib: fib.slice(0, 30),
    costs: costs.slice(0, 20),
    strongSignals,
    fundPush: fundPush.slice(0, 40),
    oiLead: oiLead.slice(0, 20),
    ignite: ignite.slice(0, 15),
    downIgnite: downIgnite.slice(0, 15),
    turnover,
    yidong,
    deep: deepTop,
    watch,
    gold,
    cftc,
    goldSpot,
    nasdaq,
    maBoard: maBoard.slice(0, 40),
    cross,
    hlError,
    steady: steady.slice(0, 20),
    burst: burst.slice(0, 20),
    stampedes,
    resonance,
    negFundingRise: previous?.negFundingRise || [],
    negFundingRiseError: previous?.negFundingRiseError || null,
    negFundingRiseUpdatedAt: previous?.negFundingRiseUpdatedAt || null,
    negFundingRiseNote: previous?.negFundingRiseNote || null,
    gaps,
    notes: {
      volumeRatio: "量比 = 近24h成交额 ÷ 前6个完整日成交额均值",
      oi: "OI 变化来自币安公开持仓历史，1小时粒度，可回看约5天",
      picks: "多头：量比>2.5、OI24h>15%、5m距MA200在−0.3%~+3.5%、24h涨幅1%~30%。空头：昨日领涨后跌破5m MA200。止损取「5m MA200 破 0.5% / 近 3 根 5m 极值 / 1.5×ATR」里最保守的那个，目标固定 2R。止损距离超过 6% 的标的剔除。",
    },
  });
  snapshot = attachGainers(snapshot, rows);
  await refreshNegFundingRise(market?.rows || rows, market?.premMap);
  snapshot = applyNegFundingRise(snapshot);
  boardBase = snapshot;
  await publish(snapshot, "complete");
  return snapshot;
  } catch (err) {
    if (lastPublished?.generatedAt && Array.isArray(lastPublished?.watch) && lastPublished.watch.length) {
      return lastPublished;
    }
    throw err;
  }
}
