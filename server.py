import asyncio
import logging
import os
import time
from datetime import datetime
from threading import Event, Timer
from typing import Optional
from zoneinfo import ZoneInfo

import duckdb
import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from chatbi import TABLE, AskRequest, QueryPlan, build_query, planner_messages, predefined_reply
from metrics import NET_SALE, metric_sql

logger = logging.getLogger(__name__)

DB_FILE = os.environ.get("MC_DUCKDB_PATH", "mastercard.duckdb")
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434").rstrip("/")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "qwen3.5:9b-q4_K_M")
BUSINESS_TIMEZONE = ZoneInfo(os.environ.get("MC_BUSINESS_TIMEZONE", "Asia/Shanghai"))
MODEL_TIMEOUT = 120
THINK_TIMEOUT = 30
QUERY_TIMEOUT = 5
PLAN_SCHEMA = QueryPlan.model_json_schema()

app = FastAPI(title="Mastercard ISO 8583 DuckDB + Ollama ChatBI API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def get_conn():
    if not os.path.exists(DB_FILE):
        raise HTTPException(
            status_code=500,
            detail="找不到数据库文件，请先生成并导入模拟数据。",
        )
    return duckdb.connect(DB_FILE, read_only=True, config={"enable_external_access": "false"})


def execute_ask_query(sql, params, max_rows):
    with get_conn() as con:
        expired = Event()

        def interrupt():
            expired.set()
            con.interrupt()

        timer = Timer(QUERY_TIMEOUT, interrupt)
        timer.start()
        try:
            rows = con.execute(sql, params).fetchmany(max_rows)
        except duckdb.InterruptException:
            raise HTTPException(status_code=504, detail="数据查询超时，请缩小日期范围。") from None
        finally:
            timer.cancel()
            timer.join()
        if expired.is_set():
            raise HTTPException(status_code=504, detail="数据查询超时，请缩小日期范围。")
        return rows


def get_coverage():
    rows = execute_ask_query(f"SELECT MIN(tx_date), MAX(tx_date) FROM {TABLE}", [], 1)
    return rows[0]


async def request_query_plan(messages, think):
    async with httpx.AsyncClient(timeout=MODEL_TIMEOUT, trust_env=False) as client:
        for attempt in range(2):
            use_thinking = think and attempt == 0
            request = client.post(
                f"{OLLAMA_URL}/api/chat",
                json={
                    "model": OLLAMA_MODEL,
                    "messages": messages,
                    "format": PLAN_SCHEMA,
                    "stream": False,
                    "think": use_thinking,
                    "options": {
                        "temperature": 0,
                        "num_ctx": 8192,
                        "num_predict": 1536 if use_thinking else 512,
                    },
                },
            )
            if use_thinking:
                try:
                    response = await asyncio.wait_for(request, timeout=THINK_TIMEOUT)
                except (asyncio.TimeoutError, httpx.TimeoutException):
                    continue
            else:
                response = await request
            response.raise_for_status()
            try:
                content = response.json()["message"]["content"]
                return QueryPlan.model_validate_json(content), bool(attempt)
            except (ValueError, TypeError, KeyError):
                if attempt == 0:
                    messages = [
                        *messages,
                        {"role": "user", "content": "请重新生成符合 JSON Schema 的单个对象。排序字段须在指标或分组中。若问题有歧义，请改用 clarify。"},
                    ]
        raise HTTPException(status_code=502, detail="模型未能生成有效的查询参数，请换一种问法。")


async def get_query_plan(messages, think):
    try:
        return await asyncio.wait_for(request_query_plan(messages, think), timeout=MODEL_TIMEOUT)
    except (asyncio.TimeoutError, httpx.TimeoutException):
        raise HTTPException(status_code=504, detail="本地 Ollama 响应超时，请稍后重试或关闭思考模式。") from None
    except httpx.ConnectError:
        raise HTTPException(status_code=503, detail="无法连接本地 Ollama，请确认服务已启动。") from None
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            raise HTTPException(status_code=502, detail=f"Ollama 找不到模型，请确认已拉取 {OLLAMA_MODEL}。") from None
        raise HTTPException(status_code=502, detail="本地 Ollama 返回错误，请检查服务日志。") from None
    except httpx.RequestError:
        raise HTTPException(status_code=502, detail="本地 Ollama 请求失败，请检查连接。") from None


def build_where(
    start_date: Optional[str],
    end_date: Optional[str],
    currency: str,
    region: str,
    channel: str,
    drill_mcc: Optional[str],
    drill_date: Optional[str] = None,
):
    clauses = ["1=1"]
    params = []
    if start_date:
        clauses.append("tx_date >= ?::DATE")
        params.append(start_date)
    if end_date:
        clauses.append("tx_date <= ?::DATE")
        params.append(end_date)
    if currency and currency != "ALL":
        clauses.append("de49_currency = ?")
        params.append(currency)
    if region and region != "ALL":
        clauses.append("region = ?")
        params.append(region)
    if channel and channel != "ALL":
        clauses.append("channel = ?")
        params.append(channel)
    if drill_mcc:
        clauses.append("de18_mcc = ?")
        params.append(drill_mcc)
    if drill_date:
        clauses.append("tx_date = ?::DATE")
        params.append(drill_date)
    return " AND ".join(clauses), params


@app.get("/")
def serve_index():
    return FileResponse("index.html")


@app.get("/api/meta")
def get_meta():
    con = get_conn()
    try:
        row = con.execute("""
            SELECT
                MIN(tx_date)::VARCHAR AS min_date,
                MAX(tx_date)::VARCHAR AS max_date,
                COUNT(*) AS total_rows
            FROM dwd_mc_iso8583_tx
        """).fetchone()
        currencies = [r[0] for r in con.execute("SELECT DISTINCT de49_currency FROM dwd_mc_iso8583_tx ORDER BY 1").fetchall()]
        regions = [r[0] for r in con.execute("SELECT DISTINCT region FROM dwd_mc_iso8583_tx ORDER BY 1").fetchall()]
        return {
            "db_file": DB_FILE,
            "ollama_model": OLLAMA_MODEL,
            "min_date": row[0],
            "max_date": row[1],
            "total_rows": row[2],
            "currencies": currencies,
            "regions": regions,
        }
    finally:
        con.close()


@app.post("/api/ask")
async def ask_natural_language(req: AskRequest):
    question = req.question.strip()
    if not question:
        raise HTTPException(status_code=400, detail="请输入查询问题。")

    started = time.perf_counter()
    today = datetime.now(BUSINESS_TIMEZONE).date()
    try:
        coverage = await run_in_threadpool(get_coverage)
        plan = predefined_reply(question)
        retried = False
        if plan is None:
            messages = planner_messages(question, today, coverage, req.dashboard_scope)
            plan, retried = await get_query_plan(messages, req.think)

        result = {
            "question": question,
            "model": OLLAMA_MODEL,
            "status": plan.status,
            "coverage": {"start": coverage[0], "end": coverage[1]},
            "retried": retried,
            "thinking_fallback": req.think and retried,
        }
        if plan.status == "query":
            sql, params, columns, metadata = build_query(plan, req.dashboard_scope, coverage, today, question)
            limit = metadata["limit"]
            rows = await run_in_threadpool(execute_ask_query, sql, params, limit + 1)
            result.update(
                metadata,
                sql=sql,
                params=params,
                columns=columns,
                rows=rows[:limit],
                row_count=min(len(rows), limit),
                has_more=len(rows) > limit,
            )
        else:
            result["message"] = plan.message
    except duckdb.Error:
        logger.exception("ChatBI database query failed")
        raise HTTPException(status_code=500, detail="数据库查询失败，请检查本地服务日志。") from None

    result["elapsed_ms"] = round((time.perf_counter() - started) * 1000)
    return result


@app.get("/api/dashboard")
def get_dashboard(
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    currency: str = Query("ALL"),
    region: str = Query("ALL"),
    channel: str = Query("ALL"),
    drill_date: Optional[str] = Query(None),
    drill_mcc: Optional[str] = Query(None),
):
    con = get_conn()
    try:
        where_sql, params = build_where(start_date, end_date, currency, region, channel, drill_mcc)

        daily_metrics = (
            "auth_cnt", "approved_cnt", "sales_approved_cnt", "reversed_cnt",
            "net_gmv", "nfc_cnt", "chip_cnt", "dec51", "dec05", "dec91",
            "approval_rate", "reversal_rate", "nfc_rate",
        )
        fields = ",\n                ".join(
            f"{metric_sql(key, 2 if key == 'net_gmv' else None)} AS {key}"
            for key in daily_metrics
        )
        daily_sql = f"""
            SELECT tx_date::VARCHAR AS date, MAX(dow) AS dow,
                GROUPING(tx_date) AS is_summary,
                {fields}
            FROM {TABLE}
            WHERE {where_sql}
            GROUP BY GROUPING SETS ((tx_date), ())
            ORDER BY tx_date NULLS LAST
        """
        daily_rows = con.execute(daily_sql, params).fetchall()
        daily_cols = [d[0] for d in con.description]
        daily = []
        summary = {}
        for row in daily_rows:
            record = dict(zip(daily_cols, row))
            if record.pop("is_summary"):
                summary = {key: record[key] for key in daily_metrics}
            else:
                daily.append(record)

        mcc_sql = f"""
            WITH daily_mcc AS (
                SELECT
                    tx_date,
                    CASE WHEN dow >= 5 THEN 'Weekend' ELSE 'Weekday' END AS day_type,
                    de18_mcc,
                    COUNT(*) AS cnt
                FROM dwd_mc_iso8583_tx
                WHERE {where_sql}
                  AND {NET_SALE}
                GROUP BY 1, 2, 3
            )
            SELECT
                de18_mcc AS mcc,
                ROUND(COALESCE(AVG(cnt) FILTER (WHERE day_type = 'Weekday'), 0), 1) AS wd_avg,
                ROUND(COALESCE(AVG(cnt) FILTER (WHERE day_type = 'Weekend'), 0), 1) AS we_avg
            FROM daily_mcc
            GROUP BY de18_mcc
        """
        mcc_rows = con.execute(mcc_sql, params).fetchall()
        mcc_list = []
        for mcc_code, wd_avg, we_avg in mcc_rows:
            lift = round(((we_avg - wd_avg) / wd_avg * 100.0), 1) if wd_avg > 0 else 0.0
            mcc_list.append({"mcc": mcc_code, "wd_avg": wd_avg, "we_avg": we_avg, "lift": lift})
        mcc_list.sort(key=lambda x: x["lift"])

        heat_where, heat_params = build_where(
            start_date, end_date, currency, region, channel, drill_mcc, drill_date=drill_date
        )
        heat_sql = f"""
            WITH per_day_hour AS (
                SELECT
                    tx_date,
                    dow,
                    tx_hour,
                    {metric_sql('auth_cnt')} AS cnt,
                    {metric_sql('approved_cnt')} AS app_cnt
                FROM dwd_mc_iso8583_tx
                WHERE {heat_where}
                GROUP BY 1, 2, 3
            )
            SELECT
                tx_hour,
                dow,
                ROUND(AVG(cnt), 1) AS avg_cnt,
                ROUND(100.0 * SUM(app_cnt) / NULLIF(SUM(cnt), 0), 1) AS app_rate
            FROM per_day_hour
            GROUP BY tx_hour, dow
            ORDER BY dow, tx_hour
        """
        heat_rows = con.execute(heat_sql, heat_params).fetchall()
        heatmap = [[r[0], r[1], r[2], r[3] or 0.0] for r in heat_rows]

        return {
            "daily": daily,
            "summary": summary,
            "mcc": mcc_list,
            "heatmap": heatmap,
        }
    finally:
        con.close()
