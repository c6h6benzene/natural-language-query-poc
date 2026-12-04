import asyncio
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, patch

import duckdb
import httpx

import server
from chatbi import QueryPlan, build_query


class ChatBITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "sample.duckdb"
        with duckdb.connect(str(path)) as con:
            con.execute("""
                CREATE TABLE dwd_mc_iso8583_tx AS
                SELECT DATE '2026-09-15' AS tx_date, 1 AS dow, hour AS tx_hour,
                    '000000' AS de03_proc_code, '5812' AS de18_mcc,
                    '071' AS de22_pos_entry_mode, 'OFFLINE' AS channel,
                    code AS de39_resp_code, '344' AS de49_currency,
                    region, 0 AS is_reversed, 10.0 AS amount_hkd
                FROM (VALUES
                    (10, '91', 'HKG'), (10, '00', 'HKG'),
                    (12, '91', 'USA'), (12, '91', 'USA'),
                    (12, '00', 'USA'), (12, '00', 'USA'), (12, '00', 'USA')
                ) AS sample(hour, code, region)
            """)
        self.db = patch.object(server, "DB_FILE", str(path))
        self.db.start()
        self.addCleanup(self.db.stop)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app), base_url="http://test"
        )
        self.addAsyncCleanup(self.client.aclose)

    async def ask(self, decision, dashboard_scope=None):
        mock = AsyncMock(return_value=(QueryPlan.model_validate(decision), False))
        with patch.object(server, "get_query_plan", mock):
            response = await self.client.post("/api/ask", json={
                "question": "按要求查数",
                "dashboard_scope": dashboard_scope,
            })
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def test_rate_and_count_choose_different_hours(self):
        decision = {
            "status": "query", "metrics": ["code_91_rate", "dec91", "auth_cnt"],
            "group_by": ["hour"], "sort_by": "code_91_rate", "limit": 1,
        }
        by_rate = await self.ask(decision)
        by_count = await self.ask({**decision, "sort_by": "dec91"})
        self.assertEqual(by_rate["rows"], [[10, 50.0, 1, 2]])
        self.assertEqual(by_count["rows"], [[12, 40.0, 2, 5]])
        self.assertTrue(by_rate["has_more"])

    async def test_monthly_amounts_group_by_year_and_region(self):
        with duckdb.connect(server.DB_FILE) as con:
            con.execute("""
                INSERT INTO dwd_mc_iso8583_tx
                SELECT day, 1, 10, proc_code, '5812', '071', 'OFFLINE', '00', '344',
                    'HKG', 0, amount
                FROM (VALUES
                    (DATE '2025-09-30', '000000', 40.0),
                    (DATE '2026-09-30', '200000', 12.0),
                    (DATE '2026-10-01', '000000', 60.0)
                ) AS sample(day, proc_code, amount)
            """)
        result = await self.ask({
            "status": "query",
            "group_by": ["month", "region"],
            "metrics": ["auth_cnt", "auth_amount", "approved_cnt", "approved_amount", "net_gmv"],
        })
        self.assertEqual(result["columns"][:2], ["月份", "地区"])
        self.assertEqual(result["rows"], [
            ["2025-09", "HKG", 1, 40.0, 1, 40.0, 40.0],
            ["2026-09", "HKG", 3, 32.0, 2, 22.0, -2.0],
            ["2026-09", "USA", 5, 50.0, 3, 30.0, 30.0],
            ["2026-10", "HKG", 1, 60.0, 1, 60.0, 60.0],
        ])

    def test_fixed_month_is_a_filter_unless_grouping_is_requested(self):
        plan = QueryPlan.model_validate({
            "status": "query", "group_by": ["month", "region"], "metrics": ["auth_amount"],
            "filters": {"start_date": "2026-09-01", "end_date": "2026-09-30"},
        })
        coverage = (date(2026, 8, 1), date(2026, 10, 29))
        today = date(2026, 11, 27)
        for question in ("2026年9月各地区的交易金额", "2026年9月份各地区的交易金额"):
            _, params, columns, _ = build_query(plan, None, coverage, today, question)
            self.assertEqual(columns[0], "地区")
            self.assertEqual(params[:2], [date(2026, 9, 1), date(2026, 9, 30)])
        _, _, columns, _ = build_query(plan, None, coverage, today, "2026年9月按月份、地区汇总交易金额")
        self.assertEqual(columns[:2], ["月份", "地区"])

    async def test_dashboard_scope_and_shared_approval_rate(self):
        decision = {"status": "query", "metrics": ["approval_rate", "auth_cnt"]}
        result = await self.ask(decision, {"region": "HKG", "drill_date": "2026-09-15"})
        dashboard = await self.client.get("/api/dashboard", params={"region": "HKG"})
        self.assertEqual(result["rows"], [[dashboard.json()["summary"]["approval_rate"], 2]])
        self.assertEqual(result["filters"], {"region": ["HKG"]})
        self.assertEqual(result["period"], {"start": "2026-09-15", "end": "2026-09-15"})
        self.assertIn("HKG", result["params"])
        self.assertIn("region IN (?)", result["sql"])

        conflict = await self.ask({**decision, "filters": {"regions": ["USA"]}}, {"region": "HKG"})
        self.assertEqual(conflict["rows"], [])
        self.assertEqual(conflict["filters"], {"region": []})

    async def test_empty_result_and_row_budget(self):
        decision = {"status": "query", "metrics": ["auth_cnt"], "limit": 1000}
        result = await self.ask({**decision, "filters": {"start_date": "2027-01-01"}})
        self.assertEqual(result["rows"], [])
        self.assertEqual(result["limit"], 200)
        self.assertEqual(result["params"][-1], 201)
        self.assertEqual(result["coverage"]["end"], "2026-09-15")

    def test_relative_window_has_exact_number_of_days(self):
        today = date(2026, 11, 27)
        coverage = (date(2026, 8, 1), date(2026, 10, 29))
        plan = QueryPlan.model_validate({
            "status": "query", "metrics": ["approval_rate"],
            "filters": {"start_date": "2026-11-20", "end_date": "2026-11-27"},
        })
        for question in ("最近7天的授权通过率", "最近七天的授权通过率"):
            _, params, _, metadata = build_query(plan, None, coverage, today, question)
            self.assertEqual(params[:2], [date(2026, 11, 21), today])
            self.assertEqual(metadata["period"]["start"], date(2026, 11, 21))

    async def test_ambiguous_term_prompts_for_clarification(self):
        plan = AsyncMock()
        with patch.object(server, "get_query_plan", plan):
            response = await self.client.post("/api/ask", json={"question": "拒付率是多少？"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "clarify")
        plan.assert_not_awaited()

    async def test_model_schema_and_one_retry(self):
        contents = iter(["不是 JSON", json.dumps({"status": "query", "metrics": ["auth_cnt"]})])
        requests = []

        def respond(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, json={"message": {"content": next(contents)}})

        transport = httpx.MockTransport(respond)
        async_client = httpx.AsyncClient
        with patch.object(server.httpx, "AsyncClient", side_effect=lambda **kw: async_client(transport=transport, **kw)):
            response = await self.client.post("/api/ask", json={"question": "授权响应总笔数"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["rows"], [[7]])
        self.assertTrue(response.json()["retried"])
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0]["format"], server.PLAN_SCHEMA)

    async def test_thinking_timeout_falls_back_to_normal_mode(self):
        requests = []

        async def respond(request):
            requests.append(json.loads(request.content)["think"])
            if requests[-1]:
                await asyncio.sleep(1)
            content = json.dumps({"status": "query", "metrics": ["auth_cnt"]})
            return httpx.Response(200, json={"message": {"content": content}})

        transport = httpx.MockTransport(respond)
        async_client = httpx.AsyncClient
        with (
            patch.object(server, "THINK_TIMEOUT", 0.01),
            patch.object(server.httpx, "AsyncClient", side_effect=lambda **kw: async_client(transport=transport, **kw)),
        ):
            response = await self.client.post("/api/ask", json={"question": "授权响应总笔数", "think": True})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["rows"], [[7]])
        self.assertTrue(response.json()["thinking_fallback"])
        self.assertEqual(requests, [True, False])

    async def test_query_timeout_and_following_request(self):
        with patch.object(server, "QUERY_TIMEOUT", 0):
            response = await self.client.post("/api/ask", json={"question": "授权响应总笔数"})
        self.assertEqual(response.status_code, 504)
        result = await self.ask({"status": "query", "metrics": ["auth_cnt"]})
        self.assertEqual(result["rows"], [[7]])
