import pandas as pd
import numpy as np
import random
from datetime import datetime, timedelta
import os
import uuid
from sqlalchemy import create_engine
from config import SOURCE_DB_URL, MASTER_PRODUCTS_FILE, SHARED_CUSTOMERS_FILE, BRANCH_HN_DIR, BRANCH_DN_DIR
from faker import Faker
import shared_customers
from collections import deque

DN_CONF = {
    "daily_range": (33, 40),
    "price_scale": 0.8,
    "carriers": ["VNPost", "Viettel Post", "GHTK"],
    "cancel_rate": 0.08,
    # DN - Thị trường Ngách: marketing tăng mạnh 2023-2024 theo bùng nổ du lịch
    # Được tính để LTV/CAC nằm trong 1.3–4.5
    "marketing_daily_range": (1_500_000, 3_000_000),   # fallback (2020)
    "marketing_daily_range_by_year": {
        2020: (1_500_000,  3_000_000),   # thị trường nhỏ, dịch bệnh, ít cạnh tranh
        2021: (1_800_000,  3_500_000),   # hồi phục nhẹ
        2022: (2_500_000,  5_000_000),   # bắt đầu cạnh tranh
        2023: (4_500_000,  8_000_000),   # du lịch bùng nổ → bid ads tăng mạnh
        2024: (5_500_000,  9_500_000),   # đỉnh cạnh tranh, CAC cao nhất
    },
    # Price: điều chỉnh range xuống để cân bằng LTV/CAC
    "price_range": (50_000, 450_000),
    "price_year_multiplier": {
        2020: 0.70,
        2021: 0.70,
        2022: 0.90,
        2023: 1.20,
        2024: 1.40,
    },
    "price_seasonal_factor": {
        1: 0.75, 2: 0.72, 3: 0.85,   # Q1: sau Tết thấp
        4: 0.95, 5: 1.05, 6: 1.20,   # Q2: hè du lịch bùng nổ
        7: 1.15, 8: 1.08, 9: 0.98,   # Q3: hè kéo dài, tháng 9 hậu mùa
        10: 0.82, 11: 1.40, 12: 1.55, # Q4: tháng 10 hay bão giá thấp, 11/12 mùa lễ
    },
}
# Phân bổ khá đều ban ngày, không quá muộn về đêm
HOURLY_WEIGHTS_DN = [
    2, 1, 1, 1, 1, 2,        # 0h - 5h
    20, 40, 60, 80, 90, 100, # 6h - 11h
    110, 110, 100, 90, 90, 100, # 12h - 17h
    120, 130, 120, 80, 40, 10  # 18h - 23h
]
# Hệ số ngày trong tuần — Đà Nẵng có du lịch, cuối tuần mua cao hơn
# 0=Thứ 2, 1=Thứ 3, ..., 5=Thứ 7, 6=Chủ nhật
DOW_FACTORS_DN = {
    0: 0.74,  # Thứ 2 — thấp nhất
    1: 0.82,  # Thứ 3
    2: 0.91,  # Thứ 4
    3: 0.99,  # Thứ 5
    4: 1.10,  # Thứ 6
    5: 1.25,  # Thứ 7
    6: 1.19,  # Chủ nhật — du lịch tác động, CN khá cao
}
fake = Faker("vi_VN")

# =========================
# COHORT RETENTION CONFIG - PER YEAR
# =========================

def _build_curve(m1: float, m12: float) -> dict:
    decay = (m12 / m1) ** (1 / 11)
    curve = {0: 1.0}
    for t in range(1, 25):
        curve[t] = round(max(m1 * (decay ** (t - 1)), 0.005), 4)
    return curve

RETENTION_BY_YEAR = {
    2020: _build_curve(m1=0.25 * 0.60, m12=0.05 * 0.60),
    2021: _build_curve(m1=0.35 * 0.60, m12=0.02 * 0.60),
    2022: _build_curve(m1=0.20 * 0.60, m12=0.06 * 0.60),
    2023: _build_curve(m1=0.28 * 0.60, m12=0.10 * 0.60),
    2024: _build_curve(m1=0.32 * 0.60, m12=0.15 * 0.60),
}

def get_retention_weight_dn(diff_months: int, cohort_year: int) -> float:
    if diff_months <= 0:
        return 1.0
    curve = RETENTION_BY_YEAR.get(cohort_year, RETENTION_BY_YEAR[2020])
    if diff_months in curve:
        return curve[diff_months]
    return max(0.005, curve[24] * (0.90 ** (diff_months - 24)))

def get_seasonal_factor_dn(month: int) -> float:
    factors = {
        1: 0.7, 2: 0.6, 3: 0.8,
        4: 1.0, 5: 1.2, 6: 1.4,
        7: 1.3, 8: 1.1, 9: 1.0,
        10: 0.8, 11: 1.8, 12: 2.2
    }
    return factors.get(month, 1.0)


def get_price_multiplier_dn(years: np.ndarray, months: np.ndarray) -> np.ndarray:
    """Tính hệ số giá theo năm × seasonal cho từng đơn hàng (DN)."""
    year_mults  = np.array([DN_CONF["price_year_multiplier"].get(y, 1.0) for y in years])
    month_mults = np.array([DN_CONF["price_seasonal_factor"].get(m, 1.0) for m in months])
    return year_mults * month_mults

# =========================
# MARKETING COST GENERATOR
# =========================

def generate_marketing_cost(date_range: pd.DatetimeIndex, branch_code: str,
                             marketing_daily_range: tuple,
                             seasonal_fn,
                             marketing_daily_range_by_year: dict = None) -> pd.DataFrame:
    """
    Sinh bảng chi phí marketing theo ngày.
    - Chi phí nền: random trong range theo NĂM để phản ánh tăng ngân sách qua các năm
    - Nhân thêm seasonal_factor để phản ánh tăng chi tiêu vào mùa cao điểm
    - Phân bổ chi phí theo kênh: social_media, search_ads, email, influencer, offline
    """
    channels    = ["social_media", "search_ads", "email", "influencer", "offline"]
    base_ratios = np.array([0.30, 0.25, 0.10, 0.20, 0.15])

    rows = []
    for date in date_range:
        year = date.year
        if marketing_daily_range_by_year and year in marketing_daily_range_by_year:
            low, high = marketing_daily_range_by_year[year]
        else:
            low, high = marketing_daily_range

        s_factor   = seasonal_fn(date.month)
        base_cost  = np.random.uniform(low, high)
        total_cost = int(round(base_cost * s_factor, 0))

        noise         = np.random.dirichlet(base_ratios * 20)
        channel_costs = np.round(total_cost * noise, 0).astype(int)

        # DN giữ format YYYY/MM/DD như các timestamp khác trong file
        row = {
            "date":          date.strftime("%Y/%m/%d"),
            "branch_code":   branch_code,
            "total_cost":    total_cost,
            "season_factor": round(float(s_factor), 2),
        }
        for ch, cost in zip(channels, channel_costs):
            row[f"cost_{ch}"] = int(cost)
        rows.append(row)

    return pd.DataFrame(rows)


def generate_danang_branch_data_final():
    output_path = str(BRANCH_DN_DIR)
    os.makedirs(output_path, exist_ok=True)

    # =========================
    # 1. LOAD MASTER PRODUCTS
    # =========================
    MASTER_FILE = str(MASTER_PRODUCTS_FILE)
    if not os.path.exists(MASTER_FILE):
        print(f"❌ Lỗi: Không tìm thấy file {MASTER_FILE}")
        return
    df_master = pd.read_csv(MASTER_FILE)

    # =========================
    # 2. MASTER DATA ĐỊA PHƯƠNG
    # =========================
    dn_districts = [
        "Quận Hải Châu", "Quận Thanh Khê", "Quận Sơn Trà",
        "Quận Ngũ Hành Sơn", "Quận Liên Chiểu",
    ]
    geo = pd.DataFrame([
        {
            "geolocation_zip_code_prefix": i,
            "geolocation_lat": round(random.uniform(16.02, 16.08), 6),
            "geolocation_lng": round(random.uniform(108.18, 108.25), 6),
            "geolocation_city": random.choice(dn_districts),
            "geolocation_state": "DN",
        }
        for i in range(5000, 5015)
    ])

    engine_hcm = create_engine(SOURCE_DB_URL)
    try:
        # SQLAlchemy 2.x: pd.read_sql cần connection, không nhận Engine trực tiếp
        with engine_hcm.connect() as conn:
            hcm_ids = pd.read_sql("SELECT customer_id FROM bronze.olist_order_customer_dataset", conn)["customer_id"].tolist()
    except:
        hcm_ids = []

    try:
        hn_file = BRANCH_HN_DIR / "HN_order_customer_dataset.csv"
        hn_ids  = pd.read_csv(hn_file)["customer_id"].tolist()
    except:
        hn_ids = []

    shared_df        = pd.read_csv(SHARED_CUSTOMERS_FILE)
    used_ids         = set(hcm_ids + hn_ids)
    available_for_dn = shared_df[~shared_df["customer_id"].isin(used_ids)]
    customers_dn     = shared_df.iloc[420000:].copy()
    customers_dn     = available_for_dn[available_for_dn["customer_id"].isin(customers_dn["customer_id"])].copy()
    customers_dn["customer_city"] = "Đà Nẵng"
    customers_dn["customer_state"] = "DN"
    customers_dn["customer_zip_code_prefix"] = np.random.choice(
        geo["geolocation_zip_code_prefix"].values, size=len(customers_dn)
    )
    customers_dn["branch_code"] = "DN"

    sellers = pd.DataFrame([
        {
            "seller_id": f"SELL_DN_{i}",
            "seller_zip_code_prefix": random.choice(geo["geolocation_zip_code_prefix"].values),
            "seller_city": "Đà Nẵng",
            "seller_state": "DN",
        }
        for i in range(5)
    ])

    products_dn = df_master.copy()
    mask = np.random.rand(len(products_dn)) < 0.14
    products_dn.loc[mask, "product_category_name"] = None

    # =========================
    # 3. TÍNH SỐ ĐƠN MỖI NGÀY
    # =========================
    start_date = datetime(2020, 1, 1)
    end_date   = datetime(2025, 1, 1)
    days       = (end_date - start_date).days

    date_range   = pd.date_range(start_date, periods=days, freq="D")
    months_arr   = date_range.month.values
    years_arr    = date_range.year.values
    season_facts = np.array([get_seasonal_factor_dn(m) for m in months_arr])
    dow_facts    = np.array([DOW_FACTORS_DN[d] for d in date_range.dayofweek])

    storm_mask   = (years_arr == 2022) & (months_arr == 10)
    event_impact = np.where(storm_mask, 0.3, 1.0)

    base_counts  = np.random.randint(DN_CONF["daily_range"][0], DN_CONF["daily_range"][1] + 1, size=days)
    daily_counts = (base_counts * season_facts * event_impact * dow_facts).astype(int)
    total_orders = int(daily_counts.sum())
    print(f"📊 Tổng số đơn dự kiến DN: {total_orders:,}")

    order_dates    = np.repeat(date_range.values, daily_counts)
    order_dates_pd = pd.DatetimeIndex(order_dates)
    n              = total_orders

    # =========================
    # 4. COHORT RETENTION - PHÂN BỔ CUSTOMER IDs
    # =========================
    all_cids_pool = list(customers_dn["customer_id"].unique())
    np.random.shuffle(all_cids_pool)
    available_cids = deque(all_cids_pool)

    total_months  = 60
    new_per_month = max(1, len(all_cids_pool) / total_months)
    active_customers = {}
    cids_result  = []
    order_months = order_dates_pd.to_period("M")

    for period, grp_idx in pd.Series(np.arange(n)).groupby(order_months):
        curr_year  = period.year
        curr_month = period.month
        count_this = len(grp_idx)

        if curr_month == 1:
            print(f"  📅 Năm {curr_year}...")

        s_factor  = get_seasonal_factor_dn(curr_month)
        new_count = int(new_per_month * min(s_factor, 1.5))
        new_count = min(new_count, len(available_cids))
        for _ in range(new_count):
            if available_cids:
                cid = available_cids.popleft()
                active_customers[cid] = datetime(curr_year, curr_month, 1)

        if not active_customers:
            cids_result.extend([all_cids_pool[0]] * count_this)
            continue

        candidates = list(active_customers.keys())
        curr_dt    = datetime(curr_year, curr_month, 15)
        weights    = []
        for c in candidates:
            f = active_customers[c]
            diff = (curr_dt.year - f.year) * 12 + (curr_dt.month - f.month)
            weights.append(get_retention_weight_dn(diff, f.year))

        w_arr = np.array(weights, dtype=float)
        w_arr = w_arr / w_arr.sum()
        chosen = np.random.choice(candidates, size=count_this, replace=True, p=w_arr)
        cids_result.extend(chosen.tolist())

    print(f"✅ Đã phân bổ {len(cids_result):,} customer IDs (DN)")

    # =========================
    # 5. SINH CÁC CỘT VECTORIZED
    # =========================
    cids_arr = np.array(cids_result)

    status_rand = np.random.random(n)
    statuses    = np.where(status_rand < DN_CONF["cancel_rate"], "canceled",
                  np.where(status_rand < DN_CONF["cancel_rate"] + 0.03, "returned", "delivered"))

    fmt = "%Y/%m/%d %H:%M"
    hw_dn       = np.array(HOURLY_WEIGHTS_DN, dtype=float)
    hw_dn_prob  = hw_dn / hw_dn.sum()
    rh_buy      = np.random.choice(np.arange(24), size=n, p=hw_dn_prob)
    rm_buy      = np.random.randint(0, 60, size=n)
    buy_ts      = order_dates_pd + pd.to_timedelta(rh_buy * 60 + rm_buy, unit="min")

    storm_delay  = np.where(order_dates_pd.month == 10, 3, 0)
    proc_days    = np.random.randint(1, 4, size=n) + storm_delay
    transit_days = np.random.randint(2, 7, size=n)
    rh_extra     = np.random.randint(1, 21, size=n)

    # --- EVENING PROCESSING DELAY ---
    # Đơn đặt từ 20h trở đi: kho không xử lý buổi tối
    # → bắt đầu đóng gói lúc 6-7h sáng hôm sau
    EVENING_CUTOFF    = 20
    morning_start     = np.random.choice([6, 7], size=n)
    is_evening        = rh_buy >= EVENING_CUTOFF
    hours_to_midnight = np.where(is_evening, 24 - rh_buy, 0)
    evening_extra     = np.where(is_evening, hours_to_midnight + morning_start, 0)

    carrier_ts   = buy_ts + pd.to_timedelta(proc_days * 24 + rh_extra + evening_extra, unit="h")
    delivered_ts = carrier_ts + pd.to_timedelta(transit_days * 24 + rh_extra, unit="h")
    estimated_ts = buy_ts + pd.to_timedelta(np.random.randint(4, 10, size=n) * 24, unit="h")
    approved_min = np.random.randint(30, 61, size=n)
    approved_ts  = buy_ts + pd.to_timedelta(approved_min, unit="min")

    carriers    = np.random.choice(DN_CONF["carriers"], size=n)
    product_ids = np.random.choice(products_dn["product_id"].values, size=n)
    seller_ids  = np.random.choice(sellers["seller_id"].values, size=n)

    # Giá có hệ số năm × seasonal
    price_mults = get_price_multiplier_dn(order_dates_pd.year.values, order_dates_pd.month.values)
    # Giá có hệ số năm × seasonal
    price_mults = get_price_multiplier_dn(order_dates_pd.year.values, order_dates_pd.month.values)
    base_prices = np.random.uniform(DN_CONF["price_range"][0], DN_CONF["price_range"][1], size=n) * DN_CONF["price_scale"]
    prices      = np.round(base_prices * price_mults, 2)
    prices      = np.round(base_prices * price_mults, 2)
    order_ids   = [str(uuid.uuid4())[:16] for _ in range(n)]

    buy_ts_str       = buy_ts.strftime(fmt)
    approved_ts_str  = approved_ts.strftime(fmt)
    carrier_ts_str   = carrier_ts.strftime(fmt)
    delivered_ts_str = delivered_ts.strftime(fmt)
    estimated_ts_str = estimated_ts.strftime(fmt)

    # =========================
    # 6. TẠO DATAFRAMES
    # =========================
    not_canceled = statuses != "canceled"
    is_delivered = statuses == "delivered"

    orders_df = pd.DataFrame({
        "order_id":                       order_ids,
        "customer_id":                    cids_arr,
        "order_status":                   statuses.upper() if False else statuses,
        "carrier_name":                   carriers,
        "order_purchase_timestamp":       buy_ts_str,
        "order_approved_at":              approved_ts_str,
        "order_delivered_carrier_date":   np.where(not_canceled, carrier_ts_str, None),
        "order_delivered_customer_date":  np.where(is_delivered, delivered_ts_str, None),
        "order_estimated_delivery_date":  estimated_ts_str,
        "branch_code":                    "DN",
    })
    orders_df["order_status"] = orders_df["order_status"].str.upper()

    price_str = [f"{p:.2f}".replace(".", ",") for p in prices]

    items_df = pd.DataFrame({
        "order_id":            order_ids,
        "order_item_id":       1,
        "product_id":          product_ids,
        "seller_id":           seller_ids,
        "price":               price_str,
        "freight_value":       "20,00",
        "shipping_limit_date": (buy_ts + pd.to_timedelta(5 * 24, unit="h")).strftime(fmt),
    })

    payment_vals = [f"{p + 20:.2f}".replace(".", ",") for p in prices]
    payments_df = pd.DataFrame({
        "order_id":             order_ids,
        "payment_sequential":   1,
        "payment_type":         np.random.choice(["credit_card", "bank_transfer", "cod", "e_wallet"], size=n),
        "payment_installments": 1,
        "payment_value":        payment_vals,
    })

    rev_del  = is_delivered & (np.random.random(n) < 0.12)
    rev_ret  = (statuses == "returned") & (np.random.random(n) < 0.20)
    rev_mask = rev_del | rev_ret
    n_rev    = rev_mask.sum()

    sc_del = np.random.choice([1, 2, 3, 4, 5], size=n, p=[0.08, 0.12, 0.20, 0.30, 0.30])
    sc_ret = np.random.choice([1, 2], size=n)
    scores = np.where(rev_del, sc_del, sc_ret)

    rev_del_ts = delivered_ts[rev_mask]
    reviews_df = pd.DataFrame({
        "review_id":              [str(uuid.uuid4())[:16] for _ in range(n_rev)],
        "order_id":               np.array(order_ids)[rev_mask],
        "review_score":           scores[rev_mask],
        "review_creation_date":   (rev_del_ts + pd.to_timedelta(24, unit="h")).strftime(fmt),
        "review_answer_timestamp":(rev_del_ts + pd.to_timedelta(np.random.randint(2, 5, n_rev) * 24, unit="h")).strftime(fmt),
    })

    print(f"  Orders: {len(orders_df):,} | Items: {len(items_df):,} | Reviews: {n_rev:,}")

    # =========================
    # 7. SINH BẢNG MARKETING COST
    # =========================
    print("📣 Sinh bảng marketing cost DN...")
    marketing_df = generate_marketing_cost(
        date_range=date_range,
        branch_code="DN",
        marketing_daily_range=DN_CONF["marketing_daily_range"],
        seasonal_fn=get_seasonal_factor_dn,
        marketing_daily_range_by_year=DN_CONF["marketing_daily_range_by_year"],
    )
    print(f"  Marketing rows: {len(marketing_df):,}")

    # =========================
    # 8. EXPORT CSV
    # =========================
    export_map = {
        "geolocation_dataset":     geo,
        "order_customer_dataset":  customers_dn,
        "sellers_dataset":         sellers,
        "products_dataset":        products_dn,
        "orders_dataset":          orders_df,
        "order_items_dataset":     items_df,
        "order_payments_dataset":  payments_df,
        "order_reviews_dataset":   reviews_df,
        "marketing_cost_dataset":  marketing_df,   # ← bảng mới
    }
    for name, df in export_map.items():
        df.to_csv(os.path.join(output_path, f"DN_{name}.csv"), index=False, encoding="utf-8-sig")

    print("✅ Đã hoàn tất Đà Nẵng.")


if __name__ == "__main__":
    generate_danang_branch_data_final()
