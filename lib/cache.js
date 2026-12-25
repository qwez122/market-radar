import fs from "node:fs";
import { computeRadar } from "./compute.js";
import { getBinanceBanUntil, resetHttpPool, setBinanceBanUntil } from "./http.js";
import {
  acquireScanLock,
  beatScanLock,
  readStore,
  releaseScanLock,
  saveBanUntil,
  saveScanState,
  saveSnapshot as saveDbSnapshot,
} from "./store.js";

const SNAPSHOT = "/tmp/radar-snapshot.json";

const state = globalThis.__RADAR_STATE__ || {
  data: null,
  error: null,
  computing: false,
  progress: "尚未开始",
  startedAt: 0,
  finishedAt: 0,
  loopStarted: false,
  generation: 0,
  progressAt: 0,
  symbolCursor: "",
  symbolProgressAt: 0,
  enrichmentIncomplete: false,
};
globalThis.__RADAR_STATE__ = state;

const FRESH_MS = 5 * 60 * 1000;
const BOARD_FRESH_MS = 20 * 60 * 1000;
const SYMBOL_STALL_MS = 90 * 1000;
const CHUNK_MS = 16000;
const LOCK_MS = 180 * 1000;
const WAIT_SLICE_MS = 20 * 1000;
const RETRY_MS = 20 * 1000;

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

function banned() {
  return getBinanceBanUntil() > Date.now();
}

function shanghaiStamp(ms) {
  return new Date(ms + 8 * 3600 * 1000).toISOString().replace("T", " ").slice(0, 19);
}

function banMessage() {
  return `币安限流，暂停拉取至 ${shanghaiStamp(getBinanceBanUntil())}`;
}

function usableSnapshot(data) {
  return Boolean(data?.generatedAt && data?.universe && Array.isArray(data?.watch) && data.watch.length);
}

function snapshotIsNewer(incoming, incomingFinished, current, currentFinished) {
  if (!usableSnapshot(incoming)) return false;
  if (!usableSnapshot(current)) return true;
  const inBoards = Number(incoming.boardsUpdatedAtMs) || 0;
  const curBoards = Number(current.boardsUpdatedAtMs) || 0;
  if (inBoards !== curBoards) return inBoards > curBoards;
  const inQuotes = Number(incoming.quotesUpdatedAtMs) || 0;
  const curQuotes = Number(current.quotesUpdatedAtMs) || 0;
  if (inQuotes !== curQuotes) return inQuotes > curQuotes;
  return (Number(incomingFinished) || 0) >= (Number(currentFinished) || 0);
}

function payloadOf(row) {
  if (!row?.payload) return null;
  if (typeof row.payload === "string") {
    try {
      return JSON.parse(row.payload);
    } catch {
      return null;
    }
  }
  return row.payload;
}

function scanStateOf(row) {
  const value = row?.scan_state;
  if (!value) return null;
  if (typeof value === "string") {
    try {
      return JSON.parse(value);
    } catch {
      return null;
    }
  }
  return value;
}

function boardsStaleOf(data) {
  const boardsMs = Number(data?.boardsUpdatedAtMs) || 0;
  if (!boardsMs) return true;
  return Date.now() - boardsMs > BOARD_FRESH_MS;
}

function quotesStaleOf(data) {
  const quotesMs = Number(data?.quotesUpdatedAtMs) || 0;
  if (!quotesMs) return true;
  return Date.now() - quotesMs > FRESH_MS;
}

function loadFileSnapshot() {
  if (state.data) return;
  try {
    const saved = JSON.parse(fs.readFileSync(SNAPSHOT, "utf8"));
    if (usableSnapshot(saved?.data) && saved.finishedAt) {
      state.data = saved.data;
      state.finishedAt = saved.finishedAt;
      state.progress = "完成";
    }
  } catch {
    /* no snapshot yet */
  }
}

function saveFileSnapshot() {
  try {
    fs.writeFileSync(SNAPSHOT, JSON.stringify({ data: state.data, finishedAt: state.finishedAt }));
  } catch {
    /* file snapshot is only a same-instance fallback */
  }
}

async function hydrate() {
  loadFileSnapshot();
  try {
    const row = await readStore();
    if (!row) return;
    if (row.ban_until) setBinanceBanUntil(Number(row.ban_until));
    const finishedAt = Number(row.finished_at) || 0;
    const payload = payloadOf(row);
    if (snapshotIsNewer(payload, finishedAt, state.data, state.finishedAt)) {
      state.data = payload;
      state.finishedAt = finishedAt;
    }
    const scanState = scanStateOf(row);
    if (scanState && scanState.complete === false) state.enrichmentIncomplete = true;
    if (scanState && scanState.complete === true && !boardsStaleOf(state.data)) state.enrichmentIncomplete = false;
    if (!state.computing) {
      if (state.enrichmentIncomplete || boardsStaleOf(state.data)) {
        state.progress = scanState?.progress || (state.progress && state.progress !== "完成" ? state.progress : "策略板块待重算");
      } else if (state.data) {
        state.progress = "完成";
      }
    }
  } catch {
    /* keep the in-memory or file snapshot if the store is unavailable */
  }
}

async function rememberBan() {
  const banUntil = getBinanceBanUntil();
  if (banUntil > Date.now()) await saveBanUntil(banUntil).catch(() => {});
}

function snapshotIsOlder(incoming, current) {
  if (!usableSnapshot(current) || !usableSnapshot(incoming)) return false;
  const inBoards = Number(incoming.boardsUpdatedAtMs) || 0;
  const curBoards = Number(current.boardsUpdatedAtMs) || 0;
  if (inBoards !== curBoards) return inBoards < curBoards;
  const inQuotes = Number(incoming.quotesUpdatedAtMs) || 0;
  const curQuotes = Number(current.quotesUpdatedAtMs) || 0;
  return inQuotes < curQuotes;
}

async function publishSnapshot(data, scanMeta) {
  if (!usableSnapshot(data)) return;
  if (snapshotIsOlder(data, state.data)) return;
  state.data = data;
  state.finishedAt = Date.now();
  state.enrichmentIncomplete = scanMeta ? scanMeta.complete === false : true;
  saveFileSnapshot();
  try {
    await saveDbSnapshot(data, state.finishedAt);
  } catch (err) {
    state.error = `快照未能写入共享存储：${err?.message || err}`;
  }
}

function noteSymbolProgress(cursor) {
  if (!cursor || cursor.advanced === false) return;
  const key = `${cursor.phase || ""}:${cursor.cursor ?? ""}`;
  if (!key || key === state.symbolCursor) return;
  state.symbolCursor = key;
  state.symbolProgressAt = Date.now();
  state.progressAt = state.symbolProgressAt;
}

function expireStuckScan() {
  if (!state.computing || !state.startedAt) return;
  const anchor = state.symbolProgressAt || state.startedAt;
  if (Date.now() - anchor <= SYMBOL_STALL_MS) return;
  state.generation += 1;
  state.computing = false;
  state.enrichmentIncomplete = true;
  state.error = "扫描超时，正在重试";
  state.progress = "扫描超时，正在重试";
  resetHttpPool();
  releaseScanLock().catch(() => {});
}

async function runCompute() {
  expireStuckScan();
  await hydrate();
  if (state.computing || banned()) return state.data;
  let locked = false;
  try {
    locked = await acquireScanLock(LOCK_MS);
  } catch {
    locked = false;
  }
  if (!locked) {
    if (!state.data) state.progress = "另一实例正在计算";
    return state.data;
  }
  const generation = state.generation + 1;
  state.generation = generation;
  state.computing = true;
  state.error = null;
  state.startedAt = Date.now();
  state.progressAt = state.startedAt;
  state.symbolProgressAt = state.startedAt;
  state.symbolCursor = "";
  state.progress = "开始计算";
  const beatTimer = setInterval(() => {
    if (state.generation !== generation || !state.computing) return;
    beatScanLock(LOCK_MS)
      .then(async (held) => {
        if (held || state.generation !== generation) return;
        const relocked = await acquireScanLock(LOCK_MS).catch(() => false);
        if (!relocked && state.generation === generation) {
          state.generation += 1;
          state.computing = false;
          state.enrichmentIncomplete = true;
          state.error = "扫描锁已失效，正在重试";
          state.progress = "扫描锁已失效，正在重试";
          resetHttpPool();
        }
      })
      .catch(() => {});
  }, 5000);
  try {
    const previous = state.data;
    const data = await computeRadar(
      (msg, cursor) => {
        if (state.generation !== generation) return;
        state.progress = msg;
        noteSymbolProgress(cursor);
      },
      {
        deadline: Date.now() + CHUNK_MS + 10000,
        budgetMs: CHUNK_MS,
        isCurrent: () => state.generation === generation,
        previous,
        bulkRefreshMs: FRESH_MS,
        onSnapshot: async (snapshot, scanMeta) => {
          if (state.generation !== generation) return;
          await publishSnapshot(snapshot, scanMeta);
        },
      },
    );
    if (state.generation !== generation) return state.data;
    if (!usableSnapshot(data) && !usableSnapshot(state.data)) {
      throw new Error(banned() ? banMessage() : "本轮结果不完整，保留上一轮数据");
    }
    if (usableSnapshot(data) && data !== state.data) await publishSnapshot(data, { complete: !state.enrichmentIncomplete });
    if (!state.enrichmentIncomplete && state.data?.boardsUpdatedAtMs && !boardsStaleOf(state.data)) {
      state.progress = "完成";
      state.error = null;
      await saveScanState({ complete: true, updatedAt: Date.now(), boardsUpdatedAtMs: data.boardsUpdatedAtMs }).catch(() => {});
    } else {
      state.enrichmentIncomplete = true;
      state.progress = state.progress || "指标续拉中";
    }
    return state.data;
  } catch (err) {
    if (state.generation !== generation) return state.data;
    await rememberBan();
    state.enrichmentIncomplete = true;
    state.error = banned() ? banMessage() : err?.message || String(err);
    state.progress = banned() ? banMessage() : state.data ? "刷新失败，仍显示上一轮" : "计算失败";
    if (state.data) return state.data;
    throw err;
  } finally {
    clearInterval(beatTimer);
    if (state.generation === generation) state.computing = false;
    await releaseScanLock().catch(() => {});
  }
}

function startCompute() {
  return runCompute().catch(() => state.data);
}

function retryDue() {
  if (!state.error || banned()) return false;
  return Date.now() - (state.startedAt || 0) > RETRY_MS;
}

function needsWork() {
  if (!state.data) return true;
  if (state.enrichmentIncomplete) return true;
  if (quotesStaleOf(state.data) || boardsStaleOf(state.data)) return true;
  return retryDue();
}

function startIfNeeded() {
  if (banned()) {
    if (!state.data) state.progress = banMessage();
    return Promise.resolve(state.data);
  }
  if (!state.computing && needsWork()) return startCompute();
  return Promise.resolve(state.data);
}

export function getRadarState() {
  expireStuckScan();
  const data = state.data;
  const quotesAgeMs = data?.quotesUpdatedAtMs ? Date.now() - Number(data.quotesUpdatedAtMs) : null;
  const boardsAgeMs = data?.boardsUpdatedAtMs ? Date.now() - Number(data.boardsUpdatedAtMs) : null;
  const boardsStale = boardsStaleOf(data);
  const ban = banned() ? banMessage() : null;
  return {
    data,
    error: ban || state.error,
    computing: state.computing,
    progress: ban && !state.computing ? ban : state.progress,
    ageMs: quotesAgeMs,
    stale: boardsStale,
    boardsStale,
    quotesStale: quotesStaleOf(data),
    quotesUpdatedAt: data?.quotesUpdatedAt || null,
    boardsUpdatedAt: data?.boardsUpdatedAt || null,
    quotesAgeMs,
    boardsAgeMs,
    refreshSeconds: 300,
    banUntil: banned() ? getBinanceBanUntil() : 0,
  };
}

async function waitForSlice() {
  const deadline = Date.now() + WAIT_SLICE_MS;
  while (!state.data && Date.now() < deadline) {
    if (!state.computing && !banned()) await startCompute();
    await sleep(250);
    if (!state.computing && state.error) break;
  }
}

function noDatabaseMode() {
  return !(process.env.DATABASE_URL?.trim()) && !(process.env.CURSOR_APP_ID?.trim());
}

export async function getRadar() {
  ensureLoop();
  await hydrate();
  expireStuckScan();
  if (banned()) {
    if (!state.data) state.progress = banMessage();
    return getRadarState();
  }
  if (noDatabaseMode()) {
    if (!state.computing && needsWork()) startCompute();
    if (!state.data && !state.progress) state.progress = "正在拉取公开行情";
    return getRadarState();
  }
  if (!state.computing && needsWork()) await startCompute();
  if (!state.data) await waitForSlice();
  await hydrate();
  return getRadarState();
}

export function ensureLoop() {
  if (state.loopStarted) return;
  state.loopStarted = true;
  loadFileSnapshot();
  hydrate()
    .then(() => startIfNeeded())
    .catch(() => startIfNeeded());
  setInterval(() => {
    expireStuckScan();
    hydrate()
      .then(() => startIfNeeded())
      .catch(() => startIfNeeded());
  }, 15000);
}
