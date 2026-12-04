import argparse
import csv
import os
import random
from datetime import datetime, timedelta
import duckdb

DB_FILE = "mastercard.duckdb"
DEFAULT_CSV = "mastercard_iso8583_mock.csv"

MERCHANTS = [
    ("5814", "STARBUCKS HK CENTRAL    HKG", "344", 30, 120, 100, "003291"),
    ("5411", "WELLCOME SUPERMARKET    HKG", "344", 80, 1500, 100, "003291"),
    ("4111", "MTR CORPORATION         HKG", "344", 10, 60, 100, "003291"),
    ("5812", "DIM SUM SQUARE          HKG", "344", 150, 1200, 100, "003291"),
    ("7011", "MARRIOTT HOTEL          HKG", "344", 1500, 6000, 100, "003291"),
    ("4511", "CATHAY PACIFIC AIRWAYS  HKG", "344", 2000, 15000, 100, "003291"),
    ("5732", "APPLE STORE ONLINE      USA", "840", 99, 2500, 100, "004102"),
    ("5999", "AMAZON MARKETPLACE      USA", "840", 15, 500, 100, "004102"),
    ("5812", "ICHIRAN RAMEN SHIBUYA   JPN", "392", 1200, 4500, 1, "005510"),
    ("5411", "DON QUIJOTE SHINJUKU    JPN", "392", 3000, 35000, 1, "005510"),
]

BINS = ["512345", "528910", "531109", "541288", "550011", "222300", "272099"]

HEADERS = [
    "MTI", "DE02_PAN", "DE03_ProcCode", "DE04_Amount", "DE07_TransDateTime",
    "DE11_STAN", "DE18_MCC", "DE22_POSEntryMode", "DE32_AcqID", "DE37_RRN",
    "DE39_RespCode", "DE41_TermID", "DE42_MerchantID", "DE43_MerchantNameLoc", "DE49_Currency"
]


def generate_csv(output_csv: str, num_records: int, days_span: int = 90, incident_day: int = 45):
    print(f"[1/2] 正在生成 {num_records:,} 条 Mastercard ISO 8583 模拟数据 -> {output_csv} ...")
    start_date = datetime(2026, 8, 1, 0, 0, 0)
    day_weights = [
        1.35 if (start_date + timedelta(days=d)).weekday() >= 5 else 1.0
        for d in range(days_span)
    ]
    hour_weights = [1]*7 + [4, 6, 8, 9, 10, 12, 11, 10, 9, 8, 10, 12, 11, 9, 6, 3, 2]

    stan_counter = 100000
    written_rows = 0

    with open(output_csv, mode="w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(HEADERS)

        while written_rows < num_records:
            day_offset = random.choices(range(days_span), weights=day_weights, k=1)[0]
            hour = random.choices(range(24), weights=hour_weights, k=1)[0]
            tx_time = start_date + timedelta(
                days=day_offset,
                hours=hour,
                minutes=random.randint(0, 59),
                seconds=random.randint(0, 59),
            )
            is_weekend = tx_time.weekday() >= 5

            m_weights = [
                2.5 if (is_weekend and m[0] in ("5812", "7011")) else 1.0
                for m in MERCHANTS
            ]
            mcc, m_name, currency, min_amt, max_amt, mult, acq_id = random.choices(
                MERCHANTS, weights=m_weights, k=1
            )[0]

            raw_amt = round(random.uniform(min_amt, max_amt), 2 if mult == 100 else 0)
            de04_amount = f"{int(raw_amt * mult):012d}"

            if "ONLINE" in m_name or "AMAZON" in m_name or mcc == "4511":
                pos_mode = "810"
            else:
                progress = day_offset / max(days_span - 1, 1)
                nfc_prob = 0.30 + 0.35 * progress
                pos_mode = "071" if random.random() < nfc_prob else "051"

            proc_code = "200000" if random.random() < 0.03 else "000000"

            if day_offset == incident_day and 10 <= hour <= 16:
                resp_code = random.choices(["00", "91", "51", "05"], weights=[60, 32, 5, 3], k=1)[0]
            else:
                resp_code = random.choices(["00", "51", "05", "91"], weights=[93, 4, 2, 1], k=1)[0]

            stan_counter = (stan_counter + 1) % 999999
            stan = f"{stan_counter:06d}"
            julian_day = tx_time.timetuple().tm_yday
            rrn = f"{str(tx_time.year)[-1]}{julian_day:03d}{tx_time.hour:02d}{stan}"

            pan = f"{random.choice(BINS)}******{random.randint(1000, 9999)}"
            term_id = f"TERM{random.randint(1000, 9999)}"
            merch_id = f"MCH{acq_id}{mcc}{random.randint(10, 99)}"
            de07 = tx_time.strftime("%m%d%H%M%S")

            writer.writerow([
                "0110", pan, proc_code, de04_amount, de07, stan, mcc,
                pos_mode, acq_id, rrn, resp_code, term_id, merch_id, m_name, currency
            ])
            written_rows += 1

            if proc_code == "000000" and resp_code == "00" and random.random() < 0.015 and written_rows < num_records:
                rev_time = tx_time + timedelta(seconds=random.randint(30, 300))
                stan_counter = (stan_counter + 1) % 999999
                writer.writerow([
                    "0410", pan, proc_code, de04_amount, rev_time.strftime("%m%d%H%M%S"),
                    f"{stan_counter:06d}", mcc, pos_mode, acq_id, rrn, "00",
                    term_id, merch_id, m_name, currency
                ])
                written_rows += 1

    print(f"CSV 生成完成（共 {written_rows:,} 条）。")


def load_into_duckdb(csv_path: str, db_path: str):
    print(f"[2/2] 正在导入 DuckDB ({db_path}) 并构建 ODS / DWD 表 ...")
    con = duckdb.connect(db_path)

    con.execute("DROP TABLE IF EXISTS ods_mc_iso8583_tx;")
    con.execute("""
        CREATE TABLE ods_mc_iso8583_tx AS
        SELECT
            MTI::VARCHAR                  AS mti,
            DE02_PAN::VARCHAR             AS de02_pan,
            DE03_ProcCode::VARCHAR        AS de03_proc_code,
            DE04_Amount::VARCHAR          AS de04_amount,
            DE07_TransDateTime::VARCHAR   AS de07_trans_datetime,
            DE11_STAN::VARCHAR            AS de11_stan,
            DE18_MCC::VARCHAR             AS de18_mcc,
            DE22_POSEntryMode::VARCHAR    AS de22_pos_entry_mode,
            DE32_AcqID::VARCHAR           AS de32_acq_id,
            DE37_RRN::VARCHAR             AS de37_rrn,
            DE39_RespCode::VARCHAR        AS de39_resp_code,
            DE41_TermID::VARCHAR          AS de41_term_id,
            DE42_MerchantID::VARCHAR      AS de42_merchant_id,
            DE43_MerchantNameLoc::VARCHAR AS de43_merchant_name_loc,
            DE49_Currency::VARCHAR        AS de49_currency
        FROM read_csv(?, header=true, all_varchar=true);
    """, [csv_path])

    con.execute("DROP TABLE IF EXISTS dwd_mc_iso8583_tx;")
    con.execute("""
        CREATE TABLE dwd_mc_iso8583_tx AS
        WITH rev AS (
            SELECT DISTINCT de37_rrn
            FROM ods_mc_iso8583_tx
            WHERE mti = '0410' AND de39_resp_code = '00'
        )
        SELECT
            STRPTIME('202' || SUBSTRING(t.de37_rrn, 1, 1) || SUBSTRING(t.de07_trans_datetime, 1, 4), '%Y%m%d')::DATE AS tx_date,
            (EXTRACT(ISODOW FROM STRPTIME('202' || SUBSTRING(t.de37_rrn, 1, 1) || SUBSTRING(t.de07_trans_datetime, 1, 4), '%Y%m%d')::DATE) - 1)::INTEGER AS dow,
            CAST(SUBSTRING(t.de07_trans_datetime, 5, 2) AS INTEGER) AS tx_hour,
            t.de03_proc_code,
            t.de18_mcc,
            t.de22_pos_entry_mode,
            CASE WHEN t.de22_pos_entry_mode = '810' THEN 'ONLINE' ELSE 'OFFLINE' END AS channel,
            t.de39_resp_code,
            t.de49_currency,
            RIGHT(TRIM(t.de43_merchant_name_loc), 3) AS region,
            CASE WHEN r.de37_rrn IS NOT NULL THEN 1 ELSE 0 END AS is_reversed,
            CASE t.de49_currency
                WHEN '344' THEN (CAST(t.de04_amount AS DOUBLE) / 100.0) * 1.00
                WHEN '840' THEN (CAST(t.de04_amount AS DOUBLE) / 100.0) * 7.78
                WHEN '392' THEN (CAST(t.de04_amount AS DOUBLE) / 1.0)   * 0.052
                ELSE CAST(t.de04_amount AS DOUBLE) / 100.0
            END AS amount_hkd
        FROM ods_mc_iso8583_tx t
        LEFT JOIN rev r ON t.de37_rrn = r.de37_rrn
        WHERE t.mti = '0110'
        ORDER BY tx_date, tx_hour;
    """)

    ods_cnt = con.execute("SELECT COUNT(*) FROM ods_mc_iso8583_tx").fetchone()[0]
    dwd_cnt = con.execute("SELECT COUNT(*) FROM dwd_mc_iso8583_tx").fetchone()[0]
    con.close()
    print(f"导入完成！ODS 原始报文: {ods_cnt:,} 条 | DWD 授权明细: {dwd_cnt:,} 条。")
    print(f"接下来请运行: uvicorn server:app --reload --port 8000")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="生成 Mastercard ISO 8583 模拟数据并导入 DuckDB")
    parser.add_argument("--rows", type=int, default=100_000, help="生成数据条数（默认 100,000）")
    parser.add_argument("--csv", type=str, default=None, help="直接导入已有 CSV 文件路径（跳过生成步骤）")
    parser.add_argument("--db", type=str, default=DB_FILE, help="DuckDB 数据库文件路径（默认 mastercard.duckdb）")
    args = parser.parse_args()

    if args.csv:
        if not os.path.exists(args.csv):
            raise FileNotFoundError(f"找不到指定的 CSV 文件: {args.csv}")
        load_into_duckdb(args.csv, args.db)
    else:
        generate_csv(DEFAULT_CSV, args.rows)
        load_into_duckdb(DEFAULT_CSV, args.db)
