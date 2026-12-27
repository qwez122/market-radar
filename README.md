# 币安雷达（Render 版）

币安 USDT 永续雷达：涨幅/跌幅榜、八线起爆候选（4h）、OI 异动、资金费率、成交额 Top100。
Python stdlib only，免 key，数据走 www.binance.com 代理 fapi，缓存 15 分钟。

本地运行：`PORT=8080 python3 app.py`，打开 http://localhost:8080

Render 部署：New → Blueprint → 选本仓库（render.yaml 已定 Singapore 免费版），
或 New → Web Service 手动选 Singapore / Free，Start Command `python3 app.py`。
注意地区必须 Singapore 或 Frankfurt，美国区币安 API 回 451。免费版闲置 15 分钟休眠，打开约 1 分钟唤醒。
