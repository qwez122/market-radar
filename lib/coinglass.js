import crypto from "node:crypto";
import zlib from "node:zlib";

const HOME_URL = "https://capi.coinglass.com/api/fundingRate/v2/home";
const MARKETS_URL = "https://capi.coinglass.com/api/home/v2/coinMarkets";
const CACHE_MS = 5 * 60 * 1000;
const LEGACY_KEYS = {
  55: "170b070da9654622",
  66: "d6537d845a964081",
  77: "863f08689c97435b",
};

const cache = globalThis.__RADAR_COINGLASS_CACHE__ || { at: 0, data: null, error: null };
globalThis.__RADAR_COINGLASS_CACHE__ = cache;

function headers(cacheTs) {
  return {
    Accept: "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "cache-ts-v2": cacheTs,
    encryption: "true",
    language: "zh",
    Origin: "https://www.coinglass.com",
    Referer: "https://www.coinglass.com/",
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Chrome/125.0.0.0 Safari/537.36",
  };
}

function deriveKey0(v, url, cacheTs, timeHeader) {
  let constant = "";
  if (v === "0") constant = cacheTs;
  else if (v === "1") constant = new URL(url).pathname;
  else if (v === "2") constant = timeHeader;
  else constant = LEGACY_KEYS[v] || "";
  if (!constant) throw new Error(`CoinGlass 解密版本无法识别：v=${v}`);
  return Buffer.from(constant, "utf8").toString("base64").slice(0, 16);
}

function aesEcbDecrypt(key, payload) {
  const decipher = crypto.createDecipheriv("aes-128-ecb", Buffer.from(key, "utf8"), null);
  return Buffer.concat([decipher.update(payload), decipher.final()]);
}

function decryptBody(bodyText, userToken, v, url, cacheTs, timeHeader) {
  const outer = JSON.parse(bodyText);
  if (!outer?.data || typeof outer.data !== "string") {
    throw new Error("CoinGlass 返回了无法解密的正文");
  }
  const key0 = deriveKey0(String(v), url, cacheTs, timeHeader || "");
  const actualKey = zlib.gunzipSync(aesEcbDecrypt(key0, Buffer.from(userToken, "base64"))).toString("utf8");
  const plain = zlib.gunzipSync(aesEcbDecrypt(actualKey, Buffer.from(outer.data, "base64"))).toString("utf8");
  return JSON.parse(plain);
}

async function fetchCoinGlass(url, timeoutMs = 15000) {
  const cacheTs = String(Date.now());
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const res = await fetch(url, { headers: headers(cacheTs), signal: ctrl.signal, cache: "no-store" });
    const text = await res.text();
    if (!res.ok) throw new Error(`CoinGlass HTTP ${res.status} ${url}`);
    const user = res.headers.get("user");
    const v = res.headers.get("v");
    if (user && v) return decryptBody(text, user, v, url, cacheTs, res.headers.get("time") || "");
    return JSON.parse(text);
  } finally {
    clearTimeout(timer);
  }
}

function num(v) {
  const n = typeof v === "number" ? v : parseFloat(v);
  return Number.isFinite(n) ? n : null;
}

function binanceUsdtRate(row) {
  const list = Array.isArray(row?.uMarginList) ? row.uMarginList : [];
  const hit = list.find((item) => item?.exchangeName === "Binance" && item.rate != null);
  if (!hit) return null;
  return {
    funding: num(hit.rate),
    intervalHours: num(hit.fundingIntervalHours),
  };
}

async function loadMarkets() {
  const first = await fetchCoinGlass(`${MARKETS_URL}?pageNum=1&pageSize=100&ex=Binance`);
  const list = Array.isArray(first?.list) ? [...first.list] : [];
  const total = Number(first?.total) || list.length;
  const pages = Math.max(1, Math.ceil(total / 100));
  const rest = [];
  for (let page = 2; page <= pages; page += 1) rest.push(page);
  const chunks = await Promise.all(rest.map((page) => fetchCoinGlass(`${MARKETS_URL}?pageNum=${page}&pageSize=100&ex=Binance`)));
  for (const next of chunks) {
    if (Array.isArray(next?.list)) list.push(...next.list);
  }
  const map = new Map();
  for (const item of list) {
    if (item?.symbol) map.set(String(item.symbol).toUpperCase(), item);
  }
  return map;
}

export async function loadCoinGlassFundingBoard({ force = false } = {}) {
  if (!force && cache.data && Date.now() - cache.at < CACHE_MS) return cache.data;
  try {
    const [home, markets] = await Promise.all([
      fetchCoinGlass(HOME_URL),
      loadMarkets().catch((err) => ({ error: err?.message || String(err) })),
    ]);
    if (!Array.isArray(home) || !home.length) throw new Error("CoinGlass 资金费率列表为空");
    const marketMap = markets instanceof Map ? markets : new Map();
    const marketError = markets instanceof Map ? null : markets?.error || "CoinGlass 行情涨跌幅暂不可用";
    const bySymbol = new Map();
    for (const row of home) {
      const symbol = String(row?.symbol || "").toUpperCase();
      if (!symbol) continue;
      const bn = binanceUsdtRate(row);
      if (!bn || bn.funding == null) continue;
      const market = marketMap.get(symbol);
      bySymbol.set(symbol, {
        symbol,
        fundingCg: bn.funding,
        intervalHours: bn.intervalHours,
        lastCg: num(row.uIndexPrice) ?? num(row.uPrice),
        chg24Cg: market ? num(market.h24PriceChangePercent) : null,
        pricePeriod: market && num(market.h24PriceChangePercent) != null ? "CoinGlass 24h" : null,
      });
    }
    const data = {
      bySymbol,
      updatedAtMs: Date.now(),
      marketError,
      source: "CoinGlass 公开页 fundingRate/v2/home + coinMarkets（Binance USDT）",
    };
    cache.at = Date.now();
    cache.data = data;
    cache.error = null;
    return data;
  } catch (err) {
    cache.error = err?.message || String(err);
    if (cache.data) return { ...cache.data, stale: true, error: cache.error };
    throw err;
  }
}

export function buildNegFundingRise(rows, board) {
  const out = [];
  if (!board?.bySymbol) return out;
  for (const row of rows || []) {
    const cg = board.bySymbol.get(String(row.base || "").toUpperCase());
    if (!cg || cg.fundingCg == null || !(cg.fundingCg < 0)) continue;
    const chg24Cg = cg.chg24Cg;
    const chg24 = row.chg24;
    const rising = chg24Cg != null ? chg24Cg > 0 : chg24 != null && chg24 > 0;
    if (!rising) continue;
    out.push({
      symbol: row.base,
      last: row.last,
      fundingCg: cg.fundingCg,
      intervalHours: cg.intervalHours,
      chg24Cg,
      chg24,
      qVol: row.qVol,
      pricePeriod: chg24Cg != null ? "24h" : "币安24h",
      funding8h: row.funding8h,
    });
  }
  out.sort((a, b) => a.fundingCg - b.fundingCg || (b.chg24Cg ?? b.chg24 ?? 0) - (a.chg24Cg ?? a.chg24 ?? 0));
  return out;
}
