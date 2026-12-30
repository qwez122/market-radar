"use client";

import { useEffect, useMemo, useState } from "react";

function fmtPx(n) {
  if (n == null || !Number.isFinite(n)) return "—";
  const abs = Math.abs(n);
  if (abs >= 1000) return n.toLocaleString("en-US", { maximumFractionDigits: 2 });
  if (abs >= 1) return n.toLocaleString("en-US", { maximumFractionDigits: 4 });
  if (abs >= 0.01) return n.toFixed(5);
  if (abs >= 0.0001) return n.toFixed(7);
  return n.toPrecision(4);
}

function fmtPct(n, digits = 1) {
  if (n == null || !Number.isFinite(n)) return "—";
  const sign = n > 0 ? "+" : "";
  return `${sign}${n.toFixed(digits)}%`;
}

function fmtNum(n, digits = 1) {
  if (n == null || !Number.isFinite(n)) return "—";
  return n.toFixed(digits);
}

function fmtVol(n) {
  if (n == null || !Number.isFinite(n)) return "—";
  if (n >= 1e9) return `${(n / 1e9).toFixed(2)}B`;
  if (n >= 1e6) return `${(n / 1e6).toFixed(1)}M`;
  if (n >= 1e3) return `${(n / 1e3).toFixed(1)}K`;
  return n.toFixed(0);
}

function clsPct(n) {
  if (n == null || !Number.isFinite(n) || n === 0) return "dim";
  return n > 0 ? "up" : "down";
}

function Pct({ v, digits = 1 }) {
  return <span className={clsPct(v)}>{fmtPct(v, digits)}</span>;
}

function parseSortValue(text) {
  const raw = String(text ?? "").replace(/[,%×x+\s]/gi, "");
  const n = parseFloat(raw);
  return Number.isFinite(n) ? n : String(text ?? "");
}

function Table({ columns, rows, empty = "本轮无符合条件的标的" }) {
  const [sortKey, setSortKey] = useState(null);
  const [asc, setAsc] = useState(false);
  const sorted = useMemo(() => {
    if (!sortKey) return rows;
    const col = columns.find((c) => c.key === sortKey);
    return [...rows].sort((a, b) => {
      const av = col?.sortValue ? col.sortValue(a) : a[sortKey];
      const bv = col?.sortValue ? col.sortValue(b) : b[sortKey];
      if (typeof av === "number" && typeof bv === "number") return asc ? av - bv : bv - av;
      const as = parseSortValue(av);
      const bs = parseSortValue(bv);
      if (typeof as === "number" && typeof bs === "number") return asc ? as - bs : bs - as;
      return asc ? String(as).localeCompare(String(bs), "zh") : String(bs).localeCompare(String(as), "zh");
    });
  }, [rows, columns, sortKey, asc]);

  if (!rows.length) return <div className="table-wrap"><div className="empty">{empty}</div></div>;

  return (
    <div className="table-wrap">
      <table>
        <thead>
          <tr>
            {columns.map((c) => (
              <th
                key={c.key}
                className={c.left ? "left" : ""}
                onClick={() => {
                  if (sortKey === c.key) setAsc(!asc);
                  else {
                    setSortKey(c.key);
                    setAsc(false);
                  }
                }}
              >
                {c.label}{sortKey === c.key ? (asc ? " ↑" : " ↓") : ""}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {sorted.map((row, i) => (
            <tr key={row._key || `${row.symbol || row.iv || i}-${i}`}>
              {columns.map((c) => (
                <td key={c.key} className={c.left ? "left" : ""}>
                  {c.render ? c.render(row) : row[c.key] ?? "—"}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function matchQuery(row, q) {
  if (!q) return true;
  return JSON.stringify(row).toLowerCase().includes(q);
}

const NAV = [
  ["gainers", "涨幅榜预测"],
  ["picks", "今日精选"],
  ["fib", "61.8%回踩"],
  ["cost", "主力成本"],
  ["fund", "资金推动"],
  ["nefr", "负费率上涨"],
  ["oi", "OI领先"],
  ["ignite", "刚起爆"],
  ["down", "刚向下起爆"],
  ["turn", "天量换手"],
  ["move", "异动榜"],
  ["deep", "深跌临界"],
  ["watch", "大盘盯盘"],
  ["gold", "黄金"],
  ["nq", "纳指期货"],
  ["ma", "多周期MA200"],
  ["cross", "跨所对照"],
  ["steady", "稳步上涨"],
  ["burst", "爆发候选"],
  ["stamp", "踩踏预警"],
];

export default function Page() {
  const [state, setState] = useState(null);
  const [q, setQ] = useState("");
  const [err, setErr] = useState("");
  const query = q.trim().toLowerCase();

  async function load(force = false) {
    try {
      const res = await fetch(`/api/radar${force ? "?force=1" : ""}`, { cache: "no-store" });
      const text = await res.text();
      let json;
      try {
        json = JSON.parse(text);
      } catch {
        throw new Error("雷达还在计算，页面会自动重试");
      }
      setState((prev) => (json.data || !prev?.data ? json : { ...json, data: prev.data }));
      setErr(json.error || "");
    } catch (e) {
      setErr(e.message || "加载失败");
    }
  }

  useEffect(() => {
    load();
    const poll = setInterval(() => load(), 4000);
    const refresh = setInterval(() => load(), 300000);
    return () => {
      clearInterval(poll);
      clearInterval(refresh);
    };
  }, []);

  useEffect(() => {
    if (state?.data && !state.computing) {
      // keep polling slowly after first paint; the 4s poll is only needed while computing
    }
  }, [state]);

  const data = state?.data;
  const filtered = (rows) => (rows || []).filter((r) => matchQuery(r, query));

  if (!data) {
    return (
      <div className="loading">
        <div className="brand">币安<span>雷达</span></div>
        <p>正在用公开行情计算雷达，首次大约需要几分钟。页面会自动刷新。</p>
        <p className="meta">{state?.progress || "连接中…"}</p>
        {err ? <p className="down">{err}</p> : null}
      </div>
    );
  }

  return (
    <>
      <div className="top">
        <div className="brand">币安<span>雷达</span></div>
        <div className="meta">行情更新 {data.quotesUpdatedAt || data.generatedAt} ｜ 策略板块重算 {data.boardsUpdatedAt || "尚未重算"} ｜ Asia/Shanghai ｜ 覆盖 {data.universe} 个 USDT 永续</div>
        <div className={`meta ${state.error || state.boardsStale || state.stale ? "warn" : "ok"}`}>
          {state.computing
            ? `正在刷新：${state.progress}`
            : state.error
              ? `刷新失败，仍显示上一轮：${String(state.error).slice(0, 80)}`
              : state.boardsStale || state.stale
                ? "策略板块偏旧，正在重算"
                : "策略板块新鲜"}
        </div>
        <div className="meta" style={{ marginLeft: "auto" }}>每 5 分钟自动刷新</div>
        <button onClick={() => load()}>立即刷新</button>
      </div>
      <div className="wrap">
        {state.boardsStale || data.boardsStale ? (
          <div className="banner warn">
            策略板块已过期（上次重算 {data.boardsUpdatedAt || "未知"}）。当前只更新了现价到 {data.quotesUpdatedAt || data.generatedAt}，精选、异动等板块不能当作最新信号。
          </div>
        ) : null}
        <div className="cards">
          <div className="card"><div className="k">覆盖合约</div><div className="v">{data.universe}</div></div>
          <div className="card warn"><div className="k">今日异动</div><div className="v">{data.movers}</div><div className="s">24h 涨幅 ≥3%</div></div>
          <div className="card"><div className="k">资金强档</div><div className="v">{data.fundStrong}</div><div className="s">OI24&gt;20% 且 RS&gt;5%</div></div>
          <div className="card"><div className="k">精选</div><div className="v">{data.picksCount}</div><div className="s">最多 2 多 + 1 空</div></div>
          <div className="card"><div className="k">踩踏预警</div><div className="v">{data.stampedes.length}</div></div>
        </div>

        <div className="banner">
          <span className="warn"><b>市场温度：{data.temperature}</b></span>
          （量比≥4 的币 {data.vr4} 个） ｜ 强信号 <b className="warn">{data.strongCount}</b>
          ｜ 向下起爆 <b className="down">{data.igniteDown}</b>
          ｜ 精选 <b>{data.picksCount}</b>
          ｜ 上涨占比 <b>{fmtNum(data.upPct, 0)}%</b>
          <br />
          {data.hottest ? <>今日最猛：<b className="up">{data.hottest.symbol}</b> 24h {fmtPct(data.hottest.chg24)} · 量比 {fmtNum(data.hottest.vr, 1)}×<br /></> : null}
          {data.dangerous ? <>最危险：<b>{data.dangerous.symbol}</b> 现价距 OI 成本 <b className={clsPct(data.dangerous.distOi)}>{fmtPct(data.dangerous.distOi)}</b>（{data.dangerous.tag || "偏离"}）</> : null}
        </div>

        <div className="toolbar">
          <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="搜索币种 / 标签（如 放量、回踩、套牢）" />
        </div>
        <div className="nav">
          {NAV.map(([id, label]) => <a key={id} href={`#${id}`}>{label}</a>)}
        </div>

        <h2 id="gainers">涨幅榜前五推演 <em>约 4 小时后，不是可靠预测</em></h2>
        <p className="note">
          {data.gainersForecast?.disclaimer || "这不是可靠预测，也不构成交易信号。"}
          {data.gainersForecast?.method ? ` ${data.gainersForecast.method}` : ""}
          预测快照 {data.gainersForecast?.updatedAt || "尚未生成"}（UTC+8）。
          {data.gainersForecast?.incomplete ? " 小时线尚未补齐，当前名单可能仍接近即时涨幅榜。" : ""}
        </p>
        <Table
          rows={filtered(data.gainersForecast?.predicted || [])}
          empty="涨幅榜推演尚未生成"
          columns={[
            { key: "rank", label: "预测序" },
            { key: "symbol", label: "币种", left: true, render: (r) => <b>{r.symbol}</b> },
            { key: "currentRank", label: "当前排名" },
            { key: "chg24", label: "当前24h", render: (r) => <Pct v={r.chg24} /> },
            { key: "flat4", label: "横盘+4h后24h", render: (r) => <Pct v={r.flat4} /> },
            { key: "reason", label: "理由", left: true },
            { key: "risk", label: "主要风险", left: true },
          ]}
        />
        {(data.gainersForecast?.excluded || []).length ? (
          <p className="note">
            当前靠前但未进入预测前五：
            {(data.gainersForecast.excluded || []).map((r) => `${r.symbol}（现第 ${r.currentRank}，24h ${fmtPct(r.chg24)}）：${r.reason}`).join("；")}
          </p>
        ) : null}
        {data.gainersForecast?.evening?.note ? <p className="note">{data.gainersForecast.evening.note}</p> : null}
        {data.gainersForecast?.utcDaily ? (
          <>
            <p className="note warn">
              UTC 日线前五（低置信，看到下一根 {data.gainersForecast.utcDaily.nextClose || "08:00 UTC+8"}）：
              {(data.gainersForecast.utcDaily.rows || []).map((r) => `${r.symbol} ${fmtPct(r.utcChg)}`).join("、") || "小时线不足"}。
              {data.gainersForecast.utcDaily.note}
            </p>
          </>
        ) : null}

        <h2 id="picks">今日精选 <em>按回测有效的条件自动生成，最多 2 多 + 1 空</em></h2>
        <p className="note">{data.notes.picks} 仅供参考，不构成投资建议。</p>
        {(data.stoppedPicks || []).length ? (
          <p className="note warn">已止损、不再作为有效精选：{(data.stoppedPicks || []).map((r) => `${r.symbol}${r.side} 现价 ${fmtPx(r.last)}，止损 ${fmtPx(r.stop)}`).join("；")}</p>
        ) : null}
        <Table
          rows={filtered(data.picks)}
          columns={[
            { key: "side", label: "方向", left: true, render: (r) => <span className={r.side === "多" ? "up" : "down"}>{r.side}</span> },
            { key: "symbol", label: "币种", left: true, render: (r) => <b>{r.symbol}</b> },
            { key: "status", label: "状态", render: (r) => r.status || "有效" },
            { key: "last", label: "现价", render: (r) => fmtPx(r.last) },
            { key: "entry", label: "入场", render: (r) => fmtPx(r.entry) },
            { key: "stop", label: "止损", render: (r) => <span className="down">{fmtPx(r.stop)}</span> },
            { key: "target", label: "目标", render: (r) => <span className="up">{fmtPx(r.target)}</span> },
            { key: "risk", label: "盈亏比", render: (r) => `2.0R · 风险 ${fmtNum(r.risk, 1)}%` },
            { key: "reason", label: "入选理由", left: true },
          ]}
        />

        <h2 id="fib">61.8% 回踩支撑 <em>4h / 日线：突破 MA200 后回踩 61.8（两次以上=★）</em></h2>
        <p className="note">只保留现价同时站在该级别与日线 MA200 上方的币。回撤按突破后波段高低点计算，触及 61.8±2% 计一次。</p>
        <Table
          rows={filtered(data.fib)}
          columns={[
            { key: "symbol", label: "币种", left: true, render: (r) => <b>{r.symbol}</b> },
            { key: "iv", label: "级别" },
            { key: "touches", label: "回踩次数" },
            { key: "lastTouchBars", label: "最近回踩", render: (r) => (r.lastTouchBars == null ? "—" : `${r.lastTouchBars} 根前`) },
            { key: "last", label: "现价", render: (r) => fmtPx(r.last) },
            { key: "distMa", label: "距MA200", render: (r) => <Pct v={r.distMa} /> },
            { key: "fib618", label: "61.8位", render: (r) => fmtPx(r.fib618) },
            { key: "distFib", label: "距该位", render: (r) => <Pct v={r.distFib} /> },
            { key: "bodyThrough", label: "实体穿过", render: (r) => (r.bodyThrough ? "是" : "否") },
            { key: "star", label: "状态", render: (r) => (r.star ? <span className="up">★标准形态</span> : "观察") },
          ]}
        />

        <h2 id="cost">主力成本 <em>量能较大的合约：现价 vs 新仓成本</em></h2>
        <p className="note">OI 成本 = 近约 50 小时内持仓增加时刻的 15m 成交价加权。现价明显低于 OI 成本 = 多头套牢。日线/4h 成本用对应周期 VWAP。</p>
        <Table
          rows={filtered(data.costs)}
          columns={[
            { key: "symbol", label: "币种", left: true, render: (r) => <b>{r.symbol}</b> },
            { key: "last", label: "现价", render: (r) => fmtPx(r.last) },
            { key: "cost1d", label: "日线成本", render: (r) => fmtPx(r.cost1d) },
            { key: "cost4h", label: "4h成本", render: (r) => fmtPx(r.cost4h) },
            { key: "oiCost", label: "OI成本", render: (r) => fmtPx(r.oiCost) },
            { key: "distOi", label: "距OI成本", render: (r) => <Pct v={r.distOi} /> },
            { key: "chip", label: "筹码峰", render: (r) => fmtPx(r.chip) },
            { key: "distChip", label: "距筹码峰", render: (r) => <Pct v={r.distChip} /> },
            { key: "vr", label: "量比", render: (r) => (r.vr == null ? "—" : `${fmtNum(r.vr, 1)}×`) },
            { key: "oi24", label: "OI 24h", render: (r) => <Pct v={r.oi24} /> },
            { key: "tag", label: "状态", render: (r) => <span className={r.tag === "多头套牢" ? "down" : "dim"}>{r.tag || "—"}</span> },
          ]}
        />

        <h2>强信号 <em>量比 ≥8 且 |24h| ≥10%</em></h2>
        <Table
          rows={filtered(data.strongSignals)}
          columns={[
            { key: "symbol", label: "币种", left: true, render: (r) => <b>{r.symbol}</b> },
            { key: "last", label: "现价", render: (r) => fmtPx(r.last) },
            { key: "chg24", label: "24h", render: (r) => <Pct v={r.chg24} /> },
            { key: "vr", label: "量比", render: (r) => `${fmtNum(r.vr, 1)}×` },
            { key: "chg1h", label: "近1小时", render: (r) => <Pct v={r.chg1h} /> },
            { key: "hourVol", label: "小时量能", render: (r) => (r.hourVol == null ? "—" : `${fmtNum(r.hourVol, 1)}×`) },
            { key: "trigger", label: "触发" },
            { key: "qVol", label: "成交额", render: (r) => fmtVol(r.qVol) },
          ]}
        />

        <h2 id="fund">资金推动 <em>持仓量 + 相对强度</em></h2>
        <p className="note">强档 = OI24&gt;20% 且相对 BTC 的 RS&gt;5%。观察档放宽到 OI24&gt;12% 且 RS&gt;3%。</p>
        <Table
          rows={filtered(data.fundPush)}
          columns={[
            { key: "symbol", label: "币种", left: true },
            { key: "last", label: "现价", render: (r) => fmtPx(r.last) },
            { key: "chg24", label: "24h", render: (r) => <Pct v={r.chg24} /> },
            { key: "oi24", label: "OI 24h", render: (r) => <Pct v={r.oi24} /> },
            { key: "rs", label: "相对BTC", render: (r) => <Pct v={r.rs} /> },
            { key: "funding8h", label: "资金费率", render: (r) => fmtPct(r.funding8h, 4) },
            { key: "score", label: "评分" },
            { key: "tier", label: "档位", render: (r) => <span className={r.tier === "强" ? "up" : "warn"}>{r.tier}</span> },
            { key: "stage", label: "阶段" },
          ]}
        />

        <h2 id="nefr">负费率上涨 <em>CoinGlass 币安负费率，且价格在涨</em></h2>
        <p className="note">
          {data.negFundingRiseNote || "资金费率取 CoinGlass 上币安 USDT 永续，费率小于 0；价格上涨看 24h 涨跌幅大于 0。CoinGlass 资金费率页本身不标涨跌周期，所以用 24 小时。"}
          {data.negFundingRiseUpdatedAt ? ` 更新 ${data.negFundingRiseUpdatedAt}（UTC+8）。` : ""}
          只保留本雷达覆盖的币安 USDT 永续。仅供参考，不构成投资建议。
        </p>
        {data.negFundingRiseError ? <p className="note warn">CoinGlass 数据异常：{data.negFundingRiseError}</p> : null}
        <Table
          rows={filtered(data.negFundingRise || [])}
          empty={data.negFundingRiseError ? `CoinGlass 暂不可用：${data.negFundingRiseError}` : "本轮无负费率且 24h 上涨的币"}
          columns={[
            { key: "symbol", label: "币种", left: true, render: (r) => <b>{r.symbol}</b> },
            { key: "last", label: "现价", render: (r) => fmtPx(r.last) },
            { key: "fundingCg", label: "CoinGlass费率", render: (r) => <span className="down">{fmtPct(r.fundingCg, 4)}</span> },
            { key: "intervalHours", label: "结算周期", render: (r) => (r.intervalHours == null ? "—" : `${fmtNum(r.intervalHours, 0)}h`) },
            { key: "chg24Cg", label: "CoinGlass 24h", render: (r) => <Pct v={r.chg24Cg} /> },
            { key: "chg24", label: "币安 24h", render: (r) => <Pct v={r.chg24} /> },
            { key: "funding8h", label: "币安费率对照", render: (r) => fmtPct(r.funding8h, 4) },
            { key: "qVol", label: "成交额", render: (r) => fmtVol(r.qVol) },
          ]}
        />

        <h2 id="oi">OI 领先启动 <em>钱先进、价后动</em></h2>
        <p className="note">快档：OI 1h≥8% + 1h 涨幅需结合量比，本表用 1h/6h 持仓变化。慢档：OI 6h≥15% + 4h 涨≥3% + 4h 量能≥3 倍。</p>
        <Table
          rows={filtered(data.oiLead)}
          columns={[
            { key: "symbol", label: "币种", left: true, render: (r) => <b>{r.symbol}</b> },
            { key: "last", label: "现价", render: (r) => fmtPx(r.last) },
            { key: "chg24", label: "24h", render: (r) => <Pct v={r.chg24} /> },
            { key: "chg4h", label: "4小时涨幅", render: (r) => <Pct v={r.chg4h} /> },
            { key: "oi1h", label: "OI 1h", render: (r) => <Pct v={r.oi1h} /> },
            { key: "oi6h", label: "OI 6h", render: (r) => <Pct v={r.oi6h} /> },
            { key: "vol4x", label: "4h量能倍数", render: (r) => (r.vol4x == null ? "—" : `${fmtNum(r.vol4x, 1)}×`) },
            { key: "vr", label: "量比", render: (r) => (r.vr == null ? "—" : `${fmtNum(r.vr, 1)}×`) },
            { key: "qVol", label: "成交额", render: (r) => fmtVol(r.qVol) },
            { key: "status", label: "状态", render: (r) => <span className={r.status.includes("命中") ? "up" : "dim"}>{r.status}</span> },
          ]}
        />

        <h2 id="ignite">刚起爆 <em>最近 4 根内出现 40 倍量能的大阳线（{data.ignite.length}）</em></h2>
        <p className="note">优先看 15m，不足再看 5m。大阳且收盘站上 EMA60。</p>
        <Table
          rows={filtered(data.ignite)}
          columns={[
            { key: "symbol", label: "币种", left: true, render: (r) => <b>{r.symbol}</b> },
            { key: "last", label: "现价", render: (r) => fmtPx(r.last) },
            { key: "chg24", label: "24h", render: (r) => <Pct v={r.chg24} /> },
            { key: "qVol", label: "成交额", render: (r) => fmtVol(r.qVol) },
            { key: "volx", label: "量能倍数", render: (r) => <span className="up">{fmtNum(r.volx, 1)}×</span> },
            { key: "body", label: "实体涨幅", render: (r) => <Pct v={r.body} /> },
            { key: "emaDist", label: "站EMA60", render: (r) => <Pct v={r.emaDist} /> },
            { key: "iv", label: "周期" },
          ]}
        />

        <h2 id="down">刚向下起爆 <em>最近 4 根内巨量大阴线（{data.downIgnite.length}）</em></h2>
        <p className="note">实体跌 ≥3%、量能 ≥40 倍、收盘在 EMA21 下方。</p>
        <Table
          rows={filtered(data.downIgnite)}
          columns={[
            { key: "symbol", label: "币种", left: true, render: (r) => <b>{r.symbol}</b> },
            { key: "last", label: "现价", render: (r) => fmtPx(r.last) },
            { key: "chg24", label: "24h", render: (r) => <Pct v={r.chg24} /> },
            { key: "qVol", label: "成交额", render: (r) => fmtVol(r.qVol) },
            { key: "volx", label: "量能倍数", render: (r) => <span className="down">{fmtNum(r.volx, 1)}×</span> },
            { key: "body", label: "实体跌幅", render: (r) => <Pct v={r.body} /> },
            { key: "stage", label: "阶段" },
            { key: "distHigh", label: "距高点", render: (r) => <Pct v={r.distHigh} /> },
          ]}
        />

        <h2 id="turn">天量换手 <em>24h 成交额 ÷ 流通市值</em></h2>
        <p className="note">流通量优先用币安持仓接口里的 CMC 流通量，缺了再用 CoinPaprika。换手超过 100% 表示流通盘一天被换完一遍。</p>
        <Table
          rows={filtered(data.turnover)}
          empty={data.turnover.length ? "无匹配" : "本轮没有可用市值，天量换手未计算"}
          columns={[
            { key: "symbol", label: "币种", left: true },
            { key: "turnover", label: "换手率", render: (r) => <span className={r.turnover >= 300 ? "tag bad" : r.turnover >= 100 ? "tag hot" : ""}>{fmtNum(r.turnover, 0)}%</span> },
            { key: "qVol", label: "成交额", render: (r) => fmtVol(r.qVol) },
            { key: "mcap", label: "流通市值", render: (r) => fmtVol(r.mcap) },
            { key: "chg24", label: "24h涨幅", render: (r) => <Pct v={r.chg24} /> },
            { key: "vr", label: "量比", render: (r) => (r.vr == null ? "—" : `${fmtNum(r.vr, 1)}×`) },
            { key: "stage", label: "阶段" },
            { key: "mcapSource", label: "市值来源", left: true },
          ]}
        />

        <h2 id="move">异动榜 <em>量比&gt;3 且 OI 24h 增仓</em></h2>
        <p className="note">{data.notes.volumeRatio}。{data.notes.oi}。</p>
        <Table
          rows={filtered(data.yidong)}
          columns={[
            { key: "symbol", label: "币种", left: true },
            { key: "last", label: "现价", render: (r) => fmtPx(r.last) },
            { key: "vr", label: "量比", render: (r) => <span className={r.vr >= 8 ? "tag hot" : "tag"}>{fmtNum(r.vr, 1)}×</span> },
            { key: "oi24", label: "OI 24h", render: (r) => <Pct v={r.oi24} /> },
            { key: "rs", label: "相对BTC", render: (r) => <Pct v={r.rs} /> },
            { key: "chg24", label: "24h涨幅", render: (r) => <Pct v={r.chg24} /> },
            { key: "qVol", label: "成交额", render: (r) => fmtVol(r.qVol) },
            { key: "stage", label: "阶段" },
          ]}
        />

        <h2 id="deep">深跌临界 <em>距高点回撤很深，观察是否有资金回来</em></h2>
        <p className="note">用 CoinPaprika 的 ATH 回撤。回撤超过 80% 才入榜。这是观察名单，不是抄底信号。</p>
        <Table
          rows={filtered(data.deep)}
          empty={data.deep.length ? "无匹配" : "本轮缺少 ATH 数据，深跌临界未计算"}
          columns={[
            { key: "symbol", label: "币种", left: true, render: (r) => <b>{r.symbol}</b> },
            { key: "last", label: "现价", render: (r) => fmtPx(r.last) },
            { key: "athPct", label: "距ATH", render: (r) => <Pct v={r.athPct} /> },
            { key: "listedDays", label: "上市天" },
            { key: "chg24", label: "24h", render: (r) => <Pct v={r.chg24} /> },
            { key: "vr", label: "量比", render: (r) => (r.vr == null ? "—" : `${fmtNum(r.vr, 1)}×`) },
            { key: "oi6h", label: "OI 6h", render: (r) => <Pct v={r.oi6h} /> },
            { key: "oi24", label: "OI 24h", render: (r) => <Pct v={r.oi24} /> },
            { key: "distLow30", label: "距30日低", render: (r) => <Pct v={r.distLow30} /> },
            { key: "score", label: "评分", render: (r) => fmtNum(r.score, 2) },
          ]}
        />

        <h2 id="watch">大盘盯盘 <em>BTC / ETH 是山寨的方向盘</em></h2>
        <Table
          rows={filtered(data.watch)}
          columns={[
            { key: "symbol", label: "币种", left: true, render: (r) => <b>{r.symbol}</b> },
            { key: "last", label: "现价", render: (r) => fmtPx(r.last) },
            { key: "chg24", label: "24h", render: (r) => <Pct v={r.chg24} /> },
            { key: "chg4h", label: "4h", render: (r) => <Pct v={r.chg4h} /> },
            { key: "chg1h", label: "1h", render: (r) => <Pct v={r.chg1h} /> },
            { key: "vr", label: "量比", render: (r) => (r.vr == null ? "—" : `${fmtNum(r.vr, 1)}×`) },
            { key: "oi6h", label: "OI 6h", render: (r) => <Pct v={r.oi6h} /> },
            { key: "oi24", label: "OI 24h", render: (r) => <Pct v={r.oi24} /> },
            { key: "funding8h", label: "资金费率", render: (r) => fmtPct(r.funding8h, 3) },
            { key: "d5", label: "5m200", render: (r) => <Pct v={r.d5} /> },
            { key: "trend", label: "趋势" },
            { key: "state", label: "状态" },
            { key: "signals", label: "信号", left: true, render: (r) => r.signals.map((s) => <span className="tag hot" key={s}>{s}</span>) },
            { key: "high", label: "24h高", render: (r) => fmtPx(r.high) },
            { key: "low", label: "24h低", render: (r) => fmtPx(r.low) },
            { key: "rangePos", label: "区间位置", render: (r) => `${fmtNum(r.rangePos, 0)}%` },
          ]}
        />

        <h2 id="gold">黄金 <em>COMEX GC=F</em></h2>
        {!data.gold?.available ? (
          <div className="table-wrap"><div className="empty">{data.gold?.reason || "黄金数据不可用"}</div></div>
        ) : (
          <>
            <p className="note">黄金波动小于币。量比 1.8 倍算异动。关键位用 20 日高低点。数据来自 {data.gold.source}。</p>
            <Table
              rows={[data.gold]}
              columns={[
                { key: "source", label: "品种", left: true, render: () => <b>GC 黄金</b> },
                { key: "last", label: "现价", render: (r) => fmtPx(r.last) },
                { key: "chg24", label: "24h", render: (r) => <Pct v={r.chg24} digits={2} /> },
                { key: "chg4h", label: "4h", render: (r) => <Pct v={r.chg4h} digits={2} /> },
                { key: "chg1h", label: "1h", render: (r) => <Pct v={r.chg1h} digits={2} /> },
                { key: "vr", label: "量比", render: (r) => (r.vr == null ? "—" : `${fmtNum(r.vr, 2)}×`) },
                { key: "atrPct", label: "ATR", render: (r) => `${fmtNum(r.atrPct, 2)}%` },
                { key: "trend", label: "趋势" },
                { key: "hi20", label: "20日高", render: (r) => fmtPx(r.hi20) },
                { key: "distHi", label: "距高点", render: (r) => <Pct v={r.distHi} digits={2} /> },
                { key: "lo20", label: "20日低", render: (r) => fmtPx(r.lo20) },
                { key: "distLo", label: "距低点", render: (r) => <Pct v={r.distLo} digits={2} /> },
                { key: "pos", label: "24h位置", render: (r) => `${fmtNum(r.pos, 0)}%` },
                { key: "signals", label: "信号", left: true, render: (r) => r.signals.join("、") },
              ]}
            />
            <p className="note">
              {data.cftc?.available
                ? <>CFTC 黄金持仓（截至 {data.cftc.date}）：投机净多 <b>{data.cftc.specNet.toLocaleString()}</b> 手，周变化 <span className={clsPct(data.cftc.specChange)}>{data.cftc.specChange > 0 ? "+" : ""}{data.cftc.specChange}</span>；商业净空 {Math.abs(data.cftc.commNet).toLocaleString()} 手；总持仓 {data.cftc.oi.toLocaleString()} 手。</>
                : data.cftc?.reason}
              {data.goldSpot ? <> ｜ PAXG 对照 {fmtPx(data.goldSpot.last)}（{fmtPct(data.goldSpot.chg24)}）</> : null}
            </p>
          </>
        )}

        <h2 id="nq">纳指期货 NQ=F <em>多级别 MA200 与 61.8%</em></h2>
        {!data.nasdaq?.available ? (
          <div className="table-wrap"><div className="empty">{data.nasdaq?.reason || "纳指数据不可用"}</div></div>
        ) : (
          <>
            <p className="note">现价 {fmtPx(data.nasdaq.last)}{data.nasdaq.basis != null ? `，相对 NDX 基差 ${fmtPct(data.nasdaq.basis, 2)}` : ""}。4h/6h/8h/12h 由 1 小时线合成。</p>
            <Table
              rows={data.nasdaq.rows}
              columns={[
                { key: "iv", label: "级别", left: true, render: (r) => <b>{r.iv}</b> },
                { key: "side", label: "位置", render: (r) => <span className={r.side === "上" ? "up" : r.side === "下" ? "down" : "dim"}>{r.side}</span> },
                { key: "dist", label: "距MA200", render: (r) => <Pct v={r.dist} /> },
                { key: "rsi", label: "RSI", render: (r) => fmtNum(r.rsi, 0) },
                { key: "cross", label: "最近穿越" },
                { key: "barsAgo", label: "距今", render: (r) => (r.barsAgo == null ? "—" : r.barsAgo) },
                { key: "fib", label: "61.8%位", render: (r) => fmtPx(r.fib) },
                { key: "distFib", label: "距该位", render: (r) => <Pct v={r.distFib} /> },
                { key: "status", label: "状态" },
              ]}
            />
          </>
        )}

        <h2 id="ma">多周期 MA200 <em>5m / 15m / 1h / 4h / 6h / 8h / 12h / 日线</em></h2>
        <p className="note">状态看 4h / 12h / 日线是否同侧。绿=均线上方，红=下方。反抽列：大周期跌破后，1h 是否收回 MA200。</p>
        <Table
          rows={filtered(data.maBoard)}
          columns={[
            { key: "symbol", label: "币种", left: true },
            { key: "last", label: "现价", render: (r) => fmtPx(r.last) },
            ...["5m", "15m", "1h", "4h", "6h", "8h", "12h", "1d"].map((iv) => ({
              key: iv,
              label: iv,
              render: (r) => r[iv] == null ? "—" : <span className={r[iv] >= 0 ? "up" : "down"} title={r[`${iv}Cross`]}>{r[iv] >= 0 ? "上" : "下"} {fmtPct(r[iv])}</span>,
            })),
            { key: "status", label: "状态" },
            { key: "bounce", label: "反抽" },
          ]}
        />

        <h2 id="cross">跨所对照 · Hyperliquid vs 币安 <em>OI 占比 / 资金费率差 / 溢价</em></h2>
        <p className="note">费率都换成每天%：币安 8 小时 ×3，HL 每小时 ×24。HL 占比高 = 杠杆资金偏链上。</p>
        {data.hlError ? <div className="table-wrap"><div className="empty">跨所对照不可用：{data.hlError}</div></div> : (
          <Table
            rows={filtered(data.cross)}
            columns={[
              { key: "symbol", label: "币种", left: true },
              { key: "bnOi", label: "币安 OI", render: (r) => fmtVol(r.bnOi) },
              { key: "hlOi", label: "HL OI", render: (r) => fmtVol(r.hlOi) },
              { key: "hlShare", label: "HL持仓占比", render: (r) => `${fmtNum(r.hlShare, 0)}%` },
              { key: "hlVolShare", label: "HL成交占比", render: (r) => (r.hlVolShare == null ? "—" : `${fmtNum(r.hlVolShare, 0)}%`) },
              { key: "bnFundingDaily", label: "币安费率/天", render: (r) => fmtPct(r.bnFundingDaily, 3) },
              { key: "hlFundingDaily", label: "HL费率/天", render: (r) => fmtPct(r.hlFundingDaily, 3) },
              { key: "fundingDiff", label: "费率差", render: (r) => <Pct v={r.fundingDiff} digits={3} /> },
              { key: "premium", label: "HL溢价", render: (r) => <Pct v={r.premium} digits={3} /> },
            ]}
          />
        )}

        <h2 id="steady">稳步上涨 <em>48 小时慢牛</em></h2>
        <p className="note">48h 涨≥8%、最大回撤不超过 8%、站上 15m MA200 且距离 0~25%、阳线占比≥45%、成交额≥100 万、OI 48h≥+5%。</p>
        <Table
          rows={filtered(data.steady)}
          columns={[
            { key: "symbol", label: "币种", left: true, render: (r) => <b>{r.symbol}</b> },
            { key: "grade", label: "级别", render: (r) => <span className={r.grade === "强" ? "up" : "warn"}>{r.grade}</span> },
            { key: "chg24", label: "24h", render: (r) => <Pct v={r.chg24} /> },
            { key: "chg48", label: "48h", render: (r) => <Pct v={r.chg48} /> },
            { key: "maxDd", label: "最大回撤", render: (r) => fmtPct(r.maxDd) },
            { key: "d15", label: "距15m MA200", render: (r) => <Pct v={r.d15} /> },
            { key: "qVol", label: "24h成交额", render: (r) => fmtVol(r.qVol) },
            { key: "oi48", label: "OI 48h", render: (r) => <Pct v={r.oi48} /> },
          ]}
        />

        <h2 id="burst">爆发候选 <em>大周期定方向 + OI 短期增加</em></h2>
        <p className="note">方向看 4h / 12h / 日线。距 4h MA200 超过 ±20% 标已跑远。这是候选清单，不是入场信号。</p>
        <Table
          rows={filtered(data.burst)}
          columns={[
            { key: "symbol", label: "币种", left: true },
            { key: "side", label: "方向", render: (r) => <span className={r.side === "多" ? "up" : "down"}>{r.side}</span> },
            { key: "tag", label: "类型" },
            { key: "grade", label: "级别" },
            { key: "d12", label: "12h", render: (r) => <Pct v={r.d12} /> },
            { key: "d4", label: "4h位置", render: (r) => <Pct v={r.d4} /> },
            { key: "rsi12", label: "12h RSI", render: (r) => fmtNum(r.rsi12, 0) },
            { key: "whale", label: "大户多仓", render: (r) => (r.whale == null ? "—" : `${fmtNum(r.whale, 0)}%`) },
            { key: "oi1h", label: "OI 1h", render: (r) => <Pct v={r.oi1h} /> },
            { key: "oi6h", label: "OI 6h", render: (r) => <Pct v={r.oi6h} /> },
            { key: "chg24", label: "24h", render: (r) => <Pct v={r.chg24} /> },
            { key: "vr", label: "量比", render: (r) => (r.vr == null ? "—" : `${fmtNum(r.vr, 1)}×`) },
            { key: "reason", label: "依据", left: true },
          ]}
        />

        <h2 id="stamp">踩踏预警 <em>拥挤后开始减仓，或极端费率挤仓</em></h2>
        <p className="note">① 费率偏正 + 持仓相对 5 日前抬升 + 1h 主动买≤45% + OI 回落。② |费率|≥0.10%/8h、OI24h≥+50%、|24h|≥10%。</p>
        <Table
          rows={filtered(data.stampedes)}
          columns={[
            { key: "symbol", label: "币种", left: true, render: (r) => <b>{r.symbol}</b> },
            { key: "tag", label: "类型" },
            { key: "last", label: "现价", render: (r) => fmtPx(r.last) },
            { key: "chg24", label: "24h", render: (r) => <Pct v={r.chg24} /> },
            { key: "buyPct", label: "1h主动买", render: (r) => (r.buyPct == null ? "—" : `${fmtNum(r.buyPct, 0)}%`) },
            { key: "oi1h", label: "OI 1h", render: (r) => <Pct v={r.oi1h} /> },
            { key: "oi6h", label: "OI 6h", render: (r) => <Pct v={r.oi6h} /> },
            { key: "oi5d", label: "持仓/5日前", render: (r) => <Pct v={r.oi5d} /> },
            { key: "reason", label: "依据", left: true },
          ]}
        />

        <h2>三榜共振 <em>同时出现在精选 / 资金强档 / 异动 / 刚起爆 中的至少两榜</em></h2>
        <Table
          rows={filtered(data.resonance || [])}
          columns={[
            { key: "symbol", label: "币种", left: true, render: (r) => <b>{r.symbol}</b> },
            { key: "count", label: "命中榜数" },
            { key: "boards", label: "板块", left: true, render: (r) => r.boards.join("、") },
            { key: "last", label: "现价", render: (r) => fmtPx(r.last) },
            { key: "chg24", label: "24h", render: (r) => <Pct v={r.chg24} /> },
            { key: "vr", label: "量比", render: (r) => (r.vr == null ? "—" : `${fmtNum(r.vr, 1)}×`) },
          ]}
        />

        <h2>数据说明</h2>
        <ul className="note">
          {(data.gaps || []).map((g) => <li key={g}>{g}</li>)}
        </ul>
        <div className="foot">
          数据源：币安 U 本位公开接口、CoinGlass 公开页资金费率与 24h 涨跌幅、Hyperliquid、Yahoo Finance（GC=F / NQ=F）、CFTC、CoinPaprika。
          页面每 5 分钟向本站接口取一次最新计算结果。均线形态本身无超额收益；所有指标仅供参考，不构成投资建议。
        </div>
      </div>
    </>
  );
}
