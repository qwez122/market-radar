import http from "node:http";
import https from "node:https";

const UA = "Mozilla/5.0 (compatible; MarketRadar/1.0)";
const httpsAgent = new https.Agent({ keepAlive: true, maxSockets: 3, maxFreeSockets: 3 });
const httpAgent = new http.Agent({ keepAlive: true, maxSockets: 3, maxFreeSockets: 3 });

const hosts = {
  binance: ["https://www.binance.com", "https://fapi.binance.com"],
};

let binanceHost = null;
let bannedUntil = 0;
let nextBinanceSlot = 0;
const waiters = [];
const active = new Map();
let activeSeq = 0;
const MAX_INFLIGHT = 3;
const BINANCE_GAP_MS = 180;
const WEIGHT_LIMIT = 1800;
const WEIGHT_WINDOW_MS = 60_000;
const OI_LIMIT = 700;
const OI_WINDOW_MS = 5 * 60_000;
const weightLog = [];
const oiLog = [];

export function getBinanceBanUntil() {
  return bannedUntil;
}

export function setBinanceBanUntil(until) {
  const value = Number(until) || 0;
  if (value > bannedUntil) bannedUntil = value;
}

function noteBan(status, text, retryAfter) {
  if (status !== 418 && status !== 429) return;
  const match = String(text || "").match(/banned until (\d{10,})/i);
  const retryMs = Number(retryAfter) > 0 ? Number(retryAfter) * 1000 : 0;
  const fallback = status === 418 ? 120_000 : 60_000;
  const until = match ? Number(match[1]) : Date.now() + Math.max(fallback, retryMs);
  if (until > bannedUntil) bannedUntil = until;
}

function banError() {
  const err = new Error(`Binance IP banned until ${new Date(bannedUntil).toISOString()}`);
  err.status = 418;
  return err;
}

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

function prune(log, windowMs) {
  const cut = Date.now() - windowMs;
  while (log.length && log[0].t < cut) log.shift();
}

function sumWeight(log) {
  return log.reduce((sum, item) => sum + item.w, 0);
}

export function binanceWeightOf(path) {
  if (path.startsWith("/fapi/v1/ticker/24hr") && !path.includes("symbol=")) return 40;
  if (path.startsWith("/fapi/v1/premiumIndex") && !path.includes("symbol=")) return 10;
  if (path.includes("/klines")) {
    const match = path.match(/[?&]limit=(\d+)/);
    const limit = match ? Number(match[1]) : 500;
    if (limit < 100) return 1;
    if (limit < 500) return 2;
    if (limit <= 1000) return 5;
    return 10;
  }
  return 1;
}

export function isBinanceDataPath(path) {
  return path.startsWith("/futures/data/");
}

async function waitForBudget(weight, dataEndpoint) {
  for (;;) {
    prune(weightLog, WEIGHT_WINDOW_MS);
    prune(oiLog, OI_WINDOW_MS);
    const weightOk = sumWeight(weightLog) + weight <= WEIGHT_LIMIT;
    const oiOk = !dataEndpoint || oiLog.length < OI_LIMIT;
    if (weightOk && oiOk) {
      const now = Date.now();
      weightLog.push({ t: now, w: weight });
      if (dataEndpoint) oiLog.push({ t: now, w: 1 });
      return;
    }
    await sleep(250);
  }
}

async function acquire(paceBinance = false, timeoutMs = 8000) {
  while (active.size >= MAX_INFLIGHT) {
    await new Promise((resolve) => waiters.push(resolve));
  }
  const id = ++activeSeq;
  active.set(id, { started: Date.now(), timeoutMs, abort: () => {} });
  if (paceBinance) {
    const now = Date.now();
    const wait = Math.max(0, nextBinanceSlot - now);
    nextBinanceSlot = Math.max(now, nextBinanceSlot) + BINANCE_GAP_MS;
    if (wait) await sleep(wait);
  }
  return id;
}

function releaseWaiter() {
  const next = waiters.shift();
  if (next) next();
}

function httpError(status, url, text) {
  const err = new Error(`HTTP ${status} ${url} ${String(text || "").slice(0, 120)}`);
  err.status = status;
  return err;
}

export function resetHttpPool() {
  for (const item of active.values()) {
    try {
      item.abort();
    } catch {
      /* request already closed */
    }
  }
  active.clear();
  while (waiters.length) releaseWaiter();
}

function requestJson(url, { method = "GET", body, timeoutMs = 8000, controller } = {}) {
  return new Promise((resolve, reject) => {
    const target = new URL(url);
    const lib = target.protocol === "http:" ? http : https;
    const payload = body ? JSON.stringify(body) : null;
    controller = controller || new AbortController();
    let settled = false;
    const finish = (fn, arg) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      fn(arg);
    };
    const req = lib.request(
      {
        protocol: target.protocol,
        hostname: target.hostname,
        port: target.port || undefined,
        path: `${target.pathname}${target.search}`,
        method,
        agent: target.protocol === "http:" ? httpAgent : httpsAgent,
        signal: controller.signal,
        headers: {
          "User-Agent": UA,
          Accept: "application/json",
          ...(payload
            ? { "Content-Type": "application/json", "Content-Length": Buffer.byteLength(payload) }
            : {}),
        },
      },
      (res) => {
        const chunks = [];
        res.on("data", (chunk) => chunks.push(chunk));
        res.on("end", () => {
          const text = Buffer.concat(chunks).toString("utf8");
          if (!res.statusCode || res.statusCode < 200 || res.statusCode >= 300) {
            noteBan(res.statusCode, text, res.headers["retry-after"]);
            finish(reject, httpError(res.statusCode || 0, url, text));
            return;
          }
          try {
            finish(resolve, JSON.parse(text));
          } catch (err) {
            finish(reject, err);
          }
        });
        res.on("error", (err) => finish(reject, err));
      },
    );
    const timer = setTimeout(() => {
      const err = new Error(`timeout ${timeoutMs}ms ${url}`);
      err.status = 0;
      controller.abort();
      req.destroy(err);
      finish(reject, err);
    }, timeoutMs);
    req.on("error", (err) => finish(reject, err));
    req.on("close", () => {
      if (!settled) {
        const err = new Error(`closed ${url}`);
        err.status = 0;
        finish(reject, err);
      }
    });
    if (payload) req.write(payload);
    req.end();
    controller.signal.addEventListener("abort", () => {
      req.destroy();
      const err = new Error(`aborted ${url}`);
      err.status = 0;
      finish(reject, err);
    });
  });
}

function sweepActive() {
  const now = Date.now();
  for (const [id, item] of active) {
    if (now - item.started <= item.timeoutMs + 1500) continue;
    try {
      item.abort();
    } catch {
      /* already closed */
    }
    active.delete(id);
    releaseWaiter();
  }
}

const sweeper = setInterval(sweepActive, 1000);
if (typeof sweeper.unref === "function") sweeper.unref();

export async function fetchJson(url, { method = "GET", body, timeoutMs = 8000, retries = 2, weight = 1, dataEndpoint = false } = {}) {
  let lastErr = null;
  const binance = url.includes("binance.com");
  for (let i = 0; i < retries; i += 1) {
    if (binance && bannedUntil > Date.now()) throw banError();
    if (binance) await waitForBudget(weight, dataEndpoint);
    const id = await acquire(binance, timeoutMs);
    const started = Date.now();
    const controller = new AbortController();
    const abort = () => controller.abort();
    active.set(id, { started, timeoutMs, abort });
    try {
      if (binance && bannedUntil > Date.now()) throw banError();
      let timer;
      try {
        return await Promise.race([
          requestJson(url, { method, body, timeoutMs, controller }),
          new Promise((_, reject) => {
            timer = setTimeout(() => {
              const err = new Error(`timeout ${timeoutMs}ms ${url}`);
              err.status = 0;
              abort();
              reject(err);
            }, timeoutMs + 500);
          }),
        ]);
      } finally {
        clearTimeout(timer);
      }
    } catch (err) {
      lastErr = err;
      const status = err?.status;
      if (status === 418 || status === 429 || bannedUntil > Date.now()) throw lastErr;
      const retryable = !status || status >= 500;
      if (!retryable || i >= retries - 1) throw lastErr;
      await sleep(250 * (i + 1));
    } finally {
      active.delete(id);
      releaseWaiter();
    }
  }
  throw lastErr;
}

export async function binanceJson(path, { timeoutMs = 8000, retries = 2 } = {}) {
  const weight = binanceWeightOf(path);
  const dataEndpoint = isBinanceDataPath(path);
  const order = binanceHost
    ? [binanceHost, ...hosts.binance.filter((h) => h !== binanceHost)]
    : hosts.binance;
  const errors = [];
  for (const host of order) {
    try {
      const data = await fetchJson(`${host}${path}`, { retries, timeoutMs, weight, dataEndpoint });
      binanceHost = host;
      return data;
    } catch (err) {
      errors.push(err?.message || String(err));
      if (binanceHost === host) binanceHost = null;
      if (err?.status === 418 || err?.status === 429 || bannedUntil > Date.now()) break;
      if (err?.status && err.status !== 451 && err.status !== 403) break;
    }
  }
  throw new Error(errors.join(" | "));
}

export async function mapPool(items, worker, concurrency = 3) {
  const out = new Array(items.length);
  let idx = 0;
  let failed = null;
  async function run() {
    while (idx < items.length && !failed) {
      const cur = idx;
      idx += 1;
      try {
        out[cur] = await worker(items[cur], cur);
      } catch (err) {
        failed = err;
        throw err;
      }
    }
  }
  const n = Math.max(1, Math.min(concurrency, items.length || 1));
  await Promise.all(Array.from({ length: n }, run));
  return out;
}

export function isBinanceBanned() {
  return bannedUntil > Date.now();
}

export function getBinanceHost() {
  return binanceHost;
}

export function binanceInflight() {
  sweepActive();
  return active.size;
}
