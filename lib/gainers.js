import { pct, shanghaiNow } from "./indicators.js";

const POOL = 30;
const PREDICT = 5;
const LEADER_WATCH = 8;

function clamp(n, lo, hi) {
  return Math.max(lo, Math.min(hi, n));
}

function priceNear(kl, targetMs) {
  if (!Array.isArray(kl) || !kl.length) return null;
  let chosen = null;
  for (const row of kl) {
    const openTime = Number(row?.[0]);
    if (!Number.isFinite(openTime)) continue;
    if (openTime <= targetMs) chosen = row;
    else break;
  }
  if (!chosen) {
    const first = Number(kl[0]?.[0]);
    if (Number.isFinite(first) && first - targetMs <= 2 * 3600000) return Number(kl[0][1]) || null;
    return null;
  }
  const openTime = Number(chosen[0]);
  const open = Number(chosen[1]);
  const close = Number(chosen[4]);
  if (!Number.isFinite(open) || !Number.isFinite(close)) return null;
  const frac = clamp((targetMs - openTime) / 3600000, 0, 1);
  return open + (close - open) * frac;
}

function hourlyChange(kl, bars) {
  if (!Array.isArray(kl) || kl.length <= bars) return null;
  const last = Number(kl[kl.length - 1]?.[4]);
  const prev = Number(kl[kl.length - 1 - bars]?.[4]);
  return pct(last, prev);
}

function utcDayOpenMs(nowMs) {
  const d = new Date(nowMs);
  return Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate());
}

function rankedRows(rows) {
  return [...(rows || [])]
    .filter((r) => r && r.base && r.last && r.chg24 != null && (r.qVol == null || r.qVol >= 200000))
    .sort((a, b) => b.chg24 - a.chg24 || (b.qVol || 0) - (a.qVol || 0));
}

function structureScore(row, flat4, hourly) {
  const chg1h = hourlyChange(hourly, 1);
  const chg4h = hourlyChange(hourly, 4);
  const distHigh = row.high ? pct(row.last, row.high) : null;
  let score = flat4 != null ? flat4 : row.chg24;
  if (chg1h != null) score += clamp(chg1h, -4, 4) * 0.35;
  if (chg4h != null) score += clamp(chg4h, -8, 8) * 0.25;
  if (distHigh != null && distHigh < -2) score += distHigh * 0.18;
  if (row.chg24 >= 18 && chg1h != null && chg1h < 0) score -= 2.2;
  if (row.chg24 >= 25 && distHigh != null && distHigh <= -3) score -= 1.5;
  if (flat4 != null && flat4 <= row.chg24 - 3 && ((chg1h != null && chg1h < 0) || (chg4h != null && chg4h < -0.5) || (distHigh != null && distHigh <= -3))) {
    score -= 3.5;
  }
  return { score, chg1h, chg4h, distHigh };
}

function reasonOf(row, flat4, meta) {
  const bits = [];
  if (flat4 == null) bits.push("小时线不足，暂按当前 24h 涨幅观察");
  else if (flat4 >= row.chg24 - 1.5) bits.push(`若价格大致不动，4 小时后 24h 涨幅仍约 ${flat4.toFixed(1)}%，旧涨幅尚未明显滚出`);
  else bits.push(`横盘推演 4 小时后 24h 涨幅回落到约 ${flat4.toFixed(1)}%，但仍高于多数候选`);
  if (meta.chg4h != null && meta.chg4h >= 1.5) bits.push(`近 4h ${meta.chg4h >= 0 ? "+" : ""}${meta.chg4h.toFixed(1)}%`);
  else if (meta.chg1h != null && meta.chg1h >= 0.8) bits.push(`近 1h ${meta.chg1h >= 0 ? "+" : ""}${meta.chg1h.toFixed(1)}%`);
  if (meta.distHigh != null && meta.distHigh > -2) bits.push("仍贴近 24h 高点");
  return bits.join("；");
}

function riskOf(row, flat4, meta) {
  if (flat4 != null && flat4 <= row.chg24 - 4) return "主要风险是旧涨幅滚出 24h 窗口，不是价格还会再涨";
  if (row.chg24 >= 25) return "涨幅已经很大，一旦回撤，24h 排名会掉得更快";
  if (meta.distHigh != null && meta.distHigh <= -5) return "已离开 24h 高点，反弹失败就会掉出前五";
  if (meta.chg1h != null && meta.chg1h < 0) return "近 1h 已转弱，这不是可靠预测，排名可能很快失效";
  return "这不是价格预测；随后急涨或急跌都会立刻改写前五";
}

function excludeReason(row, flat4, meta, predicted) {
  const bits = [];
  if (flat4 != null && flat4 <= row.chg24 - 3) bits.push(`旧涨幅正在滚出窗口，横盘推演约 ${flat4.toFixed(1)}%`);
  if ((meta.chg1h != null && meta.chg1h < 0) || (meta.chg4h != null && meta.chg4h < -1)) bits.push("近端动能转弱");
  if (meta.distHigh != null && meta.distHigh <= -4) bits.push("已离开 24h 高点");
  if (row.chg24 >= 18 && meta.chg1h != null && meta.chg1h < 0.3) bits.push("涨幅已偏大且不再加速");
  if (!bits.length) bits.push(`综合分低于预测前五（${predicted.map((x) => x.symbol).join("、")}）`);
  return bits.join("；");
}

function livePatch(row, rankOf, byBase) {
  const live = byBase.get(row.symbol);
  if (!live) return row;
  return {
    ...row,
    currentRank: rankOf.get(row.symbol) || row.currentRank,
    chg24: live.chg24,
    last: live.last,
  };
}

export function refreshGainersLive(forecast, rows) {
  if (!forecast) return null;
  const ranked = rankedRows(rows);
  const rankOf = new Map(ranked.map((r, i) => [r.base, i + 1]));
  const byBase = new Map((rows || []).map((r) => [r.base, r]));
  return {
    ...forecast,
    predicted: (forecast.predicted || []).map((row) => livePatch(row, rankOf, byBase)),
    excluded: (forecast.excluded || []).map((row) => livePatch(row, rankOf, byBase)),
    currentLeaders: ranked.slice(0, 5).map((r, i) => ({
      symbol: r.base,
      currentRank: i + 1,
      chg24: r.chg24,
      last: r.last,
    })),
  };
}

export function computeGainersForecast({ rows, hourlyOf, previous = null, nowMs = Date.now(), updatedAt = shanghaiNow() } = {}) {
  const ranked = rankedRows(rows);
  if (!ranked.length) return previous || null;
  const pool = ranked.slice(0, POOL);
  const analyzed = pool.map((row, idx) => {
    const hourly = hourlyOf?.(row.symbol) || null;
    const basePx = priceNear(hourly, nowMs - 20 * 3600000);
    const evePx = priceNear(hourly, nowMs - 16 * 3600000);
    const utcPx = priceNear(hourly, utcDayOpenMs(nowMs));
    const flat4 = basePx ? pct(row.last, basePx) : null;
    const flat8 = evePx ? pct(row.last, evePx) : null;
    const utcChg = utcPx ? pct(row.last, utcPx) : null;
    const meta = structureScore(row, flat4, hourly);
    return {
      symbol: row.base,
      currentRank: idx + 1,
      last: row.last,
      chg24: row.chg24,
      flat4,
      flat8,
      utcChg,
      hourly: Boolean(hourly?.length),
      ...meta,
    };
  });
  const withHourly = analyzed.filter((x) => x.flat4 != null).length;
  if (withHourly < 8 && previous?.predicted?.length) {
    return {
      ...refreshGainersLive(previous, rows),
      incomplete: true,
    };
  }

  const ordered = [...analyzed].sort((a, b) => b.score - a.score || (b.flat4 ?? b.chg24) - (a.flat4 ?? a.chg24));
  const predicted = ordered.slice(0, PREDICT).map((row, i) => ({
    rank: i + 1,
    symbol: row.symbol,
    currentRank: row.currentRank,
    last: row.last,
    chg24: row.chg24,
    flat4: row.flat4,
    flat8: row.flat8,
    chg1h: row.chg1h,
    chg4h: row.chg4h,
    distHigh: row.distHigh,
    reason: reasonOf(row, row.flat4, row),
    risk: riskOf(row, row.flat4, row),
  }));
  const predictedSet = new Set(predicted.map((x) => x.symbol));
  const excluded = analyzed
    .filter((row) => row.currentRank <= LEADER_WATCH && !predictedSet.has(row.symbol))
    .map((row) => ({
      symbol: row.symbol,
      currentRank: row.currentRank,
      last: row.last,
      chg24: row.chg24,
      flat4: row.flat4,
      reason: excludeReason(row, row.flat4, row, predicted),
    }));

  const evening = [...analyzed]
    .filter((row) => row.flat8 != null)
    .sort((a, b) => b.flat8 - a.flat8 || b.score - a.score)
    .slice(0, 5)
    .map((row) => row.symbol);

  const utcReady = analyzed.filter((row) => row.utcChg != null);
  const utcDaily = utcReady
    .sort((a, b) => b.utcChg - a.utcChg)
    .slice(0, 5)
    .map((row, i) => ({
      rank: i + 1,
      symbol: row.symbol,
      utcChg: row.utcChg,
      chg24: row.chg24,
    }));

  return {
    updatedAt,
    updatedAtMs: nowMs,
    horizonHours: 4,
    incomplete: withHourly < 8,
    disclaimer: "这不是可靠预测，也不构成交易信号。它只估计：若价格大致不动，滚动 24h 窗口前移后，谁更可能仍留在涨幅榜前五。",
    method: "先看当前滚动 24h 涨幅榜，再用小时线估计窗口起点前移后的涨幅，并结合距 24h 高点、近 1h/4h 动能和是否已经涨过头做调整。",
    predicted,
    excluded,
    evening: {
      horizonHours: 8,
      symbols: evening,
      note: evening.length
        ? `约 8 小时后的横盘推演前五：${evening.join("、")}。晚间名单更容易变，只作对照。`
        : "小时线不足，暂不给出晚间对照名单。",
    },
    utcDaily: {
      confidence: "low",
      nextClose: "次日 08:00 UTC+8",
      rows: utcDaily,
      note: "UTC 日线前五外推到下一根 08:00 UTC+8 收盘，置信度低。54 日回测里，直接沿用当日 UTC 前五到次日前五平均只中 0.57/5；特征重排 0.50/5，没有超过这个基线。次日前五席位里有 146/270 个在前一日排在 100 名之外。",
    },
    currentLeaders: ranked.slice(0, 5).map((r, i) => ({
      symbol: r.base,
      currentRank: i + 1,
      chg24: r.chg24,
      last: r.last,
    })),
    hourlyReady: withHourly,
  };
}
