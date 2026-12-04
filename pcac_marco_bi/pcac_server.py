import os
import re
import time
import duckdb
import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel

DB_FILE = os.environ.get("PCAC_DUCKDB_PATH", "pcac_payment.duckdb")
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434").rstrip("/")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "qwen3.5:9b-q4_K_M")

app = FastAPI(title="PCAC 中国支付体系运行宏观 BI 仪表盘 API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

SCHEMA_SYSTEM_PROMPT = """你是一名精通 DuckDB SQL 和中国支付清算体系宏观数据的资深金融数据分析师。
请将用户的自然语言问题转换为一条可以直接在 DuckDB 中执行的只读 SQL 查询语句。

### 表结构：fact_pcac_payment_metrics
- period (VARCHAR): 报告期，如 '2026Q3'、'2026Q2'、'2025FY'
- period_type (VARCHAR): 'QUARTER'（季度报告）或 'YEAR'（年度总报告）。注意：画趋势或对比时切勿将 QUARTER 和 YEAR 混在一起，除非用户明确要求！
- publish_date (DATE): 报告发布日期
- category (VARCHAR): 板块，取值范围：'银行账户', '非现金支付', '银行卡', '电子支付', '支付系统'
- metric_name (VARCHAR): 指标名称，如 '非现金支付业务金额', '移动支付业务金额', '网上支付业务金额', '银行卡在用发卡总量', '借记卡在用发卡量', '信用卡和借贷合一卡在用发卡量', '银行卡授信总额', '信用卡逾期半年未偿信贷总额', '信用卡逾期半年未偿信贷总额占应偿信贷余额比例', '银联跨行支付系统处理业务金额', '网联清算平台处理业务金额' 等
- metric_value (DOUBLE): 指标数值
- unit (VARCHAR): 单位（如 '万亿元', '亿元', '亿笔', '亿张', '亿户', '%'）
- yoy_pct (DOUBLE): 同比增长率 (%)，可能为 NULL
- qoq_pct (DOUBLE): 环比增长率 (%)，可能为 NULL
- verified (BOOLEAN): 是否通过原文数字交叉校验
- source_url (VARCHAR): 原文链接

### 输出规范
- 只输出一条合法的 DuckDB SELECT 或 WITH ... SELECT 语句，不要输出解释文字。
- 涉及指标名筛选时，建议使用 LIKE '%关键词%' 以兼容微小的名称差异。
- 日期列使用 ::VARCHAR 转换，数值适当使用 ROUND(..., 2)。
"""

FORBIDDEN_SQL_PATTERN = re.compile(
    r"\b(DROP|DELETE|UPDATE|INSERT|ALTER|CREATE|REPLACE|TRUNCATE|ATTACH|DETACH|COPY|PRAGMA|EXPORT|IMPORT|CALL)\b",
    re.IGNORECASE,
)


class AskRequest(BaseModel):
    question: str
    think: bool = False


def get_conn():
    if not os.path.exists(DB_FILE):
        raise HTTPException(
            status_code=500,
            detail=f"找不到数据库文件 {DB_FILE}，请先运行 python pcac_etl_duckdb.py 抽取并入库数据。",
        )
    return duckdb.connect(DB_FILE, read_only=True)


def extract_and_validate_sql(raw_text: str) -> str:
    cleaned = re.sub(r"<think>.*?</think>", "", raw_text, flags=re.DOTALL).strip()
    fence_match = re.search(r"```(?:sql)?\s*(.*?)```", cleaned, flags=re.DOTALL | re.IGNORECASE)
    if fence_match:
        cleaned = fence_match.group(1).strip()
    cleaned = cleaned.strip().rstrip(";").strip()
    if not cleaned:
        raise ValueError("模型未返回有效的 SQL 语句。")
    if ";" in cleaned:
        raise ValueError("安全拦截：仅允许执行单条 SELECT 查询语句。")
    upper_sql = cleaned.upper()
    if not (upper_sql.startswith("SELECT") or upper_sql.startswith("WITH")):
        raise ValueError("安全拦截：只允许以 SELECT 或 WITH 开头的只读查询。")
    if FORBIDDEN_SQL_PATTERN.search(cleaned):
        raise ValueError("安全拦截：检测到不允许的写操作或系统指令关键词。")
    if not re.search(r"\bLIMIT\s+\d+\b", cleaned, flags=re.IGNORECASE):
        cleaned = f"{cleaned}\nLIMIT 200"
    return cleaned


async def call_ollama_sql(messages: list[dict], think: bool = False) -> str:
    payload = {
        "model": OLLAMA_MODEL,
        "messages": messages,
        "stream": False,
        "think": think,
        "options": {"temperature": 0.1, "num_ctx": 8192},
    }
    try:
        async with httpx.AsyncClient(timeout=120.0, trust_env=False) as client:
            resp = await client.post(f"{OLLAMA_URL}/api/chat", json=payload)
            if resp.status_code != 200:
                raise HTTPException(status_code=502, detail=f"Ollama 异常 ({resp.status_code}): {resp.text}")
            return resp.json().get("message", {}).get("content", "")
    except httpx.ConnectError:
        raise HTTPException(status_code=503, detail=f"无法连接本地 Ollama ({OLLAMA_URL})。")
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail="本地 Ollama 响应超时（>120s）。")


def normalize_metric_key(name: str) -> str:
    """将可能存在微小差异的指标名归一化为固定前端 key，兼容旧版抽取数据"""
    n = name.replace(" ", "")
    if "非现金支付" in n and "金额" in n:
        return "noncash_amt"
    if "非现金支付" in n and "笔数" in n:
        return "noncash_cnt"
    if "非银行支付机构" in n and "金额" in n:
        return "nonbank_amt"
    if "移动支付" in n and "金额" in n:
        return "mobile_amt"
    if "移动支付" in n and "笔数" in n:
        return "mobile_cnt"
    if "网上支付" in n and "金额" in n:
        return "online_amt"
    if "银行电子支付" in n and "金额" in n:
        return "epay_amt"
    if "发卡总量" in n or ("银行卡" in n and "总量" in n):
        return "card_total"
    if "借记卡" in n and ("发卡" in n or "在用" in n):
        return "debit_card"
    if "信用卡" in n and ("发卡" in n or "借贷合一" in n):
        return "credit_card"
    if "人均" in n and "银行卡" in n:
        return "card_per_capita"
    if "授信总额" in n:
        return "credit_line"
    if "逾期半年" in n and ("比例" in n or "占比" in n):
        return "overdue_ratio"
    if "逾期半年" in n and "总额" in n:
        return "overdue_amt"
    if "支付系统" in n and "金额" in n:
        return "paysys_amt"
    if "银联" in n and "金额" in n:
        return "unionpay_amt"
    if "网联" in n and "金额" in n:
        return "netsunion_amt"
    return ""


@app.get("/")
def serve_index():
    return FileResponse("pcac_index.html")


@app.get("/api/meta")
def get_meta():
    con = get_conn()
    try:
        total_rows = con.execute("SELECT COUNT(*) FROM fact_pcac_payment_metrics").fetchone()[0]
        verified_rows = con.execute("SELECT COUNT(*) FROM fact_pcac_payment_metrics WHERE verified = TRUE").fetchone()[0]
        periods = con.execute("""
            SELECT period, period_type, MAX(publish_date)::VARCHAR AS pub_date, COUNT(*) AS cnt
            FROM fact_pcac_payment_metrics
            GROUP BY period, period_type
            ORDER BY period DESC
        """).fetchall()
        return {
            "db_file": DB_FILE,
            "ollama_model": OLLAMA_MODEL,
            "total_rows": total_rows,
            "verified_rows": verified_rows,
            "periods": [{"period": r[0], "period_type": r[1], "publish_date": r[2], "cnt": r[3]} for r in periods],
        }
    finally:
        con.close()


@app.get("/api/macro")
def get_macro_data(period_type: str = Query("QUARTER")):
    con = get_conn()
    try:
        rows = con.execute("""
            SELECT
                period,
                publish_date::VARCHAR AS publish_date,
                category,
                metric_name,
                metric_value,
                unit,
                yoy_pct,
                qoq_pct,
                verified,
                source_url
            FROM fact_pcac_payment_metrics
            WHERE period_type = ?
            ORDER BY period ASC, category ASC, metric_name ASC
        """, [period_type]).fetchall()

        cols = ["period", "publish_date", "category", "metric_name", "metric_value", "unit", "yoy_pct", "qoq_pct", "verified", "source_url"]
        records = [dict(zip(cols, r)) for r in rows]

        # 按期组装结构化时间序列
        periods = sorted(list({r["period"] for r in records}))
        by_period = {p: {} for p in periods}
        for r in records:
            key = normalize_metric_key(r["metric_name"])
            if key:
                by_period[r["period"]][key] = r

        def series_of(key):
            return [by_period[p][key]["metric_value"] if key in by_period[p] else None for p in periods]

        latest_period = periods[-1] if periods else None
        latest_data = by_period.get(latest_period, {}) if latest_period else {}

        return {
            "period_type": period_type,
            "periods": periods,
            "latest_period": latest_period,
            "latest_kpis": {
                "noncash_amt": latest_data.get("noncash_amt"),
                "mobile_amt": latest_data.get("mobile_amt"),
                "card_total": latest_data.get("card_total"),
                "overdue_ratio": latest_data.get("overdue_ratio"),
            },
            "series": {
                "noncash_amt": series_of("noncash_amt"),
                "epay_amt": series_of("epay_amt"),
                "nonbank_amt": series_of("nonbank_amt"),
                "mobile_amt": series_of("mobile_amt"),
                "online_amt": series_of("online_amt"),
                "debit_card": series_of("debit_card"),
                "credit_card": series_of("credit_card"),
                "card_per_capita": series_of("card_per_capita"),
                "credit_line": series_of("credit_line"),
                "overdue_amt": series_of("overdue_amt"),
                "overdue_ratio": series_of("overdue_ratio"),
                "paysys_amt": series_of("paysys_amt"),
                "unionpay_amt": series_of("unionpay_amt"),
                "netsunion_amt": series_of("netsunion_amt"),
            },
            "records": records[::-1],  # 明细表按最新期数倒序
        }
    finally:
        con.close()


@app.post("/api/ask")
async def ask_natural_language(req: AskRequest):
    question = req.question.strip()
    if not question:
        raise HTTPException(status_code=400, detail="请输入查询问题。")

    t0 = time.perf_counter()
    messages = [
        {"role": "system", "content": SCHEMA_SYSTEM_PROMPT},
        {"role": "user", "content": question},
    ]
    raw_reply = await call_ollama_sql(messages, think=req.think)
    try:
        sql = extract_and_validate_sql(raw_reply)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"{e}\n模型原始输出: {raw_reply[:300]}")

    con = get_conn()
    retried = False
    try:
        try:
            cur = con.execute(sql)
            rows = cur.fetchall()
            cols = [d[0] for d in cur.description]
        except Exception as db_err:
            retried = True
            messages.append({"role": "assistant", "content": sql})
            messages.append({
                "role": "user",
                "content": f"上述 SQL 在 DuckDB 执行报错：{db_err}\n请修正语法并仅输出修正后的 DuckDB SQL。",
            })
            retry_reply = await call_ollama_sql(messages, think=req.think)
            sql = extract_and_validate_sql(retry_reply)
            cur = con.execute(sql)
            rows = cur.fetchall()
            cols = [d[0] for d in cur.description]
    except HTTPException:
        raise
    except Exception as final_err:
        raise HTTPException(status_code=400, detail=f"SQL 执行失败: {final_err}\nSQL:\n{sql}")
    finally:
        con.close()

    serialized_rows = [
        [v if isinstance(v, (int, float, str, bool, type(None))) else str(v) for v in r]
        for r in rows
    ]
    return {
        "question": question,
        "model": OLLAMA_MODEL,
        "sql": sql,
        "columns": cols,
        "rows": serialized_rows,
        "row_count": len(serialized_rows),
        "retried": retried,
        "elapsed_ms": int((time.perf_counter() - t0) * 1000),
    }
