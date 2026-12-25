import fs from "node:fs";

const STATE_PATH = "/tmp/market-radar-state.json";
const OWNER = globalThis.__RADAR_OWNER__ || `${process.pid}-${Math.random().toString(16).slice(2)}`;
globalThis.__RADAR_OWNER__ = OWNER;

function emptyState() {
  return {
    payload: null,
    finished_at: 0,
    ban_until: 0,
    scan_lock_until: 0,
    scan_owner: null,
    scan_heartbeat: 0,
    scan_state: null,
  };
}

function readState() {
  try {
    const saved = JSON.parse(fs.readFileSync(STATE_PATH, "utf8"));
    return { ...emptyState(), ...saved };
  } catch {
    return emptyState();
  }
}

function writeState(state) {
  const tmp = `${STATE_PATH}.${process.pid}.${Date.now()}.tmp`;
  fs.writeFileSync(tmp, JSON.stringify(state));
  fs.renameSync(tmp, STATE_PATH);
}

export function fileStoreEnabled() {
  const databaseUrl = process.env.DATABASE_URL?.trim() ?? "";
  if (databaseUrl) return false;
  const published = (process.env.CURSOR_APP_ID?.trim() ?? "") !== "";
  return !published;
}

export async function readStore() {
  const state = readState();
  return {
    payload: state.payload,
    finished_at: state.finished_at,
    ban_until: state.ban_until,
    scan_lock_until: state.scan_lock_until,
    scan_owner: state.scan_owner,
    scan_heartbeat: state.scan_heartbeat,
    scan_state: state.scan_state,
  };
}

function snapshotOlder(incoming, current) {
  if (!incoming || !current) return false;
  const inBoards = Number(incoming.boardsUpdatedAtMs) || 0;
  const curBoards = Number(current.boardsUpdatedAtMs) || 0;
  if (inBoards !== curBoards) return inBoards < curBoards;
  const inQuotes = Number(incoming.quotesUpdatedAtMs) || 0;
  const curQuotes = Number(current.quotesUpdatedAtMs) || 0;
  return inQuotes > 0 && curQuotes > 0 && inQuotes < curQuotes;
}

export async function saveSnapshot(payload, finishedAt) {
  const state = readState();
  if (snapshotOlder(payload, state.payload)) return;
  state.payload = payload;
  state.finished_at = Number(finishedAt) || Date.now();
  writeState(state);
}

export async function saveBanUntil(banUntil) {
  const state = readState();
  state.ban_until = Math.max(Number(state.ban_until) || 0, Number(banUntil) || 0);
  writeState(state);
}

export async function saveScanState(scanState) {
  const state = readState();
  state.scan_state = scanState ?? null;
  writeState(state);
}

export async function readScanState() {
  return readState().scan_state ?? null;
}

export async function acquireScanLock(lockMs, staleMs = 180000) {
  const state = readState();
  const now = Date.now();
  const owner = state.scan_owner;
  const heartbeat = Number(state.scan_heartbeat) || 0;
  const free = !owner || owner === OWNER || heartbeat < now - staleMs;
  if (!free) return false;
  state.scan_lock_until = now + lockMs;
  state.scan_owner = OWNER;
  state.scan_heartbeat = now;
  writeState(state);
  return true;
}

export async function beatScanLock(lockMs = 180000) {
  const state = readState();
  if (state.scan_owner !== OWNER) return false;
  const now = Date.now();
  state.scan_heartbeat = now;
  state.scan_lock_until = now + lockMs;
  writeState(state);
  return true;
}

export async function releaseScanLock() {
  const state = readState();
  if (state.scan_owner !== OWNER) return;
  state.scan_lock_until = 0;
  state.scan_owner = null;
  state.scan_heartbeat = 0;
  writeState(state);
}

function memoryCache() {
  globalThis.__RADAR_FILE_CACHE__ ??= new Map();
  return globalThis.__RADAR_FILE_CACHE__;
}

export async function loadMarketCache(since) {
  const cut = Number(since) || 0;
  return [...memoryCache().entries()]
    .filter(([, row]) => Number(row.ts) >= cut)
    .map(([cache_key, row]) => ({ cache_key, payload: row.payload, ts: row.ts }));
}

function likeMatch(pattern, key) {
  const escaped = String(pattern || "").replace(/[.+^${}()|[\]\\]/g, "\\$&").replace(/%/g, ".*").replace(/_/g, ".");
  return new RegExp(`^${escaped}$`).test(key);
}

export async function loadMarketCacheLike(pattern, since) {
  const cut = Number(since) || 0;
  return [...memoryCache().entries()]
    .filter(([key, row]) => likeMatch(pattern, key) && Number(row.ts) >= cut)
    .map(([cache_key, row]) => ({ cache_key, payload: row.payload, ts: row.ts }));
}

export async function loadMarketCacheKeys(keys) {
  const cache = memoryCache();
  return (keys || [])
    .map((cache_key) => {
      const row = cache.get(cache_key);
      return row ? { cache_key, payload: row.payload, ts: row.ts } : null;
    })
    .filter(Boolean);
}

export async function saveMarketCache(cacheKey, payload, ts) {
  memoryCache().set(cacheKey, { payload, ts: Number(ts) || Date.now() });
}
