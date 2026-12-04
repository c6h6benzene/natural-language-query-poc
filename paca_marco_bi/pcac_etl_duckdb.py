import argparse
import hashlib
import json
import os
import re
import time
from urllib.parse import urljoin
import io
from pypdf import PdfReader

import duckdb
import httpx
from bs4 import BeautifulSoup

# ================= 配置区 =================
LIST_URL = "https://www.pcac.org.cn/pcac/xyjj/xysj/index.html"
CACHE_DIR = "pcac_cache"
DB_FILE = "pcac_payment.duckdb"
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434").rstrip("/")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "qwen3.5:9b-q4_K_M")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    )
}

# 强制 Ollama 按此 JSON Schema 返回结构化指标
EXTRACTION_SCHEMA = {
    "type": "object",
    "properties": {
        "metrics": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "enum": ["银行账户", "非现金支付", "银行卡", "电子支付", "支付系统"]
                    },
                    "metric_name": {"type": "string"},
                    "metric_value": {"type": "number"},
                    "unit": {
                        "type": "string",
                        "enum": ["万亿元", "亿元", "亿笔", "万笔", "亿张", "亿户", "%", "张", "户"]
                    },
                    "yoy_pct": {"type": ["number", "null"]},
                    "qoq_pct": {"type": ["number", "null"]}
                },
                "required": ["category", "metric_name", "metric_value", "unit", "yoy_pct", "qoq_pct"]
            }
        }
    },
    "required": ["metrics"]
}

SYSTEM_PROMPT = """你是一名金融数据抽取专家。请从央行/中国支付清算协会发布的《支付体系运行总体情况》公告正文中，精确提取以下核心宏观指标（原文未提及的指标请直接跳过，不要编造）：

1. 银行账户：
   - 银行账户总数（亿户）
   - 个人银行账户数（亿户）
   - 单位银行账户数（亿户）
2. 非现金支付：
   - 非现金支付业务笔数（亿笔）
   - 非现金支付业务金额（万亿元）
3. 银行卡：
   - 银行卡在用发卡总量（亿张）
   - 借记卡在用发卡量（亿张）
   - 信用卡和借贷合一卡在用发卡量（亿张）
   - 人均持有银行卡（张）
   - 银行卡授信总额（万亿元）
   - 信用卡逾期半年未偿信贷总额（亿元）
   - 信用卡逾期半年未偿信贷总额占应偿信贷余额比例（%）
4. 电子支付：
   - 银行电子支付业务笔数（亿笔）
   - 银行电子支付业务金额（万亿元）
   - 移动支付业务笔数（亿笔）
   - 移动支付业务金额（万亿元）
   - 网上支付业务笔数（亿笔）
   - 网上支付业务金额（万亿元）
   - 非银行支付机构处理网络支付业务笔数（亿笔）
   - 非银行支付机构处理网络支付业务金额（万亿元）
5. 支付系统：
   - 支付系统共处理支付业务笔数（亿笔）
   - 支付系统共处理支付业务金额（万亿元）
   - 银联跨行支付系统处理业务金额（万亿元）
   - 网联清算平台处理业务金额（万亿元）

要求：
- metric_value 必须是纯数字，严格忠实于原文数值与单位。
- yoy_pct 为同比增长率（下降请用负数，如同比下降 2.5% 记为 -2.5；原文未提填 null）。
- qoq_pct 为环比增长率（下降请用负数；原文未提填 null）。
- 严格按照给定的 JSON Schema 输出。
"""


def parse_period_from_title(title: str):
    """从标题解析报告期与类型，如 '2026年第三季度支付体系运行总体情况' -> ('2026Q3', 'QUARTER')"""
    q_map = {"第一季度": "Q1", "第二季度": "Q2", "第三季度": "Q3", "第四季度": "Q4"}
    m_q = re.search(r"(20\d{2})年(第[一二三四]季度)", title)
    if m_q:
        return f"{m_q.group(1)}{q_map[m_q.group(2)]}", "QUARTER"
    m_y = re.search(r"(20\d{2})年(?:度)?支付体系运行总体情况", title)
    if m_y:
        return f"{m_y.group(1)}FY", "YEAR"
    return None, None


def fetch_report_list(limit: int, include_annual: bool = False):
    """支持自动翻页抓取列表页（limit=0 表示全量抓取）"""
    print(f"[1/4] 正在获取报告列表（{'全量' if limit == 0 else f'最多 {limit} 期'}）...")
    reports = []
    seen_periods = set()
    visited_pages = set()
    current_url = LIST_URL
    page_num = 1

    with httpx.Client(headers=HEADERS, timeout=30.0, follow_redirects=True) as client:
        while current_url and current_url not in visited_pages:
            visited_pages.add(current_url)
            print(f"  -> 扫描第 {page_num} 页: {current_url}")
            resp = client.get(current_url)
            resp.encoding = resp.charset_encoding or "utf-8"
            soup = BeautifulSoup(resp.text, "html.parser")

            for a in soup.find_all("a", href=True):
                title = a.get_text(strip=True)
                if "支付体系运行总体情况" not in title:
                    continue
                period, period_type = parse_period_from_title(title)
                if not period or period in seen_periods:
                    continue
                if not include_annual and period_type != "QUARTER":
                    continue

                parent_text = a.parent.get_text(" ", strip=True) if a.parent else ""
                date_m = re.search(r"20\d{2}-\d{2}-\d{2}", parent_text)
                pub_date = date_m.group(0) if date_m else None

                reports.append({
                    "title": title,
                    "period": period,
                    "period_type": period_type,
                    "publish_date": pub_date,
                    "url": urljoin(current_url, a["href"]),
                })
                seen_periods.add(period)
                if limit > 0 and len(reports) >= limit:
                    print(f"共匹配到 {len(reports)} 篇报告: {[r['period'] for r in reports]}")
                    return reports

            # 查找“下一页”链接
            next_link = soup.find("a", string=re.compile(r"下一页"))
            if next_link and next_link.get("href"):
                next_url = urljoin(current_url, next_link["href"])
                current_url = next_url if next_url != current_url else None
                page_num += 1
                time.sleep(1.0)
            else:
                current_url = None

    print(f"共匹配到 {len(reports)} 篇报告: {[r['period'] for r in reports]}")
    return reports


def fetch_article_text(url: str) -> str:
    """抓取单篇公告正文：自动检测并下载解析页面中的 PDF 附件（带本地缓存）"""
    os.makedirs(CACHE_DIR, exist_ok=True)
    cache_key = hashlib.md5(url.encode("utf-8")).hexdigest()
    cache_path = os.path.join(CACHE_DIR, f"{cache_key}.txt")

    if os.path.exists(cache_path):
        with open(cache_path, "r", encoding="utf-8") as f:
            cached = f.read()
            if len(cached) > 300:
                return cached

    time.sleep(1.0)
    with httpx.Client(headers=HEADERS, timeout=30.0, follow_redirects=True) as client:
        resp = client.get(url)
        resp.encoding = resp.charset_encoding or "utf-8"
        html = resp.text

        # 1. 优先从 HTML 中查找 PDF 链接（兼容 <a>, <iframe>, <embed> 或 JS 字符串）
        pdf_matches = re.findall(r"""['"]([^'"]+\.pdf)['"]""", html, flags=re.IGNORECASE)
        if pdf_matches:
            pdf_url = urljoin(url, pdf_matches[0])
            print(f"  -> 发现 PDF 附件，正在下载解析: {pdf_url}")
            pdf_resp = client.get(pdf_url)
            pdf_resp.raise_for_status()
            reader = PdfReader(io.BytesIO(pdf_resp.content))
            text = "\n".join(page.extract_text() or "" for page in reader.pages).strip()
        else:
            # 2. 兜底：若确实是纯 HTML 正文，提取 <p> 标签
            soup = BeautifulSoup(html, "html.parser")
            for tag in soup(["script", "style", "nav", "header", "footer"]):
                tag.decompose()
            paragraphs = [p.get_text(" ", strip=True) for p in soup.find_all("p")]
            text = "\n".join([p for p in paragraphs if len(p) > 8])

    with open(cache_path, "w", encoding="utf-8") as f:
        f.write(text)
    return text


def extract_metrics_with_ollama(title: str, article_text: str) -> list[dict]:
    """调用本地 Ollama (qwen3.5:9b-q4_K_M) + JSON Schema 抽取结构化指标"""
    payload = {
        "model": OLLAMA_MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"报告标题：{title}\n\n正文内容：\n{article_text[:8000]}"},
        ],
        "format": EXTRACTION_SCHEMA,
        "stream": False,
        "think": False,  # 关闭长思考链，加快抽取速度
        "options": {"temperature": 0.0, "num_ctx": 12288},
    }

    # trust_env=False 跳过系统代理，直连本地 Ollama
    with httpx.Client(timeout=180.0, trust_env=False) as client:
        resp = client.post(f"{OLLAMA_URL}/api/chat", json=payload)
        resp.raise_for_status()
        content = resp.json()["message"]["content"]

    parsed = json.loads(content)
    return parsed.get("metrics", [])


def verify_in_source(value: float, article_text: str) -> bool:
    """基础交叉校验：检查抽出的数值是否在原文中出现（允许末尾 0 差异）"""
    if value is None:
        return False
    s_raw = f"{value:g}"
    s_2f = f"{value:.2f}".rstrip("0").rstrip(".")
    return (s_raw in article_text) or (s_2f in article_text)


def init_duckdb(db_path: str):
    con = duckdb.connect(db_path)
    con.execute("""
        CREATE TABLE IF NOT EXISTS fact_pcac_payment_metrics (
            period        VARCHAR NOT NULL,
            period_type   VARCHAR NOT NULL,
            publish_date  DATE,
            category      VARCHAR NOT NULL,
            metric_name   VARCHAR NOT NULL,
            metric_value  DOUBLE  NOT NULL,
            unit          VARCHAR NOT NULL,
            yoy_pct       DOUBLE,
            qoq_pct       DOUBLE,
            verified      BOOLEAN NOT NULL,
            source_url    VARCHAR NOT NULL,
            PRIMARY KEY (period, category, metric_name)
        );
    """)
    return con


def main():
    parser = argparse.ArgumentParser(description="采集中国支付清算协会运行报告并抽取入库 DuckDB")
    parser.add_argument("--limit", type=int, default=8, help="抽取最近 N 期报告（默认 8 个季度）")
    parser.add_argument("--include-annual", action="store_true", help="是否包含年度总报告")
    parser.add_argument("--db", type=str, default=DB_FILE, help="DuckDB 文件路径")
    args = parser.parse_args()

    reports = fetch_report_list(limit=args.limit, include_annual=args.include_annual)
    if not reports:
        print("未抓取到任何报告，请检查网络或目标页面结构。")
        return

    con = init_duckdb(args.db)
    total_inserted = 0

    for idx, rep in enumerate(reports, 1):
        print(f"\n[{idx}/{len(reports)}] 处理 {rep['period']} ({rep['title']}) ...")
        text = fetch_article_text(rep["url"])
        t0 = time.perf_counter()
        metrics = extract_metrics_with_ollama(rep["title"], text)
        elapsed = time.perf_counter() - t0

        verified_cnt = 0
        for m in metrics:
            is_ok = verify_in_source(m["metric_value"], text)
            if is_ok:
                verified_cnt += 1
            con.execute(
                """
                INSERT OR REPLACE INTO fact_pcac_payment_metrics
                VALUES (?, ?, ?::DATE, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    rep["period"],
                    rep["period_type"],
                    rep["publish_date"],
                    m["category"],
                    m["metric_name"],
                    m["metric_value"],
                    m["unit"],
                    m["yoy_pct"],
                    m["qoq_pct"],
                    is_ok,
                    rep["url"],
                ],
            )
            total_inserted += 1

        print(f"  -> 抽取 {len(metrics)} 条指标（原文校验通过 {verified_cnt}/{len(metrics)}），耗时 {elapsed:.1f}s")

    print(f"\n[完成] 共写入/更新 {total_inserted} 条记录至 {args.db}。")
    print("\n示例预览（最近几期移动支付金额趋势）：")
    preview = con.execute("""
        SELECT period, metric_name, metric_value, unit, yoy_pct, verified
        FROM fact_pcac_payment_metrics
        WHERE metric_name LIKE '%移动支付%金额%'
        ORDER BY period DESC
        LIMIT 8
    """).fetchall()
    for row in preview:
        print(" ", row)
    con.close()


if __name__ == "__main__":
    main()