# 币安雷达

网页版加密市场雷达。打开页面后会用公开行情计算各板块，并大约每 5 分钟自动刷新。

## Render 独立部署

仓库根目录的 `render.yaml` 可在 Render Free Web Service（新加坡）部署。未设置 `DATABASE_URL` 时，快照、扫描锁、限流暂停和补齐进度会写到 `/tmp/market-radar-state.json`。设置了 `DATABASE_URL` 时仍使用 Postgres。

健康检查路径是 `/api/health`。

## 本地运行

```bash
npm install
npm run dev
```

浏览器打开 http://localhost:3000

首次计算大约需要 1 分钟。之后接口会返回缓存结果，后台继续按 5 分钟重算。

## 数据

- 币安 U 本位永续公开接口（行情、K 线、持仓、资金费率）
- Hyperliquid 公开接口
- Yahoo Finance：COMEX 黄金 GC=F、纳指期货 NQ=F
- CFTC 黄金持仓
- CoinPaprika：ATH 回撤；流通市值在币安 CMC 流通量缺失时备用

不需要任何 API Key。所有数字都来自当时的公开数据；某个板块算不出来时，页面会直接写明，不会填假数据。

仅供参考，不构成投资建议。
