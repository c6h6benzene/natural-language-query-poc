# Mastercard ISO 8583 BI 仪表盘（DuckDB + 本地 Ollama ChatBI 版）

在 FastAPI + DuckDB + ECharts 仪表盘中，使用本地 **Ollama (`qwen3.5:9b-q4_K_M`)** 解析自然语言问题。后端校验结构化查询参数，使用看板共用的指标定义生成参数化 SQL。数据库和模型推理在本机运行，页面通过 CDN 加载 ECharts。

## 快速启动

### 1. 拉取本地模型（如尚未拉取）
```bash
ollama pull qwen3.5:9b-q4_K_M
```

### 2. 安装 Python 依赖

使用 Python 3.10 或更高版本。

```bash
pip install -r requirements.txt
```

### 3. 生成数据并导入 DuckDB
```bash
python gen_and_load_duckdb.py --rows 100000
```
（若已有 `mastercard.duckdb`，可直接跳过此步。）

### 4. 启动服务
```bash
uvicorn server:app --reload --port 8000
```
浏览器打开 `http://localhost:8000` 即可使用。

## 环境变量配置（可选）
如需更换模型或 Ollama 地址，可在启动前设置环境变量：
```bash
export OLLAMA_URL="http://localhost:11434"
export OLLAMA_MODEL="qwen3.5:9b-q4_K_M"
export MC_DUCKDB_PATH="mastercard.duckdb"
export MC_BUSINESS_TIMEZONE="Asia/Shanghai"
```

## 自然语言问数

- 默认查询全库，并应用问句中的条件。可以切换为“沿用看板筛选和下钻”，这时看板与问句的条件取交集。
- 支持按自然月（YYYY-MM）和地区汇总。未加限定的“交易笔数和金额”按全部授权响应统计，金额按固定汇率折算为 HKD，包含未通过的响应，退款按报文金额计入。可以指定“授权通过金额”或“净 GMV”使用相应口径。
- 结果显示查询日期、数据覆盖范围、指标定义和 SQL 参数。“最近 N 天”按业务时区计算，包含今天。
- `POST /api/ask` 接收 `question`、可选的 `think` 和 `dashboard_scope`。结果状态为 `query`、`clarify` 或 `unsupported`。查询最多展示 200 行，单条 DuckDB 查询预算为 5 秒，模型解析与一次重试共用 120 秒预算。
- 深度思考的首次尝试最多 30 秒，超时或输出无效时回退到普通模式。
