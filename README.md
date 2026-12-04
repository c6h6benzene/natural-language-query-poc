# 支付数据自然语言问数

本仓库包含两个支付数据分析原型。两个看板都使用 DuckDB 存储和查询数据、FastAPI 提供接口、ECharts 展示图表，并通过本地 Ollama 支持中文自然语言问数。

## 子项目

| 项目 | 数据与功能 | 本地地址 |
| --- | --- | --- |
| [Mastercard ISO 8583 交易看板](mastercard_duckdb_bi/README.md) | 生成和分析模拟授权交易，查看交易笔数、金额和授权通过率，支持按日期、地区等条件筛选和问数。 | [8000](http://localhost:8000) |
| [中国支付体系宏观趋势看板](pcac_marco_bi/README.md) | 从中国支付清算协会的公开运行报告中抽取指标，展示银行卡、电子支付及支付系统等趋势，支持自然语言查询和原文校验。 | [8001](http://localhost:8001) |

## 快速启动

准备 Python 3.10 或更高版本。启动本地 Ollama，拉取两个项目共用的默认模型。

```bash
ollama pull qwen3.5:9b-q4_K_M
```

从仓库根目录运行下面任一组命令。若要同时运行两个看板，请分别在两个终端中启动。

### Mastercard 交易看板

```bash
cd mastercard_duckdb_bi
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python gen_and_load_duckdb.py --rows 100000
python -m uvicorn server:app --reload --port 8000
```

已有 `mastercard.duckdb` 时，可跳过数据生成。启动后访问 [交易看板](http://localhost:8000)。

### 中国支付体系宏观趋势看板

```bash
cd pcac_marco_bi
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python pcac_etl_duckdb.py --limit 12 --include-annual
python -m uvicorn pcac_server:app --reload --port 8001
```

已有 `pcac_payment.duckdb` 时，可跳过报告抓取和指标抽取。在线导入会检查协会档案首页并复用已缓存的较早报告和 PDF。启动后访问 [宏观趋势看板](http://localhost:8001)。

分批下载、基于缓存重新抽取和仅复核失败指标的命令见 [PCAC 使用说明](pcac_marco_bi/README.md#补抓与重新抽取)。

## 本地配置与数据

- 两个项目均可通过 `OLLAMA_URL` 和 `OLLAMA_MODEL` 指定模型服务地址和模型名称。默认服务地址为 `http://localhost:11434`。
- 看板默认读取各自目录下的 DuckDB 文件。可分别通过 `MC_DUCKDB_PATH` 和 `PCAC_DUCKDB_PATH` 更改读取路径。
- 浏览器通过 CDN 加载 ECharts。数据库、模拟交易 CSV、报告索引、下载的 PDF、正文缓存和 Python 虚拟环境由根目录的 [`.gitignore`](.gitignore) 排除。

## 运行测试

分别进入 `mastercard_duckdb_bi` 或 `pcac_marco_bi` 目录，安装该项目依赖后运行。

```bash
python -m unittest discover -s tests
```
