import { sql } from "./db.js";
import * as fileStore from "./file-store.js";

function store() {
  return fileStore.fileStoreEnabled() ? fileStore : null;
}

const OWNER = globalThis.__RADAR_OWNER__ || `${process.pid}-${Math.random().toString(16).slice(2)}`;
globalThis.__RADAR_OWNER__ = OWNER;

function payloadOf(value) {
  if (typeof value === "string") {
    try {
      return JSON.parse(value);
    } catch {
      return null;
    }
  }
  return value ?? null;
}

export async function readStore() {
  const file = store();
  if (file) return file.readStore();
  const rows = await sql(
    "select payload, finished_at, ban_until, scan_lock_until, scan_owner, scan_heartbeat, scan_state from radar_store where id = 1",
  );
  return rows[0] || null;
}

export async function saveSnapshot(payload, finishedAt) {
  const file = store();
  if (file) return file.saveSnapshot(payload, finishedAt);
  await sql(
    `update radar_store
     set payload = $1::jsonb, finished_at = $2
     where id = 1`,
    [JSON.stringify(payload), finishedAt],
  );
}

export async function saveBanUntil(banUntil) {
  const file = store();
  if (file) return file.saveBanUntil(banUntil);
  await sql("update radar_store set ban_until = greatest(ban_until, $1) where id = 1", [banUntil]);
}

export async function saveScanState(scanState) {
  const file = store();
  if (file) return file.saveScanState(scanState);
  await sql("update radar_store set scan_state = $1::jsonb where id = 1", [
    scanState == null ? null : JSON.stringify(scanState),
  ]);
}

export async function readScanState() {
  const file = store();
  if (file) return file.readScanState();
  const rows = await sql("select scan_state from radar_store where id = 1");
  return payloadOf(rows[0]?.scan_state);
}

export async function acquireScanLock(lockMs, staleMs = 180000) {
  const file = store();
  if (file) return file.acquireScanLock(lockMs, staleMs);
  const now = Date.now();
  const rows = await sql(
    `update radar_store
     set scan_lock_until = $1, scan_owner = $2, scan_heartbeat = $3
     where id = 1 and (
       scan_owner = $2
       or scan_owner is null
       or scan_heartbeat < $4
     )
     returning scan_owner`,
    [now + lockMs, OWNER, now, now - staleMs],
  );
  return rows.length > 0;
}

export async function beatScanLock(lockMs = 180000) {
  const file = store();
  if (file) return file.beatScanLock(lockMs);
  const now = Date.now();
  const rows = await sql(
    `update radar_store
     set scan_heartbeat = $1, scan_lock_until = $2
     where id = 1 and scan_owner = $3
     returning scan_owner`,
    [now, now + lockMs, OWNER],
  );
  return rows.length > 0;
}

export async function releaseScanLock() {
  const file = store();
  if (file) return file.releaseScanLock();
  await sql(
    "update radar_store set scan_lock_until = 0, scan_owner = null, scan_heartbeat = 0 where id = 1 and scan_owner = $1",
    [OWNER],
  );
}

export async function loadMarketCache(since) {
  const file = store();
  if (file) return file.loadMarketCache(since);
  return sql("select cache_key, payload, ts from radar_cache where ts >= $1", [since]);
}

export async function loadMarketCacheLike(pattern, since) {
  const file = store();
  if (file) return file.loadMarketCacheLike(pattern, since);
  return sql(
    "select cache_key, payload, ts from radar_cache where cache_key like $1 and ts >= $2",
    [pattern, since],
  );
}

export async function loadMarketCacheKeys(keys) {
  const file = store();
  if (file) return file.loadMarketCacheKeys(keys);
  if (!keys.length) return [];
  const rows = [];
  for (let i = 0; i < keys.length; i += 80) {
    const batch = keys.slice(i, i + 80);
    const params = batch.map((_, idx) => `$${idx + 1}`).join(", ");
    const found = await sql(
      `select cache_key, payload, ts from radar_cache where cache_key in (${params})`,
      batch,
    );
    rows.push(...found);
  }
  return rows;
}

export async function saveMarketCache(cacheKey, payload, ts) {
  const file = store();
  if (file) return file.saveMarketCache(cacheKey, payload, ts);
  await sql(
    `insert into radar_cache (cache_key, payload, ts)
     values ($1, $2::jsonb, $3)
     on conflict (cache_key) do update set payload = excluded.payload, ts = excluded.ts`,
    [cacheKey, JSON.stringify(payload), ts],
  );
}
