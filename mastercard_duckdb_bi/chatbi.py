import json
import re
from datetime import date, timedelta
from enum import Enum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from metrics import METRICS, metric_sql


MAX_ROWS = 200
TABLE = "dwd_mc_iso8583_tx"
RECENT_DAYS = re.compile(r"(?:最近|过去|近)\s*([0-9]{1,3}|[一二两三四五六七八九十]{1,3})\s*天")
FIXED_MONTH = re.compile(r"(?<!\d)(?:1[0-2]|0?[1-9])\s*月(?:份)?")
MONTH_GROUPING = re.compile(r"月份|月度|逐月|每(?:个)?月|各(?:个)?月|(?:按|及|和|、)\s*(?:自然)?月")
CHINESE_DIGITS = {digit: value for value, digit in enumerate("一二三四五六七八九", 1)} | {"两": 2}
DIMENSIONS = {
    "date": ("tx_date", "日期"),
    "month": ("STRFTIME(tx_date, '%Y-%m')", "月份"),
    "hour": ("tx_hour", "小时"),
    "weekday": ("dow", "星期（0 为周一）"),
    "region": ("region", "地区"),
    "currency": ("de49_currency", "交易币种"),
    "channel": ("channel", "渠道"),
    "mcc": ("de18_mcc", "MCC"),
}
MetricName = Enum("MetricName", {key: key for key in METRICS}, type=str)
DimensionName = Enum("DimensionName", {key: key for key in DIMENSIONS}, type=str)
Currency = Annotated[str, Field(pattern=r"^[0-9]{3}$")]
Region = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
Mcc = Annotated[str, Field(pattern=r"^[0-9]{4}$")]
Channel = Literal["ONLINE", "OFFLINE"]


class DateRange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start_date: date | None = None
    end_date: date | None = None

    @model_validator(mode="after")
    def check_dates(self):
        if self.start_date and self.end_date and self.start_date > self.end_date:
            raise ValueError("开始日期必须早于或等于结束日期")
        return self


class DashboardScope(DateRange):
    currency: Currency | None = None
    region: Region | None = None
    channel: Channel | None = None
    drill_mcc: Mcc | None = None
    drill_date: date | None = None


class AskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(max_length=1000)
    think: bool = False
    dashboard_scope: DashboardScope | None = None


class QueryFilters(DateRange):
    regions: list[Region] = Field(default_factory=list, max_length=10)
    currencies: list[Currency] = Field(default_factory=list, max_length=10)
    channels: list[Channel] = Field(default_factory=list, max_length=2)
    mccs: list[Mcc] = Field(default_factory=list, max_length=10)


class QueryPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["query", "clarify", "unsupported"]
    message: str | None = Field(default=None, min_length=1, max_length=300)
    metrics: list[MetricName] = Field(default_factory=list, max_length=8)
    group_by: list[DimensionName] = Field(default_factory=list, max_length=4)
    filters: QueryFilters = Field(default_factory=QueryFilters)
    recent_days: int | None = Field(default=None, ge=1, le=366)
    sort_by: MetricName | DimensionName | None = None
    sort_direction: Literal["asc", "desc"] = "desc"
    limit: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def check_query(self):
        if self.status != "query":
            if not self.message or not self.message.strip():
                raise ValueError("澄清或不支持的结果应有说明")
            return self
        if not self.metrics or len(self.metrics) != len(set(self.metrics)):
            raise ValueError("查询需要互不重复的指标")
        if len(self.group_by) != len(set(self.group_by)):
            raise ValueError("分组维度不能重复")
        if self.sort_by and self.sort_by not in (*self.metrics, *self.group_by):
            raise ValueError("排序字段必须是查询指标或分组维度")
        if self.recent_days and (self.filters.start_date or self.filters.end_date):
            raise ValueError("相对日期和固定日期不可同时使用")
        return self


def predefined_reply(question):
    # These terms have different business meanings and only one exists in this data.
    lowered = question.casefold()
    if "chargeback" in lowered or "争议拒付" in question or "持卡人拒付" in question:
        return QueryPlan(status="unsupported", message="当前数据只有授权响应，无法计算交易争议拒付率。")
    if re.search(r"拒付\s*(率|比例|比率)", question) and not re.search(r"授权\s*(失败|未通过|拒绝|拒付)", question):
        return QueryPlan(
            status="clarify",
            message="你指的是授权未通过率，还是持卡人交易争议的拒付率？请补充指标和要查询的日期范围。",
        )
    return None


def explicit_recent_days(question):
    matches = RECENT_DAYS.findall(question)
    if len(matches) != 1 or re.search(r"截至|截止|之前|不含今天|不包括今天|同比|环比|上一[个期]", question):
        return None
    token = matches[0]
    if token.isascii():
        days = int(token)
    elif "十" in token:
        tens, _, units = token.partition("十")
        days = 10 * CHINESE_DIGITS.get(tens or "一", 0) + CHINESE_DIGITS.get(units, 0)
    else:
        days = CHINESE_DIGITS.get(token, 0)
    return days if 1 <= days <= 366 else None


def planner_messages(question, today, coverage, dashboard_scope):
    definitions = "\n".join(f"- {key}: {metric.label}，{metric.definition}" for key, metric in METRICS.items())
    dimensions = "、".join(f"{key}={label}" for key, (_, label) in DIMENSIONS.items())
    scope = dashboard_scope.model_dump(mode="json", exclude_none=True) if dashboard_scope else None
    system = f"""把支付 BI 问句转换成 JSON 查询参数。只填写规定的字段，绝对不要输出 SQL。
数据仅含授权响应；没有清算、持卡人争议、发卡行明细。无法回答时用 status=unsupported 和中文 message。
如果指标或意图有歧义，用 status=clarify 和中文 message。明确可查时用 status=query。
指标：
{definitions}
分组：{dimensions}。按月、逐月、每月、月度都用 month（YYYY-MM），按日才用 date。某个指定月份是日期筛选，除非用户也要求按月分组。
未加限定的“交易笔数”“交易金额”分别用 auth_cnt、auth_amount。“授权成功/通过的笔数和金额”用 approved_cnt、approved_amount；
明确“消费授权成功/通过”才用 sales_approved_cnt、sales_approved_amount；明确说“净 GMV/净交易金额”才用 net_gmv。
筛选：regions 用 HKG/USA/JPN；currencies 用 344(HKD)/840(USD)/392(JPY)；channels 用 ONLINE/OFFLINE；mccs 用四位字符串。
只按用户要求分组。问总体时省略 group_by。问某天时 filters.start_date 和 filters.end_date 都填同一个 ISO 日期。
今天是 {today}。数据最早和最晚日期为 {coverage[0]}、{coverage[1]}；缺失年份时，单年快照用快照年份。
“最近 N 天”用 recent_days，不填写固定日期，包含今天且共 N 个自然日。普通问题省略未指定的日期和筛选。
用户选择的看板范围是 {json.dumps(scope, ensure_ascii=False)}，后端会自动与问句条件取交集。
“91/发卡行超时笔数最多”按 dec91 排序；“91 响应率最高”按 code_91_rate 排序。最高/最多/最低一项用 limit=1。
授权通过率对应 approval_rate；用户明确要求的分子和分母也要加入 metrics。
示例“2026年9月15日哪个小时91响应率最高，附91笔数和总笔数”：
{{"status":"query","metrics":["code_91_rate","dec91","auth_cnt"],"group_by":["hour"],"filters":{{"start_date":"2026-09-15","end_date":"2026-09-15"}},"sort_by":"code_91_rate","sort_direction":"desc","limit":1}}
示例“各地区每月交易量和交易金额分别是多少”：
{{"status":"query","metrics":["auth_cnt","auth_amount"],"group_by":["month","region"]}}
示例“2026年9月各地区授权通过了多少笔、金额多少”：
{{"status":"query","metrics":["approved_cnt","approved_amount"],"group_by":["region"],"filters":{{"start_date":"2026-09-01","end_date":"2026-09-30"}}}}
"""
    return [{"role": "system", "content": system}, {"role": "user", "content": question}]


def build_query(plan, dashboard, coverage, today, question):
    filters = plan.filters
    start = filters.start_date
    end = filters.end_date
    recent_days = explicit_recent_days(question) or plan.recent_days
    if recent_days:
        start = today - timedelta(days=recent_days - 1)
        end = today

    if dashboard:
        starts = [value for value in (start, dashboard.start_date, dashboard.drill_date) if value]
        ends = [value for value in (end, dashboard.end_date, dashboard.drill_date) if value]
        start = max(starts, default=None)
        end = min(ends, default=None)

    conditions, params = [], []
    for operator, value in ((">=", start), ("<=", end)):
        if value is not None:
            conditions.append(f"tx_date {operator} ?")
            params.append(value)

    selected_filters = {}
    for key, values, dashboard_value in (
        ("region", filters.regions, dashboard.region if dashboard else None),
        ("currency", filters.currencies, dashboard.currency if dashboard else None),
        ("channel", filters.channels, dashboard.channel if dashboard else None),
        ("mcc", filters.mccs, dashboard.drill_mcc if dashboard else None),
    ):
        values = list(dict.fromkeys(values))
        if dashboard_value:
            values = [dashboard_value] if not values or dashboard_value in values else []
            if not values:
                conditions.append("FALSE")
                selected_filters[key] = []
        if values:
            placeholders = ", ".join("?" for _ in values)
            conditions.append(f"{DIMENSIONS[key][0]} IN ({placeholders})")
            params.extend(values)
            selected_filters[key] = values

    dimensions = [key.value for key in plan.group_by]
    if (
        "month" in dimensions
        and plan.sort_by != "month"
        and start and end and (start.year, start.month) == (end.year, end.month)
        and FIXED_MONTH.search(question)
        and not MONTH_GROUPING.search(FIXED_MONTH.sub("", question))
    ):
        dimensions.remove("month")
    metrics = [key.value for key in plan.metrics]
    columns = [*(DIMENSIONS[key][1] for key in dimensions), *(METRICS[key].label for key in metrics)]
    fields = [f"{DIMENSIONS[key][0]} AS {key}" for key in dimensions]
    fields.extend(f"{metric_sql(key, METRICS[key].decimals)} AS {key}" for key in metrics)

    sql = f"SELECT {', '.join(fields)}\nFROM {TABLE}"
    if conditions:
        sql += f"\nWHERE {' AND '.join(conditions)}"
    if dimensions:
        sql += "\nGROUP BY " + ", ".join(DIMENSIONS[key][0] for key in dimensions)
    sql += "\nHAVING COUNT(*) > 0"

    order = []
    if plan.sort_by:
        key = plan.sort_by.value
        expression = METRICS[key].sql if key in METRICS else DIMENSIONS[key][0]
        order.append(f"{expression} {plan.sort_direction.upper()} NULLS LAST")
    order.extend(DIMENSIONS[key][0] for key in dimensions if key != plan.sort_by)
    if order:
        sql += f"\nORDER BY {', '.join(order)}"

    limit = min(plan.limit or MAX_ROWS, MAX_ROWS)
    sql += "\nLIMIT ?"
    params.append(limit + 1)
    metadata = {
        "scope": "dashboard" if dashboard else "all",
        "period": {"start": start or coverage[0], "end": end or coverage[1]},
        "filters": selected_filters,
        "metrics": [{"label": METRICS[key].label, "definition": METRICS[key].definition} for key in metrics],
        "limit": limit,
    }
    return sql, params, columns, metadata
