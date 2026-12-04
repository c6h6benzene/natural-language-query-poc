import argparse
import hashlib
import io
import json
import math
import os
import re
import sys
import time
from copy import deepcopy
from decimal import Decimal
from itertools import groupby
from tempfile import NamedTemporaryFile
from urllib.parse import parse_qs, urljoin, urlsplit

import duckdb
import httpx
from bs4 import BeautifulSoup
from pypdf import PdfReader
from pypdf.errors import PdfReadError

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

METRICS_BY_CATEGORY = {
    "银行账户": {
        "银行账户总数": "亿户",
        "个人银行账户数": "亿户",
        "单位银行账户数": "亿户",
    },
    "非现金支付": {
        "非现金支付业务笔数": "亿笔",
        "非现金支付业务金额": "万亿元",
    },
    "银行卡": {
        "银行卡在用发卡总量": "亿张",
        "借记卡在用发卡量": "亿张",
        "信用卡和借贷合一卡在用发卡量": "亿张",
        "人均持有银行卡": "张",
        "银行卡授信总额": "万亿元",
        "信用卡逾期半年未偿信贷总额": "亿元",
        "信用卡逾期半年未偿信贷总额占应偿信贷余额比例": "%",
    },
    "电子支付": {
        "银行电子支付业务笔数": "亿笔",
        "银行电子支付业务金额": "万亿元",
        "移动支付业务笔数": "亿笔",
        "移动支付业务金额": "万亿元",
        "网上支付业务笔数": "亿笔",
        "网上支付业务金额": "万亿元",
        "非银行支付机构处理网络支付业务笔数": "亿笔",
        "非银行支付机构处理网络支付业务金额": "万亿元",
    },
    "支付系统": {
        "支付系统共处理支付业务笔数": "亿笔",
        "支付系统共处理支付业务金额": "万亿元",
        "银联跨行支付系统处理业务金额": "万亿元",
        "网联清算平台处理业务金额": "万亿元",
    },
}
METRIC_CATEGORIES = {
    name: category
    for category, metrics in METRICS_BY_CATEGORY.items()
    for name in metrics
}
STANDARD_UNITS = {name: unit for metrics in METRICS_BY_CATEGORY.values() for name, unit in metrics.items()}
UNIT_SCALES = {
    unit: (base, power)
    for base in ("元", "笔", "张", "户")
    for unit, power in ((base, 0), ("万" + base, 4), ("亿" + base, 8))
}
UNIT_SCALES.update({"万亿元": ("元", 12), "万亿笔": ("笔", 12), "%": ("%", 0)})
METRIC_UNITS = list(UNIT_SCALES)

# PDF 文本层可能在每个数字或汉字之间插入空格。
PDF_CHARACTERS = str.maketrans("０１２３４５６７８９．％−", "0123456789.%-")
PDF_SPACE = r"(?:[^\S\r\n]+|[^\S\r\n]*\r?\n[^\S\r\n]*)"
DIGITS = rf"(?:[0-9](?:{PDF_SPACE}[0-9])+|[0-9]+)"
GROUPED_DIGITS = rf"(?:{PDF_SPACE}?[,，]{PDF_SPACE}?[0-9]{{3}})+"
NUMBER = rf"[+-]?(?:[0-9]{{1,3}}{GROUPED_DIGITS}|{DIGITS})(?:{PDF_SPACE}?\.{PDF_SPACE}?{DIGITS})?"
SOURCE_UNITS = "|".join(
    f"{PDF_SPACE}?".join(re.escape(char) for char in unit)
    for unit in sorted(METRIC_UNITS, key=len, reverse=True)
)
SOURCE_QUANTITY = re.compile(
    rf"(?<![0-9.+-])(?<![0-9][,，])(?P<number>{NUMBER}){PDF_SPACE}?(?P<unit>{SOURCE_UNITS})"
)

# 只在相关指标措辞后的短句内查找原文数值，避免从同一报告的其他段落取值。
REPORT_FOOTNOTE = r"(?:\s*[0-9]{1,2}){0,2}\s*"
SOURCE_METRIC_PHRASES = {
    "银行账户总数": r"共开立银行账户|银行账户总数",
    "个人银行账户数": r"开立个人银行账户|个人银行账户(?:总数|数|总量)",
    "单位银行账户数": r"开立单位银行账户|单位银行账户(?:总数|数|总量)",
    "银行卡在用发卡总量": r"共开立银行卡|银行卡(?:在用发卡总量|在用卡量|发卡总量)",
    "借记卡在用发卡量": r"借记卡(?:在用发卡量)?",
    "信用卡和借贷合一卡在用发卡量": r"信用卡和借贷合一卡(?:在用发卡量)?",
    "人均持有银行卡": r"人均持有银行卡|人均持卡(?:量|数)?",
    "信用卡逾期半年未偿信贷总额占应偿信贷余额比例": r"占(?:信用卡)?应偿信贷余额(?:的|比例为)?",
    "银行电子支付业务": r"银行(?:共)?(?:处理|办理)?电子支付业务",
    "非银行支付机构处理网络支付业务": r"非银行支付机构处理(?:的)?网络支付业务",
    "支付系统共处理支付业务": rf"支付系统{REPORT_FOOTNOTE}(?:共)?处理支付业务",
    "银联跨行支付系统处理业务": rf"银联跨行支付系统{REPORT_FOOTNOTE}(?:共)?处理(?:支付)?业务",
    "网联清算平台处理业务": rf"网联清算平台{REPORT_FOOTNOTE}(?:共)?处理(?:支付)?业务",
}
SOURCE_SENTENCE_END = re.compile(r"[。；！？;!?]")

METRIC_FIELDS = ["category", "metric_name", "metric_value", "unit", "yoy_pct", "qoq_pct"]

EXTRACTION_SCHEMA = {
    "type": "object",
    "properties": {
        "metrics": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "category": {"type": "string", "enum": list(METRICS_BY_CATEGORY)},
                    "metric_name": {"type": "string", "enum": list(METRIC_CATEGORIES)},
                    "metric_value": {"type": "number"},
                    "unit": {"type": "string", "enum": METRIC_UNITS},
                    "yoy_pct": {"type": ["number", "null"]},
                    "qoq_pct": {"type": ["number", "null"]},
                },
                "required": METRIC_FIELDS,
            }
        }
    },
    "required": ["metrics"]
}

METRIC_LIST = "\n".join(
    f"{index}. {category}：\n"
    + "\n".join(f"   - {name}（{unit}）" for name, unit in metrics.items())
    for index, (category, metrics) in enumerate(METRICS_BY_CATEGORY.items(), 1)
)

SYSTEM_PROMPT = f"""你是一名金融数据抽取专家。请从央行/中国支付清算协会发布的《支付体系运行总体情况》公告正文中，精确提取以下核心宏观指标（原文未提及的指标请直接跳过，不要编造）：

{METRIC_LIST}

要求：
- metric_name 使用上方列出的完整指标名，每个指标仅输出一次，category 与列表中的类别一致。
- metric_value 和 unit 使用原文中的数值与单位，不做换算。指标列表中的单位是入库单位示例。
- 区分期末总量与本期新增量，区分业务笔数与金额。找不到对应指标时省略。
- yoy_pct 为同比增长率（下降请用负数，如同比下降 2.5% 记为 -2.5；原文未提填 null）。
- qoq_pct 为环比增长率（下降请用负数；原文未提填 null）。
- 严格按照给定的 JSON Schema 输出。
"""


def parse_period_from_title(title: str):
    """从标题解析报告期与类型，如 '2026年第三季度支付体系运行总体情况' -> ('2026Q3', 'QUARTER')"""
    title = re.sub(r"\s+", "", title)
    q_map = {"第一季度": "Q1", "第二季度": "Q2", "第三季度": "Q3", "第四季度": "Q4"}
    m_q = re.search(r"(20\d{2})年(第[一二三四]季度)", title)
    if m_q:
        return f"{m_q.group(1)}{q_map[m_q.group(2)]}", "QUARTER"
    m_y = re.search(r"(20\d{2})年(?:度)?支付体系运行总体情况", title)
    if m_y:
        return f"{m_y.group(1)}FY", "YEAR"
    return None, None


def read_report_index(path: str) -> tuple[dict, bool]:
    try:
        with open(path, encoding="utf-8") as cache:
            index = json.load(cache)
    except (FileNotFoundError, json.JSONDecodeError, UnicodeError):
        return {}, False

    if not isinstance(index, dict) or index.get("archive_url") != LIST_URL:
        return {}, False

    reports = index.get("reports")
    required_fields = {"period", "period_type", "title", "publish_date", "url"}
    if not isinstance(reports, list) or not all(
        isinstance(report, dict) and required_fields <= report.keys() and isinstance(report["period"], str)
        for report in reports
    ):
        return {}, False
    return {report["period"]: report for report in reports}, index.get("complete") is True


def fetch_report_page(client: httpx.Client, url: str) -> tuple[list[dict], str | None]:
    resp = client.get(url)
    resp.raise_for_status()
    resp.encoding = resp.charset_encoding or "utf-8"
    soup = BeautifulSoup(resp.text, "html.parser")
    reports = []
    for link in soup.find_all("a", href=True):
        title = link.get_text(strip=True)
        period, period_type = parse_period_from_title(title)
        if not period:
            continue
        parent_text = link.parent.get_text(" ", strip=True) if link.parent else ""
        date_match = re.search(r"20\d{2}-\d{2}-\d{2}", parent_text)
        reports.append({
            "title": title,
            "period": period,
            "period_type": period_type,
            "publish_date": date_match.group(0) if date_match else None,
            "url": urljoin(str(resp.url), link["href"]),
        })

    next_link = soup.find("a", title="下一页") or soup.find("a", string=re.compile(r"^\s*下一页\s*$"))
    # 协会网站把分页地址放在 tagname 中，末页保留 [NEXTPAGE] 占位符。
    next_path = (next_link.get("tagname") or next_link.get("href") or "").strip() if next_link else ""
    if not next_path or next_path.lower().startswith(("[", "#", "javascript:")):
        return reports, None
    return reports, urljoin(str(resp.url), next_path)


def select_reports(index: dict, limit: int, include_annual: bool) -> list[dict]:
    matching = [report for report in index.values() if include_annual or report["period_type"] == "QUARTER"]
    return matching[:limit] if limit > 0 else matching


def fetch_report_list(limit: int, include_annual: bool = False, *, refresh_archive: bool = False) -> list[dict]:
    """更新首页，按需扩展本地报告索引。limit=0 选取所有匹配项。"""
    print(f"[1/4] 正在获取报告列表（{'全量' if limit == 0 else f'最多 {limit} 期'}）...")
    index_path = os.path.join(CACHE_DIR, "report_index.json")
    cached, cached_complete = read_report_index(index_path) if not refresh_archive else ({}, False)
    cached_selection = select_reports(cached, limit, include_annual)
    cache_covers_selection = cached_complete or (limit > 0 and len(cached_selection) >= limit)

    discovered = {}
    complete = False
    visited_pages = set()
    current_url = LIST_URL

    try:
        with httpx.Client(headers=HEADERS, timeout=30.0, follow_redirects=True) as client:
            while current_url and current_url not in visited_pages:
                visited_pages.add(current_url)
                print(f"  -> 扫描第 {len(visited_pages)} 页: {current_url}")
                page_reports, next_url = fetch_report_page(client, current_url)
                for report in page_reports:
                    discovered.setdefault(report["period"], report)

                if not next_url:
                    complete = True
                    break

                # 若首页全是新报告，继续翻页直到和缓存重叠，避免漏掉中间的报告。
                if not refresh_archive and (not cached or discovered.keys() & cached.keys()):
                    combined = discovered.copy()
                    for period, report in cached.items():
                        combined.setdefault(period, report)
                    if cached_complete or (limit > 0 and len(select_reports(combined, limit, include_annual)) >= limit):
                        if len(combined) > len(discovered):
                            print("  -> 使用本地报告索引中的较早报告。")
                        discovered = combined
                        complete = cached_complete
                        break

                current_url = next_url
                if current_url not in visited_pages:
                    time.sleep(1.0)
    except httpx.HTTPError:
        if not cached or not cache_covers_selection:
            raise
        print("  -> 无法更新在线报告列表，使用本地索引。", file=sys.stderr)
        return cached_selection

    if not discovered:
        if cached and cache_covers_selection:
            print("  -> 在线列表未找到报告，使用本地索引。", file=sys.stderr)
            return cached_selection
        return []

    os.makedirs(CACHE_DIR, exist_ok=True)
    index = {"archive_url": LIST_URL, "complete": complete, "reports": list(discovered.values())}
    write_cache_file(index_path, json.dumps(index, ensure_ascii=False, indent=2).encode("utf-8"))
    reports = select_reports(discovered, limit, include_annual)
    print(f"共匹配到 {len(reports)} 篇报告: {[report['period'] for report in reports]}")
    return reports


def resolve_pdf_viewer(url: str) -> str:
    parts = urlsplit(url)
    if parts.path.endswith("/pdfjs/web/viewer.html"):
        files = parse_qs(parts.query).get("file")
        if files:
            return urljoin(url, files[0])
    return url


def read_pdf_text(content: bytes) -> str:
    reader = PdfReader(io.BytesIO(content))
    return "\n".join(page.extract_text() or "" for page in reader.pages).strip()


def cached_report_path(url: str, suffix: str = ".txt") -> str:
    cache_key = hashlib.md5(url.encode("utf-8")).hexdigest()
    return os.path.join(CACHE_DIR, f"{cache_key}{suffix}")


def write_cache_file(path: str, content: bytes):
    temporary = NamedTemporaryFile(dir=os.path.dirname(path), delete=False)
    try:
        with temporary:
            temporary.write(content)
        os.replace(temporary.name, path)
    finally:
        if os.path.exists(temporary.name):
            os.unlink(temporary.name)


def read_report_cache(text_path: str, pdf_path: str, *, prefer_pdf: bool = False) -> str | None:
    try:
        pdf_modified = os.stat(pdf_path).st_mtime_ns
    except FileNotFoundError:
        pdf_modified = 0

    cached_text = ""
    try:
        with open(text_path, encoding="utf-8") as cached_file:
            # 重新下载时先保存 PDF。若正文较旧，按更新后的 PDF 重新解析。
            if prefer_pdf or os.fstat(cached_file.fileno()).st_mtime_ns >= pdf_modified:
                cached_text = cached_file.read()
    except FileNotFoundError:
        pass

    if not prefer_pdf and len(cached_text) > 300:
        return cached_text

    try:
        with open(pdf_path, "rb") as cached_pdf:
            text = read_pdf_text(cached_pdf.read())
    except (FileNotFoundError, PdfReadError):
        text = ""

    if text:
        write_cache_file(text_path, text.encode("utf-8"))
        print(f"  -> 使用本地 PDF 缓存：{pdf_path}")
        return text
    if prefer_pdf and cached_text.strip():
        print(f"  -> 使用本地正文缓存：{text_path}")
        return cached_text
    return None


def print_download_progress(kind: str, received: int, total: int, *, finished: bool = False):
    progress = f"{received:,} B"
    if total:
        percent = min(100, 100 * received / total)
        progress = f"{received:,} / {total:,} B ({percent:.1f}%)"
    status = "完成" if finished else "进度"
    print(f"  -> 下载{kind}{status}：{progress}", flush=True)


def download_report_body(client: httpx.Client, url: str, *, kind: str = "报告") -> tuple[httpx.Response, bytes]:
    with client.stream("GET", url) as response:
        response.raise_for_status()
        if "application/pdf" in response.headers.get("content-type", "") or response.url.path.lower().endswith(".pdf"):
            kind = "PDF"
        length = response.headers.get("content-length", "").strip()
        total = int(length) if length.isascii() and length.isdecimal() else 0

        content = io.BytesIO()
        print_download_progress(kind, 0, total)
        last_update = time.monotonic()
        for chunk in response.iter_bytes():
            content.write(chunk)
            now = time.monotonic()
            if now - last_update >= 0.5:
                received = response.num_bytes_downloaded or content.tell()
                print_download_progress(kind, received, total)
                last_update = now

        received = response.num_bytes_downloaded or content.tell()
        print_download_progress(kind, received, total, finished=True)
        return response, content.getvalue()


def fetch_article_text(url: str, refresh: bool = False) -> str:
    """抓取单篇公告，优先使用本地正文或 PDF。"""
    os.makedirs(CACHE_DIR, exist_ok=True)
    text_path = cached_report_path(url)
    pdf_path = cached_report_path(url, ".pdf")

    if not refresh:
        cached = read_report_cache(text_path, pdf_path)
        if cached:
            return cached

    pdf_content = None
    time.sleep(1.0)
    with httpx.Client(headers=HEADERS, timeout=30.0, follow_redirects=True) as client:
        resp, content = download_report_body(client, resolve_pdf_viewer(url))
        if content.startswith(b"%PDF-") or "application/pdf" in resp.headers.get("content-type", ""):
            pdf_content = content
        else:
            html = content.decode(resp.charset_encoding or "utf-8", errors="replace")
            pdf_matches = re.findall(r"""['"]([^'"]+\.pdf)['"]""", html, flags=re.IGNORECASE)
            if pdf_matches:
                pdf_url = resolve_pdf_viewer(urljoin(str(resp.url), pdf_matches[0]))
                print(f"  -> 发现 PDF 附件，正在下载解析: {pdf_url}")
                _, pdf_content = download_report_body(client, pdf_url, kind="PDF")
            else:
                soup = BeautifulSoup(html, "html.parser")
                for tag in soup(["script", "style", "nav", "header", "footer"]):
                    tag.decompose()
                paragraphs = [p.get_text(" ", strip=True) for p in soup.find_all("p")]
                text = "\n".join(p for p in paragraphs if len(p) > 8)

    if pdf_content is not None:
        text = read_pdf_text(pdf_content)
        write_cache_file(pdf_path, pdf_content)
    if not text:
        raise ValueError("未能从公告中提取正文")
    write_cache_file(text_path, text.encode("utf-8"))
    return text


def extract_metrics_with_ollama(
    title: str, article_text: str, *, metric_names: set[str] | None = None,
) -> list[dict]:
    """调用本地 Ollama 使用 JSON Schema 抽取结构化指标。"""
    schema = EXTRACTION_SCHEMA
    prompt = SYSTEM_PROMPT
    if metric_names is not None:
        schema = deepcopy(EXTRACTION_SCHEMA)
        fields = schema["properties"]["metrics"]["items"]["properties"]
        fields["metric_name"]["enum"] = sorted(metric_names)
        prompt += (
            "\n本次只复核以下指标：" + "、".join(sorted(metric_names))
            + "。正文中找不到相应数值时请省略；都找不到时返回空指标列表。"
        )
    payload = {
        "model": OLLAMA_MODEL,
        "messages": [
            {"role": "system", "content": prompt},
            {"role": "user", "content": f"报告标题：{title}\n\n正文内容：\n{normalize_report_text(article_text)[:8000]}"},
        ],
        "format": schema,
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
    metrics = parsed.get("metrics") if isinstance(parsed, dict) else None
    if not isinstance(metrics, list) or (not metrics and metric_names is None):
        raise ValueError("模型未返回任何有效指标")

    seen = set()
    for metric in metrics:
        if not isinstance(metric, dict) or any(field not in metric for field in METRIC_FIELDS):
            raise ValueError("模型返回的指标缺少必填字段")

        name = metric["metric_name"]
        category = METRIC_CATEGORIES.get(name) if isinstance(name, str) else None
        if category is None or category != metric["category"]:
            raise ValueError(f"指标名称或类别不符合标准：{name!r}（{metric['category']!r}）")
        if metric_names is not None and name not in metric_names:
            raise ValueError(f"模型返回了本次复核范围外的指标：{name}")
        if name in seen:
            raise ValueError(f"模型重复返回指标：{name}")
        seen.add(name)

        if metric["unit"] not in METRIC_UNITS:
            raise ValueError(f"{name}的单位不符合要求：{metric['unit']!r}")
        for field in ("metric_value", "yoy_pct", "qoq_pct"):
            value = metric[field]
            if field != "metric_value" and value is None:
                continue
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError(f"{name}的 {field} 须为有限数值")

    return metrics


def source_number_and_unit(match):
    number = re.sub(r"[,，\s]", "", match["number"])
    return number, "".join(match["unit"].split())


def normalize_report_text(article_text: str) -> str:
    text = article_text.translate(PDF_CHARACTERS)
    text = SOURCE_QUANTITY.sub(lambda match: "".join(source_number_and_unit(match)), text)
    return re.sub(rf"(?<=[\u3400-\u9fff]){PDF_SPACE}(?=[\u3400-\u9fff])", "", text)


def source_metric_candidates(metric_name: str, report_text: str) -> list[tuple[str, str, str]]:
    label = re.sub(r"(?:笔数|金额)$", "", metric_name)
    phrase = SOURCE_METRIC_PHRASES.get(label, re.escape(label))
    base = UNIT_SCALES[STANDARD_UNITS[metric_name]][0]
    candidates = []
    seen = set()
    for match in re.finditer(phrase, report_text):
        tail = report_text[match.end():match.end() + 120]
        clause = SOURCE_SENTENCE_END.split(tail, maxsplit=1)[0]
        for quantity in SOURCE_QUANTITY.finditer(clause):
            number, unit = source_number_and_unit(quantity)
            unit_base, power = UNIT_SCALES[unit]
            if unit_base != base:
                continue

            value = Decimal(number).scaleb(power)
            if value not in seen:
                excerpt = report_text[match.start():match.end() + quantity.end()]
                candidates.append((number, unit, " ".join(excerpt.split())))
                seen.add(value)
            break

        if len(candidates) == 2:
            break
    return candidates


def source_quantities(article_text: str) -> set:
    quantities = set()
    for match in SOURCE_QUANTITY.finditer(article_text.translate(PDF_CHARACTERS)):
        number, unit = source_number_and_unit(match)
        base, power = UNIT_SCALES[unit]
        quantities.add((base, Decimal(number).scaleb(power)))
    return quantities


def verify_in_source(value: float, unit: str, standard_unit: str, quantities: set) -> bool:
    if value is None or not math.isfinite(value) or unit not in UNIT_SCALES:
        return False
    base, power = UNIT_SCALES[unit]
    return base == UNIT_SCALES[standard_unit][0] and (base, Decimal(str(value)).scaleb(power)) in quantities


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
    con.execute("""
        CREATE TABLE IF NOT EXISTS pcac_completed_reports (
            period VARCHAR PRIMARY KEY
        )
    """)
    return con


def completed_report_periods(con):
    completed = {period for (period,) in con.execute("SELECT period FROM pcac_completed_reports").fetchall()}

    # 旧版数据库没有完成记录。只有已包含全部标准指标的报告期才能视为完整。
    legacy_metrics = {}
    for period, category, name in con.execute("""
        SELECT period, category, metric_name
        FROM fact_pcac_payment_metrics
        WHERE period NOT IN (SELECT period FROM pcac_completed_reports)
    """).fetchall():
        if METRIC_CATEGORIES.get(name) == category:
            legacy_metrics.setdefault(period, set()).add(name)
    completed.update(period for period, names in legacy_metrics.items() if len(names) == len(METRIC_CATEGORIES))
    return completed


def save_report(con, report, metrics, article_text, *, failed_only=False):
    quantities = source_quantities(article_text)
    rows = []
    unverified = []
    for metric in metrics:
        name = metric["metric_name"]
        unit = metric["unit"]
        value = metric["metric_value"]
        standard_unit = STANDARD_UNITS[name]
        verified = verify_in_source(value, unit, standard_unit, quantities)
        if not verified:
            unverified.append(metric)
            if failed_only:
                continue
        if unit in UNIT_SCALES:
            base, power = UNIT_SCALES[unit]
            standard_base, standard_power = UNIT_SCALES[standard_unit]
            if base == standard_base:
                value = float(Decimal(str(value)).scaleb(power - standard_power))
                unit = standard_unit
        rows.append((
            report["period"], report["period_type"], report["publish_date"],
            metric["category"], name, value, unit,
            metric["yoy_pct"], metric["qoq_pct"], verified, report["url"],
        ))
    if not rows:
        return unverified

    con.begin()
    try:
        if failed_only:
            con.executemany("""
                UPDATE fact_pcac_payment_metrics AS current_metric
                SET publish_date = retry.publish_date, metric_value = retry.metric_value,
                    unit = retry.unit, yoy_pct = retry.yoy_pct, qoq_pct = retry.qoq_pct,
                    verified = retry.verified, source_url = retry.source_url
                FROM (VALUES (?, ?, ?::DATE, ?, ?, ?, ?, ?, ?, ?, ?)) AS retry (
                    period, period_type, publish_date, category, metric_name, metric_value,
                    unit, yoy_pct, qoq_pct, verified, source_url
                )
                WHERE current_metric.period = retry.period
                  AND current_metric.category = retry.category
                  AND current_metric.metric_name = retry.metric_name
                  AND NOT current_metric.verified
            """, rows)
        else:
            con.executemany("""
                INSERT OR REPLACE INTO fact_pcac_payment_metrics
                VALUES (?, ?, ?::DATE, ?, ?, ?, ?, ?, ?, ?, ?)
            """, rows)
            con.execute("INSERT OR IGNORE INTO pcac_completed_reports VALUES (?)", [report["period"]])
        con.commit()
    except BaseException:
        con.rollback()
        raise
    return unverified


def reverify_cached_reports(db_path: str):
    if not os.path.isfile(db_path):
        raise FileNotFoundError(db_path)

    passed = flagged = missing = 0
    with duckdb.connect(db_path) as con:
        con.begin()
        rows = con.execute("""
            SELECT source_url, period, category, metric_name, metric_value, unit, verified
            FROM fact_pcac_payment_metrics
            ORDER BY source_url
        """).fetchall()
        updates = []
        for url, group in groupby(rows, key=lambda row: row[0]):
            try:
                with open(cached_report_path(url), encoding="utf-8") as cache:
                    text = cache.read()
            except FileNotFoundError:
                text = ""
            if not text.strip():
                missing += sum(1 for _ in group)
                continue

            quantities = source_quantities(text)
            for _, period, category, name, value, unit, old_flag in group:
                verified = verify_in_source(value, unit, STANDARD_UNITS.get(name, unit), quantities)
                if verified != old_flag:
                    updates.append((verified, period, category, name))
                    passed += verified
                    flagged += not verified
        if updates:
            con.executemany("""
                UPDATE fact_pcac_payment_metrics SET verified = ?
                WHERE period = ? AND category = ? AND metric_name = ?
            """, updates)
        con.commit()
    return passed, flagged, missing


def local_report_list(db_path: str, limit: int, include_annual: bool, *, failed_only: bool = False) -> list[dict]:
    with duckdb.connect(db_path, read_only=True) as con:
        rows = con.execute("""
            SELECT period, period_type, MAX(publish_date), source_url
            FROM fact_pcac_payment_metrics
            WHERE (? OR period_type = 'QUARTER')
              AND (NOT ? OR period IN (SELECT period FROM fact_pcac_payment_metrics WHERE NOT verified))
            GROUP BY period, period_type, source_url
            ORDER BY period DESC, MAX(publish_date) DESC NULLS LAST, COUNT(*) DESC, source_url
        """, [include_annual, failed_only]).fetchall()

    reports = []
    seen_periods = set()
    for period, period_type, publish_date, url in rows:
        if period in seen_periods:
            continue
        reports.append({
            "period": period,
            "period_type": period_type,
            "publish_date": publish_date,
            "url": url,
            "title": f"{period} 支付体系运行总体情况",
        })
        seen_periods.add(period)
        if limit > 0 and len(reports) == limit:
            break
    return reports


def main():
    parser = argparse.ArgumentParser(description="采集中国支付清算协会运行报告并抽取入库 DuckDB")
    parser.add_argument("--start-at", type=int, default=1, help="从筛选后的第 N 期报告开始（默认 1）")
    parser.add_argument("--limit", type=int, default=8, help="从起始位置选取 N 期报告，0 表示选取剩余全部（默认 8 期）")
    parser.add_argument("--include-annual", action="store_true", help="将年度报告纳入选择范围")
    parser.add_argument("--refresh-archive", action="store_true", help="重新扫描所有在线存档页，重建本地报告索引")
    parser.add_argument("--db", type=str, default=DB_FILE, help="DuckDB 文件路径")
    parser.add_argument("--failed-only", action="store_true", help="与 --refresh 一起使用，只重抽需复核的指标")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--reextract", action="store_true", help="重新抽取选中的报告，包括已完成的报告期，优先使用本地缓存")
    mode.add_argument("--refresh", action="store_true", help="重抽本地已入库报告，优先重新解析缓存 PDF")
    mode.add_argument("--redownload", action="store_true", help="重新下载并抽取选中的报告，包括已完成的报告期")
    mode.add_argument("--reverify", action="store_true", help="使用本地缓存重新校验已有指标，仅更新校验状态")
    args = parser.parse_args()

    if args.refresh_archive and (args.refresh or args.reverify):
        parser.error("--refresh-archive 仅用于读取在线档案的模式")
    if args.failed_only and not args.refresh:
        parser.error("--failed-only 需要与 --refresh 一起使用")
    if args.start_at < 1:
        parser.error("--start-at 必须大于或等于 1")
    if args.reverify and args.start_at != 1:
        parser.error("--reverify 不支持 --start-at")

    if (args.refresh or args.reverify) and not os.path.isfile(args.db):
        parser.error(f"找不到数据库 {args.db}")

    if args.reverify:
        passed, flagged, missing = reverify_cached_reports(args.db)
        print(f"[校验完成] 新通过 {passed} 条，转为需复核 {flagged} 条，缺少缓存跳过 {missing} 条。")
        return 0

    start_index = args.start_at - 1
    scan_limit = start_index + args.limit if args.limit > 0 else 0
    if args.refresh:
        reports = local_report_list(args.db, scan_limit, args.include_annual, failed_only=args.failed_only)
        if not reports:
            if args.failed_only:
                print("没有符合条件的需复核指标。")
                return 0
            print("数据库中没有符合条件的本地报告。", file=sys.stderr)
            return 1
    else:
        reports = fetch_report_list(
            limit=scan_limit, include_annual=args.include_annual, refresh_archive=args.refresh_archive,
        )
        if not reports:
            print("未抓取到任何报告，请检查网络或目标页面结构。", file=sys.stderr)
            return 1

    report_count = len(reports)
    if start_index >= report_count:
        print(f"共匹配到 {report_count} 期报告，无法从第 {args.start_at} 期开始。", file=sys.stderr)
        return 1

    total_inserted = skipped = failed = 0
    with init_duckdb(args.db) as con:
        completed = set() if args.refresh or args.reextract or args.redownload else completed_report_periods(con)
        for idx, report in enumerate(reports[start_index:], args.start_at):
            period = report["period"]
            label = f"[{idx}/{report_count}] {period} ({report['title']})"
            if period in completed:
                print(f"\n{label} 已完成，跳过。")
                skipped += 1
                continue

            metric_names = None
            if args.failed_only:
                targets = con.execute("""
                    SELECT category, metric_name FROM fact_pcac_payment_metrics
                    WHERE period = ? AND NOT verified
                """, [period]).fetchall()
                metric_names = {name for category, name in targets if METRIC_CATEGORIES.get(name) == category}
                if not metric_names:
                    print(f"\n{label} 没有可重新抽取的标准指标，跳过。")
                    skipped += 1
                    continue

            print(f"\n{label} 正在处理 ...")
            try:
                if args.refresh:
                    url = report["url"]
                    text = read_report_cache(cached_report_path(url), cached_report_path(url, ".pdf"), prefer_pdf=True)
                    if not text:
                        print(f"  -> {period} 缺少可用的本地缓存，跳过。", file=sys.stderr)
                        skipped += 1
                        continue
                else:
                    text = fetch_article_text(report["url"], refresh=args.redownload)
                started = time.perf_counter()
                if metric_names is None:
                    metrics = extract_metrics_with_ollama(report["title"], text)
                else:
                    metrics = extract_metrics_with_ollama(report["title"], text, metric_names=metric_names)
                unverified = save_report(con, report, metrics, text, failed_only=args.failed_only)
            except (
                OSError, httpx.HTTPError, PdfReadError, ValueError,
                KeyError, TypeError, OverflowError, duckdb.Error,
            ) as exc:
                print(f"  -> {period} 处理失败：{exc}", file=sys.stderr)
                failed += 1
                continue

            elapsed = time.perf_counter() - started
            verified_count = len(metrics) - len(unverified)
            total_inserted += verified_count if args.failed_only else len(metrics)
            if args.failed_only:
                omitted = len(metric_names) - len(metrics)
                if omitted:
                    print(f"  -> {omitted} 条待复核指标未找到新值，保留原记录。", flush=True)
            print(
                f"  -> 抽取 {len(metrics)} 条指标（原文校验通过 {verified_count}/{len(metrics)}），耗时 {elapsed:.1f}s",
                flush=True,
            )
            if unverified:
                lines = [f"  -> {period} 未通过原文校验的指标（{len(unverified)} 条）："]
                report_text = normalize_report_text(text)
                for metric in unverified:
                    name = metric["metric_name"]
                    lines.append(f"     - {name}：{metric['metric_value']} {metric['unit']}")
                    candidates = source_metric_candidates(name, report_text)
                    for number, unit, excerpt in candidates:
                        lines.append(f"       原文候选（{number} {unit}）：{excerpt}")
                    if not candidates:
                        lines.append("       原文候选：未定位到相关数值")
                lines.append(f"     原文链接：{report['url']}")
                print("\n".join(lines), flush=True)

        print(
            f"\n[完成] 写入/更新 {total_inserted} 条指标，"
            f"跳过 {skipped} 期，失败 {failed} 期。数据库：{args.db}"
        )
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

    return int(failed > 0)


if __name__ == "__main__":
    raise SystemExit(main())
