import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

import duckdb
import httpx

import pcac_etl_duckdb as etl


def metric(name="移动支付业务金额", value=123.45):
    category = etl.METRIC_CATEGORIES[name]
    return {
        "category": category,
        "metric_name": name,
        "metric_value": value,
        "unit": etl.METRICS_BY_CATEGORY[category][name],
        "yoy_pct": None,
        "qoq_pct": None,
    }


def report(period):
    return {
        "period": period,
        "period_type": "QUARTER",
        "title": period,
        "publish_date": None,
        "url": f"https://example.test/{period}",
    }


class ArchiveTests(unittest.TestCase):
    def test_pdf_progress_reports_bytes_before_download_finishes(self):
        output = io.StringIO()

        class PdfStream(httpx.SyncByteStream):
            def __iter__(self):
                yield b"%PDF-"
                if "5 / 10 B (50.0%)" not in output.getvalue():
                    raise AssertionError("Expected progress before the next chunk")
                yield b"1.7OK"

        def respond(request):
            return httpx.Response(200, headers={"Content-Length": "10"}, stream=PdfStream())

        with (
            httpx.Client(transport=httpx.MockTransport(respond)) as client,
            patch.object(etl, "time", wraps=etl.time) as clock,
            redirect_stdout(output),
        ):
            clock.monotonic.side_effect = [0, 1, 2]
            _, content = etl.download_report_body(client, "https://example.test/report.pdf")

        self.assertEqual(content, b"%PDF-1.7OK")
        self.assertIn("下载PDF完成：10 / 10 B (100.0%)", output.getvalue())

    def test_download_progress_without_content_length(self):
        output = io.StringIO()
        def respond(request):
            return httpx.Response(
                200, headers={"Transfer-Encoding": "chunked"}, stream=httpx.ByteStream(b"%PDF-1.7"),
            )

        with (
            httpx.Client(transport=httpx.MockTransport(respond)) as client,
            redirect_stdout(output),
        ):
            _, content = etl.download_report_body(client, "https://example.test/report.pdf")

        self.assertEqual(content, b"%PDF-1.7")
        self.assertIn("下载PDF完成：8 B", output.getvalue())
        self.assertNotIn("%", output.getvalue())

    def test_follows_archive_pagination_and_stops_at_last_page(self):
        pages = {
            "/archive/index.html": """
                <a href="new.html">2026年第三季度支付体系运行总体情况</a>
                <a title="下一页" tagname="/archive/page-2.html">下一页</a>
            """,
            "/archive/page-2.html": """
                <a href="annual.html">2025年支付体系运行总体情况</a>
                <a href="page-3.html">下一页</a>
            """,
            "/archive/page-3.html": """
                <a href="older.html">2012 年第一季度支付体系运行总体情况</a>
                <a title="下一页" tagname="[NEXTPAGE]">下一页</a>
            """,
        }
        requested = []

        def respond(request):
            requested.append(request.url.path)
            return httpx.Response(200, text=pages[request.url.path])

        client = httpx.Client(transport=httpx.MockTransport(respond))
        with (
            tempfile.TemporaryDirectory() as cache,
            patch.object(etl, "CACHE_DIR", cache),
            patch.object(etl.httpx, "Client", return_value=client),
            patch.object(etl, "LIST_URL", "https://example.test/archive/index.html"),
            patch.object(etl.time, "sleep"),
            redirect_stdout(io.StringIO()),
        ):
            reports = etl.fetch_report_list(limit=0, include_annual=True)
        self.assertEqual(requested, list(pages))
        self.assertEqual([report["period"] for report in reports], ["2026Q3", "2025FY", "2012Q1"])
        self.assertEqual(reports[-1]["url"], "https://example.test/archive/older.html")

    def test_archive_extends_partial_index_and_reuses_cached_history(self):
        first = "/archive/index.html"
        second = "/archive/page-2.html"
        next_link = f'<a title="下一页" tagname="{second}">下一页</a>'
        quarter = '<a href="q2.html">2026年第二季度支付体系运行总体情况</a>'
        annual = '<a href="annual.html">2025年支付体系运行总体情况</a>'
        older = '<a href="older.html">2025年第二季度支付体系运行总体情况</a>'
        pages = {first: quarter + annual + next_link, second: older}
        requested = []
        client_factory = httpx.Client

        def respond(request):
            requested.append(request.url.path)
            return httpx.Response(200, text=pages[request.url.path])

        transport = httpx.MockTransport(respond)
        with (
            tempfile.TemporaryDirectory() as cache,
            patch.object(etl, "CACHE_DIR", cache),
            patch.object(etl, "LIST_URL", f"https://example.test{first}"),
            patch.object(etl.httpx, "Client", side_effect=lambda **kwargs: client_factory(transport=transport, **kwargs)),
            patch.object(etl.time, "sleep"),
            redirect_stdout(io.StringIO()),
        ):
            initial = etl.fetch_report_list(limit=1)
            self.assertEqual([report["period"] for report in initial], ["2026Q2"])
            self.assertEqual(requested, [first])

            requested.clear()
            complete = etl.fetch_report_list(limit=0, include_annual=True)
            self.assertEqual([report["period"] for report in complete], ["2026Q2", "2025FY", "2025Q2"])
            self.assertEqual(requested, [first, second])

            requested.clear()
            pages[first] = (
                '<a href="q3.html">2026年第三季度支付体系运行总体情况</a>'
                + quarter.replace("q2.html", "updated-q2.html") + next_link
            )
            warm = etl.fetch_report_list(limit=0, include_annual=True)
            self.assertEqual([report["period"] for report in warm], ["2026Q3", "2026Q2", "2025FY", "2025Q2"])
            self.assertTrue(warm[1]["url"].endswith("updated-q2.html"))
            self.assertEqual(requested, [first])

            requested.clear()
            pages[second] = annual
            etl.fetch_report_list(limit=1, refresh_archive=True)
            self.assertEqual(requested, [first, second])
            refreshed = etl.fetch_report_list(limit=0, include_annual=True)
            self.assertEqual([report["period"] for report in refreshed], ["2026Q3", "2026Q2", "2025FY"])

    def test_archive_continues_until_new_pages_meet_cached_reports(self):
        requested = []
        client_factory = httpx.Client

        def respond(request):
            requested.append(request.url.path)
            title, next_url = {
                "/archive/index.html": ("2026年第三季度", "/archive/page-2.html"),
                "/archive/page-2.html": ("2026年第二季度", "/archive/page-3.html"),
                "/archive/page-3.html": ("2026年第一季度", "/archive/page-4.html"),
            }[request.url.path]
            return httpx.Response(200, text=f"""
                <a href="report.html">{title}支付体系运行总体情况</a>
                <a title="下一页" tagname="{next_url}">下一页</a>
            """)

        transport = httpx.MockTransport(respond)
        with (
            tempfile.TemporaryDirectory() as cache,
            patch.object(etl, "CACHE_DIR", cache),
            patch.object(etl, "LIST_URL", "https://example.test/archive/index.html"),
            patch.object(etl.httpx, "Client", side_effect=lambda **kwargs: client_factory(transport=transport, **kwargs)),
            patch.object(etl.time, "sleep"),
            redirect_stdout(io.StringIO()),
        ):
            index = {"archive_url": etl.LIST_URL, "complete": True, "reports": [report("2026Q1"), report("2025Q4")]}
            Path(cache, "report_index.json").write_text(json.dumps(index), encoding="utf-8")
            reports = etl.fetch_report_list(limit=0)

        self.assertEqual(requested, ["/archive/index.html", "/archive/page-2.html", "/archive/page-3.html"])
        self.assertEqual([report["period"] for report in reports], ["2026Q3", "2026Q2", "2026Q1", "2025Q4"])

    def test_downloads_pdf_from_viewer_and_reuses_it_without_cached_text(self):
        pdf_path = "/reports/第一季度报告.pdf"
        viewer_url = "https://example.test/uiFramework/js/pdfjs/web/viewer.html?" + urlencode({"file": pdf_path})
        requested = []
        content = b"%PDF-1.7\nExample"
        text = "报告正文" * 100

        def respond(request):
            requested.append(request.url.path)
            return httpx.Response(200, content=content)

        client = httpx.Client(transport=httpx.MockTransport(respond))
        with (
            tempfile.TemporaryDirectory() as cache,
            patch.object(etl, "CACHE_DIR", cache),
            patch.object(etl.httpx, "Client", return_value=client) as http_client,
            patch.object(etl.time, "sleep"),
            patch.object(etl, "read_pdf_text", return_value=text) as read_pdf,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(etl.fetch_article_text(viewer_url), text)
            self.assertEqual(Path(etl.cached_report_path(viewer_url, ".pdf")).read_bytes(), content)
            self.assertEqual(etl.fetch_article_text(viewer_url), text)
            read_pdf.assert_called_once_with(content)

            text_path = Path(etl.cached_report_path(viewer_url))
            text_path.unlink()
            self.assertEqual(etl.fetch_article_text(viewer_url), text)
            self.assertEqual(text_path.read_text(encoding="utf-8"), text)
            http_client.assert_called_once()
        self.assertEqual(requested, [pdf_path])
        self.assertEqual(read_pdf.call_count, 2)
        read_pdf.assert_called_with(content)

    def test_refresh_replaces_pdf_and_text_from_attachment(self):
        url = "https://example.test/reports/article.html"
        requests = []
        old_pdf = b"%PDF-1.7 Old"
        new_pdf = b"%PDF-1.7 New"
        old_text = "旧报告正文" * 100
        new_text = "新报告正文" * 100

        def respond(request):
            requests.append(request.url.path)
            if request.url.path.endswith("article.html"):
                return httpx.Response(200, text='<a href="report.pdf">PDF</a>')
            return httpx.Response(200, content=new_pdf if len(requests) == 4 else old_pdf)

        transport = httpx.MockTransport(respond)
        clients = [httpx.Client(transport=transport), httpx.Client(transport=transport)]
        with (
            tempfile.TemporaryDirectory() as cache,
            patch.object(etl, "CACHE_DIR", cache),
            patch.object(etl.httpx, "Client", side_effect=clients),
            patch.object(etl.time, "sleep"),
            patch.object(etl, "read_pdf_text", side_effect={old_pdf: old_text, new_pdf: new_text}.__getitem__),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(etl.fetch_article_text(url), old_text)
            self.assertEqual(etl.fetch_article_text(url), old_text)
            self.assertEqual(etl.fetch_article_text(url, refresh=True), new_text)
            self.assertEqual(etl.fetch_article_text(url), new_text)
            self.assertEqual(Path(etl.cached_report_path(url, ".pdf")).read_bytes(), new_pdf)
        self.assertEqual(requests, ["/reports/article.html", "/reports/report.pdf"] * 2)


class ExtractionTests(unittest.TestCase):
    @patch.object(etl.httpx, "Client")
    def test_standard_metric_names_in_schema_and_response(self, client):
        valid = metric()
        post = client.return_value.__enter__.return_value.post

        def respond(metrics):
            post.return_value.json.return_value = {"message": {"content": json.dumps({"metrics": metrics})}}

        respond([valid])
        self.assertEqual(etl.extract_metrics_with_ollama("报告", "正文"), [valid])
        schema = post.call_args.kwargs["json"]["format"]
        names = schema["properties"]["metrics"]["items"]["properties"]["metric_name"]["enum"]
        self.assertEqual(len(names), 24)
        self.assertCountEqual(names, etl.METRIC_CATEGORIES.keys())

        invalid_results = (
            [],
            [{**valid, "metric_name": "移动交易金额"}],
            [{**valid, "category": "非现金支付"}],
            [{**valid, "metric_value": "123.45"}],
            [valid, valid],
        )
        for metrics in invalid_results:
            with self.subTest(metrics=metrics):
                respond(metrics)
                with self.assertRaises(ValueError):
                    etl.extract_metrics_with_ollama("报告", "正文")


    @patch.object(etl.httpx, "Client")
    def test_targeted_extraction_enforces_allowlist_and_allows_no_result(self, client):
        allowed = "单位银行账户数"
        post = client.return_value.__enter__.return_value.post
        post.return_value.json.return_value = {"message": {"content": '{"metrics": []}'}}
        self.assertEqual(etl.extract_metrics_with_ollama("报告", "正文", metric_names={allowed}), [])
        payload = post.call_args.kwargs["json"]
        fields = payload["format"]["properties"]["metrics"]["items"]["properties"]
        self.assertEqual(fields["metric_name"]["enum"], [allowed])
        self.assertIn(allowed, payload["messages"][0]["content"])
        global_fields = etl.EXTRACTION_SCHEMA["properties"]["metrics"]["items"]["properties"]
        self.assertEqual(len(global_fields["metric_name"]["enum"]), 24)

        post.return_value.json.return_value = {"message": {"content": json.dumps({"metrics": [metric()]})}}
        with self.assertRaisesRegex(ValueError, "复核范围外"):
            etl.extract_metrics_with_ollama("报告", "正文", metric_names={allowed})


class VerificationTests(unittest.TestCase):
    def test_punctuation_and_annual_transaction_units(self):
        text = "处理网络支付业务3338.45亿笔，82.11万亿元。共处理支付业务1.25万亿笔，金额１，２３４．５０亿元。"
        values = etl.source_quantities(text)
        self.assertTrue(etl.verify_in_source(82.11, "万亿元", "万亿元", values))
        self.assertTrue(etl.verify_in_source(12500, "亿笔", "亿笔", values))
        self.assertTrue(etl.verify_in_source(1.25, "万亿笔", "亿笔", values))
        self.assertFalse(etl.verify_in_source(1.25, "万亿元", "亿笔", values))
        self.assertTrue(etl.verify_in_source(1234.50, "亿元", "亿元", values))
        self.assertFalse(etl.verify_in_source(234.50, "亿元", "亿元", values))

    def test_matches_complete_values_in_spaced_pdf_text_and_equivalent_units(self):
        source = "全国共开立银\n行账户\n2\n1\n3\n9\n.\n7\n4\n亿户，单位银行账户8607.25万户。交易额１，２３４．５０ 亿 元。"
        values = etl.source_quantities(source)
        self.assertTrue(etl.verify_in_source(2139.74, "亿户", "亿户", values))
        self.assertTrue(etl.verify_in_source(0.860725, "亿户", "亿户", values))
        self.assertTrue(etl.verify_in_source(1234.50, "亿元", "万亿元", values))
        self.assertFalse(etl.verify_in_source(8.60725, "亿户", "亿户", values))
        self.assertFalse(etl.verify_in_source(139.74, "亿户", "亿户", values))
        self.assertFalse(etl.verify_in_source(2139.74, "亿笔", "亿户", values))
        self.assertFalse(etl.verify_in_source(0, "%", "%", values))
        self.assertIn("银行账户\n2139.74亿户", etl.normalize_report_text(source))

    def test_source_candidates_match_metric_context_and_unit(self):
        source = etl.normalize_report_text(
            "支付系统\n1\n4\n共处理支付业务2581.21亿笔，金额2742.47万亿元。"
            "移动支付业务金额121.58万亿元。"
            "信用卡逾期半年未偿信贷总额11842.85亿元，环比下降8.49%，占信用卡应偿信贷余额的0.98%。"
        )

        amount, = etl.source_metric_candidates("支付系统共处理支付业务金额", source)
        self.assertEqual(amount[:2], ("2742.47", "万亿元"))
        self.assertIn("共处理支付业务2581.21亿笔", amount[2])
        count, = etl.source_metric_candidates("支付系统共处理支付业务笔数", source)
        self.assertEqual(count[:2], ("2581.21", "亿笔"))
        ratio, = etl.source_metric_candidates("信用卡逾期半年未偿信贷总额占应偿信贷余额比例", source)
        self.assertEqual(ratio[:2], ("0.98", "%"))
        self.assertEqual(etl.source_metric_candidates("银行卡授信总额", source), [])

    def test_reverify_only_updates_cached_rows_and_keeps_values(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(etl, "CACHE_DIR", directory):
            db = str(Path(directory) / "report.duckdb")
            imported, uncached = report("2022Q1"), report("2022Q2")
            stock = {**metric("单位银行账户数", 8607.25), "unit": "万户"}
            guessed = metric("银行卡授信总额", 0)
            with etl.init_duckdb(db) as con:
                etl.save_report(con, imported, [stock, guessed], "")
                etl.save_report(con, uncached, [guessed], "")
                con.execute("UPDATE fact_pcac_payment_metrics SET verified = true WHERE metric_name = ?", [guessed["metric_name"]])
            Path(etl.cached_report_path(imported["url"])).write_text("单位银行账户8607.25万户。2022年", encoding="utf-8")

            self.assertEqual(etl.reverify_cached_reports(db), (1, 1, 1))
            self.assertEqual(etl.reverify_cached_reports(db), (0, 0, 1))
            with duckdb.connect(db, read_only=True) as con:
                rows = con.execute("""
                    SELECT period, metric_value, unit, verified FROM fact_pcac_payment_metrics
                    ORDER BY period, metric_name
                """).fetchall()
                self.assertEqual(rows, [
                    ("2022Q1", 0.860725, "亿户", True),
                    ("2022Q1", 0, "万亿元", False),
                    ("2022Q2", 0, "万亿元", True),
                ])


class ResumeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db = str(Path(temporary.name) / "payments.duckdb")

    def test_failed_write_rolls_back_rows_and_completion_marker(self):
        with etl.init_duckdb(self.db) as con:
            first = metric()
            invalid = {**metric("移动支付业务笔数"), "unit": None}
            with self.assertRaises(duckdb.ConstraintException):
                etl.save_report(con, report("2026Q1"), [first, invalid], "123.45")
            self.assertEqual(con.execute("SELECT COUNT(*) FROM fact_pcac_payment_metrics").fetchone(), (0,))
            self.assertEqual(etl.completed_report_periods(con), set())

    def test_import_logs_each_metric_that_fails_verification(self):
        metrics = [
            metric(),
            {**metric("单位银行账户数", 8607.25), "unit": "万户"},
            metric("银行卡授信总额", 0),
        ]
        output = io.StringIO()
        with (
            patch.object(etl, "fetch_report_list", return_value=[report("2022Q1")]),
            patch.object(
                etl, "fetch_article_text", return_value="移动支付业务金额123.45万亿元。共开立单位银行账户8444.56万户。"
            ),
            patch.object(etl, "extract_metrics_with_ollama", return_value=metrics),
            patch("sys.argv", ["pcac_etl_duckdb.py", "--db", self.db]),
            redirect_stdout(output),
        ):
            self.assertEqual(etl.main(), 0)

        log = output.getvalue()
        self.assertIn("原文校验通过 1/3", log)
        self.assertIn("2022Q1 未通过原文校验的指标（2 条）", log)
        self.assertIn("单位银行账户数：8607.25 万户", log)
        self.assertIn("银行卡授信总额：0 万亿元", log)
        self.assertIn("原文候选（8444.56 万户）：开立单位银行账户8444.56万户", log)
        self.assertIn("银行卡授信总额：0 万亿元\n       原文候选：未定位到相关数值", log)
        self.assertIn("原文链接：https://example.test/2022Q1", log)
        self.assertNotIn("移动支付业务金额：123.45 万亿元", log)

    def test_redownload_starts_at_requested_position_and_limits_batch(self):
        reports = [report(f"{2026 - index // 4}Q{4 - index % 4}") for index in range(18)]
        output = io.StringIO()

        def list_reports(limit, include_annual, refresh_archive):
            return reports[:limit] if limit else reports

        with (
            patch.object(etl, "fetch_report_list", side_effect=list_reports) as archive,
            patch.object(etl, "fetch_article_text", return_value="移动支付业务金额123.45万亿元") as fetch,
            patch.object(etl, "extract_metrics_with_ollama", return_value=[metric()]),
            patch("sys.argv", [
                "pcac_etl_duckdb.py", "--db", self.db, "--redownload",
                "--include-annual", "--start-at", "16", "--limit", "2",
            ]),
            redirect_stdout(output),
        ):
            self.assertEqual(etl.main(), 0)

        archive.assert_called_once_with(limit=17, include_annual=True, refresh_archive=False)
        self.assertEqual([call.args[0] for call in fetch.call_args_list], [r["url"] for r in reports[15:17]])
        self.assertTrue(all(call.kwargs == {"refresh": True} for call in fetch.call_args_list))
        self.assertIn(f"[16/17] {reports[15]['period']}", output.getvalue())

    def test_failed_only_refresh_updates_only_confirmed_failing_metrics(self):
        good_report = report("2022Q2")
        target = report("2022Q1")
        account_name = "单位银行账户数"
        credit_name = "银行卡授信总额"
        per_capita_name = "人均持有银行卡"

        with etl.init_duckdb(self.db) as con:
            etl.save_report(con, good_report, [metric()], "移动支付业务金额123.45万亿元")
            etl.save_report(con, target, [
                metric(), metric(account_name, 9), metric(credit_name, 4), metric(per_capita_name, 0),
            ], "移动支付业务金额123.45万亿元")
            con.execute("DELETE FROM pcac_completed_reports WHERE period = ?", [target["period"]])

        text = "移动支付业务金额123.45万亿元。共开立单位银行账户8607.25万户。"
        corrected = {**metric(account_name, 8607.25), "unit": "万户"}
        output = io.StringIO()
        with (
            tempfile.TemporaryDirectory() as cache,
            patch.object(etl, "CACHE_DIR", cache),
            patch.object(etl, "fetch_report_list", side_effect=AssertionError("Unexpected archive request")),
            patch.object(etl, "extract_metrics_with_ollama", return_value=[corrected, metric(credit_name, 7)]) as extract,
            patch("sys.argv", ["pcac_etl_duckdb.py", "--db", self.db, "--refresh", "--failed-only"]),
            redirect_stdout(output),
        ):
            Path(etl.cached_report_path(target["url"])).write_text(text, encoding="utf-8")
            self.assertEqual(etl.main(), 0)

        extract.assert_called_once_with(
            "2022Q1 支付体系运行总体情况", text, metric_names={account_name, credit_name, per_capita_name},
        )
        with duckdb.connect(self.db, read_only=True) as con:
            rows = con.execute("""
                SELECT metric_name, metric_value, verified FROM fact_pcac_payment_metrics WHERE period = ?
            """, [target["period"]]).fetchall()
            self.assertEqual(dict((name, (value, verified)) for name, value, verified in rows), {
                "移动支付业务金额": (123.45, True),
                account_name: (0.860725, True),
                credit_name: (4.0, False),
                per_capita_name: (0.0, False),
            })
            self.assertEqual(con.execute("SELECT period FROM pcac_completed_reports").fetchall(), [("2022Q2",)])
        self.assertIn("写入/更新 1 条指标", output.getvalue())

    def test_refresh_prefers_local_pdf_and_never_contacts_archive(self):
        pdf_report = report("2022Q3")
        text_report = report("2022Q2")
        missing_report = report("2022Q1")
        annual_report = {**report("2022FY"), "period_type": "YEAR"}
        with etl.init_duckdb(self.db) as con:
            for imported in (pdf_report, text_report, missing_report, annual_report):
                etl.save_report(con, imported, [metric()], "移动支付业务金额123.45万亿元")

        parsed = "PDF 中的移动支付业务金额234.56万亿元"
        legacy_text = "旧报告正文：移动支付业务金额123.45万亿元"
        output = io.StringIO()
        errors = io.StringIO()
        with (
            tempfile.TemporaryDirectory() as cache,
            patch.object(etl, "CACHE_DIR", cache),
            patch.object(etl, "fetch_report_list", side_effect=AssertionError("Unexpected archive request")),
            patch.object(etl.httpx, "Client", side_effect=AssertionError("Unexpected report request")),
            patch.object(etl, "read_pdf_text", return_value=parsed) as read_pdf,
            patch.object(etl, "extract_metrics_with_ollama", return_value=[metric(value=234.56)]) as extract,
            patch("sys.argv", ["pcac_etl_duckdb.py", "--db", self.db, "--limit", "0", "--refresh"]),
            redirect_stdout(output),
            redirect_stderr(errors),
        ):
            pdf_path = Path(etl.cached_report_path(pdf_report["url"], ".pdf"))
            pdf_path.write_bytes(b"%PDF-1.7")
            pdf_text_path = Path(etl.cached_report_path(pdf_report["url"]))
            pdf_text_path.write_text("以前的正文" * 100, encoding="utf-8")
            Path(etl.cached_report_path(text_report["url"])).write_text(legacy_text, encoding="utf-8")

            self.assertEqual(etl.main(), 0)
            read_pdf.assert_called_once_with(b"%PDF-1.7")
            self.assertEqual(pdf_text_path.read_text(encoding="utf-8"), parsed)

        self.assertEqual([call.args[1] for call in extract.call_args_list], [parsed, legacy_text])
        self.assertIn("2022Q1 缺少可用的本地缓存，跳过", errors.getvalue())
        self.assertIn("跳过 1 期", output.getvalue())

    @patch.object(etl, "extract_metrics_with_ollama")
    @patch.object(etl, "fetch_article_text", return_value="正文包含 123.45")
    @patch.object(etl, "fetch_report_list")
    def test_resume_reextract_and_redownload(self, list_reports, fetch, extract):
        complete, legacy_partial, missing = (report(period) for period in ("2026Q3", "2026Q2", "2026Q1"))
        list_reports.return_value = [complete, legacy_partial, missing]
        with etl.init_duckdb(self.db) as con:
            etl.save_report(con, complete, [metric(name) for name in etl.METRIC_CATEGORIES], "123.45")
            etl.save_report(con, legacy_partial, [metric("移动支付业务笔数")], "123.45")
            con.execute("DROP TABLE pcac_completed_reports")

        extract.side_effect = [ValueError("本期提取失败"), [metric()]]
        with (
            patch("sys.argv", ["pcac_etl_duckdb.py", "--db", self.db]),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(etl.main(), 1)
            self.assertEqual([call.args[0] for call in extract.call_args_list], ["2026Q2", "2026Q1"])

            extract.reset_mock(side_effect=True)
            extract.return_value = [metric()]
            self.assertEqual(etl.main(), 0)
            extract.assert_called_once_with("2026Q2", "正文包含 123.45")

            extract.reset_mock()
            self.assertEqual(etl.main(), 0)
            extract.assert_not_called()

        list_reports.return_value = [legacy_partial]
        extract.reset_mock()
        with (
            patch("sys.argv", ["pcac_etl_duckdb.py", "--db", self.db, "--reextract"]),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(etl.main(), 0)
        extract.assert_called_once()
        fetch.assert_called_with(legacy_partial["url"], refresh=False)

        extract.return_value = [metric(value=200.0)]
        with (
            patch("sys.argv", ["pcac_etl_duckdb.py", "--db", self.db, "--redownload"]),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(etl.main(), 0)
        fetch.assert_called_with(legacy_partial["url"], refresh=True)
        with etl.init_duckdb(self.db) as con:
            rows = con.execute("""
                SELECT metric_name, metric_value FROM fact_pcac_payment_metrics
                WHERE period = ? ORDER BY metric_name
            """, [legacy_partial["period"]]).fetchall()
            self.assertEqual(rows, [("移动支付业务笔数", 123.45), ("移动支付业务金额", 200.0)])
