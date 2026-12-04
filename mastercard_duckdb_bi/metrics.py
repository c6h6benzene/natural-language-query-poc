from dataclasses import dataclass


@dataclass(frozen=True)
class Metric:
    label: str
    sql: str
    definition: str
    decimals: int | None = None


APPROVED = "de39_resp_code = '00'"
APPROVED_SALE = f"{APPROVED} AND de03_proc_code = '000000'"
APPROVED_REFUND = f"{APPROVED} AND de03_proc_code = '200000'"
NET_SALE = f"{APPROVED_SALE} AND is_reversed = 0"


def count_where(condition):
    return f"COUNT(*) FILTER (WHERE {condition})"


METRICS = {
    "auth_cnt": Metric("授权响应笔数", "COUNT(*)", "全部授权响应，含消费及退款"),
    "auth_amount": Metric(
        "授权响应金额合计（HKD）",
        "SUM(amount_hkd)",
        "与授权响应笔数统计同一批记录，含未通过的交易；退款按报文金额原样计入，按模拟固定汇率折算",
        2,
    ),
    "approved_cnt": Metric("授权通过笔数", count_where(APPROVED), "响应码为 00 的笔数"),
    "approved_amount": Metric(
        "授权通过金额合计（HKD）",
        f"SUM(amount_hkd) FILTER (WHERE {APPROVED})",
        "响应码为 00 的报文金额合计，含消费及退款，按模拟固定汇率折算",
        2,
    ),
    "sales_approved_cnt": Metric("消费授权通过笔数", count_where(APPROVED_SALE), "响应码为 00 的消费笔数，含后续冲正"),
    "sales_approved_amount": Metric(
        "消费授权通过金额合计（HKD）",
        f"SUM(amount_hkd) FILTER (WHERE {APPROVED_SALE})",
        "响应码为 00 的消费报文金额合计，含后续冲正，按模拟固定汇率折算",
        2,
    ),
    "reversed_cnt": Metric("冲正笔数", count_where(f"{APPROVED_SALE} AND is_reversed = 1"), "已冲正的通过消费授权笔数"),
    "net_gmv": Metric(
        "授权口径净 GMV（HKD）",
        f"SUM(CASE WHEN {NET_SALE} THEN amount_hkd WHEN {APPROVED_REFUND} THEN -amount_hkd ELSE 0 END)",
        "未冲正的通过消费授权金额减通过退款授权金额，按模拟固定汇率换算",
        2,
    ),
    "nfc_cnt": Metric("NFC 通过笔数", count_where(f"{APPROVED} AND de22_pos_entry_mode = '071'"), "通过的 NFC 授权笔数"),
    "chip_cnt": Metric("芯片通过笔数", count_where(f"{APPROVED} AND de22_pos_entry_mode = '051'"), "通过的芯片授权笔数"),
    "dec91": Metric("91 响应笔数", count_where("de39_resp_code = '91'"), "响应码 91，授权系统或发卡行系统不可用"),
    "dec51": Metric("51 响应笔数", count_where("de39_resp_code = '51'"), "响应码为 51 的笔数"),
    "dec05": Metric("05 响应笔数", count_where("de39_resp_code = '05'"), "响应码为 05 的笔数"),
    "refund_cnt": Metric("退款授权响应笔数", count_where("de03_proc_code = '200000'"), "全部退款授权响应，含未通过"),
    "refund_approved_cnt": Metric("退款授权通过笔数", count_where(APPROVED_REFUND), "通过的退款授权响应"),
    "declined_cnt": Metric("授权未通过笔数", count_where("de39_resp_code IS DISTINCT FROM '00'"), "全部授权响应扣除通过笔数"),
}


def rate(label, numerator, denominators, definition):
    denominator = " + ".join(METRICS[key].sql for key in denominators)
    return Metric(label, f"100.0 * {METRICS[numerator].sql} / NULLIF({denominator}, 0)", definition, 2)


METRICS.update({
    "approval_rate": rate("授权通过率（%）", "approved_cnt", ("auth_cnt",), "通过笔数 ÷ 全部授权响应笔数"),
    "reversal_rate": rate("冲正率（%）", "reversed_cnt", ("sales_approved_cnt",), "冲正笔数 ÷ 消费授权通过笔数"),
    "nfc_rate": rate("线下 NFC 占比（%）", "nfc_cnt", ("nfc_cnt", "chip_cnt"), "NFC 通过笔数 ÷ NFC 与芯片通过笔数之和"),
    "code_91_rate": rate("91 响应率（%）", "dec91", ("auth_cnt",), "91 响应笔数 ÷ 全部授权响应笔数"),
    "decline_rate": rate("授权未通过率（%）", "declined_cnt", ("auth_cnt",), "授权未通过笔数 ÷ 全部授权响应笔数"),
})


def metric_sql(key, decimals=None):
    metric = METRICS[key]
    return f"ROUND({metric.sql}, {decimals})" if decimals is not None else metric.sql
