export function num(v) {
  const n = typeof v === "number" ? v : parseFloat(v);
  return Number.isFinite(n) ? n : null;
}

export function pct(a, b) {
  if (a == null || b == null || b === 0) return null;
  return ((a - b) / b) * 100;
}

export function sma(vals, n) {
  if (!vals || vals.length < n) return null;
  let s = 0;
  for (let i = vals.length - n; i < vals.length; i += 1) s += vals[i];
  return s / n;
}

export function ema(vals, n) {
  if (!vals || vals.length < n) return null;
  const k = 2 / (n + 1);
  let e = 0;
  for (let i = 0; i < n; i += 1) e += vals[i];
  e /= n;
  for (let i = n; i < vals.length; i += 1) e = vals[i] * k + e * (1 - k);
  return e;
}

export function atr(highs, lows, closes, n = 14) {
  if (!closes || closes.length < n + 1) return null;
  const trs = [];
  for (let i = 1; i < closes.length; i += 1) {
    trs.push(Math.max(highs[i] - lows[i], Math.abs(highs[i] - closes[i - 1]), Math.abs(lows[i] - closes[i - 1])));
  }
  if (trs.length < n) return null;
  let s = 0;
  for (let i = trs.length - n; i < trs.length; i += 1) s += trs[i];
  return s / n;
}

export function rsi(closes, n = 14) {
  if (!closes || closes.length < n + 1) return null;
  let gain = 0;
  let loss = 0;
  for (let i = closes.length - n; i < closes.length; i += 1) {
    const d = closes[i] - closes[i - 1];
    if (d >= 0) gain += d;
    else loss -= d;
  }
  if (loss === 0) return 100;
  const rs = gain / loss;
  return 100 - 100 / (1 + rs);
}

export function klineParts(kl) {
  const t = [];
  const o = [];
  const h = [];
  const l = [];
  const c = [];
  const q = [];
  const v = [];
  for (const row of kl || []) {
    t.push(Number(row[0]));
    o.push(Number(row[1]));
    h.push(Number(row[2]));
    l.push(Number(row[3]));
    c.push(Number(row[4]));
    v.push(Number(row[5]));
    q.push(Number(row[7]));
  }
  return { t, o, h, l, c, q, v };
}

export function distMa200(closes) {
  const m = sma(closes, 200);
  if (m == null || !closes.length) return { ma: null, dist: null };
  return { ma: m, dist: pct(closes[closes.length - 1], m) };
}

export function lastCross(closes) {
  if (!closes || closes.length < 202) return null;
  let last = null;
  for (let i = 200; i < closes.length; i += 1) {
    const maPrev = sma(closes.slice(0, i), 200);
    const maNow = sma(closes.slice(0, i + 1), 200);
    if (maPrev == null || maNow == null) continue;
    const prevAbove = closes[i - 1] >= maPrev;
    const nowAbove = closes[i] >= maNow;
    if (prevAbove !== nowAbove) {
      last = { index: i, dir: nowAbove ? "上穿" : "下穿", barsAgo: closes.length - 1 - i };
    }
  }
  return last;
}

export function resample(bars, hours) {
  if (!bars?.length) return [];
  const ms = hours * 3600 * 1000;
  const buckets = new Map();
  for (const b of bars) {
    const key = Math.floor(b.t / ms) * ms;
    const cur = buckets.get(key);
    if (!cur) {
      buckets.set(key, { t: key, o: b.o, h: b.h, l: b.l, c: b.c, v: b.v || 0 });
    } else {
      cur.h = Math.max(cur.h, b.h);
      cur.l = Math.min(cur.l, b.l);
      cur.c = b.c;
      cur.v += b.v || 0;
    }
  }
  return [...buckets.values()].sort((a, b) => a.t - b.t);
}

export function maxDrawdown(closes) {
  if (!closes?.length) return null;
  let peak = closes[0];
  let dd = 0;
  for (const v of closes) {
    peak = Math.max(peak, v);
    dd = Math.min(dd, ((v - peak) / peak) * 100);
  }
  return dd;
}

export function shanghaiNow(date = new Date()) {
  return new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(date).replace(/\//g, "-");
}

export function round(v, d = 6) {
  if (v == null || !Number.isFinite(v)) return null;
  const p = 10 ** d;
  return Math.round(v * p) / p;
}
