import { computeRadar } from "../lib/compute.js";

const data = await computeRadar((msg) => console.log(msg), { deadline: Date.now() + 20 * 60 * 1000 });
console.log(JSON.stringify({
  generatedAt: data.generatedAt,
  universe: data.universe,
  picks: data.picks.map((x) => x.symbol + x.side),
  fundStrong: data.fundStrong,
  yidong: data.yidong.slice(0, 5).map((x) => x.symbol),
  ignite: data.ignite.map((x) => x.symbol),
  gold: data.gold,
  nasdaqLast: data.nasdaq?.last,
  cross: data.cross.slice(0, 3),
  gaps: data.gaps,
}, null, 2));
