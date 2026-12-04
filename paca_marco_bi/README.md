# 中国支付体系运行宏观趋势 BI 仪表盘（DuckDB + Ollama 版）

从中国支付清算协会官网自动下载并解析 PDF 运行报告，经由本地 **Ollama (`qwen3.5:9b-q4_K_M`)** 结构化抽取入库 **DuckDB**，并通过 **FastAPI + ECharts** 展示宏观趋势与自然语言查库。

## 文件清单
- `pcac_etl_duckdb.py`：升级版 ETL 脚本（已锁定 24 个标准指标名 `enum`，支持 PDF 自动解析、断点续跑跳过已入库期数）。
- `pcac_server.py`：FastAPI 后端，提供 `/api/meta`、`/api/macro` 与 `/api/ask`（已内置 `trust_env=False` 直连本地 Ollama）。
- `pcac_index.html`：ECharts 5 宏观趋势仪表盘 + 原文校验审计表 + AI 问答框。
- `requirements.txt`：依赖列表。

## 快速启动

1. **把你已生成的 `pcac_payment.duckdb` 复制到本目录**（或直接运行下面命令继续补抓更多期数）：
   ```bash
   # 继续补抓最近 12 期（已入库的 2026Q3/2026Q2 会自动跳过）
   python pcac_etl_duckdb.py --limit 12 --include-annual
   ```
2. **启动宏观 BI 服务**（使用 8001 端口，避免与之前的 8000 端口冲突）：
   ```bash
   uvicorn pcac_server:app --reload --port 8001
   ```
3. 浏览器打开 `http://localhost:8001` 即可查看。
