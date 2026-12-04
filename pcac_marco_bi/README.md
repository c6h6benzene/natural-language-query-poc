# 中国支付体系运行宏观趋势 BI 仪表盘（DuckDB + Ollama 版）

从中国支付清算协会官网获取支付体系运行报告，解析公告正文或 PDF 附件，通过本地 Ollama 抽取指标并写入 DuckDB。FastAPI 和 ECharts 提供宏观趋势看板、原文数值审计和自然语言问数。

## 文件清单

- `pcac_etl_duckdb.py` 抓取报告、校验抽取结果并写入 DuckDB。
- `pcac_server.py` 提供 `/api/meta`、`/api/macro` 和 `/api/ask`。
- `pcac_index.html` 展示趋势图、原文数值审计表和问答界面。浏览器通过 CDN 加载 ECharts。
- `requirements.txt` 列出 Python 依赖。

## 快速启动

使用 Python 3.10 或更高版本。启动本地 Ollama 后，从本项目目录运行以下命令。

```bash
ollama pull qwen3.5:9b-q4_K_M
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

已有 `pcac_payment.duckdb` 时，可直接启动看板。首次构建数据库或补抓报告时，运行以下命令。ETL 需要访问中国支付清算协会网站并连接 Ollama。

```bash
python pcac_etl_duckdb.py --limit 12 --include-annual
```

启动服务后，浏览器打开 [宏观趋势看板](http://localhost:8001)。使用自然语言问数时，保持 Ollama 运行。

```bash
python -m uvicorn pcac_server:app --reload --port 8001
```

## 补抓与重新抽取

- `--start-at N` 从筛选后的第 N 期报告开始，默认从第 1 期开始。`--limit N` 指定从起始位置选取多少期，默认 8 期，设为 `0` 可选取剩余全部。跳过已完成的报告发生在选择之后。
- 默认只选季度报告，加入 `--include-annual` 后同时选取年度报告。分批处理时请保持筛选条件一致。ETL 会自动翻页并解析旧报告的 PDF 查看器链接。
- 在线模式会把报告索引保存到 `pcac_cache/report_index.json`。后续运行先检查首页是否有新报告，再复用已缓存的较早条目。索引不足时继续翻页。使用 `--refresh-archive` 可重新检查所有存档页。
- 下载报告或 PDF 附件时，终端显示已接收的字节数。服务器提供文件总大小时，也显示完成百分比。
- 抽取使用 24 个标准指标名。Ollama 的输出 Schema 限定指标名，ETL 写入前还会检查指标名、类别、数值及重复项。报告中未出现的指标可以省略。
- 每期指标和完成记录在同一个事务内提交。单期处理失败时，ETL 继续处理其他报告，并在结束时返回非零状态。再次运行普通导入时会跳过已完成的报告，并从本地缓存或网站重试选择范围内尚未完成的报告。
- 旧数据库中已有全部 24 个标准指标的报告期视为已完成。其余旧报告期由 ETL 再处理一次。
- `--reextract` 会重新抽取选中的报告，包括已完成的报告期。ETL 仍会读取在线报告列表，但优先使用本地正文缓存，必要时从本地 PDF 重新解析正文。
- `--refresh` 从 DuckDB 选择已入库的报告，优先重新解析本地 PDF，也可使用已有的正文缓存。缺少可用缓存时跳过。此模式无需访问协会网站，仍需连接 Ollama。
- `--redownload` 会重新下载并抽取选中的报告，同时更新缓存。原来使用 `--refresh` 强制下载的命令请改用此选项。
- 重新抽取会更新本次抽取到的指标，并保留已入库但本次未返回的指标。

如果已重新下载前 15 期，使用相同的筛选条件从第 16 期继续。

```bash
python pcac_etl_duckdb.py --redownload --start-at 16 --limit 0 --include-annual
```

补抓整个报告时，使用普通导入。只重试已入库但原文校验失败的指标时，使用 `--refresh --failed-only`。该模式只选择存在需复核指标的本地报告，且只更新重新抽取并通过校验的指标。

```bash
python pcac_etl_duckdb.py --refresh --failed-only --limit 0 --include-annual
```

## 原文校验

抽取前会整理 PDF 正文拆开的数字与汉字。校验时比较完整数值及单位，支持同类单位的精确换算，例如 8607.25 万户等于 0.860725 亿户。新抽取的同类单位会统一为各指标的标准入库单位。校验只确认原文存在数值和单位相符的文本，指标归属仍需结合上下文核对。

使用本地正文缓存重新校验已入库的指标，无需连接网站或 Ollama。此命令只修改校验状态，缺少缓存的记录保留原状态。

```bash
python pcac_etl_duckdb.py --reverify
```

## 本地配置与测试

- ETL 的 HTTPX 依赖包含 SOCKS 支持，可使用环境中的代理设置。
- `OLLAMA_URL` 和 `OLLAMA_MODEL` 同时用于 ETL 和问数接口。默认服务地址为 `http://localhost:11434`，默认模型为 `qwen3.5:9b-q4_K_M`。
- ETL 和看板默认使用当前目录下的 `pcac_payment.duckdb`。自定义路径时，ETL 使用 `--db`，看板使用环境变量 `PCAC_DUCKDB_PATH`。
- `pcac_cache/` 保存以报告链接为键的 `.txt` 正文和下载的 `.pdf` 原件。已有的纯文本缓存可继续使用，PDF 会在下次实际下载时缓存。DuckDB 数据库、缓存和虚拟环境由 [`.gitignore`](.gitignore) 排除。

安装依赖后，可以运行本地 ETL 测试。

```bash
python -m unittest discover -s tests
```
